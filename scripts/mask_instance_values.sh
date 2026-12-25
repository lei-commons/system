#!/usr/bin/env bash
# Hides the instance's derived values in a public workflow log (docs repository, 04-designs/instance-separation.md,
# step 2). The project, region and identities are organisation secrets, which GitHub hides wherever they appear;
# values derived from them it can't match, so each deploy job runs this right after signing in:
#
#   - the project number, from the Workload Identity provider's path (projects/<number>/locations/...), which
#     is part of every service's address and of resource names;
#   - the image path (IMAGE) and the registry host, if set.
#
# A step that reads another derived value (a service's address) masks it itself: echo "::add-mask::$VALUE".
# Masking is best effort; the deploy steps also keep gcloud and docker quiet (scripts/quietly.sh).
#
# Reads GCP_WIF_PROVIDER, and IMAGE and REGION if set. Prints workflow commands only, never a value.
set -euo pipefail

mask() { [ -n "${1:-}" ] && echo "::add-mask::$1"; return 0; }

wif="${GCP_WIF_PROVIDER:-}"
if [[ "$wif" =~ ^projects/([0-9]+)/ ]]; then
  mask "${BASH_REMATCH[1]}"
else
  echo "::warning::GCP_WIF_PROVIDER isn't set or isn't a provider path; the project number can't be masked"
fi
mask "${IMAGE:-}"
[ -n "${REGION:-}" ] && mask "${REGION}-docker.pkg.dev"
exit 0
