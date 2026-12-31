"""``scripts/approve.sh`` writes approvals with the owner's own login, so what it writes, and for what, has to hold."""

from __future__ import annotations

import os
import pty
import sys
from pathlib import Path

SCRIPT = Path(__file__).parent.parent / "scripts" / "approve.sh"

#: `gh` for six pull requests, `one/1` to `six/6`, without a merge queue and without the check `principles`. The
#: one of repository `two` has a red check, and the reviewer refused the one of `five`, and the one of `six` once the list was shown.
GH = r'''#!{python}
import json, pathlib, subprocess, sys
args, here = sys.argv[1:], pathlib.Path(__file__).parent
if args[0] == "auth":
    sys.exit()
path = next(a for a in args if a.startswith("repos/")).split("?")[0].split("/")
repo, rest = path[2], path[3:]
number = {{"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6}}[repo]
head, merged = str(number) * 40, here / f"merged-{{repo}}"
fields = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "-f")
if rest[0] == "rules" or rest[-1] == "comments" and not fields:
    said = []
elif rest[-1] == "comments":
    (here / "said").open("a").write(f"{{repo}} {{fields['body']}}\n")
    said = {{}}
elif rest[-1] == "merge":
    assert fields["sha"] == head
    merged.touch()
    said = {{"message": "merged"}}
elif rest[-1] == "reviews":
    asked = here / f"asked-{{repo}}"
    state = "CHANGES_REQUESTED" if repo == "five" or repo == "six" and asked.exists() else "APPROVED"
    asked.touch()
    said = [{{"user": {{"login": "nousergon-reviewer[bot]"}}, "commit_id": head, "state": state}},
            {{"user": {{"login": "nousergon-reviewer[bot]"}}, "commit_id": head, "state": "COMMENTED"}}]
elif rest[-1] == "check-runs":
    end = "failure" if repo == "two" else "success"
    said = {{"check_runs": [] if "check_name" in " ".join(args) else [
        {{"id": i, "name": "test", "app": {{"id": 1}}, "status": "completed", "conclusion": e}}
        for i, e in enumerate(["cancelled", end, "skipped"])]}}
elif rest[-1] == "status":
    said = {{"statuses": [{{"context": "deploy", "state": "success"}}]}}
else:
    said = {{"merged": merged.exists(), "state": "open", "draft": False, "base": {{"ref": "main"}}, "head": {{"sha": head}}, "title": "t\x1b[2J\u202e",
             "body": "Merge: owner, red line 3", "mergeable_state": "clean"}}
if "--jq" in args:
    sys.exit(subprocess.run(["jq", "-r", args[args.index("--jq") + 1]], input=json.dumps(said), text=True).returncode)
'''


def _run(tmp_path: Path, answer: str, *pulls: str) -> tuple[int, str, list[str]]:
    gh = tmp_path / "gh"
    gh.write_text(GH.format(python=sys.executable))
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "NAP": "0"}
    pid, terminal = pty.fork()
    if pid == 0:
        os.execvpe("bash", ["bash", str(SCRIPT), *pulls], env)  # noqa: S606, S607 - the script under test
    os.write(terminal, f"{answer}\n".encode())
    shown = b""
    while True:
        try:
            part = os.read(terminal, 4096)
        except OSError:  # Linux: the other side has closed
            break
        if not part:
            break
        shown += part
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    said = tmp_path / "said"
    return code, shown.decode(), sorted(said.read_text().splitlines()) if said.exists() else []


def test_one_that_is_stuck_holds_up_only_what_comes_after_it(tmp_path: Path) -> None:
    code, shown, said = _run(tmp_path, "all", "one/1", "two/2,three/3", "four/4")
    assert code == 1, shown
    assert {p.name for p in tmp_path.glob("merged-*")} == {"merged-one", "merged-four"}
    assert said == [f"four approve {'4' * 40}", f"one approve {'1' * 40}", f"two approve {'2' * 40}"]


def test_no_approval_is_written_for_what_was_left_out_or_refused(tmp_path: Path) -> None:
    code, shown, said = _run(tmp_path, "3", "one/1,five/5", "three/3,four/4")
    assert code == 0, shown
    assert "Why you: owner, red line 3" in shown
    assert not {"\x1b", "\u202e"} & set(shown), "a title painted over the list"
    assert said == [f"one approve {'1' * 40}"]


def test_an_answer_that_is_not_understood_approves_nothing(tmp_path: Path) -> None:
    code, shown, said = _run(tmp_path, "2 5'\n9\n\nnone", "one/1", "three/3")
    assert (code, said) == (0, []), shown
    assert _run(tmp_path, "all", "one/1,three/3", "three/3")[2] == [], "named twice, so leaving one out would leave the other"


def test_a_version_that_was_refused_after_the_list_was_shown_gets_no_approval(tmp_path: Path) -> None:
    code, shown, said = _run(tmp_path, "all", "six/6")
    assert (code, said) == (1, []), shown
