"""The shared action-pin classifier: parsing, ref shape, and the three outcomes."""

from __future__ import annotations

import urllib.error
import urllib.request
from io import BytesIO
from unittest.mock import Mock

import pytest

from nousergon_lib.action_pins import (
    ObjectKind,
    RefShape,
    ResolutionError,
    UsesKind,
    classify_object,
    get_github_object,
    parse_uses,
    ref_shape,
)

SHA_A = "a" * 40
SHA_B = "b" * 40


class _Table:
    """A ``get`` answering from a path -> (status, body) table; 404 otherwise."""

    def __init__(self, table: dict[str, tuple[int, object]]) -> None:
        self.table = table
        self.calls: list[str] = []

    def __call__(self, path: str) -> tuple[int, object]:
        self.calls.append(path)
        return self.table.get(path, (404, None))


# ── parsing ──────────────────────────────────────────────────────────────────


def test_parses_owner_repo_and_ref() -> None:
    p = parse_uses(f"actions/checkout@{SHA_A}")
    assert (p.kind, p.owner, p.repo, p.path, p.ref) == (UsesKind.PARSED, "actions", "checkout", "", SHA_A)
    assert p.owner_repo == "actions/checkout"


def test_parses_the_path_form_and_queries_only_owner_repo() -> None:
    p = parse_uses(f"nousergon/nousergon-lib/.github/workflows/x.yml@{SHA_A}")
    assert p.kind is UsesKind.PARSED
    assert p.path == "/.github/workflows/x.yml"
    assert p.owner_repo == "nousergon/nousergon-lib"


@pytest.mark.parametrize("value", ["./.github/actions/x", ".\\x", "docker://alpine:3.20"])
def test_local_and_docker_are_skipped(value: str) -> None:
    assert parse_uses(value).kind is UsesKind.SKIPPED


def test_unpinned_and_unparseable_are_distinguished() -> None:
    assert parse_uses("actions/checkout").kind is UsesKind.UNPINNED
    assert parse_uses("checkout@v4").kind is UsesKind.UNPARSEABLE


# ── ref shape ────────────────────────────────────────────────────────────────


def test_only_40_lowercase_hex_is_a_sha() -> None:
    assert ref_shape(SHA_A) is RefShape.SHA
    assert ref_shape("0123456789abcdef" * 2 + "01234567") is RefShape.SHA


def test_short_and_long_hex_are_their_own_shapes() -> None:
    assert ref_shape("abc1234") is RefShape.SHORT_HEX
    assert ref_shape("a" * 39) is RefShape.SHORT_HEX
    assert ref_shape("a" * 41) is RefShape.LONG_HEX
    assert ref_shape("A" * 39) is RefShape.SHORT_HEX


def test_uppercase_40_hex_and_names_are_other() -> None:
    assert ref_shape("A" * 40) is RefShape.OTHER
    for ref in ("main", "v4", "release-1.2", "g" * 40):
        assert ref_shape(ref) is RefShape.OTHER


# ── classification ───────────────────────────────────────────────────────────


def test_commit() -> None:
    v = classify_object(_Table({f"repos/o/r/commits/{SHA_A}": (200, {"sha": SHA_A})}), "o/r", SHA_A)
    assert v.kind is ObjectKind.COMMIT


def test_annotated_tag_object_names_tag_and_target() -> None:
    get = _Table({f"repos/o/r/git/tags/{SHA_A}": (200, {"tag": "v1", "object": {"sha": SHA_B}})})
    v = classify_object(get, "o/r", SHA_A)
    assert (v.kind, v.detail, v.tag_name, v.target_sha) == (ObjectKind.INVALID, "tag_object", "v1", SHA_B)


def test_blob() -> None:
    v = classify_object(_Table({f"repos/o/r/git/blobs/{SHA_A}": (200, {})}), "o/r", SHA_A)
    assert (v.kind, v.detail) == (ObjectKind.INVALID, "blob")


