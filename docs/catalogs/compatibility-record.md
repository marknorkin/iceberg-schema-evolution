# REST catalog compatibility record

This page records how Apache Iceberg REST catalogs behave with PyIceberg 0.12. The tool does not support REST catalogs yet. The results are input for that work. They describe what happens, not what should happen.

Recorded on 2026-12-27 with PyIceberg 0.12.0, Requests 2.34.2 and urllib3 2.8.0.

## Servers

| Name | Image | Scripts |
|---|---|---|
| `fixture-1.10.1` | `apache/iceberg-rest-fixture:1.10.1` | All |
| `fixture-unreleased` | `apache/iceberg-rest-fixture:latest`, a development build of Iceberg (revision `810f7d3`) | All, except the check without authentication |
| `polaris-1.10.0` | `apache/polaris:1.10.0` | All that apply to Polaris |
| `polaris-1.9.1` | `apache/polaris:1.9.1` | A subset |
| `fixture-1.8.1` to `fixture-1.10.0` | The older published tags of the fixture | Only the `add-schema` check |

The fixture has no published tag for Iceberg 1.11 or 1.12. [`servers.py`](../../testsrc/iceberg_schema_evolution/contract/servers.py) pins each image by digest.

## How the evidence is made

- **Real server:** the container scripts in [`test_server_contract.py`](../../testsrc/iceberg_schema_evolution/contract/test_server_contract.py). The results are in [`expected/`](../../testsrc/iceberg_schema_evolution/contract/expected/), one file for each server. The sanitized HTTP traffic is in [`traces/`](traces/), one file for each script.
- **Injected:** a local proxy gives an answer that a real server does not give on demand, such as 429. The scripts are in [`test_injected_answers.py`](../../testsrc/iceberg_schema_evolution/contract/test_injected_answers.py). They show what PyIceberg does. They do not show that a server gives this answer.

A script passes when the behaviour is the same as recorded. A recorded failure is therefore a passing script.

Run the container scripts with `uv run task contract`. They need Docker. CI does not run them, so CI does not detect a change in a server. CI runs the injected scripts and the trace checks in `uv run task test`.

To record again, run `CONTRACT_RECORD=1 uv run task contract`. Then review the difference in Git.

**What the traces leave out:** the `Authorization`, `Cookie` and `Set-Cookie` headers, the bodies of token requests and responses, and each sensitive property. All credentials are synthetic. [`test_trace_safety.py`](../../testsrc/iceberg_schema_evolution/contract/test_trace_safety.py) checks these rules, also on the published files.

## Findings that need a decision

1. **Polaris changes a namespace partly and then answers 409.** One request sets a property and removes another one. Polaris 1.9.1 and 1.10.0 apply the set, skip the removal and answer 409 "Concurrent modification". No other client was active. The same request without PyIceberg gives the same result. Separate requests for the set and the removal work. So a 409 for a namespace update does not mean that nothing changed.
2. **The default delegation header needs data rights on Polaris.** PyIceberg sends `X-Iceberg-Access-Delegation: vended-credentials` when the header is not set. Polaris then refuses to load or create a table (403) for a principal that has only metadata rights. An empty header value works.
3. **A token of one table stays on the session.** This applies with `auth: {type: noop}`. If a table's `config` holds a `token`, PyIceberg sends it with a commit, and then with every later request, also for other objects. (Injected.)
4. **PyIceberg repeats a write after 401 or 419.** It repeats each call once, also creates, commits and drops. It repeats no call for another status. (Injected; real server for 401.)
5. **PyIceberg sets no timeout.** A server that never answers blocks the caller. (Injected.)

No script saw a storage request that was not expected.

## Results for each open point

