#!/usr/bin/env bash
# Put the pinned actionlint release (Linux x86-64) into the folder given as $1.
set -euo pipefail
version=1.7.12
checksum=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8
archive="$(mktemp)"
trap 'rm -f -- "$archive"' EXIT
curl --fail --silent --show-error --location --retry 5 --max-time 60 --output "$archive" \
  "https://github.com/rhysd/actionlint/releases/download/v${version}/actionlint_${version}_linux_amd64.tar.gz"
echo "$checksum  $archive" | sha256sum --check --quiet
tar --extract --gzip --file "$archive" --directory "$1" actionlint
