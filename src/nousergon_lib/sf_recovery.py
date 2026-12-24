"""Restart a failed or degraded fleet Step Functions run after a fix: an AWS Lambda handler.

The event is ``{"state_machine", "failed_execution_arn", "fix_ref", "input", "requested_by"}``.

An agent that holds no Step Functions verb asks this function to start a run again. The function holds
``states:StartExecution`` and starts one only when every check passes. Checks, all run, each failing reason recorded:

1. the state machine is unqualified, in the configured account and region, and its name starts with one of
   ``ALLOWED_STATE_MACHINE_PREFIXES`` (the same list the deployment builds the IAM grant from);
2. the failed execution is on that machine and is FAILED, TIMED_OUT or ABORTED, or SUCCEEDED but DEGRADED (its
   completion marker ``_sf_completion/<sm>/<run_date>.json`` names it as DEGRADED, or its output carries a degraded
   flag);
3. it is the latest execution for its run_date: none of that machine for the same run_date started after it, and
   none is RUNNING;
4. ``fix_ref`` (a PR URL, a commit URL or ``<repo>@<sha>``) is merged to ``main`` of a ``nousergon`` repository;
5. the market-hours gate Lambda says the market is closed and it is not the pre-session window [08:00, 09:30) ET of a
   trading day. An unreadable gate refuses;
6. ``input`` is a JSON object with no ``market_hours_override`` and no run_date other than the failed run's.

On acceptance it starts the deployed definition (the unqualified ARN) under the deterministic name
``recovery-<run_date>-<sha256(request)[:12]>``, so an identical request never starts twice. Every decision is
written to ``s3://<RECOVERY_BUCKET>/<DECISION_PREFIX>`` before anything starts and is published to
``ALERT_TOPIC_ARN``. ``outward`` builds everything that leaves the module (the response, the alert, every log
line): a verdict, fixed reason codes and an opaque ``decision_id``. Request values, settings, ARNs, run names and
service answers are kept in the S3 record only. Any failure leaves as one ``RuntimeError`` with a fixed code, the
exception's type and code location and the decision id, never a dependency's message; a failed record write, a
failed publish or a failed start after acceptance so fails the invocation and shows on the function's error alarm.
Step Functions' ``RedriveExecution`` is not used: it re-runs the original definition with the original input and
cannot follow a SUCCEEDED-but-degraded run, and the request is for the revised definition.

``{"drill": true}`` starts nothing, writes nothing and alerts nothing: it reads the four live dependencies a real
request needs (the GitHub token parameter, GitHub, the market-hours gate, ``ListExecutions``) and returns
``DRILL_OK``, or logs ``DRILL_FAILED`` with one reason per failed read and raises ``DrillFailed`` through the same
fixed-code boundary, so a failed drill shows on the function's error alarm.

Every account-specific value comes from the environment; see ``Settings.from_env``.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import urllib.error
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Protocol, TypeAlias, cast

from nousergon_lib.fleet_check_result import failure_location
from nousergon_lib.github_http import api_json

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

Json: TypeAlias = "dict[str, object]"
GitHubGet: TypeAlias = Callable[[str], Mapping[str, object]]

ACCEPTED = "ACCEPTED"
REFUSED = "REFUSED"
STARTED = "STARTED"
START_FAILED = "START_FAILED"
START_FAILED_REASON = "StartExecution failed after acceptance (see the record's start_error)."
FAILED_CODE = "sf_recovery failed"
DRILL_OK, DRILL_FAILED = "DRILL_OK", "DRILL_FAILED"
FAILED_STATUSES = frozenset({"FAILED", "TIMED_OUT", "ABORTED"})
GITHUB_OWNER = "nousergon"
GITHUB_MAIN = "main"
#: nousergon-data#2129's pre-session window start. The gate owns [09:30, close); this owns [08:00, 09:30).
PRE_SESSION_START_ET = time(8, 0)
MARKER_KEY = "_sf_completion/{sm}/{run_date}.json"
#: Past these the "latest execution" read refuses rather than decide on a partial view.
MAX_LISTED = 500
MAX_DESCRIBED = 60
MAX_INPUT_BYTES = 256 * 1024

_PREFIX_RE = re.compile(r"[A-Za-z0-9_]+(?:-[A-Za-z0-9_]+)*-")
EXECUTION_ARN_RE = re.compile(
    r"^arn:aws:states:(?P<region>[a-z0-9-]+):(?P<account>\d{12}):execution:"
    r"(?P<sm>[A-Za-z0-9_-]{1,80}):(?P<name>[A-Za-z0-9_-]{1,80})$"
)
PR_URL_RE = re.compile(r"^https://github\.com/(?P<owner>[A-Za-z0-9-]+)/(?P<repo>[A-Za-z0-9._-]+)/pull/(?P<num>\d+)/?$")
COMMIT_URL_RE = re.compile(
    r"^https://github\.com/(?P<owner>[A-Za-z0-9-]+)/(?P<repo>[A-Za-z0-9._-]+)/commit/(?P<sha>[0-9a-f]{7,40})/?$"
)
REPO_AT_SHA_RE = re.compile(r"^(?:(?P<owner>[A-Za-z0-9-]+)/)?(?P<repo>[A-Za-z0-9._-]+)@(?P<sha>[0-9a-f]{7,40})$")


@dataclass(frozen=True)
class Settings:
    """Where this deployment's resources are. All required: a missing value raises before any read."""

    account: str
    region: str
    prefixes: tuple[str, ...]
    bucket: str
    decision_prefix: str
    alert_topic_arn: str
    market_gate_function: str
    github_pat_param: str
    drill_state_machine: str

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Settings:
        def need(name: str) -> str:
            value = env.get(name, "").strip()
            if not value:
                raise RuntimeError(f"{name} is not set; the deployment must set it")
            return value

        prefixes = tuple(p.strip() for p in need("ALLOWED_STATE_MACHINE_PREFIXES").split(",") if p.strip())
        bad = [p for p in prefixes if not _PREFIX_RE.fullmatch(p)]
        if not prefixes or bad:
            raise RuntimeError(f"ALLOWED_STATE_MACHINE_PREFIXES must be names ending in '-', got {bad or prefixes}")
        return cls(
            account=need("ACCOUNT_ID"),
            region=need("AWS_REGION"),
            prefixes=prefixes,
            bucket=need("RECOVERY_BUCKET"),
            decision_prefix=need("DECISION_PREFIX"),
            alert_topic_arn=need("ALERT_TOPIC_ARN"),
            market_gate_function=need("MARKET_GATE_FUNCTION"),
            github_pat_param=need("GITHUB_PAT_SSM_PARAM"),
            drill_state_machine=need("DRILL_STATE_MACHINE"),
        )

    def allowed(self, sm_arn: str) -> bool:
        alternatives = "|".join(re.escape(p) for p in self.prefixes)
        pattern = (
            rf"arn:aws:states:{re.escape(self.region)}:{re.escape(self.account)}:stateMachine:"
            rf"(?:{alternatives})[A-Za-z0-9_-]{{1,72}}"
        )
        return re.fullmatch(pattern, sm_arn) is not None

    def sm_arn(self, state_machine: str) -> str:
        """A name becomes the unqualified ARN; an ARN is kept, so a qualified one fails ``allowed``."""
        s = state_machine.strip()
        return s if s.startswith("arn:") else f"arn:aws:states:{self.region}:{self.account}:stateMachine:{s}"


