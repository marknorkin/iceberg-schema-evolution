#!/usr/bin/env bash
###############################################################################
# docker-entrypoint.sh
#
# Assembles the CLI command from environment variables and executes it.
# Designed to be the single ENTRYPOINT for the schema-evolution container.
#
# Required env vars:
#   SCHEMAS_DIR, TARGET_CATALOG_NAME,
#   JDBC_URI, WAREHOUSE, S3_ENDPOINT
#
# Secrets: read by the CLI itself from the environment, never put on its command line
# (arguments are visible to every process through ps and /proc/<pid>/cmdline):
#   DB_USER, DB_PASSWORD        merged into JDBC_URI; leave unset to use the URI as is
#   S3_ACCESS_KEY, S3_SECRET_KEY leave both unset for the default AWS credential chain (IRSA, instance profile)
# Each one also has a *_FILE variant holding the path of a file with the value (Docker/K8S secret files).
#
# Optional:
#   MODE, DDL_FORMAT, ALLOW_DROPS, ALLOW_FORMAT_UPGRADE, MAX_FORMAT_VERSION, LOG_LEVEL, S3_REGION,
#   SPARK_CONF (newline-separated KEY=VALUE), EXTRA_ARGS, SCHEMAS_GIT_SHA,
#   PLAN_OUT (MODE=dry-run: write the plan file there), PLAN (MODE=apply: apply only if the plan still equals it),
#   REPORT_OUT (MODE=dry-run: write the full report of the changes there, in Markdown)
###############################################################################
set -euo pipefail

CLI="iceberg-schema-evolution"

