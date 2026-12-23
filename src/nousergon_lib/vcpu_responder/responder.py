"""The vCPU-runaway responder: decide, stop the off-policy instances, report.

The action half of an account-wide vCPU-usage alarm. When the alarm enters
``ALARM``, every running instance is sorted into one of three verdicts, and the
stop candidates are STOPPED (never terminated), at most ``max_stops`` per run.
Every invocation sends exactly one Telegram message and emits run counters.

THE DECISION, IN ORDER (protection is evaluated FIRST)
------------------------------------------------------
1. **PROTECTED**: the instance id is in ``PROTECTED_INSTANCE_IDS``, or it
   carries the protect tag (``cost-responder=protect`` by default). Never a stop
   candidate, whatever else is true.
2. **STOP CANDIDATE**: its type is outside ``DECLARED_INSTANCE_TYPES``, OR its
   ``Name`` tag does not start with ``NAME_TAG_PREFIX``.
3. **ON POLICY**: otherwise. Left alone, and reported, so a legitimate burst is
   visible rather than silently ignored or killed.

The order is load-bearing. A long-lived box whose type is in no declared
allow-list is a stop candidate under rule 2 alone; rule 1 is what keeps it
running. The deploy should back rule 1 in IAM with a
``StringNotEquals ec2:ResourceTag/<key>: <value>`` condition on
``ec2:StopInstances``, so the role cannot stop a tagged box even if this code is
wrong.

AUTHORITY
---------
The only mutating call is ``ec2:StopInstances``. An instance that refuses the
stop (a one-time spot request answers ``UnsupportedOperation``) is reported as
needing a human, and is never escalated to terminate.

MODES
-----
``VCPU_RESPONDER_MODE`` is ``dry-run`` (the code default: full decision, full
message, no mutation) or ``enforce``. Any other value is treated as ``dry-run``
and the message says so. ``VCPU_RESPONDER_ENABLED=false`` is the operator kill
switch: the run declines and reports. An event carrying the exact literal
``"drill": true`` forces that one invocation to ``dry-run`` whatever the
environment says, prefixes the message ``DRILL — `` and echoes ``"drill": true``
back, so a scheduled drill can exercise the real decision path against an
``enforce`` deploy without stopping anything. ``is True``, not truthy: ``"true"``
or ``1`` change nothing.

FAILURE POSTURE
---------------
Two failures are absorbed, both narrow and both reported:

(a) a per-instance ``StopInstances`` failure, so one refusal does not cost the
    other candidates their stop. Recorded on the message and as the
    ``vcpu_responder_stop_failed`` counter.
(b) a ``DescribeInstanceTypes`` failure, used only to render vCPU totals.
    Rendered as ``vCPU unknown``, never as 0.

Metric emission failing is logged and not fatal. An unset ``METRIC_NAMESPACE``
raises ``ConfigIncomplete`` after the stop and the page. Everything else raises.
``DescribeInstances`` failing is fatal: a partial instance list is a partial
decision. Telegram failing raises ``PagingFailed``, but only AFTER the stop has
been attempted and verified, so a paging outage is never the reason a runaway
kept running.

Missing declarations fail closed: an empty allow-list, protected set, Name-tag
prefix or watched-alarm set, a max-stops bound below 1, or an empty protect tag
key or value makes the run decline and report, never act.

CONFIGURATION
-------------
Every value comes from the environment (:meth:`Config.from_env`) or the event.
Nothing account-, resource- or operator-specific is written here. The allow-list
and the protected ids are derived at deploy time from the files that declare
them by :mod:`nousergon_lib.vcpu_responder.declared_sources`.

======================== ===========================================================
Variable                 Meaning
======================== ===========================================================
VCPU_RESPONDER_MODE      ``dry-run`` (default) or ``enforce``
VCPU_RESPONDER_ENABLED   ``true`` (default); anything else is report-only
VCPU_RESPONDER_MAX_STOPS stops per invocation, default 10
DECLARED_INSTANCE_TYPES  comma-joined allow-list union (required)
PROTECTED_INSTANCE_IDS   comma-joined never-stop ids (required)
PROTECT_TAG_KEY/VALUE    default ``cost-responder`` / ``protect``
NAME_TAG_PREFIX          conforming ``Name`` tag prefix (required)
WATCHED_ALARMS           comma-joined alarm names this responder answers (required)
TELEGRAM_TOKEN_PARAM     SSM SecureString name holding the bot token (required)
TELEGRAM_CHAT_PARAM      SSM SecureString name holding the chat id (required)
METRIC_NAMESPACE         CloudWatch namespace for the run counters (required)
AWS_REGION               default ``us-east-1``
======================== ===========================================================
"""

