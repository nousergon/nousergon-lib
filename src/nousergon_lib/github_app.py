"""GitHub App installation-token minting — the fleet's bot write identity.

Consolidation point (config-I2785, lifted on second adoption from
``alpha-engine-config/scripts/github_app_token.py``): the console Decision
Queue loader and the scheduled-groom dispatcher both authenticate GitHub
REST calls as the org's GitHub App (``ne-groomer[bot]``) instead of an
operator PAT. The 2026-07-16 GitHub partial outage (config-I2784) 503'd
every user-token REST call for ~an hour while App installation tokens rode
through untouched — the App identity is the resilient default; operator
PATs are the fallback, decided by each consumer.

Requires the ``[github_app]`` extra (``PyJWT[crypto]``)::

    from nousergon_lib.github_app import installation_token

    token = installation_token()  # SSM /alpha-engine/groom/github_app_*

Installation tokens live one hour; :func:`installation_token` caches the
minted token in-process and re-mints once it is within
:data:`REFRESH_MARGIN_SECONDS` of expiry. Callers should re-call per
request burst rather than store the string long-term.
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Annotated, ClassVar, Literal, NoReturn, Protocol, TextIO, TypedDict, cast

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, ValidationError

GITHUB_API = "https://api.github.com"
JWT_TTL_SECONDS = 9 * 60  # GitHub caps App JWTs at 10 minutes
REFRESH_MARGIN_SECONDS = 5 * 60  # re-mint when < this remains on a cached token
# Fleet App credentials. Full SSM paths — krepis.secrets.get_secret is NOT
# usable here (it enforces a flat /alpha-engine/<NAME> namespace and rejects
# nested names), so this module reads SSM directly via boto3.
DEFAULT_SSM_PREFIX = "/alpha-engine/groom/"
# Env-var override (checked before SSM) — same contract the groom harness's
# bootstrap already exports for scripts/github_app_token.py.
_ENV_OVERRIDES = {
    "github_app_id": "GROOM_GH_APP_ID",
    "github_app_installation_id": "GROOM_GH_APP_INSTALLATION_ID",
    "github_app_private_key": "GROOM_GH_APP_PRIVATE_KEY",
}
_USER_AGENT = "nousergon-lib-github-app"

# Keyed by (ssm_prefix, requested-permissions, requested-repositories) — NOT by
# prefix alone. A single key would let a full-authority (or repo-unrestricted)
# token minted by one consumer be served to a narrowed one in the same process,
# silently undoing §4's narrowest-grant rule.
_cache: dict[tuple[str, str, str], InstallationToken] = {}
_repository_ids: dict[tuple[str, str, str], int] = {}
_cache_lock = threading.Lock()


def _safe_urlopen(req: urllib.request.Request, *, timeout: float) -> http.client.HTTPResponse:
    """urlopen wrapper that fails loudly on any non-https scheme (S310:
    bandit cannot statically prove the URL's scheme — mirrors
    ``preflight._safe_urlopen``; the only call site builds the URL from the
    https ``GITHUB_API`` default or a caller-supplied ``api`` base, and this
    makes the https guarantee enforced at runtime)."""
    if not req.full_url.startswith("https://"):
        raise GitHubAppTokenError(f"refusing non-https URL: {req.full_url!r}")
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 -- scheme validated above


class CredentialError(Exception):
    """Any App credential failure, typed for one alarm in every mode (worker push, tracker, deploy).

    ``outcome`` and ``reason`` are the sanitized form: fixed codes, safe to log and to page on, the
    same pair the credential helper's event carries. ``str(exc)`` may carry a provider error body,
    so a consumer publishes these two, never the message.
    """

    outcome: ClassVar[Literal["refused", "mint_failed"]]
    status: int | None = None

    @property
    def reason(self) -> str:
        return "mint"


class GitHubAppTokenError(CredentialError, RuntimeError):
    """An installation token could not be minted (fail loud, no fallback here).

    ``reason`` is ``mint`` (the provider was unavailable or refused), ``malformed`` (it answered
    with no usable token), ``repository_unresolved`` (repository lookup failed),
    ``secret_unavailable`` (the App key could not be read) or
    ``unexpected_<ExceptionClass>`` (see :func:`_provider_token`).
    """

    outcome = "mint_failed"

    def __init__(self, message: str, *, status: int | None = None, reason: str = "mint") -> None:
        super().__init__(message)
        self.status = status  # the mint's HTTP status, when GitHub answered
        self._reason: str = reason

    @property
    def reason(self) -> str:
        return self._reason


def normalize_pem(pem: str) -> str:
    """SSM/env-held private keys often arrive with literal ``\\n`` escapes."""
    return pem.replace("\\n", "\n").strip() + "\n"


def build_app_jwt(app_id: str, private_key_pem: str) -> str:
    """RS256 App JWT (the credential that authenticates *as the App*)."""
    try:
        import jwt
    except ImportError as exc:  # pragma: no cover — packaging error, not logic
        raise GitHubAppTokenError(
            # HYPHENATED (alpha-engine-config-I6963): pip <23.3 does not
            # normalise `_` to `-` in a REQUESTED extra and drops it with a
            # WARNING on a SUCCESSFUL exit. This message is the one an
            # operator copies, so the underscored form told them to run the
            # install that reproduces this very error.
            "PyJWT not installed — pip install 'nousergon-lib[github-app]'"
        ) from exc
    now = int(time.time())
    payload = {"iat": now - 60, "exp": now + JWT_TTL_SECONDS, "iss": str(app_id)}
    try:
        return jwt.encode(payload, private_key_pem, algorithm="RS256")
    except Exception as exc:  # corrupt/wrong-format key material in SSM —
        # normalize to the module's error so consumers' PAT fallback engages.
        raise GitHubAppTokenError(f"App JWT signing failed: {exc}") from exc


@dataclass(frozen=True)
class InstallationToken:
    token: str
    expires_at: datetime  # aware UTC

    def expiring_within(self, seconds: float, *, now: datetime | None = None) -> bool:
        now = now or datetime.now(timezone.utc)
        return (self.expires_at - now).total_seconds() <= seconds


def mint_installation_token(
    *,
    app_id: str,
    installation_id: str,
    private_key_pem: str,
    permissions: dict[str, str] | None = None,
    repositories: Sequence[str] | None = None,
    repository_ids: Sequence[int] | None = None,
    api: str = GITHUB_API,
) -> InstallationToken:
    """POST /app/installations/{id}/access_tokens → short-lived ``ghs_`` token.

    ``permissions`` narrows the minted token below what the installation holds —
    e.g. ``{"contents": "read"}`` against an installation carrying
    ``contents: write``. **GitHub only permits narrowing**: asking for more than
    the installation has is rejected by the API, so this cannot widen authority
    by accident or by a typo.

    That property is why it exists. `identity-access-policy.md` §4 requires the
    narrowest grant that works, and §7 forbids a second identity per consumer.
    Without narrowing those two pull opposite ways: a read-only consumer either
    holds a write token it does not need, or a new App is created for it. Mint
    time is where the tension resolves, and it resolves per-request rather than
    by a configuration a later edit could widen.

    ``repositories`` narrows along the orthogonal axis: repo *names* (no owner
    prefix, e.g. ``["nous-ergon-ops"]``) the token may act on, out of every repo
    the installation covers. **A token narrowed this way 404s on any other
    repository the installation has access to** — that is GitHub's documented
    behavior for a repo-narrowed installation token used outside its granted
    repos, not a bug in the caller. Alternatively, ``repository_ids`` accepts
    stable IDs that survive renames. Names and IDs are mutually exclusive.
    Omit both to leave the token scoped to every repo the installation
    covers (unchanged default, matches existing callers byte-for-byte).

    Raises :class:`GitHubAppTokenError` on any transport or contract failure —
    consumers own the decision to fall back to a PAT, this module never does.
    """
    if repositories is not None and repository_ids is not None:
        raise ValueError("repositories and repository_ids are mutually exclusive")
    app_jwt = build_app_jwt(app_id, private_key_pem)
    payload: dict[str, object] = {}
    if permissions:
        payload["permissions"] = permissions
    if repositories:
        payload["repositories"] = list(repositories)
    if repository_ids is not None:
        payload["repository_ids"] = list(repository_ids)
    body = json.dumps(payload).encode() if payload else b"{}"
    url = f"{api}/app/installations/{installation_id}/access_tokens"
    # S310 can't see through the ``api`` parameter indirection (kept for
    # testability); constructing a Request does no I/O — the https scheme is
    # enforced at runtime by _safe_urlopen below, mirroring preflight.py.
    req = urllib.request.Request(  # noqa: S310 -- scheme validated in _safe_urlopen
        url,
        data=body,
        method="POST",
        headers={
            "Authorization": f"Bearer {app_jwt}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": _USER_AGENT,
        },
    )
    try:
        with _safe_urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise GitHubAppTokenError(f"GitHub App token mint failed: HTTP {exc.code}: {detail}", status=exc.code) from exc
    except urllib.error.URLError as exc:
        raise GitHubAppTokenError(f"GitHub App token mint failed: {exc}") from exc
    try:
        parsed = _TokenResponse.model_validate_json(raw)
    except ValidationError:  # bad JSON, not an object, or no usable token; the body is never echoed
        raise GitHubAppTokenError("token-mint response missing 'token' or malformed", reason="malformed") from None
    # A missing expiry degrades to +55 min (safe: an early expiry only causes a premature re-mint).
    expires_at = parsed.expires_at or datetime.now(timezone.utc) + timedelta(minutes=55)
    return InstallationToken(token=parsed.token, expires_at=expires_at)


class _RepositoryResponse(BaseModel):
    """Only a positive JSON integer identifies a repository; booleans are refused."""

    model_config = ConfigDict(strict=True, extra="ignore")

    id: int = Field(gt=0)


def repository_id(owner: str, name: str, *, token: str, api: str = GITHUB_API) -> int:
    """Resolve a name through GitHub's GET redirects to its stable repository ID.

    All lookup failures are sanitized as ``repository_unresolved``.
    """
    try:
        req = urllib.request.Request(  # noqa: S310 -- scheme validated in _safe_urlopen
            f"{api}/repos/{owner}/{name}",
            method="GET",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": _USER_AGENT,
            },
        )
        with _safe_urlopen(req, timeout=30) as resp:
            return _RepositoryResponse.model_validate_json(resp.read()).id
    except Exception as exc:
        status = exc.code if isinstance(exc, urllib.error.HTTPError) else None
        raise GitHubAppTokenError(
            "repository lookup failed", status=status, reason="repository_unresolved"
        ) from None


class _TokenResponse(BaseModel):
    """GitHub's "Create an installation access token" response, the fields this module reads."""

    model_config = ConfigDict(strict=True, extra="ignore")

    token: Annotated[str, StringConstraints(pattern=r"^\S+$")]
    expires_at: AwareDatetime | None = None  # ISO-8601 with a zone; anything else is malformed


