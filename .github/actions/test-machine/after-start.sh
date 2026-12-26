#!/usr/bin/env bash
# In the machine, at each start: wait for cloud-init, run the caller's check ($1), then start again or switch off.
exec > /dev/ttyS1 2>&1
start=$([ -e /var/lib/test-machine ] && echo 2 || echo 1)
echo "test-machine: start $start"
if cloud-init status --wait > /dev/null; then
  bash "/run/test-machine/$1"; status=$?
else
  tail -n 100 /var/log/cloud-init-output.log; status="cloud-init failed"
  # What stopped it is often a unit, and only the journal has that unit's words.
  journalctl -b -o short-monotonic --no-hostname _TRANSPORT=stdout + _PID=1 | tail -n 300
fi
[ "$status" = 0 ] && echo "test-machine: start $start: healthy" || echo "test-machine: start $start: not healthy ($status)"
# A machine that is not healthy after its first start says no more by starting again.
if [ "$start" = 1 ] && [ "$status" = 0 ]; then touch /var/lib/test-machine; systemctl reboot; else systemctl poweroff; fi
