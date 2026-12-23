#!/usr/bin/env bash
set -euo pipefail

export GH_TOKEN="${GH_PAT:-${GITHUB_TOKEN:-}}"
if timeout 30s gh api --silent --method POST \
  repos/eookodik/Cross-Sport-Parlay-Builder/dispatches \
  -f event_type=model-updated; then
  echo "Notified Cross-Sport-Parlay-Builder."
elif [ -z "${GH_PAT:-}" ]; then
  echo "::warning::Could not notify Cross-Sport-Parlay-Builder. Configure GH_PAT with cross-repository access."
else
  echo "::error::Failed to notify Cross-Sport-Parlay-Builder using GH_PAT."
  exit 1
fi
