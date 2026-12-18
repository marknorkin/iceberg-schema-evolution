# Trivy ignore policy for the image gate (`trivy convert --ignore-policy`). The scan already keeps only fixable
# CRITICAL/HIGH findings not listed in .github/trivyignore. Whatever this policy leaves fails the job: a vulnerability
# in a Python package, which a uv.lock bump fixes (docs/security.md "Image vulnerability scanning").
#
# Ignored here, so reported (job summary, code scanning) but never failing:
#   - Debian packages (pkg:deb). The image runs `apt-get upgrade`, so every build already has every Debian fix that
#     exists; a finding left is one Debian hasn't shipped, or one fixed after the image was built. The second kind is
#     tracked by image-scan.yaml (the `image-cves` issue: cut a patch release). Blocking a PR or a release on either
#     would not make the image any better than the one it replaces.
#   - Java archives (pkg:maven): the Iceberg runtime and sqlite-jdbc jars, and the Hadoop/Jackson/Netty/... jars
#     bundled in pyspark. Their versions come with the pinned Iceberg runtime and pyspark releases, and this repo can't
#     bump them on its own.
package trivy

import rego.v1

default ignore := false

ignore if startswith(input.PkgIdentifier.PURL, "pkg:deb/")

ignore if startswith(input.PkgIdentifier.PURL, "pkg:maven/")