def test_missing_object_in_a_visible_repo_is_invalid() -> None:
    v = classify_object(_Table({"repos/o/r": (200, {})}), "o/r", SHA_A)
    assert (v.kind, v.detail) == (ObjectKind.INVALID, "missing")


def test_invisible_repo_is_unreadable_not_invalid() -> None:
    v = classify_object(_Table({}), "o/private", SHA_A)
    assert (v.kind, v.detail) == (ObjectKind.UNREADABLE, "repo_not_visible")


def test_transport_faults_propagate() -> None:
    def boom(path: str) -> tuple[int, object]:
        raise ResolutionError(f"GET /{path} -> HTTP 500")

    with pytest.raises(ResolutionError):
        classify_object(boom, "o/r", SHA_A)


def test_a_commit_costs_one_request() -> None:
    get = _Table({f"repos/o/r/commits/{SHA_A}": (200, {})})
    classify_object(get, "o/r", SHA_A)
    assert get.calls == [f"repos/o/r/commits/{SHA_A}"]


# Coverage for consumers migrating from a standalone SHA pin validator:
# - Plain and reusable uses, line numbers, local actions and missing refs:
#   this file's parse tests and test_check_action_pins.py's directory, line
#   annotation, reusable-workflow and legacy-verdict tests.
# - Comments, default offline mode, valid and mutable CLI input, annotated
#   tag and unresolved-object findings: tests/test_registry_validation.py.
# - Commit, tag target, 404 and unreadable repository: object tests above.
# - Usage, clean/invalid exit and unreachable API: test_check_action_pins.py
#   covers its guard contract. The shared console command's exit 3 and
#   missing directory are covered in tests/test_registry_validation.py.
# - Recovery, exhausted timeout and rate limits: transport tests below.


def test_transient_github_failure_retries_before_reporting_a_pin_unmeasured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Response(BytesIO):
        status = 200

    urlopen = Mock(side_effect=[
        urllib.error.HTTPError("https://example.test", 502, "unavailable", None, None),
        Response(b"{}"),
    ])
    delay = Mock()
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", delay)
    assert get_github_object("repos/example/action/commits/" + "a" * 40, None) == (200, {})
    assert urlopen.call_count == 2
    delay.assert_called_once_with(1)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (TimeoutError(), "TimeoutError"),
        (urllib.error.HTTPError("https://example.test", 403, "rate limited", None, None), "HTTP 403"),
        (urllib.error.HTTPError("https://example.test", 429, "rate limited", None, None), "HTTP 429"),
    ],
)
def test_exhausted_github_reads_never_become_invalid_pin_findings(
    monkeypatch: pytest.MonkeyPatch, error: OSError, message: str
) -> None:
    urlopen = Mock(side_effect=error)
    delay = Mock()
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr("time.sleep", delay)
    with pytest.raises(ResolutionError, match=message):
        get_github_object("repos/example/action/commits/" + "a" * 40, None)
    assert urlopen.call_count == 3
    assert [call.args for call in delay.call_args_list] == [(1,), (2,)]


def test_invalid_github_json_is_unmeasured_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    class Response(BytesIO):
        status = 200

    urlopen = Mock(return_value=Response(b"{"))
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(ResolutionError, match="invalid JSON"):
        get_github_object("repos/example/action/commits/" + "a" * 40, None)
    urlopen.assert_called_once()


def test_permanent_github_http_error_does_not_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    urlopen = Mock(side_effect=urllib.error.HTTPError("https://example.test", 401, "unauthorized", None, None))
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    with pytest.raises(ResolutionError, match="HTTP 401"):
        get_github_object("repos/example/action/commits/" + "a" * 40, None)
    urlopen.assert_called_once()


@pytest.mark.parametrize("status", [404, 422])
def test_missing_github_objects_are_definitive_without_retry(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    urlopen = Mock(side_effect=urllib.error.HTTPError("https://example.test", status, "missing", None, None))
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    assert get_github_object("repos/example/action/commits/" + "a" * 40, None) == (status, None)
    urlopen.assert_called_once()