class _Parameter(TypedDict):
    Value: str


class _ParameterAnswer(TypedDict):
    Parameter: _Parameter


class _Ssm(Protocol):
    def get_parameter(self, *, Name: str, WithDecryption: bool) -> _ParameterAnswer: ...  # noqa: N803 - boto3's names


def _read_credential(name: str, ssm_prefix: str, region: str | None) -> str:
    """Env override first (local dev / groom harness), then SSM full path."""
    import os

    env_name = _ENV_OVERRIDES.get(name)
    if env_name and os.environ.get(env_name, "").strip():
        return os.environ[env_name].strip()
    try:
        import boto3  # pyright: ignore[reportMissingTypeStubs]  # boto3 ships no stubs
        from botocore.exceptions import (  # pyright: ignore[reportMissingTypeStubs]
            BotoCoreError,
            ClientError,
        )
    except ImportError as exc:  # pragma: no cover — boto3 is a core lib dep
        raise GitHubAppTokenError(f"boto3 unavailable for SSM read: {exc}") from exc
    try:
        ssm = cast("_Ssm", boto3.client("ssm", region_name=region))  # pyright: ignore[reportUnknownMemberType]
        resp = ssm.get_parameter(Name=f"{ssm_prefix}{name}", WithDecryption=True)
        value = resp["Parameter"]["Value"].strip()
    except (BotoCoreError, ClientError) as exc:
        raise GitHubAppTokenError(
            f"App credential unreadable at SSM {ssm_prefix}{name} (and no ${env_name} env override): {exc}",
            reason="secret_unavailable",
        ) from exc
    if not value:
        raise GitHubAppTokenError(f"App credential empty at SSM {ssm_prefix}{name}", reason="secret_unavailable")
    return value


