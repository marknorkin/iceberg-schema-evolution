# REST catalog compatibility record

This page records how Apache Iceberg REST catalogs behave with PyIceberg 0.12. The tool does not support REST catalogs yet. The results are input for that work. They describe what happens, not what should happen.

Recorded on 2026-12-27 (fixture, Polaris) and 2026-12-28 (Lakekeeper, Nessie) with PyIceberg 0.12.0, Requests 2.34.2 and urllib3 2.8.0.

## Servers

| Name | Image | Scripts |
|---|---|---|
| `fixture-1.10.1` | `apache/iceberg-rest-fixture:1.10.1` | All |
| `fixture-unreleased` | `apache/iceberg-rest-fixture:latest`, a development build of Iceberg (revision `810f7d3`) | All, except the check without authentication |
| `polaris-1.10.0` | `apache/polaris:1.10.0` | All that apply to Polaris |
| `polaris-1.9.1` | `apache/polaris:1.9.1` | A subset |
| `lakekeeper-0.15.3` | `quay.io/lakekeeper/catalog:v0.15.3` | All that apply, and five more. See [Gaps](#gaps-for-lakekeeper-and-nessie). |
| `nessie-0.110.2` | `ghcr.io/projectnessie/nessie:0.110.2` | As for Lakekeeper |
| `fixture-1.8.1` to `fixture-1.10.0` | The older published tags of the fixture | Only the `add-schema` check |

One more script starts `polaris-1.10.0` with tokens that live 4 seconds (`polaris-1.10.0-short-tokens`).

Polaris runs with its default in-memory metadata store. Polaris says that this store is only for tests. The fixture keeps its catalog in SQLite. Nessie runs with its in-memory version store. Lakekeeper runs with Postgres 17, and with OpenFGA for its grants.

Lakekeeper and Nessie have no token endpoint. Keycloak issues their tokens. Both servers send clients their own address and the address of the store. The recording proxy replaces these two addresses in each answer, so that PyIceberg stays behind the proxy.

The fixture has no published tag for Iceberg 1.11 or 1.12. [`servers.py`](../../testsrc/iceberg_schema_evolution/contract/servers.py) pins each image by digest.

## How the evidence is made

- **Real server:** the container scripts in [`test_server_contract.py`](../../testsrc/iceberg_schema_evolution/contract/test_server_contract.py). The results are in [`expected/`](../../testsrc/iceberg_schema_evolution/contract/expected/), one file for each server. [`examples/`](examples/) shows the HTTP requests and answers behind a few findings.
- **Injected:** a local proxy gives an answer that a real server does not give on demand, such as 429. The scripts are in [`test_injected_answers.py`](../../testsrc/iceberg_schema_evolution/contract/test_injected_answers.py). They show what PyIceberg does. They do not show that a server gives this answer.

A script passes when the behaviour is the same as recorded. A recorded failure is therefore a passing script.

Run the container scripts with `uv run task contract`. They need Docker. CI does not run them, so CI does not detect a change in a server. On Rancher Desktop, set `TESTCONTAINERS_DOCKER_SOCKET_OVERRIDE=/var/run/docker.sock`. CI runs the injected scripts and the checks of the published files in `uv run task test`.

Each run compares the servers with the results and the examples. It also writes the full HTTP transcripts to `contract-traces/`, which Git ignores.

### Refresh and retire

- **Refresh** the results and the examples when you add a server version, change a script, or raise the PyIceberg version. Run `CONTRACT_RECORD=1 uv run task contract`. Then review the difference in Git and update this page.
- **Add an example** only if it explains a design decision. It shows only the fields that the behaviour needs. Do not commit full transcripts.
- **Remove a server** from `servers.py`, with its results and examples, when the tool will not support that version. Keep the oldest fixture that the `add-schema` check needs.
- **Replace a script with a product test** when the REST backend handles the behaviour. The product test shows what the tool does with the answer. Then remove the example if it no longer explains an open decision.

**What the examples and transcripts leave out:** the `Authorization`, `Cookie` and `Set-Cookie` headers, the bodies of token requests and responses, and each sensitive property. All credentials are synthetic. [`test_trace_safety.py`](../../testsrc/iceberg_schema_evolution/contract/test_trace_safety.py) checks these rules, also on the published examples and results.

## Findings that need a decision

1. **Polaris changes a namespace partly and then answers 409.** One request sets a property and removes another one. Polaris 1.9.1 and 1.10.0 apply the set, skip the removal and answer 409 "Concurrent modification". No other client was active. The same request without PyIceberg gives the same result. So a 409 for a namespace update does not mean that nothing changed.
   - The same happens if the request removes a key that does not exist.
   - The same request again gives 409 again, and the key to remove stays. A repeated request never converges.
   - A request that only sets keys, or only removes keys, works. After the 409, a request with only the removal repairs the namespace. A new diff gives this request if Polaris stored each set value as declared.
   - **One case never converges.** The namespace declares a `location` without a `/` at the end, and a property must go. Polaris stores the `location` with a `/`, so each new diff sets it again next to the removal. Three runs gave 409 three times. The removal in its own request works.
   - The in-memory store and Postgres 17 both gave the 409, for the first request and for the repeated request. The check with Postgres was manual, with Polaris 1.10.0. No script in this repository covers it.
   - Examples: [`polaris-partial-update-with-409.json`](examples/polaris-partial-update-with-409.json) and [`polaris-location-never-converges.json`](examples/polaris-location-never-converges.json).
2. **The default delegation header needs data rights on Polaris.** PyIceberg sends `X-Iceberg-Access-Delegation: vended-credentials` when the header is not set. Polaris then refuses to load or create a table (403) for a principal that has only metadata rights. An empty header value works. Example: [`polaris-default-delegation-denied.json`](examples/polaris-default-delegation-denied.json).
3. **With `noop`, a token of one table stays on the session.** If a table's `config` holds a `token`, PyIceberg sends it with a commit, and then with every later request, also for other objects. The other modes (`token`, `credential` and `oauth2`) always send the credential of the catalog. They never send the token of the table, also not for a commit on that table. (Injected.)
4. **PyIceberg repeats a write after 401 or 419.** It repeats each call once, also creates, commits and drops. It repeats no call for another status. (Injected; real server for 401.) Example: [`pyiceberg-repeats-a-write-after-401.json`](examples/pyiceberg-repeats-a-write-after-401.json).
5. **PyIceberg sets no timeout.** A server that never answers blocks the caller. (Injected.)

6. **PyIceberg 0.12.0 reports a failure for a namespace update that Lakekeeper applied.** Lakekeeper answers 200, but leaves out the field `missing` if no key is missing. The REST specification permits this. PyIceberg 0.12.0 needs the field and raises a Pydantic `ValidationError`. All changes of the request are in the namespace. So a new diff no longer holds these changes. The `main` branch of PyIceberg has a fix (checked on 2026-12-28, not in a script). Example: [`lakekeeper-applies-an-update-that-pyiceberg-reports-as-failed.json`](examples/lakekeeper-applies-an-update-that-pyiceberg-reports-as-failed.json).
7. **Lakekeeper refuses each request that holds a namespace `location`** (400), also if the value is the stored one. It does not apply the other changes in that request. It adds a `/` to the end of a declared `location`. So if the declared value has no `/`, each new diff sets the `location` again, and no run converges. Example: [`lakekeeper-refuses-a-location-change.json`](examples/lakekeeper-refuses-a-location-change.json).
8. **Some keys that Lakekeeper and Nessie add cannot be removed.** A removal returns success, but the key is still there. These are `namespace_id` on a Lakekeeper namespace, `location` on a Nessie namespace (the default path comes back), and `gc.enabled`, `nessie.catalog.content-id`, `nessie.commit.id` and `nessie.commit.ref` on a Nessie table. Other keys that start with `nessie.` belong to the client. So a rule must name the three `nessie.` keys above, and not the prefix. For the `location` on Lakekeeper, a removal gives 400 (finding 7). A tool that removes undeclared properties never converges, unless it has a rule to keep them.
9. **`nessie.commit.id` changes by itself.** It names a commit of the branch, not a change of the table. A commit on another table on the same branch changes it. A commit on another branch does not (checked by hand). So a saved plan that holds this value becomes stale after any commit on the same branch.
10. **Nessie answers 500 to a denied call,** not 403. PyIceberg raises `ServerError`. For a denied commit, it raises `CommitStateUnknownException`, but the table does not change. The cause is the Iceberg endpoint: for the same principal, the native API of Nessie (`/api/v2/trees/main/entries`) answers 403 (checked by hand). Example: [`nessie-answers-500-to-a-denied-call.json`](examples/nessie-answers-500-to-a-denied-call.json).
11. **Both servers name a Python class that PyIceberg imports.** The `config` of a loaded table holds `py-io-impl=pyiceberg.io.fsspec.FsspecFileIO`, for each form of the delegation header. This class needs the package `s3fs`, which this project does not install. Metadata operations work without it. A read of a file raises `ModuleNotFoundError`. Lakekeeper does not send the key to a principal that may only describe the table.
12. **Nessie ignores the property `format-version` in a create.** For `3`, it creates a v2 table and returns success. It does the same for `1`, `9` and `abc` (checked by hand). A direct request to upgrade a table to v3 gives 500 (checked by hand). Lakekeeper uses the values 1, 2 and 3, and refuses `9` and `abc` with 400 (checked by hand).

No script saw a storage request that was not expected.

## Results for each open point

| Point | Result |
|---|---|
| Form of the delegation header | An empty value (`header.X-Iceberg-Access-Delegation: ""`). All servers under test accept it, and no answer held storage credentials. With an empty value, Lakekeeper and Nessie offer remote signing. The path of the Nessie signer holds a signed grant for the table, so treat it as a secret. |
| Keys that a server owns | Namespace `location` on all servers, `namespace_id` on Lakekeeper, table `created-at` on Polaris and Nessie, and `gc.enabled`, `nessie.catalog.content-id`, `nessie.commit.id` and `nessie.commit.ref` on Nessie. See [Keys that servers add](#keys-that-servers-add). No key changed between two reads that were two seconds apart. `nessie.commit.id` changes with each commit on the same branch. |
| Authentication modes that work | `none` on the fixture. On Polaris: `token`, `credential` and `oauth2`, the last two with an issuer on the same host and on a separate address. No mode is disabled. On Lakekeeper and Nessie: the same three modes, with the token URL of the external issuer. See the limits in item 2 below. |
| Exception and status of each failure | See [Exceptions](#exceptions). |
| View listing, and a namespace drop with a view | All servers list views. All refuse to drop a namespace that holds a view (409), and the view stays. |
| Oldest fixture that accepts `add-schema` without `last-column-id` | 1.8.1 is the oldest verified fixture version. It is also the oldest published tag. |

## Checklist

| # | Item | Result | Evidence |
|---|---|---|---|
| 1 | Every operation through the public `RestCatalog` class | Works on all servers, with two exceptions: findings 1 and 6. No script uses a private name of the PyIceberg catalog, table, transaction or file classes. A test checks this. | `operations`, `test_the_scripts_use_only_the_public_pyiceberg_api` |
| 2 | OAuth flows, issuers, token refresh, rejected credential | Both flows work with both issuers: connect, create, load and commit each succeed. After a pause longer than the life of the token, `oauth2` and `credential` continue. A static `token` fails with `UnauthorizedError`. If the server rejects a token before it expires, `credential` logs in again, but `oauth2` repeats the call with the same token and fails (injected). `oauth2` renews a token 60 seconds before it expires (injected). A wrong secret raises `OAuthError` for `credential` and `requests.HTTPError` for `oauth2`. **Limits:** the pause uses tokens that live 4 seconds, so `oauth2` logs in before every call. Only the injected script shows the renewal of a cached token. The separate issuer is the token endpoint of the same Polaris at another port. For Polaris, no external identity provider was tested. **Lakekeeper and Nessie** use Keycloak as an external provider. Without `oauth2-server-uri` or `token_url`, the login fails, because these servers have no token endpoint (404 on Lakekeeper, 501 on Nessie). Set a `scope` for `credential`: PyIceberg sends `catalog` by default, and Keycloak refuses it (`OAuthError`, 400). | `auth_modes`, `long_pause`, `test_a_token_that_the_server_rejects_once`, `test_oauth2_renews_a_cached_token` |
| 3 | Effective URI, `prefix` and `warehouse` | Readable from `catalog.uri` and `catalog.properties`. Polaris, Lakekeeper and Nessie set the `prefix`. Lakekeeper and Nessie also set the `uri`, from the `Host` header of the request (checked by hand, without the proxy). The results do not show this, because the proxy replaces the `uri` with its own address. A changed `warehouse` is injected. | `server_added_keys`, `test_the_effective_settings_are_public` |
| 4 | Storage requests | None, with S3 on real servers and with S3, GCS and Azure locations (injected). Both kinds of evidence cover: create a table, load it, commit a schema, a partition spec and a property, and drop a table. The injected script also creates a table with a declared location. A control read proves that the listener sees the storage client. The exception is the cleanup in item 13. On Lakekeeper and Nessie the evidence is indirect: the named storage client cannot start without `s3fs`. A storage request raises an error, or a `UserWarning` in the cleanup after a commit. The script checks that there was none. The same calls with `s3fs` 2026.9.0 sent no request to the store or to the signer, and gave no warning (checked by hand). The control read uses another client there, not the one that the server names. With `s3fs`, the named client cannot do this read through the proxy: Nessie refuses to sign the address of the listener (403), but signs the address of the store (checked by hand). | `storage`, `test_catalog_operations_send_no_storage_request` |
| 5 | Forms of the delegation header | The fixture accepts all forms. Polaris accepts an empty value and `none`. The value `none` is not in the REST specification. Other forms give 403 without data rights. With data rights they give 400 here, because the test Polaris has no token service (STS) for storage. So this record does not show a successful delegation. Lakekeeper and Nessie accept all forms. Lakekeeper ignores the header here and always offers remote signing. Nessie offers it for an empty value and for each value that holds `remote-signing`. A Lakekeeper principal with only the `describe` grant can load a table with each form, and gets no storage settings. A Nessie principal with only read rights gets the same keys as one with all rights. But its signer grant permits only reads: Nessie signs a `GET` and refuses to sign a `PUT` (500) (checked by hand). | `delegation_header` |
| 6 | `add-schema` without `last-column-id` | PyIceberg does not send the field. All eleven images accept the commit and compute the right `last-column-id`, also for a nested column. | `add_schema_without_last_column_id` |
| 7 | Format version 3 | PyIceberg can load, create, change and drop a v3 table, because the server writes the metadata. An upgrade from v2 to v3 raises `ValueError` before a request. Nessie creates a v2 table instead (finding 12). | `format_version_3` |
| 8 | Namespace properties | Absent, null and empty properties load as an empty dictionary (injected). A 406 for an update raises `RESTError` (injected). An update without changes succeeds, but raises `ValidationError` on Lakekeeper (finding 6). | `test_namespace_properties`, `failures` |
| 9 | Missing or denied endpoints | A call for an endpoint that the server does not list raises `NotImplementedError` without a request. `list_views` returns an empty list instead (injected). Polaris answers 403 for each denied operation: `ForbiddenError`. The catalog object itself can be created without any right. Lakekeeper hides the warehouse from a principal without any grant: the catalog object fails with `RESTError` (404). With only the `describe` grant, reads work and each write gives 403. Nessie: finding 10. With only read rights on Nessie, reads work and each write gives 500. A drop of a namespace that is not empty gives 409 instead, also without the right to drop it. | `denied`, `test_missing_endpoints` |
| 10 | Pages and names | All servers split a listing into pages. PyIceberg reads all pages and returns each name once. See [Names](#names). | `listings_and_names` |
| 11 | Sort order | Create and update both work through the public API. | `sort_order` |
| 12 | Keys that servers add | See [Keys that servers add](#keys-that-servers-add). | `server_added_keys`, `declared_location`, `remove_added_table_properties` |
| 13 | Cleanup with `write.metadata.delete-after-commit.enabled` | After a commit, PyIceberg sends a `HEAD` for each old metadata file. The file was gone (404), so no `DELETE` followed. If the storage denies the request, PyIceberg logs a warning and the commit succeeds. For Azure without the `adlfs` package, it gives a Python `UserWarning` instead (injected). Lakekeeper gives the same `UserWarning`, because `s3fs` is missing. With `s3fs` 2026.9.0 the cleanup also fails with a `UserWarning`: the signer of Lakekeeper answers 400 "Delete requests require a body", so no `DELETE` reaches the store (checked by hand). The commit succeeds in both cases. Nessie returns no log of old metadata files, so PyIceberg has nothing to delete. | `metadata_cleanup`, `test_metadata_cleanup_on_azure_without_its_package` |
| 14 | `none` as `noop` | No `Authorization` header is sent. Without an `auth` setting, PyIceberg sends one, also when there is no token. | `no_auth`, `test_noop_sends_no_credential_and_the_default_does` |
| 15 | Changes to a created table | The schema, the format version (2) and the sort order are as requested. The servers add properties, see below. | `server_added_keys` |
| 16 | Exception of each failure | See [Exceptions](#exceptions). | `failures`, `denied`, `test_the_exception_of_each_status` |
| 17 | Views | List, load and drop each work on all servers. `list_tables` does not show a view. | `views` |
| 18 | View listings | An empty listing gives an empty list. PyIceberg reads page 2. A 403 raises `ForbiddenError`, also on page 2 (injected). | `views`, `test_view_listings` |

## Keys that servers add

| Object | Fixture | Polaris | Lakekeeper | Nessie |
|---|---|---|---|---|
| Namespace | `location`. A removal returns success, but the key is still there. | `location`, with a `/` at the end. A removal works, and a table can still be created. | `location`: the root of the warehouse, without a `/`. A removal is refused (400). `namespace_id`: a UUID that a client cannot remove or set. | `location`, with a `/` at the end. A removal returns success, and the default path comes back. |
| Table | `write.parquet.compression-codec=zstd` | `write.parquet.compression-codec=zstd` and `created-at`. The value of `created-at` is the creation time. | Nothing | `created-at`, `gc.enabled=false`, `nessie.catalog.content-id`, `nessie.commit.id` and `nessie.commit.ref` |
| `config` of a loaded table | Nothing | `client.region`, `s3.endpoint`, `s3.path-style-access` | `py-io-impl`, `s3.endpoint`, `scan-planning-mode`, and settings for the region, the path style and the signer | `py-io-impl`, `io-impl`, `s3.endpoint`, `client.region`, `s3.path-style-access`, and settings for the signer |

**Nessie table keys.** A client can remove and set `created-at`. A removal of `gc.enabled` returns success, but the key is still there. A client can set `gc.enabled`. A removal or a set of `nessie.catalog.content-id`, `nessie.commit.id` or `nessie.commit.ref` returns success, but the next load returns the values of the server. Each of these requests still makes a commit on the branch (checked by hand). Nessie stores other keys with this prefix, such as `nessie.user`, and a client can set and remove them.

**Removal of the table properties on the fixture and Polaris.** A client can remove `created-at` and `write.parquet.compression-codec`. They do not come back after a later commit. So they do not stop convergence. But a tool that removes undeclared properties deletes them in its first run, unless it has a rule to keep them. A client can also set `created-at` to any value, in a create and in a commit.

**A namespace `location` that the client declares:**

| Declared value | Fixture | Polaris | Lakekeeper (create only) | Nessie |
|---|---|---|---|---|
| `<warehouse>/<name>`, without a `/` at the end | Kept | Stored with a `/` at the end. The declared and the stored value always differ. | As Polaris | Kept |
| `<warehouse>/<name>`, with a `/` at the end | Kept | Kept | Kept | Kept |
| Another path in the warehouse | Kept | Refused (400), in the default configuration | Stored with a `/` at the end | Kept |
| A path outside the warehouse | Not tested | Not tested | Refused (400) | Kept, also `gs://` on a server with only S3 settings |

A create and an update give the same results, except on Lakekeeper. Lakekeeper refuses each update or removal of the `location` (finding 7). Nessie accepts each update. The script did not create a table in a namespace with a location outside the warehouse.

## Upper case in keys

| Object | Lakekeeper | Nessie |
|---|---|---|
| Namespace | Refuses a key with upper case (400), in a create, an update and a removal | Keeps the case. Two keys that differ only in case are two keys. |
| Table | Keeps the case. Two keys that differ only in case are two keys. | As for a namespace |

The script did not run on the fixture and Polaris.

## A namespace update that sets and removes keys

| Case | Polaris | Lakekeeper | Nessie |
|---|---|---|---|
| Set one key and remove another one | 409. The set is applied, the removal is not. | 200, both applied. PyIceberg raises `ValidationError`. | 200, both applied |
| Remove a key that does not exist, and set one | 409. The set is applied. | 200, applied, without an exception | 200, applied |
| Set and remove the same key | 422 | 200, and the set wins. PyIceberg raises `ValidationError`. | 200, and the set wins |
| Another change next to a refused `location` | Not tested | 400, nothing applied | No request was refused |

The source of Lakekeeper and Nessie suggests one transaction for each request. The results agree with it: no answer left a part of a request applied. The scripts did not break a request on the server in the middle, so they do not prove it.

## Names

| Name | `fixture-1.10.1` | `fixture-unreleased` | `polaris-1.10.0` | `lakekeeper-0.15.3` | `nessie-0.110.2` |
|---|---|---|---|---|---|
| Space, Unicode, upper case | Works | Works | Works | Works | Works |
| Dot in a namespace (`na.me`) | `list_tables` returns the namespace as two levels: `na`, `me` | As 1.10.1 | Works | Refused (400) | Works |
| `/` in a name | Works | Creates the namespace, then answers 400 to every other request | Refused (400) | Works | Works |
| `%` in a name | Works | As for `/` | Works | Works | Works |
| Nested namespace | Works. **A drop of the parent succeeds while the child still holds a table.** | Works. Refuses a drop of the parent (409). | Works. Refuses a drop of the parent (409). | As Polaris | As Polaris |

A listing of the top level does not show nested namespaces. A listing of the parent shows them. After the fixture drops the parent, the table in the child still loads. Example: [`fixture-drops-parent-of-a-namespace.json`](examples/fixture-drops-parent-of-a-namespace.json).

## Exceptions

For an answer with the standard Iceberg error body, or without a body, the message does not hold the status. The status is on the cause: `exc.__cause__.response.status_code`. Two cases differ (injected):

- **An error body of another shape,** as a gateway can send. The message holds the status and the whole body of the answer.
- **A rejected `oauth2` login.** `requests.HTTPError` has no cause. The status is on `exc.response.status_code`. The message holds the token URL.

So a caller that prints the message can show a server body or the token URL.

| Status | Exception |
|---|---|
| 400 | `BadRequestError` |
| 401 | `UnauthorizedError` |
| 403 | `ForbiddenError` |
| 404 | `NoSuchNamespaceError`, `NoSuchTableError` or `NoSuchViewError`. For a commit and for the create of a namespace: `RESTError`. |
| 406, 422 | `RESTError` |
| 409 | Create: `NamespaceAlreadyExistsError` or `TableAlreadyExistsError`. Commit: `CommitFailedException`. Namespace drop: `NamespaceNotEmptyError`. Other calls: `RESTError`. |
| 419 | `AuthorizationExpiredError` |
| 429 | `TooManyRequestsError` |
| 503 | `ServiceUnavailableError`, also for a commit |
| 500, 502, 504 | `ServerError`. For a commit: `CommitStateUnknownException`. |
| Connection closed | `requests.ConnectionError`, without a status |

The real servers gave 400, 401, 403, 404, 409, 422 and 500. Nessie also gives 501 for its token endpoint (`NotImplementedError`). The other rows are injected.

Lakekeeper and Nessie follow this table, with these exceptions:

- Lakekeeper: `ValidationError` for a namespace update that succeeded (finding 6). It has no status and no cause with a status.
- Nessie: 500 for a denied call, and `CommitStateUnknownException` for a denied commit (finding 10).
- Nessie: `list_tables` and `list_views` of a missing namespace return an empty list. The other servers answer 404.
- Nessie: 500 for a create of a table without the field `stage-create`. PyIceberg always sends this field. (Checked by hand.)

A drop of a namespace that holds a table, a view or a nested namespace gives `NamespaceNotEmptyError` (409) on both servers.

## Gaps for Lakekeeper and Nessie

| Not run | Why |
|---|---|
| `no_auth` | It is for a server without authentication. Both servers run with authentication here. |
| `long_pause` | It shows how PyIceberg renews a token, not what the server does. It needs one more server with tokens that live 4 seconds. The results of Polaris cover it. |
| The comparison of data rights and metadata rights in `delegation_header` | It uses the roles of Polaris. On Lakekeeper and Nessie, a principal that may only read (`reader`) replaces it. |
| Storage credentials | The S3 store has no token service (STS). Both servers offered remote signing only. |
| A storage request through the client that the server names | `s3fs` is not a dependency of this project. |
| Other settings and backends: soft delete on Lakekeeper, a persistent store on Nessie | Each server runs with one configuration. |

The five more scripts are `namespace_location_changes`, `key_case`, `change_added_keys`, `table_config` and `keys_that_change_with_other_objects`. They run only on these two servers, so the recorded results of the fixture and Polaris stay as they are.
