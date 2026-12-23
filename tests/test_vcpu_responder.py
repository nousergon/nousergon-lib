"""Tests for nousergon_lib.vcpu_responder.responder.

Ported case for case from the ops Lambda's test_handler.py, plus the paths the
lib owns (environment reading, metrics, paging). Each test names the
production failure it prevents. Every id, alarm name, prefix and parameter
name is invented.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from nousergon_lib.vcpu_responder import responder as r

ALLOWED = frozenset({"c5.large", "m5.large", "t3.medium"})
#: Stand-ins for the two long-lived boxes. The first plays the trading box: a
#: type in NO allow-list, so only rule 1 keeps it running.
TRADING_BOX = "i-0123456789abcdef0"
DASHBOARD_BOX = "i-0fedcba9876543210"
PROTECTED_IDS = frozenset({TRADING_BOX, DASHBOARD_BOX})
PREFIX = "example-fleet-"
ONDEMAND = "example-vcpu-ondemand-runaway"
SPOT = "example-vcpu-spot-runaway"

CONFIG = r.Config(
    mode="enforce",
    allowed_types=ALLOWED,
    protected_ids=PROTECTED_IDS,
    name_tag_prefix=PREFIX,
    watched_alarms=frozenset({ONDEMAND, SPOT}),
    telegram_token_param="/example/token",
    telegram_chat_param="/example/chat",
    metric_namespace="Example/Infra",
)


def inst(
    iid: str = "i-0aaaaaaaaaaaaaaaa",
    itype: str = "c5.large",
    name: str | None = "example-fleet-groom",
    tags: Mapping[str, str] | None = None,
    lifecycle: str | None = None,
) -> dict[str, object]:
    t = [{"Key": "Name", "Value": name}] if name is not None else []
    for k, v in (tags or {}).items():
        t.append({"Key": k, "Value": v})
    out: dict[str, object] = {
        "InstanceId": iid,
        "InstanceType": itype,
        "Tags": t,
        "Placement": {"AvailabilityZone": "us-east-1a"},
        "State": {"Name": "running"},
    }
    if lifecycle:
        out["InstanceLifecycle"] = lifecycle
    return out


def verdict(i: Mapping[str, object]) -> r.Row:
    return r.classify(i, CONFIG)


# ── fakes that fail the way EC2 does ────────────────────────────────────────


def _client_error(code: str, op: str = "StopInstances") -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": f"invented message for {code}"}}, op)


class _Paginator:
    def __init__(self, pages: Iterable[Mapping[str, object]], error: Exception | None = None) -> None:
        self._pages = list(pages)
        self._error = error
        self.calls: list[dict[str, object]] = []

    def paginate(self, **kw: object) -> Iterable[Mapping[str, object]]:
        self.calls.append(kw)
        if self._error is not None:
            raise self._error
        return iter(self._pages)


class FakeEC2:
    """describe_instances returns ``pages`` for the running filter; a re-describe by
    id answers with each stopped instance in ``stopping``. StopInstances raises
    ``ClientError`` for ids in ``refuse``."""

    def __init__(
        self,
        pages: Iterable[Mapping[str, object]] = (),
        *,
        vcpus: Mapping[str, int] | None = None,
        refuse: Mapping[str, str] | None = None,
        describe_error: Exception | None = None,
        types_error: Exception | None = None,
        verify_error: Exception | None = None,
    ) -> None:
        self._pages = list(pages)
        self._vcpus = dict(vcpus or {})
        self._refuse = dict(refuse or {})
        self._describe_error = describe_error
        self._types_error = types_error
        self._verify_error = verify_error
        self.stopped: list[str] = []

    def get_paginator(self, operation_name: str) -> _Paginator:
        if operation_name == "describe_instance_types":
            pages = [
                {
                    "InstanceTypes": [
                        {"InstanceType": t, "VCpuInfo": {"DefaultVCpus": n}} for t, n in self._vcpus.items()
                    ]
                }
            ]
            return _Paginator(pages, self._types_error)
        assert operation_name == "describe_instances"
        return _ByMode(self)

    def stop_instances(self, *, InstanceIds: list[str]) -> object:  # noqa: N803 — boto3 signature
        for iid in InstanceIds:
            if iid in self._refuse:
                raise _client_error(self._refuse[iid])
        self.stopped.extend(InstanceIds)
        return {}


class _ByMode(_Paginator):
    def __init__(self, ec2: FakeEC2) -> None:
        super().__init__([])
        self._ec2 = ec2

    def paginate(self, **kw: object) -> Iterable[Mapping[str, object]]:
        if "InstanceIds" in kw:
            if self._ec2._verify_error is not None:
                raise self._ec2._verify_error
            ids = [i for i in kw["InstanceIds"] if i in self._ec2.stopped]
            return iter(
                [{"Reservations": [{"Instances": [{"InstanceId": i, "State": {"Name": "stopping"}}]} for i in ids]}]
            )
        if self._ec2._describe_error is not None:
            raise self._ec2._describe_error
        return iter(self._ec2._pages)


def _page(*instances: Mapping[str, object]) -> dict[str, object]:
    return {"Reservations": [{"Instances": list(instances)}]}


def _run(
    instances: list[dict[str, object]],
    event: Mapping[str, object],
    *,
    config: r.Config = CONFIG,
    ec2: FakeEC2 | None = None,
    page: object = None,
) -> tuple[dict[str, object], list[str], FakeEC2, list[Mapping[str, float]]]:
    sent: list[str] = []
    metrics: list[Mapping[str, float]] = []
    fake = ec2 or FakeEC2([_page(*instances)] if instances else [])
    out = r.respond(event, config, ec2=fake, page=page or sent.append, metrics=metrics.append)
    return out, sent, fake, metrics


# ── the decision ────────────────────────────────────────────────────────────


def test_allow_listed_and_tagged_is_left_alone() -> None:
    assert verdict(inst())["verdict"] == r.ON_POLICY


def test_off_allowlist_type_is_a_stop_candidate() -> None:
    d = verdict(inst(itype="x2gd.16xlarge"))
    assert d["verdict"] == r.STOP_CANDIDATE
    assert "not in the declared allow-list" in d["reasons"][0]


def test_untagged_is_a_stop_candidate_even_on_an_allowlisted_type() -> None:
    d = verdict(inst(name=None))
    assert d["verdict"] == r.STOP_CANDIDATE
    assert d["reasons"] == ["no Name tag"]


def test_a_foreign_name_tag_is_a_stop_candidate() -> None:
    d = verdict(inst(name="somebody-elses-box"))
    assert d["verdict"] == r.STOP_CANDIDATE
    assert d["reasons"] == [f"Name tag 'somebody-elses-box' does not match {PREFIX}*"]


def test_both_reasons_are_reported_not_short_circuited() -> None:
    # Declare the type, or fix the launcher's tagging: a message naming only
    # the first reason is actionable for the wrong one.
    assert len(verdict(inst(itype="x2gd.16xlarge", name=None))["reasons"]) == 2


def test_a_declared_instance_id_is_protected_even_when_off_allowlist() -> None:
    # THE REGRESSION THAT MATTERS. The trading box's type is in no declared
    # allow-list; under rule 2 alone it is a stop candidate. If this passes for
    # the wrong reason, the responder stops the box that trades.
    d = verdict(inst(iid=TRADING_BOX, itype="t3.large", name="example-fleet-executor"))
    assert d["verdict"] == r.PROTECTED
    assert d["reasons"] == ["declared in a governance always-on registry"]


def test_a_protected_id_with_no_name_tag_at_all_is_still_protected() -> None:
    assert verdict(inst(iid=DASHBOARD_BOX, itype="x2gd.16xlarge", name=None))["verdict"] == r.PROTECTED


def test_the_protect_tag_protects_an_undeclared_instance() -> None:
    d = verdict(inst(iid="i-0ffffffffffffffff", itype="x2gd.16xlarge", name=None, tags={"cost-responder": "protect"}))
    assert d["verdict"] == r.PROTECTED
    assert d["reasons"] == ["carries cost-responder=protect"]


def test_a_near_miss_protect_tag_value_does_not_protect() -> None:
    # The IAM backstop is StringNotEquals on the exact value; honouring a near
    # miss here would disagree with the grant and surface only as AccessDenied.
    for value in ("Protect", "protected", "true", ""):
        d = verdict(inst(iid="i-0ffffffffffffffff", itype="x2gd.16xlarge", name=None, tags={"cost-responder": value}))
        assert d["verdict"] == r.STOP_CANDIDATE, value


def test_a_missing_lifecycle_reads_on_demand_and_spot_is_kept() -> None:
    assert verdict(inst())["lifecycle"] == "on-demand"
    assert verdict(inst(lifecycle="spot"))["lifecycle"] == "spot"


def test_malformed_instance_fields_classify_as_a_candidate_not_a_crash() -> None:
    d = r.classify({"InstanceId": "i-0aaaaaaaaaaaaaaaa", "Tags": [None, {"Key": 3}], "Placement": "x"}, CONFIG)
    assert d["verdict"] == r.STOP_CANDIDATE and d["az"] == ""


# ── pagination and evidence ─────────────────────────────────────────────────


def test_describe_running_reads_every_page() -> None:
    # One describe_instances page caps at 1,000; on a runaway that is exactly
    # the population this responder exists for.
    pages = [
        _page(inst(iid="i-0000000000000000a")),
        _page(inst(iid="i-0000000000000000b"), inst(iid="i-0000000000000000c")),
        {"Reservations": "malformed"},
    ]
    assert len(r.describe_running(FakeEC2(pages))) == 3


def test_describe_failure_is_fatal_not_a_partial_decision() -> None:
    fake = FakeEC2(describe_error=_client_error("RequestLimitExceeded", "DescribeInstances"))
    with pytest.raises(ClientError):
        _run([], {"alarmName": ONDEMAND, "state": "ALARM"}, ec2=fake)
    assert fake.stopped == []


def test_vcpu_totals_are_summed_per_verdict() -> None:
    fake = FakeEC2(
        [_page(inst(), inst(iid="i-0bbbbbbbbbbbbbbbb", itype="m5.large"))], vcpus={"c5.large": 2, "m5.large": 2}
    )
    _, sent, _, _ = _run([], {"alarmName": ONDEMAND, "state": "ALARM"}, ec2=fake)
    assert "FLEET: 2 running instance(s), 4 vCPU total" in sent[0]


def test_a_vcpu_lookup_failure_renders_unknown_never_zero(capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeEC2(types_error=_client_error("UnauthorizedOperation", "DescribeInstanceTypes"))
    assert r.vcpu_by_type({"c5.large"}, fake) == {}
    assert "vcpu_responder_vcpu_lookup_failed ClientError" in capsys.readouterr().out
    assert r._total_vcpu([verdict(inst())], {}).startswith("unknown")
    assert r.vcpu_by_type(set(), fake) == {}


def test_verify_reports_unverified_when_describe_fails_or_omits() -> None:
    fake = FakeEC2(verify_error=_client_error("RequestLimitExceeded", "DescribeInstances"))
    assert r.verify_stopped(fake, ["i-0aaaaaaaaaaaaaaaa"]) == {"i-0aaaaaaaaaaaaaaaa": "UNVERIFIED (ClientError)"}
    assert r.verify_stopped(FakeEC2(), ["i-0aaaaaaaaaaaaaaaa"]) == {
        "i-0aaaaaaaaaaaaaaaa": "UNVERIFIED (absent from describe)"
    }
    assert r.verify_stopped(FakeEC2(), []) == {}


# ── the cap, the mode, and the spot refusal ─────────────────────────────────


def test_max_stops_default_is_ten() -> None:
    assert r.Config().max_stops == 10
    assert r.Config.from_env({}).max_stops == 10


def test_the_code_default_is_dry_run() -> None:
    # An environment that loses the variable must fail safe, never act.
    assert r.Config.from_env({}).mode == "dry-run"
    assert r.Config().mode == "dry-run"


def test_a_malformed_max_stops_fails_the_invocation_rather_than_guessing() -> None:
    with pytest.raises(ValueError):
        r.Config.from_env({"VCPU_RESPONDER_MAX_STOPS": "ten"})


def test_an_unrecognised_mode_falls_back_to_dry_run() -> None:
    cfg = r.Config(**{**CONFIG.__dict__, "mode": "ENFROCE"})
    out, sent, fake, _ = _run([inst(itype="x2gd.16xlarge")], {"alarmName": ONDEMAND, "state": "ALARM"}, config=cfg)
    assert out["mode"] == "dry-run" and fake.stopped == []
    assert "DRY RUN" in sent[0] and "unrecognised" in sent[0]


def test_an_unstoppable_spot_instance_is_reported_never_terminated() -> None:
    fake = FakeEC2(refuse={"i-0deadbeefdeadbeef": "UnsupportedOperation"})
    res = r.stop_one(fake, "i-0deadbeefdeadbeef", "spot")
    assert res["stopped"] is False
    assert res["needs_human"] is True
    assert res["error"] == "UnsupportedOperation"
    assert "NOT escalated to terminate" in (res["needs_human_reason"] or "")


def test_an_instance_gone_before_the_stop_is_a_reported_failure_not_a_crash() -> None:
    # Between describe and stop an instance can vanish; EC2 answers
    # InvalidInstanceID.NotFound. The other candidates must still be stopped.
    gone = inst(iid="i-0bbbbbbbbbbbbbbbb", itype="x2gd.16xlarge")
    fake = FakeEC2([_page(gone, CANDIDATE)], refuse={"i-0bbbbbbbbbbbbbbbb": "InvalidInstanceID.NotFound"})
    _, sent, _, metrics = _run([], {"alarmName": ONDEMAND, "state": "ALARM"}, ec2=fake)
    assert fake.stopped == ["i-0aaaaaaaaaaaaaaaa"]
    assert "i-0bbbbbbbbbbbbbbbb: STOP FAILED — InvalidInstanceID.NotFound" in sent[0]
    assert metrics[0]["vcpu_responder_stop_failed"] == 1 and metrics[0]["vcpu_responder_needs_human"] == 0


def test_a_stop_refusal_reports_its_code_never_the_service_message() -> None:
    res = r.stop_one(FakeEC2(refuse={"i-0aaaaaaaaaaaaaaaa": "UnauthorizedOperation"}), "i-0aaaaaaaaaaaaaaaa", "spot")
    assert res == {
        "instance_id": "i-0aaaaaaaaaaaaaaaa",
        "stopped": False,
        "error": "UnauthorizedOperation",
        "needs_human": False,
        "needs_human_reason": None,
    }


def test_no_terminate_call_exists_anywhere_in_the_responder() -> None:
    src = Path(r.__file__).read_text(encoding="utf-8")
    assert "terminate_instances" not in src
    assert "TerminateInstances" not in src


# ── the whole loop ──────────────────────────────────────────────────────────

CANDIDATE = inst(iid="i-0aaaaaaaaaaaaaaaa", itype="x2gd.16xlarge")


def test_dry_run_stops_nothing_and_still_sends_exactly_one_message() -> None:
    cfg = r.Config(**{**CONFIG.__dict__, "mode": "dry-run"})
    out, sent, fake, metrics = _run([inst(itype="x2gd.16xlarge")], {"alarmName": SPOT, "state": "ALARM"}, config=cfg)
    assert fake.stopped == []
    assert out["counts"] == {"running": 1, "protected": 0, "on_policy": 0, "stop_candidates": 1}
    assert len(sent) == 1 and "DRY RUN" in sent[0]
    assert "Auto-fix: dry run, so nothing was stopped (1 instance(s) would be)" in sent[0]
    assert metrics == [
        {
            "vcpu_responder_invocations": 1,
            "vcpu_responder_stop_candidates": 1,
            "vcpu_responder_stopped": 0,
            "vcpu_responder_stop_failed": 0,
            "vcpu_responder_needs_human": 0,
        }
    ]


def test_enforce_stops_the_candidate_and_verifies_it() -> None:
    _, sent, fake, metrics = _run([CANDIDATE], {"alarmName": ONDEMAND, "state": "ALARM"})
    assert fake.stopped == ["i-0aaaaaaaaaaaaaaaa"]
    assert "✓ verified" in sent[0]
    assert "Auto-fix: the responder stopped 1 of 1 runaway instance(s)." in sent[0]
    assert "Resolution: the stop above ends it" in sent[0]
    assert metrics[0]["vcpu_responder_stopped"] == 1


def test_a_stop_accepted_but_not_going_down_is_flagged_not_verified() -> None:
    fake = FakeEC2([_page(CANDIDATE)])
    fake_verify = {"i-0aaaaaaaaaaaaaaaa": "running"}
    out = r.render(
        ONDEMAND,
        "",
        [verdict(CANDIDATE)],
        {},
        {"mode": "enforce", "results": [r.stop_one(fake, "i-0aaaaaaaaaaaaaaaa", "spot")], "verified": fake_verify},
        CONFIG,
    )
    assert "⚠️ NOT VERIFIED" in out and "Alarm reason: (none given)" in out


def test_a_refused_stop_is_reported_and_needs_a_person() -> None:
    spot = inst(iid="i-0deadbeefdeadbeef", itype="x2gd.16xlarge", lifecycle="spot")
    fake = FakeEC2([_page(spot, CANDIDATE)], refuse={"i-0deadbeefdeadbeef": "UnsupportedOperation"})
    _, sent, _, metrics = _run([], {"alarmName": ONDEMAND, "state": "ALARM"}, ec2=fake)
    assert fake.stopped == ["i-0aaaaaaaaaaaaaaaa"]
    assert "i-0deadbeefdeadbeef: STOP FAILED — UnsupportedOperation" in sent[0]
    assert "1 could not be stopped and need a person." in sent[0]
    assert r.DEFAULT_RESOLUTION in sent[0]
    assert metrics[0]["vcpu_responder_stop_failed"] == 1 and metrics[0]["vcpu_responder_needs_human"] == 1


def test_a_protected_box_is_never_stopped_even_when_off_type() -> None:
    out, sent, fake, _ = _run(
        [inst(iid=TRADING_BOX, itype="t3.large", name="example-fleet-executor")],
        {"alarmName": ONDEMAND, "state": "ALARM"},
    )
    assert fake.stopped == []
    counts = out["counts"]
    assert isinstance(counts, dict) and counts["protected"] == 1 and counts["stop_candidates"] == 0
    assert "PROTECTED (never stopped)" in sent[0]


def test_nothing_off_policy_still_reports_the_fleet() -> None:
    out, sent, _, _ = _run(
        [inst(), inst(iid=DASHBOARD_BOX, itype="t3.medium", name="example-fleet-dashboard")],
        {"alarmName": ONDEMAND, "state": "ALARM"},
    )
    assert out["counts"] == {"running": 2, "protected": 1, "on_policy": 1, "stop_candidates": 0}
    assert "nothing off-policy found" in sent[0]
    assert "ON POLICY (left alone)" in sent[0]
    assert "Auto-fix: none, no running instance qualified to stop" in sent[0]


def test_the_cap_binds_loudly_and_acts_on_no_more_than_max() -> None:
    many = [inst(iid=f"i-{n:017x}", itype="x2gd.16xlarge") for n in range(25)]
    _, sent, fake, _ = _run(many, {"alarmName": SPOT, "state": "ALARM"})
    assert len(fake.stopped) == CONFIG.max_stops == 10
    assert "CAP BOUND" in sent[0] and "PARTIAL response" in sent[0]
    assert "(capped at 10 per run; the next alarm stops more)" in sent[0]
    assert r.DEFAULT_RESOLUTION in sent[0]


def test_drill_under_enforce_with_a_candidate_stops_nothing() -> None:
    # THE REGRESSION THAT MATTERS for the drill: a scheduled drill must be able
    # to run against a LIVE enforce deploy without ever stopping an instance.
    out, sent, fake, _ = _run([CANDIDATE], {"alarmName": ONDEMAND, "state": "ALARM", "drill": True})
    assert fake.stopped == []
    assert out["mode"] == "dry-run"
    assert out["drill"] is True
    assert sent[0].startswith("DRILL — ") and "DRY RUN" in sent[0]


def test_non_drill_under_enforce_still_stops() -> None:
    out, _, fake, _ = _run([CANDIDATE], {"alarmName": ONDEMAND, "state": "ALARM"})
    assert fake.stopped == ["i-0aaaaaaaaaaaaaaaa"]
    assert out["mode"] == "enforce" and out["drill"] is False


def test_a_non_boolean_drill_value_changes_nothing() -> None:
    # `is True`, not truthy: "true", 1 and "yes" must NOT force dry-run.
    for value in ("true", 1, "yes"):
        out, _, fake, _ = _run([CANDIDATE], {"alarmName": ONDEMAND, "state": "ALARM", "drill": value})
        assert fake.stopped == ["i-0aaaaaaaaaaaaaaaa"], value
        assert out["mode"] == "enforce" and out["drill"] is False


def test_the_kill_switch_declines_and_says_so() -> None:
    cfg = r.Config(**{**CONFIG.__dict__, "enabled": False})
    out, sent, fake, metrics = _run(
        [inst(itype="x2gd.16xlarge")], {"alarmName": ONDEMAND, "state": "ALARM"}, config=cfg
    )
    assert fake.stopped == [] and "kill switch" in str(out["declined"])
    assert len(sent) == 1 and "kill switch: OFF (report only)" in sent[0]
    assert metrics == [{"vcpu_responder_invocations": 1, "vcpu_responder_declined": 1}]


def test_a_declined_drill_is_still_marked_drill() -> None:
    cfg = r.Config(**{**CONFIG.__dict__, "enabled": False})
    out, sent, _, _ = _run([], {"alarmName": ONDEMAND, "state": "ALARM", "drill": True}, config=cfg)
    assert out["drill"] is True and sent[0].startswith("DRILL — ⚪ VCPU RESPONDER — declined")


@pytest.mark.parametrize("field", ["allowed_types", "protected_ids", "name_tag_prefix"])
def test_an_empty_injected_declaration_fails_closed(field: str) -> None:
    # An empty allow-list or prefix makes the wrong instances candidates; an
    # empty protected set drops the trading box's first layer of protection.
    empty: object = "" if field == "name_tag_prefix" else frozenset()
    cfg = r.Config(**{**CONFIG.__dict__, field: empty})
    out, sent, fake, _ = _run([inst(itype="x2gd.16xlarge")], {"alarmName": ONDEMAND, "state": "ALARM"}, config=cfg)
    assert fake.stopped == [] and "Refusing to decide" in str(out["declined"])
    assert "Auto-fix: none, the responder declined" in sent[0]


@pytest.mark.parametrize(
    "override", [{"max_stops": 0}, {"max_stops": -1}, {"protect_tag_key": ""}, {"protect_tag_value": ""}]
)
def test_a_malformed_bound_or_protect_tag_declines(override: dict[str, object]) -> None:
    # max_stops < 1 is a deploy defect; an empty protect tag key or value no
    # longer matches the IAM condition backing rule 1.
    cfg = r.Config(**{**CONFIG.__dict__, **override})
    out, _, fake, _ = _run([inst(itype="x2gd.16xlarge")], {"alarmName": ONDEMAND, "state": "ALARM"}, config=cfg)
    assert fake.stopped == [] and "malformed bound or protect tag" in str(out["declined"])


def test_from_env_blank_protect_tag_reads_empty_so_the_run_declines() -> None:
    cfg = r.Config.from_env({"PROTECT_TAG_KEY": "  ", "PROTECT_TAG_VALUE": "", "VCPU_RESPONDER_MAX_STOPS": "0"})
    assert (cfg.protect_tag_key, cfg.protect_tag_value, cfg.max_stops) == ("", "", 0)


def test_a_non_alarm_state_acts_on_nothing() -> None:
    out, sent, fake, _ = _run(
        [inst(itype="x2gd.16xlarge")],
        {"detail": {"alarmName": SPOT, "state": {"value": "OK", "reason": "recovered"}}},
    )
    assert fake.stopped == [] and "not ALARM" in str(out["declined"])
    assert "Auto-fix: none needed (alarm not in ALARM)." in sent[0]
    assert "Resolution: none needed" in sent[0]


def test_an_unwatched_alarm_is_declined_as_misrouting() -> None:
    out, _, fake, _ = _run(
        [inst(itype="x2gd.16xlarge")], {"detail": {"alarmName": "example-other", "state": {"value": "ALARM"}}}
    )
    assert fake.stopped == [] and "misrouted" in str(out["declined"])


def test_an_empty_watched_alarm_set_declines_rather_than_answering_everything() -> None:
    cfg = r.Config(**{**CONFIG.__dict__, "watched_alarms": frozenset()})
    out, _, fake, _ = _run([inst(itype="x2gd.16xlarge")], {"alarmName": ONDEMAND, "state": "ALARM"}, config=cfg)
    assert fake.stopped == [] and "WATCHED_ALARMS is empty" in str(out["declined"])


def test_idempotent_under_realarm_because_stopping_leaves_the_running_set() -> None:
    # A stopping instance is no longer `running`, so a second invocation does
    # not describe, classify or stop it again.
    out, _, fake, _ = _run([], {"alarmName": ONDEMAND, "state": "ALARM"})
    assert fake.stopped == [] and out["counts"] == {"running": 0, "protected": 0, "on_policy": 0, "stop_candidates": 0}


def test_paging_failure_raises_after_the_stop_not_before() -> None:
    def boom(_text: str) -> None:
        raise r.PagingFailed("telegram down")

    fake = FakeEC2([_page(CANDIDATE)])
    with pytest.raises(r.PagingFailed):
        _run([], {"alarmName": ONDEMAND, "state": "ALARM"}, ec2=fake, page=boom)
    assert fake.stopped == ["i-0aaaaaaaaaaaaaaaa"], "a paging outage must never be the reason a runaway kept running"


# ── the event ───────────────────────────────────────────────────────────────


def test_parse_event_reads_eventbridge_and_bare_shapes() -> None:
    eb = {"detail": {"alarmName": SPOT, "state": {"value": "ALARM", "reason": "Threshold Crossed"}}}
    assert r.parse_event(eb) == (SPOT, "ALARM", "Threshold Crossed")
    assert r.parse_event({"detail": {"state": "garbage"}}) == ("(unknown)", "ALARM", "")
    assert r.parse_event({}) == ("(unknown)", "ALARM", "(direct invocation)")


# ── configuration from the environment ──────────────────────────────────────


def test_comma_joined_lists_survive_the_environment() -> None:
    # Four values are comma-joined lists; each must round-trip whole.
    cfg = r.Config.from_env(
        {
            "VCPU_RESPONDER_MODE": " Enforce ",
            "VCPU_RESPONDER_ENABLED": "false",
            "VCPU_RESPONDER_MAX_STOPS": "3",
            "DECLARED_INSTANCE_TYPES": "c5.large, m5.large,,t3.medium",
            "PROTECTED_INSTANCE_IDS": f"{TRADING_BOX},{DASHBOARD_BOX}",
            "WATCHED_ALARMS": f"{ONDEMAND},{SPOT}",
            "NAME_TAG_PREFIX": PREFIX,
            "PROTECT_TAG_KEY": "example-key",
            "PROTECT_TAG_VALUE": "keep",
            "TELEGRAM_TOKEN_PARAM": "/example/token",
            "TELEGRAM_CHAT_PARAM": "/example/chat",
            "METRIC_NAMESPACE": "Example/Infra",
            "AWS_REGION": "eu-west-1",
        }
    )
    assert cfg == r.Config(
        mode="enforce",
        enabled=False,
        max_stops=3,
        allowed_types=ALLOWED,
        protected_ids=PROTECTED_IDS,
        protect_tag_key="example-key",
        protect_tag_value="keep",
        name_tag_prefix=PREFIX,
        watched_alarms=frozenset({ONDEMAND, SPOT}),
        telegram_token_param="/example/token",
        telegram_chat_param="/example/chat",
        metric_namespace="Example/Infra",
        region="eu-west-1",
    )


def test_handler_reads_the_environment_and_fails_closed_without_it(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = (
        "WATCHED_ALARMS",
        "DECLARED_INSTANCE_TYPES",
        "PROTECTED_INSTANCE_IDS",
        "NAME_TAG_PREFIX",
        "METRIC_NAMESPACE",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    sent: list[str] = []
    monkeypatch.setattr(r, "send_telegram", lambda text, _cfg: sent.append(text))
    monkeypatch.setattr(r, "put_metrics", lambda _values, _cfg: False)
    # The decline is paged first; the unset namespace then fails the invocation.
    with pytest.raises(r.ConfigIncomplete):
        r.handler(None)
    assert len(sent) == 1 and "WATCHED_ALARMS is empty" in sent[0]


def test_an_unset_metric_namespace_errors_only_after_the_stop_and_the_page() -> None:
    # The counter alarms go blind without a namespace, so the invocation must
    # error (the -errors alarm and the drill catch it) -- but never before the stop.
    cfg = r.Config(**{**CONFIG.__dict__, "metric_namespace": ""})
    sent: list[str] = []
    fake = FakeEC2([_page(CANDIDATE)])
    with pytest.raises(r.ConfigIncomplete, match="METRIC_NAMESPACE"):
        r.respond({"alarmName": ONDEMAND, "state": "ALARM"}, cfg, ec2=fake, page=sent.append)
    assert fake.stopped == ["i-0aaaaaaaaaaaaaaaa"] and len(sent) == 1


# ── metrics and paging ──────────────────────────────────────────────────────


class _FakeCW:
    def __init__(self, error: Exception | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self._error = error

    def put_metric_data(self, **kw: object) -> object:
        if self._error is not None:
            raise self._error
        self.calls.append(kw)
        return {}


def test_metrics_go_to_the_configured_namespace() -> None:
    cw = _FakeCW()
    assert r.put_metrics({"vcpu_responder_invocations": 1}, CONFIG, cw) is True
    assert cw.calls == [
        {
            "Namespace": "Example/Infra",
            "MetricData": [{"MetricName": "vcpu_responder_invocations", "Value": 1.0, "Unit": "Count"}],
        }
    ]


def test_a_metrics_failure_or_missing_namespace_reports_nothing_emitted(capsys: pytest.CaptureFixture[str]) -> None:
    cw = _FakeCW()
    assert r.put_metrics({"x": 1}, CONFIG, _FakeCW(_client_error("Throttling", "PutMetricData"))) is False
    assert r.put_metrics({"x": 1}, r.Config(), cw) is False
    assert cw.calls == []
    out = capsys.readouterr().out
    assert "vcpu_responder_metrics_failed ClientError" in out
    assert "vcpu_responder_metrics_not_emitted METRIC_NAMESPACE is unset" in out


class _FakeSSM:
    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = values
        self.names: list[str] = []

    def get_parameter(self, *, Name: str, WithDecryption: bool) -> Mapping[str, Mapping[str, str]]:  # noqa: N803
        assert WithDecryption is True
        self.names.append(Name)
        if Name not in self._values:
            raise _client_error("ParameterNotFound", "GetParameter")
        return {"Parameter": {"Value": self._values[Name]}}


class _Resp:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


SSM = {"/example/token": "000000:invented-token", "/example/chat": "-1000000000"}


def test_telegram_posts_one_truncated_message(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[object] = []

    def fake_urlopen(req: object, timeout: int) -> _Resp:
        seen.append(req)
        return _Resp(200)

    monkeypatch.setattr(r.urllib.request, "urlopen", fake_urlopen)
    r.send_telegram("y" * 5000, CONFIG, _FakeSSM(SSM))
    assert len(seen) == 1
    req = seen[0]
    assert isinstance(req, r.urllib.request.Request)
    assert req.full_url.startswith("https://api.telegram.org/bot")
    body = req.data
    assert isinstance(body, bytes) and body.count(b"y") == r.TELEGRAM_MAX_CHARS


def test_telegram_failures_raise_without_the_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(r.urllib.request, "urlopen", lambda req, timeout: _Resp(502))
    with pytest.raises(r.PagingFailed, match="HTTP 502"):
        r.send_telegram("hi", CONFIG, _FakeSSM(SSM))

    def refuse(req: object, timeout: int) -> _Resp:
        raise OSError(f"connection refused for {SSM['/example/token']}")

    monkeypatch.setattr(r.urllib.request, "urlopen", refuse)
    with pytest.raises(r.PagingFailed) as e:
        r.send_telegram("hi", CONFIG, _FakeSSM(SSM))
    assert "invented-token" not in str(e.value) and "OSError" in str(e.value)

    with pytest.raises(r.PagingFailed, match="ClientError"):
        r.send_telegram("hi", CONFIG, _FakeSSM({}))


def test_telegram_unconfigured_raises_before_any_read() -> None:
    ssm = _FakeSSM(SSM)
    with pytest.raises(r.PagingFailed, match="not configured"):
        r.send_telegram("hi", r.Config(), ssm)
    assert ssm.names == []
