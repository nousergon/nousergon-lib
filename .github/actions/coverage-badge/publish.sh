#!/usr/bin/env bash
# Publish PERCENT as the shields.io endpoint document that a README coverage badge renders:
# https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/OWNER/REPO/badges/coverage.json
set -euo pipefail

[[ "${PERCENT:-}" =~ ^[0-9]+(\.[0-9]+)?$ ]] || { echo "::error::the coverage percentage is not a number: '${PERCENT:-}'" >&2; exit 1; }
URL="repos/${GITHUB_REPOSITORY}/contents/coverage.json"
BADGE="$(jq -n --arg p "$PERCENT" '($p | tonumber) as $n | {schemaVersion: 1, label: "coverage", message: "\($p)%",
  color: (if $n >= 90 then "brightgreen" elif $n >= 80 then "green" elif $n >= 60 then "yellow" else "red" end)}')"

# Two pushes seconds apart run this at the same time. Only the run for the newest commit publishes, and a
# write that loses the race reads the file again and retries, so a green commit never turns main red.
HEAD_SHA="$(gh api "repos/${GITHUB_REPOSITORY}/commits/${GITHUB_REF_NAME}" --jq '.sha')"
if [ "$HEAD_SHA" != "$GITHUB_SHA" ]; then
  echo "${GITHUB_REF_NAME} is now ${HEAD_SHA:0:12}; the newer push publishes"
  exit 0
fi
for attempt in 1 2 3; do
  # A missing file means that the badges branch is gone. That fails here instead of being created again.
  FILE="$(gh api "${URL}?ref=badges")"
  if [ "$(jq -r '.content | gsub("\n"; "") | @base64d' <<< "$FILE" | jq -cS .)" = "$(jq -cS . <<< "$BADGE")" ]; then
    echo "coverage unchanged at ${PERCENT}%"
    exit 0
  fi
  if gh api --method PUT "$URL" -f branch=badges -f message="chore(badges): coverage ${PERCENT}% from ${GITHUB_SHA}" \
      -f sha="$(jq -r .sha <<< "$FILE")" -f content="$(jq -n --argjson b "$BADGE" -r '$b | tojson | @base64')" --jq '.commit.sha'; then
    exit 0
  fi
  echo "::warning::the badge write failed (attempt ${attempt} of 3)" >&2
  sleep "${BACKOFF_S:-3}"
done
echo "::error::could not publish the coverage badge" >&2
exit 1