from __future__ import annotations

import os
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol, TypedDict, cast

import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs

PROTECTED = "protected"
STOP_CANDIDATE = "stop-candidate"
ON_POLICY = "on-policy"

MODES = ("dry-run", "enforce")
UNSTOPPABLE_CODES = ("UnsupportedOperation", "IncorrectInstanceState")
TELEGRAM_MAX_CHARS = 4000


class PagingFailed(RuntimeError):
    """Telegram could not be reached. Raised AFTER any stop has been attempted."""


class ConfigIncomplete(RuntimeError):
    """A required non-decision setting is missing. Raised AFTER the stop and the page,
    so the invocation errors (and the -errors alarm and the drill see it) without the
    missing setting ever costing a stop."""


# ── configuration ───────────────────────────────────────────────────────────


def _csv(raw: str | None) -> frozenset[str]:
    return frozenset(part.strip() for part in (raw or "").split(",") if part.strip())


@dataclass(frozen=True)
class Config:
    """The responder's whole configuration. Built from the environment per call."""

    mode: str = "dry-run"
    enabled: bool = True
    max_stops: int = 10
    allowed_types: frozenset[str] = frozenset()
    protected_ids: frozenset[str] = frozenset()
    protect_tag_key: str = "cost-responder"
    protect_tag_value: str = "protect"
    name_tag_prefix: str = ""
    watched_alarms: frozenset[str] = frozenset()
    telegram_token_param: str = ""
    telegram_chat_param: str = ""
    metric_namespace: str = ""
    region: str = "us-east-1"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        """Read every setting from ``env`` (default ``os.environ``).

        ``VCPU_RESPONDER_MAX_STOPS`` that is not an integer raises
        ``ValueError``: a malformed blast-radius bound is a deploy defect, and
        the invocation fails loudly rather than guessing a bound.
        """
        e = os.environ if env is None else env
        return cls(
            mode=e.get("VCPU_RESPONDER_MODE", "dry-run").strip().lower(),
            enabled=e.get("VCPU_RESPONDER_ENABLED", "true").strip().lower() == "true",
            max_stops=int(e.get("VCPU_RESPONDER_MAX_STOPS", "10")),
            allowed_types=_csv(e.get("DECLARED_INSTANCE_TYPES")),
            protected_ids=_csv(e.get("PROTECTED_INSTANCE_IDS")),
            protect_tag_key=e.get("PROTECT_TAG_KEY", "cost-responder").strip(),
            protect_tag_value=e.get("PROTECT_TAG_VALUE", "protect").strip(),
            name_tag_prefix=e.get("NAME_TAG_PREFIX", "").strip(),
            watched_alarms=_csv(e.get("WATCHED_ALARMS")),
            telegram_token_param=e.get("TELEGRAM_TOKEN_PARAM", "").strip(),
            telegram_chat_param=e.get("TELEGRAM_CHAT_PARAM", "").strip(),
            metric_namespace=e.get("METRIC_NAMESPACE", "").strip(),
            region=e.get("AWS_REGION", "us-east-1"),
        )


# ── AWS client shapes (boto3 ships no stubs) ────────────────────────────────


class _Paginator(Protocol):
    def paginate(self, **kwargs: object) -> Iterable[Mapping[str, object]]: ...


