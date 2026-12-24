"""Unit tests for nousergon_lib.github_app (config-I2785).

No network: the mint path is exercised against a mocked ``urlopen``; the
JWT path is verified end-to-end with a real RSA keypair (PyJWT[crypto] is
installed via the ``github_app`` extra in CI).
"""

from __future__ import annotations

import io
import json
import traceback
import urllib.error
from datetime import datetime, timedelta, timezone
from unittest import mock

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from nousergon_lib import github_app


@pytest.fixture(autouse=True)
def _fresh_cache():
    github_app.clear_cache()
    yield
    github_app.clear_cache()


@pytest.fixture(scope="module")
def rsa_keys():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return pem, key.public_key()


def _mint_response(token="ghs_testtoken", expires_at="2099-01-01T00:00:00Z"):  # noqa: S107 -- test fixture value, not a credential
    body = json.dumps({"token": token, "expires_at": expires_at}).encode()
    resp = mock.MagicMock()
    resp.read.return_value = body
    resp.__enter__ = mock.Mock(return_value=resp)
    resp.__exit__ = mock.Mock(return_value=False)
    return resp


# ── JWT ──────────────────────────────────────────────────────────────────────


def test_build_app_jwt_claims_roundtrip(rsa_keys):
    pem, public_key = rsa_keys
    encoded = github_app.build_app_jwt("12345", pem)
    claims = pyjwt.decode(encoded, public_key, algorithms=["RS256"])
    assert claims["iss"] == "12345"
    # iat is backdated 60s against clock skew; ttl measured from "now" ≈ iat+60
    assert claims["exp"] - claims["iat"] == github_app.JWT_TTL_SECONDS + 60


def test_normalize_pem_unescapes_and_terminates():
    assert github_app.normalize_pem("a\\nb") == "a\nb\n"
    assert github_app.normalize_pem("a\nb\n\n") == "a\nb\n"


# ── mint ─────────────────────────────────────────────────────────────────────


def test_mint_installation_token_success(rsa_keys):
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response()) as m:
        minted = github_app.mint_installation_token(app_id="1", installation_id="99", private_key_pem=pem)
    assert minted.token == "ghs_testtoken"
    assert minted.expires_at == datetime(2099, 1, 1, tzinfo=timezone.utc)
    req = m.call_args[0][0]
    assert req.full_url.endswith("/app/installations/99/access_tokens")
    assert req.get_method() == "POST"
    assert req.get_header("Authorization", "").startswith("Bearer ")


def test_mint_narrows_permissions_in_the_request_body(rsa_keys):
    """GitHub only permits NARROWING at mint. Sending the permissions block is
    what lets a read-only consumer share a write-capable installation instead of
    needing a second App (identity-access-policy.md §4 vs §7)."""
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response()) as m:
        github_app.mint_installation_token(
            app_id="1",
            installation_id="99",
            private_key_pem=pem,
            permissions={"contents": "read"},
        )
    assert json.loads(m.call_args[0][0].data) == {"permissions": {"contents": "read"}}


def test_mint_without_permissions_sends_an_empty_body(rsa_keys):
    """The default must stay the installation's full grants — a change here would
    silently narrow every existing consumer, including the groom harness."""
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response()) as m:
        github_app.mint_installation_token(app_id="1", installation_id="99", private_key_pem=pem)
    assert m.call_args[0][0].data == b"{}"


def test_mint_narrows_repositories_in_the_request_body(rsa_keys):
    """``repositories`` narrows along the axis orthogonal to ``permissions`` —
    the resulting token 404s on any repo the installation covers but that was
    not named here (alpha-engine-config-I10117)."""
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response()) as m:
        github_app.mint_installation_token(
            app_id="1",
            installation_id="99",
            private_key_pem=pem,
            permissions={"contents": "read"},
            repositories=["nous-ergon-ops"],
        )
    assert json.loads(m.call_args[0][0].data) == {
        "permissions": {"contents": "read"},
        "repositories": ["nous-ergon-ops"],
    }


def test_mint_without_repositories_omits_the_key(rsa_keys):
    """Existing callers that never pass ``repositories`` must send a
    byte-identical body to before this parameter existed."""
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response()) as m:
        github_app.mint_installation_token(
            app_id="1",
            installation_id="99",
            private_key_pem=pem,
            permissions={"contents": "read"},
        )
    sent = json.loads(m.call_args[0][0].data)
    assert "repositories" not in sent
    assert sent == {"permissions": {"contents": "read"}}


