# PyIceberg support for the schema evolution CLI

**Status** — Accepted on 2026-12-29. The range in the package has not changed yet.
Until the reviewed-drops release, [docs/versioning.md](../versioning.md#policy) and the existing range `>=0.10.0,<0.13` apply.
The code references describe [main at 017ee23](https://github.com/marknorkin/iceberg-schema-evolution/commit/017ee23c068c86a76f161c8ba5171d3d119ae937).
The [REST catalog specification](rest-catalog-support.md) holds the matching rules for each backend.

**Decision** — Support one PyIceberg minor line per CLI release, starting with `0.12.x`. Use the same range for JDBC and REST.
Allow compatible patches in the wheel. Test and ship one exact patch in all Docker images.

**Rollout** — The REST specification is published, and it includes the amendment for this policy.
Work on the destructive-change report starts after the review and merge of that amendment.
The report ships first, as a separate breaking release. It keeps the current PyIceberg range and creates `docs/upgrading.md`.
Keep the current range through the four reviewed-drop changes. Narrow it in a final PR to `feat/reviewed-drops`.
Promote all five changes together, as one later breaking release, after the JDBC and package checks pass.

## Context and problem

Users select a Spark line to validate SQL with the parser they expect.
Python support determines where users can install the tool.
The Iceberg table format determines which metadata features their readers must understand.
PyIceberg reads the catalogs and commits changes on behalf of the CLI.
An application that reads the same tables can use a different PyIceberg version if it supports the catalog and table features.

The [0.3.15 release](https://github.com/marknorkin/iceberg-schema-evolution/releases/tag/v0.3.15) accepts `>=0.10.0,<0.13`.
All three Spark images use `0.12.0` from [uv.lock](../../uv.lock).
The [release jobs](https://github.com/marknorkin/iceberg-schema-evolution/actions/runs/52528195471) tested these combinations.

| CI jobs | PyIceberg | Coverage |
|---|---|---|
| Lowest direct dependencies | 0.10.0 | Unit and integration tests on each Spark line |
| Locked dependencies | 0.12.0 | Unit, integration, end-to-end and image tests on each Spark line |
| Intermediate versions | 0.11.x | No dedicated job |

The [current policy](../versioning.md#policy) widens the range after CI passes.
It raises the minimum only when an old version fails or a new API becomes necessary.
Five more minor releases could leave eight supported lines with only two under routine test.
The main cost is the number of behaviors we promise to support. The number of CI jobs stays roughly the same.

### A difference that affects users

Consider a JDBC namespace that contains a table and a view. An operator removes the namespace from the definitions and enables drops.

| Client in the same CLI release | What the tool sees | Result in 0.3.15 |
|---|---|---|
| 0.10 or 0.11 | PyIceberg lists the view as a table. Loading it fails. | The tool refuses the namespace drop before any write. |
| 0.12 | PyIceberg hides the view from the table list. | The tool can drop the table, remove namespace properties and exit successfully. The view remains. |

The [namespace tests](../../testsrc/iceberg_schema_evolution/plan/test_namespace_drop.py) cover both outcomes.
Local checks on Python 3.11 used the source at `017ee23` and varied PyIceberg with the other packages held constant.

| Focused checks | Client | Passed | Skipped |
|---|---|---:|---:|
| Namespace drops and object names | 0.10.0 | 107 | 1 |
| Namespace drops and object names | 0.11.1 | 107 | 1 |
| Namespace drops and object names | 0.12.0 | 103 | 5 |
| Injected REST responses with urllib3 2.8.1 | 0.12.0 | 42 | 0 |

The view tests select different expectations by version. Each JDBC run excluded one Spark-dependent name test.
These checks did not run the real REST servers or the full Spark suite.

**Migration risk.** Moving an existing JDBC job to 0.12 can remove a refusal that protected its namespace.
The proposed release adds a warning and verifies the outcome. It cannot recover properties or tables that the catalog already removed.
Operators must exclude namespaces that may contain views from deletion.

Checks on 2026-12-30 with temporary SQLite catalogs and Python 3.11 compared the clients without the CLI.

| Check | 0.10.0 and 0.11.1 | 0.12.0 |
|---|---|---|
| Schema of a new catalog | v0 | v1, also with `schema_version=v0` |
| Existing v0 catalog, `init_catalog_tables=false`, `schema_version=v0` | Stays v0 | Stays v0 |
| Existing v0 catalog, `init_catalog_tables=false`, `schema_version=v1` | Stays v0 | **Migrated to v1** |
| A view row in `list_tables` | Listed | Hidden |
| `drop_namespace` when only a view is left | `NamespaceNotEmptyError` | Returns. The namespace stays listed and loses every property, also if `exists` was the only one. |

So the REST specification keeps `init_catalog_tables=false` and `schema_version=v0` for each evolution run after the range changes.

### What changed since the server tests

The [compatibility record](../catalogs/compatibility-record.md) covers PyIceberg 0.12.0, Requests 2.34.2 and urllib3 2.8.0.
[The runtime upgrade](https://github.com/marknorkin/iceberg-schema-evolution/pull/45) kept PyIceberg and Requests unchanged.
It moved urllib3 to 2.8.1, PyArrow to 27.0.0 and SQLGlot to 30.41.0.
Keep the measured versions in the record. The injected results above establish no new real-server result.

Two fixes define behavior that later clients must preserve.

- [Object names](https://github.com/marknorkin/iceberg-schema-evolution/pull/44) shipped in 0.3.9. Saved plan format 4 stores identifier parts for namespace children.
- [Column comments](https://github.com/marknorkin/iceberg-schema-evolution/pull/53) shipped in 0.3.15. PyIceberg treats `doc=None` as no change. The CLI writes an empty string to clear a comment.

## Design choices

| Policy for the wheel | Advantages | Disadvantages |
|---|---|---|
| Keep widening the range | Accommodates the most shared environments. Requires little work when upstream behavior stays stable. | No retirement rule. Intermediate lines can escape CI. Backends need different minimum versions. |
| Support the two most recent qualified minor lines | Gives shared environments an extra upgrade interval. Bounds the number of lines. | Still requires two behavior contracts. Keeping 0.11 would retain the REST version check and test exclusions. |
| **Support one minor line and allow patches** | Gives both backends one API baseline. Lets users install fixes within the line. | Some shared environments stop resolving. A new patch can reach pip users before our CI tests it. |
| Require one exact patch everywhere | Every normal installation selects the tested PyIceberg patch. | Every patch requires another CLI release. Other dependencies can still vary unless the user locks the whole environment. |

We choose one minor line because the CLI owns the catalog operations.
The exact image lock gives production jobs a repeatable environment.
The wheel allows patch fixes without a new CLI release.
Teams that require prior qualification of every dependency must use an image digest or a complete environment lock.

## Product and release contract

| Area | Decision |
|---|---|
| Supported interfaces | Support the CLI, its Docker entrypoint and subprocess invocation. Python modules remain internal. |
| Installation | Recommend a versioned image, `uv tool`, `pipx` or a dedicated virtual environment. Shared installations must satisfy the published requirements. |
| Python package | Declare `pyiceberg[sql-postgres,sql-sqlite,pyarrow]>=0.12.0,<0.13` once in [pyproject.toml](../../pyproject.toml). All Spark extras inherit it. |
| Docker | Keep the qualified lock for the initial range change. It currently selects `0.12.0`. All Spark lines and both architectures use the same patch. |
| Version reporting | Derive the allowed range in `compatibility.json` and release notes from wheel metadata. Keep the actual installed version in `--version` and run logs. |
| Saved plans | Use the same image digest or environment lock for both stages. After a CLI upgrade, generate and review a new plan. |
| Existing installations | Published releases retain their original requirements. This policy adds no maintenance branches for retired clients. |

**Example.** An Airflow worker pins `pyiceberg==0.11.1`. Installing the new CLI release in that environment fails resolution.
The same conflict can arise indirectly. PyIceberg 0.12.0 with the PyArrow extra requires PyArrow 18 or later.
A worker pinned to PyArrow 17 cannot install that combination.
Run the CLI in an isolated environment and invoke its executable from the worker. The worker can keep its current packages.

**Out of scope.** Keep the Python and Spark matrix, jar selection, SQLGlot policy, table format limits and catalog server support windows.
This change adds no public Python client, catalog-specific package variant or version switch.
It adds no saved-plan field or format bump. The reviewed-drop changes have their own format requirements.

### Future upgrades

1. Use the weekly canary to identify candidates. Record the installed PyIceberg and SQLGlot versions separately.
2. Test a PyIceberg candidate with SQLGlot held at its locked version. Report any required changes to indirect dependencies.
3. For a patch, update the lock. Raise the minimum only if earlier patches lack a required fix.
4. For a new minor line, move both bounds together. For example, replace the range with `>=0.13.0,<0.14`.
5. Run the [qualification checks](#qualification-checks) on the candidate. Review each difference in catalog state or reported outcome.
6. If a required check fails, keep the current version. Record the failure and retest a fixed candidate.

Maintainers can skip upstream minor lines. A green canary alone never changes support.
If a patch breaks the contract, exclude it from the next wheel and retain the last qualified image lock.
Publish guidance for existing installations because their wheel metadata cannot change.

### Release classification

The initial transition withdraws an existing installation promise. List the removal of 0.10 and 0.11 in the combined breaking release.
From that release, each wheel declares its own requirements. Users who share an environment must check them before each upgrade.
Publish this rule in [versioning](../versioning.md#which-change-triggers-which-release) and the upgrade guide with the transition.

| Change after the transition | Release |
|---|---|
| Compatible patch, including a required patch fix within the same line | Patch, `fix(deps):` |
| Move the client to a new minor line while preserving the supported product behavior | Minor, `feat(deps):` |
| Add a catalog capability without changing existing behavior | Minor, `feat:` |
| Drop a supported platform or catalog, or break CLI, plan or data compatibility | Breaking, `feat!:` or `feat(deps)!:` |

Classify combined changes by the largest impact. Document every new minimum and any known installation conflicts.
Breaking changes advance the minor version before 1.0 and the major version afterwards.
After 1.0, a client line change alone still requires only a minor release under this policy.

## Changes to the REST catalog specification

The [REST catalog specification](rest-catalog-support.md) was published first, in [PR 57](https://github.com/marknorkin/iceberg-schema-evolution/pull/57) ([main at eb1f2a8](https://github.com/marknorkin/iceberg-schema-evolution/commit/eb1f2a8960b6a4e2e2dbece289ad8d4412a8e5c8)).
That baseline had a separate client requirement for each backend. The change that added this document also amended the specification.
The evidence is the JDBC view comparison above and the [four-server compatibility record](../catalogs/compatibility-record.md).

The two documents stay separate. This specification owns the choice and the qualification of the client.
The REST specification owns the behavior of each backend, the server matrix and the order of implementation.
Its [client requirement](rest-catalog-support.md#1-design-summary) links to the [product and release contract](#product-and-release-contract) in this file.
All open REST work uses the amended specification, starting with the destructive-change report.

### Amended sections

| REST specification heading | Rule after the amendment |
|---|---|
| Design summary | One client range for every backend from the reviewed-drops release on. No runtime check of the PyIceberg version. One wheel, and one image per Spark line. |
| Authorization | An empty part in a namespace name is not supported on any backend. On REST, a destructive change in a namespace whose name needs URL encoding needs proof for that server. The catalog profile holds the proof, and `generic` always refuses. Each test has a task that owns it. |
| Branches at execution and namespace inventory | The 0.10 view-listing case retires after the transition. The 0.12 warning, the separate checks before and after a drop, and the separate outcomes for completed children stay. The check after a drop compares the stored properties, `exists` included. |
| Destructive-change report | The report keeps the full CREATE definition and the distinct UPDATE details. It identifies skipped sort-order updates. It keeps the quoting and the literal backslashes in names and values. |
| Output and sensitive data | The rule for sensitive properties also covers a CREATE and the desired state. The report says that `apply` sets the hidden properties, and the plan holds their number. |
| Preflight, order and outcomes | A skipped sort order is still "not converged". A removed column comment converges, and product tests check this on each REST server. |
| Trusted configuration | No change. Lazy imports, the shared handler for the first PyIceberg import and the test that JDBC never imports the REST backend stay. They protect startup and backend isolation. |
| Opening the target without writing | Tests open existing JDBC catalog schemas v0 and v1. Automatic creation and migration stay disabled during evolution. The explicit `catalog init-tables` reports the actual schema: v1 with 0.12.0. The creation of v0 by older clients stays as historical evidence. |
| CI event matrix | The old-client skip goes from the injected tests and the container scripts. Their separate test markers stay. All server, profile, authentication, storage and promotion checks stay. |
| Order of work and task list | The client range is the fifth PR to the reviewed-drops branch. The promotion has new prerequisites and tests. The planned single format increase of that branch stays. |
| Managed scope and backend preparation | Later checks run on the supported minimum and on the locked version, not on 0.10. |
| Finished tasks and deferred upgrades | The original two-client evidence stays for object names, reserved names, namespace retention and drops. The status of the upstream property fixes is current. The duty to verify them and to update the accepted risks stays. |
| Rules for every task | A change to the support policy is a new ground for an amendment, with its own conditions. |

The report, identity and provisioning tasks keep their original two-client checks until the range changes.
After the change, the behavior tests for unreadable objects, missing stored UUIDs, ambiguous names and concurrent changes stay.
Only expectations that require a retired client go.
The Iceberg fixture, Polaris, Lakekeeper and Nessie checks keep their existing schedules.
The client change grants no new REST capability or permission to delete objects.

## Delivery plan

The REST tasks below are existing dependencies. Their owners provide the evidence once.
The PyIceberg work reuses those results. Only the final package change joins the four implementation PRs on the reviewed-drop branch.

| Task | Owner | Depends on | Deliverable |
|---|---|---|---|
| [Publish the REST baseline](#publish-the-rest-baseline) | REST | – | Finished: approved requirements on `main` |
| [Amend the REST requirements](#amend-the-rest-requirements) | Both | Published baseline and recorded client behavior | Both specifications in one follow-up documentation PR |
| [Verify JDBC drop outcomes](#verify-jdbc-drop-outcomes) | REST | Amendment, destructive-change report, authorization and identity checks | Evidence from the existing drop verification task |
| [Verify the client transition](#verify-the-client-transition) | PyIceberg | Amendment and JDBC provisioning tests for the final check | Upgrade comparison and fixtures for existing catalogs |
| [Change the package and tests](#change-the-package-and-tests) | PyIceberg | All four reviewed-drop changes and both verification tasks | Final PR to `feat/reviewed-drops` |
| [Qualify and release](#qualify-and-release) | Both | Package and test change | One breaking release with migration guidance |
| [Isolate candidate tests](#isolate-candidate-tests) | PyIceberg | Existing upstream canary | Independent work before the next client upgrade |

### Publish the REST baseline

**Status:** finished in [PR 57](https://github.com/marknorkin/iceberg-schema-evolution/pull/57). The baseline is [main at eb1f2a8](https://github.com/marknorkin/iceberg-schema-evolution/commit/eb1f2a8960b6a4e2e2dbece289ad8d4412a8e5c8).

**Acceptance criteria**

- [x] The published specification retains the approved client rules and links to the server evidence with its original measured versions.
- [x] The publication stands alone. It contains no dependency policy change or reference to an unpublished document.
- [x] Record the baseline merge commit for the amendment.

### Amend the REST requirements

Apply the [section edits](#amended-sections) in the follow-up PR. Leave package metadata, locks and workflows unchanged.

**Acceptance criteria**

- [ ] The review identifies the compatibility evidence, transition point and remaining JDBC and REST checks.
- [ ] Every active requirement after the transition uses the common line. Historical results retain their original versions.
- [ ] The promotion checklist includes the new package tests. No server coverage or release gate disappears.
- [ ] Both documents agree on ownership, the five changes and the transition date relative to promotion.
- [ ] Record the amendment merge commit before assigning the destructive-change report. Use it as the source for subsequent tasks.

### Verify JDBC drop outcomes

Use the existing reviewed-drop tests. Compare stored properties through the public catalog API before filtering managed keys.
Compare the sensitive properties too. Never print a property value, or the key of a sensitive property ([output rules](rest-catalog-support.md#34-output-and-sensitive-data)). Check the final catalog rows independently of the report.

**Acceptance criteria**

- [ ] Before a JDBC namespace drop, the report warns that hidden views can leave the namespace listed and cause property loss.
- [ ] If the namespace remains, the CLI exits 1 and reports completed child drops separately.
- [ ] Verify each result below when the namespace remains. A missing verification result never counts as success.
- [ ] If a listed object cannot be read or lacks the required identity, the tool refuses the drop before any write.

| State around the parent drop | Required parent outcome |
|---|---|
| A user property disappears | `partially applied` |
| Only `exists=true` was present and it disappears | `partially applied` |
| Only a sensitive property disappears | `partially applied`. The output shows neither its key nor its value. |
| No properties change | `rejected` |
| Verification fails | `unknown` |

### Verify the client transition

Start the comparison while the REST team implements the safeguards. Use disposable SQLite copies with identical starting rows.
Use the same CLI revision for each comparison. Run the last checks after JDBC provisioning lands.

**Acceptance criteria**

- [ ] On 0.3.15, record visible objects, exit codes and final rows with PyIceberg 0.10.0, 0.11.1 and 0.12.0.
- [ ] Reproduce the older clients' refusal and the hidden view on 0.12.0. Exercise direct apply and saved plans where supported.
- [ ] Preserve a v0 catalog fixture from 0.10.0 without a view. Add a v1 fixture with a view. Keep both independent of retired clients at test time.
- [ ] On the integration branch, verify that 0.12 opens both fixtures without migration. The v0 schema still lacks `iceberg_type`.
- [ ] Verify the [JDBC outcomes](#verify-jdbc-drop-outcomes) using the reviewed flow. An unreviewed drop must now fail before any write.
- [ ] Compare results with the last commit before the range change. Account for intentional CLI changes separately from client differences.

### Isolate candidate tests

Update the [weekly canary](../../.github/workflows/upstream-canary.yaml) and its workflow tests.
Start each candidate job from the lock. Upgrade one direct dependency at a time.
Run `uv run --no-sync task test --no-cov` after installing the candidate. Keep real-server scripts outside this job.

**Acceptance criteria**

- [ ] Each job reports both installed versions. The dependency outside the test stays at its locked version.
- [ ] A failed resolution or test identifies the candidate in the existing canary issue. The dependency audit still runs.
- [ ] Neither job changes the published range. Keep the planned oldest-fixture check for uncapped PyIceberg.

### Change the package and tests

Update the requirement and regenerate the lock. Update the [CI configuration](../../.github/workflows/ci.yaml), compatibility tests and dependency comments.
Update [versioning](../versioning.md), the [README](../../README.md), [security guidance](../security.md) and `AGENTS.md`. Add a part about this change to `docs/upgrading.md`, which the destructive-change report creates.
In these files, separate the PyIceberg rule from the SQLGlot rule.
Remove `needs_pyiceberg_0_12` from the [contract tests](../../testsrc/iceberg_schema_evolution/contract).
Replace version-based skips in the JDBC tests with assertions for the supported behavior.
Preserve the earlier two-client results in the PR evidence. Run the full promotion suite again on the final range.

**Acceptance criteria**

- [ ] **Metadata test.** Inspect the built wheel. Its requirement accepts 0.12.0 and a hypothetical 0.12.1. It rejects 0.10.0, 0.11.1 and 0.13.0. This test compares versions and installs nothing.
- [ ] **Resolution test.** Resolve the exact candidate wheel with each Spark extra. A separate resolution with `pyiceberg==0.11.1` fails. This test uses only published versions.
- [ ] All six unit and integration jobs remain. The lowest jobs still exercise the SQLAlchemy minimum and the jar cache.
- [ ] CI checks the installed client against the minimum and lock in their respective jobs, even when both select 0.12.0.
- [ ] Injected REST tests run on both dependency resolutions. Real-server scripts remain in `task contract`.
- [ ] The release notes and manifest match the wheel. Each image reports the locked patch through `--version`.
- [ ] The range change leaves saved-plan contents and format unchanged relative to the preceding integration commit.
- [ ] No document still tells users or maintainers that a passing CI run widens the PyIceberg range. `docs/versioning.md` states the rule of this policy.

### Qualify and release

Complete `docs/upgrading.md` for the reviewed-drops release. Keep the part about the earlier destructive-change report release. The [package change](#change-the-package-and-tests) updates the other documents.
Name the last release that supports the old range in the upgrade guide and the release notes.

**Acceptance criteria**

- [ ] All pre-release [qualification checks](#qualification-checks) pass on the promotion candidate. Reviewers can inspect the job results and state comparisons.
- [ ] The upgrade guide covers isolated installation, conflicts, hidden views and regeneration of reviewed plans.
- [ ] The breaking release notes identify the retired lines. Verify the published wheel and all image versions after release.
- [ ] If qualification fails, stop promotion and fix the candidate. Do not release a partial transition.
- [ ] If the team defers the transition, amend both specifications first. Retain the old range, test cases and skips together.

## Qualification checks

Use these checks for the transition and each subsequent PyIceberg upgrade.

| Check | Required evidence |
|---|---|
| CI and distributions | Run lint, formatting, dependency audit, unit and integration tests, JDBC end-to-end tests and image checks for all applicable rows. Verify both image architectures during publication. |
| Existing catalogs | Open v0 and v1 JDBC catalogs without migration. Confirm that planning writes nothing. Test tables in formats v1 and v2 separately from the catalog schema. |
| Object identity | Run the [object-name tests](../../testsrc/iceberg_schema_evolution/plan/test_object_names.py), including the Spark case. Distinguish a literal dot from a namespace separator. Verify whitespace, backslashes, nested names and replacement after review. Check that refused operations leave every row unchanged. |
| Evolution | On copies of the same starting state, compare plans and resulting schemas, properties and partition specs. Include nested columns and an explicit format upgrade. A second dry-run shows no further changes for supported operations. |
| Column comments | Run the [integration tests](../../testsrc/iceberg_schema_evolution/plan/test_integration_plan.py) for removed and retained comments on top-level fields and fields inside structs, lists and maps. Combine removal with type and nullability changes. Check the stored comment and require a no-op on replanning. |
| Reports | Verify CREATE details and distinct UPDATE results. A skipped sort-order update stays visible on replanning. Check exact identifier rendering and the saved identifier parts. |
| Safety | Check stale plans, replaced tables, missing UUIDs, hidden views and interrupted changes. Compare the reported outcomes with the stored state. Generate plans separately under each CLI version. |
| REST evidence | When the locked client changes, refresh the [compatibility record](../catalogs/compatibility-record.md#refresh-and-retire) with `CONTRACT_RECORD=1 uv run task contract`. Review differences and publish only sanitized evidence. A range-only change with the same locked client does not trigger a new recording. |
| REST product behavior | Run the product tests required at the current delivery stage. A script that reproduces a known server failure does not prove that the CLI handles it. |

### Changes to related dependencies

Apply these checks when a lock change affects the named package, including grouped dependency updates.
Keep the normal CI gates. Use `uv run task test` for injected responses and `uv run task e2e` for JDBC end-to-end tests.

| Dependency | Additional evidence |
|---|---|
| Requests or urllib3 | Run injected response and trace-safety tests. Review changes to authentication, retries, headers, redirects and exceptions. If behavior can differ, compare affected servers with `uv run task contract` before accepting the change. |
| PyArrow | Verify JDBC and object-store integration. Check wheel availability for the image Python versions on both architectures. |
| SQLAlchemy | Check connection URLs, namespace visibility, transactions and read-only catalog access at the minimum and locked versions. |
| SQLGlot | Run SQL parsing, randomized definition and object-name tests. Check that the loader and Spark identify the same object. |

For the initial transition, record the assessment of urllib3 2.8.1 before promotion.
If the comparison shows a difference, review the affected server evidence and update the record with the versions actually tested.
Never commit raw transcripts. This review does not block publication of the original REST specification.

**Recovery after release.** Stop affected deployments. Inspect the catalog and the partial-apply report before retrying.
Return to a previously qualified image only if it supports the current metadata and required safeguards.
Generate and review a fresh plan. Changing the client cannot undo committed changes.

## Open questions

None block this policy. Revisit shared-environment support if a user identifies a deployment that cannot isolate the CLI.
Evaluate a public Python API separately if a user needs in-process access to catalog objects.