class Ec2Client(Protocol):
    """The subset of the boto3 EC2 client the responder uses."""

    def get_paginator(self, operation_name: str) -> _Paginator: ...

    def stop_instances(self, *, InstanceIds: list[str]) -> object: ...  # noqa: N803 — boto3 signature


class _CloudWatchClient(Protocol):
    def put_metric_data(self, *, Namespace: str, MetricData: list[dict[str, object]]) -> object: ...  # noqa: N803


class _SsmClient(Protocol):
    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, Mapping[str, str]]: ...  # noqa: N803


def _client(service: str, region: str) -> object:
    return cast(object, boto3.client(service, region_name=region))  # pyright: ignore[reportUnknownMemberType]  # boto3 ships no stubs


def ec2_client(region: str) -> Ec2Client:
    return cast(Ec2Client, _client("ec2", region))


# ── the decision ────────────────────────────────────────────────────────────


class Row(TypedDict):
    instance_id: str
    instance_type: str
    name: str
    lifecycle: str
    az: str
    verdict: str
    reasons: list[str]


class StopResult(TypedDict):
    instance_id: str
    stopped: bool
    error: str | None
    needs_human: bool
    needs_human_reason: str | None


def _str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _tags(instance: Mapping[str, object]) -> dict[str, str]:
    raw = instance.get("Tags")
    out: dict[str, str] = {}
    if isinstance(raw, list):
        for tag in cast(list[object], raw):
            if isinstance(tag, Mapping):
                t = cast(Mapping[str, object], tag)
                out[_str(t.get("Key"))] = _str(t.get("Value"))
    return out


def classify(instance: Mapping[str, object], config: Config) -> Row:
    """One running instance -> a verdict and the reasons behind it.

    Pure: no AWS calls, no clock, no environment beyond ``config``. Reasons are
    accumulated rather than short-circuited: an instance that is BOTH off-type
    and unnamed says so, because the two have different remediations (declare
    the type, or fix the launcher's tagging).
    """
    iid = _str(instance.get("InstanceId"))
    itype = _str(instance.get("InstanceType"))
    tags = _tags(instance)
    name = tags.get("Name", "")
    lifecycle = _str(instance.get("InstanceLifecycle")) or "on-demand"
    placement = instance.get("Placement")
    az = _str(cast(Mapping[str, object], placement).get("AvailabilityZone")) if isinstance(placement, Mapping) else ""

    def row(verdict: str, reasons: list[str]) -> Row:
        return {
            "instance_id": iid,
            "instance_type": itype,
            "name": name,
            "lifecycle": lifecycle,
            "az": az,
            "verdict": verdict,
            "reasons": reasons,
        }

    if iid in config.protected_ids:
        return row(PROTECTED, ["declared in a governance always-on registry"])
    if tags.get(config.protect_tag_key) == config.protect_tag_value:
        return row(PROTECTED, [f"carries {config.protect_tag_key}={config.protect_tag_value}"])

    reasons: list[str] = []
    if itype not in config.allowed_types:
        reasons.append(f"type {itype!r} is not in the declared allow-list")
    if not name.startswith(config.name_tag_prefix):
        reasons.append(f"Name tag {name!r} does not match {config.name_tag_prefix}*" if name else "no Name tag")
    if reasons:
        return row(STOP_CANDIDATE, reasons)
    return row(ON_POLICY, [f"type {itype} allow-listed and Name tag {name!r} conformant"])


# ── evidence ────────────────────────────────────────────────────────────────


def _instances_of(page: Mapping[str, object]) -> list[Mapping[str, object]]:
    out: list[Mapping[str, object]] = []
    reservations = page.get("Reservations")
    if not isinstance(reservations, list):
        return out
    for res in cast(list[object], reservations):
        if not isinstance(res, Mapping):
            continue
        instances = cast(Mapping[str, object], res).get("Instances")
        if isinstance(instances, list):
            out.extend(cast(Mapping[str, object], i) for i in cast(list[object], instances) if isinstance(i, Mapping))
    return out