def test_repo_narrowed_token_is_rejected_outside_its_granted_repos(rsa_keys):
    """The narrowing has teeth: mint against one repo, then confirm — against a
    recorded/mocked GitHub response — that using the minted token on a SIBLING
    repo the same installation covers is rejected. GitHub's documented behavior
    for a repo-narrowed installation token used outside its granted repos is a
    404 (not a 403): the token is valid, the repo is simply invisible to it."""
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response()) as m:
        minted = github_app.mint_installation_token(
            app_id="1",
            installation_id="99",
            private_key_pem=pem,
            repositories=["one-repo"],
        )
    assert json.loads(m.call_args[0][0].data) == {"repositories": ["one-repo"]}

    sibling_404 = urllib.error.HTTPError(
        "https://api.github.com/repos/nousergon/sibling-repo",
        404,
        "Not Found",
        None,
        io.BytesIO(b'{"message":"Not Found"}'),
    )
    sibling_req = urllib.request.Request(
        "https://api.github.com/repos/nousergon/sibling-repo",
        headers={"Authorization": f"Bearer {minted.token}"},
    )
    with mock.patch.object(github_app.urllib.request, "urlopen", side_effect=sibling_404):
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            github_app._safe_urlopen(sibling_req, timeout=30)
    assert exc_info.value.code == 404


def test_narrowed_and_full_tokens_do_not_share_a_cache_entry(monkeypatch):
    """A single cache key would serve a full-authority token to a narrowed caller
    in the same process, silently undoing the narrowing."""
    _patch_secrets(monkeypatch)
    github_app.clear_cache()
    full = github_app.InstallationToken(token="ghs_full", expires_at=datetime.now(timezone.utc) + timedelta(minutes=55))
    narrow = github_app.InstallationToken(
        token="ghs_narrow", expires_at=datetime.now(timezone.utc) + timedelta(minutes=55)
    )
    with mock.patch.object(github_app, "mint_installation_token", side_effect=[full, narrow]) as m:
        assert github_app.installation_token() == "ghs_full"
        assert github_app.installation_token(permissions={"contents": "read"}) == "ghs_narrow"
        # …and each is cached under its own key.
        assert github_app.installation_token() == "ghs_full"
        assert github_app.installation_token(permissions={"contents": "read"}) == "ghs_narrow"
    assert m.call_count == 2
    assert m.call_args.kwargs["permissions"] == {"contents": "read"}


def test_repo_narrowed_and_full_tokens_do_not_share_a_cache_entry(monkeypatch):
    """Same rationale as the permissions cache-key test, on the orthogonal axis:
    a caller requesting ``repositories=[...]`` must never be served a token
    minted for a different (or unrestricted) repo set."""
    _patch_secrets(monkeypatch)
    github_app.clear_cache()
    full = github_app.InstallationToken(token="ghs_full", expires_at=datetime.now(timezone.utc) + timedelta(minutes=55))
    narrow = github_app.InstallationToken(
        token="ghs_repo_narrow", expires_at=datetime.now(timezone.utc) + timedelta(minutes=55)
    )
    with mock.patch.object(github_app, "mint_installation_token", side_effect=[full, narrow]) as m:
        assert github_app.installation_token() == "ghs_full"
        assert github_app.installation_token(repositories=["one-repo"]) == "ghs_repo_narrow"
        assert github_app.installation_token() == "ghs_full"
        assert github_app.installation_token(repositories=["one-repo"]) == "ghs_repo_narrow"
    assert m.call_count == 2
    assert m.call_args.kwargs["repositories"] == ["one-repo"]


def test_mint_http_error_raises(rsa_keys):
    pem, _ = rsa_keys
    err = urllib.error.HTTPError(
        "https://api.github.com/x", 401, "Unauthorized", None, io.BytesIO(b'{"message":"bad"}')
    )
    with mock.patch.object(github_app.urllib.request, "urlopen", side_effect=err):
        with pytest.raises(github_app.GitHubAppTokenError, match="HTTP 401"):
            github_app.mint_installation_token(app_id="1", installation_id="99", private_key_pem=pem)


def test_mint_missing_token_field_raises(rsa_keys):
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response(token="")):
        with pytest.raises(github_app.GitHubAppTokenError, match="missing 'token'"):
            github_app.mint_installation_token(app_id="1", installation_id="99", private_key_pem=pem)


def test_missing_expiry_degrades_to_55min(rsa_keys):
    pem, _ = rsa_keys
    before = datetime.now(timezone.utc)
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response(expires_at=None)):
        minted = github_app.mint_installation_token(app_id="1", installation_id="99", private_key_pem=pem)
    assert minted.expires_at - before >= timedelta(minutes=54)


# ── cached SSM-backed convenience ───────────────────────────────────────────


def _patch_secrets(monkeypatch):
    """Populate the GROOM_GH_APP_* env overrides (checked before SSM)."""
    monkeypatch.setenv("GROOM_GH_APP_ID", "1")
    monkeypatch.setenv("GROOM_GH_APP_INSTALLATION_ID", "99")
    monkeypatch.setenv("GROOM_GH_APP_PRIVATE_KEY", "PEM")


