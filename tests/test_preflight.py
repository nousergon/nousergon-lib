"""Unit tests for BasePreflight primitives."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest import mock

import pytest

from nousergon_lib.preflight import BasePreflight


@pytest.fixture(autouse=True)
def _deterministic_secret_resolution(monkeypatch):
    """Force ``krepis.secrets.get_secret`` to resolve from ``os.environ``
    only, and clear its per-process cache before/after each test.

    ``_github_auth_headers`` (alpha-engine-config-I7925) now resolves
    ``GITHUB_TOKEN`` via ``get_secret`` instead of a literal
    ``os.environ.get`` — that helper defaults to an SSM-first lookup with
    a process-wide cache, both of which would make the many
    ``monkeypatch.setenv("GITHUB_TOKEN", ...)`` tests below flaky/order-
    dependent without this. Forcing the ``env`` source and clearing the
    cache keeps their existing behavior deterministic without weakening
    any assertion.
    """
    import krepis.secrets as _secrets

    monkeypatch.setenv("ALPHA_ENGINE_SECRETS_SOURCE", "env")
    _secrets.clear_cache()
    yield
    _secrets.clear_cache()


class _Concrete(BasePreflight):
    """Minimal concrete subclass for testing primitives directly."""
    def run(self) -> None:
        self.check_env_vars("FAKE_VAR")


# ── Constructor ──────────────────────────────────────────────────────────


def test_missing_bucket_raises():
    with pytest.raises(ValueError, match="bucket is required"):
        _Concrete("")


def test_region_defaults_from_env(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    p = _Concrete("bkt")
    assert p.region == "eu-west-1"


def test_region_defaults_to_us_east_1(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    p = _Concrete("bkt")
    assert p.region == "us-east-1"


# ── run() override enforcement ───────────────────────────────────────────


def test_base_run_raises_not_implemented():
    p = BasePreflight("bkt")
    with pytest.raises(NotImplementedError, match="must override run"):
        p.run()


# ── check_env_vars ───────────────────────────────────────────────────────


def test_check_env_vars_all_set(monkeypatch):
    monkeypatch.setenv("FOO", "1")
    monkeypatch.setenv("BAR", "1")
    p = _Concrete("bkt")
    p.check_env_vars("FOO", "BAR")  # should not raise


def test_check_env_vars_one_missing(monkeypatch):
    monkeypatch.setenv("FOO", "1")
    monkeypatch.delenv("BAR", raising=False)
    p = _Concrete("bkt")
    with pytest.raises(RuntimeError, match=r"\['BAR'\]"):
        p.check_env_vars("FOO", "BAR")


def test_check_env_vars_empty_value_counts_as_missing(monkeypatch):
    monkeypatch.setenv("FOO", "")
    p = _Concrete("bkt")
    with pytest.raises(RuntimeError, match=r"\['FOO'\]"):
        p.check_env_vars("FOO")


# ── check_s3_bucket ──────────────────────────────────────────────────────


def test_check_s3_bucket_success():
    p = _Concrete("bkt")
    mock_client = mock.Mock()
    mock_client.head_bucket.return_value = {}
    with mock.patch("boto3.client", return_value=mock_client):
        p.check_s3_bucket()
    mock_client.head_bucket.assert_called_once_with(Bucket="bkt")


def test_check_s3_bucket_failure_raises():
    p = _Concrete("bkt")
    mock_client = mock.Mock()
    mock_client.head_bucket.side_effect = Exception("AccessDenied")
    with mock.patch("boto3.client", return_value=mock_client):
        with pytest.raises(RuntimeError, match="S3 bucket 'bkt' unreachable"):
            p.check_s3_bucket()


# ── check_s3_key ─────────────────────────────────────────────────────────


def test_check_s3_key_exists():
    p = _Concrete("bkt")
    mock_client = mock.Mock()
    mock_client.head_object.return_value = {
        "LastModified": datetime.now(timezone.utc),
    }
    with mock.patch("boto3.client", return_value=mock_client):
        p.check_s3_key("some/key")


def test_check_s3_key_missing_raises():
    from botocore.exceptions import ClientError
    p = _Concrete("bkt")
    mock_client = mock.Mock()
    mock_client.head_object.side_effect = ClientError(
        {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject"
    )
    with mock.patch("boto3.client", return_value=mock_client):
        with pytest.raises(RuntimeError, match="does not exist"):
            p.check_s3_key("some/key")


def test_check_s3_key_stale_raises():
    p = _Concrete("bkt")
    mock_client = mock.Mock()
    mock_client.head_object.return_value = {
        "LastModified": datetime.now(timezone.utc) - timedelta(days=10),
    }
    with mock.patch("boto3.client", return_value=mock_client):
        with pytest.raises(RuntimeError, match="10 days stale"):
            p.check_s3_key("some/key", max_age_days=4)


def test_check_s3_key_fresh_passes():
    p = _Concrete("bkt")
    mock_client = mock.Mock()
    mock_client.head_object.return_value = {
        "LastModified": datetime.now(timezone.utc) - timedelta(days=2),
    }
    with mock.patch("boto3.client", return_value=mock_client):
        p.check_s3_key("some/key", max_age_days=4)


def test_check_s3_key_non_404_error_raises_generic():
    from botocore.exceptions import ClientError
    p = _Concrete("bkt")
    mock_client = mock.Mock()
    mock_client.head_object.side_effect = ClientError(
        {"Error": {"Code": "AccessDenied"}}, "HeadObject"
    )
    with mock.patch("boto3.client", return_value=mock_client):
        with pytest.raises(RuntimeError, match="unreachable"):
            p.check_s3_key("some/key")


# ── check_ib_paper_account ───────────────────────────────────────────────


def test_check_ib_paper_account_valid():
    p = _Concrete("bkt")
    p.check_ib_paper_account("DU1234567")


def test_check_ib_paper_account_live_raises():
    p = _Concrete("bkt")
    with pytest.raises(RuntimeError, match="not a paper account"):
        p.check_ib_paper_account("U1234567")


def test_check_ib_paper_account_empty_raises():
    p = _Concrete("bkt")
    with pytest.raises(RuntimeError, match="account_id is empty"):
        p.check_ib_paper_account("")


# ── check_arcticdb_fresh (stubbed — arcticdb is optional) ────────────────


def test_check_arcticdb_fresh_missing_import_raises():
    """If arcticdb isn't installed, the primitive should raise with a
    clear install hint."""
    p = _Concrete("bkt")
    with mock.patch.dict("sys.modules", {"arcticdb": None}):
        with pytest.raises(RuntimeError, match="arcticdb not importable"):
            p.check_arcticdb_fresh("universe", "SPY", max_stale_days=4)


@pytest.mark.parametrize(
    ("endpoint_url", "expected_uri"),
    [
        (
            None,
            "s3s://s3.us-west-2.amazonaws.com:bkt"
            "?path_prefix=arcticdb&aws_auth=true",
        ),
        (
            "http://minio:9000",
            "s3://minio:bkt?port=9000&path_prefix=arcticdb&aws_auth=true",
        ),
    ],
)
def test_check_arcticdb_fresh_uses_canonical_uri(
    monkeypatch, endpoint_url, expected_uri
):
    """The preflight probes the same endpoint as the shared ArcticDB opener."""
    pd = pytest.importorskip("pandas")
    if endpoint_url is None:
        monkeypatch.delenv("CRUCIBLE_S3_ENDPOINT_URL", raising=False)
    else:
        monkeypatch.setenv("CRUCIBLE_S3_ENDPOINT_URL", endpoint_url)

    fresh_df = pd.DataFrame(
        {"Close": [100.0]},
        index=pd.DatetimeIndex([pd.Timestamp.now(tz="UTC")]),
    )
    mock_lib = mock.Mock()
    mock_lib.read.return_value.data = fresh_df
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib
    stub_arcticdb = mock.Mock()
    stub_arcticdb.Arctic.return_value = mock_arctic

    with mock.patch.dict("sys.modules", {"arcticdb": stub_arcticdb}):
        _Concrete("bkt", region="us-west-2").check_arcticdb_fresh(
            "universe", "SPY", max_stale_days=4
        )

    stub_arcticdb.Arctic.assert_called_once_with(expected_uri)


def test_check_arcticdb_fresh_stale_raises():
    """Full path test: mock arcticdb + pandas and assert the freshness
    check fires when the last date is older than the threshold."""
    pd = pytest.importorskip("pandas")
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    p = _Concrete("bkt")
    old_idx = pd.DatetimeIndex([pd.Timestamp("2026-04-01")])
    stale_df = pd.DataFrame({"Close": [100.0]}, index=old_idx)

    mock_versioned_item = mock.Mock()
    mock_versioned_item.data = stale_df
    mock_lib = mock.Mock()
    mock_lib.read.return_value = mock_versioned_item
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib

    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        # Set "now" implicitly — stale_df is 2026-04-01, today is 2026-04-14+
        with pytest.raises(RuntimeError, match="days stale"):
            p.check_arcticdb_fresh("universe", "SPY", max_stale_days=4)


# ── check_arcticdb_universe_fresh (per-symbol scan) ──────────────────────


def _build_mock_lib(symbol_to_last_date: dict, fail_symbols: tuple = ()):
    """Helper: construct a mocked ArcticDB library where ``tail(sym, n=1)``
    returns a frame with ``last_date`` for each symbol, or raises for
    symbols in ``fail_symbols``."""
    pd = pytest.importorskip("pandas")
    mock_lib = mock.Mock()
    mock_lib.list_symbols.return_value = list(symbol_to_last_date.keys())

    def _tail(sym, n=1):
        if sym in fail_symbols:
            raise RuntimeError(f"simulated read failure for {sym}")
        last = symbol_to_last_date[sym]
        df = pd.DataFrame(
            {"Close": [1.0]},
            index=pd.DatetimeIndex([pd.Timestamp(last)]),
        )
        item = mock.Mock()
        item.data = df
        return item

    mock_lib.tail.side_effect = _tail
    return mock_lib


@pytest.mark.parametrize(
    ("endpoint_url", "expected_uri"),
    [
        (
            None,
            "s3s://s3.us-west-2.amazonaws.com:bkt"
            "?path_prefix=arcticdb&aws_auth=true",
        ),
        (
            "http://minio:9000",
            "s3://minio:bkt?port=9000&path_prefix=arcticdb&aws_auth=true",
        ),
    ],
)
def test_check_arcticdb_universe_fresh_uses_canonical_uri(
    monkeypatch, endpoint_url, expected_uri
):
    """The per-symbol scan opens ArcticDB at the same canonical URI as the
    shared opener — in the AWS default and in the endpoint-override case.

    This is the second of the two pre-flight ArcticDB sites; without it a
    revert of ``check_arcticdb_universe_fresh`` to an inline
    ``amazonaws.com:`` string would leave the suite green.
    """
    pytest.importorskip("pandas")
    if endpoint_url is None:
        monkeypatch.delenv("CRUCIBLE_S3_ENDPOINT_URL", raising=False)
    else:
        monkeypatch.setenv("CRUCIBLE_S3_ENDPOINT_URL", endpoint_url)

    today = datetime.now(timezone.utc).date()
    mock_lib = _build_mock_lib({"AAPL": today})
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib
    stub_arcticdb = mock.Mock()
    stub_arcticdb.Arctic.return_value = mock_arctic

    with mock.patch.dict("sys.modules", {"arcticdb": stub_arcticdb}):
        with pytest.warns(DeprecationWarning, match="moved upstream|deprecated"):
            _Concrete("bkt", region="us-west-2").check_arcticdb_universe_fresh(
                "universe", max_stale_days=5
            )

    stub_arcticdb.Arctic.assert_called_once_with(expected_uri)


def test_check_arcticdb_universe_fresh_missing_import_raises():
    p = _Concrete("bkt")
    with mock.patch.dict("sys.modules", {"arcticdb": None}):
        with pytest.raises(RuntimeError, match="arcticdb not importable"):
            p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


def test_check_arcticdb_universe_fresh_all_fresh_passes():
    pytest.importorskip("pandas")
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    today = datetime.now(timezone.utc).date()
    fresh = {
        "AAPL": today,
        "MSFT": today - timedelta(days=1),
        "NVDA": today - timedelta(days=2),
    }
    mock_lib = _build_mock_lib(fresh)
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib

    p = _Concrete("bkt")
    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


def test_check_arcticdb_universe_fresh_stale_symbol_raises():
    pytest.importorskip("pandas")
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    today = datetime.now(timezone.utc).date()
    mixed = {
        "AAPL": today,
        "ASGN": today - timedelta(days=30),  # well past 5d threshold
        "MSFT": today - timedelta(days=1),
    }
    mock_lib = _build_mock_lib(mixed)
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib

    p = _Concrete("bkt")
    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        with pytest.raises(RuntimeError, match=r"have stale data.*ASGN"):
            p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


def test_check_arcticdb_universe_fresh_empty_library_raises():
    pytest.importorskip("pandas")
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    mock_lib = mock.Mock()
    mock_lib.list_symbols.return_value = []
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib

    p = _Concrete("bkt")
    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        with pytest.raises(RuntimeError, match="zero symbols"):
            p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


def test_check_arcticdb_universe_fresh_read_error_is_fatal():
    """A symbol that can't be read is treated as fatal — silent read
    errors here would mask exactly the write-skip class this scan
    exists to catch."""
    pytest.importorskip("pandas")
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    today = datetime.now(timezone.utc).date()
    symbols = {"AAPL": today, "BROKEN": today, "MSFT": today}
    mock_lib = _build_mock_lib(symbols, fail_symbols=("BROKEN",))
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib

    p = _Concrete("bkt")
    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        with pytest.raises(RuntimeError, match=r"could not be read.*BROKEN"):
            p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


def test_check_arcticdb_universe_fresh_library_unreachable_raises():
    pytest.importorskip("pandas")
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    mock_arctic = mock.Mock()
    mock_arctic.get_library.side_effect = RuntimeError("S3 timeout")

    p = _Concrete("bkt")
    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        with pytest.raises(RuntimeError, match="library 'universe' unreachable"):
            p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


def test_check_arcticdb_universe_fresh_stale_list_truncated_at_10():
    """When more than 10 symbols are stale, the error message lists
    the 10 stalest plus a +N more counter."""
    pytest.importorskip("pandas")
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    today = datetime.now(timezone.utc).date()
    # 15 stale symbols; staleness varies so sort-by-stalest can be checked
    stale = {
        f"TKR{i:02d}": today - timedelta(days=10 + i) for i in range(15)
    }
    mock_lib = _build_mock_lib(stale)
    mock_arctic = mock.Mock()
    mock_arctic.get_library.return_value = mock_lib

    p = _Concrete("bkt")
    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        with pytest.raises(RuntimeError, match=r"\+5 more"):
            p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


def test_check_arcticdb_universe_fresh_emits_deprecation_warning():
    """The primitive emits DeprecationWarning so callers know it's
    scheduled for removal. Data-freshness moved upstream 2026-05-05."""
    try:
        import arcticdb  # noqa: F401
    except ImportError:
        pytest.skip("arcticdb not installed")

    mock_arctic = mock.Mock()
    mock_arctic.get_library.side_effect = RuntimeError("don't actually scan")

    p = _Concrete("bkt")
    with mock.patch("arcticdb.Arctic", return_value=mock_arctic):
        with pytest.warns(DeprecationWarning, match="moved upstream|deprecated"):
            with pytest.raises(RuntimeError):
                p.check_arcticdb_universe_fresh("universe", max_stale_days=5)


# ── check_deploy_drift ────────────────────────────────────────────────────


def test_check_deploy_drift_passes_when_baked_matches_upstream(tmp_path):
    """Image SHA matches origin/main → no raise + info log."""
    sha = "abc123def456ghi789jkl012mno345pqr678stu9"
    sha_file = tmp_path / "GIT_SHA.txt"
    sha_file.write_text(sha + "\n")

    p = _Concrete("bkt")
    with mock.patch(
        "nousergon_lib.preflight._fetch_origin_main_sha",
        return_value=sha,
    ):
        p.check_deploy_drift("nousergon/crucible-predictor", sha_file=sha_file)


def test_check_deploy_drift_raises_on_sha_mismatch(tmp_path):
    """Baked SHA differs from origin/main HEAD and is not an ancestor
    (unrelated SHAs) → hard-fail with both stamps."""
    sha_file = tmp_path / "GIT_SHA.txt"
    sha_file.write_text("aaaaaaaa" * 5 + "\n")

    p = _Concrete("bkt")
    with mock.patch(
        "nousergon_lib.preflight._fetch_origin_main_sha",
        return_value="bbbbbbbb" * 5,
    ), mock.patch(
        "nousergon_lib.preflight._is_ancestor",
        return_value=False,
    ):
        with pytest.raises(RuntimeError, match="Deploy drift"):
            p.check_deploy_drift("nousergon/crucible-predictor", sha_file=sha_file)


def test_check_deploy_drift_passes_on_ancestor_relationship(tmp_path):
    """Baked SHA differs from upstream HEAD but is a valid ancestor of it
    (the benign back-to-back-merge race) → no raise + info log."""
    sha_file = tmp_path / "GIT_SHA.txt"
    sha_file.write_text("aaaaaaaa" * 5 + "\n")

    p = _Concrete("bkt")
    with mock.patch(
        "nousergon_lib.preflight._fetch_origin_main_sha",
        return_value="bbbbbbbb" * 5,
    ), mock.patch(
        "nousergon_lib.preflight._is_ancestor",
        return_value=True,
    ) as is_ancestor:
        p.check_deploy_drift("nousergon/crucible-predictor", sha_file=sha_file)
    is_ancestor.assert_called_once_with(
        "nousergon/crucible-predictor",
        base="aaaaaaaa" * 5,
        head="bbbbbbbb" * 5,
        timeout=5.0,
    )


def test_check_deploy_drift_warns_and_passes_when_stamp_missing(tmp_path, caplog):
    """No GIT_SHA stamp file (legacy build) → warn-and-pass, no GitHub call."""
    p = _Concrete("bkt")
    with mock.patch(
        "nousergon_lib.preflight._fetch_origin_main_sha",
    ) as fetch:
        with caplog.at_level("WARNING"):
            p.check_deploy_drift(
                "nousergon/crucible-predictor",
                sha_file=tmp_path / "does-not-exist",
            )
        fetch.assert_not_called()
    assert any("no baked GIT_SHA" in r.message for r in caplog.records)


def test_check_deploy_drift_warns_and_passes_on_unknown_stamp(tmp_path, caplog):
    """Stamp file holds 'unknown' (build-arg omitted) → warn-and-pass."""
    sha_file = tmp_path / "GIT_SHA.txt"
    sha_file.write_text("unknown\n")

    p = _Concrete("bkt")
    with mock.patch(
        "nousergon_lib.preflight._fetch_origin_main_sha",
    ) as fetch:
        with caplog.at_level("WARNING"):
            p.check_deploy_drift("nousergon/crucible-predictor", sha_file=sha_file)
        fetch.assert_not_called()
    assert any("no baked GIT_SHA" in r.message for r in caplog.records)


def test_check_deploy_drift_warns_and_passes_on_github_outage(tmp_path):
    """GitHub API returns None (outage / parse error) → warn-and-pass.
    A trading-hours Lambda must not block on a transient GitHub issue."""
    sha_file = tmp_path / "GIT_SHA.txt"
    sha_file.write_text("abcdef1234567890" + "\n")

    p = _Concrete("bkt")
    with mock.patch(
        "nousergon_lib.preflight._fetch_origin_main_sha",
        return_value=None,
    ):
        # No exception expected
        p.check_deploy_drift("nousergon/crucible-predictor", sha_file=sha_file)


# ── _fetch_origin_main_sha network-error coverage ─────────────────────────
# Direct unit tests for the helper's except clause — the upstream tests
# above all mock the helper, so a regression in its catch-tuple (e.g.
# the 2026-05-07 weekday SF crash where TimeoutError leaked past
# URLError) wouldn't surface there.

def test_fetch_origin_main_sha_returns_none_on_url_error():
    import urllib.error

    from nousergon_lib.preflight import _fetch_origin_main_sha
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError("dns failure"),
    ):
        assert _fetch_origin_main_sha("nousergon/crucible-predictor") is None


def test_fetch_origin_main_sha_returns_none_on_read_timeout():
    """Regression: urlopen raises a bare TimeoutError on read-phase
    timeouts (inside getresponse), not URLError. The 2026-05-07 weekday
    SF DeployDriftCheck Lambda crashed because the previous catch tuple
    only listed URLError/HTTPError. The helper is documented as
    warn-and-continue on any GitHub-side error, so this must degrade
    gracefully too."""
    from nousergon_lib.preflight import _fetch_origin_main_sha
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=TimeoutError("The read operation timed out"),
    ):
        assert _fetch_origin_main_sha("nousergon/crucible-predictor") is None


def test_fetch_origin_main_sha_returns_none_on_json_parse_error():
    from nousergon_lib.preflight import _fetch_origin_main_sha
    fake_resp = mock.MagicMock()
    fake_resp.read.return_value = b"not valid json{{{"
    fake_resp.__enter__ = mock.MagicMock(return_value=fake_resp)
    fake_resp.__exit__ = mock.MagicMock(return_value=False)
    with mock.patch("urllib.request.urlopen", return_value=fake_resp):
        assert _fetch_origin_main_sha("nousergon/crucible-predictor") is None


# ── _is_ancestor ────────────────────────────────────────────────────────
# Direct unit tests for the compare-API ancestry helper. GitHub's compare
# endpoint reports `status` as identical/ahead/behind/diverged; only the
# first two mean `base` is reachable by walking `head`'s history back.


@pytest.mark.parametrize("status", ["identical", "ahead"])
def test_is_ancestor_true_when_status_identical_or_ahead(status):
    from nousergon_lib.preflight import _is_ancestor
    fake_resp = mock.MagicMock()
    fake_resp.read.return_value = json.dumps({"status": status}).encode()
    fake_resp.__enter__ = mock.MagicMock(return_value=fake_resp)
    fake_resp.__exit__ = mock.MagicMock(return_value=False)
    with mock.patch("urllib.request.urlopen", return_value=fake_resp):
        assert _is_ancestor("nousergon/crucible-predictor", base="a" * 40, head="b" * 40) is True


@pytest.mark.parametrize("status", ["behind", "diverged"])
def test_is_ancestor_false_when_status_behind_or_diverged(status):
    from nousergon_lib.preflight import _is_ancestor
    fake_resp = mock.MagicMock()
    fake_resp.read.return_value = json.dumps({"status": status}).encode()
    fake_resp.__enter__ = mock.MagicMock(return_value=fake_resp)
    fake_resp.__exit__ = mock.MagicMock(return_value=False)
    with mock.patch("urllib.request.urlopen", return_value=fake_resp):
        assert _is_ancestor("nousergon/crucible-predictor", base="a" * 40, head="b" * 40) is False


def _fake_json_response(payload):
    resp = mock.MagicMock()
    resp.read.return_value = json.dumps(payload).encode()
    resp.__enter__ = mock.MagicMock(return_value=resp)
    resp.__exit__ = mock.MagicMock(return_value=False)
    return resp


def _http_error(code):
    import urllib.error
    return urllib.error.HTTPError(
        "https://api.github.com/x", code, "boom", hdrs=None, fp=None,
    )


def test_is_ancestor_none_on_url_error():
    """Compare-API unreachable → None (UNRESOLVED), never False.

    False means "GitHub answered, and base is not an ancestor". Returning
    it for a transport failure is what produced the 2026-08-20 false halt:
    the caller then raised a message asserting a non-ancestry that GitHub
    had never stated. The caller still fails closed on None — but says so.
    """
    import urllib.error

    from nousergon_lib.preflight import _is_ancestor
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=urllib.error.URLError("dns failure"),
    ):
        assert _is_ancestor(
            "nousergon/crucible-predictor", base="a" * 40, head="b" * 40,
            sleep=lambda _s: None,
        ) is None


def test_is_ancestor_none_on_json_parse_error():
    from nousergon_lib.preflight import _is_ancestor
    fake_resp = mock.MagicMock()
    fake_resp.read.return_value = b"not valid json{{{"
    fake_resp.__enter__ = mock.MagicMock(return_value=fake_resp)
    fake_resp.__exit__ = mock.MagicMock(return_value=False)
    with mock.patch("urllib.request.urlopen", return_value=fake_resp):
        assert _is_ancestor(
            "nousergon/crucible-predictor", base="a" * 40, head="b" * 40,
            sleep=lambda _s: None,
        ) is None


@pytest.mark.parametrize("code", [408, 425, 429, 500, 502, 503, 504])
def test_is_ancestor_retries_transient_http_and_succeeds(code):
    """The exact 2026-08-20 shape: one transient 5xx followed by a good
    answer must resolve to the good answer, not to a drift halt."""
    from nousergon_lib.preflight import _is_ancestor
    slept = []
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=[_http_error(code), _fake_json_response({"status": "ahead"})],
    ):
        assert _is_ancestor(
            "nousergon/crucible-predictor", base="a" * 40, head="b" * 40,
            sleep=slept.append,
        ) is True
    assert slept == [0.5]


def test_is_ancestor_none_when_transient_persists_across_all_attempts():
    from nousergon_lib.preflight import _is_ancestor
    slept = []
    with mock.patch(
        "urllib.request.urlopen", side_effect=[_http_error(500)] * 3,
    ) as urlopen:
        assert _is_ancestor(
            "nousergon/crucible-predictor", base="a" * 40, head="b" * 40,
            sleep=slept.append,
        ) is None
    assert urlopen.call_count == 3
    assert slept == [0.5, 1.5]


@pytest.mark.parametrize("code", [404, 422])
def test_is_ancestor_false_and_no_retry_on_definitive_http_error(code):
    """404/422 is GitHub answering: the SHA is unknown or uncomparable —
    the force-push/rewrite case this guard exists for. Answer it once."""
    from nousergon_lib.preflight import _is_ancestor
    with mock.patch(
        "urllib.request.urlopen", side_effect=_http_error(code),
    ) as urlopen:
        assert _is_ancestor(
            "nousergon/crucible-predictor", base="a" * 40, head="b" * 40,
            sleep=lambda _s: None,
        ) is False
    assert urlopen.call_count == 1


def test_github_get_json_sends_bearer_token_when_env_set(monkeypatch):
    """A token lifts the caller off the unauthenticated 60 req/hr ceiling —
    a rate-limit 403/429 is one of the transports that produced the false
    halt, so raising the ceiling where a token exists is part of the fix."""
    from nousergon_lib.preflight import github_get_json
    monkeypatch.setenv("GITHUB_TOKEN", "tok-123")
    with mock.patch(
        "urllib.request.urlopen", return_value=_fake_json_response({"ok": True}),
    ) as urlopen:
        payload, definitive = github_get_json(
            "https://api.github.com/x", allow_ambient_auth=True,
        )
    assert (payload, definitive) == ({"ok": True}, True)
    sent = urlopen.call_args.args[0]
    assert sent.get_header("Authorization") == "Bearer tok-123"


def test_github_get_json_omits_auth_header_when_no_token(monkeypatch):
    from nousergon_lib.preflight import github_get_json
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with mock.patch(
        "urllib.request.urlopen", return_value=_fake_json_response({"ok": True}),
    ) as urlopen:
        github_get_json("https://api.github.com/x")
    assert urlopen.call_args.args[0].get_header("Authorization") is None


def test_check_deploy_drift_unresolved_ancestry_raises_distinct_message(tmp_path):
    """An unresolved ancestry still halts — but the message must not claim
    a non-ancestry GitHub never confirmed."""
    sha_file = tmp_path / "GIT_SHA.txt"
    sha_file.write_text("aaaaaaaa" * 5 + "\n")

    p = _Concrete("bkt")
    with mock.patch(
        "nousergon_lib.preflight._fetch_origin_main_sha",
        return_value="bbbbbbbb" * 5,
    ), mock.patch(
        "nousergon_lib.preflight._is_ancestor",
        return_value=None,
    ):
        with pytest.raises(RuntimeError, match="Deploy drift UNRESOLVED") as exc:
            p.check_deploy_drift("nousergon/crucible-predictor", sha_file=sha_file)
    assert "is not an ancestor" not in str(exc.value)


# ── alpha-engine-config-I7924: a rejected credential must never halt ─────────
# The 2026-08-21 preopen halt in one sentence: the predictor Lambda picked up
# an expired GITHUB_TOKEN from the SSM-to-env builder, GitHub answered 401,
# github_get_json called that a DEFINITIVE negative, check_deploy_drift omitted
# sf_drift as unmeasured, and DeployDriftGate's fail-closed branch stopped the
# trading day. Every repo read here is public, so the anonymous request that
# had worked every prior morning was still available and was never tried.

@pytest.mark.parametrize("code", [401, 403])
def test_github_get_json_retries_unauthenticated_when_credential_rejected(
    monkeypatch, code,
):
    """A rejected token is retried WITHOUT the token, and succeeds."""
    from nousergon_lib.preflight import github_get_json
    monkeypatch.setenv("GITHUB_TOKEN", "expired-tok")
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=[_http_error(code), _fake_json_response({"commit": {"sha": "s"}})],
    ) as urlopen:
        payload, definitive = github_get_json(
            "https://api.github.com/x", sleep=lambda _s: None,
            allow_ambient_auth=True,
        )
    assert (payload, definitive) == ({"commit": {"sha": "s"}}, True)
    assert urlopen.call_count == 2
    assert urlopen.call_args_list[0].args[0].get_header("Authorization") == (
        "Bearer expired-tok"
    )
    # The retry carries no credential at all — not a different one.
    assert urlopen.call_args_list[1].args[0].get_header("Authorization") is None


@pytest.mark.parametrize("code", [401, 403])
def test_github_get_json_credential_rejection_is_never_definitive(
    monkeypatch, code,
):
    """Even when the anonymous fallback also fails, the answer is UNRESOLVED.

    definitive=True means "GitHub answered, and the answer is no about the
    resource". A credential verdict says nothing about the resource, and a
    caller that fails closed on unmeasured (check_deploy_drift) must be able
    to tell the two apart.
    """
    from nousergon_lib.preflight import github_get_json
    monkeypatch.setenv("GITHUB_TOKEN", "expired-tok")
    with mock.patch(
        "urllib.request.urlopen", side_effect=[_http_error(code)] * 8,
    ):
        payload, definitive = github_get_json(
            "https://api.github.com/x", sleep=lambda _s: None,
            allow_ambient_auth=True,
        )
    assert payload is None
    assert definitive is False


@pytest.mark.parametrize("code", [401, 403])
def test_github_get_json_unauthenticated_credential_error_terminates(
    monkeypatch, code,
):
    """With no token to strip there is no extra budget — the attempt count
    is the normal one, so a persistently rate-limited anonymous caller can
    never spin."""
    from nousergon_lib.preflight import github_get_json
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with mock.patch(
        "urllib.request.urlopen", side_effect=[_http_error(code)] * 3,
    ) as urlopen:
        payload, definitive = github_get_json(
            "https://api.github.com/x", sleep=lambda _s: None,
        )
    assert (payload, definitive) == (None, False)
    assert urlopen.call_count == 3


def test_github_get_json_stats_records_the_rejected_credential(monkeypatch):
    """The token is still broken even though the call now succeeds. A caller
    rendering a verdict to an operator must be able to SAY so — otherwise the
    fix converts a loud halt into a silent dependence on the fallback."""
    from nousergon_lib.preflight import github_get_json
    monkeypatch.setenv("GITHUB_TOKEN", "expired-tok")
    stats: dict = {}
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=[_http_error(401), _fake_json_response({"ok": True})],
    ):
        github_get_json(
            "https://api.github.com/x", sleep=lambda _s: None, stats=stats,
            allow_ambient_auth=True,
        )
    assert stats["github_credential_rejected"] is True
    assert stats["github_credential_status"] == 401


def test_github_get_json_stats_untouched_on_a_clean_authenticated_call(
    monkeypatch,
):
    from nousergon_lib.preflight import github_get_json
    monkeypatch.setenv("GITHUB_TOKEN", "good-tok")
    stats: dict = {}
    with mock.patch(
        "urllib.request.urlopen", return_value=_fake_json_response({"ok": True}),
    ):
        github_get_json("https://api.github.com/x", stats=stats)
    assert stats == {}


def test_fetch_origin_main_sha_survives_an_expired_token(monkeypatch):
    """End-to-end shape of the 2026-08-21 halt, at the function the deploy-
    drift probe actually calls: an expired token must not turn a resolvable
    upstream SHA into None."""
    from nousergon_lib.preflight import _fetch_origin_main_sha
    monkeypatch.setenv("GITHUB_TOKEN", "expired-tok")
    stats: dict = {}
    with mock.patch(
        "urllib.request.urlopen",
        side_effect=[
            _http_error(401),
            _fake_json_response({"commit": {"sha": "c" * 40}}),
        ],
    ):
        sha = _fetch_origin_main_sha(
            "nousergon/nousergon-data", stats=stats, allow_ambient_auth=True,
        )
    assert sha == "c" * 40
    assert stats["github_credential_rejected"] is True


# ── alpha-engine-config-I7925: a credential must be OFFERED, not FOUND ───────
# The 2026-08-21 preopen halt happened because a token nobody passed to anything
# was picked up out of the surrounding environment — an environment that had
# held a dead value since 2026-06-03, in a Lambda whose own CI test forbids
# reading it. Eleven Lambdas are in that state and none can be rotated, because
# nothing writes those environments in the first place. Making the pickup
# explicit fixes that at the boundary instead of chasing eleven environments.

def test_ambient_token_is_ignored_by_default(monkeypatch):
    """The whole fix, in one assertion."""
    from nousergon_lib.preflight import github_get_json
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-and-possibly-dead")
    with mock.patch(
        "urllib.request.urlopen", return_value=_fake_json_response({"ok": True}),
    ) as urlopen:
        payload, definitive = github_get_json("https://api.github.com/x")
    assert (payload, definitive) == ({"ok": True}, True)
    assert urlopen.call_args.args[0].get_header("Authorization") is None


def test_ambient_gh_token_is_also_ignored_by_default(monkeypatch):
    """GH_TOKEN is the second name the old helper accepted; both are ambient."""
    from nousergon_lib.preflight import github_get_json
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GH_TOKEN", "ambient-and-possibly-dead")
    with mock.patch(
        "urllib.request.urlopen", return_value=_fake_json_response({"ok": True}),
    ) as urlopen:
        github_get_json("https://api.github.com/x")
    assert urlopen.call_args.args[0].get_header("Authorization") is None


def test_a_dead_ambient_token_cannot_cost_a_single_request(monkeypatch):
    """The 2026-08-21 shape, at the default: a dead ambient token must not even
    produce the rejected FIRST attempt that the fallback then has to repair.
    One request, no credential, right answer."""
    from nousergon_lib.preflight import _fetch_origin_main_sha
    monkeypatch.setenv("GITHUB_TOKEN", "expired-tok")
    with mock.patch(
        "urllib.request.urlopen",
        return_value=_fake_json_response({"commit": {"sha": "c" * 40}}),
    ) as urlopen:
        sha = _fetch_origin_main_sha("nousergon/nousergon-data")
    assert sha == "c" * 40
    assert urlopen.call_count == 1
    assert urlopen.call_args.args[0].get_header("Authorization") is None


def test_is_ancestor_ignores_an_ambient_token_by_default(monkeypatch):
    """The other GitHub call on a halting path — code-freshness ancestry —
    must not pick one up either."""
    from nousergon_lib.preflight import _is_ancestor
    monkeypatch.setenv("GITHUB_TOKEN", "expired-tok")
    with mock.patch(
        "urllib.request.urlopen",
        return_value=_fake_json_response({"status": "ahead"}),
    ) as urlopen:
        assert _is_ancestor(
            "nousergon/crucible-predictor", base="a" * 40, head="b" * 40,
            sleep=lambda _s: None,
        ) is True
    assert urlopen.call_args.args[0].get_header("Authorization") is None


def test_opting_in_still_works_for_a_caller_that_needs_the_ceiling(monkeypatch):
    """Opt-in is a real capability, not a vestige: a CI job that needs the
    5000 req/hr ceiling still gets it."""
    from nousergon_lib.preflight import github_get_json
    monkeypatch.setenv("GITHUB_TOKEN", "ci-tok")
    with mock.patch(
        "urllib.request.urlopen", return_value=_fake_json_response({"ok": True}),
    ) as urlopen:
        github_get_json("https://api.github.com/x", allow_ambient_auth=True)
    assert urlopen.call_args.args[0].get_header("Authorization") == "Bearer ci-tok"


def test_auth_headers_are_empty_without_opt_in_even_with_a_token(monkeypatch):
    from nousergon_lib.preflight import _github_auth_headers
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    assert _github_auth_headers() == {}
    assert _github_auth_headers(allow_ambient=True) == {"Authorization": "Bearer tok"}