def describe_running(ec2: Ec2Client) -> list[Mapping[str, object]]:
    """Every running instance, PAGINATED.

    A single ``describe_instances`` page caps at 1,000 instances; on a runaway
    that is precisely the population this responder exists for. Raises on
    failure: a partial instance list is a partial decision.
    """
    out: list[Mapping[str, object]] = []
    for page in ec2.get_paginator("describe_instances").paginate(
        Filters=[{"Name": "instance-state-name", "Values": ["running"]}]
    ):
        out.extend(_instances_of(page))
    return out


def vcpu_by_type(types: set[str], ec2: Ec2Client) -> dict[str, int]:
    """vCPU count per instance type. Best effort; see FAILURE POSTURE (b)."""
    if not types:
        return {}
    out: dict[str, int] = {}
    try:
        for page in ec2.get_paginator("describe_instance_types").paginate(InstanceTypes=sorted(types)):
            specs = page.get("InstanceTypes")
            for spec in cast(list[Mapping[str, Mapping[str, int]]], specs if isinstance(specs, list) else []):
                out[str(spec["InstanceType"])] = int(spec["VCpuInfo"]["DefaultVCpus"])
    except Exception as exc:  # noqa: BLE001 — (b): a cosmetic total, never the decision
        print(f"WARN: vcpu_responder_vcpu_lookup_failed {type(exc).__name__}")
    return out


def _total_vcpu(rows: list[Row], per_type: Mapping[str, int]) -> str:
    if not rows:
        return "0"
    if any(r["instance_type"] not in per_type for r in rows):
        return "unknown (DescribeInstanceTypes unreadable)"
    return str(sum(per_type[r["instance_type"]] for r in rows))


# ── the one permitted action ────────────────────────────────────────────────


def _error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = cast(Mapping[str, object], response).get("Error")
        if isinstance(error, Mapping):
            code = cast(Mapping[str, object], error).get("Code")
            if isinstance(code, str) and code:
                return code
    return type(exc).__name__


def stop_one(ec2: Ec2Client, iid: str, lifecycle: str) -> StopResult:
    """Stop exactly one instance. Never raises; see FAILURE POSTURE (a).

    A refusal is reported by its error code only (never the service's message
    text). An unstoppable instance needs a human and is NOT escalated to
    terminate: that is outside this responder's authority.
    """
    try:
        ec2.stop_instances(InstanceIds=[iid])
    except Exception as exc:  # noqa: BLE001 — (a)
        code = _error_code(exc)
        unstoppable = code in UNSTOPPABLE_CODES
        return {
            "instance_id": iid,
            "stopped": False,
            "error": code,
            "needs_human": unstoppable,
            "needs_human_reason": (
                f"{lifecycle} instance refused StopInstances ({code}). A one-time spot "
                "request cannot be stopped. NOT escalated to terminate — that is outside "
                "this responder's granted authority. A human must cancel the spot request "
                "or terminate it deliberately."
            )
            if unstoppable
            else None,
        }
    return {"instance_id": iid, "stopped": True, "error": None, "needs_human": False, "needs_human_reason": None}


def verify_stopped(ec2: Ec2Client, ids: list[str]) -> dict[str, str]:
    """Re-describe the stopped ids and return their live states.

    ``stop_instances`` returning means the call was accepted, not that the
    instance is going down. A failed verification is reported as UNVERIFIED.
    """
    if not ids:
        return {}
    out: dict[str, str] = {}
    try:
        for page in ec2.get_paginator("describe_instances").paginate(InstanceIds=ids):
            for inst in _instances_of(page):
                state = inst.get("State")
                name = _str(cast(Mapping[str, object], state).get("Name")) if isinstance(state, Mapping) else ""
                out[_str(inst.get("InstanceId"))] = name or "?"
    except Exception as exc:  # noqa: BLE001 — a failed verification is REPORTED as unverified
        print(f"ERROR: vcpu_responder_verify_failed {type(exc).__name__}")
        return {i: f"UNVERIFIED ({type(exc).__name__})" for i in ids}
    for i in ids:
        out.setdefault(i, "UNVERIFIED (absent from describe)")
    return out


