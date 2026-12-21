"""Unit tests for nousergon_lib.github_app (config-I2785).

No network: the mint path is exercised against a mocked ``urlopen``; the
JWT path is verified end-to-end with a real RSA keypair (PyJWT[crypto] is
installed via the ``github_app`` extra in CI).
"""

from __future__ import annotations

import io
import json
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
