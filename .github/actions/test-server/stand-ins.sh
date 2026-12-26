#!/usr/bin/env bash
# In the test machine, before anything of the server's own: stand-ins for what it reaches. Nothing here is real, so the
# test needs no key, and it proves neither real rights nor real data.
set -eu
umask 022
src=/run/test-machine own=/opt/test-server
# PostgreSQL is the version that the server itself installs: Amazon Linux allows one per machine.
dnf -y -q install awscli-2 postgresql17-server postgresql17-contrib nftables > /dev/null
# AWS: moto's server, also at the address where a machine asks who it is.
python3.12 -m venv $own/moto
$own/moto/bin/pip install -q 'moto[server]==5.*'
cp $src/seed.json $src/seed.py $own/
cat > /etc/systemd/system/test-server-aws.service <<'UNIT'
[Unit]
After=network-pre.target
Before=network-online.target
[Service]
ExecStartPre=/usr/sbin/ip address replace 169.254.169.254/32 dev lo
Environment=MOTO_IAM_LOAD_MANAGED_POLICIES=0
# Its own port, because a web server takes port 80 on every address.
ExecStartPre=/usr/sbin/nft 'add table ip test_server; add chain ip test_server out { type nat hook output priority -100; }; add rule ip test_server out ip daddr 169.254.169.254 tcp dport 80 redirect to :5000'
ExecStart=/opt/test-server/moto/bin/moto_server -H 0.0.0.0 -p 5000
ExecStartPost=/opt/test-server/moto/bin/python /opt/test-server/seed.py
Restart=always
[Install]
WantedBy=multi-user.target
UNIT
# The caller's repository at the commit under test, in place of GitHub.
git clone -q --bare $src/source.bundle $own/source.git
git config --system url.file://$own/source.git.insteadOf "$(cat $src/repository)"
git config --system --add safe.directory '*'
echo 'AWS_ENDPOINT_URL=http://169.254.169.254 AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test AWS_DEFAULT_REGION=us-east-1' | tr ' ' '\n' > /etc/test-server.env
mkdir -p /etc/systemd/system.conf.d
printf '[Manager]\nDefaultEnvironment=%s\n' "$(tr '\n' ' ' < /etc/test-server.env)" > /etc/systemd/system.conf.d/test-server.conf
# The server under its own names.
cat $src/hosts >> /etc/hosts
cp $src/crt /etc/pki/ca-trust/source/anchors/test-server.crt; update-ca-trust
while read -r path; do mkdir -p "$(dirname "$path")"; cp $src/crt "$path.crt"; cp $src/key "$path.key"; done < $src/certificates
# The database.
postgresql-setup --initdb > /dev/null
( cd /var/lib/pgsql/data; install -o postgres -g postgres -m 600 $src/key server.key; install -o postgres -g postgres $src/crt server.crt )
printf "ssl = on\nlisten_addresses = '127.0.0.1'\n" >> /var/lib/pgsql/data/postgresql.conf
printf "local all all peer\nhost all all 127.0.0.1/32 scram-sha-256\n" > /var/lib/pgsql/data/pg_hba.conf
systemctl daemon-reexec
systemctl enable -q --now test-server-aws postgresql
runuser -u postgres -- psql -qc "create role test superuser login password 'test'" -c "create database test owner test"
echo "stand-ins ready"