# ── metrics ─────────────────────────────────────────────────────────────────


def put_metrics(values: Mapping[str, float], config: Config, cloudwatch: object | None = None) -> bool:
    """Emit the run's counters; return whether they were emitted.

    A transient failure is logged, never fatal: the Telegram message is the
    primary surface and must not be lost to a metrics outage. An unset
    ``METRIC_NAMESPACE`` emits nothing and returns False; :func:`respond` then
    raises :class:`ConfigIncomplete` after the page.
    """
    if not config.metric_namespace:
        print("ERROR: vcpu_responder_metrics_not_emitted METRIC_NAMESPACE is unset")
        return False
    try:
        cw = cast(_CloudWatchClient, cloudwatch or _client("cloudwatch", config.region))
        cw.put_metric_data(
            Namespace=config.metric_namespace,
            MetricData=[{"MetricName": k, "Value": float(v), "Unit": "Count"} for k, v in values.items()],
        )
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: vcpu_responder_metrics_failed {type(exc).__name__}")
        return False
    return True


# ── paging ──────────────────────────────────────────────────────────────────


def send_telegram(text: str, config: Config, ssm: object | None = None) -> None:
    """Send exactly one message. RAISES ``PagingFailed`` on any failure.

    Every action must be announced, so an unannounced action surfaces as an
    invocation error. Called LAST, after the stop and its verification. The
    raised error carries the exception type only, never its text, which could
    hold the request URL and therefore the bot token.
    """
    try:
        if not (config.telegram_token_param and config.telegram_chat_param):
            raise LookupError("TELEGRAM_TOKEN_PARAM or TELEGRAM_CHAT_PARAM is unset")
        client = cast(_SsmClient, ssm or _client("ssm", config.region))
        token = client.get_parameter(Name=config.telegram_token_param, WithDecryption=True)["Parameter"]["Value"]
        chat = client.get_parameter(Name=config.telegram_chat_param, WithDecryption=True)["Parameter"]["Value"]
        data = urllib.parse.urlencode({"chat_id": chat, "text": text[:TELEGRAM_MAX_CHARS]}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data, method="POST")
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310 — pinned https
            status = cast(int, resp.status)
            if status != 200:
                raise PagingFailed(f"telegram returned HTTP {status}")
    except PagingFailed:
        raise
    except LookupError as exc:
        raise PagingFailed(f"telegram not configured: {exc}") from None
    except Exception as exc:  # noqa: BLE001 — re-raised loudly as the domain error
        raise PagingFailed(f"telegram send failed ({type(exc).__name__})") from None


# ── rendering ───────────────────────────────────────────────────────────────


class Outcome(TypedDict, total=False):
    mode: str
    drill: bool
    declined: str
    capped: int
    results: list[StopResult]
    verified: dict[str, str]


def _line(row: Row) -> str:
    return (
        f"  {row['instance_id']}  {row['instance_type']:<12} {row['lifecycle']:<9} "
        f"{row['name'] or '(no Name tag)'} — {'; '.join(row['reasons'])}"
    )


