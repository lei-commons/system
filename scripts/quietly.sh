#!/usr/bin/env bash
# Runs a deploy command with its output held back, because this repository's workflow logs are public (docs
# repository, 04-designs/instance-separation.md, step 2): gcloud and docker print service addresses, revision
# names, image digests, execution links and resource dumps. On success nothing is printed. On failure the last
# lines of the command's output go to stderr, so the log still says why it failed, and the exit code is the
# command's own.
#
#   scripts/quietly.sh docker push "$IMAGE:$GITHUB_SHA"
#   name=$(scripts/quietly.sh --stdout gcloud workflows run ... --format='value(name)')   # keeps stdout for capture
#
# QUIETLY_LINES sets how many lines a failure shows (default 60).
set -uo pipefail

keep_stdout=0
if [ "${1:-}" = "--stdout" ]; then
  keep_stdout=1
  shift
fi
[ "$#" -gt 0 ] || { echo "usage: scripts/quietly.sh [--stdout] command [args...]" >&2; exit 2; }

held="$(mktemp)"
trap 'rm -f "$held"' EXIT

if [ "$keep_stdout" = 1 ]; then
  "$@" 2>"$held"
else
  "$@" >"$held" 2>&1
fi
code=$?

if [ "$code" -ne 0 ]; then
  echo "::group::$1 failed (exit $code); its last lines" >&2
  tail -n "${QUIETLY_LINES:-60}" "$held" >&2
  echo "::endgroup::" >&2
fi
exit "$code"