def installation_token(
    *,
    ssm_prefix: str = DEFAULT_SSM_PREFIX,
    region: str | None = None,
    permissions: dict[str, str] | None = None,
    repositories: Sequence[str] | None = None,
    owner: str | None = None,
    api: str = GITHUB_API,
) -> str:
    """Cached installation token from SSM-held App credentials.

    ``permissions`` narrows the token below the installation's own grants (see
    :func:`mint_installation_token`). ``repositories`` narrows it to the named
    repos (no owner prefix) instead of every repo the installation covers —
    **a token narrowed this way 404s on any other repo the installation has
    access to**. Narrowed tokens are cached under a key that includes both the
    requested permissions and the requested repositories. When ``owner`` is
    supplied, names are resolved to stable IDs using a metadata-only token.
    Without ``owner``, the original name-based request is preserved. A caller that
    asked for a repo-narrowed (or permission-narrowed) token can never be
    served a cached token minted for a wider request by a different consumer
    in the same process — which would silently undo the narrowing.

    Reads ``{ssm_prefix}github_app_id`` / ``_installation_id`` /
    ``_private_key`` (env overrides ``GROOM_GH_APP_*`` win — the groom
    harness's existing contract). The lock is held across the mint so
    concurrent callers (Streamlit threads, Lambda warm starts) can't
    stampede the GitHub endpoint.
    """
    cache_key = (
        ssm_prefix,
        json.dumps(permissions, sort_keys=True) if permissions else "",
        json.dumps(sorted(repositories)) if repositories else "",
    )
    with _cache_lock:
        cached = _cache.get(cache_key)
        if cached and not cached.expiring_within(REFRESH_MARGIN_SECONDS):
            return cached.token
        app_id = _read_credential("github_app_id", ssm_prefix, region)
        inst_id = _read_credential("github_app_installation_id", ssm_prefix, region)
        pem = normalize_pem(_read_credential("github_app_private_key", ssm_prefix, region))
        ids: list[int] | None = None
        if owner is not None and repositories:
            missing = [name for name in repositories if (api, owner, name) not in _repository_ids]
            if missing:
                resolver = mint_installation_token(
                    app_id=app_id,
                    installation_id=inst_id,
                    private_key_pem=pem,
                    permissions={"metadata": "read"},
                    api=api,
                )
                for name in missing:
                    key = (api, owner, name)
                    if key not in _repository_ids:
                        _repository_ids[key] = repository_id(owner, name, token=resolver.token, api=api)
            ids = [_repository_ids[(api, owner, name)] for name in repositories]
        minted = mint_installation_token(
            app_id=app_id,
            installation_id=inst_id,
            private_key_pem=pem,
            permissions=permissions,
            repositories=repositories if ids is None else None,
            repository_ids=ids,
            api=api,
        )
        _cache[cache_key] = minted
        return minted.token