def render(
    alarm: str, reason: str, rows: list[Row], per_type: Mapping[str, int], outcome: Outcome, config: Config
) -> str:
    cands = [r for r in rows if r["verdict"] == STOP_CANDIDATE]
    prot = [r for r in rows if r["verdict"] == PROTECTED]
    onpol = [r for r in rows if r["verdict"] == ON_POLICY]

    if outcome.get("declined"):
        head = "⚪ VCPU RESPONDER — declined"
    elif not cands:
        head = "🟡 VCPU ALARM — nothing off-policy found"
    elif outcome.get("mode") == "enforce":
        head = "🛑 VCPU RUNAWAY — instances STOPPED"
    else:
        head = "🔎 VCPU RUNAWAY — DRY RUN, nothing stopped"
    if outcome.get("drill"):
        head = f"DRILL — {head}"

    lines = [
        f"{head} — {alarm}",
        "",
        f"Alarm reason: {reason or '(none given)'}",
        f"Mode: {outcome.get('mode')} · kill switch: {'on' if config.enabled else 'OFF (report only)'}",
        "",
        f"FLEET: {len(rows)} running instance(s), {_total_vcpu(rows, per_type)} vCPU total",
        f"  protected:      {len(prot)} ({_total_vcpu(prot, per_type)} vCPU)",
        f"  on policy:      {len(onpol)} ({_total_vcpu(onpol, per_type)} vCPU)",
        f"  stop candidate: {len(cands)} ({_total_vcpu(cands, per_type)} vCPU)",
    ]

    declined = outcome.get("declined")
    if declined:
        lines += ["", f"DECLINED: {declined}"]
        return "\n".join(lines)

    if not cands:
        lines += [
            "",
            "Nothing off-policy found. The alarm fired on DECLARED capacity — a",
            "legitimate burst, a new pipeline, or a threshold that needs raising.",
            "No action taken and none available to this responder.",
        ]
    else:
        lines += ["", "STOP CANDIDATES"] + [_line(r) for r in cands]
        capped = outcome.get("capped")
        if capped:
            lines += [
                "",
                f"⚠️ CAP BOUND: {capped} of {len(cands)} candidate(s) acted on "
                f"(VCPU_RESPONDER_MAX_STOPS={config.max_stops}).",
                "   This is a PARTIAL response — the rest are still running.",
            ]
        if outcome.get("mode") == "dry-run":
            lines += ["", "DRY RUN — nothing was stopped. Set VCPU_RESPONDER_MODE=enforce to act."]
        else:
            lines += ["", "ACTION"]
            verified = outcome.get("verified") or {}
            for res in outcome.get("results") or []:
                state = verified.get(res["instance_id"], "?")
                if res["stopped"]:
                    ok = state in ("stopping", "stopped")
                    lines.append(
                        f"  {res['instance_id']}: stop issued → live state {state} "
                        f"{'✓ verified' if ok else '⚠️ NOT VERIFIED'}"
                    )
                else:
                    lines.append(f"  {res['instance_id']}: STOP FAILED — {res['error']}")
                    if res["needs_human"]:
                        lines.append(f"     ⚠️ {res['needs_human_reason']}")

    if prot:
        lines += ["", "PROTECTED (never stopped)"] + [_line(r) for r in prot]
    if onpol:
        lines += ["", "ON POLICY (left alone)"] + [_line(r) for r in onpol]
    return "\n".join(lines)


# ── the event ───────────────────────────────────────────────────────────────


def parse_event(event: Mapping[str, object]) -> tuple[str, str, str]:
    """(alarm name, state, reason) from an EventBridge alarm-state-change event.

    Also accepts a bare ``{"alarmName": ..., "state": ...}`` so a smoke or drill
    invocation exercises the real decision path. Anything unparseable yields
    ``("(unknown)", "ALARM", ...)``, which the decline branch reports honestly.
    """
    detail = event.get("detail")
    if isinstance(detail, Mapping) and detail:
        d = cast(Mapping[str, object], detail)
        state = d.get("state")
        s: Mapping[str, object] = cast(Mapping[str, object], state) if isinstance(state, Mapping) else {}
        return (_str(d.get("alarmName")) or "(unknown)", _str(s.get("value")) or "ALARM", _str(s.get("reason")))
    return (
        _str(event.get("alarmName")) or "(unknown)",
        _str(event.get("state")) or "ALARM",
        _str(event.get("reason")) or "(direct invocation)",
    )


DEFAULT_RESOLUTION = (
    "Resolution: none tracked yet. Tonight's nightly sweep files "
    "an issue that lists the options and a recommended fix, and later "
    "alerts name it."
)


