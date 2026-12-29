import logging
import signal
import sys
import traceback
from collections.abc import Sequence
from pathlib import Path

from pyiceberg.exceptions import NoSuchNamespaceError
from rich.console import Console

from iceberg_schema_evolution import termination
from iceberg_schema_evolution.catalogs.local.config import LOCAL_ICEBERG_CATALOG_NAME, local_run_dir
from iceberg_schema_evolution.catalogs.local.file_loader.file_loader_models import DDLsFileFormat
from iceberg_schema_evolution.catalogs.local.file_loader.sql_schema_files import sql_schemas_file_loader
from iceberg_schema_evolution.catalogs.local.file_loader.yaml_schema_files import yaml_schemas_file_loader
from iceberg_schema_evolution.catalogs.local.local_catalog import create_spark_session, load_local_catalog
from iceberg_schema_evolution.catalogs.local.schemas_local_materializer import materialize_local_state
from iceberg_schema_evolution.catalogs.target.target_catalog import (
    build_catalog_props_from_jdbc_related_args,
    load_target_catalog,
)
from iceberg_schema_evolution.cli.cmd_arg_parse import parse_args, scrub_secret_env
from iceberg_schema_evolution.compat import installed_stack, tool_version
from iceberg_schema_evolution.display import as_markup_text, visible
from iceberg_schema_evolution.logging import console as shared_console
from iceberg_schema_evolution.logging import setup_logging
from iceberg_schema_evolution.models import FORMAT_VERSION_PROPERTY, IcebergSupportedObjectType
from iceberg_schema_evolution.plan import namespace_drop, plan_file
from iceberg_schema_evolution.plan.apply import db_apply, table_apply

# Ensure you have the diff_print module created as shown below
from iceberg_schema_evolution.plan.dry_run.diff_print import print_create, print_visual_diff
from iceberg_schema_evolution.plan.models import EvolutionPlan, PlanAction
from iceberg_schema_evolution.plan.plan import build_evolution_plans

logger = logging.getLogger(__name__)


def main(argv: list[str] = None):
    # 1. If no args provided (CLI usage), use sys.argv
    if argv is None:
        args = parse_args()
    else:
        # 2. If args provided (Test usage), parse those
        args = parse_args(argv)
    # The credentials are in args now; keep them out of the environment the local Spark JVM inherits.
    scrub_secret_env()

    setup_logging(args.log_level)
    console = shared_console
    logger.info(f"Starting tool with log level: {args.log_level}")
    stack = installed_stack()
    logger.info(stack.summary)

    console.print("[bold magenta]🚀 Iceberg Schema Evolution Tool[/bold magenta]")
    console.print(
        f"Mode: [bold cyan]{args.mode.upper()}[/bold cyan] | Format: [bold cyan]{args.ddl_format.upper()}[/bold cyan]"
    )

    if args.allow_drops:
        console.print("[bold red]⚠️  WARNING: DROP Operations are ENABLED[/bold red]")
    if getattr(args, "allow_format_upgrade", False):
        console.print("[bold red]⚠️  WARNING: Table FORMAT UPGRADES are ENABLED[/bold red]")
    for warning in stack.warnings:
        console.print(f"[yellow]⚠️  {warning}[/yellow]")

    try:
        with termination.sigterm_unwinds():
            run_schema_evolution_pipeline(args, console, args.allow_drops)
        console.print("\n[bold green]✅ Schema Evolution Completed Successfully![/bold green]")
        sys.exit(0)

    except SystemExit:
        # The signal's own SystemExit (from the handler, or held back during the Spark launch): say why the run stopped,
        # so output that ends in a plan or "in sync" line isn't read as a success.
        signum = termination.received()
        if signum is not None:
            _print_terminated(console, signum)
        raise

    except Exception as e:
        signum = termination.received()
        if signum is not None:
            # A signal interrupted a call into Spark (py4j): the error it left behind is a consequence, not the cause.
            _print_terminated(console, signum)
            logger.debug(f"Error after the termination signal: {e}")
            sys.exit(termination.exit_code(signum))
        console.print("\n[bold red]💥 CRITICAL FAILURE[/bold red]")
        # Exception text carries data (names, values, paths) from the schema files and the target: never markup or
        # control sequences.
        console.print(f"Error: {as_markup_text(e, multiline=True)}")
        if args.mode == "apply":
            sys.stderr.write(visible(traceback.format_exc(), multiline=True))
        sys.exit(1)