def clear_cache() -> None:
    """Drop cached tokens and repository IDs (tests / credential rotation)."""
    with _cache_lock:
        _cache.clear()
        _repository_ids.clear()


# ── Git credential helper ────────────────────────────────────────────────────
#
# One helper for every host that pushes or calls the API as the App
# (`git-credential-github-app`). It implements Git's credential-helper protocol
# (https://git-scm.com/docs/gitcredentials, "Custom helpers") and nothing else:
# no token is cached on disk, so no secret outlives the process that asked.
#
# Every grant is DATA. A mode names its permissions and the repositories it may
# be minted for; the operator's private config declares the modes, this module
# holds none. The config names where the App credentials live (an SSM parameter
# *name* prefix), never their values.

_HELPER = "git-credential-github-app"
_REPO_NAME = r"^[A-Za-z0-9][A-Za-z0-9._-]*$"

#: The repository permissions GitHub documents for a narrowed installation token
#: (REST "Create an installation access token", ``permissions`` object). Tokens here
#: are always narrowed to repositories, so organization and account permissions are
#: refused, as is ``admin`` (only ``read``/``write`` are accepted).
RepositoryPermission = Literal[
    "actions",
    "administration",
    "attestations",
    "checks",
    "codespaces",
    "contents",
    "dependabot_secrets",
    "deployments",
    "discussions",
    "environments",
    "issues",
    "merge_queues",
    "metadata",
    "packages",
    "pages",
    "pull_requests",
    "repository_custom_properties",
    "repository_hooks",
    "repository_projects",
    "secret_scanning_alerts",
    "secrets",
    "security_events",
    "single_file",
    "statuses",
    "vulnerability_alerts",
    "workflows",
]