def auto_fix_line(state: str, declined: str | None, cands: list[Row], outcome: Outcome) -> str:
    """The ``Auto-fix:`` line, from what this invocation actually did."""
    if state != "ALARM":
        return "Auto-fix: none needed (alarm not in ALARM)."
    if declined:
        return "Auto-fix: none, the responder declined (reason above); tonight's nightly sweep picks it up."
    if not cands:
        return (
            "Auto-fix: none, no running instance qualified to stop "
            "(protected or undeclared); tonight's nightly sweep "
            "picks it up."
        )
    if outcome.get("mode") != "enforce":
        return (
            f"Auto-fix: dry run, so nothing was stopped ({len(cands)} "
            "instance(s) would be). Enforcement is off; a person has to act."
        )
    results = outcome.get("results") or []
    stopped = sum(1 for r in results if r["stopped"])
    human = sum(1 for r in results if r["needs_human"])
    line = f"Auto-fix: the responder stopped {stopped} of {len(cands)} runaway instance(s)"
    capped = outcome.get("capped")
    if capped:
        line += f" (capped at {capped} per run; the next alarm stops more)"
    line += "."
    if human:
        line += f" {human} could not be stopped and need a person."
    return line


def resolution_line(state: str, declined: str | None, cands: list[Row], outcome: Outcome) -> str:
    """The ``Resolution:`` line: what will END the problem. Pairs with :func:`auto_fix_line`."""
    if state != "ALARM":
        return "Resolution: none needed (informational, nothing is broken)."
    if declined or not cands or outcome.get("mode") != "enforce":
        return DEFAULT_RESOLUTION
    results = outcome.get("results") or []
    if outcome.get("capped") or any(r["needs_human"] for r in results):
        return DEFAULT_RESOLUTION
    return (
        "Resolution: the stop above ends it; the vCPU alarm returns to OK as the "
        "count falls, and if it does not, the next alarm pages again."
    )


# ── entry points ────────────────────────────────────────────────────────────


def _declined_reason(state: str, alarm: str, config: Config) -> str | None:
    if state != "ALARM":
        return f"state={state}, not ALARM — nothing to respond to"
    if not config.watched_alarms:
        return "WATCHED_ALARMS is empty — the deploy did not name the alarms this responder answers"
    if alarm not in config.watched_alarms:
        return (
            f"{alarm!r} is not one of this responder's watched alarms "
            f"({', '.join(sorted(config.watched_alarms))}) — the EventBridge rule is "
            "misrouted, which is itself news"
        )
    if not config.enabled:
        return "VCPU_RESPONDER_ENABLED=false (operator kill switch) — report only"
    if config.max_stops < 1 or not config.protect_tag_key or not config.protect_tag_value:
        # Fail CLOSED: a bound below 1 is a deploy defect, and an empty protect
        # tag key or value no longer matches the IAM condition that backs rule 1.
        return (
            "VCPU_RESPONDER_MAX_STOPS is below 1, or PROTECT_TAG_KEY or PROTECT_TAG_VALUE is empty — "
            "refusing to act on a malformed bound or protect tag."
        )
    if not config.allowed_types or not config.protected_ids or not config.name_tag_prefix:
        # Fail CLOSED. An empty allow-list or Name prefix changes which instances
        # are candidates, and an empty protected set removes the long-lived
        # boxes' first layer of protection. Each is a deploy defect, and none is
        # a state in which stopping anything is defensible.
        return (
            "DECLARED_INSTANCE_TYPES, PROTECTED_INSTANCE_IDS or NAME_TAG_PREFIX is empty — "
            "the deploy did not inject the assembled declarations. Refusing to "
            "decide against a world it cannot see."
        )
    return None


Pager = Callable[[str], None]
MetricsSink = Callable[[Mapping[str, float]], object]


