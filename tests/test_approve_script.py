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
from urllib.parse import parse_qs
sp=Path(os.environ["FAKE_GH_STATE"]); state=json.loads(sp.read_text()); argv=sys.argv[1:]
if os.environ.get("FAKE_GH_CALLS"):
    with open(os.environ["FAKE_GH_CALLS"],"a") as f: f.write(json.dumps(argv)+"\n")

def save(): sp.write_text(json.dumps(state))

def die(m="no",c=1): sys.stderr.write(m+"\n"); sys.exit(c)

def find(r,n): return state["pulls"][f"{r}#{n}"]

def page_of(items,path):
    q=parse_qs(path.partition("?")[2]); page=int(q.get("page",["1"])[0]); per=int(q.get("per_page",["30"])[0]); return items[(page-1)*per:page*per]

def comment_objs(p):
    if "comment_objs" in p: return p["comment_objs"]
    return [{"user":{"login":state.get("owner","owner")},"body":b,"created_at":"t","updated_at":"t"} for b in p.get("comments",[])]
cmd=argv[0] if argv else ""
if cmd=="api":
    raw=argv[1]; parts=raw.partition("?")[0].split("/")
    if parts==["user"]:
        if state.get("user_fail"): die("gh: user failed (HTTP 500)")
        print(json.dumps({"login":state.get("owner","owner")})); sys.exit(0)
    if len(parts)>=5 and parts[0]=="repos" and parts[3]=="pulls":
        repo,num=parts[1]+"/"+parts[2],parts[4]; p=find(repo,num)
        if len(parts)==5:
            p["reads"]=p.get("reads",0)+1
            for ch in list(p.get("changes",[])):
                if p["reads"]>=ch["at"]: p.update(ch["set"]); p["changes"].remove(ch)
            if p.get("queued") and p.get("merge_at_read") and p["reads"]>=p["merge_at_read"]: p["merged"]=True
            save(); print(json.dumps(p)); sys.exit(0)
        if len(parts)==6 and parts[5]=="reviews":
            if p.get("reviews_fail"): die("gh: reviews failed (HTTP 500)")
            if p.get("reviews_page_fail") and "page=" in raw: die("gh: paged reviews failed (HTTP 500)")
            if p.get("reviews_per_page_100_fail") and "per_page=100" in raw: die("gh: fallback")
            print(json.dumps(page_of(p.get("reviews",[]),raw))); sys.exit(0)
    if len(parts)==6 and parts[0]=="repos" and parts[3]=="commits" and parts[5]=="check-runs":
        for p in state["pulls"].values():
            if p["head"]["sha"]==parts[4]:
                if p.get("checks_page_fail") and "page=" in raw: die("gh: paged checks failed (HTTP 500)")
                print(json.dumps({"check_runs":page_of(p.get("checks",[]),raw)})); sys.exit(0)
        print(json.dumps({"check_runs":[]})); sys.exit(0)
    if len(parts)==6 and parts[0]=="repos" and parts[3]=="actions" and parts[4]=="runs":
        rid=parts[5]
        if rid in state.get("runs", {}): print(json.dumps(state["runs"][rid])); sys.exit(0)
        head=""
        for p in state["pulls"].values():
            if any(f"/actions/runs/{rid}/" in c.get("details_url","") for c in p.get("checks",[])):
                head=p["head"]["sha"]; break
        print(json.dumps({"path":".github/workflows/principles.yml","name":"principles","head_sha":head})); sys.exit(0)
    if len(parts)==4 and parts[0]=="repos" and parts[3]=="rulesets": print(json.dumps(state.get("rulesets",[]))); sys.exit(0)
    if len(parts)==5 and parts[0]=="repos" and parts[3]=="rulesets":
        if state.get("ruleset_detail_fail"): die("gh: ruleset failed (HTTP 500)")
        print(json.dumps(state.get("ruleset_details",{}).get(parts[4],{"rules":[]}))); sys.exit(0)
    if len(parts)==6 and parts[0]=="repos" and parts[3]=="issues" and parts[5]=="comments":
        p=find(parts[1]+"/"+parts[2],parts[4])
        if p.get("comments_page_fail") and "page=" in raw: die("gh: paged comments failed (HTTP 500)")
        print(json.dumps(page_of(comment_objs(p),raw))); sys.exit(0)
    die("gh: Not Found (HTTP 404)")