def _print_terminated(console: Console, signum: int) -> None:
    console.print(f"\n[bold yellow]Terminated by {signal.Signals(signum).name}.[/bold yellow]")


def run_schema_evolution_pipeline(args, console: Console, allow_drops: bool):
    plan_in, plan_out = getattr(args, "plan", None), getattr(args, "plan_out", None)
    # Everything a plan file can be refused for without a Spark session is checked before one starts.
    saved_plan = plan_file.read_plan_file(plan_in, tool_version()) if plan_in else None
    if plan_out and not Path(plan_out).resolve().parent.is_dir():
        raise plan_file.PlanFileError(f"Cannot write the plan file {plan_out}: its directory does not exist.")

    console.print("[bold]1. Loading Local Definitions...[/bold]")
    loaded_ddls = _load_ddl_files(args.schemas_dir, args.ddl_format)
    console.print(f"   Found {len(loaded_ddls.databases)} databases to process.")

    context = plan_file.plan_context(args, loaded_ddls, tool_version()) if (plan_in or plan_out) else None
    if saved_plan is not None:
        plan_file.check_context(saved_plan, context)

    console.print("[bold]2. Materializing Local State...[/bold]")
    spark_overrides = dict(getattr(args, "spark_conf", None) or [])
    # The run dir is removed only after the Spark session has stopped, also when the run fails.
    with (
        local_run_dir() as run_dir,
        create_spark_session(LOCAL_ICEBERG_CATALOG_NAME, run_dir, spark_overrides or None) as spark,
    ):
        materialize_local_state(spark, loaded_ddls, DDLsFileFormat[args.ddl_format.upper()])

        local_catalog = load_local_catalog(LOCAL_ICEBERG_CATALOG_NAME, run_dir)
        target_catalog = _init_target_catalog(args)
        console.print("   [green]✓ Local staging & Target connection ready.[/green]\n")

        console.print("[bold]3. Calculating Evolution Plans...[/bold]")
        plans = build_evolution_plans(
            loaded_ddls, local_catalog, target_catalog, getattr(args, "max_format_version", None), allow_drops
        )
        console.print(f"   Generated {len(plans)} execution plans.\n")

        _report_changes(console, plans, allow_drops)
        if allow_drops and (plan_out or args.mode == "apply"):
            namespace_drop.check_drops_are_possible(plans)

        if context is not None:
            document = plan_file.build_plan_document(context, plans)
            if saved_plan is not None:
                # All or nothing: any difference and nothing is applied. Only the recomputed plans are executed.
                plan_file.check_plans(saved_plan, document)
                console.print(f"\n[green]✓ Plan file matches the target ({document['digest']}).[/green]")
            if plan_out:
                plan_file.write_plan_file(plan_out, document)
                console.print(
                    f"\nPlan written to [bold]{as_markup_text(plan_out)}[/bold] ({document['digest']}). "
                    "Apply exactly this plan with [bold]--mode apply --plan[/bold]."
                )

        if args.mode == "apply":
            _execute_plans(console, target_catalog, plans, allow_drops, getattr(args, "allow_format_upgrade", False))
        else:
            _report_dry_run_summary(console, plans)


def _load_ddl_files(schemas_dir: str, ddl_format: str):
    fmt = DDLsFileFormat[ddl_format.upper()]
    if fmt == DDLsFileFormat.YAML:
        return yaml_schemas_file_loader.load_schemas_from_directory(schemas_dir)
    return sql_schemas_file_loader.load_schemas_from_directory(schemas_dir)


def _init_target_catalog(args):
    if args.target_catalog_type == "jdbc":
        target_props = build_catalog_props_from_jdbc_related_args(args)
        return load_target_catalog(args.target_catalog_name, target_props)
    raise ValueError(f"Unsupported target catalog type {args.target_catalog_type}")


