# REST catalog support: specification

**Goal.** Today, the only target of the tool is the JDBC catalog: Postgres or SQLite, with S3 or MinIO storage. This specification adds the Apache Iceberg REST catalog ([specification](https://iceberg.apache.org/rest-catalog-spec/), [OpenAPI](https://github.com/apache/iceberg/blob/main/open-api/rest-catalog-open-api.yaml)) as a target of the same rank. In time, it becomes the primary target. The specification also makes drops safer on both backends.

**Status.** The tool does not support REST catalogs yet. Sections 1 to 5 describe the intended behavior. Where a part is finished, the text names its pull request (PR) and its release. [Section 6.4](#64-task-list) lists the finished and the open tasks.

**Evidence.** The [compatibility record](../catalogs/compatibility-record.md) shows how four REST servers behave with PyIceberg: the Apache Iceberg REST fixture ("the fixture"), Apache Polaris, Lakekeeper and Nessie. The servers ran with PyIceberg 0.12.0, Requests 2.34.2 and urllib3 2.8.0. `uv.lock` now has urllib3 2.8.1. The record does not cover that version. Only the injected tests ran with it.

**Related specification.** [PyIceberg support](pyiceberg-support.md) owns the choice of the PyIceberg version and the checks that qualify it. This specification owns the behavior of each backend, the server matrix and the order of the work.

**Terms.**

- **Orphan:** a table or a namespace that exists in the target, but not in the schema files.
- **P-plan, P-check, P-exec:** the three phases of a run ([section 2.1](#21-phases)).
- **Saved plan:** the file that `dry-run --plan-out` writes and `apply --plan` reads.
- **Window:** the time in which no other job writes to the objects in scope ([section 2.1](#21-phases)). In "window matrix", it means the supported versions of a server ([section 1](#1-design-summary), "Versions").

---

## 1. Design summary

- **Responsibility boundary.** The tool owns the diff, the approval rule for drops, the match between the approved plan and the applied plan, and the secrecy of its own output. It trusts the configured catalog, and adds no rules against the REST server. [Responsibilities](../security.md#responsibilities) in `docs/security.md` is the reference.
- **Who approves.** The tool applies a drop only with `--allow-drops` and a saved plan that still matches the recomputed plan. The team's CI makes sure that a person approved that plan, for example with an environment gate. The tool cannot know who read a plan. [Responsibilities](../security.md#responsibilities) in `docs/security.md` uses the same words.
- **PyIceberg API.** The tool uses only the public API. It does not call, override or patch a name that starts with `_`, and it does not patch PyIceberg's dependencies.
- **Spec usage.** Default-set endpoints: list, load, create, commit and drop for namespaces and tables, plus namespace properties. View endpoints, only through the public `list_views`, `load_view` and `drop_view`: the namespace inventory uses `list_views` and `load_view` ([section 3.11](#311-namespace-inventory)), and a namespace drop uses `drop_view` (REST, from the [REST drops](#rest-drops) task on). Only v1 update and requirement types.
- **Writes to a JDBC catalog.** All writes go through PyIceberg. The tool sends no SQL of its own that writes, and no `DELETE` of its own. The only SQL that the tool sends itself is read-only inspection ([section 3.10](#310-opening-the-target-without-writing-jdbc)–[section 3.12](#312-jdbc-destination-description)).
- **One REST backend.** It follows the REST specification and does not depend on one catalog product. The differences between products are data in a catalog profile ([section 3.7](#37-property-policy)). A new class for one catalog is accepted only if data cannot express the difference.
- **Atomicity.**
  - **One table:** all changes go in one commit, with requirements that the server checks. All of them apply, or none. A create is one request.
  - **One namespace on JDBC:** one transaction, as today.
  - **One namespace on REST:** not guaranteed. The REST specification does not promise that a server applies a property update as a whole. The tool checks and reports what changed ([section 3.6](#36-preflight-order-and-outcomes)), and a new run finishes the rest.
  - **Several objects:** no atomicity, as today. A failed run leaves the earlier changes, and a new run converges.
- **Packaging.** One repo, one package, one image per Spark line. The catalog type is a runtime choice. Auth extras (`aws`, `gcp`, `azure`) are added only when allowlisted.
- **PyIceberg range.**
  - JDBC keeps `>=0.10.0,<0.13` until the [reviewed-drops release](#reviewed-drops-release). The existing minimum and locked test jobs stay in place.
  - Starting with that release, the [PyIceberg support policy](pyiceberg-support.md#product-and-release-contract) applies to every backend. The first shared line is `>=0.12.0,<0.13`. The package installer enforces the range.
  - Every Docker image uses the same locked patch. The choice of a backend needs no separate check of the PyIceberg version.
  - The catalog profile and the server tests determine which operations the tool supports.
- **Versions.** There is no negotiated spec version. Each implementation's window is its newest minor line plus the previous one, kept 6 months after the newer line ships. Both ends are tested. For Lakekeeper and Nessie, the supported version is the one that the product tests pin. Other versions can work, but nobody tests them. The guide names the supported versions. `--catalog-profile` is explicit, and the code never checks a server's version.
- **Storage.** The tool itself reads and writes no files in the REST target's storage, and needs no permissions there. PyIceberg can still try to remove old metadata files after a commit, if a table sets `write.metadata.delete-after-commit.enabled=true` ([section 3.5](#35-storage-access)).

### 1.1 Non-goals

- **Moving tables between catalogs.** The tool does not move or register existing tables from a JDBC catalog into a REST catalog.
- **Nested namespaces.** The tool manages one namespace level. It refuses to drop a namespace that holds nested namespaces ([section 2.3](#23-branches-at-execution)).
- **Names with a dot.** Schema files cannot declare a namespace or a table whose name holds a dot ([section 2.2](#22-authorization)).
- **A stable catalog identity.** The first stable REST release has no catalog marker. [Section 3.3](#33-destination-identity) states what `apply` checks instead, and its limit. [Section 5](#5-deferred) keeps a later catalog identity in the backlog.

---

## 2. Destructive changes

**Plan-bound inputs** (recorded in the plan; a change invalidates it):

- `--allow-drops` / `ALLOW_DROPS`: one switch for all drops, off by default, as today;
- `--managed` / `MANAGED`: optional scope patterns ([section 2.2](#22-authorization)), set in the job definition;
- `--catalog-profile` ([section 3.7](#37-property-policy)).

There is no policy file. The schema directory holds only the desired state, so the same commit works for every catalog it is deployed to. Permission to delete belongs to one run and one saved plan, and leaves nothing behind.

**Apply-only operator input** (never in the plan or in the identity checks):

- `--exclusive-window` / `EXCLUSIVE_WINDOW`, checked at apply against the plan's `window_required`.

### 2.1 Phases

**There is no tool-level lock.** Taking one would be a write during read-only planning, the REST namespace delete has no owner condition for safe release, and a lock wouldn't exclude other engines or this tool's create-only jobs anyway. Exclusivity comes entirely from the operator.

| Phase | Writes allowed | What happens |
|---|---|---|
| **P-plan:** `dry-run`, `--plan-out` | **None** (works with a read-only role; JDBC opens without catalog initialization, and SQLite read-only, see [section 3.10](#310-opening-the-target-without-writing-jdbc)) | Destination read ([section 3.3](#33-destination-identity)), planning, `authorize_plans()`. Records the proposed actions, the identities ([section 2.2](#22-authorization)) and `window_required` (true for any name-based delete). |
| **P-check:** start of `apply` | **None** (evolution runs never write catalog DDL; see [section 3.10](#310-opening-the-target-without-writing-jdbc)) | Destination check, scope and options, saved-plan equality (recomputed), `authorize_plans()`. When `window_required`, the operator's live `--exclusive-window` must be present. Any failure stops with **zero writes**. |
| **P-exec:** `apply` | Schema changes, in the [section 3.6](#36-preflight-order-and-outcomes) order | Each delete is checked again immediately before it runs ([section 2.3](#23-branches-at-execution)). A change detected here stops the run. The report names what already committed. |

**`--exclusive-window`** is an operator assertion: for the whole apply, no other writer touches the objects in scope ([section 2.2](#22-authorization)). "Other writer" includes **every** other job, this tool's create-only and update-only runs too.

- **How operators provide it,** documented per platform, with the boundaries stated:
  - **GitHub Actions:** a `concurrency:` group covers only workflows in **one repository**.
  - **Airflow:** `max_active_runs=1` plus a shared pool of size 1 covers only the tasks assigned to that pool in **one deployment**.
  - **Everything else** (other repos, other deployments, other engines) needs a shared coordinator or a documented pause.

  The procedure ships with the [exclusive window](#exclusive-window) task and is rehearsed with two competing jobs, recording that their write intervals don't overlap.
- **The tool cannot check the window.** It trusts the operator's assertion. A CI job must not set `--exclusive-window` permanently. Set it only in the job that runs inside the window.
- **Why a window, and no conditional delete.** The tool sends no `DELETE` of its own to a JDBC catalog. A conditional delete would write to PyIceberg's tables with the tool's own SQL. Its condition on name and `metadata_location` could also match a row that is not a table, such as a view. Neither the REST API nor PyIceberg offers a conditional drop. So the window stays for table, view and namespace drops.
- **When required:** for any apply that contains a name-based delete (a table, a view or a namespace). Without it, P-check refuses with zero writes.
- **When not required:** create, update and column-drop-only applies.

### 2.2 Authorization

**Destructive change** means a dropped namespace, table, view (REST, from the [REST drops](#rest-drops) task on) or column (nested columns included). It is authorized only through a saved plan that a person has reviewed ([section 1](#1-design-summary), [section 2.4](#24-the-destructive-change-report)).

**Identities in the saved plan.**

- The saved plan records the persistent UUID of **every declared table that exists in the target**. The UUIDs of unchanged tables go in a separate part of the plan, because they are not actions.
- It also records the field ID of each dropped column, and the children of each namespace drop that the run executes ([section 2.3](#23-branches-at-execution)).
- It records the persistent UUID of **each table drop that the run executes**, a standalone orphan included: a table removed from the schema files while its namespace stays declared. P-check compares it with the target. From the [exclusive window](#exclusive-window) task on, P-exec checks it again immediately before the delete. A skipped orphan's entry holds no UUID and no metadata, so a change to it does not make the plan stale.
- "Persistent" means `"table_uuid" in metadata.model_fields_set`. Transient local UUIDs are excluded.
- **A v1 table without a persistent UUID.** PyIceberg makes a new random UUID on each read of such a table, so the tool does not compare that value. For an unchanged table of this kind, the plan records the name and "no UUID", and planning continues. If a UUID appears or disappears, the plan is stale. The tool refuses only an update or a drop of that table.
- Each catalog gets its own plan and its own approval. P-exec checks a table again before its drop ([section 2.3](#23-branches-at-execution)).

**Object names** (both backends; finished for JDBC in PR 44, v0.3.9, see [section 6.9](#69-names-that-pyiceberg-reads-as-another-object)):

- The loaders refuse a namespace or a table whose name holds a dot, before Spark starts. The local catalog cannot tell `("na.me", "orders")` from `("na", "me", "orders")`.
- The loaders also refuse an empty namespace name, before Spark starts (finished in PR 56, v0.3.16).
- The tool gives PyIceberg a tuple for each object, never a string with dots.
- **Whitespace at the start or the end of a namespace name.** PyIceberg removes it on a JDBC catalog, also from a tuple, and then acts on another namespace.
  - The loaders refuse such a namespace on both backends, before Spark starts, because the local catalog is a JDBC catalog.
  - On a JDBC target, the tool checks each name in scope directly after the listing, before it loads anything. It never gives PyIceberg such a name. With `--allow-drops`, the run is refused before any write, and no plan is saved. Without it, the tool skips the namespace with a warning.
  - The message shows the name in double quotes, for example `"na "`. The tool never trims a name.
- A listing of the tables or views of a namespace must return names with exactly two parts, and the first part must be that namespace. Otherwise the run stops before any write, and the error names the namespace. The listing of the REST fixture for a namespace with a dot is one example.
- An undeclared table can have a dot in its name, because another tool can create it. The tool shows and records a part in double quotes if it holds a dot, or whitespace at its start or end: `na."me.orders"`. It does the same for a part that is empty, that holds a double quote or a control character, or that holds a backslash at its end or before a `[`. Inside the quotes, each double quote and each backslash is doubled.
- **A backslash in a namespace name, on JDBC.** The tool refuses to drop such a namespace, because PyIceberg cannot list its nested namespaces on Postgres. The rules for `--allow-drops` are the same as for whitespace.
- **An empty part in a namespace name,** at any position, is not supported on any backend.
  - The tool never gives PyIceberg such a name, and never changes it into another namespace or into the root. For example, PyIceberg 0.12.0 asks a REST server for `/v1/namespaces/` when it reads the properties of `("",)`. That is close to the address of the root listing.
  - The message shows the original name. The rules for `--allow-drops` are the same as for whitespace. The tool does not report an object outside the scope.
  - On JDBC, this is finished in PR 44. The tool refuses to drop a namespace with an empty first part, such as `.x`. An empty later part belongs to a nested namespace, which also refuses the drop.
  - The empty tuple `()` is not such a name. It is the valid request for the top-level namespaces.
- **A namespace name that needs URL encoding, on REST.** This is each name with a character other than an ASCII letter, a digit, `-`, `.`, `_` or `~`. Examples are a space, a percent sign, a forward slash, a backslash, `#`, `+` or a Unicode character.
  - PyIceberg 0.12.0 encodes the name twice when it lists nested namespaces. For `a b`, it sends `parent=a%2520b`. A server that decodes once reads `a%20b`, which is another namespace. It can answer with an empty list, and the tool then does not see the nested namespaces. PyIceberg encodes the name only once in the paths that list the tables and read the properties of a namespace.
  - A destructive change in such a namespace is allowed only if tests on that server prove two things: the tool reaches exactly that namespace, and it gets the complete list of children. Without this proof, the tool refuses the change, with the same rules for `--allow-drops` as for whitespace. A server without a reliable result gets this refusal, not a documented exception.
  - **Where the proof is.** The profile field `proven_name_characters` ([section 3.7](#37-property-policy)) lists each character with the result "works" on the server of that profile. The tool allows the change only if the field lists every such character in the name. A character without a result is refused too. A result covers only that exact character.
  - **`generic` always refuses,** because it is also the profile for an unknown server. Its list stays empty, also if the fixture has the result "works".
  - This rule does not limit creates and updates.
- **Names that sqlglot and Spark read differently.** The tool compares both readings before it runs a statement locally, and stops if they differ. This check runs after Spark starts, but before the tool reads a namespace, a table or a view of the target. On REST, discovery and login can already have occurred ([section 3.2](#32-destinations-and-transport)).

**When a saved plan is stale** (zero writes at P-check):

- a recorded UUID differs, disappears or appears, also for a declared table without an action;
- the route ([section 3.3](#33-destination-identity)), the scope, `--allow-drops` or the profile changes;
- an action that the run executes changes, or the children of an executed namespace drop change.

**When a saved plan stays valid:**

- a change to a skipped orphan, such as a new child or a changed property in a namespace that the run skips. Its `DROP` entry holds no metadata and no children;
- a data-only append between review and apply.

**Precedence** (evaluated in this order; the first result that applies wins):

1. **Scope.** An object outside the scope is never planned.
   - **Default scope.** REST: the namespaces that the schema files declare, with all their tables. JDBC: the whole catalog, as today.
   - **`--managed`** replaces the default. It is needed in three cases: another team has tables in a declared namespace; a run must drop a namespace that is no longer declared on REST; a JDBC catalog is shared.
   - The filter runs on **names**, right after listing and before any property or metadata is loaded. An access error on an out-of-scope object therefore can't fail the run.
   - Out-of-scope objects never appear in the output or the saved plan, and changes to them never make a plan stale.
   - **Pattern syntax.** `--managed` takes a comma-separated list. Each entry has one or two parts, separated by a dot:

     | Entry | In scope |
     |---|---|
     | `sales` | The namespace `sales` and all its tables |
     | `sales.orders` | Only this table. The namespace itself is not in scope. |
     | `sales_*`, `sales.stg_*` | `*` matches any characters inside one part |
     | `*` | Every namespace and table |

     Matching is case-sensitive. An empty list, an empty part or more than two parts is refused when the arguments are parsed. There is no exclusion syntax. `*` also matches a dot inside a part, so `sales.*` includes a table named `a.b`. A pattern cannot name that table alone.
   - **A declared object outside `--managed` is an error** (exit 1, before Spark starts, zero writes). The message names the object and its file. Skipping it silently would let a wrong pattern hide a missing table.
   - **A namespace that is in scope only through its tables** (`sales.orders`) still needs its definition file, because every table does. It is used as a reference only: never created, updated or dropped. The one exception is the internal `exists` row on JDBC ([section 3.13](#313-jdbc-namespace-existence-invariant)), which keeps the namespace listed when its last table is dropped. If it doesn't exist in the target, planning fails.
2. **Switch.** Without `--allow-drops`, an orphan table or namespace is **skipped** (exit 0) and a removed column is a **violation** (exit 1).
3. **Saved plan.** With `--allow-drops`, a direct apply that contains a destructive change is refused in P-check with zero writes. The message says to run `dry-run --plan-out`, review the report and apply that plan. Creates and updates may still apply directly. This rule ships with the [reviewed-drops release](#reviewed-drops-release). Until then, a direct `apply --allow-drops` works without a review ([section 2.4](#24-the-destructive-change-report)).
4. **Window.** A name-based delete needs `--exclusive-window` at apply (`window_required` in the plan).

**Outcomes** (in-scope objects; JDBC from the [reviewed-drops release](#reviewed-drops-release) on; REST refuses `--allow-drops` until the [REST drops](#rest-drops) task):

| Run | Column | Table | Namespace |
|---|---|---|---|
| Without `--allow-drops` | Violation, exit 1 | Skipped as drift, exit 0 | Skipped as drift, exit 0 |
| `--allow-drops`, dry-run | Listed in the report | Listed in the report | Listed with every visible table and view in it |
| `--allow-drops`, the planner refuses the drop | Blocked, with the reason | Blocked, with the reason | Blocked, with the reason |
| `--allow-drops`, direct apply | Refused, exit 1, zero writes | Refused, exit 1, zero writes | Refused, exit 1, zero writes |
| `--allow-drops`, saved plan matches | Dropped; no window needed | Dropped (window) | Dropped through [section 2.3](#23-branches-at-execution) (window) |
| `--allow-drops`, saved plan is stale | Refused, exit 1, zero writes | Refused, exit 1, zero writes | Refused, exit 1, zero writes |

**Blocked** means that `--allow-drops` is set, but the planner refuses the drop ([section 2.4](#24-the-destructive-change-report), "States"). One blocked drop stops the whole run: `dry-run --plan-out` saves no plan, and `apply` makes zero writes. Both exit 1. A dry-run without `--plan-out` shows the drop and the reason, and exits 0. The table above is for objects that the planner can read. If it cannot read an orphan table in a declared namespace, planning fails ([section 2.4](#24-the-destructive-change-report)).

**Tests:**

- Every cell runs as a unit test against `authorize_plans()`, with supplied inputs. Every cell also runs once through the CLI and once in the built image (exit status, published actions, mutation count): the [drop authorization](#drop-authorization) task runs the cells that need no window, the [destination and table identities](#destination-and-table-identities) task adds the blocked table and the blocked column, the [exclusive window](#exclusive-window) task adds the cells that need `--exclusive-window`, and the [reviewed-drops release](#reviewed-drops-release) runs all of them. The [drop authorization](#drop-authorization) task measures the CI cost of the CLI and image runs and records it in its PR. Reduce those runs only after that measurement, in a reviewed change.
- One schema directory against two catalogs with different UUIDs: each plan works on its own catalog and makes zero writes on the other.
- A table recreated between P-plan and apply: zero writes. Also when the table is declared and unchanged.
- An out-of-scope orphan with `--allow-drops`: not planned.
- A new child and a changed property in a skipped namespace: the saved plan stays valid.
- A changed scope, `--allow-drops` value or executed action: the saved plan is stale.

**Tests of namespace names on REST:**

- **Names.** One name for each of these characters, if the server accepts it: a space, a percent sign, a Unicode character, a backslash and a forward slash.
- **Pairs.** Two names that differ only by URL encoding, for example `a b` and `a%20b`, each with different child objects, if the server accepts both.
- **Checks:** the exact name after a round trip, the lookup of the namespace, the list of its nested namespaces, the list of its tables, the identity in the saved plan, and each destructive operation. Each one acts on the intended namespace. The other namespace and its children stay unchanged.
- **Result.** The [compatibility record](../catalogs/compatibility-record.md) gives one of three results for each server and character, and keeps them apart:
  - **works**;
  - **name not supported:** the server refuses to create it;
  - **ambiguous client:** the server accepts the name, but PyIceberg reaches another namespace or gets an incomplete list.
- **An empty part,** at the first and at a later position, on each backend: no request holds the name, and the message shows it. With `--allow-drops`, zero writes. Without it, a warning and a skip.

| Task | Tests that it owns |
|---|---|
| [REST backend](#rest-backend) | The injected tests, and the names and pairs on the fixture. An empty part on REST. |
| [Polaris support](#polaris-support) | The names and pairs on Polaris |
| [Lakekeeper and Nessie support](#lakekeeper-and-nessie-support) | The names and pairs on Lakekeeper and Nessie |
| [REST drops](#rest-drops) | The field `proven_name_characters`, the refusal, and each destructive operation through the CLI |

The first three tasks read, or change only objects that the test created.

### 2.3 Branches at execution

- **Table drop:**
  - a persistent UUID is required;
  - immediately before the delete (from the [exclusive window](#exclusive-window) task on): reload the table, then compare its UUID, and the metadata location captured at P-check. A difference stops the run.
- **View drop** (REST, from the [REST drops](#rest-drops) task on):
  - the plan records the name, the UUID and the current version of the view. It does not record the SQL text;
  - immediately before the drop: load the view and compare its UUID and version. A difference stops the run.
- **Column drop:** a schema commit guarded by `assert-table-uuid` and `assert-current-schema-id`.
- **Namespace drop:**
  1. The planner lists the tables, the views ([section 3.11](#311-namespace-inventory)) and the nested namespaces of the namespace, and loads each child. The dry-run output shows them.
  2. With `--allow-drops`, the `DROP` entry holds each child table (name and persistent UUID) and each visible view (name, UUID and version), sorted by full name. Without `--allow-drops`, the run skips the namespace, and the entry holds no children. A child that cannot be read then gives a warning only.
  3. With `--allow-drops`, these cases refuse the drop. The tool saves no plan, and apply makes zero writes:
     - a child table that cannot be read, or that has no persistent UUID;
     - a listed view that cannot be loaded;
     - a nested namespace;
     - a namespace name that [section 2.2](#22-authorization) refuses ("Object names");
     - a listing that the catalog denies. The error names the operation that failed.
  4. At P-check, a child list, UUID or version that differs from the plan makes the plan stale (zero writes). A namespace that is missing before the first write also makes the plan stale.
  5. At P-exec, the tool drops the approved views, then the approved tables, then the namespace. It checks each child again immediately before its drop (tables from the [exclusive window](#exclusive-window) task on, views from the [REST drops](#rest-drops) task on). On a difference, it stops and reports the earlier commits.
     - **Check before the namespace drop.** After the child drops, the tool lists the children again. The listing must show that every approved child is gone, and that no visible table, view or nested namespace remains.
       - **JDBC, a parent that is gone.** A namespace without stored properties disappears with its last table, so the child listing raises `NoSuchNamespaceError`. If this run dropped all approved children of that namespace, and there was at least one, the drop is complete. The tool records it and skips the `drop_namespace` call. No extra lookup is needed. The tool counts the dropped children for each namespace separately.
       - `NotImplementedError` from `list_views` on JDBC is not a failed listing ([section 3.11](#311-namespace-inventory)).
       - Any other listing error, a denied listing, a failed child drop or a remaining child stops the run with exit 1. The tool does not drop the namespace, and the report lists the completed child drops.
       - A namespace that is missing before the first write still makes the plan stale (step 4).
  6. **Check after the namespace drop.** This check is separate from the check in step 5.
     - If the catalog refuses the drop with 409, nothing changed. The tool reports "not empty: an object that the tool cannot see remains". The outcome is `rejected`, exit 1.
     - If the drop call succeeds, but the namespace is still listed, the run exits 1. On JDBC, a hidden view can cause this. The tool reports "namespace still listed: an object that the tool cannot see remains", and lists the completed child drops separately. It reads the **stored properties** of the namespace immediately before and after the drop call:
       - a stored property was removed: the outcome is `partially applied`, and the report says that the namespace lost its properties. This is also the outcome if `exists` was the only stored property;
       - no stored property changed: the outcome is `rejected`;
       - the check fails: the outcome is `unknown`.
     - "Stored properties" means the result of the public `load_namespace_properties` **before** the tool filters out the catalog-managed keys, so `exists` is included. The normal metadata of the tool leaves `exists` out, so this check cannot use it. The sensitive properties of [section 3.4](#34-output-and-sensitive-data) are included too: if the namespace loses only a sensitive property, the outcome is `partially applied`. The tool never prints a value. It never prints the key of a sensitive property either, and shows only how many of them changed.
     - If the tool cannot check the namespace, the outcome is `unknown`, and the tool asks for a new dry-run.
     - On JDBC, a namespace without stored properties disappears with its last table. So a `NoSuchNamespaceError` from the final `drop_namespace` means that the drop is complete, but only if this run dropped all planned children of that namespace, and there was at least one.
  7. **A namespace with no visible tables and no visible views** can be dropped after approval. The report says "no tables and no views are visible". P-check compares its properties, without the sensitive ones ([section 3.4](#34-output-and-sensitive-data)), and the empty child list, as for other drops.

`authorize_plans()` produces the executable change set, which drives the summary, the saved-plan comparison and execution, plus the list of skipped orphans.

### 2.4 The destructive-change report

The report lets a person approve or reject a plan without reading its JSON. `dry-run` and `apply` print it whenever the plan holds a change from the table below. It comes before all other changes.

| Group | Contents |
|---|---|
| **Drops namespaces, tables and columns** (on REST, from the [REST drops](#rest-drops) task on: **Drops namespaces, tables, views and columns**) | Dropped namespaces, tables, views and columns |
| **Can break readers or writers** | Type changes, nullability changes, format upgrades, renamed or removed partition fields |
| **Removes settings** | Removed table and namespace properties |

```text
DESTRUCTIVE CHANGES: 3 (3 permitted, 0 skipped, 0 violations)     catalog: prod
target: postgresql+psycopg2://db.internal:5432/warehouse (schema iceberg)
schemas commit: 4f2c9e1             plan digest: sha256:9b1d…

  DROPS NAMESPACES, TABLES AND COLUMNS (the data files stay in storage)
  sales                         namespace
  ├─ old_orders                 DROP TABLE    1,204,332 rows, last snapshot 2026-03-02
  └─ orders
     └─ legacy_code             DROP COLUMN   string
  archive                       DROP NAMESPACE   no tables and no views are visible

  REMOVES SETTINGS
  marketing                     namespace
  └─ campaigns
     └─ write.target-file-size-bytes   REMOVE PROPERTY

Other changes: 2 tables created, 4 columns added
```

- **Header.** The target (the route of [section 3.3](#33-destination-identity); on JDBC, the description of [section 3.12](#312-jdbc-destination-description)), the schemas commit (`SCHEMAS_GIT_SHA`, or "not provided") and the plan digest. Until the [destination and table identities](#destination-and-table-identities) task ships `jdbc_destination()`, the header shows the target identity that the plan file uses today (`target_identity`).
- **Count.** The number after `DESTRUCTIVE CHANGES` counts each dropped namespace, table, view and column ([section 2.2](#22-authorization)), in every state. It does not count the other two groups. In the example, the three changes are `old_orders`, `legacy_code` and `archive`.
- **States.** Each counted drop has exactly one state. The headline shows the total and the number for each state, so a drop that `apply` does not make never looks like one that it can make:

  | State | `--allow-drops` | Meaning |
  |---|---|---|
  | `permitted` | Set | The planner found nothing that blocks the drop. |
  | `skipped` | Not set | A namespace, a table or a view. The run leaves it in the target. |
  | `violation` | Not set | A column. `apply` exits 1. |
  | `blocked` | Set | The planner refuses the drop. Examples are a child of a dropped namespace that cannot be read, a nested namespace, a table without a persistent UUID, a denied listing of a dropped namespace, and a namespace name that the tool refuses ([section 2.3](#23-branches-at-execution), step 3). |

  - **Format.** `DESTRUCTIVE CHANGES: 3 (0 permitted, 2 skipped, 1 violation)`. The first three states always appear, also with 0. `blocked` comes last, and appears only if its number is not 0: `DESTRUCTIVE CHANGES: 3 (2 permitted, 0 skipped, 0 violations, 1 blocked)`. The numbers of the states add up to the total.
  - **`permitted` does not say that this run makes the drop.** It says only that the switch and the planner allow it. A run can still be refused as a whole, for example because the saved plan is stale. From the [reviewed-drops release](#reviewed-drops-release) on, a direct apply with a drop is refused too. Its report still shows the drop as `permitted`. A line below the headline says that nothing is applied, and that the drop needs a reviewed saved plan.
  - **The objects in a namespace** that the plan drops have the state of the namespace. An object that blocks the drop, such as a nested namespace or a child that cannot be read, is the reason. It is not a counted drop. If a listing fails, the report says that the list of the objects is not complete.
  - **An orphan table that cannot be read, in a declared namespace,** has no state. Planning fails before the report exists, with and without `--allow-drops`, in a dry-run and in an apply: exit 1, zero writes, no saved plan. This is the behavior of earlier releases, and it agrees with [section 3.8](#38-format-version-rule).
  - **A dropped column** is `blocked` if the planner refuses the update of its table because the table has no persistent UUID ([section 2.2](#22-authorization)).
  - **If a drop is blocked,** the report says that the plan cannot be saved or applied, the permitted drops included. For each blocked drop, it gives the reason.
  - **Comparison with the executable change set.** Only the permitted drops are compared. In a run that `authorize_plans()` accepts, they are exactly the drops of the executable change set. A skipped, violating or blocked drop is never in it. In a run that `authorize_plans()` refuses, the executable change set is empty.
- **Layout:** catalog, namespace, table or view, then column or property. A dropped namespace is marked `DROP NAMESPACE`, and lists every visible table and view in it.
  - If it shows none: "no tables and no views are visible".
  - If the backend cannot list views ([section 3.11](#311-namespace-inventory)): "no views are visible". On JDBC, the report also says that a hidden view keeps the namespace listed, and that the namespace loses its properties.
- **The data files stay.** The tool removes catalog entries and columns. It does not delete data files. A dropped view loses its SQL definition in the catalog, and the schema files do not hold it. The report says both.
- **Only the drop group needs `--allow-drops` and a saved plan.** The other groups inform the reviewer; their rules don't change (format upgrades keep `--allow-format-upgrade`).
- **Without `--allow-drops`,** only the entries of the drop group appear under "Not applied": a namespace or a table as `skipped`, a column as a `violation`. With `--allow-drops`, a blocked drop appears there too, as `blocked`. The other groups stay where they are and keep their own rules. For example, the run still removes a property next to a skipped table drop.
- **Creates and updates stay complete.** Except for the sensitive properties of [section 3.4](#34-output-and-sensitive-data), the report never replaces or shortens these details, and the Markdown report shows the same facts as the terminal:
  - the full definition of each object to create ([PR 50](https://github.com/marknorkin/iceberg-schema-evolution/pull/50), v0.3.13);
  - the exact details of each update, so that two different updates never look the same ([PR 52](https://github.com/marknorkin/iceberg-schema-evolution/pull/52), v0.3.14);
  - each sort-order difference, with the statement that `apply` leaves the order of the target unchanged;
  - the quoting of names ([section 2.2](#22-authorization)), and the exact backslashes in names and values ([PR 47](https://github.com/marknorkin/iceberg-schema-evolution/pull/47), v0.3.10).
- **Row count and snapshot date** come from the table's current snapshot summary. A missing value shows as "unknown". Both change with every data append, so they appear **only in the report, never in the plan file**, and can't make a plan stale.
- **Outputs:**
  - the terminal;
  - the **full report** in Markdown, with `--report-out FILE` / `REPORT_OUT` (dry-run only). The example workflow publishes it as an artifact next to the plan. The full report is never shortened;
  - the GitHub job summary gets a short summary and a link to the full report. A job summary has a 1 MiB limit, and a larger summary fails to upload while the job stays green;
  - if the workflow cannot publish the full report, it stops before the approval gate.
- **Approval.** The tool checks only that the saved plan equals the recomputed plan. The team's CI makes sure that a person approved it ([section 1](#1-design-summary)). The example workflow passes the plan digest from the dry-run job to the apply job as a job output. The apply job compares it before `apply`.
- **Before the [reviewed-drops release](#reviewed-drops-release).** Only the example workflow requires a saved plan. A direct `apply --allow-drops` still works without a review. The documentation of the [destructive-change report](#destructive-change-report) says this.
- **Untrusted text:** names and values are data. The terminal uses `display.as_markup_text`. The Markdown output escapes Markdown, HTML and control characters. The [section 3.4](#34-output-and-sensitive-data) rules for sensitive properties apply.
- **Approval covers the whole plan.** To keep one object, reject the plan and put the object back in the schema files.

**Tests:**

- each group; nested columns;
- the headline, in the terminal and in the Markdown report:
  - without `--allow-drops`, two orphan tables and a removed column: `DESTRUCTIVE CHANGES: 3 (0 permitted, 2 skipped, 1 violation)`;
  - the same input with `--allow-drops`: `DESTRUCTIVE CHANGES: 3 (3 permitted, 0 skipped, 0 violations)`;
  - no drop, but a removed property: the total and the three states are 0;
- a blocked namespace, once with a child that cannot be read and once with a nested namespace, next to a permitted table drop. The headline counts the namespace and its readable tables as `blocked`, and the reason names the object. The blocked drops appear under "Not applied". The report says that the plan cannot be saved or applied, the permitted drop included. A dry-run exits 0. `dry-run --plan-out` and `apply` exit 1, with zero writes and no saved plan. Without `--allow-drops`, the same namespace is `skipped`;
- a namespace whose tables cannot be listed, and one whose nested namespaces cannot be listed, each with an injected error and with a denied request: `blocked`, and the report says that the list of the objects is not complete;
- an orphan table that cannot be read, in a declared namespace, with and without `--allow-drops`, in a dry-run and in an apply: exit 1, zero writes, no report and no saved plan;
- a table without a persistent UUID, once as an orphan and once with a removed column: `blocked`;
- a direct apply with a drop, from the reviewed-drops release on: the headline shows the drop as `permitted`, the line below it says that nothing is applied, exit 1, zero writes;
- a namespace with tables and views; a namespace that shows no children;
- an empty report; missing snapshot data;
- an append between review and apply (the plan still matches);
- names with Markdown, HTML and control characters;
- a create with columns, comments, properties, partitions and a sort order: the terminal and the Markdown report show the full definition;
- two updates that differ only in one value, one space or one comment: their reports differ;
- a skipped sort-order update: the report shows it, and shows it again in the next dry-run;
- names and values with quotes and literal backslashes: exact in the terminal and in the Markdown report;
- a full report larger than 1 MiB: the job summary holds only the summary and the link, and the full report is complete;
- the workflow cannot publish the full report: it stops before the approval gate;
- a changed plan artifact: the apply job finds a different digest and stops;
- a second run of the workflow with unchanged inputs;
- the comparison with the executable change set, in three cases:
  - a run that `authorize_plans()` accepts: the permitted drops of the report and the drops of the executable change set are the same;
  - without `--allow-drops`, with a skipped and a violating drop: the report shows no permitted drop, and no drop is executable;
  - with a permitted drop next to a blocked one: the run is refused and the executable change set is empty, although the report shows a permitted drop.

---

## 3. REST backend spec

### 3.1 Trusted configuration

**Entry module.** `cli/entry.py`, the console script, imports nothing from PyIceberg. It checks for implicit sources **by existence only, without parsing**:

- any `PYICEBERG_*` env var;
- a `.pyiceberg.yaml` in `$PYICEBERG_HOME`, `~` or the current directory.

`load_catalog` merges these sources into a catalog with the same name. A catalog that the tool constructs directly does not read them. What happens when one is found:

- **Both backends, a malformed source.** PyIceberg can read an implicit file when it is imported, before any catalog exists. So the first PyIceberg import of both backends runs inside **one shared error handler**. If the source is malformed, the tool exits 2 with a safe diagnostic: "malformed `<path>`; contents not shown" (a path or an env var name only). This happens before any connection and before the JVM launch. The tool suppresses the original exception and its traceback at every log level, debug included. This rule stays after REST changes to a warning.
- **REST, a valid source:** a warning with a safe message (paths or env names only). The REST target is a direct `RestCatalog` (below), and the [backend preparation](#backend-preparation) task constructs the local staging catalog directly. **Isolation guarantee:** the implicit source does not change the effective settings. For the REST target, a run with the implicit source and a run without it, given the same discovery response, have the same effective settings. Discovery can still change the route; the separate check for a route that changes between dry-run and apply stays ([section 3.2](#32-destinations-and-transport)). For the local staging catalog, the effective settings equal its own fixed settings. This rule depends on the isolation tests: the [backend preparation](#backend-preparation) task for staging, the [REST backend](#rest-backend) task for REST. Until both pass, REST refuses with exit 2, with no network and no JVM.
- **JDBC, a valid source:** a notice that names the path or the env vars, never a value. It is not a deprecation warning: this source is the supported way to set `py-io-impl`, `s3.retry-strategy-impl` and `s3.proxy-uri` for the target catalog (`docs/security.md`). The JDBC target still uses `load_catalog`, so the source changes its effective settings.

`cmd_arg_parse` and `compat` import nothing from PyIceberg at module level. The format limits live in a stdlib-only `limits.py`.

**Sources.** A key set in two sources with different values is an error.

- `--catalog-config FILE`
  - must be an explicit path, not in a discovery location;
  - credential keys inside it are refused (`token`, `credential`, `client_secret`, `*secret*`, `*password*`).
- `--uri`, `--warehouse`, `--catalog-profile`.
- Credentials, only from env or `_FILE`:
  - `REST_TOKEN`
  - `REST_CREDENTIAL`
  - `REST_CLIENT_ID`
  - `REST_CLIENT_SECRET`

  Setting a value and its `_FILE` together is an error, and so are conflicting auth modes.

**Key allowlist,** nested keys included:

- auth: `none` (mapped to PyIceberg's `auth: {type: noop}`; the tool supplies no catalog credential, see [section 3.2](#32-destinations-and-transport) for the token of a table), `token`, legacy `credential` with an explicit `oauth2-server-uri` and an explicit `scope` (PyIceberg sends `catalog` by default, and an external issuer can refuse it), `auth.type: oauth2` (`client_id`, `client_secret` from env, `token_url`, `scope`);
- `ssl.cabundle`, `ssl.client.cert` and `ssl.client.key`, all as paths;
- `scope`, `audience`, `resource`, `prefix`, `warehouse`;
- a fixed set of non-secret `header.*` names, including the Polaris realm header.

Refused: `auth.impl` (custom), `py-io-impl`, `py-catalog-impl`, `rest.sigv4-enabled` (until its extra lands), and unknown keys.

**The snapshot.**

- It is resolved once, before Spark.
- The catalog is built directly with the public class: `RestCatalog(name, **snapshot)`. Neither `load_catalog` nor cached config is used.
- The local staging catalog is constructed directly with its own fixed properties ([backend preparation](#backend-preparation)).
- After parsing, every recognized credential name, alias and `_FILE` var of both backends is scrubbed from the env, along with `PYICEBERG_*`. They are also hidden from the JVM launch, on error paths too.

**Tests,** in fresh processes:

- malformed implicit and explicit files;
- a distinct sentinel value per source;
- a `~/.pyiceberg.yaml` and `PYICEBERG_*` vars with competing values for the same catalog name: the effective settings of local staging equal its fixed settings ([backend preparation](#backend-preparation)); the REST target has the same effective settings with and without the implicit source, given the same discovery response ([REST backend](#rest-backend));
- a malformed implicit file that holds a synthetic sentinel, with debug logs on, for both backends, and for REST after the warning is enabled: exit 2, the sentinel is absent from every output channel, no traceback, no connection and no JVM ([backend preparation](#backend-preparation) for JDBC and staging, [REST backend](#rest-backend) for REST);
- `--help` and `--version`;
- conflicting sources;
- assertions: clean stderr, no socket and no JVM on refusal, and `pyiceberg` not in `sys.modules` after `--version`.

### 3.2 Destinations and transport

**Configured destinations** come from the snapshot, and dry-run prints them:

- **catalog:** `uri`;
- **issuer:** `oauth2-server-uri` or `auth.oauth2.token_url`.

Both must use HTTPS. `--allow-insecure-http` is for tests only: it is refused under `CI=true` unless the host is loopback. Container fixtures use a test certificate. The tool refuses a wrong scheme before it connects.

**Options of other backends.** The `rest` subcommand refuses the JDBC and S3 options (`--db-user`, `--db-password`, `--s3-*`) and their env vars (`DB_*`, `S3_*`, `MINIO_*`). It exits 2 before any connection.

**Order.** The tool constructs the `RestCatalog` before Spark starts. So discovery and login run first, and an error in them stops the run before the JVM launches.

**PyIceberg runs the REST protocol:** discovery, login, token refresh, redirects, table-scoped tokens and storage credentials. With `none`, no request has an `Authorization` header until the server sends a token in the `config` of a table. PyIceberg then sends that token with a commit on the table, and with each later request, also for other objects. The other modes always send the credential of the catalog. The tool does not check or restrict what the server sends for them. The [REST backend](#rest-backend) task adds what this means to [Accepted risks](../security.md#accepted-risks) in `docs/security.md`.

**Retries.** The tool retries a read call (list or load) when PyIceberg raises `TooManyRequestsError` (HTTP 429) or `ServiceUnavailableError` (HTTP 503). It makes at most 3 attempts. It waits 1 s before the second attempt and 2 s before the third. The tool never retries a write call.

PyIceberg itself repeats each call once after 401 or 419, writes included. This is safe, because the server refused the first call.

**Timeouts.** PyIceberg sets no timeout, so a server that never answers blocks the run. The tool adds no timeout of its own. The guide says to set a timeout on the CI job, and the example workflow sets `timeout-minutes`. The [REST guide](#rest-guide) task makes both changes.

**An expired or rejected credential.** If a call fails because the catalog rejects the credential, the tool reports "the catalog rejected the credential: it expired or is not valid". This can happen after a long Spark phase. The outcome follows [section 3.6](#36-preflight-order-and-outcomes), and the run exits 1.

**Effective destination.** Discovery can change the catalog URI, `prefix`, `warehouse` and the Polaris realm header. After construction, the tool reads the effective values from the public attributes `catalog.uri` and `catalog.properties`. It reads only these keys, because the properties also hold secrets. The output shows each value, and says so when it differs from the configured one. The saved plan records them ([section 3.3](#33-destination-identity)), so a change between dry-run and apply makes the plan stale.

**The effective realm.** `catalog.properties` can hold the realm header in more than one spelling, for example `header.Polaris-Realm` from the configuration and `header.polaris-realm` from discovery. PyIceberg then sends the second one. So the tool reads every key that equals `header.polaris-realm` when letter case is ignored. All of them must hold the configured value. If one differs, or if the header is there but not configured, the run stops with exit 1 before Spark starts, with zero writes. This rule is the same for each profile. If no realm is configured and the server sends none, the run continues. The saved plan records the realm, or that there is none.

**A credential in the effective route.** Before the tool prints or saves these values, it applies the URL check of [section 3.4](#34-output-and-sensitive-data) to each of them. If one holds a credential, the run stops with exit 1 and zero writes. The error names the field, not its value. The tool does not save a shortened value, because two destinations could then look the same.

**Creates** use the public `create_table`. If the table exists by then, the create fails and changes nothing. If the server adds properties or changes the definition, the next dry-run shows the difference.

**Tests,** against a local HTTPS server with a generated CA:

- each auth mode (`none`, `token`, legacy `credential`, `oauth2`) loads and commits;
- an HTTP `uri` or issuer: refused with zero connection attempts;
- JDBC or S3 options, or their env vars, with `rest`: exit 2, zero connection attempts;
- a discovery or login error: the JVM does not start;
- a read that gets 429 or 503: retried, then it succeeds or fails after 3 attempts. A write that gets 503: not retried;
- a token that expires during a delayed phase: PyIceberg refreshes it, and the run succeeds. A token that the server rejects and cannot refresh: the clear error, exit 1;
- the effective URI, `prefix` or `warehouse` changes between dry-run and apply: stale plan, zero writes;
- a table created by another job between the check and the create: the create fails, and the other table is unchanged;
- a server that sends a table `config.token` and storage credentials: neither value appears on any output channel or in the plan;
- `none`: the first requests have no `Authorization` header. After a commit on a table with a token, the commit and the next request for another object have it;
- dry-run prints the catalog URI, the issuer and the effective catalog URI;
- a clean configured URI, and a discovery response whose `uri`, `prefix` or `warehouse` holds a synthetic token: exit 1, zero writes, no plan file, and the token is absent from every output channel.

These tests are part of `task test`, so lock bumps of PyIceberg are covered. An auth mode whose test fails is disabled.

### 3.3 Destination identity

There is no catalog marker in the first stable REST release.

1. **What `apply` compares with the saved plan:**
   - the **route**: on REST, the effective catalog URI, `prefix` and `warehouse` ([section 3.2](#32-destinations-and-transport)), and the verified realm ([section 3.2](#32-destinations-and-transport); required with the `polaris` profile, see below). On JDBC, the description of [section 3.12](#312-jdbc-destination-description);
   - the scope (`--managed`), the profile, `--allow-drops`, `window_required` and the transport. A weaker transport setting at apply is refused;
   - the **identities** of [section 2.2](#22-authorization): the persistent UUID of every declared table that exists, the persistent UUID of each executed table drop (a standalone orphan included), and the children of each executed namespace drop;
   - the **planned changes**, which apply recomputes.

   **The Polaris realm.** The profile `polaris` always needs `header.Polaris-Realm` in the catalog configuration (`--catalog-config`, in Docker `CATALOG_CONFIG`). A deployment with one realm sets the name of that realm. There is no option to leave it out, because two realms can use the same URI and `warehouse`.
2. **The metadata location** is not in the saved plan. It is captured at P-check and used only to check a table again before its drop, so it never reaches artifacts or logs. A missing location means that the delete is refused.
3. **Not part of the identity:** OAuth scope, client id and role. So a dry-run with a reader role and an apply with a writer role work.
4. **No automatic fallback** to direct apply.
5. **The documented limit.** These checks do not prove that two roles reach the same catalog. A server can select the catalog from the credential, so two jobs can reach different catalogs through one route. The check cannot see a wrong catalog in these cases:
   - neither catalog holds a declared table. The plan can then create tables, or change the properties of a namespace;
   - the only declared tables are unchanged v1 tables without a persistent UUID;
   - one catalog is a copy that registers the same table metadata, so the table UUIDs are equal.

   In each case, both catalogs have the same route and the same state for every planned object. The run then makes the approved change in the wrong catalog. In a registered copy, that change can be an update or a drop of a table. The operator must make sure that the dry-run role and the apply role reach the same catalog. Use a different `warehouse` value for each environment, because the saved plan compares it.

**Tests** (wrong-destination cases make zero writes):

- two catalogs behind one route, where a declared table was created again (a different UUID): zero writes, also when the table is unchanged;
- a declared table and an unrelated create in a plan that runs against a catalog where that table has a different UUID: zero writes;
- a namespace update against the other catalog, when a declared table exists in both: zero writes;
- two realms with the same warehouse (`polaris` profile, on a real server);
- the `polaris` profile without the realm header: exit 2 before any connection. A deployment with one realm that sets its name: succeeds;
- `generic`, a changed realm in the configuration between dry-run and apply: stale, zero writes;
- `generic`, the configured realm stays the same, and only the discovery response changes between dry-run and apply. It sets another realm, once as `header.Polaris-Realm` and once as `header.polaris-realm`. The catalog is empty, and the plan holds a valid create: exit 1 before Spark starts, zero writes;
- `generic`, discovery sends a realm that is not configured: exit 1 before Spark starts, zero writes;
- `generic`, both spellings hold the configured value, or there is no realm at all: the run continues;
- identical labels in two catalogs that each hold a declared table: zero writes;
- a copy at another route: refused by the route checks;
- the documented limit: a registered copy, and a catalog without declared tables. The test records that apply proceeds, and the documentation states the limit;
- an unchanged v1 table without a persistent UUID: it does not block the plan. A UUID that appears for it makes the plan stale. An update or a drop of it is refused;
- the passing case: reader to writer in the same catalog succeeds.

### 3.4 Output and sensitive data

- **REST error mapping.** Each mapped error shows the operation, the object, the HTTP status when the public exception gives it, the error type, a **local** correlation ID and the time in UTC. The catalog's support team can find the request by its time.
  - It covers each exception that a call to PyIceberg raises. This includes `requests.HTTPError` from a login, whose message holds the token URL, and the Pydantic `ValidationError`, whose message holds the answer of the server.
  - The status comes from the public exception (`exc.__cause__.response.status_code`, or `exc.response.status_code` for a login).
  - For a 500, the text also says that a missing permission is a possible cause. Nessie answers 500 to a denied call.
  - Never printed, at any log level: server messages and bodies, server request IDs, chained exceptions, library diagnostics.
  - The traceback is suppressed for mapped errors.
- **Credential-bearing URLs** (userinfo, or signature or token query params) are refused at parse time and in the entrypoint, before argv is built. The same check runs on the effective route ([section 3.2](#32-destinations-and-transport)).
- **Sensitive properties** (tables and namespaces, schema files and target). A property is sensitive if its key matches the word rule below, or if it is one of the five refused properties of [section 3.7](#37-property-policy) (`REFUSED_TABLE_PROPERTIES`), in any letter case. One shared function decides this for tables and for namespaces. The word rule:
  1. Split the key into words at `.`, `-` and `_`.
  2. Compare each word without regard to case.
  3. The key is sensitive if one word is `password`, `passwd`, `secret`, `token`, `credential`, `credentials` or `apikey`, or if two adjacent words are `api` and `key`, `access` and `key`, or `private` and `key`.

  Examples that match: `demo.password`, `s3.secret-access-key`, `service_token`, `API-Key`. Examples that do not match: `tokenizer.version`, `secretary`, `partition-key`.
  - **In schema files,** the SQL and YAML loaders refuse a sensitive property before Spark starts, on a table and on a database. The error names the object and the key, never the value.
    - The check of Spark's own parse covers `CREATE DATABASE` too, because the oldest supported sqlglot does not decode an escape in a key ([section 6.6](#66-refuse-schema-properties-that-load-python-classes), criterion 1).
    - **The advice in the error fits the object.** For a key that matches the word rule, it says to remove the property and to keep the secret in a secret store. If the value is not a secret, use another key. For one of the five properties on a table, the advice of [section 3.7](#37-property-policy) stays. For one of the five on a database, it says that PyIceberg does not read the property from a namespace, so it has no effect on this tool, and that the user must remove it. It never says to set the property on a table.
  - **On the target,** a sensitive property is unmanaged: the diff never sets, changes or removes it, and neither its key nor its value goes into the plan metadata, the logs or the report. This holds for updates and for drops. For an update, the output shows only "N sensitive properties preserved (not shown)". For a drop, which removes the properties with the object, it shows only "N sensitive properties omitted from this report".
  - **The five refused properties** get exactly the same treatment, on tables and on namespaces: in the loaders, the diff, the plan file, the logs and the report. They count in N of "N sensitive properties". PyIceberg does not read them from a namespace, but a value such as `s3.proxy-uri` can hold a password there too.
  - **A change to a sensitive property on the target** does not make a saved plan stale, because the plan does not hold it. The [destructive-change report](#destructive-change-report) task updates `docs/security.md` and `AGENTS.md`, which describe the earlier behavior.
  - **The checks after a write** compare all stored properties, before this filter ([section 2.3](#23-branches-at-execution) step 6, [section 3.6](#36-preflight-order-and-outcomes)). Their output never shows the key or the value of a sensitive property, only the number of changed ones.
  - **In a create and in the desired state,** the same rule applies, for a table and for a namespace. Neither the key nor the value goes into the plan metadata, the logs or the report. Because `apply` sets these properties, the output has its own text for a `CREATE`: "`apply` sets N sensitive properties that this report does not show. A change to their names or values does not make this plan stale, if N stays the same."
    - The loaders refuse these keys in schema files. But an operator can set one on the local catalog, for example with `--spark-conf spark.sql.catalog.local_iceberg.table-default.*`. Since PR 50, a dry-run prints every property of a new table, so it would print this one too.
    - This rule changes only the output and the plan file. The create still sets the property, as today.
    - The plan file holds N for each `CREATE`. So a sensitive property that is added or removed after the review makes the plan stale. A changed value, or another key in place of the first one, does not. For example, the dry-run job sets `s3.proxy-uri` to one host, and the apply job sets it to another host. The plan still matches, and the new table gets the second host. The operator must use the same settings in both jobs.
    - The [destructive-change report](#destructive-change-report) task adds this limit to `docs/security.md`.
  - **Tests** ([destructive-change report](#destructive-change-report)): a `CREATE` whose local catalog sets `s3.proxy-uri` with a synthetic password, and one that sets a sensitive key: the key and the value are absent from the plan file and from every output, and the output shows the text for a `CREATE` with the number; the value changes between the dry-run and the apply: the plan is still valid; a sensitive property is added or removed between them: the plan is stale, zero writes; a target table with `s3.proxy-uri` that holds a synthetic password, in an update and in a drop: the password is absent from the plan file and from every output; a sensitive key in SQL and in YAML is refused; an unrelated update keeps the target property; a drop of a table and of a namespace that hold one; an ordinary property stays visible. Every output check uses synthetic sentinels.
  - **Tests for namespaces** ([destructive-change report](#destructive-change-report)), with each of the five properties, in lower case and in mixed case, and with one key that matches the word rule:
    - a database in SQL and in YAML that declares the property: exit 1 before Spark starts. The error names the database and the key, not the value. For one of the five, it holds the advice for a database, and no advice about a table;
    - an escape in the key of a `CREATE DATABASE`, on the oldest supported sqlglot: refused before the statement runs;
    - a target namespace that holds the property with a synthetic password, in an update and in a drop: the stored value stays after the update, the key and the value are absent from the plan file and from every output, and N counts the property;
    - only that value changes on the target after the review: the saved plan is still valid.
  - **Tests of the checks after a write:** a namespace that loses only a sensitive property, after a drop call that leaves it listed: `partially applied`, exit 1. The output shows the number, and neither the key nor the value. The [exclusive window](#exclusive-window) task owns this test on JDBC, and the [REST drops](#rest-drops) task on REST. The [REST backend](#rest-backend) task owns the test of a namespace update ([section 3.6](#36-preflight-order-and-outcomes)).
  - **The container scripts** ([section 4](#4-ci-event-matrix)) apply the same rule to their traces before anyone publishes them. The published traces also leave out the `Authorization`, `Cookie` and `Set-Cookie` headers, and the bodies of token requests and responses. A test checks this with synthetic credentials.
- **The `config` of a loaded table is never printed and never goes into the plan.** It can hold credentials. On Nessie, the path of the signer holds a signed grant.
- **Properties that name Python classes are refused in schema files** ([section 3.7](#37-property-policy)).
- **A malformed schema file.** This is a SQL or YAML file that cannot be parsed, or that is not an allowed declaration. Such a file can hold a secret at any position, so its error shows only three things:
  1. **The file:** its path.
  2. **The position:** the line and the column in the file as the user wrote it. For a YAML file that parses but has the wrong structure, the position is the path of the field, for example `columns[2].type`. The path holds only field names from the tool's own schema, and list indexes. It never holds a key that the user chose. For an unknown field, or a wrong value below such a key, the position is the path of the parent, or "top level". If the tool does not know the position, the error says so.
  3. **The category:** a fixed text of the tool, for example "syntax error", "more than one statement", "not a CREATE statement", "clause that is not allowed", "unknown field" or "wrong type of a field". It can name the SQL keyword or the YAML field that the tool expects.

  - The error never shows the statement, an excerpt of the file or a value from it. So it does not show the message of sqlglot, of the YAML parser, of the JSON Schema check or of Spark, because these messages quote the input. It can show the error class of Spark, which is a fixed name.
  - This also covers the checks and the errors of the local Spark session, the SQL that the tool generates from YAML, chained exceptions, the traceback that `apply` prints, and every log level.
  - If the tool can read the file completely, an error about its content can still name the object, the column or the property key, as the other rules say. It never shows a value.
  - **Tests** ([destructive-change report](#destructive-change-report)), each with a synthetic sentinel in the file, in dry-run and in apply, with debug logs on. The error shows the file, the position and the category, and the sentinel is absent from every output channel:
    - SQL: a quote that is never closed, a missing parenthesis, two statements, an `ALTER TABLE`, a clause that is not allowed, and `${`;
    - SQL: a syntax error after a `WITH DBPROPERTIES` clause with several lines. The position is the one in the file;
    - YAML: a quote that is never closed, a missing field, a field with the wrong type, and an unknown `kind`. Also an unknown field whose name is the sentinel, once at the top level and once in a column, and a property whose key is the sentinel and whose value has the wrong type: the position is the path of the parent;
    - a statement that the loader accepts and Spark refuses, from SQL and from YAML.
- **Public metadata is documented:** names, schemas, non-sensitive properties and routing identity. Readers of CI artifacts can see them.
- **Secret-sentinel tests:** a distinct sentinel value per secret, checked on stdout, stderr, warnings, every log level, argv, the child env, the plan JSON, the report and the CI summary.

### 3.5 Storage access

- **The tool needs no storage access on REST.** Table metadata comes from the catalog's responses, and the server writes the metadata files.
- **PyIceberg creates a storage client** (`FileIO`) for each loaded table from what the server and the table metadata name. The tool does not replace it and does not use it.
- **One exception:** if a table sets `write.metadata.delete-after-commit.enabled=true`, PyIceberg deletes old metadata files after a commit. A failed delete is a warning and doesn't fail the commit. It is a log warning or a Python `UserWarning`, for example if the package of the storage client is missing. The docs state this.
- **Delegation:** the public property `header.X-Iceberg-Access-Delegation` is always set to an empty value, so the tool does not ask for storage credentials. All four servers accept it. Without it, Polaris refuses a principal that has only metadata rights.
- **Tests:** loading a table with an `s3`, `gs` or `abfss` location, and committing a schema change to it, send no storage request; the cleanup exception with storage denied gives the warning, and the commit is `applied`.

### 3.6 Preflight, order and outcomes

**`authorize_plans()`** runs before any write, for direct and saved-plan apply alike. It checks:

- column violations, nested columns included;
- the format rules ([section 3.8](#38-format-version-rule));
- unsupported changes;
- identity ([section 2.2](#22-authorization), [section 3.3](#33-destination-identity));
- the authorization rules and the outcome table ([section 2.2](#22-authorization)), and the namespace rules ([section 2.3](#23-branches-at-execution)).

**Order:** namespace create → namespace property update → table create → table update → view drop → table drop → namespace drop. Lexicographic within each step. A failing namespace update stops its dependent tables.

**Checks immediately before each drop:**

- a table: the UUID, and the metadata location captured at P-check;
- a view: the UUID and the version;
- a namespace: the check before the namespace drop in [section 2.3](#23-branches-at-execution), step 5. The check after the drop ([section 2.3](#23-branches-at-execution), step 6) is separate.

A mismatch stops the run and keeps the parent. Data-only appends between review and apply don't stale a saved plan; test: an append, after which the update applies and a delete is still checked.

**Outcomes:**

| Outcome | Meaning |
|---|---|
| `applied` | Confirmed |
| `applied, not converged` | Sort-order update skipped. A removed column comment is not such a case: the tool stores an empty comment, and the next dry-run shows no change ([PR 53](https://github.com/marknorkin/iceberg-schema-evolution/pull/53), v0.3.15). |
| `rejected` | PyIceberg raised an error that means "not changed": a conflict, a failed requirement, bad request, not found, already exists or no permission. Also a namespace drop that the catalog refuses as not empty, and a namespace drop call that returns but leaves the namespace listed with unchanged stored properties ([section 2.3](#23-branches-at-execution)). For a REST namespace update, see the table below. |
| `partially applied` | A write call succeeded and changed the object, but the object is not in the planned state. Examples: a JDBC namespace that is still listed after its drop, and has lost a stored property, `exists` included ([section 2.3](#23-branches-at-execution)); a REST namespace update of which the read shows only a part; a table that the server created with another format version ([section 3.8](#38-format-version-rule)) |
| `unknown` | Any other error from a write call: `CommitStateUnknownException`, a timeout, a connection error, a server error. Also a namespace drop that the tool cannot check afterwards, for example when the properties cannot be read after the call |
| `skipped` | By policy |
| `unattempted` | Not reached |

**The status of a REST error.** For a write call to a table or a view, and for a create or a drop of a namespace, a 4xx status means `rejected`. So does a missing endpoint (`NotImplementedError`), because PyIceberg sends no request. Each other exception means `unknown`, also a 500 and a 503.

**A namespace property update on REST:**

1. The tool sends one request with all sets and removals. If the profile has `split_namespace_updates` and the update holds both kinds, the tool sends the sets first, then the removals. Two requests are not atomic. If the first one raises an error, the tool does not send the second one.
2. After the last request, with or without an error, the tool reads the properties of the namespace once. For each key of this update, it compares the value with the planned one and with the original one (the value at P-check), with the rules of [section 3.7](#37-property-policy).
3. The outcome depends on the answer to the last request and on what the read shows:

| Answer to the last request | Every key as planned | Some keys as planned, the others as before | Every key as before | A key has any other value | The read fails |
|---|---|---|---|---|---|
| **Accepted:** the call returns, or it raises the Pydantic `ValidationError` for the body of a successful answer | `applied` | `partially applied` | `unknown` | `unknown` | `unknown` |
| **Refused:** a 4xx status, or a missing endpoint | `unknown` | `partially applied` | `rejected`, or `unknown` if an earlier request of this update was accepted | `unknown` | `unknown` |
| **Not resolved:** any other error | `unknown` | `unknown` | `unknown` | `unknown` | `unknown` |

- **What the report says.** It lists each request with its answer, and each key as "as planned", "as before" or "another value". An update never holds a sensitive property. The read covers all stored properties, before the tool hides the sensitive ones ([section 3.4](#34-output-and-sensitive-data)). If a property outside the update changed since P-check, the report says so, but the outcome stays the one of the table above. For a sensitive property, the report shows only the number. It shows what the read found, and does not say who wrote it. For an accepted request with every key as before, it says: "the catalog accepted the request, but the read shows the earlier values". If the first of two requests was accepted, the report says so, also when the read fails.
- **Only `applied` continues the run.** Each other outcome stops it with exit 1, before the dependent tables. For a key that is as before, the error also names `--catalog-profile`, because a wrong profile is a possible cause.
- A signal is not an error in this sense: the tool does not read the namespace, and the outcome is `unknown` (exit 143).
- On JDBC nothing changes: the update is one transaction, and the tool does not read it again.

**Run rules:**

- **Exit 0** when the outcomes are only `applied`, `applied, not converged` or `skipped`. Each "not converged" is listed.
- **`rejected`, `partially applied` or `unknown` stops the run** with exit 1. `unknown` requires a fresh dry-run. The report shows a `partially applied` change together with the completed child drops.
- **Signals** keep exit 143.
- **`unknown` survives retries:** a later "already exists" or conflict after an `unknown` stays `unknown`.
- **When in doubt, `unknown`.** The public API doesn't show whether a request left the machine, so a connection error during a write call is `unknown` even if nothing was sent.
- **The report names each change that the tool can confirm as committed.** It lists every other change with its outcome, and does not call it committed or unchanged.

**Tests:**

- forbidden actions in both orders: zero mutations;
- reversed input, comparing the call sequence;
- a skipped drop, then an update;
- cancellation before a write call (`unattempted`) and during one (`unknown`);
- a lost commit response. In both cases below, the outcome is `unknown`, the run stops with exit 1, and it sends no further writes:
  - the catalog committed the update: a fresh dry-run shows no pending change for it;
  - the catalog did not commit the update: a fresh dry-run shows the same update again, and the next apply makes the change;
- an ambiguous success followed by a conflict;
- a REST namespace update, with injected answers, one test for each cell of the table above. Each test checks the outcome, the report, the exit code and whether the dependent tables ran. Also:
  - a 200 without the field `missing`, and all changes are there: `applied`, and the run continues;
  - an accepted removal that the server ignores (`namespace_id` with `generic` on Lakekeeper): `unknown`, exit 1, with the text above;
  - a key that was `old`, is planned as `new`, and reads as `other`, after an accepted and after a refused request: `unknown`, exit 1;
  - a set that Polaris applied next to a 409: `partially applied`, and the next run converges;
  - an accepted set, then a refused removal, then a failed read: `unknown`, and the report shows the accepted set;
  - a 403, and another writer sets the same value before the read: `unknown`, not `applied`;
  - a lost response, and the change appears after the read: `unknown`, and the next dry-run shows the true state;
  - a sensitive property outside the update that changes between P-check and the read: the outcome is the same as without the change. The report shows that one sensitive property changed, and neither its key nor its value;
  - an ordinary property outside the update that changes between P-check and the read: the outcome is the same as without the change. The report names the property and says that it changed;
- the `polaris` profile: an update with sets and removals sends two requests, sets first. An update with one kind sends one. If the first request raises an error: no second request;
- a replacement after preflight;
- a namespace that still shows a child before its drop: no namespace drop, exit 1; a 409 for the namespace drop: `rejected`, exit 1; a namespace that is still listed after a successful drop call: `partially applied` if it lost a stored property, `exists` included, `rejected` if no stored property changed, exit 1 in both cases; a namespace that cannot be checked after its drop: `unknown`.

### 3.7 Property policy

- **One `PropertyPolicy`:** the common core from `models.py` (`CATALOG_MANAGED_TABLE_PROPERTIES`, `CATALOG_MANAGED_NAMESPACE_PROPERTIES` and `ENGINE_DEFAULT_TABLE_PROPERTIES`), the existing exceptions for removals, plus one catalog profile on REST.
- **Exceptions for removals,** on both backends, as today: the tool never removes an undeclared table property that starts with `app-managed-`, or an undeclared namespace property that starts with `app-managed-` or `transient_`. These prefixes belong to the common policy, not to a profile.
- **A profile is data:** a frozen dataclass, `CatalogProfile`, with one constant for each catalog. It has no methods that a catalog overrides, and no subclasses. The user chooses it with `--catalog-profile`. The default is `generic`. The tool does not detect the product or its version.

  | Field | `generic` | `polaris` | `lakekeeper` | `nessie` |
  |---|---|---|---|---|
  | `server_owned_namespace_keys` | – | – | `namespace_id` | – |
  | `server_owned_table_keys` | – | – | – | `nessie.catalog.content-id`, `nessie.commit.id`, `nessie.commit.ref` |
  | `kept_namespace_keys` | `location` | as `generic` | as `generic` | as `generic` |
  | `kept_table_keys` | `created-at` | as `generic` | as `generic` | `created-at`, `gc.enabled` |
  | `split_namespace_updates` | no | yes | no | no |
  | `namespace_location_is_fixed` | no | no | yes | no |
  | `lists_views` | no | yes | yes | yes |
  | `proven_name_characters` ([section 2.2](#22-authorization)) | always empty | empty until the [REST drops](#rest-drops) task | as `polaris` | as `polaris` |
  | `create_format_versions` ([section 3.8](#38-format-version-rule)) | 1, 2 | 1, 2 | 1, 2 | 2 |
  | `needs_realm` ([section 3.3](#33-destination-identity)) | no | yes | no | no |

  Each value has evidence in the [compatibility record](../catalogs/compatibility-record.md), with two exceptions. The [REST backend](#rest-backend) task adds the evidence for version 1 in `create_format_versions`. The [Polaris support](#polaris-support) task adds the evidence for `needs_realm`. An empty `proven_name_characters` needs no evidence. The [REST drops](#rest-drops) task fills it from the results in the record. Add a field only if a tested catalog needs it.
- **Server-owned keys.** The loaders refuse them in schema files. The tool never sets, compares or removes them, and never writes them to the plan. So `nessie.commit.id`, which changes with each commit on the branch, cannot make a plan stale.
- **Kept keys.** If the schema files do not declare the key, the tool leaves it alone and does not write it to the plan. If they declare it, the tool compares it and sets it as usual. `gc.enabled` is one example: a client can set it on Nessie, but cannot remove it.
- **Exact names only.** A profile holds no prefix. A client can own other keys that start with `nessie.`, such as `nessie.user`.
- **No union across profiles.** With `generic` on Lakekeeper or Nessie, the tool tries to remove the keys that only their profile lists. No run converges, and on a Lakekeeper namespace the run fails ([section 3.6](#36-preflight-order-and-outcomes)). The guide says which profile to use for each catalog.
- **Applied in:** the SQL and YAML loaders (reserved-key refusal, including standalone namespace `LOCATION`), metadata extraction, diff, create, update and plan rendering.
- **Namespace `location` on REST.**
  - The comparison ignores one `/` at the end of the value, in every profile. Polaris and Lakekeeper store a `location` with a `/`, so a run would not converge without this rule.
  - **The declared value comes from the schema file,** not from the local catalog. Spark changes it: `s3://b/a//c/` becomes `s3://b/a/c`. The SQL and YAML loaders keep the decoded value in `LoadedDatabase`. The REST backend uses it to compare, to create, to update and to write the plan. The loaders refuse a value that they cannot decode in the same way for every supported sqlglot version, such as one with a backslash.
  - If `namespace_location_is_fixed` is set, a declared `location` that differs from the stored one is an unsupported change. The plan fails before any write, as for other unsupported changes. The error names the namespace, both values, and the two ways out: declare the stored value, or remove the declaration.
- **Other undeclared properties** are still removed, on REST as on JDBC today, with two exceptions: the prefixes above, and the sensitive properties of [section 3.4](#34-output-and-sensitive-data), which the tool never removes.
- **JDBC is unchanged.** The namespace `location` stays user-owned there.
- **Other differences that the guide lists,** from the [compatibility record](../catalogs/compatibility-record.md): Lakekeeper refuses a namespace key with upper case, and a namespace name with a dot. Nessie creates only v2 tables ([section 3.8](#38-format-version-rule)).
- **An unknown server that adds a key.** The documentation says what the user does: declare the key with the server's value in the schema files, so the diff shows no change. Or ask for a profile.
- **Properties that name Python classes** (finished in PR 37, v0.3.7, see [section 6.6](#66-refuse-schema-properties-that-load-python-classes)). PyIceberg reads `py-io-impl`, `write.py-location-provider.impl` and `s3.retry-strategy-impl` as names of Python classes. One shared set in `models.py`, compared without regard to case, holds them:
  - the SQL and YAML loaders refuse them before Spark starts, as they refuse `owner` today ([section 6.6](#66-refuse-schema-properties-that-load-python-classes) has one exception). The error names the table and the property, and says where to set it instead: the catalog configuration for `py-io-impl` and `s3.retry-strategy-impl`, and another tool for the location provider;
  - the diff never sets, changes or removes them on the target, so a value that a team set outside the schema files stays;
  - the README lists them as refused, and `docs/security.md` gives the reason.
- **Properties that redirect storage requests** (finished in PR 37, v0.3.7). The same rules apply to `s3.endpoint` and `s3.proxy-uri`: the loaders refuse them, and the diff never sets, changes or removes them. The error for `s3.endpoint` names `--s3-endpoint`. The error for `s3.proxy-uri` names the PyIceberg catalog configuration (`.pyiceberg.yaml`), or the network level. It does not name `HTTP_PROXY` and `HTTPS_PROXY`, because PyArrow ignores them for storage requests.
- **The five properties on a namespace.** PR 37 covers tables only. From the [destructive-change report](#destructive-change-report) task on, all five are also sensitive properties of a namespace ([section 3.4](#34-output-and-sensitive-data)). The loaders refuse them in a database file. The diff never sets, changes or removes them on a target namespace. The error has its own advice for a database, because the alternatives above are for a table.
- **Tests:**
  - a key owned by the server in one profile and by the user in another;
  - a second dry-run converges: against the fixture with `generic` ([REST backend](#rest-backend)), against Polaris with `generic` and with `polaris` ([Polaris support](#polaris-support)), against Lakekeeper and Nessie with their own profile ([Lakekeeper and Nessie support](#lakekeeper-and-nessie-support)). With `generic`, a mixed namespace update on Polaris can need one more run;
  - a declared `location` with and without a `/` at the end, against a stored value with one: no change. Another path: a change, or an unsupported change if the `location` is fixed;
  - `s3://example.invalid/warehouse/sales/` and `s3://example.invalid/a//b/`, in SQL and in YAML, through the CLI: the saved plan and the request hold the declared value, and the second dry-run shows no change. JDBC still stores the value that Spark returns;
  - `app-managed-id` on a table and on a namespace, and `transient_x` on a namespace, next to an ordinary undeclared key, on each backend: the request removes only the ordinary key;
  - an undeclared `created-at` is not removed, and a declared one is compared;
  - each server-owned key in a schema file is refused, and `nessie.user` is accepted, compared and removed as an ordinary key;
  - an undeclared namespace `location` on REST is not removed; another undeclared property is removed;
  - Nessie: a commit to another table on the same branch between the dry-run and the apply does not make the plan stale;
  - JDBC unchanged;
  - the cases of [section 6.6](#66-refuse-schema-properties-that-load-python-classes) for the class-name properties;
  - the namespace tests of [section 3.4](#34-output-and-sensitive-data) for all five properties ([destructive-change report](#destructive-change-report)).

### 3.8 Format-version rule

| Case | Result |
|---|---|
| Metadata PyIceberg can't parse | Planning fails for that object, since a no-op can't be established. A parent drop that contains it is refused. |
| Format > `MAX_TARGET_FORMAT_VERSION` (2) with an update planned | Planning fails |
| v3 no-op | Fine |
| Drop | Allowed by format, still subject to [section 2](#2-destructive-changes) |
| Unrelated or out-of-scope objects (scope, [section 2.2](#22-authorization); from the [managed scope](#managed-scope) task on) | Not loaded |
| Declared upgrade without `--allow-format-upgrade`, or any downgrade | Refused in preflight |
| REST: a create with a version that is not in `create_format_versions` of the profile ([section 3.7](#37-property-policy)) | Planning fails. The error names the table, the version and the versions that the catalog can create. |

A forbidden item anywhere in the plan means zero writes.

**After a create on REST,** the tool reads the format version of the returned table. If it is not the planned one, the outcome is `partially applied`: the table exists with another version. The report names both versions, and the run stops with exit 1. This check finds the problem, but it cannot prevent it: the table exists. With the profile that matches a tested server, planning refuses each version that the server cannot create. With an untested server, or with another profile such as `generic` on Nessie, `--max-format-version` limits only the request, not the table that the server creates. The help text of the option and `docs/versioning.md` say this.

**Tests:**

- Nessie: a declared v1 table, with and without `--max-format-version 1`, next to an unrelated valid change: dry-run and apply exit 1, zero writes;
- Nessie: a v2 table is created, and the next dry-run shows no change;
- `generic` with `--max-format-version 1`, and an injected server that creates v2 for a declared v1 table: `partially applied`, exit 1. The report names the table that exists and its version 2. No later write runs.

### 3.9 Docker entrypoint

- **Common required:** `SCHEMAS_DIR`, `TARGET_CATALOG_NAME`.
- **Backend selector:** `CATALOG_TYPE=jdbc|rest`, `jdbc` by default. JDBC variables are as today.
- **REST:**
  - requires `REST_URI` or `CATALOG_CONFIG` (documented mount: `/config/catalog.yaml`);
  - optional, both public: `REST_WAREHOUSE`, `CATALOG_PROFILE`;
  - credential variables: exactly `REST_TOKEN`, `REST_CREDENTIAL`, `REST_CLIENT_ID`, `REST_CLIENT_SECRET` and their `_FILE` variants, never put in argv;
  - `JDBC_URI`, `WAREHOUSE`, `S3_*`, `MINIO_*` and `DB_*` are refused with `CATALOG_TYPE=rest` ([section 3.2](#32-destinations-and-transport)).
- **`ALLOW_DROPS`:** `false` or `true`. On REST only `false` is accepted until the [REST drops](#rest-drops) task.
- **`MANAGED`** and **`REPORT_OUT`:** optional ([section 2.2](#22-authorization), [section 2.4](#24-the-destructive-change-report)).
- **Admin subcommand `catalog`** (`catalog init-tables`, [section 3.10](#310-opening-the-target-without-writing-jdbc)) is dispatched to the CLI before passthrough. Confirmation goes through `ADMIN_CONFIRM`. Every other command still passes through as today. Tests: confirmation, cancellation, and exit without starting evolution.
- **Flag placement:** global flags go before the subcommand.
- **Tests** in the built image:
  - a REST run with no JDBC variables;
  - a REST run with a JDBC or S3 variable: refused;
  - a missing mount;
  - a credential URL refused before argv is built;
  - `ps` shows no secrets;
  - `catalog init-tables` with confirmation, and with a cancelled confirmation;
  - shell passthrough still works.

### 3.10 Opening the target without writing (JDBC)

- **Pinned construction kwargs:** `init_catalog_tables=false` and `schema_version=v0`. They override any implicit config. `v0` never migrates, and PyIceberg detects an existing v1 catalog by itself. These settings stay after the [PyIceberg range](#pyiceberg-range) change: with `schema_version=v1`, PyIceberg 0.12.0 migrates an existing v0 catalog, also with `init_catalog_tables=false`. `schema_version` and `init_catalog_tables` from any source are refused.
- **SQLite** opens through a URI with `mode=ro` (P-plan) or `mode=rw` (P-check, P-exec), so a missing file is refused at connection time and never created.
- **Catalog-table states** (SQLAlchemy inspector):
  - `provisioned`: all present;
  - `unprovisioned`: the inspection succeeded and none are present;
  - `partial`: some present;
  - `inspection failed`: for example, a permission error.

  Evolution runs refuse anything but `provisioned`: "provision the catalog first with `catalog init-tables`". `partial` and `inspection failed` refuse everything.
- **Provisioning is a separate operation:** `catalog init-tables`, JDBC only. It runs only from `unprovisioned`. It creates the catalog tables, reports the resulting schema version, then exits. Evolution runs **never** write catalog DDL.
  - On a v1 schema, it also reports that PyIceberg cannot list views on this catalog, so a namespace drop warns about hidden views ([section 3.11](#311-namespace-inventory)).
  - PyIceberg 0.10 and 0.11 create v0, and 0.12 creates v1, with the same construction settings. The [read-only opening of JDBC catalogs](#read-only-opening-of-jdbc-catalogs) task adds this to the README and to the [compatibility record](../catalogs/compatibility-record.md).
  - From the [reviewed-drops release](#reviewed-drops-release) on, the supported line creates v1. The README then names only v1. The record keeps v0 as the result of the older versions.
- **Confirmation for `catalog init-tables`.**
  - The destination fingerprint is the first 32 hex characters of sha256 over **canonical JSON** (sorted keys, no whitespace, UTF-8) of these non-secret fields, shown before confirmation:
    - `operation: "init-tables"`;
    - `backend: "jdbc"`, `catalog_name` (logical), `destination` (the [section 3.12](#312-jdbc-destination-description) description; on PostgreSQL with the bound **creation schema**; SQLite: the resolved absolute path), `warehouse`, `state: "unprovisioned"`.
  - With a TTY, the admin types the fingerprint at the prompt. Without a TTY, `--confirm <fingerprint>` (`ADMIN_CONFIRM` in Docker) is required.
  - A missing or wrong confirmation is refused with zero DDL.
  - On PostgreSQL, the creation schema is checked again immediately before the DDL ([section 3.12](#312-jdbc-destination-description)).
- **Local Spark staging** is unaffected.
- **Tests,** with a caller that has write permission; DDL recorded before and after opening:
  - an absent file;
  - `catalog init-tables`: cancellation; a missing or wrong confirmation; zero DDL when the inspection fails; a partial catalog refused;
  - two catalogs in one JDBC database: distinct fingerprints. A's confirmation used on B makes zero DDL, and confirming B leaves A unchanged (CLI and Docker without a TTY);
  - the reported schema version: until the [PyIceberg range](#pyiceberg-range) change, v0 on PyIceberg 0.10 and v1 on 0.12. After it, v1;
  - an existing v0 catalog and an existing v1 catalog: both open, and their schema stays the same;
  - an incomplete catalog;
  - an initialized catalog opened read-only;
  - a writable v0 database with an implicit `schema_version: v1`: DDL unchanged, even when a later check fails;
  - a stale saved plan against an unprovisioned catalog: zero writes.

### 3.11 Namespace inventory

A namespace drop lists the tables, the views and the nested namespaces of the namespace ([section 2.3](#23-branches-at-execution)). What the tool can see depends on the backend.

| Backend | Tables | Views |
|---|---|---|
| JDBC, PyIceberg 0.12 | `list_tables`. It hides `VIEW` rows. | `list_views` raises `NotImplementedError`. The tool treats this as "views cannot be listed": the report says "no views are visible", and warns that a hidden view keeps the namespace listed and that the namespace loses its properties. |
| JDBC, PyIceberg 0.10 and 0.11 (until the [reviewed-drops release](#reviewed-drops-release)) | `list_tables`. It also returns view rows. Loading such a row as a table fails, so the drop is refused before any write (finished in PR 36, v0.3.6). | As for 0.12 |
| REST | `list_tables` | `list_views` and `load_view`. PyIceberg returns an empty list both when the server has no views and when it does not offer the endpoint. The public API does not show which case applies. So an empty list gives "no views are visible", unless the profile says that the server lists views (`lists_views`: true for `polaris`, `lakekeeper` and `nessie`). A denied request stops the run before any write, and the error names the operation. |

**What the server does with a view that remains.** The REST specification says that a namespace drop requires an empty namespace, so the server answers 409 ([section 2.3](#23-branches-at-execution), step 6).

- The container scripts cover each supported server: the list, load and drop of a view, each one separately, and the drop of a namespace that still holds a view.
- The [compatibility record](../catalogs/compatibility-record.md) shows that the fixture, Polaris, Lakekeeper and Nessie list views, and that all of them refuse to drop a namespace that holds a view (409).
- For a server that nobody tested, the tool shows the warning and allows the drop. The REST specification requires the refusal, and the tool trusts the catalog. One exception: the tool refuses the drop if the name of the namespace needs URL encoding ([section 2.2](#22-authorization), "Object names").

**Nested namespaces** are always refused for a namespace drop, because the planner does not manage them.

**Tests:**

- a table plus a view (REST: both listed and dropped, from the [REST drops](#rest-drops) task on);
- a namespace that holds only views, and one that shows nothing;
- a denied view listing: stop before any write;
- a view that changes after the review (stale), and one that is replaced after P-check (stop before its drop);
- JDBC 0.12 with a hidden view row: the report warns. After the drop, the namespace is still listed. With stored properties before the call: `partially applied`, exit 1, also if `exists` was the only one. Without stored properties before the call: `rejected`, exit 1. The completed child drops are reported separately;
- JDBC 0.10 with a view row: refused before any write ([section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved)). The [PyIceberg range](#pyiceberg-range) change retires this case, because it needs an old client. The tests for objects that cannot be read stay;
- REST: an empty view listing without `lists_views` (warning); a view on page 2 (found and listed); 403 (stop); a server that answers 409 for a remaining view (`rejected`, exit 1).

### 3.12 JDBC destination description

`jdbc_destination()` is the single non-secret description of a JDBC target. It is used by the plan's target identity (replacing the URI reduction) and by the `catalog init-tables` confirmation. It is built from **effective** settings:

- **PostgreSQL** (`postgresql+psycopg2`):
  - host, port and database come from the dialect's `create_connect_args()` and from the libpq env vars it would read (`PGHOST`, `PGPORT`, `PGDATABASE`). **The database must be explicit and non-empty,** from the URL or `PGDATABASE`, because libpq would otherwise default it to the login name. A missing database is refused before connecting. The verified `current_database()` is bound as well. **`hostaddr` in the URL and `PGHOSTADDR` are refused before connecting**, because libpq would connect to that address whatever the host says;
  - **existing catalog:** on the connection used for the operation, **both** `iceberg_tables` and `iceberg_namespace_properties` are resolved with `to_regclass` and must sit in **the same schema**, which is bound. A different schema, or one missing, is a **split catalog** and is refused before any write. This covers `search_path` in `options` or `PGOPTIONS`, and role-dependent `"$user"` schemas;
  - **provisioning:** the creation schema is `current_schema()` on the operation's connection. NULL means indeterminate and refuses. It is bound in the confirmation and checked again immediately before the DDL (residual race documented).
- **SQLite:** the resolved absolute path of the database file.
- **The logical catalog name.**

**Refused as ambiguous:**

- an authority host that conflicts with a query `host`;
- multi-host lists;
- `service=` or `PGSERVICE`;
- any driver other than these two.

Raw query strings and credentials never appear in artifacts or output. The inspection queries are read-only.

**Tests:**

- query-selected hosts (east vs west);
- `hostaddr` in the URL, and `PGHOSTADDR` in the env, each on its own with the host fixed: refused with **zero connection attempts** and zero writes;
- the database-source cases:

  | URL database | `PGDATABASE` | Expected |
  |---|---|---|
  | absent or empty (`/`) | unset or empty | refused before any connection attempt |
  | absent | `common` | accepted; `current_database()` verified as `common` |
  | `/common` | unset | reader and writer select the same database |
  | `/reader` vs `/writer` | – | different destinations: zero writes |

- two empty schemas in one database: replaying the first `init-tables` confirmation in the second issues zero DDL;
- only the visible properties table varies (split catalog): refused before any write;
- different roles resolving both relations to one schema: passes;
- an authority host vs a query host;
- two schemas in one database;
- reusing A's confirmation or saved plan on B fails before any DDL or other write;
- reader to writer on the same verified target succeeds;
- synthetic secrets are absent from every output channel.

### 3.13 JDBC namespace existence invariant

This invariant is finished in PR 33, v0.3.5. The [drop authorization](#drop-authorization) task later narrows which table drops count.

In `SqlCatalog`, a namespace exists while it has property rows **or** tables. Every retained (declared) namespace must stay listed, even when several update-only jobs run concurrently, since those need no window.

- **Rule:** if a plan **touches** a retained JDBC namespace (removes any of its properties, or performs an **authorized** drop of one of its tables) and the namespace has **no stored `exists` row**, the planner adds `exists=true` to a reviewed namespace update. That holds even if other properties are expected to remain.
  - **Which table drops count:** only authorized ones. Before the [drop authorization](#drop-authorization) task, that means `allow_drops` is set, checked before the plan is rendered or compared. From that task on, it means the drop is in the authorized executable change set. A candidate drop that ends up skipped (drops disabled) causes **no** namespace write.
  - **How presence is checked:** in the result of the public `load_namespace_properties`, **before** the tool filters out catalog-managed keys. PyIceberg limits that result to the logical catalog name and the namespace.
  - **Merging:** a property removal and a table drop in the same namespace produce **one** reviewed update.
  - **Where it lands:** for property removals, in the **same** `update_namespace_properties` call, which runs as one transaction in a single `Session`. For table drops, the planner **creates** that namespace update. Either way it runs in the namespace-update step, before table drops ([section 3.6](#36-preflight-order-and-outcomes) order).
- **In the plan:** the update is rendered through the existing `set_properties` serialization (`exists: "true"`), so saved-plan equality covers it and an old plan becomes stale.
- **`exists` stays catalog-managed:** it is refused in schema files and never sent to REST.
- **What it guarantees:** existence only. Conflicting declarations from concurrent jobs can still leave user properties to reconcile.

**Tests,** asserting catalog state before and after (not deletion-call counts):

- an empty namespace losing its last property;
- the final-table case: keep a namespace declared, remove its last table from the schema files, and authorize the table drop. The tool writes `exists=true` before it drops the table, the namespace stays listed, and the next plan shows no change;
- an existing `exists` row;
- **two jobs** removing different properties, both held after preflight and then released in each order;
- drops disabled, with a candidate table drop: **no** namespace update, and the table stays visible;
- an authorized property removal next to a skipped table drop: the namespace is still preserved;
- two catalogs sharing a namespace name: the sibling catalog's row is unchanged.

In each case the namespace stays listed. In the two-job case, failed updates are reported accurately.

**What a successful replan means:**

- **No skipped orphan:** user properties are as declared, and replanning shows no changes.
- **A skipped orphan:** the table stays and the skip is reported. A repeat run with unchanged inputs makes **zero writes** and proposes no further namespace update.
  - **Since v0.3.5:** the raw plan may still contain the candidate table drop.
  - **From the [drop authorization](#drop-authorization) task on:** the **executable change set** must be empty on replan.
- **Replay:** reusing the saved plan with drops enabled is refused as stale before any write. A saved plan can't gain wider deletion permission when it is replayed.

---

## 4. CI event matrix

**Paths,** under `src/iceberg_schema_evolution/` unless noted:

- `catalogs/**`, `plan/**`, `main.py`, `cli/**`
- `models.py`, `limits.py`, `compat.py`, the scope and report code
- repo root: `docker-entrypoint.sh`, `Dockerfile`, `pyproject.toml`, `uv.lock`, `.github/workflows/**`, `testsrc/**/e2e/**`

**The base jobs** are today's jobs, the JDBC e2e tests × Spark lines (`E2E_TARGETS=jdbc`), and the REST injected tests (in `task test`).

| Event | Required (`ci-ok`) | Optional |
|---|---|---|
| PR to `main`, before the [stable REST release](#stable-rest-release) | The base jobs | – |
| PR to `feat/reviewed-drops` (after [CI for the integration branch](#ci-for-the-integration-branch)) | The same rows as a PR to `main` | – |
| PR `feat/reviewed-drops` → `main` ([reviewed-drops release](#reviewed-drops-release)) | The same rows as a PR to `main` | – |
| PR to `beta/rest` | The base jobs + fixture newest and oldest (from the [REST backend](#rest-backend) task on) + polaris-newest (from the [Polaris support](#polaris-support) task on) | The rest of the full window matrix, and Lakekeeper and Nessie (from the [Lakekeeper and Nessie support](#lakekeeper-and-nessie-support) task on), when paths match |
| PR `beta/rest` → `main` ([stable REST release](#stable-rest-release)) | The base jobs + the full window matrix (it includes fixture newest and oldest, and polaris-newest) + Lakekeeper and Nessie | – |
| PR to `main`, after the [stable REST release](#stable-rest-release) | The base jobs + fixture newest and oldest + polaris-newest | The rest of the full window matrix, and Lakekeeper and Nessie, when paths match |
| PR with the label `all-catalogs` (from the [Lakekeeper and Nessie support](#lakekeeper-and-nessie-support) task on) | The rows of its base branch + Lakekeeper and Nessie | As for its base branch |
| Release push to `beta/**`, and to `main` before the [stable REST release](#stable-rest-release) | The same required rows as a PR to that branch, on the exact commit. `release` needs `ci-ok`. | – |
| Release push to `main`, from the merge of the [stable REST release](#stable-rest-release) on | The rows of a PR to `main` + Lakekeeper and Nessie, on the exact commit that ships. `release` needs `ci-ok`. | – |
| Weekly / dispatch | – | Every window end, Lakekeeper and Nessie. The canary: uncapped PyIceberg against fixture-oldest, plus the injected tests on the newest Requests and urllib3. |

- **`ci-ok`** takes an explicit list of required jobs.
- **The label `all-catalogs`.** From the [Lakekeeper and Nessie support](#lakekeeper-and-nessie-support) task on, `ci.yaml` also runs on the events `labeled` and `unlabeled`. Without them, a label on a PR that already passed starts no run. A change of any label starts the full CI, so that no run passes because it skipped the checks. The promotion PR and the release push do not depend on the label.
- **`feat/reviewed-drops` publishes nothing.** The release workflow runs only on pushes to `main`, `alpha/**` and `beta/**`.
- **Three kinds of REST tests:**
  - **Injected tests:** PyIceberg or the tool against a local server that gives a chosen answer. They run in `task test`.
  - **Container scripts:** PyIceberg against a real server (`task contract`). They record how the server behaves, so a recorded failure passes. They do not show that the tool works, and CI does not run them.
  - **Product tests:** the CLI against a real server (`E2E_TARGETS`). Only these show that the tool supports a catalog. The rows for the fixture, Polaris, Lakekeeper and Nessie in the table above are product tests.
- **The [beta CI](#beta-ci) task verifies:** a failing required row blocks `release`, as the reusable workflow's caller sees it; a skipped optional row leaves `ci-ok` green; a `main` → `beta/rest` merge; `semantic-release --noop`.
- **REST code** imports PyIceberg lazily. A test asserts that the JDBC path never imports `catalogs/target/rest`. Until the [PyIceberg range](#pyiceberg-range) change, the injected tests are skipped on the PyIceberg 0.10 rows. After it, they run on the lowest and on the locked rows, without a skip. The marker `contract` still keeps the container scripts out of `task test`.
- **Images** are pinned by digest, with a readable tag.
- **Measurement:** CI minutes, the slowest job and the flake rate, reported in three tasks: [drop authorization](#drop-authorization) (for the outcome-table runs), [REST backend](#rest-backend) and [Polaris support](#polaris-support).

---

## 5. Deferred

- **A release and window report,** read-only and bound to evidence.
- **Write PRs,** only after that report shows a recurring cost, with evidence bound to the digest, workflow, commit and result, a rule for overlapping windows, and test jobs that never get the token of the GitHub App that opens the PRs.
- **A stable catalog identity,** only if a user needs it. Prefer an ID that the server provides. The reserved `_schema_evolution*` prefix (PR 32, v0.3.4) stays free for it.
- **An operator flag that names allowed classes** for the properties of [section 3.7](#37-property-policy), only if a team asks to manage them with the tool. The flag belongs to the job definition, not to the schema files.
- **Backlog:** a `protect` list for objects that must never be dropped, an interactive picker that saves only selected drops into a plan, more implementations (Gravitino, Hive, Unity Catalog OSS), `aws`/SigV4 with Glue and S3 Tables (S3 Tables does not list an update of namespace properties, and a table drop needs a purge), the live suite with Databricks and Snowflake, `gcp`, `azure`, the `SPARK_LINES` lifecycle.
- **PyIceberg upgrade for the accepted risks:** when a release contains both fixes below, use it, with the rules of the [PyIceberg support policy](pyiceberg-support.md#future-upgrades). If a patch of the supported line has the fixes, raise the minimum. If a new minor line has them, move both bounds. In the same change, set the public property `py-io-impl` on the JDBC target catalog, because the second fix protects only the keys that the catalog sets. Then update "Accepted risks".
  - **A type check for the classes that properties name** ([PR 5104](https://github.com/apache/iceberg-python/pull/5104)). It was merged on 2026-12-30 and closed [issue 3932](https://github.com/apache/iceberg-python/issues/3932). An earlier proposal, [PR 3951](https://github.com/apache/iceberg-python/pull/3951), was closed without a merge on 2026-12-28. The fix reduces the accepted risk, but does not remove it:
    - The check runs after the import, so the top-level code of the named module still runs.
    - It does not check `auth.impl`. The tool refuses this key in its own configuration ([section 3.1](#31-trusted-configuration)), but a REST server can still set it in its configuration response. That part of the REST risk stays after both fixes.
  - **Priority of the catalog configuration over table properties** ([PR 3956](https://github.com/apache/iceberg-python/pull/3956)). It is merged.
  - **Status on 2026-12-30:** no release contains either fix. The latest release is 0.12.0.

## 6. Tasks

A finished task names its pull request (PR) and the first release that contains it. Each open task has a name, and the other sections link to it by that name.

### 6.1 Release criteria for stable REST

These criteria are normative. The [stable REST release](#stable-rest-release) must show each one.

| Condition | Evidence (a test or rehearsal named in this specification) |
|---|---|
| The destination that `apply` checks is identifiable, and its limit is documented | [Section 3.12](#312-jdbc-destination-description) JDBC destination tests (one shared case set for plan comparison, CLI confirmation and Docker confirmation). [Section 3.3](#33-destination-identity) tests: a declared table created again behind one route (zero writes, also when unchanged), two realms, identical labels, a copy at another route; reader → writer in the same catalog succeeds. The documented-limit cases are recorded as such. The plan shows the effective route fields ([section 3.2](#32-destinations-and-transport)). Apply compares the route, the scope, the object identities and the planned changes. It does not prove that two roles reach the same catalog; the operator checks both roles ([section 3.3](#33-destination-identity)). |
| Every destructive action is identifiable | **JDBC:** every cell of the outcome table in [section 2.2](#22-authorization), each as a unit, CLI and image test (unit tests in the [drop authorization](#drop-authorization) task, CLI and image runs in the [drop authorization](#drop-authorization), [destination and table identities](#destination-and-table-identities) and [exclusive window](#exclusive-window) tasks, all of them in the [reviewed-drops release](#reviewed-drops-release)); the namespace cases of [section 2.3](#23-branches-at-execution) ([section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved), and the [exclusive window](#exclusive-window) task); the report tests in [section 2.4](#24-the-destructive-change-report) (the [destructive-change report](#destructive-change-report) task). **REST:** every destructive request is refused with zero writes, and a removed column is a violation ([section 3.6](#36-preflight-order-and-outcomes) test: forbidden actions in both orders, zero mutations). The report shows the state of each drop ([section 2.4](#24-the-destructive-change-report) test: in a run that `authorize_plans()` accepts, the permitted drops of the report and the drops of the executable change set are the same). Successful REST deletion, views included, is proven in the [REST drops](#rest-drops) task, not in the stable REST release. |
| The systems configured to receive credentials are identifiable | Dry-run prints the catalog URI, the issuer and the effective catalog URI ([section 3.2](#32-destinations-and-transport) tests). [Section 3.4](#34-output-and-sensitive-data) secret-sentinel tests on every output channel. What the server does with the credentials is outside the tool ([Responsibilities](../security.md#responsibilities)). |
| Safe recovery from a lost response | [Section 3.6](#36-preflight-order-and-outcomes) tests: a lost commit response is `unknown`, the run stops, and it sends no further writes. If the catalog committed the update, a fresh dry-run shows no pending change for it. If not, a fresh dry-run shows the update again; an ambiguous success followed by a conflict stays `unknown`. |
| Supported combinations only | [Section 4](#4-ci-event-matrix), the row for the PR from `beta/rest` to `main`: the full matrix is required on that PR, Lakekeeper and Nessie included. The release push runs the product tests of all four servers on the commit that ships. |
| A namespace update is reported as it happened | [Section 3.6](#36-preflight-order-and-outcomes) tests: one for each cell of the outcome table. On each supported catalog, the second dry-run shows no change after a normal update, and after an update that the tool splits ([section 3.7](#37-property-policy) tests). One exception: an update with sets and removals on Polaris with `generic`. There, the second dry-run shows only the removals, and the dry-run after the next apply shows no change ([Polaris support](#polaris-support)). |
| Exclusivity procedure works | [Section 2.1](#21-phases) rehearsal: two competing jobs with recorded write intervals that don't overlap, for GitHub and Airflow |

### 6.2 Rules for every task

- **Source of the requirements.** Every open task uses this specification at a named commit.
- **Amendments.** Only a reviewed PR changes this specification. It is accepted for a defect that can be reproduced, for new compatibility evidence, for a change to the trust model, or for a change to the support policy. After that PR merges, each open task uses the new commit.
  - A change to the support policy is an explicit change to the compatibility or dependency support policy of the product. The owner of the product must approve it.
  - Such an amendment describes the affected users, the migration, the release classification, the compatibility evidence and the changes to the test matrix. It names each safeguard and each supported capability that changes.
- **PyIceberg versions in tests.** Until the [PyIceberg range](#pyiceberg-range) change, a task runs its tests on PyIceberg 0.10 and on the locked version. After it, a task runs them on the supported minimum and on the locked version. Finished tasks keep the versions of their original evidence.
- **Public API only:** the change uses no private PyIceberg name ([section 1](#1-design-summary)). The reviewer checks this.
- **Public text.** This rule covers branch names, commits, PR titles and descriptions, review comments, code, tests and docs.
  - Write for a reader who has only the repository and GitHub. State the problem, the change and the reason in words.
  - Name related work by its PR number or its issue number. If it has neither, describe it in words, for example "a later change will …".
  - A PR can link to this specification. Use the title of the section as the link text, not its number.
  - Start the PR description with the problem and the change. Follow [`.github/PULL_REQUEST_TEMPLATE.md`](../../.github/PULL_REQUEST_TEMPLATE.md) and [`CONTRIBUTING.md`](../../CONTRIBUTING.md).
- **Branch names.** Use `<type>/<short-description>`, with a Conventional Commits type, for example `fix/v1-partition-spec-evolution`. Use `beta/<topic>` only for a branch that publishes prereleases.
- **PR titles.** The type in the title must match the release that the change needs.
- **Done when:**
  - `ruff check` and `ruff format --check` pass;
  - `uv run task test` passes, with coverage ≥ 90.5;
  - the targeted e2e passes;
  - `AGENTS.md` and the docs that the task touches are updated;
  - every commit is conventional.

### 6.3 Order of work

| Step | Work |
|---|---|
| 1 | Finished: the corrections to JDBC namespace drops and table properties, and the security responsibilities ([section 6.4](#64-task-list), "Finished tasks") |
| 2 | Finished: the record of the fixture and Polaris, then of Lakekeeper and Nessie |
| 3 | Finished: the object names ([section 6.9](#69-names-that-pyiceberg-reads-as-another-object)). Then this specification, with the results of the record, and the [PyIceberg support policy](pyiceberg-support.md). |
| 4 | [Destructive-change report](#destructive-change-report). Then the reviewed drops: [CI for the integration branch](#ci-for-the-integration-branch), then [drop authorization](#drop-authorization), [destination and table identities](#destination-and-table-identities), [exclusive window](#exclusive-window), [read-only opening of JDBC catalogs](#read-only-opening-of-jdbc-catalogs) and, as the last part, [PyIceberg range](#pyiceberg-range) into `feat/reviewed-drops`, then one promotion PR as one breaking release ([reviewed-drops release](#reviewed-drops-release)) |
| 5 | [Backend preparation](#backend-preparation), [managed scope](#managed-scope), [beta CI](#beta-ci), [REST backend](#rest-backend), [Polaris support](#polaris-support), [Lakekeeper and Nessie support](#lakekeeper-and-nessie-support), [REST guide](#rest-guide), [stable REST release](#stable-rest-release) |
| 6 | [REST drops](#rest-drops) |

**Reviewed drops on the integration branch.**

1. The task [CI for the integration branch](#ci-for-the-integration-branch) adds `feat/reviewed-drops` to the CI triggers on `main`. The maintainer creates the branch from `main`.
2. Each of the five parts ([drop authorization](#drop-authorization), [destination and table identities](#destination-and-table-identities), [exclusive window](#exclusive-window), [read-only opening of JDBC catalogs](#read-only-opening-of-jdbc-catalogs), [PyIceberg range](#pyiceberg-range)) branches from `feat/reviewed-drops`, targets it, and gets its own review.
3. `feat/reviewed-drops` merges `main` after each main task.
4. The promotion PR takes `feat/reviewed-drops` to `main`. It is squash-merged as one `feat!:` commit, so it makes one breaking release. The [destructive-change report](#destructive-change-report) is not part of it. It goes to `main` first, as a separate breaking release.
5. The [drop authorization](#drop-authorization) task increases `PLAN_FILE_FORMAT_VERSION` once for the whole release. Later parts change the format without another increase, because only the promoted result is released. The [PyIceberg range](#pyiceberg-range) part does not change the format. The [destructive-change report](#destructive-change-report) has its own increase, because an earlier release contains it.

**One test across all parts.** In a run that `authorize_plans()` accepts, before any write, the permitted drops of the report, the approved drops and the executable drops are the same set. The approved actions and the executable actions are also the same set. A skipped drop is in the report, but not in these sets. In a run that `authorize_plans()` refuses, for example because of a blocked drop, the set of executable actions is empty and the tool makes zero writes. After a failure, the test checks the outcome of each action, and that no unapproved action ran. The [drop authorization](#drop-authorization) task adds the test, and each later part that changes the behavior extends it. It runs again on the final PyIceberg range.

**REST on the beta branch.** A task with the base `beta/rest` targets that branch, which merges `main` after each main task. The [stable REST release](#stable-rest-release) merges `beta/rest` into `main`.

### 6.4 Task list

#### Finished tasks

| Work | PR | Release | Result |
|---|---|---|---|
| Stop a namespace drop when a listing or a child drop fails | [31](https://github.com/marknorkin/iceberg-schema-evolution/pull/31) | v0.3.3 | A failed listing, or a failed child drop, makes **zero** `drop_namespace` calls, prints no success message for that namespace, keeps the parent's properties, and the apply exits **1**. SIGTERM still exits 143. |
| Reserve the `_schema_evolution*` prefix for later use by the tool ([section 5](#5-deferred)) | [32](https://github.com/marknorkin/iceberg-schema-evolution/pull/32) | v0.3.4 | Such a namespace is never planned, never dropped, and refused in schema files. With drops on, a plan never contains it, on PyIceberg 0.10 and 0.12. |
| Keep a declared JDBC namespace listed | [33](https://github.com/marknorkin/iceberg-schema-evolution/pull/33) | v0.3.5 | The invariant of [section 3.13](#313-jdbc-namespace-existence-invariant), with every case of that section, on PyIceberg 0.10 and 0.12. It uses the existing `set_properties` field: no new plan field, and no new plan format. |
| Document the responsibilities and the accepted risks | [34](https://github.com/marknorkin/iceberg-schema-evolution/pull/34) | v0.3.6 (first release that contains it) | [Responsibilities](../security.md#responsibilities) and [Accepted risks](../security.md#accepted-risks) in `docs/security.md` |
| Bind a namespace drop to the approved child tables | [36](https://github.com/marknorkin/iceberg-schema-evolution/pull/36) | v0.3.6 | [Section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved) |
| Refuse schema properties that load Python classes | [37](https://github.com/marknorkin/iceberg-schema-evolution/pull/37) | v0.3.7 | [Section 6.6](#66-refuse-schema-properties-that-load-python-classes) |
| Record how the fixture and Polaris behave with PyIceberg | [39](https://github.com/marknorkin/iceberg-schema-evolution/pull/39) | v0.3.9 (first release that contains it) | The [compatibility record](../catalogs/compatibility-record.md) and the container scripts. Every item of [section 6.7](#67-evidence-checklist-for-rest-servers) has evidence, and each point in [section 6.8](#68-points-that-needed-evidence-from-a-real-rest-server) has a result. |
| Record how Lakekeeper and Nessie behave with PyIceberg | [40](https://github.com/marknorkin/iceberg-schema-evolution/pull/40) | v0.3.9 (first release that contains it) | The same scripts on both servers, with the differences in the same record |
| Never drop another object because of its name | [44](https://github.com/marknorkin/iceberg-schema-evolution/pull/44) | v0.3.9 | [Section 6.9](#69-names-that-pyiceberg-reads-as-another-object) |

The rest of this section lists the open tasks. Each one also depends on this specification.

#### Destructive-change report

- **Base:** `main`. **Type:** `feat!:`. **Depends on:** [Section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved) (finished).
- **Scope:**
  - the destructive-change report ([section 2.4](#24-the-destructive-change-report)): the terminal report and the full Markdown report with `--report-out` / `REPORT_OUT`, with the header (target, schemas commit, plan digest), and the headline with the states;
  - the example workflow: the full report as an artifact next to the plan, a short summary and a link in the job summary, a stop before the approval gate if the report cannot be published, and the plan digest passed from the dry-run job to the apply job as a job output and compared before `apply`;
  - **the rule for sensitive properties of [section 3.4](#34-output-and-sensitive-data)** for schema files, diff, plan metadata, logs and report, on tables and on namespaces, the five refused properties, a `CREATE` and the desired state included. Add the limit for a `CREATE` to `docs/security.md`;
  - the errors for a malformed schema file ([section 3.4](#34-output-and-sensitive-data));
  - the upgrade guide: create `docs/upgrading.md`, with the affected users and the migration below. Later tasks extend this file.

  The drop rules don't change yet.
- **Release.** This is a breaking release of its own, before the [reviewed-drops release](#reviewed-drops-release). It keeps the PyIceberg range.

  | Affected users | What changes | Migration |
  |---|---|---|
  | A schema file sets a sensitive key on a table or a database, or one of the five refused properties on a database | The run exits 1 before Spark starts. Earlier releases accepted the file. | Remove the property from the file. Keep a secret in a secret store, and replace a secret that was in a schema file. If the value is not a secret, use another key. |
  | A target table or namespace has a sensitive key, or a target namespace has one of the five refused properties | The tool does not set, change or remove the property. Earlier releases removed it if no schema file declared it, except for the prefixes that the tool never removes ([section 3.7](#37-property-policy)). The value stays on the target after the property is removed from the file. | Change or remove it with another tool. |
  | Saved plans from an earlier release, and copies of their output | The new release refuses the old plan. An old plan file or log can hold the value of a sensitive property. | Run a new dry-run and review the new plan. Delete the old files, and replace each secret that they hold. |
  | A job relies on a stale plan after a change to a sensitive property | Such a change on the target does not make a plan stale any more. For a `CREATE`, the plan holds the number of sensitive properties. An added or removed one still makes the plan stale, but a change that keeps the number does not. | Do not use a stale plan as a signal for such a change. Use the same settings in the dry-run job and in the apply job. |
  | A script reads the console output | If the plan holds a change that the report covers, the report comes before all other changes. The text `DROP DETECTED` is gone: the report shows each drop as `DROP NAMESPACE`, `DROP TABLE` or `DROP COLUMN`. An error about a malformed file does not hold the statement. | Use the exit code. Remove each search for `DROP DETECTED`. Open the file at the position in the error. |
- **Acceptance:**
  - every [section 3.4](#34-output-and-sensitive-data) test for sensitive properties, on tables and on namespaces, except the tests of the checks after a write ([exclusive window](#exclusive-window), [REST backend](#rest-backend) and [REST drops](#rest-drops));
  - every [section 3.4](#34-output-and-sensitive-data) test for a malformed schema file;
  - `docs/upgrading.md` exists and holds each row of the table above. The README links to it. The release notes list each breaking change;
  - `PLAN_FILE_FORMAT_VERSION` increases, because the plan metadata no longer holds sensitive properties;
  - every [section 2.4](#24-the-destructive-change-report) test, on PyIceberg 0.10 and 0.12, the headline and the full `CREATE` and `UPDATE` details included, with these exceptions that later tasks own:
    - a namespace with views ([REST drops](#rest-drops));
    - the comparison of the permitted drops with the executable change set, and the headline of a refused direct apply ([drop authorization](#drop-authorization));
    - a table without a persistent UUID, as an orphan or with a removed column, is `blocked` ([destination and table identities](#destination-and-table-identities));
    - the [section 3.12](#312-jdbc-destination-description) description in the header ([destination and table identities](#destination-and-table-identities); until then, the header shows today's target identity);
  - the documentation says that until the [reviewed-drops release](#reviewed-drops-release), a direct `apply --allow-drops` works without a review;
  - a separate test runs a direct apply with a drop.

#### CI for the integration branch

- **Base:** `main`. **Type:** `ci:`. **Depends on:** nothing. It runs after the [destructive-change report](#destructive-change-report) ([section 6.3](#63-order-of-work)).
- **Scope:** the CI prerequisite for the reviewed drops. Add `feat/reviewed-drops` to the PR triggers in `ci.yaml`. The maintainer creates the branch.
- **Acceptance:** a PR to `feat/reviewed-drops` runs `ci-ok`. `test_workflows.py` covers the trigger.

#### Drop authorization

- **Base:** `feat/reviewed-drops`. **Type:** `feat!:`. **Depends on:** [Destructive-change report](#destructive-change-report), [CI for the integration branch](#ci-for-the-integration-branch), and two finished tasks: the reserved prefix (PR 32) and the namespace invariant (PR 33).
- **Scope** (authorization and execution):
  - the phases P-plan, P-check and P-exec;
  - `authorize_plans()` with the executable change set and the outcome table in [section 2.2](#22-authorization);
  - a saved plan is required for every destructive change;
  - the order ([section 3.6](#36-preflight-order-and-outcomes)) and the outcomes;
  - the staleness rules of [section 2.2](#22-authorization), including skipped orphans;
  - a **core-only `PropertyPolicy`**; authorization tested with a **supplied** scope object (the parsing of `--managed` comes in the [managed scope](#managed-scope) task);
  - the plan size check and the one format increase ([section 6.3](#63-order-of-work));
  - the test across all parts ([section 6.3](#63-order-of-work)).
- **Acceptance:**
  - zero writes in both orders, forbidden action last;
  - `--allow-drops` without a saved plan: a direct apply with a drop is refused, zero writes; creates and updates alone still apply;
  - read-only role: `dry-run --plan-out` succeeds;
  - stale saved apply: zero writes;
  - every cell of the outcome table in [section 2.2](#22-authorization) as a unit test with supplied inputs, plus one CLI run and one image run per cell that needs no window, except the blocked table and the blocked column ([destination and table identities](#destination-and-table-identities)). The PR records the CI cost of those runs;
  - a new child and a changed property in a skipped namespace keep the saved plan valid; a changed scope, `--allow-drops` value or executed action makes it stale;
  - skipped orphan with drops disabled: the replan's executable change set is empty, and a second run makes zero writes ([section 3.13](#313-jdbc-namespace-existence-invariant));
  - JDBC creates of partitioned, sorted v1 and v2 tables show no diff;
  - plan size: exactly 64 MiB encoded is accepted, one byte over is refused, and the previous file is kept;
  - the [section 2.4](#24-the-destructive-change-report) test that the [destructive-change report](#destructive-change-report) task leaves open: the comparison of the permitted drops with the executable change set, in an accepted run, in a run without `--allow-drops`, and in a run that is refused because of a blocked drop;
  - a direct apply that is refused because of a drop: the report shows the drop as `permitted` and says that nothing is applied ([section 2.4](#24-the-destructive-change-report));
  - the exit codes that the README promises stay the same: 0 for a skipped drop, 143 for SIGTERM.

#### Destination and table identities

- **Base:** `feat/reviewed-drops`. **Type:** `feat!:`. **Depends on:** [drop authorization](#drop-authorization).
- **Scope:**
  - `jdbc_destination()` ([section 3.12](#312-jdbc-destination-description)) for the plan identity. This closes the gap in the released plan file, which does not hold a host or a schema that the URI query selects;
  - the UUIDs in the plan ([section 2.2](#22-authorization), [section 3.3](#33-destination-identity)): updated, dropped and unchanged declared tables;
  - the rule for v1 tables without a persistent UUID.
- **Acceptance:**
  - every [section 3.12](#312-jdbc-destination-description) case except the `catalog init-tables` confirmation cases, which the [read-only opening of JDBC catalogs](#read-only-opening-of-jdbc-catalogs) task owns. Unit tests of `jdbc_destination()` use supplied inputs;
  - a standalone orphan `sales.old` in a declared namespace, created again with the same name and schema after the plan was saved, with an unrelated update in the run: zero writes. The same with drops disabled: the skipped orphan does not make the plan stale;
  - v1 without `table-uuid`, on PyIceberg 0.10 and 0.12: inspection allowed; an unchanged table does not block a plan; a UUID that appears or disappears makes the plan stale; an update or a drop of it is refused. v1 with the field and v2 work;
  - the [section 3.3](#33-destination-identity) tests that apply to JDBC: a declared table created again behind one route (zero writes, also when unchanged); a registered copy and a catalog without declared tables (documented limit); reader to writer passes;
  - synthetic secrets are absent from every output channel;
  - the [section 2.4](#24-the-destructive-change-report) test that the [destructive-change report](#destructive-change-report) task leaves open: the report header shows the [section 3.12](#312-jdbc-destination-description) description;
  - an orphan table without a persistent UUID, and a removed column in such a table, with `--allow-drops`: the report shows them as `blocked` ([section 2.4](#24-the-destructive-change-report)). Test both also once through the CLI and once in the image ([section 2.2](#22-authorization)).

#### Exclusive window

- **Base:** `feat/reviewed-drops`. **Type:** `feat!:`. **Depends on:** [destination and table identities](#destination-and-table-identities), and [section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved) (finished).
- **Scope** (checks before each drop, and the window):
  - the check of each table immediately before its drop (UUID and metadata location captured at P-check);
  - `--exclusive-window`, required for every name-based delete, with `window_required` in the plan;
  - the operator procedure for the window ([section 2.1](#21-phases)), and the statement that the tool cannot check it and that a CI job must not set it permanently;
  - the JDBC part of the namespace rules ([section 2.3](#23-branches-at-execution) step 6, [section 3.11](#311-namespace-inventory)): the check after the drop and the warning about hidden views.
- **Acceptance:**
  - a child replaced after P-check: zero delete calls on the replacement and on its parent; the earlier commits are reported;
  - **no `--exclusive-window`:** a saved plan with a table or namespace drop is refused in P-check, zero writes;
  - a read-only planner without the flag, then apply with it and without it;
  - window rehearsal on GitHub Actions and on Airflow: on each platform, two competing jobs, write intervals that don't overlap (recorded);
  - JDBC 0.12 with a hidden view row, with a user property, with `exists` as the only stored property, and without stored properties: `partially applied`, `partially applied` and `rejected`, exit 1, child drops reported separately ([section 2.3](#23-branches-at-execution) step 6);
  - the same case with a sensitive property as the only stored property: `partially applied`, exit 1. The output shows neither its key nor its value ([section 3.4](#34-output-and-sensitive-data));
  - the separate checks before and after a namespace drop ([section 2.3](#23-branches-at-execution) steps 5 and 6);
  - case 11 of [section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved) repeated: JDBC, one table, no stored properties: the child listing raises `NoSuchNamespaceError`, the drop is recorded as complete, `drop_namespace` is not called, and the next dry-run shows no change;
  - a run with two namespaces, one without stored properties and one with them: the dropped children are counted for each namespace separately;
  - the [section 3.13](#313-jdbc-namespace-existence-invariant) final-table case repeated through the CLI and the image;
  - the CLI and image runs of the [section 2.2](#22-authorization) outcome-table cells that need `--exclusive-window`.

#### Read-only opening of JDBC catalogs

- **Base:** `feat/reviewed-drops`. **Type:** `feat!:`. **Depends on:** [destination and table identities](#destination-and-table-identities).
- **Scope:** open JDBC without writes ([section 3.10](#310-opening-the-target-without-writing-jdbc)), `catalog init-tables` with its confirmation ([section 3.10](#310-opening-the-target-without-writing-jdbc)) and its Docker dispatch ([section 3.9](#39-docker-entrypoint)), and the catalog-table states. Document which schema version each PyIceberg release creates, in the README and in the compatibility record ([section 3.10](#310-opening-the-target-without-writing-jdbc)).
- **Acceptance:**
  - every [section 3.10](#310-opening-the-target-without-writing-jdbc) case: zero target DDL, no new file, including the implicit `schema_version: v1` case;
  - `catalog init-tables`: confirmation, cancellation, exit without evolution, in the CLI and in Docker; it reports the schema version (v0 on PyIceberg 0.10, v1 on 0.12; after the [PyIceberg range](#pyiceberg-range) change, v1);
  - two catalogs in one JDBC database give distinct fingerprints;
  - the [section 3.12](#312-jdbc-destination-description) `catalog init-tables` cases that the [destination and table identities](#destination-and-table-identities) task leaves open: two empty schemas in one database (a replayed confirmation issues zero DDL), and A's confirmation used on B.

#### PyIceberg range

- **Base:** `feat/reviewed-drops`. **Type:** `feat(deps)!:`. **Depends on:** [drop authorization](#drop-authorization), [destination and table identities](#destination-and-table-identities), [exclusive window](#exclusive-window), [read-only opening of JDBC catalogs](#read-only-opening-of-jdbc-catalogs), and the [comparison of the clients](pyiceberg-support.md#verify-the-client-transition).
- **Scope:** the package range `>=0.12.0,<0.13`, the lock, and the tests and documentation of the [package change](pyiceberg-support.md#change-the-package-and-tests). The documentation is `docs/versioning.md`, the README, `docs/security.md`, `AGENTS.md`, the dependency comments, and a new part of `docs/upgrading.md` about this change. It is the last part before the promotion.
- **Acceptance:**
  - every criterion of the [package change](pyiceberg-support.md#change-the-package-and-tests);
  - the tests for objects that cannot be read, missing UUIDs, ambiguous names and concurrent changes stay. Only an expectation that needs an old client goes;
  - the pinned settings of [section 3.10](#310-opening-the-target-without-writing-jdbc) stay. A v0 catalog and a v1 catalog with a view open without a schema change;
  - the hidden-view cases of the [exclusive window](#exclusive-window) task pass again on the final range, `exists` as the only stored property included;
  - the plan file has the same content and the same format version as before this change.

#### Reviewed-drops release

- **Base:** `feat/reviewed-drops` → `main`. **Type:** `feat!:`. **Depends on:** [drop authorization](#drop-authorization), [destination and table identities](#destination-and-table-identities), [exclusive window](#exclusive-window), [read-only opening of JDBC catalogs](#read-only-opening-of-jdbc-catalogs), [PyIceberg range](#pyiceberg-range).
- **Scope:**
  - promote the five parts to `main` as one breaking release ([section 6.3](#63-order-of-work));
  - complete the upgrade guide `docs/upgrading.md` for existing jobs. The [destructive-change report](#destructive-change-report) task creates the file, and the [PyIceberg range](#pyiceberg-range) task adds the part about the PyIceberg range. This task adds the rest: a saved plan for drops, `--exclusive-window`, `catalog init-tables`, the new plan format, and the new PyIceberg range: separate installation, dependency conflicts, hidden views and new saved plans;
  - update `docs/security.md`: "Responsibilities" ([section 1](#1-design-summary)), and replace "No SQL is ever sent to the target" with the rule of [section 1](#1-design-summary) that separates read-only inspection from writes;
  - update `docs/architecture.md`, the README and the example workflow.
- **Acceptance:**
  - the test across all parts passes;
  - the full matrix passes: every [section 2.2](#22-authorization) outcome-table cell as a unit, CLI and image test, and every [section 3.12](#312-jdbc-destination-description) case;
  - case 11 of [section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved) and the run with two namespaces of the [exclusive window](#exclusive-window) task pass again;
  - the full CI passes on the promotion commit, with the final PyIceberg range;
  - the [qualification checks](pyiceberg-support.md#qualification-checks) of the PyIceberg support policy pass, and the PR holds the written assessment of urllib3 2.8.1;
  - the upgrade guide, `security.md`, `architecture.md`, the README and the example workflow show the reviewed flow;
  - the release notes list each breaking change, the end of support for PyIceberg 0.10 and 0.11 included.

#### Backend preparation

- **Base:** `main`. **Type:** `refactor:` + `fix:` / `feat:`. **Depends on:** [reviewed-drops release](#reviewed-drops-release).
- **Scope:**
  - `cli/entry.py`, lazy imports and `limits.py` ([section 3.1](#31-trusted-configuration));
  - `ResolvedTarget`: one object with the settings of the target after the tool has read all sources, for either backend. The later stages use it, and do not read the arguments or the environment again ([section 3.1](#31-trusted-configuration), "The snapshot");
  - the `CatalogProfile` dataclass added to the `PropertyPolicy` of the [drop authorization](#drop-authorization) task, with `generic` ([section 3.7](#37-property-policy));
  - `support.py`: the list of supported versions for each REST server ([section 1](#1-design-summary), "Versions"). The tests and the documentation use it. The tool never checks the version of a server with it;
  - the first part of the product tests ([section 4](#4-ci-event-matrix)): `E2E_TARGETS`, which selects the servers, the shared code that starts a server and runs the CLI against it, and a minimal REST fixture;
  - the local staging catalog constructed directly ([section 3.1](#31-trusted-configuration));
  - `requests` declared as a dependency (the tool catches its exceptions);
  - the first PyIceberg import inside the shared error handler ([section 3.1](#31-trusted-configuration)).
- **Acceptance:**
  - JDBC unchanged;
  - fresh-process tests;
  - a `~/.pyiceberg.yaml` and `PYICEBERG_*` vars with competing values do not change the effective settings of local staging;
  - a malformed implicit file with a synthetic sentinel, with debug logs on: exit 2, the sentinel is absent from every output channel, no traceback, no connection and no JVM.

#### Managed scope

- **Base:** `main`. **Type:** `feat:`. **Depends on:** [reviewed-drops release](#reviewed-drops-release).
- **Scope** ([section 2.2](#22-authorization), step 1): `--managed` / `MANAGED`, the name filter before loading, the scope in the saved plan. The REST default (declared namespaces) comes with the [REST backend](#rest-backend).
- **Acceptance:**
  - a shared catalog with another team's namespaces and tables, on the supported minimum of PyIceberg and on the locked version: they are never loaded, shown or recorded. An access error on one of them doesn't fail the run. A change to one of them doesn't make a saved plan stale. A changed `--managed` value does;
  - without `--managed`, JDBC is unchanged;
  - every row of the pattern table, and each refused form;
  - a declared table or namespace outside `--managed`: exit 1 before Spark starts;
  - a namespace in scope only through its tables: its user properties are never changed, and a missing one fails planning;
  - `PLAN_FILE_FORMAT_VERSION` increases, because the plan file now holds the scope.

#### Beta CI

- **Base:** `main`. **Type:** `ci:`. **Depends on:** [Backend preparation](#backend-preparation).
- **Scope:** CI for the beta branch, `ci-ok` with an explicit required list, the promotion row, the rule for the release push, rehearsals (failure as seen by the caller).
- **Acceptance:** the rehearsals of [section 4](#4-ci-event-matrix) are recorded.

#### REST backend

- **Base:** `beta/rest`. **Type:** `feat:`. **Depends on:** [beta CI](#beta-ci), [managed scope](#managed-scope), and the record of the fixture and Polaris (PR 39).
- **Scope:**
  - the REST backend, [section 3.1](#31-trusted-configuration)–[section 3.11](#311-namespace-inventory) ([section 3.10](#310-opening-the-target-without-writing-jdbc) and [section 3.12](#312-jdbc-destination-description) are JDBC), and fixture evidence;
  - the anonymous `noop` mapping, and the token of a table ([section 3.2](#32-destinations-and-transport)) in "Accepted risks" of `docs/security.md`;
  - the identities of [section 2.2](#22-authorization) and [section 3.3](#33-destination-identity) for REST;
  - the REST isolation test, then the warning instead of the refusal ([section 3.1](#31-trusted-configuration));
  - the rules of [section 3.2](#32-destinations-and-transport) for other backends' options, retries, order and expired tokens;
  - the kept keys and the namespace `location` rules, the declared `location` included ([section 3.7](#37-property-policy));
  - the namespace property update with its check ([section 3.6](#36-preflight-order-and-outcomes));
  - the format version of a create ([section 3.8](#38-format-version-rule));
  - the check of the effective route, the realm included ([section 3.2](#32-destinations-and-transport)), and the realm in the saved plan ([section 3.3](#33-destination-identity));
  - a create with `format-version=1` in the container scripts, run on every pinned server. If a server does not create v1, its profile does not list 1.

  Drops are refused.
- **Acceptance:**
  - every [section 3](#3-rest-backend-spec) test, with these exceptions that later tasks own:
    - the REST drop tests of views and namespaces in [section 3.11](#311-namespace-inventory) ([REST drops](#rest-drops));
    - the [section 3.6](#36-preflight-order-and-outcomes) tests that drop a namespace or check a table again before its drop ([REST drops](#rest-drops));
    - the [section 3.4](#34-output-and-sensitive-data) test of the check after a namespace drop ([REST drops](#rest-drops));
    - the two realm tests of [section 3.3](#33-destination-identity) that need the `polaris` profile ([Polaris support](#polaris-support));
    - the Polaris cases of [section 3.6](#36-preflight-order-and-outcomes) and [section 3.7](#37-property-policy) ([Polaris support](#polaris-support));
    - the Lakekeeper and Nessie cases of [section 3.6](#36-preflight-order-and-outcomes), [section 3.7](#37-property-policy) and [section 3.8](#38-format-version-rule) ([Lakekeeper and Nessie support](#lakekeeper-and-nessie-support));
  - the [section 3.1](#31-trusted-configuration) malformed-file test passes after the REST warning is enabled;
  - `PLAN_FILE_FORMAT_VERSION` increases, because the plan file now holds the REST route with the realm, and the profile;
  - every realm test of [section 3.3](#33-destination-identity) with `generic` passes on injected answers;
  - the tests of namespace names on REST ([section 2.2](#22-authorization)) that this task owns: injected and on the fixture, with the results in the record;
  - a removed column comment, against the fixture: the stored comment is empty, and the second dry-run shows no change;
  - the [section 3.6](#36-preflight-order-and-outcomes) tests of a sensitive and of an ordinary property that change outside a namespace update;
  - the default scope: undeclared namespaces are not loaded, shown or recorded;
  - the shared-catalog cases of the [managed scope](#managed-scope) task on the fixture, a 403 on an out-of-scope namespace included;
  - a second dry-run converges with the default profile against the fixture;
  - mutate each refusal that the task adds, and confirm that a test fails;
  - the window rehearsal on REST.

#### Polaris support

- **Base:** `beta/rest`. **Type:** `test:` + `fix:`. **Depends on:** [REST backend](#rest-backend).
- **Scope:** the Polaris profile, the mandatory realm of the profile ([section 3.3](#33-destination-identity)), the split of a namespace update ([section 3.6](#36-preflight-order-and-outcomes)), a separate issuer, RBAC (role-based access control) errors, identity tests ([section 3.3](#33-destination-identity)). Add the evidence for `needs_realm` to the [compatibility record](../catalogs/compatibility-record.md).
- **Acceptance:**
  - the suite is green;
  - the realm tests of [section 3.3](#33-destination-identity) with the `polaris` profile: two real realms with the same warehouse, a missing header, and a deployment with one realm;
  - repeat the `generic` realm tests that supply a configured realm. With no configured realm, the `polaris` profile exits 2 before any connection;
  - if this task changes what the plan file holds, `PLAN_FILE_FORMAT_VERSION` increases;
  - a normal update converges with both profiles: the second dry-run shows no change. A removed column comment converges in the same way;
  - the tests of namespace names ([section 2.2](#22-authorization)) on Polaris, with the results in the record;
  - a namespace update with sets and removals:
    - with `polaris`, the tool sends two requests, and the second dry-run shows no change;
    - with `generic`, Polaris applies the sets and answers 409, so the first run is `partially applied`, exit 1. The next dry-run shows only the removals. After the next apply, a dry-run shows no change;
  - no vendor `xfail` on safety tests.

#### Lakekeeper and Nessie support

- **Base:** `beta/rest`. **Type:** `feat:`. **Depends on:** [Polaris support](#polaris-support).
- **Scope:** the two profiles ([section 3.7](#37-property-policy)), and the product tests of the [REST backend](#rest-backend) on both servers, with the containers of the container scripts, the label `all-catalogs`, and the two rows of [section 4](#4-ci-event-matrix) for these servers. Add the events `labeled` and `unlabeled` to `ci.yaml` ([section 4](#4-ci-event-matrix)).
- **Acceptance:**
  - the product tests of the [REST backend](#rest-backend) pass on both servers;
  - a second dry-run converges with the profile of the server, also after a removed column comment;
  - the tests of namespace names ([section 2.2](#22-authorization)) on both servers, with the results in the record;
  - the [section 3.7](#37-property-policy) cases of both profiles: a fixed `location` on Lakekeeper, the server-owned keys, `gc.enabled`, and a commit to another table on Nessie;
  - a namespace update on Lakekeeper with sets and removals is `applied`, exit 0;
  - no `xfail` on safety tests;
  - the [section 3.8](#38-format-version-rule) cases on Nessie;
  - with `generic` on Lakekeeper, the ignored removal is `unknown`, exit 1;
  - a failing Lakekeeper job, and a failing Nessie job, each block `ci-ok` on a PR with the label, on the PR to `main`, and on a release push to `main` (rehearsed without a release);
  - on an ordinary PR without the label, `ci-ok` stays green when one of these jobs fails. The label is then added to that PR without a new commit: CI starts, and the failing job blocks `ci-ok`;
  - the promotion PR and the release push block without the label;
  - the PR records the CI time that the two servers add.

#### REST guide

- **Base:** `beta/rest`. **Type:** `docs:`. **Depends on:** [Lakekeeper and Nessie support](#lakekeeper-and-nessie-support).
- **Scope:** the documentation of:
  - `--exclusive-window`: it must exclude **all** writers, including this tool's other jobs; platform recipes for GitHub Actions and Airflow; what happens without it; the tool cannot check it;
  - the identity limit of [section 3.3](#33-destination-identity): the operator checks both roles; a different `warehouse` per environment;
  - the extra keys of an unknown server, the profile to use for each catalog and the differences between servers ([section 3.7](#37-property-policy));
  - the atomicity of each kind of change ([section 1](#1-design-summary)). Correct `docs/architecture.md`, which promises an "Atomic Update per Object (DB/Table)", and "Transactional Execution" in the README, which does not exclude a namespace update on REST;
  - the CI job timeout ([section 3.2](#32-destinations-and-transport)). Also set `timeout-minutes` in `examples/github-actions/deploy-schemas.yaml`;
  - the limit of `--max-format-version` ([section 3.8](#38-format-version-rule));
  - the responsibilities ([section 1](#1-design-summary)), the non-goals ([section 1.1](#11-non-goals)), and the [section 2.2](#22-authorization) outcome tables.
- **Acceptance:** every flag and env var is documented.

#### Stable REST release

- **Base:** `beta/rest` → `main`. **Type:** `feat:`. **Depends on:** [REST guide](#rest-guide).
- **Scope:** the stable release, which demonstrates every condition of [section 6.1](#61-release-criteria-for-stable-rest):
  - the full matrix is required;
  - a built-image dry-run and saved-plan apply against Polaris with separate roles;
  - the identity rehearsal: (1) a copy at another route is refused with zero writes; (2) a catalog behind the same route where a declared table was created again: zero writes; (3) a documented-limit case is recorded as such.
- **Acceptance:** the release criteria are demonstrated. The product tests of all four servers pass on the PR and on the commit that ships.

#### REST drops

- **Base:** `main`. **Type:** `feat:`. **Depends on:** [stable REST release](#stable-rest-release), [reviewed-drops release](#reviewed-drops-release).
- **Scope:** enable drops on REST: the [section 2](#2-destructive-changes) rules, the checks before each drop, and the namespace inventory on REST with the public `list_views`, `load_view` and `drop_view` ([section 2.3](#23-branches-at-execution), [section 3.11](#311-namespace-inventory)). Each view is recorded with its name, UUID and version. The task also adds the profile fields `lists_views` and `proven_name_characters`, the warning for an untested server, and the refusal for namespace names that need URL encoding ([section 2.2](#22-authorization)).
- **Acceptance:**
  - **every cell of the [section 2.2](#22-authorization) outcome table shows its specified outcome** on the fixture, Polaris, Lakekeeper and Nessie. Deletion succeeds only for eligible cases. Drops disabled, a stale saved plan and a refused namespace keep their skip or refusal, with zero deletes;
  - the [section 2.3](#23-branches-at-execution) namespace cases: a namespace with tables and views, one with only views, one that shows nothing, a view that changed after the review (stale), a view replaced after P-check (stop before its drop), a 409 for a remaining view (`rejected`, exit 1);
  - the [section 3.11](#311-namespace-inventory) REST cases and the [section 3.6](#36-preflight-order-and-outcomes) drop tests, including those that the [REST backend](#rest-backend) task leaves open;
  - a standalone orphan table replaced after the plan was saved, with an unrelated update: zero writes; with drops disabled, the skipped orphan does not make the plan stale;
  - the [section 2.4](#24-the-destructive-change-report) test that the [destructive-change report](#destructive-change-report) task leaves open: a namespace with views in the report;
  - a view in the headline: it counts in the total and has the state of its namespace. A listed view that cannot be loaded makes the namespace `blocked`;
  - a namespace that is still listed after its drop and has lost only a sensitive property: `partially applied`, exit 1. The output shows neither its key nor its value ([section 3.4](#34-output-and-sensitive-data));
  - the tests of namespace names ([section 2.2](#22-authorization)) that this task owns. Each server has a recorded result for each character. A name with a character that `proven_name_characters` does not list is refused with zero writes. Test this with `#` and `+`, with a name that mixes a proven and an unproven character, and with `generic` on the fixture for a character that works there;
  - `PLAN_FILE_FORMAT_VERSION` increases, because the plan file now holds views;
  - REST drop paths are unreachable before this change;
  - the PR has the label `all-catalogs`, and the product tests of all four servers pass on the PR and on the commit that ships.

### 6.5 Bind a namespace drop to the objects that the reviewer approved

**Status:** finished in [PR 36](https://github.com/marknorkin/iceberg-schema-evolution/pull/36), v0.3.6.

**Context.** Before v0.3.6, the plan and the saved plan showed only the name of a dropped namespace. The apply listed the children again and dropped all of them. So it could drop a table that was added after the review. On PyIceberg 0.10.0 with a JDBC catalog, it could also drop a view.

**Requirements.**

- The planner receives the value of `--allow-drops`.
- The planner lists the children of the namespace and loads each one. The dry-run output shows them.
- With `--allow-drops`, the `DROP` entry holds the name and the persistent UUID of each child, sorted by full name.
- Without `--allow-drops`, the run skips the namespace. The `DROP` entry then holds no children, so a new table in a skipped namespace does not make the saved plan stale. A child that cannot be read gives a warning.
- With `--allow-drops`, a child that cannot be read, or that has no persistent UUID, refuses the drop. The tool saves no plan, and the apply makes zero writes. An empty UUID cannot show that a table was replaced.
- Before the first write of the run, the apply compares the children with the plan. It then drops only those children.
- On JDBC, a namespace without stored properties disappears with its last table. If the final `drop_namespace` raises `NoSuchNamespaceError`, the drop is complete, but only if this run dropped all planned children of that namespace, and there was at least one. A failed listing or a failed child drop is still a failure. A namespace that is missing before the first write makes the plan stale.
- After a failure, the report lists each child that was dropped, and names the namespace as failed.
- `PLAN_FILE_FORMAT_VERSION` increases. An older saved plan is refused with the existing message.

**Not in scope.** The check immediately before each drop, the listing of views, the check after the namespace drop, and `--exclusive-window`. These come with the [exclusive window](#exclusive-window) and [REST drops](#rest-drops) tasks.

**Acceptance criteria,** on PyIceberg 0.10 and 0.12. In cases 2, 3, 5 and 6, add an unrelated table update to the run, and check that it is not applied.

| # | Given | Then |
|---|---|---|
| 1 | A namespace with two tables is removed from the schema files | The dry-run lists both tables. With `--allow-drops`, the saved plan also has their UUIDs. |
| 2 | A table is added, removed, or recreated under the same name after the plan was saved | `apply --plan` exits 1 as stale, with zero writes. |
| 3 | A direct apply with `--allow-drops`, and a table that appears after planning and before the check | Exit 1, with zero writes. |
| 4 | A table `late` appears after the tool dropped `orders` | `late` and the namespace stay. The report lists `orders` as dropped and the namespace as failed. Exit 1. |
| 5 | PyIceberg 0.10, `--allow-drops`, and a namespace with a view, with and without a table | Exit 1, with zero writes. The error names the child. The view, the table and the namespace properties stay. Test a direct and a saved apply. For the saved apply, save a valid plan first, and then add the view. |
| 6 | `--allow-drops`, and a v1 child without a persistent UUID | `dry-run --plan-out` and both kinds of apply exit 1, with zero writes. The error names the child. A dry-run without `--plan-out` shows the problem. For the saved apply, save a valid plan first, and then replace the child. |
| 7 | Cases 5 and 6 without `--allow-drops`, with an unrelated update | The drop is skipped with a warning, the update is applied, and the run exits 0. |
| 8 | Without `--allow-drops`, a table is added to the skipped namespace after the plan was saved | The saved plan is still valid. |
| 9 | A namespace that shows no children | The output says "no tables are visible". After approval, the drop succeeds, as before. |
| 10 | Nothing changed since the review | `apply --plan` drops exactly the listed tables and the namespace. |
| 11 | JDBC, and a namespace with one table and no stored properties | The table and the namespace are gone, and the run reports success. The next dry-run shows no change. |
| 12 | `list_tables` returns the same children in the opposite order | The bytes of the saved plan are identical. |
| 13 | A saved plan in the older format | Refused before Spark starts. |

**Known limits.** On PyIceberg 0.12, the tool cannot see a view on JDBC. The view stays, but the namespace loses its properties. The tool does not detect a table that another job replaces after the check. The [exclusive window](#exclusive-window) task closes this.

**Documentation.** The README, `docs/security.md` and `AGENTS.md` describe what the saved plan binds, and the known limit. With a release before v0.3.6, do not drop a namespace with the tool if it can hold a view, or if another job can add an object. On PyIceberg 0.10.0, these releases also delete the view of a namespace that holds only that view, so dropping the tables first is not enough.

### 6.6 Refuse schema properties that load Python classes

**Status:** finished in [PR 37](https://github.com/marknorkin/iceberg-schema-evolution/pull/37), v0.3.7. This section records what that PR changed, for tables. The [destructive-change report](#destructive-change-report) task extends the rule to namespaces, and keeps the five properties out of the plan file and the output ([section 3.4](#34-output-and-sensitive-data)).

**Context.** PyIceberg reads some table properties as names of Python classes and imports them in the process of the tool. Before v0.3.7, the author of a schema file could set them, so code could load in a dry-run before a review.

**Requirements.**

- One shared set in `models.py` holds the refused properties: `py-io-impl`, `write.py-location-provider.impl` and `s3.retry-strategy-impl`. The SQL loader, the YAML loader and the property diff use it, and ignore case.
- The loaders refuse these properties, as they refuse `owner`.
- The same applies to `s3.endpoint` and `s3.proxy-uri`. All 5 criteria below cover all five properties. For criterion 2, the error names `--s3-endpoint` for `s3.endpoint`, and the PyIceberg catalog configuration (`.pyiceberg.yaml`) or the network level for `s3.proxy-uri`.
- The diff never sets, changes or removes them on the target.

**Not in scope.** An operator flag that allows named classes ([section 5](#5-deferred)). A property that is set directly on the target table. PyIceberg still reads it there, and `docs/security.md` lists that under [Accepted risks](../security.md#accepted-risks).

**Acceptance criteria.**

| # | Given | Then |
|---|---|---|
| 1 | Each property in a SQL file and in a YAML file, in lower case and in mixed case | Exit 1 before Spark starts. No class is imported, and the target is not read. One exception: the oldest supported sqlglot does not decode an escape in a key. The tool then refuses the key after Spark starts, but before the statement runs and before it reads a namespace, a table or a view of the target. On REST, discovery and login can already have occurred. |
| 2 | The error in case 1 | It names the table and the property. For `py-io-impl` and `s3.retry-strategy-impl`, it says to use the configuration of the catalog. For the location provider, it says to set the property on the table with another tool. |
| 3 | An ordinary property, such as `team` | Accepted in both formats. |
| 4 | A target table that has these properties, and a schema file that does not | The dry-run shows no change for them. |
| 5 | Case 4, with an unrelated update | The update is applied, and the values of all five properties stay the same. |

**Documentation.** The README and `docs/security.md` list the properties, with the reason and the alternative.

### 6.7 Evidence checklist for REST servers

Every item has evidence in the [checklist of the record](../catalogs/compatibility-record.md#checklist).

1. The public `RestCatalog` class alone runs every operation in [section 1](#1-design-summary), `list_views`, `load_view` and `drop_view` included, with no private name.
2. Both OAuth flows, a separate issuer and a same-host issuer. A token refresh across a long pause. The public exception for a credential that the server rejects.
3. The effective URI, `prefix` and `warehouse` are readable from the public attributes.
4. The [section 3.5](#35-storage-access) storage tests.
5. Delegation header forms accepted per target.
6. Old fixture tags with `add-schema` without `last-column-id` (sets the floor).
7. v3 target behaviour.
8. Namespace properties absent, null, empty, and 406 on update.
9. Endpoints missing or denied.
10. Forced multi-page listings and identifier shapes.
11. Sort update vs create.
12. The keys that each server adds to namespaces and tables, a namespace `location` included ([section 3.7](#37-property-policy)).
13. `delete-after-commit` cleanup.
14. `none` → `noop` sends no `Authorization` header, as long as the server sends no table token.
15. What each server changes in a created table (properties, defaults).
16. The public exception that each kind of failure raises ([section 3.6](#36-preflight-order-and-outcomes)), and the HTTP status that it shows for 401, 403, 409, 429 and 503 ([section 3.2](#32-destinations-and-transport)).
17. Views on each server: the list, load and drop of a view, each one separately. Does `list_views` show the views (`lists_views`)? Does the server refuse to drop a namespace that still holds a view, or does it delete the view?
18. The REST view cases of [section 3.11](#311-namespace-inventory): an empty listing, pagination, 403.

### 6.8 Points that needed evidence from a real REST server

All of them have a result in the [compatibility record](../catalogs/compatibility-record.md). No point is open.

| Point | Result | Where this specification uses it |
|---|---|---|
| The form of the delegation header | An empty value | [Section 3.5](#35-storage-access) |
| The keys that each server adds | The profile table | [Section 3.7](#37-property-policy) |
| The auth modes that work | `none` on the fixture. `token`, `credential` and `oauth2` on the other servers. No mode is disabled. | [Section 3.1](#31-trusted-configuration), [section 3.2](#32-destinations-and-transport) |
| The public exception and the HTTP status of each failure | The table [Exceptions](../catalogs/compatibility-record.md#exceptions) in the record | [Section 3.2](#32-destinations-and-transport), [section 3.4](#34-output-and-sensitive-data), [section 3.6](#36-preflight-order-and-outcomes) |
| View listing, and the drop of a namespace with a view | All four servers list views, and all refuse the drop (409) | [Section 3.11](#311-namespace-inventory) |
| The oldest fixture tag that accepts `add-schema` without `last-column-id` | 1.8.1, the oldest published tag | [Section 1](#1-design-summary) (versions) |

**Limits of the evidence.** The container scripts record server behavior. They do not show that the tool works, and CI does not run them. The product tests of the [REST backend](#rest-backend), [Polaris support](#polaris-support) and [Lakekeeper and Nessie support](#lakekeeper-and-nessie-support) tasks do that. Glue, S3 Tables, Databricks, Snowflake and BigLake are not tested. No test breaks a namespace update in the middle on a server, so the record does not prove that Lakekeeper and Nessie apply it as a whole. The check of [section 3.6](#36-preflight-order-and-outcomes) does not depend on that.

### 6.9 Names that PyIceberg reads as another object

**Status:** finished in [PR 44](https://github.com/marknorkin/iceberg-schema-evolution/pull/44), v0.3.9.

**Context.** Before v0.3.9, the tool could drop or change the wrong object with `--allow-drops` in three cases:

- **A dot in a table name.** The tool gave PyIceberg a string, and PyIceberg splits it at each dot. So `("na", "me.orders")` became `("na", "me", "orders")`, and the tool dropped that table.
- **Whitespace at the end of a namespace name.** PyIceberg removes it on a JDBC catalog. So a drop of `"na "` deleted the properties of the declared namespace `na`.
- **A nested namespace.** A drop of `na` returned while `na.me` existed. `na` stayed listed, but lost its properties.

A declared name with a dot never worked: a namespace does not converge, and a table fails.

**Requirements.** The rules "Object names" in [section 2.2](#22-authorization), on JDBC:

- the SQL and YAML loaders refuse, before Spark starts, a dot in the name of a namespace or a table, and whitespace at the start or the end of the name of a namespace. The error names the object and its file;
- the planner checks each listed namespace name for such whitespace before it loads anything;
- each call to PyIceberg gets a tuple, in the planner, the apply step and the namespace drop;
- each listing of tables is checked: two parts, and the expected namespace;
- for a namespace that the run can drop, the planner lists the nested namespaces. If there is one, the drop is refused in the same way as a child that cannot be read ([section 6.5](#65-bind-a-namespace-drop-to-the-objects-that-the-reviewer-approved)): with `--allow-drops`, `dry-run --plan-out` and `apply` exit 1 with zero writes. Without it, the run skips the namespace with a warning. The apply repeats the listing after planning, immediately before its first write;
- one function writes a name for output and for the plan file ([section 2.2](#22-authorization)). Names that need no double quotes look the same as before;
- for each table of a namespace to drop, the plan file also holds the exact parts of the name, in the field `identifier`;
- `PLAN_FILE_FORMAT_VERSION` increases.

**Not in scope.** Support for nested namespaces, for declared names with a dot, or for namespace names with whitespace at an end.

**Acceptance criteria,** on PyIceberg 0.10 and 0.12. Read the rows of the catalog before and after each run, not only the calls. In cases 2 to 6, the target holds the tables `("na", "me.orders")` and `("na", "me", "orders")`, with different UUIDs, and `na` has properties. "Refused" means: exit 1, zero writes, all rows as before, an unrelated valid update in the same run not applied, for a direct apply and for a saved plan. A dry-run that finds the problem saves no plan. So for a saved plan, first save a valid plan without the problem, and then add the problem to the catalog.

| # | Given | Then |
|---|---|---|
| 1 | A namespace `na.me`, a table `na`.`me.orders`, a namespace `"na "` and a namespace `" na"`, each in SQL and in YAML | Exit 1 before Spark starts. The error names the object and the file. |
| 2 | `na` is declared without tables. `apply --allow-drops`, direct and with a saved plan | Only `("na", "me.orders")` is dropped. The other table stays, with the same UUID. |
| 3 | Case 2 without `--allow-drops` | Both tables stay. The output shows `na."me.orders"` as skipped. |
| 4 | `na` is not declared, with `--allow-drops` | `dry-run --plan-out` and a direct apply are refused. For the saved plan, save it while `na` holds only `("na", "me.orders")`, and then create `("na", "me", "orders")`: refused. The error names the nested namespace. Both UUIDs and all properties of `na` stay. |
| 5 | Case 4 without `--allow-drops` | A warning. The unrelated update is applied, exit 0. |
| 6 | `na` is declared, and a saved plan drops `("na", "me.orders")`. Then the schema of that table changes, or only the schema of `("na", "me", "orders")` changes | The first change makes the plan stale, with zero writes. The second one does not. |
| 7 | `na` is not declared, holds only `("na", "me.orders")`, and has no nested namespace. `apply --allow-drops` | The table and the namespace are gone. |
| 8 | The namespaces `"na"` (declared) and `"na "`, then `"na"` and `" na"`, without tables and with different properties, with `--allow-drops` | Refused. The error shows the name in double quotes. |
| 9 | Case 8 without `--allow-drops` | A warning, and no lookup by that name. The unrelated update is applied, exit 0. The rows of both namespaces stay as before. |
| 10 | A namespace `"n a"`, with a space inside, that is not declared, with `--allow-drops` | It is dropped, and nothing else. |
| 11 | A listing that returns a name with three parts, or with another namespace | Refused. The error names the namespace. For the saved plan, inject the listing after a valid plan is saved. |
| 12 | Ordinary names, and a saved plan in the older format | The output is the same as before, and the plan file differs only in its format version, its digest, and the new field `identifier` for each table of a namespace to drop. The older plan is refused before Spark starts. |
| 13 | `na` is not declared and holds only `("na", "me.orders")`, with `--allow-drops`. The nested namespace `na.me` appears after the planner of the apply finishes, and before the first write | Refused, for a direct apply and for a saved plan. The error names the nested namespace. The table and all properties of `na` stay. Without the second listing, this test fails. |

**Documentation.** The README and `AGENTS.md` hold the rules. PR 44 names the three cases in which earlier versions can drop or change the wrong object with `--allow-drops`.