class _Body(Protocol):
    def read(self) -> bytes: ...


class SFNClient(Protocol):
    def describe_execution(self, *, executionArn: str) -> Mapping[str, object]: ...

    def list_executions(self, **kwargs: object) -> Mapping[str, object]: ...

    def start_execution(self, *, stateMachineArn: str, name: str, input: str) -> Mapping[str, object]: ...


class S3Client(Protocol):
    def get_object(self, *, Bucket: str, Key: str) -> Mapping[str, object]: ...

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> object: ...


class SSMClient(Protocol):
    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, object]: ...


class SNSClient(Protocol):
    def publish(self, *, TopicArn: str, Subject: str, Message: str) -> object: ...


class LambdaClient(Protocol):
    def invoke(self, *, FunctionName: str, Payload: bytes) -> Mapping[str, object]: ...


@dataclass(frozen=True)
class Clients:
    sfn: SFNClient
    s3: S3Client
    ssm: SSMClient
    sns: SNSClient
    lam: LambdaClient


# ── pure helpers ─────────────────────────────────────────────────────────────


def _obj(raw: object) -> Json | None:
    """A JSON object, from a dict or a string encoding one; anything else is None."""
    if isinstance(raw, str) and raw:
        try:
            raw = cast("object", json.loads(raw))
        except ValueError:
            return None
    return cast("Json", raw) if isinstance(raw, dict) else None


