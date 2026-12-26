#!/usr/bin/env bash
# In the test machine, after each of its two starts: the server itself is applied, and each product installs and is healthy.
# The second time a product is there already, so its deploy only proves that it came back.
. /run/test-machine/server  # its name, which its units start with, and its root
set -a; . /etc/test-server.env; set +a
lib() { HOME=/root TMPDIR=/var/tmp "$root/current/venv/bin/python" -I "$@"; }
bad=0
# A service that is still starting is not a fault. One failed unit makes this say no as well, so the checks below decide.
timeout 10m systemctl is-system-running --wait > /dev/null || true
if systemctl start "$server-apply.service"; then
  echo "ok      the server itself"
else
  echo "FAILED  the server itself"; journalctl -b -u "$server-apply" -o cat | tail -n 40; exit 1
fi
products=$(cat /run/test-machine/products)
if [ "$products" = all ]; then
  # As a new server does it: one after the other, in the list's order and under this unit's memory limit.
  if systemctl start "$server-products.service"; then echo "ok      every product"; else echo "FAILED  every product"; bad=1; fi
  said=$(journalctl -b -u "$server-products" -o cat)
  grep -E 'deploy-missing|memory_peak' <<< "$said"
  products=$(sed -n 's/.*"product": "\(.*\)\/config.yaml", "outcome": "failed.*/\1/p' <<< "$said" | paste -sd,)
fi
for product in ${products//,/ }; do
  if lib -m nousergon_lib.host_deploy --config "$root/source/$product/config.yaml" deploy > /tmp/deploy.log 2>&1; then
    echo "ok      $product"
  else
    # The deployer keeps back what a refusing command said, since a real one can name a secret. Nothing is real here.
    echo "FAILED  $product"; bad=1; { tail -n 25 /tmp/deploy.log; lib /run/test-machine/why.py "$root/source/$product/config.yaml"; } 2>&1 | cut -c 1-600 | tail -n 80
  fi
done
while read -r unit _; do
  echo "failed unit  $unit"; journalctl -b -u "$unit" -o cat | tail -n 6 | cut -c 1-400 | sed 's/^/      /'
done < <(systemctl list-units --failed --plain --no-legend)
free -m | sed -n 2p; echo "up for $(cut -d. -f1 /proc/uptime) s"
exit $bad