def _require_complete(config: Config) -> None:
    """Called after the page: a missing namespace blinds the counter alarms, so the
    invocation must error, but only once the stop and the message are done."""
    if not config.metric_namespace:
        raise ConfigIncomplete("METRIC_NAMESPACE is unset; this run's counters were not emitted")


def respond(
    event: Mapping[str, object],
    config: Config,
    *,
    ec2: Ec2Client | None = None,
    page: Pager | None = None,
    metrics: MetricsSink | None = None,
) -> dict[str, object]:
    """Run one invocation. ``ec2``, ``page`` and ``metrics`` default to the real AWS/Telegram paths."""
    send: Pager = page or (lambda text: send_telegram(text, config))
    emit: MetricsSink = metrics or (lambda values: put_metrics(values, config))

    alarm, state, reason = parse_event(event)
    mode = config.mode if config.mode in MODES else "dry-run"
    if mode != config.mode:
        reason = f"{reason} [VCPU_RESPONDER_MODE={config.mode!r} unrecognised — treated as dry-run]"

    # `is True` on purpose: only the exact literal boolean forces the override,
    # so a drill can never be produced, or lost, by a malformed event.
    drill = event.get("drill") is True
    if drill:
        mode = "dry-run"

    declined = _declined_reason(state, alarm, config)
    if declined:
        text = render(alarm, reason, [], {}, {"mode": mode, "declined": declined, "drill": drill}, config)
        text = f"{text}\n\n{auto_fix_line(state, declined, [], {'mode': mode})}"
        text = f"{text}\n{resolution_line(state, declined, [], {'mode': mode})}"
        print(text)
        emit({"vcpu_responder_invocations": 1, "vcpu_responder_declined": 1})
        send(text)
        _require_complete(config)
        return {"alarm": alarm, "state": state, "declined": declined, "drill": drill}

    client = ec2 or ec2_client(config.region)
    rows = [classify(i, config) for i in describe_running(client)]
    per_type = vcpu_by_type({r["instance_type"] for r in rows}, client)
    cands = [r for r in rows if r["verdict"] == STOP_CANDIDATE]

    outcome: Outcome = {"mode": mode, "drill": drill}
    if cands and mode == "enforce":
        acting = cands[: config.max_stops]
        if len(acting) < len(cands):
            outcome["capped"] = len(acting)
        results = [stop_one(client, r["instance_id"], r["lifecycle"]) for r in acting]
        outcome["results"] = results
        outcome["verified"] = verify_stopped(client, [r["instance_id"] for r in results if r["stopped"]])

    text = render(alarm, reason, rows, per_type, outcome, config)
    text = f"{text}\n\n{auto_fix_line(state, None, cands, outcome)}"
    text = f"{text}\n{resolution_line(state, None, cands, outcome)}"
    print(text)

    results = outcome.get("results") or []
    emit(
        {
            "vcpu_responder_invocations": 1,
            "vcpu_responder_stop_candidates": len(cands),
            "vcpu_responder_stopped": sum(1 for r in results if r["stopped"]),
            "vcpu_responder_stop_failed": sum(1 for r in results if not r["stopped"]),
            "vcpu_responder_needs_human": sum(1 for r in results if r["needs_human"]),
        }
    )

    # LAST: the stop must never be hostage to paging.
    send(text)
    _require_complete(config)

    return {
        "alarm": alarm,
        "state": state,
        "mode": mode,
        "drill": drill,
        "at": datetime.now(timezone.utc).isoformat(),
        "counts": {
            "running": len(rows),
            "protected": sum(1 for r in rows if r["verdict"] == PROTECTED),
            "on_policy": sum(1 for r in rows if r["verdict"] == ON_POLICY),
            "stop_candidates": len(cands),
        },
        "rows": rows,
        "outcome": outcome,
    }


def handler(event: Mapping[str, object] | None, context: object = None) -> dict[str, object]:  # noqa: ARG001 — Lambda contract
    """AWS Lambda entry point. Reads the configuration from the environment on every call."""
    return respond(event or {}, Config.from_env())