if cmd=="pr" and len(argv)>1 and argv[1]=="comment":
    repo,num=argv[argv.index("--repo")+1],argv[2]; p=find(repo,num)
    if p.get("comment_fail"): die("gh: comment failed (HTTP 422)")
    body=argv[argv.index("--body")+1]; p.setdefault("comments",[]).append(body)
    if "comment_objs" in p: p["comment_objs"].append({"user":{"login":state.get("owner","owner")},"body":body,"created_at":"t","updated_at":"t"})
    save(); sys.exit(0)
if cmd=="pr" and len(argv)>1 and argv[1]=="merge":
    if "--disable-auto" in argv:
        repo,num=argv[argv.index("--repo")+1],argv[2]; p=find(repo,num)
        if p.get("disable_fail"): die("gh: disable auto failed (HTTP 500)")
        p["queued"]=False; p["auto_merge"]=False; save(); sys.exit(0)
    repo,num,sha=argv[argv.index("--repo")+1],argv[2],argv[argv.index("--match-head-commit")+1]
    if not any(x in argv for x in ("--squash","--merge","--rebase")): die("gh: merge strategy required")
    if state.get("queue_repo") and "--auto" not in argv: die("gh: merge queue requires --auto")
    p=find(repo,num); left=p.get("merge_failures",0)
    if left:
        p["merge_failures"]=left-1; save(); die(p.get("merge_error","gh: Pull request is not mergeable (HTTP 405)"))
    if p["head"]["sha"]!=sha: die("gh: Head branch was modified (HTTP 422)")
    if "--auto" in argv and p.get("queue"): p["queued"]=True; save(); sys.exit(0)
    p["merged"]=True; save(); sys.exit(0)
if cmd=="run" and len(argv)>1 and argv[1]=="rerun":
    rid=argv[2]
    for p in state["pulls"].values():
        if any(f"/runs/{rid}/" in c.get("details_url","") for c in p.get("checks",[])):
            if p.get("rerun_fail"): die("gh: rerun failed (HTTP 500)")
            p["rerun"]=True; save(); sys.exit(0)
    die("gh: run not found (HTTP 404)")
