from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASH, JQ = shutil.which("bash"), shutil.which("jq")
REVIEWER = "nousergon-reviewer[bot]"
pytestmark = pytest.mark.skipif(BASH is None or JQ is None, reason="needs bash and jq")

FAKE = r'''#!{python}
import json, os, sys
from pathlib import Path
sp = Path(os.environ["FAKE_GH_STATE"]); state = json.loads(sp.read_text()); argv = sys.argv[1:]
if os.environ.get("FAKE_GH_CALLS"):
    with open(os.environ["FAKE_GH_CALLS"], "a") as f: f.write(json.dumps(argv) + "\n")
def save(): sp.write_text(json.dumps(state))
def die(msg="no", code=1): sys.stderr.write(msg + "\n"); sys.exit(code)
def find(repo, num): return state["pulls"][f"{repo}#{num}"]
cmd = argv[0] if argv else ""
if cmd == "api":
    parts = argv[1].split("?", 1)[0].split("/")
    if len(parts) >= 5 and parts[0] == "repos" and parts[3] == "pulls":
        repo, num = parts[1] + "/" + parts[2], parts[4]; p = find(repo, num)
        if len(parts) == 5:
            p["reads"] = p.get("reads", 0) + 1
            for ch in list(p.get("changes", [])):
                if p["reads"] >= ch["at"]: p.update(ch["set"]); p["changes"].remove(ch)
            save(); print(json.dumps(p)); sys.exit(0)
        if len(parts) == 6 and parts[5] == "reviews": print(json.dumps(p.get("reviews", []))); sys.exit(0)
    if len(parts) == 6 and parts[0] == "repos" and parts[3] == "commits" and parts[5] == "check-runs":
        for p in state["pulls"].values():
            if p["head"]["sha"] == parts[4]: print(json.dumps({"check_runs": p.get("checks", [])})); sys.exit(0)
        print(json.dumps({"check_runs": []})); sys.exit(0)
    die("gh: Not Found (HTTP 404)")
if cmd == "pr" and len(argv) > 1 and argv[1] == "comment":
    repo, num = argv[argv.index("--repo") + 1], argv[2]; p = find(repo, num)
    if p.get("comment_fail"): die("gh: comment failed (HTTP 422)")
    p.setdefault("comments", []).append(argv[argv.index("--body") + 1]); save(); sys.exit(0)
if cmd == "pr" and len(argv) > 1 and argv[1] == "merge":
    repo, num, sha = argv[argv.index("--repo") + 1], argv[2], argv[argv.index("--match-head-commit") + 1]
    p = find(repo, num); left = p.get("merge_failures", 0)
    if left:
        p["merge_failures"] = left - 1; save(); die(p.get("merge_error", "gh: Pull request is not mergeable (HTTP 405)"))
    if p["head"]["sha"] != sha: die("gh: Head branch was modified (HTTP 422)")
    p["merged"] = True; save(); sys.exit(0)
if cmd == "run" and len(argv) > 1 and argv[1] == "rerun":
    rid = argv[2]
    for p in state["pulls"].values():
        if any(f"/runs/{rid}/" in c.get("details_url", "") for c in p.get("checks", [])):
            p["rerun"] = True; save(); sys.exit(0)
    die("gh: run not found (HTTP 404)")
if cmd == "run" and len(argv) > 1 and argv[1] == "list": print("[]"); sys.exit(0)
die("unknown command")
'''


def pr(title, sha, body="Merge: owner, red line 3 (x)", reviews=None, **extra):
    out = {"title": title, "head": {"sha": sha}, "base": {"ref": "main"}, "body": body,
           "labels": [], "state": "open", "merged": False, "draft": False, "reviews": reviews or []}
    out.update(extra)
    return out


def vote(sha, state="APPROVED"):
    return [{"user": {"login": REVIEWER}, "state": state, "commit_id": sha}]


