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
# Secrets (via env or K8S secrets):
#   DB_USER, DB_PASSWORD, S3_ACCESS_KEY, S3_SECRET_KEY
#
# Optional:
#   MODE, DDL_FORMAT, ALLOW_DROPS, ALLOW_FORMAT_UPGRADE, MAX_FORMAT_VERSION, LOG_LEVEL, S3_REGION,
#   SPARK_CONF (newline-separated KEY=VALUE), EXTRA_ARGS, SCHEMAS_GIT_SHA
###############################################################################
set -euo pipefail

CLI="iceberg-schema-evolution"

# ---------------------------------------------------------------------------
# Arbitrary UID (e.g. OpenShift): the JVM's login fails for a UID with no passwd
# entry, so add one. Same approach as Apache Spark's Kubernetes entrypoint.
# ---------------------------------------------------------------------------
if ! whoami >/dev/null 2>&1 && [[ -w /etc/passwd ]]; then
    echo "app-$(id -u):x:$(id -u):$(id -g):arbitrary uid:/tmp:/usr/sbin/nologin" >> /etc/passwd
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
    "DB_USER"
    "DB_PASSWORD"
    "S3_ACCESS_KEY"
    "S3_SECRET_KEY"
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

# Extra local Spark config: one KEY=VALUE per line (values may contain spaces), e.g.
#   SPARK_CONF=$'spark.jars.repositories=https://nexus.example.com/maven\nspark.driver.memory=2g'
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
    --db-user      "${DB_USER}"
    --db-password  "${DB_PASSWORD}"
    --s3-endpoint  "${S3_ENDPOINT}"
    --s3-access-key "${S3_ACCESS_KEY}"
    --s3-secret-key "${S3_SECRET_KEY}"
    --s3-region    "${S3_REGION:-us-east-1}"
)

# Allow callers to append arbitrary extra flags.
if [[ -n "${EXTRA_ARGS:-}" ]]; then
    # Word-split EXTRA_ARGS intentionally.
    # shellcheck disable=SC2206
    CMD+=(${EXTRA_ARGS})
fi

# ---------------------------------------------------------------------------
# Execute
# ---------------------------------------------------------------------------
echo "▶ Running schema evolution CLI (mode=${MODE:-dry-run})"
echo "  Schemas dir:          ${SCHEMAS_DIR}"
echo "  Schemas commit (SHA): ${SCHEMAS_GIT_SHA:-not provided}"
echo "  Target catalog:       ${TARGET_CATALOG_NAME}"
exec "${CMD[@]}"