| Point | Result |
|---|---|
| Form of the delegation header | An empty value (`header.X-Iceberg-Access-Delegation: ""`). All servers under test accept it, and no answer held storage credentials. |
| Keys that a server owns | See [Keys that servers add](#keys-that-servers-add). No key changed between two reads that were two seconds apart. |
| Authentication modes that work | `none` on the fixture. On Polaris: `token`, `credential` and `oauth2`, the last two with an issuer on the same host and on a separate address. No mode is disabled. See the limits in item 2 below. |
| Exception and status of each failure | See [Exceptions](#exceptions). |
| View listing, and a namespace drop with a view | Both servers list views. Both refuse to drop a namespace that holds a view (409), and the view stays. |
| Oldest fixture that accepts `add-schema` without `last-column-id` | 1.8.1, the oldest published tag. The floor is 1.8.1 or older. |

## Checklist

| # | Item | Result | Evidence |
|---|---|---|---|
| 1 | Every operation through the public `RestCatalog` class | Works on both servers, with one exception: finding 1. No script uses a private PyIceberg name. A test checks this. | `operations`, `test_the_scripts_use_only_the_public_pyiceberg_api` |
| 2 | OAuth flows, issuers, token refresh, rejected credential | Both flows work with both issuers. After a pause longer than the life of the token, `oauth2` and `credential` continue. A static `token` fails with `UnauthorizedError`. If the server rejects a token before it expires, `credential` logs in again, but `oauth2` repeats the call with the same token and fails (injected). `oauth2` never reuses a token that lives 60 seconds or less (injected). A wrong secret raises `OAuthError` for `credential` and `requests.HTTPError` for `oauth2`. | `auth_modes`, `test_long_pause`, `test_a_token_that_the_server_rejects_once` |
| 3 | Effective URI, `prefix` and `warehouse` | Readable from `catalog.uri` and `catalog.properties`. Polaris sets the `prefix`. A changed URI and `warehouse` are injected. | `server_added_keys`, `test_the_effective_settings_are_public` |
| 4 | Storage requests | None for a load, a schema commit or a property commit. Checked with S3 on real servers, and with S3, GCS and Azure locations (injected). A control read proves that the listener sees the storage client. | `storage`, `test_a_load_and_a_schema_commit_send_no_storage_request` |
| 5 | Forms of the delegation header | The fixture accepts all forms. Polaris accepts an empty value and `none`. The value `none` is not in the REST specification. Other forms give 403 without data rights. With data rights they give 400 here, because the test Polaris has no token service (STS) for storage. So this record does not show a successful delegation. | `delegation_header` |
| 6 | `add-schema` without `last-column-id` | PyIceberg does not send the field. All nine images accept the commit and compute the right `last-column-id`, also for a nested column. | `add_schema_without_last_column_id` |
| 7 | Format version 3 | PyIceberg can load, create, change and drop a v3 table, because the server writes the metadata. An upgrade from v2 to v3 raises `ValueError` before a request. | `format_version_3` |
| 8 | Namespace properties | Absent, null and empty properties load as an empty dictionary (injected). A 406 for an update raises `RESTError` (injected). An update without changes succeeds. | `test_namespace_properties`, `failures` |
| 9 | Missing or denied endpoints | A call for an endpoint that the server does not list raises `NotImplementedError` without a request. `list_views` returns an empty list instead (injected). Polaris answers 403 for each denied operation: `ForbiddenError`. The catalog object itself can be created without any right. | `denied`, `test_missing_endpoints` |
| 10 | Pages and names | Both servers split a listing into pages, and PyIceberg reads all pages. See [Names](#names). | `listings_and_names` |
| 11 | Sort order | Create and update both work through the public API. | `sort_order` |
| 12 | Keys that servers add | See [Keys that servers add](#keys-that-servers-add). | `server_added_keys` |
| 13 | Cleanup with `write.metadata.delete-after-commit.enabled` | After a commit, PyIceberg sends a `HEAD` for each old metadata file. The file was gone (404), so no `DELETE` followed. If the storage denies the request, PyIceberg logs a warning and the commit succeeds. For Azure without the `adlfs` package, it gives a Python `UserWarning` instead (injected). | `metadata_cleanup`, `test_metadata_cleanup_on_azure_without_its_package` |
| 14 | `none` as `noop` | No `Authorization` header is sent. Without an `auth` setting, PyIceberg sends one, also when there is no token. | `no_auth`, `test_noop_sends_no_credential_and_the_default_does` |
| 15 | Changes to a created table | The schema, the format version (2) and the sort order are as requested. The servers add properties, see below. | `server_added_keys` |
| 16 | Exception of each failure | See [Exceptions](#exceptions). | `failures`, `denied`, `test_the_exception_of_each_status` |
| 17 | Views | List, load and drop each work on both servers. `list_tables` does not show a view. | `views` |
| 18 | View listings | An empty listing gives an empty list. PyIceberg reads page 2. A 403 raises `ForbiddenError`, also on page 2 (injected). | `views`, `test_view_listings` |

## Keys that servers add

| Object | Fixture | Polaris |
|---|---|---|
| Namespace | `location`. A removal returns success, but the key is still there. | `location`, with a `/` at the end. A removal works, and a table can still be created. |
| Table | `write.parquet.compression-codec=zstd` | `write.parquet.compression-codec=zstd` and `created-at`. The value of `created-at` is the creation time. |
| `config` of a loaded table | Nothing | `client.region`, `s3.endpoint`, `s3.path-style-access` |

The record does not show if Polaris lets a client remove `created-at`.

## Names

| Name | `fixture-1.10.1` | `fixture-unreleased` | `polaris-1.10.0` |
|---|---|---|---|
| Space, Unicode, upper case | Works | Works | Works |
| Dot in a namespace (`na.me`) | `list_tables` returns the namespace as two levels: `na`, `me` | As 1.10.1 | Works |
| `/` in a name | Works | Creates the namespace, then answers 400 to every other request | Refused (400) |
| `%` in a name | Works | As for `/` | Works |
| Nested namespace | Works. **A drop of the parent succeeds while the child still holds a table.** | Works. Refuses a drop of the parent (409). | Works. Refuses a drop of the parent (409). |

A listing of the top level does not show nested namespaces. A listing of the parent shows them.

## Exceptions

The message of an exception does not hold the status. The status is on its cause: `exc.__cause__.response.status_code`.

| Status | Exception |
|---|---|
| 400 | `BadRequestError` |
| 401 | `UnauthorizedError` |
| 403 | `ForbiddenError` |
| 404 | `NoSuchNamespaceError`, `NoSuchTableError` or `NoSuchViewError`. For a commit: `RESTError`. |
| 406, 422 | `RESTError` |
| 409 | Create: `NamespaceAlreadyExistsError` or `TableAlreadyExistsError`. Commit: `CommitFailedException`. Namespace drop: `NamespaceNotEmptyError`. Other calls: `RESTError`. |
| 419 | `AuthorizationExpiredError` |
| 429 | `TooManyRequestsError` |
| 503 | `ServiceUnavailableError`, also for a commit |
| 500, 502, 504 | `ServerError`. For a commit: `CommitStateUnknownException`. |
| Connection closed | `requests.ConnectionError`, without a status |

The real servers gave 400, 401, 403, 404, 409 and 422. The other rows are injected.
