#!/usr/bin/env bash
set -euo pipefail

action_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
tools="${1:?tools directory is required}"
package="${2:?package spec is required}"

uv --no-config venv --python 3.12 --managed-python "$tools/venv"
uv --no-config pip install --python "$tools/venv/bin/python" --only-binary :all: \
  --requirements "$action_dir/requirements.txt" "$package"
npm install --prefix "$tools" --ignore-scripts --no-audit --no-fund 'jscpd@5.4.4'
