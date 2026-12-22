"""A fake GitHub for the release channel's tests: a `gh` executable over a JSON state file.

`gh <args>` replays what the real gh CLI prints and exits with for the calls the channel makes,
recorded by probing gh 2.89.0 against api.github.com:

* `gh api` prints the response body on stdout even on an error, and `gh: <message> (HTTP <code>)`
  on stderr, exit 1 (`Not Found (HTTP 404)`, `Bad credentials (HTTP 401)`).
* With no credentials every command exits 4 before any request, with the `gh auth login` hint.
* `gh release upload|edit|download` resolve the tag with gh's `FetchRelease`
  (cli/cli pkg/cmd/release/shared/fetch.go): a REST `GET releases/tags/<tag>` for a published
  release and, in parallel, a GraphQL `repository.release(tagName:)` draft lookup followed by
  `GET releases/{id}`. The first answer wins unless it is "not found", in which case the other
  one decides; both not found exits 1 with `release not found`.
* `--clobber` deletes an asset of the same name, then uploads (pkg/cmd/release/shared/upload.go).

`python release_channel_fake.py channel <args>` runs the channel's `main` against this fake.

State keys: `releases`, `refs` (tag to commit), `commits` (every commit main reaches, newest
first by `date`, branch commits under a merge included), `activity` (updates to main, newest first:
`after`, `timestamp`, `activity_type`),
`list_lag` (how many release-list reads omit a release just created, as GitHub's list can lag a
write), `immutable` (whether a release published now is immutable: the repository setting), `auth` ("ok", "404", "401" or "unauthenticated"),
`auth_scope` (only calls naming this path text get `auth`), `graphql` ("ok" or "error"), `first` ("rest" or "graphql": whose answer arrives first),
`kill_after` ("create", "upload:<n>" or "publish": SIGKILL the caller after that write),
`corrupt` (an asset name whose upload lands with other bytes), `sentinel` (extra stderr text),
and `calls`, the log of every invocation.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

STATE = Path(os.environ.get("FAKE_GH_STATE", "state.json"))
UNAUTHENTICATED = ("To get started with GitHub CLI, please run:  gh auth login\n"
                   "Alternatively, populate the GH_TOKEN environment variable with a GitHub API authentication token.\n")
DOCS = "https://docs.github.com/rest"


class Exit(Exception):
    def __init__(self, code: int, stdout: str = "", stderr: str = "") -> None:
        super().__init__(code)
        self.code, self.stdout, self.stderr = code, stdout, stderr


def load() -> dict[str, Any]:
    return json.loads(STATE.read_text())


def save(state: dict[str, Any]) -> None:
    STATE.write_text(json.dumps(state))


def http_error(status: int) -> Exit:
    message = {404: "Not Found", 401: "Bad credentials", 422: "Validation Failed"}[status]
    body = json.dumps({"message": message, "documentation_url": DOCS, "status": str(status)})
    return Exit(1, body, f"gh: {message} (HTTP {status})\n")


def rest_view(release: dict[str, Any]) -> dict[str, Any]:
    view = {k: v for k, v in release.items() if k != "hidden_from_list"}
    return {**view, "assets": [{k: v for k, v in asset.items() if k != "data"} for asset in release["assets"]]}


def fetch_release(state: dict[str, Any], repo: str, tag: str) -> dict[str, Any]:
    """gh's FetchRelease: the first answer wins unless it is not-found."""
    auth = state["auth"] if state.get("auth_scope", "") in f"repos/{repo}/releases/tags/{tag}" else "ok"
    if auth == "401":
        rest: Exit | dict[str, Any] = Exit(1, "", f"HTTP 401: Bad credentials ({'https://api.github.com/'}"
                                                 f"repos/{repo}/releases/tags/{tag})\n")
        graphql: Exit | dict[str, Any] = Exit(1, "", "non-200 OK status code: 401 Unauthorized body: "
                                                     "\"{\\\"message\\\":\\\"Bad credentials\\\"}\"\n")
    else:
        found = [r for r in state["releases"] if r["tag_name"] == tag] if auth == "ok" else []
        published = [r for r in found if not r["draft"]]
        drafts = [r for r in found if r["draft"]]
        rest = published[0] if published else Exit(1, "", "release not found\n")
        if state["graphql"] == "error":
            graphql = Exit(1, "", "GraphQL: Something went wrong while executing your query.\n")
        else:
            graphql = drafts[0] if drafts else Exit(1, "", "release not found\n")
    first, second = (rest, graphql) if state["first"] == "rest" else (graphql, rest)
    answer = second if isinstance(first, Exit) and first.stderr == "release not found\n" else first
    if isinstance(answer, Exit):
        raise answer
    return answer