def run(tmp_path, pulls, args, answer, extra=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE.replace("{python}", sys.executable))
    gh.chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"pulls": pulls}))
    calls = tmp_path / "calls"
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}",
           "FAKE_GH_STATE": str(state), "FAKE_GH_CALLS": str(calls),
           "APPROVE_POLL_SECONDS": "0", "APPROVE_TIMEOUT_SECONDS": "5"}
    env.update(extra or {})
    proc = subprocess.run([BASH, str(ROOT / "scripts/approve.sh"), *args], input=answer,
                          text=True, capture_output=True, cwd=ROOT, env=env)
    recorded = [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else []
    return proc, recorded, json.loads(state.read_text())


def test_lists_all_fields_approves_exact_commit_and_reruns_failed_principles(tmp_path):
    s1, s2 = "1" * 40, "2" * 40
    checks = [{"name": "principles", "conclusion": "failure", "id": 1,
               "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    pulls = {
        "o/r#1": pr("First title", s1, reviews=vote(s1), checks=checks, merge_failures=1),
        "o/r#2": pr("Second title", s2, body="Merge: auto · Operator: pre-merge: run it",
                    reviews=vote(s2, "CHANGES_REQUESTED")),
    }
    proc, calls, state = run(tmp_path, pulls, ["o/r#1", "o/r#2"], "all\n")
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert all(x in out for x in ("First title", s1[:10], "Merge: owner", "APPROVED"))
    assert all(x in out for x in ("Second title", s2[:10], "Operator: pre-merge", "CHANGES_REQUESTED"))
    comments = [c for c in calls if c[:2] == ["pr", "comment"]]
    assert len(comments) == 2 and f"approve {s1}" in comments[0] and f"approve {s2}" in comments[1]
    assert [c for c in calls if c[:2] == ["run", "rerun"]] == [["run", "rerun", "77", "--repo", "o/r", "--failed"]]
    assert any("--match-head-commit" in c and s1 in c for c in calls if c[:2] == ["pr", "merge"])
    assert all(p["merged"] for p in state["pulls"].values())


def test_leave_out_numbers_and_none(tmp_path):
    s1, s2 = "1" * 40, "2" * 40
    pulls = {"o/r#1": pr("One", s1), "o/r#2": pr("Two", s2)}
    proc, calls, state = run(tmp_path / "a", pulls, ["o/r#1", "o/r#2"], "2\n")
    comments = [c for c in calls if c[:2] == ["pr", "comment"]]
    assert proc.returncode == 0 and len(comments) == 1 and f"approve {s1}" in comments[0]
    assert not state["pulls"]["o/r#2"].get("merged")
    proc, calls, _ = run(tmp_path / "b", pulls, ["o/r#1", "o/r#2"], "none\n")
    assert proc.returncode == 0 and not [c for c in calls if c[0] in ("pr", "run")]


def test_duplicate_name_or_unreadable_answer_approves_nothing(tmp_path):
    pulls = {"o/r#1": pr("One", "1" * 40)}
    proc, calls, _ = run(tmp_path / "a", pulls, ["o/r#1", "o/r#1"], "all\n")
    assert proc.returncode != 0 and "twice" in proc.stderr
    assert not [c for c in calls if c[0] in ("pr", "run")]
    for answer in ("maybe\n", "1,1\n", "0\n", "9\n", "\n"):
        proc, calls, _ = run(tmp_path / answer.strip().replace(",", "_") or "empty",
                             pulls, ["o/r#1"], answer)
        assert proc.returncode != 0 and not [c for c in calls if c[0] in ("pr", "run")]


def test_new_commit_base_or_refusal_stops_one_and_comma_group_only(tmp_path):
    shas = {n: str(n) * 40 for n in range(1, 6)}
    pulls = {
        "o/r#1": pr("One", shas[1], changes=[{"at": 2, "set": {"head": {"sha": "a" * 40}}}]),
        "o/r#2": pr("Two", shas[2]),
        "o/r#3": pr("Three", shas[3], changes=[{"at": 2, "set": {"base": {"ref": "next"}}}]),
        "o/r#4": pr("Four", shas[4], reviews=vote(shas[4]),
                    changes=[{"at": 2, "set": {"reviews": vote(shas[4], "CHANGES_REQUESTED")}}]),
        "o/r#5": pr("Five", shas[5]),
    }
    args = ["o/r#1,o/r#2", "o/r#3", "o/r#4", "o/r#5"]
    proc, calls, state = run(tmp_path, pulls, args, "all\n")
    out = proc.stdout
    assert proc.returncode != 0 and all(x in out for x in ("new commit", "held up", "new base branch", "new refusal"))
    comments = [c for c in calls if c[:2] == ["pr", "comment"]]
    assert len(comments) == 1 and f"approve {shas[5]}" in comments[0] and state["pulls"]["o/r#5"]["merged"]
    assert not any(state["pulls"][f"o/r#{n}"].get("merged") for n in range(1, 5))


def test_control_and_direction_characters_are_removed(tmp_path):
    bad = pr("Bad \x1b[31mTitle\u202e", "1" * 40, body="Merge: owner \u202e red line 3 \x07 (x)",
             merge_failures=1, merge_error="\x1b[2J\u202e not yet")
    proc, _, state = run(tmp_path, {"o/r#1": bad}, ["o/r#1"], "all\n")
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0 and "\x1b" not in out and "\x07" not in out and "\u202e" not in out
    assert "Title" in out and "not yet" in out and state["pulls"]["o/r#1"]["merged"]


def test_merge_timeout_stops(tmp_path):
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", "1" * 40, merge_failures=99)},
                             ["o/r#1"], "all\n",
                             {"APPROVE_TIMEOUT_SECONDS": "0", "APPROVE_POLL_SECONDS": "0"})
    assert proc.returncode != 0 and "did not accept" in proc.stdout
    assert len([c for c in calls if c[:2] == ["pr", "merge"]]) == 1
    assert not state["pulls"]["o/r#1"].get("merged")


def test_guard_code_names_the_script():
    assert "  - scripts/approve.sh" in (ROOT / "redline-policy.yaml").read_text()
