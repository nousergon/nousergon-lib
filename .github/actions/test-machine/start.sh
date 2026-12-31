#!/usr/bin/env bash
# Starts the machine, waits until it has switched itself off after the second check, and prints what the checks said.
set -euo pipefail
if ! [ -f "$FILES/user-data" ] || ! [ -f "$FILES/$CHECK" ]; then echo "::error::the folder has no user-data or no $CHECK"; exit 1; fi
folder=$(mktemp -d -p "$RUNNER_TEMP")
cp -r "$FILES/." "$folder/seed"
cp "$GITHUB_ACTION_PATH/after-start.sh" "$folder/seed/"
cd "$folder"
sudo chmod 666 /dev/kvm
{ sudo apt-get update -qq && sudo apt-get install -y -qq qemu-system-x86 qemu-utils genisoimage; } > /dev/null

# The newest image, as a new server gets it.
images=$(curl -fsSI -o /dev/null -w '%{redirect_url}' https://cdn.amazonlinux.com/al2023/os-images/latest/)kvm
curl -fsS --retry 3 -o sums "$images/SHA256SUMS"
image=$(awk '{ sub(/^\*/, "", $2); print $2; exit }' sums)
curl -fsS --retry 3 -O "$images/$image"
sha256sum --check --strict sums
qemu-img create -q -f qcow2 -F qcow2 -b "$image" disk.qcow2 "${DISK}G"

# The wait and the check go in as vendor data, so the caller's user data stays the text that a real server gets.
printf 'instance-id: test-machine\nlocal-hostname: test-machine\n' > seed/meta-data
cat > seed/vendor-data <<EOF
#cloud-config
bootcmd:
  - mkdir -p /run/test-machine
  - mount -o ro /dev/disk/by-label/cidata /run/test-machine
  - systemd-run --quiet --no-block --unit test-machine bash /run/test-machine/after-start.sh "$CHECK"
EOF
genisoimage -quiet -V cidata -r -J -o seed.iso seed

off=yes
timeout "${MINUTES}m" qemu-system-x86_64 -machine q35,accel=kvm -cpu host -smp 2 -m "$MEMORY" -display none \
  -serial file:console.log -serial file:check.log -nic user,model=virtio-net-pci \
  -drive file=disk.qcow2,if=virtio,cache=unsafe -drive file=seed.iso,if=virtio,format=raw,readonly=on \
  || { off=; echo "::error::the machine did not switch itself off within $MINUTES minutes"; }
tr -d '\r' < check.log
[ "$off" ] && [ "$(grep -c '^test-machine: start [12]: healthy$' <(tr -d '\r' < check.log))" = 2 ] || {
  echo "::group::The machine's console"; tail -n 200 console.log; echo "::endgroup::"
  exit 1
}
