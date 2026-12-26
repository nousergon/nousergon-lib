"""Writes the start files of a test server into the folder $1. The caller's checkout is the working directory; $2 is its
settings file and $3 the products to install: folders with commas, or `all`."""

import base64
import hashlib
import json
import pathlib
import re
import shlex
import shutil
import subprocess
import sys

import yaml

HERE = pathlib.Path(__file__).parent


def run(*argv: object, **more: object) -> str:
    return subprocess.run([str(a) for a in argv], check=True, stdout=subprocess.PIPE, text=True, **more).stdout


def git(*argv: object) -> str:
    return run("git", "-c", "user.name=test-server", "-c", "user.email=test-server", "-C", tree, *argv)


out = pathlib.Path(sys.argv[1]).resolve()
out.mkdir(parents=True)
settings = yaml.safe_load(pathlib.Path(sys.argv[2]).read_text())
tree = out.parent / "test-server-tree"
run("git", "clone", "-q", ".", tree)
server = tree / settings["server"]

listed = [
    pathlib.PurePath(p).parent.as_posix() for p in yaml.safe_load((server / "products.yaml").read_text())["products"]
]
products = sys.argv[3]
if products != "all" and (unknown := set(products.split(",")) - set(listed)):
    sys.exit(f"not in products.yaml: {', '.join(sorted(unknown))}")
print("products to install:", products)
(out / "products").write_text(products + "\n")

# What has no stand-in is left out of the tree under test, as the settings say and why.
for name, keys in settings.get("leave_out", {}).items():
    config = yaml.safe_load((tree / name).read_text())
    for key in keys:
        *path, last = key.split(".")
        part = config
        for step in path:
            part = part[step]
        del part[last]  # one that is gone fails here, so an old entry can't stay
    (tree / name).write_text(yaml.safe_dump(config, sort_keys=False))
# A staged release installs nothing, and the test is about the day it is not staged any more.
config = yaml.safe_load((server / "config.yaml").read_text())
deploy, release = config["deploy"], config["deploy"]["release"]
release["staged"] = False
text = yaml.safe_dump(config, sort_keys=False)
(server / "config.yaml").write_text(text)
# One commit without parents, because the runner's checkout has no history.
git("checkout", "-q", "--orphan", "under-test")
git("commit", "-qam", "test-server")
git("branch", "-M", "under-test", "main")
git("bundle", "create", "-q", out / "source.bundle", "HEAD", "main")
(out / "repository").write_text(f"https://github.com/{deploy['source']['repository']}.git\n")
(out / "server").write_text(f"server={shlex.quote(deploy['product'])} root={shlex.quote(deploy['root'])}\n")

# The first start's file is an OpenTofu template with these three values.
start = (server / "user-data.yaml").read_text()
for name, value in {
    "base64encode(config)": base64.b64encode(text.encode()).decode(),
    "lock_url": deploy["release_url_template"]
    .replace("{version}", release["version"])
    .replace("{asset}", deploy["lock_asset"]),
    "lock_sha256": release["lock_sha256"],
}.items():
    start = start.replace("${" + name + "}", value)
data = yaml.safe_load(start)
first = "set -eu\nbash /run/test-machine/stand-ins.sh\nset -a; . /etc/test-server.env; set +a\n"
data["runcmd"] = [first + data["runcmd"][0], *data["runcmd"][1:]]
data["output"] = {"all": ">> /var/log/cloud-init-output.log"}
(out / "user-data").write_text("#cloud-config\n" + json.dumps(data))

# The server asks its own public names, and must get itself with a certificate that it trusts: one of an authority made
# here. A single certificate for both parts doesn't do, because Rust's clients refuse an authority's own from a server.
names = settings.get("hostnames", [])
(out / "names").write_text(
    f"basicConstraints = critical, CA:FALSE\nsubjectAltName = {','.join(f'DNS:{n}' for n in [*names, 'localhost'])}\n"
)
new_key = ["openssl", "req", "-newkey", "rsa:2048", "-nodes"]
sign = ["openssl", "x509", "-req", "-days", "30", "-CA", out / "ca", "-CAkey", out / "ca-key", "-CAcreateserial"]
for command in (
    [*new_key, "-x509", "-days", "30", "-subj", "/CN=test-authority", "-keyout", out / "ca-key", "-out", out / "ca"],
    [*new_key, "-subj", "/CN=test-server", "-keyout", out / "key", "-out", out / "request"],
    [*sign, "-in", out / "request", "-extfile", out / "names", "-out", out / "crt"],
):
    run(*command, stderr=subprocess.DEVNULL)
(out / "hosts").write_text("".join(f"127.0.0.1 {n}\n" for n in names))
(out / "certificates").write_text("".join(f"{c}\n" for c in settings.get("certificates", [])))
key, crt = (out / "key").read_text(), (out / "crt").read_text()
made_up = {
    "database": "postgresql://test:test@127.0.0.1:5432/test?sslmode=require",
    "certificate": crt + key,
    # The form in which GitHub gives an App's key.
    "key": run("openssl", "rsa", "-in", out / "key", "-traditional", stderr=subprocess.DEVNULL),
}
found = set(settings["parameters"].get("also", []))
for prefix in settings["parameters"]["prefixes"]:
    # Every parameter that a tracked file names, so a new one needs no change here.
    named = re.findall(rf"(?<![\w./-]){re.escape(prefix)}[\w./-]*\w", git("grep", "-hF", prefix, "HEAD"))
    if not named:
        sys.exit(f"no file names a parameter under {prefix}")
    found |= set(named)
parameters = {}
for name in sorted(found):
    parameters[name] = "sk-test-" + hashlib.sha256(name.encode()).hexdigest()  # each its own
    for ending, value in settings["parameters"].get("values", {}).items():
        if name.endswith(ending):
            parameters[name] = made_up.get(value, value)
objects = [
    [bucket, prefix + file.name, file.read_text()]
    for bucket, folders in settings.get("buckets", {}).items()
    for prefix, pattern in (folders or {}).items()
    for file in sorted(tree.glob(pattern))
]
(out / "seed.json").write_text(
    json.dumps({"parameters": parameters, "buckets": list(settings.get("buckets", {})), "objects": objects})
)
for file in ("stand-ins.sh", "seed.py", "check.sh", "why.py"):
    shutil.copy(HERE / file, out)
shutil.rmtree(tree)
print(f"{len(parameters)} made-up parameters, {len(objects)} objects")