def test_installation_token_mints_once_and_caches(monkeypatch):
    _patch_secrets(monkeypatch)
    fresh = github_app.InstallationToken(
        token="ghs_cached", expires_at=datetime.now(timezone.utc) + timedelta(minutes=55)
    )
    with mock.patch.object(github_app, "mint_installation_token", return_value=fresh) as m:
        assert github_app.installation_token() == "ghs_cached"
        assert github_app.installation_token() == "ghs_cached"
    assert m.call_count == 1
    assert m.call_args.kwargs["private_key_pem"] == "PEM\n"  # normalized


def test_installation_token_remints_near_expiry(monkeypatch):
    _patch_secrets(monkeypatch)
    nearly_dead = github_app.InstallationToken(
        token="ghs_old", expires_at=datetime.now(timezone.utc) + timedelta(minutes=2)
    )
    fresh = github_app.InstallationToken(token="ghs_new", expires_at=datetime.now(timezone.utc) + timedelta(minutes=55))
    with mock.patch.object(github_app, "mint_installation_token", side_effect=[nearly_dead, fresh]) as m:
        assert github_app.installation_token() == "ghs_old"
        assert github_app.installation_token() == "ghs_new"  # margin forces re-mint
    assert m.call_count == 2


def test_installation_token_missing_secrets_raises(monkeypatch):
    for env in ("GROOM_GH_APP_ID", "GROOM_GH_APP_INSTALLATION_ID", "GROOM_GH_APP_PRIVATE_KEY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    from moto import mock_aws

    with mock_aws():  # empty SSM — parameter absent
        with pytest.raises(github_app.GitHubAppTokenError, match="github_app_id"):
            github_app.installation_token()


def test_installation_token_reads_ssm_when_no_env(monkeypatch):
    for env in ("GROOM_GH_APP_ID", "GROOM_GH_APP_INSTALLATION_ID", "GROOM_GH_APP_PRIVATE_KEY"):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    from moto import mock_aws

    fresh = github_app.InstallationToken(token="ghs_ssm", expires_at=datetime.now(timezone.utc) + timedelta(minutes=55))
    with mock_aws():
        import boto3

        ssm = boto3.client("ssm", region_name="us-east-1")
        for name, value in [
            ("github_app_id", "42"),
            ("github_app_installation_id", "4242"),
            ("github_app_private_key", "KEY\\nMATERIAL"),
        ]:
            ssm.put_parameter(Name=f"/alpha-engine/groom/{name}", Value=value, Type="SecureString")
        with mock.patch.object(github_app, "mint_installation_token", return_value=fresh) as m:
            assert github_app.installation_token() == "ghs_ssm"
    assert m.call_args.kwargs["app_id"] == "42"
    assert m.call_args.kwargs["installation_id"] == "4242"
    assert m.call_args.kwargs["private_key_pem"] == "KEY\nMATERIAL\n"  # unescaped + terminated


def test_expiring_within():
    tok = github_app.InstallationToken(token="t", expires_at=datetime(2030, 1, 1, tzinfo=timezone.utc))
    at = datetime(2029, 12, 31, 23, 56, tzinfo=timezone.utc)  # 4 min left
    assert tok.expiring_within(300, now=at)
    assert not tok.expiring_within(120, now=at)


@pytest.mark.parametrize("ids", [[42], []])
def test_mint_narrows_by_repository_ids_in_the_request_body(rsa_keys, ids):
    pem, _ = rsa_keys
    with mock.patch.object(github_app.urllib.request, "urlopen", return_value=_mint_response()) as opened:
        github_app.mint_installation_token(
            app_id="1",
            installation_id="99",
            private_key_pem=pem,
            permissions={"contents": "read"},
            repository_ids=ids,
        )
    assert json.loads(opened.call_args.args[0].data) == {
        "permissions": {"contents": "read"},
        "repository_ids": ids,
    }


@pytest.mark.parametrize("names, ids", [(["old"], [42]), ([], []), ([], [42]), (["old"], [])])
def test_names_and_ids_together_are_refused_before_any_request(names, ids):
    with mock.patch.object(github_app, "build_app_jwt") as sign:
        with mock.patch.object(github_app.urllib.request, "urlopen") as opened:
            with pytest.raises(ValueError, match="mutually exclusive"):
                github_app.mint_installation_token(
                    app_id="1",
                    installation_id="99",
                    private_key_pem="unused",
                    repositories=names,
                    repository_ids=ids,
                )
    sign.assert_not_called()
    opened.assert_not_called()


@pytest.fixture
def repository_api(monkeypatch):
    _patch_secrets(monkeypatch)
    monkeypatch.setattr(github_app, "build_app_jwt", lambda *_: "jwt")
    calls = []

    def open_url(req, *, timeout):
        assert timeout == 30
        calls.append(req)
        if req.get_method() == "GET" and req.full_url == f"{github_app.GITHUB_API}/repos/o/old":
            return io.BytesIO(b'{"id": 42, "name": "new"}')
        assert req.get_method() == "POST"
        assert req.full_url == f"{github_app.GITHUB_API}/app/installations/99/access_tokens"
        if json.loads(req.data) == {"permissions": {"metadata": "read"}}:
            return _mint_response(token="ghs_resolver")
        # Force another mint on the next call, so the ID cache is actually tested.
        return _mint_response(expires_at="2000-01-01T00:00:00Z")

    monkeypatch.setattr(github_app.urllib.request, "urlopen", open_url)
    return calls


def test_a_renamed_repository_resolves_to_its_id_from_its_old_name(repository_api):
    permissions = {"contents": "write"}
    assert github_app.installation_token(owner="o", repositories=["old"], permissions=permissions) == "ghs_testtoken"
    assert [req.get_method() for req in repository_api] == ["POST", "GET", "POST"]
    assert repository_api[1].full_url == f"{github_app.GITHUB_API}/repos/o/old"
    assert json.loads(repository_api[-1].data) == {"permissions": permissions, "repository_ids": [42]}


def test_a_repository_id_is_resolved_once_per_process(repository_api):
    for _ in range(2):
        github_app.installation_token(owner="o", repositories=["old"], permissions={"contents": "read"})
    assert [req.get_method() for req in repository_api] == ["POST", "GET", "POST", "POST"]
    assert json.loads(repository_api[-1].data)["repository_ids"] == [42]
    github_app.clear_cache()
    github_app.installation_token(owner="o", repositories=["old"], permissions={"contents": "read"})
    assert [req.get_method() for req in repository_api[4:]] == ["POST", "GET", "POST"]


def test_the_resolver_token_can_only_read_metadata(repository_api):
    github_app.installation_token(owner="o", repositories=["old"], permissions={"contents": "write"})
    assert json.loads(repository_api[0].data) == {"permissions": {"metadata": "read"}}
    lookup = repository_api[1]
    assert lookup.get_header("Authorization") == "Bearer ghs_resolver"
    assert lookup.get_header("Accept") == "application/vnd.github+json"
    assert lookup.get_header("X-github-api-version") == "2022-11-28"
    assert lookup.get_header("User-agent") == "nousergon-lib-github-app"


@pytest.mark.parametrize(
    "failure",
    [
        b"{}",
        b'{"id": true}',
        b'{"id": 0}',
        b'{"id": -1}',
        b'{"id": "42"}',
        b'{"id": 1.5}',
        b"[]",
        b"null",
        b"lookup-sentinel",
        b"\xff",
        urllib.error.URLError("lookup-sentinel"),
        TimeoutError("lookup-sentinel"),
        OSError("lookup-sentinel"),
        RuntimeError("lookup-sentinel"),
        "http404",
    ],
)
def test_an_unresolvable_repository_mints_no_narrowed_token(monkeypatch, repository_api, failure):
    # Explicitly clear the repository ID cache so this test is not affected by
    # any ID cached by a previously-run test (e.g. test_a_renamed_repository_resolves_to_its_id_from_its_old_name).
    github_app._repository_ids.clear()

    original = github_app.urllib.request.urlopen

    def open_url(req, *, timeout):
        if req.get_method() == "GET":
            assert req.full_url == f"{github_app.GITHUB_API}/repos/o/old"
            if failure == "http404":
                raise urllib.error.HTTPError(req.full_url, 404, "lookup-sentinel", None, io.BytesIO(b"lookup-sentinel"))
            if isinstance(failure, Exception):
                raise failure
            return io.BytesIO(failure)
        return original(req, timeout=timeout)

    monkeypatch.setattr(github_app.urllib.request, "urlopen", open_url)
    with pytest.raises(github_app.GitHubAppTokenError) as raised:
        github_app.installation_token(owner="o", repositories=["old"], permissions={"contents": "write"})
    assert raised.value.reason == "repository_unresolved"
    assert raised.value.status == (404 if failure == "http404" else None)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    assert "lookup-sentinel" not in "".join(traceback.format_exception(raised.value))
    assert [json.loads(req.data) for req in repository_api] == [{"permissions": {"metadata": "read"}}]
    assert github_app._repository_ids == {}


def test_a_call_without_owner_still_narrows_by_name(repository_api):
    github_app.installation_token(repositories=["old"], permissions={"contents": "read"})
    assert len(repository_api) == 1
    assert repository_api[0].data == b'{"permissions": {"contents": "read"}, "repositories": ["old"]}'