class CredentialMode(BaseModel):
    """One token shape: exact permissions, for an explicit repository allow-list."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    permissions: dict[RepositoryPermission, Literal["read", "write"]] = Field(min_length=1)
    repositories: list[Annotated[str, StringConstraints(pattern=_REPO_NAME)]] = Field(min_length=1)


class CredentialConfig(BaseModel):
    """The ``github_app`` section of an operator's config file."""

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    owner: Annotated[str, StringConstraints(pattern=_REPO_NAME)]
    ssm_prefix: Annotated[str, StringConstraints(pattern=r"^/[A-Za-z0-9_./-]*/$")]
    region: str | None = None
    modes: dict[Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]*$")], CredentialMode] = Field(min_length=1)

    @classmethod
    def load(cls, path: str) -> CredentialConfig:
        """Read the ``github_app`` mapping of a YAML config file.

        Every failure is a :class:`CredentialRefused` with a stable reason code.
        """
        import yaml
        from pydantic import ValidationError

        from nousergon_lib.yaml_strict import DuplicateKeyError, safe_load_unique

        try:
            with open(path, encoding="utf-8") as handle:
                document = safe_load_unique(handle.read())
        except OSError as exc:
            raise CredentialRefused("config_unreadable") from exc
        except DuplicateKeyError as exc:  # a repeated mode or grant would silently override the first
            raise CredentialRefused("config_duplicate_key") from exc
        except yaml.YAMLError as exc:
            raise CredentialRefused("config_not_yaml") from exc
        if not isinstance(document, dict) or "github_app" not in document:
            raise CredentialRefused("config_no_github_app")
        try:
            return cls.model_validate(document["github_app"])
        except ValidationError as exc:
            raise CredentialRefused("config_invalid") from exc


class CredentialRefused(CredentialError, ValueError):
    """The request is outside the configured grants (fail closed, mint nothing).

    The message is a stable reason code, safe to log and to alarm on.
    """

    outcome = "refused"

    @property
    def reason(self) -> str:
        return str(self)


def mode_token(config: CredentialConfig, mode: str, repo: str) -> str:
    """An installation token narrowed to ``repo`` and exactly ``mode``'s permissions."""
    grant = config.modes.get(mode)
    if grant is None:
        raise CredentialRefused("unknown_mode")
    if repo not in grant.repositories:
        raise CredentialRefused("repo_not_allowed")
    return _provider_token(config, {str(name): str(level) for name, level in grant.permissions.items()}, repo)


def _provider_token(config: CredentialConfig, permissions: dict[str, str], repo: str) -> str:
    """The one caller of the credential provider (SSM key read, JWT signing, HTTP mint, response
    parse): a token, or a :class:`GitHubAppTokenError` with a sanitized pair.

    Total by construction: it catches every ``Exception``, so no provider failure reaches either
    entry point (the helper or :func:`mode_token`) untyped. The reason is chosen by exception class
    only (:func:`_failure_reason`), never by its text, and the new error carries no provider text
    and no cause (``from None``). Signals that are only ``BaseException`` pass through.
    """
    try:
        return installation_token(
            ssm_prefix=config.ssm_prefix,
            region=config.region,
            permissions=permissions,
            repositories=[repo],
            owner=config.owner,
        )
    except Exception as exc:  # noqa: BLE001 -- the total boundary; classified by class below
        status = exc.status if isinstance(exc, CredentialError) else None
        raise GitHubAppTokenError("credential provider failed", status=status, reason=_failure_reason(exc)) from None