if cmd=="run" and len(argv)>1 and argv[1]=="list": print("[]"); sys.exit(0)
die("unknown command")
'''

def pr(title, sha, body="Merge: owner, red line 3 (x)", reviews=None, **extra):
    out = {"title": title, "head": {"sha": sha}, "base": {"ref": "main"}, "body": body,
           "labels": [], "state": "open", "merged": False, "draft": False, "reviews": reviews or []}
    out.update(extra)
    return out

def vote(sha, state="APPROVED"):
    return [{"user": {"login": REVIEWER}, "state": state, "commit_id": sha}]

def queue_rules():
    return {"rulesets": [{"id": 5, "enforcement": "active"}], "ruleset_details": {"5": {"rules": [{"type": "merge_queue"}]}}, "queue_repo": True}

def run(tmp_path, pulls, args, answer, extra=None, state_extra=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text(FAKE.replace("{python}", sys.executable))
    gh.chmod(0o755)
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"pulls": pulls, **(state_extra or {})}))
    calls = tmp_path / "calls"
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "FAKE_GH_STATE": str(state),
           "FAKE_GH_CALLS": str(calls), "APPROVE_POLL_SECONDS": "0", "APPROVE_TIMEOUT_SECONDS": "5"}
    env.update(extra or {})
    proc = subprocess.run([BASH, str(ROOT / "scripts/approve.sh"), *args], input=answer,
                          text=True, capture_output=True, cwd=ROOT, env=env)
    recorded = [json.loads(x) for x in calls.read_text().splitlines()] if calls.exists() else []
    return proc, recorded, json.loads(state.read_text())

def test_lists_all_fields_approves_exact_commit_and_reruns_failed_principles(tmp_path):
    s1, s2 = "1" * 40, "2" * 40
    checks = [{"name": "principles", "conclusion": "failure", "id": 1, "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    pulls = {"o/r#1": pr("First title", s1, reviews=vote(s1), checks=checks, merge_failures=1),
             "o/r#2": pr("Second title", s2, body="Merge: auto · Operator: pre-merge: run it", reviews=vote(s2, "CHANGES_REQUESTED"))}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1", "o/r#2"], "all\n")
    out = proc.stdout
    assert proc.returncode == 0 and all(x in out for x in ("First title", s1[:10], "Merge: owner", "APPROVED", "Second title", s2[:10], "Operator: pre-merge", "CHANGES_REQUESTED"))
    comments = [c for c in calls if c[:2] == ["pr", "comment"]]
    assert len(comments) == 2 and f"approve {s1}" in comments[0] and f"approve {s2}" in comments[1]
    assert [c for c in calls if c[:2] == ["run", "rerun"]] == [["run", "rerun", "77", "--repo", "o/r", "--failed"]]
    merges = [c for c in calls if c[:2] == ["pr", "merge"]]
    assert any("--match-head-commit" in c and s1 in c for c in merges) and all("--squash" in c for c in merges) and all(p["merged"] for p in state["pulls"].values())

def test_leave_out_numbers_and_none(tmp_path):
    s1, s2 = "1" * 40, "2" * 40
    pulls = {"o/r#1": pr("One", s1), "o/r#2": pr("Two", s2)}
    proc, calls, state = run(tmp_path / "a", pulls, ["o/r#1", "o/r#2"], "2\n")
    comments = [c for c in calls if c[:2] == ["pr", "comment"]]
    assert proc.returncode == 0 and len(comments) == 1 and f"approve {s1}" in comments[0] and not state["pulls"]["o/r#2"].get("merged")
    proc, calls, _ = run(tmp_path / "b", pulls, ["o/r#1", "o/r#2"], "none\n")
    assert proc.returncode == 0 and not [c for c in calls if c[0] in ("pr", "run")]

def test_duplicate_name_or_unreadable_answer_approves_nothing(tmp_path):
    pulls = {"o/r#1": pr("One", "1" * 40)}
    proc, calls, _ = run(tmp_path / "a", pulls, ["o/r#1", "o/r#1"], "all\n")
    assert proc.returncode != 0 and "twice" in proc.stderr and not [c for c in calls if c[0] in ("pr", "run")]
    for answer in ("maybe\n", "1,1\n", "0\n", "9\n", "\n"):
        proc, calls, _ = run(tmp_path / answer.strip().replace(",", "_") or "empty", pulls, ["o/r#1"], answer)
        assert proc.returncode != 0 and not [c for c in calls if c[0] in ("pr", "run")]

def test_new_commit_base_or_refusal_stops_one_and_comma_group_only(tmp_path):
    shas = {n: str(n) * 40 for n in range(1, 6)}
    pulls = {"o/r#1": pr("One", shas[1], changes=[{"at": 2, "set": {"head": {"sha": "a" * 40}}}]),
             "o/r#2": pr("Two", shas[2]),
             "o/r#3": pr("Three", shas[3], changes=[{"at": 2, "set": {"base": {"ref": "next"}}}]),
             "o/r#4": pr("Four", shas[4], reviews=vote(shas[4]), changes=[{"at": 2, "set": {"reviews": vote(shas[4], "CHANGES_REQUESTED")}}]),
             "o/r#5": pr("Five", shas[5])}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1,o/r#2", "o/r#3", "o/r#4", "o/r#5"], "all\n")
    out = proc.stdout
    comments = [c for c in calls if c[:2] == ["pr", "comment"]]
    assert proc.returncode != 0 and all(x in out for x in ("new commit", "held up", "new base branch", "new refusal"))
    assert len(comments) == 1 and f"approve {shas[5]}" in comments[0] and state["pulls"]["o/r#5"]["merged"]
    assert not any(state["pulls"][f"o/r#{n}"].get("merged") for n in range(1, 5))

def test_control_and_direction_characters_are_removed(tmp_path):
    bad = pr("Bad \x1b[31mTitle\u202e", "1" * 40, body="Merge: owner \u202e red line 3 \x07 (x)",
             merge_failures=1, merge_error="\x1b[2J\u202e not yet")
    proc, _, state = run(tmp_path, {"o/r#1": bad}, ["o/r#1"], "all\n")
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0 and all(x not in out for x in ("\x1b", "\x07", "\u202e")) and "Title" in out and "not yet" in out and state["pulls"]["o/r#1"]["merged"]

def test_merge_timeout_stops(tmp_path):
    proc, calls, state = run(tmp_path / "a", {"o/r#1": pr("One", "1" * 40, merge_failures=99)}, ["o/r#1"], "all\n",
                             {"APPROVE_TIMEOUT_SECONDS": "1", "APPROVE_POLL_SECONDS": "10"})
    assert proc.returncode != 0 and "did not accept" in proc.stdout and len([c for c in calls if c[:2] == ["pr", "merge"]]) == 1 and not state["pulls"]["o/r#1"].get("merged")
    proc, calls, state = run(tmp_path / "b", {"o/r#1": pr("One", "1" * 40, merge_failures=99)}, ["o/r#1"], "all\n",
                             {"APPROVE_TIMEOUT_SECONDS": "0", "APPROVE_POLL_SECONDS": "0"})
    assert proc.returncode != 0 and "did not accept" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "merge"]] and not state["pulls"]["o/r#1"].get("merged")

def test_guard_code_names_the_script():
    assert "  - scripts/approve.sh" in (ROOT / "redline-policy.yaml").read_text()

def test_reads_all_review_pages_and_reduced_fallback_page_size(tmp_path):
    sha = "1" * 40
    reviews = [{"user": {"login": REVIEWER}, "state": "APPROVED", "commit_id": sha, "id": 1}]
    reviews += [{"user": {"login": "someone"}, "state": "COMMENTED", "commit_id": sha, "id": n} for n in range(2, 32)]
    reviews.append({"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": sha, "id": 40})
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha, reviews=reviews, reviews_per_page_100_fail=True)}, ["o/r#1"], "all\n")
    assert proc.returncode == 0 and "CHANGES_REQUESTED" in proc.stdout and state["pulls"]["o/r#1"]["merged"]

def test_second_refusal_on_same_commit_is_new(tmp_path):
    sha = "1" * 40
    r1 = [{"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": sha, "id": 1}]
    r2 = r1 + [{"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": sha, "id": 2}]
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha, reviews=r1, changes=[{"at": 2, "set": {"reviews": r2}}])}, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "new refusal" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")

def test_fresh_snapshot_before_every_merge_attempt(tmp_path):
    sha = "1" * 40
    pulls = {"o/r#1": pr("One", sha, changes=[{"at": 4, "set": {"head": {"sha": "a" * 40}}}])}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "new commit appeared while waiting to merge" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "merge"]] and not state["pulls"]["o/r#1"].get("merged")
    pulls = {"o/r#1": pr("One", sha, merge_failures=1, changes=[{"at": 5, "set": {"head": {"sha": "a" * 40}}}])}
    proc, calls, state = run(tmp_path / "b", pulls, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "new commit appeared while waiting to merge" in proc.stdout and len([c for c in calls if c[:2] == ["pr", "merge"]]) == 1 and not state["pulls"]["o/r#1"].get("merged")

def test_merge_strategy_and_queue_enqueue_is_not_merged(tmp_path):
    sha = "1" * 40
    pulls = {"o/r#1": pr("One", sha, queue=True), "o/r#2": pr("Two", "2" * 40)}
    rules = queue_rules()
    proc, calls, state = run(tmp_path, pulls, ["o/r#1,o/r#2"], "all\n", state_extra=rules)
    merges = [c for c in calls if c[:2] == ["pr", "merge"]]
    attempts = [c for c in merges if "--auto" in c or "--squash" in c]
    assert proc.returncode != 0 and "held up" in proc.stdout and len(attempts) == 1 and "--auto" in attempts[0] and "--squash" in attempts[0]
    assert any("--disable-auto" in c for c in merges) and not state["pulls"]["o/r#1"].get("queued")
    assert not state["pulls"]["o/r#1"].get("merged") and not state["pulls"]["o/r#2"].get("merged") and not [c for c in calls if c[:2] == ["pr", "comment"] and c[2] == "2"]

def test_reads_all_check_pages_and_latest_principles_wins(tmp_path):
    sha = "1" * 40
    checks = [{"name": "principles", "conclusion": "failure", "id": 1, "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    checks += [{"name": "other", "conclusion": "success", "id": n} for n in range(2, 101)] + [{"name": "principles", "conclusion": "success", "id": 101}]
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha, checks=checks)}, ["o/r#1"], "all\n")
    assert proc.returncode == 0 and state["pulls"]["o/r#1"]["merged"] and not [c for c in calls if c[:2] == ["run", "rerun"]]

def test_rerun_verifies_repository_and_workflow(tmp_path):
    s1, s2 = "1" * 40, "2" * 40
    c1 = [{"name": "principles", "conclusion": "failure", "id": 1, "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    c2 = [{"name": "principles", "conclusion": "failure", "id": 2, "details_url": "https://github.com/other/r/actions/runs/88/job/1"}]
    pulls = {"o/r#1": pr("One", s1, checks=c1), "o/r#2": pr("Two", s2, checks=c2)}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1", "o/r#2"], "all\n", state_extra={"runs": {"77": {"path": ".github/workflows/other.yml", "name": "other"}}})
    assert proc.returncode == 0 and all(p["merged"] for p in state["pulls"].values()) and not [c for c in calls if c[:2] == ["run", "rerun"]]

def test_bad_comma_and_overflow_answers_approve_nothing(tmp_path):
    pulls = {"o/r#1": pr("One", "1" * 40), "o/r#2": pr("Two", "2" * 40)}
    for answer in ("1,\n", ",1\n", "1,,2\n", "18446744073709551617\n"):
        proc, calls, state = run(tmp_path / str(len(answer)) / answer.strip().replace(",", "_"), pulls, ["o/r#1", "o/r#2"], answer)
        assert proc.returncode != 0 and not [c for c in calls if c[0] in ("pr", "run")] and not any(p.get("merged") for p in state["pulls"].values())

def test_unreadable_or_missing_fields_hold_only_their_groups(tmp_path):
    s = {n: str(n) * 40 for n in range(1, 8)}
    bad = pr("Bad", s[1])
    del bad["base"]
    p1 = pr("One", s[1], changes=[{"at": 2, "set": {"base": None}}])
    p2 = pr("Two", s[2], changes=[{"at": 2, "set": {"state": None}}])
    p3 = pr("Three", s[3], changes=[{"at": 2, "set": {"merged": None}}])
    p4 = pr("Four", s[4], changes=[{"at": 2, "set": {"draft": None}}])
    pulls = {"o/r#1": bad, "o/r#2": pr("Held", s[2]), "o/r#3": pr("BadSha", "notasha"), "o/r#4": p1, "o/r#5": p2, "o/r#6": p3, "o/r#7": p4, "o/r#8": pr("Good", s[7])}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1,o/r#2", "o/r#3", "o/r#4", "o/r#5", "o/r#6", "o/r#7", "o/r#8"], "all\n")
    assert proc.returncode != 0 and "held up" in proc.stdout and state["pulls"]["o/r#8"]["merged"] and not any(state["pulls"][f"o/r#{n}"].get("merged") for n in range(1, 8))

def test_reason_strips_hidden_comments_and_keeps_crlf_why_paragraphs(tmp_path):
    body = "<!--\r\nMerge: hidden\r\n-->\r\n## Why\r\n\r\nThis helps.\r\n\r\nMore detail.\r\n"
    proc, _, _ = run(tmp_path, {"o/r#1": pr("One", "1" * 40, body=body)}, ["o/r#1"], "none\n")
    assert proc.returncode == 0 and "hidden" not in proc.stdout and "This helps." in proc.stdout and "More detail." in proc.stdout

def test_existing_owner_comment_on_later_page_and_retry_do_not_double_post(tmp_path):
    sha = "1" * 40
    checks = [{"name": "principles", "conclusion": "failure", "id": 1, "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    objs = [{"user": {"login": "other"}, "body": "hi", "created_at": "t", "updated_at": "t"} for _ in range(31)] + [{"user": {"login": "owner"}, "body": f"approve {sha}", "created_at": "t", "updated_at": "t"}]
    proc, calls, state = run(tmp_path / "a", {"o/r#1": pr("One", sha, checks=checks, comment_objs=objs)}, ["o/r#1"], "all\n")
    assert proc.returncode == 0 and not [c for c in calls if c[:2] == ["pr", "comment"]] and any(c[:2] == ["run", "rerun"] for c in calls) and state["pulls"]["o/r#1"]["merged"]
    proc, calls, state = run(tmp_path / "b", {"o/r#1": pr("One", sha, checks=checks, rerun_fail=True)}, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and len(state["pulls"]["o/r#1"]["comments"]) == 1
    state["pulls"]["o/r#1"]["rerun_fail"] = False
    proc, calls, state = run(tmp_path / "c", state["pulls"], ["o/r#1"], "all\n")
    assert proc.returncode == 0 and not [c for c in calls if c[:2] == ["pr", "comment"]] and len(state["pulls"]["o/r#1"]["comments"]) == 1 and state["pulls"]["o/r#1"]["merged"]

def test_refusal_superseded_by_approval_is_still_new(tmp_path):
    sha = "1" * 40
    r1 = [{"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": sha, "id": 1}]
    r2 = r1 + [{"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": sha, "id": 2},
               {"user": {"login": REVIEWER}, "state": "APPROVED", "commit_id": sha, "id": 3}]
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha, reviews=r1, changes=[{"at": 2, "set": {"reviews": r2}}])}, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "new refusal" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")

def test_repeated_review_pages_still_reach_later_refusal(tmp_path):
    sha = "1" * 40
    later = [{"user": {"login": "someone"}, "state": "COMMENTED", "commit_id": sha} for _ in range(60)]
    later.append({"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": sha})
    pulls = {"o/r#1": pr("One", sha, reviews=vote(sha), reviews_per_page_100_fail=True, changes=[{"at": 2, "set": {"reviews": later}}])}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "new refusal" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")

def test_owner_login_failure_stops_without_comment(tmp_path):
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", "1" * 40)}, ["o/r#1"], "all\n", state_extra={"user_fail": True})
    assert proc.returncode != 0 and "owner login" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")

def test_ruleset_read_failure_stops_without_merge(tmp_path):
    rules = {"rulesets": [{"id": 5, "enforcement": "active"}], "ruleset_detail_fail": True}
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", "1" * 40)}, ["o/r#1"], "all\n", state_extra=rules)
    assert proc.returncode != 0 and "merge queue" in proc.stdout and not state["pulls"]["o/r#1"].get("merged")

def test_missing_run_metadata_stops_without_merge(tmp_path):
    checks = [{"name": "principles", "conclusion": "failure", "id": 1, "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", "1" * 40, checks=checks)}, ["o/r#1"], "all\n", state_extra={"runs": {"77": {}}})
    assert proc.returncode != 0 and "principles check" in proc.stdout and not state["pulls"]["o/r#1"].get("merged")


def test_reason_shows_declared_merge_and_redline_lines(tmp_path):
    body = "Summary here.\n\n**Merge**: owner, red line 3\nRed-line : 4\nMerge: automated\n"
    proc, _, _ = run(tmp_path, {"o/r#1": pr("One", "1" * 40, body=body)}, ["o/r#1"], "none\n")
    assert proc.returncode == 0 and all(x in proc.stdout for x in ("Summary here.", "owner, red line 3", "Red-line : 4"))
    assert "Merge: automated" not in proc.stdout


def test_vote_display_is_scoped_to_the_shown_commit(tmp_path):
    current, old = "1" * 40, "2" * 40
    reviews = [{"user": {"login": REVIEWER}, "state": "APPROVED", "commit_id": current, "id": 1},
               {"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": old, "id": 2}]
    proc, _, state = run(tmp_path, {"o/r#1": pr("One", current, reviews=reviews)}, ["o/r#1"], "all\n")
    assert proc.returncode == 0 and "reviewer: APPROVED" in proc.stdout and "reviewer: CHANGES_REQUESTED" not in proc.stdout and state["pulls"]["o/r#1"]["merged"]


def test_rest_review_failure_stops_instead_of_using_bounded_view(tmp_path):
    sha = "1" * 40
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha, reviews=vote(sha), reviews_fail=True)}, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "could not read it" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")


def test_paged_review_failure_never_accepts_bare_first_page(tmp_path):
    sha = "1" * 40
    reviews = [{"user": {"login": "someone"}, "state": "COMMENTED", "commit_id": sha} for _ in range(60)]
    reviews.append({"user": {"login": REVIEWER}, "state": "CHANGES_REQUESTED", "commit_id": sha, "id": 99})
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha, reviews=reviews, reviews_page_fail=True)}, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "could not read it" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")


def test_workflow_path_and_head_sha_must_match_for_rerun(tmp_path):
    sha = "1" * 40
    checks = [{"name": "principles", "conclusion": "failure", "id": 1, "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    for i, run_meta in enumerate(({"path": ".github/workflows/principles.yml", "name": "principles", "head_sha": "9" * 40},
                                  {"name": "principles"})):
        proc, calls, state = run(tmp_path / str(i), {"o/r#1": pr("One", sha, checks=checks)}, ["o/r#1"], "all\n",
                                 state_extra={"runs": {"77": run_meta}})
        assert proc.returncode != 0 and "principles check" in proc.stdout and not [c for c in calls if c[:2] == ["run", "rerun"]] and not state["pulls"]["o/r#1"].get("merged")


def test_lock_failure_blocks_comment_and_preserves_foreign_lock(tmp_path):
    sha = "1" * 40
    lockdir = tmp_path / "locktmp"
    lockdir.mkdir()
    foreign = lockdir / f"approve-lock-o_r_1_{sha}"
    foreign.write_text("someone else")
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha)}, ["o/r#1"], "all\n", extra={"TMPDIR": str(lockdir)})
    assert proc.returncode != 0 and "could not lock" in proc.stdout and foreign.exists()
    assert not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")


def test_base_change_after_lock_blocks_comment(tmp_path):
    sha = "1" * 40
    pulls = {"o/r#1": pr("One", sha, changes=[{"at": 3, "set": {"base": {"ref": "next"}}}])}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "new base branch appeared since the list was shown" in proc.stdout
    assert not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")


def test_stop_after_queue_submission_withdraws_request(tmp_path):
    sha = "1" * 40
    rules = queue_rules()
    refusal = vote(sha, "CHANGES_REQUESTED")
    pulls = {"o/r#1": pr("One", sha, queue=True, changes=[{"at": 5, "set": {"reviews": refusal}}])}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1"], "all\n", state_extra=rules)
    merges = [c for c in calls if c[:2] == ["pr", "merge"]]
    assert proc.returncode != 0 and "new refusal appeared while waiting to merge" in proc.stdout
    assert any("--disable-auto" in c for c in merges) and not state["pulls"]["o/r#1"].get("queued") and not state["pulls"]["o/r#1"].get("merged")


def test_comments_and_checks_paging_fail_closed(tmp_path):
    sha = "1" * 40
    checks = [{"name": "principles", "conclusion": "failure", "id": 1, "details_url": "https://github.com/o/r/actions/runs/77/job/1"}]
    proc, calls, state = run(tmp_path / "a", {"o/r#1": pr("One", sha, comments_page_fail=True)}, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "approval comments" in proc.stdout and not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")
    proc, calls, state = run(tmp_path / "b", {"o/r#1": pr("One", sha, checks=checks, checks_page_fail=True)}, ["o/r#1"], "all\n")
    assert proc.returncode != 0 and "principles check" in proc.stdout and not [c for c in calls if c[:2] == ["run", "rerun"]] and not state["pulls"]["o/r#1"].get("merged")


def test_queue_stop_on_unreadable_or_moved_head_withdraws_request(tmp_path):
    sha = "1" * 40
    rules = queue_rules()
    for i, change in enumerate(({"base": None}, {"head": {"sha": "a" * 40}})):
        pulls = {"o/r#1": pr("One", sha, queue=True, changes=[{"at": 5, "set": change}])}
        proc, calls, state = run(tmp_path / str(i), pulls, ["o/r#1"], "all\n", state_extra=rules)
        merges = [c for c in calls if c[:2] == ["pr", "merge"]]
        assert proc.returncode != 0 and any("--disable-auto" in c for c in merges) and not state["pulls"]["o/r#1"].get("queued") and not state["pulls"]["o/r#1"].get("merged")


def test_unwritable_tmpdir_lock_blocks_comment(tmp_path):
    sha = "1" * 40
    missing = tmp_path / "no-such-tmpdir"
    proc, calls, state = run(tmp_path, {"o/r#1": pr("One", sha)}, ["o/r#1"], "all\n", extra={"TMPDIR": str(missing)})
    assert proc.returncode != 0 and "could not lock" in proc.stdout
    assert not [c for c in calls if c[:2] == ["pr", "comment"]] and not state["pulls"]["o/r#1"].get("merged")


def test_withdrawal_failure_is_reported(tmp_path):
    sha = "1" * 40
    rules = queue_rules()
    pulls = {"o/r#1": pr("One", sha, queue=True, disable_fail=True, changes=[{"at": 5, "set": {"reviews": vote(sha, "CHANGES_REQUESTED")}}])}
    proc, calls, state = run(tmp_path, pulls, ["o/r#1"], "all\n", state_extra=rules)
    assert proc.returncode != 0 and "could not withdraw" in proc.stdout and state["pulls"]["o/r#1"].get("queued") and not state["pulls"]["o/r#1"].get("merged")