# ---------------------------------------------------------------------------
# Add a passwd entry for an arbitrary UID, or say why Spark cannot start (README.md, "Container user").
# Given arguments may not need Spark (bash), so they only get the message. --help and --version never need it.
# ---------------------------------------------------------------------------
if ! whoami >/dev/null 2>&1; then
    if [[ -w /etc/passwd ]]; then
        echo "app-$(id -u):x:$(id -u):$(id -g):arbitrary uid:/tmp:/usr/sbin/nologin" >> /etc/passwd
    elif [[ ! "${1:-}" =~ ^(-h|--help|--version)$ ]]; then
        {
            echo "❌ ERROR: UID $(id -u) has no entry in /etc/passwd, and the entrypoint cannot add one. Spark cannot start."
            echo "   • Run the container as UID 1000, the default user of the image."
            echo "   • If you need another UID, see 'Container user' in README.md. For Docker, the flags are:"
            echo "     --group-add 0 --security-opt no-new-privileges"
        } >&2
        [[ $# -gt 0 ]] || exit 1
    fi
fi

# ---------------------------------------------------------------------------
# Pass-through mode: if arguments were given to `docker run`, skip the
# env-driven command entirely (no env validation needed).
#   docker run <image> --help            → CLI --help
#   docker run <image> --mode apply ...  → CLI --mode apply ...
#   docker run <image> bash              → bash (debug shell)
# ---------------------------------------------------------------------------
if [[ $# -gt 0 ]]; then
    if [[ "$1" == -* ]]; then
        exec "${CLI}" "$@"
    fi
    exec "$@"
fi

# ---------------------------------------------------------------------------
# Validate required variables
# ---------------------------------------------------------------------------
REQUIRED_VARS=(
    "SCHEMAS_DIR"
    "TARGET_CATALOG_NAME"
    "JDBC_URI"
    "WAREHOUSE"
    "S3_ENDPOINT"
)

missing=()
for var in "${REQUIRED_VARS[@]}"; do
    if [[ -z "${!var:-}" ]]; then
        missing+=("$var")
    fi
done

if [[ ${#missing[@]} -gt 0 ]]; then
    echo "❌ ERROR: The following required environment variables are not set:"
    printf '   • %s\n' "${missing[@]}"
    echo ""
    echo "Hint: pass them with 'docker run -e VAR=value ...' or via K8S secrets."
    exit 1
fi

# ---------------------------------------------------------------------------
# Build the CLI command
# ---------------------------------------------------------------------------
CMD=(
    "${CLI}"
    --schemas-dir  "${SCHEMAS_DIR}"
    --target-catalog-name "${TARGET_CATALOG_NAME}"
    --ddl-format   "${DDL_FORMAT:-yaml}"
    --mode         "${MODE:-dry-run}"
    --log-level    "${LOG_LEVEL:-INFO}"
)

# Append --allow-drops only when explicitly enabled.
if [[ "${ALLOW_DROPS:-false}" == "true" ]]; then
    CMD+=(--allow-drops)
fi

# Append --allow-format-upgrade only when explicitly enabled.
if [[ "${ALLOW_FORMAT_UPGRADE:-false}" == "true" ]]; then
    CMD+=(--allow-format-upgrade)
fi

# Highest table format version the engines reading the target support.
if [[ -n "${MAX_FORMAT_VERSION:-}" ]]; then
    CMD+=(--max-format-version "${MAX_FORMAT_VERSION}")
fi

# Plan file: dry-run writes it, apply refuses to change anything unless the recomputed plan equals it.
# Report: the full report for a reviewer. The CLI rejects PLAN_OUT and REPORT_OUT outside dry-run, and PLAN outside
# apply.
if [[ -n "${PLAN_OUT:-}" ]]; then
    CMD+=(--plan-out "${PLAN_OUT}")
fi
if [[ -n "${REPORT_OUT:-}" ]]; then
    CMD+=(--report-out "${REPORT_OUT}")
fi
if [[ -n "${PLAN:-}" ]]; then
    CMD+=(--plan "${PLAN}")
fi

# Extra local Spark config: one KEY=VALUE per line (values may contain spaces), e.g.
#   SPARK_CONF=$'spark.driver.memory=2g\nspark.sql.shuffle.partitions=4'
# The tool's jars are pre-baked (SCHEMA_EVOLUTION_JARS_DIR). Ivy repository settings (spark.jars.repositories,
# spark.jars.ivySettings) apply only to extra packages added with spark.jars.packages, which Ivy fetches from the
# network.
if [[ -n "${SPARK_CONF:-}" ]]; then
    while IFS= read -r conf || [[ -n "$conf" ]]; do
        [[ -n "${conf// /}" ]] && CMD+=(--spark-conf "$conf")
    done <<< "${SPARK_CONF}"
fi

# Sub-command: jdbc catalog (currently the only supported catalog type).
CMD+=(
    jdbc
    --uri          "${JDBC_URI}"
    --warehouse    "${WAREHOUSE}"
    --s3-endpoint  "${S3_ENDPOINT}"
    --s3-region    "${S3_REGION:-us-east-1}"
)
# DB_USER, DB_PASSWORD, S3_ACCESS_KEY, S3_SECRET_KEY (and their *_FILE variants) reach the CLI through the
# inherited environment.

# Allow callers to append extra flags: split on whitespace only, no glob or other expansion.
# Don't put secrets here: they would end up on the command line.
if [[ -n "${EXTRA_ARGS:-}" ]]; then
    # -d '': read every line (read then returns 1 at end of input, hence || true).
    IFS=$' \t\n' read -r -d '' -a extra_args <<< "${EXTRA_ARGS}" || true
    CMD+=("${extra_args[@]}")
fi

# ---------------------------------------------------------------------------
# Execute
# ---------------------------------------------------------------------------
echo "▶ Running schema evolution CLI (mode=${MODE:-dry-run})"
echo "  Schemas dir:          ${SCHEMAS_DIR}"
echo "  Schemas commit (SHA): ${SCHEMAS_GIT_SHA:-not provided}"
echo "  Target catalog:       ${TARGET_CATALOG_NAME}"
if [[ -n "${PLAN:-}" ]]; then
    echo "  Plan file:            ${PLAN}"
fi
exec "${CMD[@]}"