def flags(args: list[str]) -> tuple[list[str], dict[str, list[str]]]:
    positional: list[str] = []
    options: dict[str, list[str]] = {}
    items = iter(args)
    for item in items:
        if item.startswith("--") and "=" in item:
            name, value = item.split("=", 1)
            options.setdefault(name, []).append(value)
        elif item in ("--paginate", "--clobber"):
            options[item] = ["true"]
        elif item.startswith("-"):
            options.setdefault(item, []).append(next(items))
        else:
            positional.append(item)
    return positional, options


def jq(document: object, expression: str) -> str:
    import subprocess  # noqa: PLC0415 -- the real jq evaluates the same expression gh's gojq would

    result = subprocess.run(["jq", "-r", expression], input=json.dumps(document), capture_output=True,  # noqa: S607
                            text=True, check=True)
    return result.stdout


def api(state: dict[str, Any], args: list[str]) -> str:
    positional, options = flags(args)
    method = options.get("--method", ["GET"])[0]
    url = urlsplit(positional[0])
    parts = url.path.split("/")
    repo = "/".join(parts[1:3])
    rest = parts[3:]
    auth = state["auth"] if state.get("auth_scope", "") in positional[0] else "ok"
    if auth == "401":
        raise http_error(401)
    if auth == "404" or repo != state["repo"]:
        raise http_error(404)
    body: object
    if method == "POST" and rest == ["releases"]:
        fields = dict(value.split("=", 1) for value in options.get("-f", []) + options.get("-F", []))
        if any(r["tag_name"] == fields["tag_name"] and not r["draft"] for r in state["releases"]):
            raise http_error(422)
        release = {"id": len(state["releases"]) + 1, "tag_name": fields["tag_name"], "name": fields.get("name"),
                   "target_commitish": fields["target_commitish"], "draft": fields.get("draft") == "true",
                   "immutable": False, "assets": [], "hidden_from_list": state.get("list_lag", 0)}
        state["releases"].append(release)
        save(state)
        kill_after(state, "create")
        body = rest_view(release)
    elif rest == ["releases"]:
        body = [rest_view(r) for r in state["releases"] if not r.get("hidden_from_list")]
        for release in state["releases"]:
            release["hidden_from_list"] = max(0, release.get("hidden_from_list", 0) - 1)
        save(state)
    elif len(rest) == 2 and rest[0] == "releases" and rest[1].isdigit():
        found = [r for r in state["releases"] if r["id"] == int(rest[1])]
        if not found:
            raise http_error(404)
        body = rest_view(found[0])
    elif rest[:2] == ["releases", "tags"]:
        found = [r for r in state["releases"] if r["tag_name"] == "/".join(rest[2:]) and not r["draft"]]
        if not found:
            raise http_error(404)
        body = rest_view(found[0])
    elif rest[:3] == ["git", "ref", "tags"]:
        tag = "/".join(rest[3:])
        if tag not in state["refs"]:
            raise http_error(404)
        body = {"ref": f"refs/tags/{tag}", "object": {"sha": state["refs"][tag], "type": "commit"}}
    elif rest[:3] == ["git", "matching-refs", "tags"]:
        prefix = "/".join(rest[3:])
        body = [{"ref": f"refs/tags/{t}", "object": {"sha": s, "type": "commit"}}
                for t, s in sorted(state["refs"].items()) if t.startswith(prefix)]
    elif rest == ["activity"]:
        query = parse_qs(url.query)
        if query.get("ref") != ["refs/heads/main"]:
            raise http_error(422)
        body = [{"ref": "refs/heads/main", **a} for a in state["activity"]]
    elif rest == ["commits"]:
        query = parse_qs(url.query)
        body = [c for c in state["commits"] if c["date"] <= query["until"][0]][: int(query["per_page"][0])]
    else:
        raise http_error(404)
    if "--jq" in options:
        return jq(body, options["--jq"][0])
    return json.dumps(body)