def _report_changes(console: Console, plans: list[EvolutionPlan], allow_drops: bool = False):
    console.rule("[bold]Detected Changes[/bold]")
    changes_found = False
    for plan in plans:
        if plan.action == PlanAction.NO_OP:
            continue
        changes_found = True
        if plan.action == PlanAction.DROP:
            console.print(f"[bold red]DROP DETECTED[/bold red]: {as_markup_text(plan.identifier.fully_qualified_name)}")
            if plan.identifier.type == IcebergSupportedObjectType.NAMESPACE:
                _report_namespace_tables(console, plan, allow_drops)
        elif plan.action == PlanAction.CREATE:
            print_create(console, plan.identifier.fully_qualified_name, plan.desired_metadata)
        else:
            print_visual_diff(console, plan.identifier.fully_qualified_name, plan.table_diff or plan.database_diff)

    if not changes_found:
        console.print("[dim]No changes detected.[/dim]")


def _report_namespace_tables(console: Console, plan: EvolutionPlan, allow_drops: bool) -> None:
    for table in plan.namespace_tables:
        console.print(f"  [red]- table {as_markup_text(table.name)}[/red]")
    for error in plan.errors:
        if allow_drops:
            console.print(f"  [bold red]✗ {as_markup_text(error)} (apply fails)[/bold red]")
        else:
            console.print(f"  [yellow]⚠️  {as_markup_text(error)}[/yellow]")
    if not plan.namespace_tables and not plan.errors:
        console.print("  [dim]no tables are visible[/dim]")


def _report_dry_run_summary(console: Console, plans: list[EvolutionPlan]):
    count = sum(1 for p in plans if p.action != PlanAction.NO_OP)
    if count > 0:
        console.print(f"\n[yellow]⚠️  Dry Run Complete. Found {count} pending changes.[/yellow]")
        console.print("Run with [bold]--mode apply[/bold] to execute them.")
    else:
        console.print("\n[bold green]✨ Target Catalog is already in sync.[/bold green]")


def _execute_plans(
    console: Console, catalog, plans: list[EvolutionPlan], allow_drops: bool, allow_format_upgrade: bool = False
):
    console.print("\n")
    console.rule("[bold red]Executing Changes[/bold red]")

    pending_plans = [p for p in plans if p.action != PlanAction.NO_OP]
    if not pending_plans:
        console.print("[bold green]Nothing to apply.[/bold green]")
        return

    if allow_drops:
        namespace_drop.check_tables_are_unchanged(catalog, pending_plans)

    # The JDBC catalog has no transaction across tables: each change below commits on its own. If one fails, the
    # earlier ones stay applied; the report says which, and a re-run converges.
    done: list[EvolutionPlan] = []
    for index, plan in enumerate(pending_plans):
        ident_str = as_markup_text(plan.identifier.fully_qualified_name)
        action_str = f"{plan.action.value}"
        console.print(f"Applying [bold]{action_str}[/bold] on [cyan]{ident_str}[/cyan]...", end=" ")
        dropped_tables: list[str] = []  # of this namespace, for the report

        try:
            if plan.action == PlanAction.CREATE:
                _handle_create(catalog, plan)
            elif plan.action == PlanAction.UPDATE:
                _handle_update(catalog, plan, allow_drops, allow_format_upgrade)
            elif plan.action == PlanAction.DROP:
                _handle_drop(catalog, plan, allow_drops, console, dropped_tables)

            # Formatting: If not skipped, print DONE
            if not (plan.action == PlanAction.DROP and not allow_drops):
                console.print("[green]DONE[/green]")
                done.append(plan)

        except BaseException as e:
            # BaseException: a SIGTERM (SystemExit 143) or Ctrl-C (KeyboardInterrupt) part way, e.g. a cancelled CI
            # job, is exactly when the report matters. It is re-raised unchanged.
            interrupted = not isinstance(e, Exception)
            console.print("[bold red]INTERRUPTED[/bold red]" if interrupted else "[bold red]FAILED[/bold red]")
            _report_partial_apply(console, done, plan, pending_plans[index + 1 :], interrupted, dropped_tables)
            raise