def _iso(ts: datetime) -> str:
    return ts.isoformat().replace("+00:00", "Z")


def run_date_of(execution_input: Mapping[str, object], start: datetime | None) -> str:
    """nousergon-data ``sf_rerun_common.effective_run_date_of``: the input's run_date, else the start's UTC date."""
    rd = execution_input.get("run_date")
    if isinstance(rd, str) and rd:
        return rd
    return start.astimezone(timezone.utc).date().isoformat() if start else "unknown"


def output_says_degraded(output: Json | None) -> bool:
    if output is None:
        return False
    summary = _obj(output.get("degraded_summary"))
    return (
        output.get("degraded") is True
        or (summary is not None and summary.get("degraded") is True)
        or str(output.get("status", "")).upper() == "DEGRADED"
    )


def marker_says_degraded(marker: Json | None, execution_arn: str) -> bool:
    """The completion marker says DEGRADED and was written by this execution (or names no writer)."""
    if marker is None or str(marker.get("status", "")).upper() != "DEGRADED":
        return False
    return marker.get("execution_arn") in (None, "", execution_arn)


def execution_name(sm_name: str, failed_arn: str, fix_ref: str, run_input: Json, run_date: str) -> tuple[str, str]:
    canon = json.dumps(
        {"sm": sm_name, "failed": failed_arn, "fix": fix_ref, "input": run_input}, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(canon.encode()).hexdigest()
    return f"recovery-{re.sub(r'[^A-Za-z0-9_-]', '-', run_date)[:20]}-{digest[:12]}", digest


def parse_fix_ref(fix_ref: str) -> dict[str, str] | None:
    s = fix_ref.strip()
    for kind, pattern in (("pr", PR_URL_RE), ("commit", COMMIT_URL_RE), ("commit", REPO_AT_SHA_RE)):
        m = pattern.match(s)
        if m:
            parts = {k: v for k, v in m.groupdict().items() if v}
            return {"kind": kind, "owner": GITHUB_OWNER, **parts}
    return None


def market_refusal(gate: Json | None) -> str | None:
    """Why the gate's answer refuses a start, or None. An answer that cannot be read refuses. The answer itself
    is kept in the record's ``checks.market_gate``, never in the reason."""
    if gate is None or "verdict" not in gate or "is_market_hours" not in gate:
        return "market-hours gate unverifiable; refusing (checks.market_gate)."
    if gate.get("is_market_hours") is True:
        return "inside NYSE market hours. Recoveries wait for the close."
    if gate.get("reason") == "pre-open":
        try:
            clock = datetime.fromisoformat(str(gate.get("now_et") or "")).time()
        except ValueError:
            return "market-hours gate returned an unparseable now_et; refusing (checks.market_gate)."
        if clock >= PRE_SESSION_START_ET:
            return "inside the pre-session window [08:00, 09:30) ET on a trading day."
    return None


def input_refusals(run_input: Json | None, failed_run_date: str) -> list[str]:
    if run_input is None:
        return ["input must be a JSON object (or a JSON string encoding one)."]
    out: list[str] = []
    if "market_hours_override" in run_input:
        out.append("input carries market_hours_override; that crossing stays a human act (sf-pipeline-policy §3).")
    rd = run_input.get("run_date")
    if rd is not None and rd != failed_run_date:
        out.append("input run_date differs from the failed run's run_date.")
    if len(json.dumps(run_input)) > MAX_INPUT_BYTES:
        out.append("input exceeds the 256 KiB StartExecution limit.")
    return out


# ── reads ────────────────────────────────────────────────────────────────────


def read_marker(cfg: Settings, s3: S3Client, sm_name: str, run_date: str) -> Json | None:
    try:
        body = cast(
            "_Body", s3.get_object(Bucket=cfg.bucket, Key=MARKER_KEY.format(sm=sm_name, run_date=run_date))["Body"]
        )
    except Exception as exc:
        response = cast("dict[str, dict[str, str]]", getattr(exc, "response", {}))
        if response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise
    return _obj(body.read().decode("utf-8", "replace"))


def _executions(resp: Mapping[str, object]) -> list[Json]:
    return [e for e in (_obj(x) for x in cast("list[object]", resp.get("executions") or [])) if e]


def newer_or_running_same_run(
    sfn: SFNClient, sm_arn: str, failed_arn: str, failed_start: datetime, failed_run_date: str
) -> tuple[list[Json], str | None]:
    """Executions that make the failed one not the latest for its run_date, or the reason the view is partial."""
    candidates: dict[str, Json] = {}
    for status in (None, "RUNNING"):
        token: object = None
        listed = 0
        while True:
            kwargs: dict[str, object] = {"stateMachineArn": sm_arn, "maxResults": 100}
            if status:
                kwargs["statusFilter"] = status
            if token:
                kwargs["nextToken"] = token
            resp = sfn.list_executions(**kwargs)
            older_reached = False
            for ex in _executions(resp):
                listed += 1
                start = ex.get("startDate")
                if status is None and isinstance(start, datetime) and start <= failed_start:
                    older_reached = True  # newest first: the rest are older
                    break
                if ex.get("executionArn") != failed_arn:
                    candidates[str(ex.get("executionArn"))] = ex
            token = resp.get("nextToken")
            if older_reached or not token:
                break
            if listed >= MAX_LISTED:
                return [], f"more than {MAX_LISTED} executions to compare; refusing on a partial view."
    if len(candidates) > MAX_DESCRIBED:
        return [], f"more than {MAX_DESCRIBED} newer or running executions to describe; refusing."
    blockers: list[Json] = []
    for arn in candidates:
        desc = sfn.describe_execution(executionArn=arn)
        start = desc.get("startDate")
        rd = run_date_of(_obj(desc.get("input")) or {}, start if isinstance(start, datetime) else None)
        if rd == failed_run_date:
            blockers.append({"execution_arn": arn, "status": desc.get("status"), "run_date": rd})
    return blockers, None


def github_get(path: str, token: str) -> Mapping[str, object]:
    """A GET through the shared GitHub client (https only, bounded timeout, transient retries)."""
    data, _ = api_json("GET", f"/{path}", token)
    return _obj(data) or {}


def _github_get_as(token: str, path: str) -> Mapping[str, object]:
    return github_get(path, token)


def _lazy_github(cfg: Settings, ssm: SSMClient) -> GitHubGet:
    """A GitHub reader that reads the token parameter on first use only, so a request refused early reads no secret."""
    token: list[str] = []

    def get(path: str) -> Mapping[str, object]:
        if not token:
            token.append(github_pat(cfg, ssm))
        return github_get(path, token[0])

    return get


def github_pat(cfg: Settings, ssm: SSMClient) -> str:
    parameter = cast(
        "Mapping[str, object]", ssm.get_parameter(Name=cfg.github_pat_param, WithDecryption=True)["Parameter"]
    )
    return str(parameter["Value"])


def verify_fix_ref(fix_ref: str, get: GitHubGet) -> tuple[Json, str | None]:
    """(evidence, refusal or None). Any failure to verify refuses."""
    ref = parse_fix_ref(fix_ref)
    if ref is None:
        return {}, f"fix_ref is not a PR URL, commit URL or <repo>@<sha> under github.com/{GITHUB_OWNER}."
    ev: Json = dict(ref)
    if ref["owner"] != GITHUB_OWNER:
        return ev, f"fix_ref owner is not {GITHUB_OWNER!r}."
    repo = f"repos/{GITHUB_OWNER}/{ref['repo']}"
    try:
        if ref["kind"] == "pr":
            pr = get(f"{repo}/pulls/{ref['num']}")
            base = (_obj(pr.get("base")) or {}).get("ref")
            ev.update(merged=pr.get("merged"), base=base, merge_commit_sha=pr.get("merge_commit_sha"))
            if pr.get("merged") is not True:
                return ev, "fix_ref PR is not merged."
            if base != GITHUB_MAIN:
                return ev, f"fix_ref PR merged into a branch other than {GITHUB_MAIN!r}."
            return ev, None
        cmp = get(f"{repo}/compare/{GITHUB_MAIN}...{ref['sha']}")
        ev.update(compare_status=cmp.get("status"), behind_by=cmp.get("behind_by"), ahead_by=cmp.get("ahead_by"))
        # main...sha is "identical" at main's head and "behind" for an ancestor of main; anything else is off main.
        if cmp.get("status") not in ("identical", "behind"):
            return ev, f"fix_ref commit is not on {GITHUB_MAIN} (see checks.fix_ref.compare_status)."
        return ev, None
    except urllib.error.HTTPError as exc:
        return ev, f"fix_ref could not be verified: GitHub answered HTTP {exc.code}."
    except Exception as exc:  # noqa: BLE001 - any failure to verify refuses
        return ev, f"fix_ref could not be verified: {failure_location(exc)}."


def ask_market_gate(cfg: Settings, lam: LambdaClient, now_utc: datetime) -> Json | None:
    payload: Json = {"action": "check_market_hours", "now": _iso(now_utc), "execution_input": {}}
    try:
        resp = lam.invoke(FunctionName=cfg.market_gate_function, Payload=json.dumps(payload).encode())
        if resp.get("FunctionError"):
            return {"_error": f"FunctionError {resp.get('FunctionError')}"}
        return _obj(cast("_Body", resp["Payload"]).read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001 - an unreadable gate refuses
        return {"_error": failure_location(exc)}


# ── the decision ─────────────────────────────────────────────────────────────


def decide(
    event: Mapping[str, object], cfg: Settings, clients: Clients, now_utc: datetime, gh_get: GitHubGet, decision_id: str
) -> Json:
    """Run every check and return the decision record. Starts nothing."""
    reasons: list[str] = []
    checks: Json = {}
    fix_ref = str(event.get("fix_ref") or "")
    failed_arn = str(event.get("failed_execution_arn") or "")
    run_input = _obj(event.get("input"))
    request = {k: event.get(k) for k in ("state_machine", "failed_execution_arn", "fix_ref", "requested_by")}
    rec: Json = {
        "decision_id": decision_id,
        "decided_at": _iso(now_utc),
        "request": {**request, "input_run_date": (run_input or {}).get("run_date")},
        "checks": checks,
    }
    if "source" in event or "detail-type" in event:
        reasons.append("an EventBridge event is not a recovery request; automatic retries are not served here.")
    sm_arn = cfg.sm_arn(str(event.get("state_machine") or ""))
    sm_name = sm_arn.rsplit(":", 1)[-1]
    rec["state_machine_arn"] = sm_arn
    if not cfg.allowed(sm_arn):
        reasons.append(
            "state machine is outside the allowed pattern (an allowed prefix, the configured account and region, "
            "unqualified)."
        )
    m = EXECUTION_ARN_RE.match(failed_arn)
    if not m:
        reasons.append("failed_execution_arn is not a Step Functions execution ARN.")
    elif (m["sm"], m["account"], m["region"]) != (sm_name, cfg.account, cfg.region):
        reasons.append("failed_execution_arn belongs to another state machine, account or region.")

    failed_run_date: str | None = None
    if not reasons:
        desc = clients.sfn.describe_execution(executionArn=failed_arn)
        status = desc.get("status")
        raw_start = desc.get("startDate")
        start = raw_start if isinstance(raw_start, datetime) else None
        failed_run_date = run_date_of(_obj(desc.get("input")) or {}, start)
        rec["failed_execution"] = {"status": status, "start": start and _iso(start), "run_date": failed_run_date}
        if desc.get("stateMachineArn") != sm_arn:
            reasons.append("failed execution runs on another state machine.")
        if status in FAILED_STATUSES:
            checks["failed"] = f"status {status}"
        elif status == "SUCCEEDED":
            marker = read_marker(cfg, clients.s3, sm_name, failed_run_date)
            degraded = {
                "output_flag": output_says_degraded(_obj(desc.get("output"))),
                "marker_status": (marker or {}).get("status"),
                "marker_degraded": marker_says_degraded(marker, failed_arn),
            }
            checks["degraded"] = degraded
            if not (degraded["output_flag"] or degraded["marker_degraded"]):
                reasons.append("failed execution SUCCEEDED clean: no DEGRADED marker for it and no degraded flag.")
        else:
            reasons.append("failed execution is not FAILED/TIMED_OUT/ABORTED or degraded SUCCEEDED (failed_execution).")
        if start is not None:
            blockers, partial = newer_or_running_same_run(clients.sfn, sm_arn, failed_arn, start, failed_run_date)
            checks["latest"] = {"blockers": blockers}
            if partial:
                reasons.append(partial)
            elif blockers:
                reasons.append(
                    "not the latest execution for its run_date: newer or running ones exist (checks.latest)."
                )

    fallback_rd = (run_input or {}).get("run_date")
    reasons.extend(input_refusals(run_input, failed_run_date or (fallback_rd if isinstance(fallback_rd, str) else "")))

    fix_ev, fix_refusal = verify_fix_ref(fix_ref, gh_get)
    checks["fix_ref"] = fix_ev
    if fix_refusal:
        reasons.append(fix_refusal)

    gate = ask_market_gate(cfg, clients.lam, now_utc)
    checks["market_gate"] = gate
    refusal = market_refusal(gate)
    if refusal:
        reasons.append(refusal)

    name, digest = execution_name(sm_name, failed_arn, fix_ref, run_input or {}, failed_run_date or "unknown")
    rec.update(execution_name=name, request_digest=digest, reasons=reasons, verdict=REFUSED if reasons else ACCEPTED)
    rec["_input"] = run_input
    return rec


def decision_key(cfg: Settings, rec: Json, suffix: str = "") -> str:
    ts = datetime.fromisoformat(str(rec["decided_at"]).replace("Z", "+00:00"))
    verdict = str(rec["verdict"]).lower()
    return (
        f"{cfg.decision_prefix}{ts.date().isoformat()}/{ts.strftime('%H%M%S')}Z-"
        f"{verdict}-{rec['decision_id']}{suffix}.json"
    )


def write_record(cfg: Settings, s3: S3Client, key: str, rec: Json) -> None:
    body = {k: v for k, v in rec.items() if not k.startswith("_")}
    s3.put_object(
        Bucket=cfg.bucket,
        Key=key,
        ContentType="application/json",
        Body=json.dumps(body, indent=2, sort_keys=True, default=str).encode(),
    )


def outward(verdict: str, reasons: list[str], decision_id: str) -> Json:
    """The only thing that leaves this module: the response, the alert and every log line are built from it.

    Fixed reason codes and an opaque id. Request values, settings, ARNs, run names and service answers go to the
    S3 record only, which the id names.
    """
    return {"verdict": verdict, "reasons": list(reasons), "decision_id": decision_id}


def _log(out: Json) -> None:
    logger.info("sf_recovery %s", json.dumps(out, sort_keys=True))


def announce(cfg: Settings, sns: SNSClient, out: Json) -> None:
    subject = f"SF recovery {out['verdict']}"
    sns.publish(TopicArn=cfg.alert_topic_arn, Subject=subject, Message=json.dumps(out, indent=2, sort_keys=True))


class DrillFailed(RuntimeError):
    """A drill read failed. Its reasons are in the drill's log line; the type name is the code that leaves."""


def drill(cfg: Settings, clients: Clients, now_utc: datetime, decision_id: str, gh_get: GitHubGet | None) -> Json:
    """Read every live dependency a real request needs; report each failure, start and write nothing."""
    failed: list[str] = []

    def check(name: str, probe: Callable[[], bool], fixed: str) -> None:
        try:
            if not probe():
                failed.append(f"drill check {name} failed: {fixed}.")
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            failed.append(f"drill check {name} failed: {failure_location(exc)}.")

    get = gh_get
    if get is None:
        try:
            get = functools.partial(_github_get_as, github_pat(cfg, clients.ssm))
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            failed.append(f"drill check github_pat failed: {failure_location(exc)}.")
    if get is not None:
        reader = get
        check("github_api", lambda: bool(reader(f"repos/{GITHUB_OWNER}/nousergon-data").get("full_name")), "no repo")
    gate = ask_market_gate(cfg, clients.lam, now_utc) or {}
    check("market_gate", lambda: not gate.get("_error") and "is_market_hours" in gate, "unreadable answer")
    sm_arn = cfg.sm_arn(cfg.drill_state_machine)

    def list_one() -> bool:
        clients.sfn.list_executions(stateMachineArn=sm_arn, maxResults=1)
        return True

    check("list_executions", list_one, "")
    return outward(DRILL_FAILED if failed else DRILL_OK, failed, decision_id)


def _run(
    event: Mapping[str, object],
    cfg: Settings,
    clients: Clients,
    now_utc: datetime,
    gh_get: GitHubGet | None,
    decision_id: str,
) -> Json:
    if "drill" in event:
        out = drill(cfg, clients, now_utc, decision_id, gh_get)
        _log(out)
        if out["verdict"] == DRILL_FAILED:
            raise DrillFailed  # no text: the reasons are in the line above; a return would never reach the alarm
        return out

    rec = decide(event, cfg, clients, now_utc, gh_get or _lazy_github(cfg, clients.ssm), decision_id)
    # Written BEFORE the start: a start with no record is out of contract, so a failed write raises here.
    write_record(cfg, clients.s3, decision_key(cfg, rec), rec)
    _log(outward(str(rec["verdict"]), cast("list[str]", rec["reasons"]), decision_id))
    verdict, reasons = str(rec["verdict"]), cast("list[str]", rec["reasons"])
    if rec["verdict"] == ACCEPTED:
        try:
            resp = clients.sfn.start_execution(
                stateMachineArn=str(rec["state_machine_arn"]),
                name=str(rec["execution_name"]),
                input=json.dumps(rec["_input"], sort_keys=True),
            )
            rec["started_execution_arn"] = resp["executionArn"]
            verdict = STARTED
        except Exception as exc:  # noqa: BLE001 - recorded and alerted, then raised
            rec["start_error"] = failure_location(exc)
            verdict, reasons = START_FAILED, [*reasons, START_FAILED_REASON]
        write_record(cfg, clients.s3, decision_key(cfg, rec, suffix="-outcome"), rec)
    out = outward(verdict, reasons, decision_id)
    _log(out)
    announce(cfg, clients.sns, out)
    if verdict == START_FAILED:
        raise RuntimeError(START_FAILED_REASON)
    return out


def _contained(decision_id: str, step: Callable[[], Json]) -> Json:
    """Any failure leaves as one fixed code, its type and code location, and the decision id; never SDK text.

    The RuntimeError is raised outside the ``except`` block, so it carries no ``__context__`` either.
    """
    failure = ""
    try:
        return step()
    except Exception as exc:  # noqa: BLE001 - nothing a dependency says leaves the module
        failure = failure_location(exc)
    raise RuntimeError(f"{FAILED_CODE}: {failure} (decision {decision_id})") from None


def run(
    event: Mapping[str, object], cfg: Settings, clients: Clients, now_utc: datetime, gh_get: GitHubGet | None = None
) -> Json:
    """Decide, record, start if accepted, record the outcome, alert. A drill key anywhere makes it a drill."""
    decision_id = uuid.uuid4().hex
    return _contained(decision_id, lambda: _run(event, cfg, clients, now_utc, gh_get, decision_id))


def handler(event: object, context: object = None) -> Json:
    """Lambda entry point: handler ``nousergon_lib.sf_recovery.handler``."""
    del context
    decision_id = uuid.uuid4().hex

    def step() -> Json:
        cfg = Settings.from_env(os.environ)
        import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs; the Lambda runtime has it

        def client(service: str) -> object:
            return cast("object", boto3.client(service, region_name=cfg.region))  # pyright: ignore[reportUnknownMemberType]

        clients = Clients(
            sfn=cast("SFNClient", client("stepfunctions")),
            s3=cast("S3Client", client("s3")),
            ssm=cast("SSMClient", client("ssm")),
            sns=cast("SNSClient", client("sns")),
            lam=cast("LambdaClient", client("lambda")),
        )
        return _run(_obj(event) or {}, cfg, clients, datetime.now(timezone.utc), None, decision_id)

    return _contained(decision_id, step)