def _failure_reason(exc: Exception) -> str:
    """A provider failure's reason code, by exception class only.

    Each provider call classifies its own failure classes where it catches them, into a
    :class:`GitHubAppTokenError` reason: the SSM read's SDK errors (``BotoCoreError``,
    ``ClientError``) as ``secret_unavailable``, the mint's ``HTTPError``/``URLError`` as ``mint``, the
    response model's ``ValidationError`` as ``malformed``, and repository lookup failures as
    ``repository_unresolved``. Anything that escapes them: an ``OSError``
    (a network error or timeout during the read) is ``mint``; any other class is
    ``unexpected_<ExceptionClass>``.
    """
    if isinstance(exc, GitHubAppTokenError):
        return exc.reason
    if isinstance(exc, OSError):
        return "mint"
    return f"unexpected_{type(exc).__name__}"[:64]


def _requested_repo(stdin: TextIO, owner: str) -> str:
    """The repository name a Git ``get`` request names, or a refusal."""
    fields = dict(line.split("=", 1) for line in stdin.read().splitlines() if "=" in line)
    if fields.get("protocol") != "https" or fields.get("host") != "github.com":
        raise CredentialRefused("not_github_https")
    parts = fields.get("path", "").strip("/").removesuffix(".git").split("/")
    if len(parts) != 2 or parts[0] != owner or not parts[1]:
        raise CredentialRefused("path_not_owner_repo")  # also: credential.useHttpPath unset
    return parts[1]


def _log(**fields: object) -> None:
    """The one structured event per request, on stderr. Git forwards it; the token never enters it.

    ``outcome=refused|mint_failed reason=<code>`` is what a host's alarm keys on; an in-process
    caller of :func:`mode_token` reads the same pair from :class:`CredentialError`.
    """
    sys.stderr.write(_HELPER + ": " + " ".join(f"{k}={v}" for k, v in fields.items()) + "\n")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise CredentialRefused("bad_arguments")  # one event path; argparse's text is not logged


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(prog=_HELPER)
    parser.add_argument("--config", required=True, help="YAML file with a top-level github_app mapping")
    parser.add_argument("--mode", required=True, help="a mode declared under github_app.modes")
    parser.add_argument("operation", choices=("get", "store", "erase", "token"))
    parser.add_argument("repo", nargs="?", help="repository name (token operation only)")
    return parser.parse_args(argv)


def git_credential_main(argv: Sequence[str] | None = None, stdin: TextIO | None = None) -> int:
    """``git-credential-github-app --config PATH --mode MODE get|store|erase`` and ``... token REPO``.

    Every request ends in exactly one ``_log`` event, whatever fails.
    """
    op = mode = repo = ""
    try:
        args = _parse_args(argv)
        op, mode, repo = str(args.operation), str(args.mode), str(args.repo or "")
        if op in ("store", "erase"):
            return 0  # nothing is stored, so nothing to store or erase
        config = CredentialConfig.load(str(args.config))
        if op == "token" and not repo:
            raise CredentialRefused("repo_missing")
        if op == "get":
            repo = _requested_repo(stdin or sys.stdin, config.owner)
        token = mode_token(config, mode, repo)
    except CredentialError as exc:  # the typed pair only: a provider error body is never echoed
        status = {} if exc.status is None else {"status": exc.status}
        _log(op=op or "-", mode=mode or "-", repo=repo or "-", outcome=exc.outcome, reason=exc.reason, **status)
        return 1
    sys.stdout.write(token + "\n" if op == "token" else "username=x-access-token\npassword=" + token + "\n")
    _log(op=op, mode=mode, repo=repo, outcome="issued")
    return 0