def _report_partial_apply(
    console: Console,
    done: list[EvolutionPlan],
    failed: EvolutionPlan,
    pending: list[EvolutionPlan],
    interrupted: bool = False,
    dropped_tables: Sequence[str] = (),
) -> None:
    def names(plans: list[EvolutionPlan]) -> str:
        return ", ".join(f"{p.action.value} {as_markup_text(p.identifier.fully_qualified_name)}" for p in plans)

    console.print("\n[bold red]Apply stopped part way.[/bold red] The catalog has no transaction across tables:")
    console.print(f"  Applied ({len(done)}): {names(done) or '-'}")
    is_namespace_drop = (
        failed.action == PlanAction.DROP and failed.identifier.type == IcebergSupportedObjectType.NAMESPACE
    )
    dropped = f"tables dropped before that: {', '.join(as_markup_text(t) for t in dropped_tables) or '-'}"
    if interrupted:
        # The signal may have arrived after the catalog accepted the commit, before the call returned.
        detail = "its commit may or may not have completed" + (f"; {dropped}" if is_namespace_drop else "")
        console.print(f"  Interrupted: {names([failed])} ({detail})")
    else:
        if is_namespace_drop:
            detail = dropped
        else:
            detail = "a single commit: none of it was applied"
        console.print(f"  Failed: {names([failed])} ({detail})")
    console.print(f"  Not attempted ({len(pending)}): {names(pending) or '-'}")
    console.print("  Fix the cause, then run dry-run and apply again: the next plan holds only what is still missing.")


def _handle_create(catalog, plan: EvolutionPlan):
    meta = plan.desired_metadata
    if plan.identifier.type == IcebergSupportedObjectType.NAMESPACE:
        catalog.create_namespace(plan.identifier.path, properties=meta.properties)
    else:
        # The format version is a metadata field; PyIceberg takes it from the 'format-version' property on create
        properties = dict(meta.properties)
        if meta.format_version is not None:
            properties[FORMAT_VERSION_PROPERTY] = str(meta.format_version)
        catalog.create_table(
            identifier=plan.identifier.path,
            schema=meta.schema,
            partition_spec=meta.partition_spec,
            sort_order=meta.sort_order,
            properties=properties,
        )


def _handle_update(catalog, plan: EvolutionPlan, allow_drops: bool, allow_format_upgrade: bool = False):
    if plan.identifier.type == IcebergSupportedObjectType.NAMESPACE:
        db_apply.apply_diff_to_database(catalog, plan.identifier.db, plan.database_diff)
    else:
        # The table as planned: its transaction then fails if the schema or spec changed since it was diffed.
        table = plan.target_table or catalog.load_table(plan.identifier.path)
        table_apply.apply_diff_to_table(table, plan.table_diff, allow_drops, allow_format_upgrade)


def _handle_drop(catalog, plan: EvolutionPlan, allow_drops: bool, console: Console, dropped_tables: list[str]):
    """Adds each table that it drops from a namespace to dropped_tables, also if a later step fails."""
    if not allow_drops:
        console.print("[yellow]SKIPPED (Safety)[/yellow]", end="")
        return

    if plan.identifier.type == IcebergSupportedObjectType.TABLE:
        catalog.drop_table(plan.identifier.path)
    elif plan.identifier.type == IcebergSupportedObjectType.NAMESPACE:
        # PyIceberg refuses to drop a namespace that is not empty, so the planned tables go first. An error from a
        # table drop must stop here: `drop_namespace` would delete the namespace's properties. If another job added a
        # table, `drop_namespace` fails and that table stays.
        tables = plan.namespace_tables
        if tables:
            db_name = as_markup_text(plan.identifier.fully_qualified_name)
            console.print(f"\n      [dim]Recursively dropping {len(tables)} tables in {db_name}...[/dim]", end=" ")
            for table in tables:
                catalog.drop_table(table.identifier)
                dropped_tables.append(table.name)

        try:
            catalog.drop_namespace(plan.identifier.path)
        except NoSuchNamespaceError:
            # A JDBC catalog stops listing a namespace without properties when its last table is dropped.
            if not tables:
                raise
