#!/usr/bin/env bash
# host_locks.sh PACKAGE PIN SOURCES LOCKS ENVIRONMENTS: compile each SOURCES/<name>.in into LOCKS/<name>-host.lock, with
# every distribution hashed, and prove that a host can install it, in ENVIRONMENTS/<name>. PIN is what follows
# "PACKAGE[extras]": "==1.2.3" for a published version, " @ file:///path/to/file.whl" for a wheel under test.
set -euo pipefail
package=$1 pin=$2 sources=$3 locks=$4 environments=$5
mkdir -p "$locks" "$environments"
# PyPI's servers show a new version at different times: one that has it proves nothing about the next.
retry() {
  for _ in $(seq 7); do if "$@"; then return; fi; sleep 45; done
  "$@"
}
for source in "$sources"/*.in; do
  name=$(basename "$source" .in)
  pinned=$environments/$name.in
  sed "s|^$package\(\[.*\]\)\$|$package\1$pin|" "$source" > "$pinned"
  grep -qF "]$pin" "$pinned" # without its pin the lock would hold whatever version is newest
  rm -f "$locks/$name-host.lock" # uv keeps the hashes of a lock it finds there
  retry uv --no-config pip compile --quiet --universal --python-version 3.12 --generate-hashes --no-header \
    --no-annotate --refresh-package "$package" --output-file "$locks/$name-host.lock" "$pinned"
  # As nousergon_lib.host_release installs it.
  python3.12 -m venv "$environments/$name"
  retry "$environments/$name/bin/pip" install --quiet --no-deps --require-hashes -r "$locks/$name-host.lock"
  "$environments/$name/bin/python" -m pip check
  # uv and pip only warn about an extra that a package does not have, and leave its packages out.
  "$environments/$name/bin/python" -I - "$source" <<'EOF'
import re, sys
from importlib.metadata import metadata
for package, extras in re.findall(r"^([\w.-]+)\[(.+?)\]", open(sys.argv[1]).read(), re.M):
    missing = set(extras.split(",")) - set(metadata(package).get_all("Provides-Extra") or [])
    if missing:
        sys.exit(f"{package} has no extra {sorted(missing)}")
EOF
done