def kill_after(state: dict[str, Any], step: str) -> None:
    if state.get("kill_after") == step:
        state["kill_after"] = None
        save(state)
        os.kill(os.getppid(), signal.SIGKILL)
        raise Exit(1)


def asset(name: str, data: bytes) -> dict[str, Any]:
    return {"name": name, "state": "uploaded", "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
            "data": data.hex()}


def release(state: dict[str, Any], args: list[str]) -> str:
    positional, options = flags(args)
    verb, tag = positional[0], positional[1]
    repo = options["--repo"][0]
    found = fetch_release(state, repo, tag)
    target = next(r for r in state["releases"] if r["id"] == found["id"])
    if verb == "upload":
        files = [Path(p) for p in positional[2:]]
        existing = [a["name"] for a in target["assets"] if a["name"] in {f.name for f in files}]
        if existing and "--clobber" not in options:
            raise Exit(1, "", f"asset under the same name already exists: {existing}\n")
        for n, path in enumerate(files):
            if state.get("kill_after") == f"upload:{n}":
                target["assets"] = [a for a in target["assets"] if a["name"] != path.name]
                target["assets"].append({"name": path.name, "state": "starter", "digest": None, "data": ""})
                save(state)
                kill_after(state, f"upload:{n}")
            data = path.read_bytes() + (b"x" if state.get("corrupt") == path.name else b"")
            target["assets"] = [a for a in target["assets"] if a["name"] != path.name] + [asset(path.name, data)]
            save(state)
        return ""
    if verb == "edit":
        if options.get("--draft") == ["false"] and target["draft"]:
            target["draft"] = False
            target["immutable"] = state["immutable"] is True
            state["refs"].setdefault(tag, target["target_commitish"])
            save(state)
            kill_after(state, "publish")
        return ""
    if verb == "download":
        matches = [a for a in target["assets"] if fnmatch.fnmatch(a["name"], options["-p"][0])]
        if not matches:
            raise Exit(1, "", "no assets match the file pattern\n")
        sys.stdout.buffer.write(bytes.fromhex(matches[0]["data"]))
        return ""
    raise Exit(1, "", f"unknown command {verb!r} for \"gh release\"\n")


def gh(argv: list[str]) -> int:
    state = load()
    write = argv[0] == "release" and argv[1] in ("upload", "edit") or "POST" in argv
    state["calls"].append({"argv": argv, "write": write})
    save(state)
    try:
        if state["auth"] == "unauthenticated" and state.get("auth_scope", "") in " ".join(argv):
            raise Exit(4, "", UNAUTHENTICATED)
        output = api(state, argv[1:]) if argv[0] == "api" else release(state, argv[1:])
    except Exit as exc:
        sys.stdout.write(exc.stdout)
        sys.stderr.write(exc.stderr + (load().get("sentinel") or ""))
        return exc.code
    sys.stdout.write(output)
    return 0


def channel(argv: list[str]) -> None:
    from nousergon_lib import release_channel  # noqa: PLC0415 -- imported only by the channel entry

    release_channel.main(argv)


if __name__ == "__main__":
    if sys.argv[1] == "gh":
        sys.exit(gh(sys.argv[2:]))
    channel(sys.argv[2:])
