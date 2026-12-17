# Trivy ignore policy for the image gate (`trivy convert --ignore-policy`). The scan already keeps only fixable
# CRITICAL/HIGH findings not listed in .github/trivyignore. Whatever this policy leaves fails the job: a vulnerability
# in a Debian or Python package, which a base-image rebuild or a uv.lock bump can fix.
#
# Ignored here, so reported (job summary, code scanning) but never failing: Java archives (pkg:maven). That is the
# Iceberg runtime and sqlite-jdbc jars, and the Hadoop/Jackson/Netty/... jars bundled in pyspark. Their versions
# come with the pinned Iceberg runtime and pyspark releases, and this repo can't bump them on its own. Triage:
# docs/security.md "Image vulnerability scanning".
package trivy

import rego.v1

default ignore := false

ignore if startswith(input.PkgIdentifier.PURL, "pkg:maven/")
