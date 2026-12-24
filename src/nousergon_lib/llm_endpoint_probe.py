#!/usr/bin/env python3
"""llm_endpoint_probe — one `max_tokens=1` completion, one bounded verdict.

Probe endpoint liveness with a single completion and a shared verdict vocabulary
so callers do not maintain drifting marker lists. This does not test declared
capabilities such as structured outputs, tool choice, web search or streaming.

Calls may target an authenticated TLS edge or a loopback proxy. Classification
keeps funding, credentials, proxy refusals and route defects distinct because
they require different fixes. HTML bodies classify as `wrong_path`, not a
generic `error`; both are failures for callers accepting only `servable` and
`cooled_down`.

CONTRACT PRESERVED VERBATIM (do not weaken any of these in this module)
---------------------------------------------------------------------
* One `max_tokens=1` completion per call — `request()` never sends more.
* No credential is injected by this module. A caller that wants an
  authenticated call passes its own `Authorization` header; a caller that
  wants the egress proxy to inject its own resolved upstream key (loopback,
  no inbound `Authorization`/`x-api-key`) passes none.
* `429` classifies `cooled_down`, never a failure verdict on its own —
  callers decide whether `cooled_down` counts as OK for their use.
* `unfunded` and `unauthorized` are never folded into each other or into
  `error` — different fix, different owner.
* The verdict vocabulary is CLOSED (`VERDICTS`) — a bounded CloudWatch
  metric dimension. `classify()` cannot
  return anything outside it.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import TypedDict

_ALLOWED_SCHEMES = ("http", "https")


class ProbeResult(TypedDict):
    http_status: int
    body: str
    verdict: str


def _validate_url(url: str) -> str:
    """Refuse a `file:`/custom scheme before it reaches `urlopen` (S310)."""
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(
            f"refusing to open {url!r}: scheme {scheme!r} is not one of {_ALLOWED_SCHEMES}"
        )
    return url


# ── wire contract ──────────────────────────────────────────────────────────

#: The request path each wire posts to, when the caller does not override it
#: with an explicit ``path=``. The wire IS the path — one upstream host can
#: serve both wires under different prefixes, so the endpoint alone never
#: says which wire is being spoken.
#:
#: Each path is RELATIVE TO THE ENDPOINT AS ITS OWN SDK READS IT, because the
#: registry's ``endpoints.<wire>`` value is handed to that SDK as ``base_url``
#: and a probe that joins differently exercises a URL no consumer requests.
#: The Anthropic SDK's base excludes the version and appends
#: ``/v1/messages``; the OpenAI SDK's base INCLUDES it and appends
#: ``/chat/completions``; adding another version prefix can cause a 404
#: behind a proxy that prepends the upstream prefix, even when real SDK
#: requests succeed.
WIRE_PATHS: dict[str, str] = {
    "anthropic": "/v1/messages",
    "openai": "/chat/completions",
}

#: Header the Anthropic Messages wire requires; the proxy forwards it
#: untouched. Absent it, an anthropic-wire endpoint 400s and the verdict
#: would say "the leg is broken" about a missing header rather than the
#: leg itself.
ANTHROPIC_VERSION_HEADER = "2023-06-01"


def request(
    base_url: str,
    *,
    wire: str,
    model: str,
    path: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float,
) -> tuple[int, str]:
    """One `max_tokens=1` completion at ``base_url``. Returns ``(status, body)``.

    Never raises on an HTTP error or a transport failure — the status (and,
    for a transport failure, a synthetic ``0``) IS the measurement, read by
    :func:`classify`. ``status == 0`` carries
    ``"{ExceptionName}: {message}"`` as the body so a timeout and a refused
    connection are told apart by :func:`classify`, not by an exception type
    escaping here.

    ``path`` defaults to ``WIRE_PATHS[wire]``; pass it explicitly for a
    caller (e.g. an authenticated router-edge probe) whose path is not the
    wire's own prefix. ``headers`` are merged over the wire's own required
    headers (``anthropic-version`` for ``wire="anthropic"``) — a caller may
    not use this to unset ``Content-Type`` or the version header.
    """
    if path is None:
        if wire not in WIRE_PATHS:
            raise ValueError(
                f"unknown wire {wire!r} has no declared path — pass path= "
                f"explicitly or add it to WIRE_PATHS"
            )
        path = WIRE_PATHS[wire]

    body = {
        "model": model,
        "max_tokens": 1,
        "messages": [{"role": "user", "content": "ok"}],
    }
    hdrs: dict[str, str] = {"Content-Type": "application/json"}
    if wire == "anthropic":
        hdrs["anthropic-version"] = ANTHROPIC_VERSION_HEADER
    if headers:
        hdrs.update(headers)

    req = urllib.request.Request(  # noqa: S310 -- scheme validated by _validate_url
        _validate_url(base_url.rstrip("/") + path),
        data=json.dumps(body).encode(),
        headers=hdrs,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 -- see above
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return 0, f"{type(exc).__name__}: {exc}"


# ── verdict vocabulary ───────────────────────────────────────────────────────

#: The closed set `classify()` may return. A bounded CloudWatch metric
#: dimension — adding a verdict is a deliberate
#: edit here, never an implicit new string at a call site.
VERDICTS: tuple[str, ...] = (
    "servable",
    "timeout",
    "unreachable",
    "dlp_blocked",
    "unfunded",
    "unauthorized",
    "route_unconfigured",
    "cooled_down",
    "wrong_path",
    "not_served",
    "error",
)

#: Substrings that turn a refusal into an UNFUNDED verdict, matched
#: case-insensitively against the response body. These are provider
#: refusal phrases. Extending this list is how a new provider's exhaustion
#: language is taught. An unmatched refusal falls through to
#: `unauthorized`/`error` rather than being guessed at: calling a credential
#: problem "unfunded" sends someone to a billing page over a rotated key.
UNFUNDED_MARKERS: tuple[str, ...] = (
    "credit balance is too low",       # anthropic
    "insufficient balance",            # deepseek
    "insufficient_quota",
    "quota",
    "used all available credits",      # xai
    "out of credits",
    "quota exceeded",
    "payment required",
    "billing",
)

#: The egress proxy's OWN refusal when a row names an upstream absent from
#: the host's `--routes` table. Matched on the proxy's message rather than a
#: status alone because 400 is also what a malformed request returns, and
#: the two need different people. The literal is the proxy's, not a
#: provider's, so it is stable across every provider behind it.
ROUTE_UNCONFIGURED_MARKER = "unknown upstream host"

#: The proxy's DLP refusal. A BLOCK is not a broken leg — it is the control
#: working on a body the caller sent, and it must never be graded as a
#: provider/endpoint failure. Direct TLS-edge calls bypass the loopback
#: proxy and its DLP checks.
DLP_BLOCK_MARKERS: tuple[str, ...] = ("dlp", "secret detected", "blocked by", "gitleaks")

#: A body that is an HTML DOCUMENT rather than an API error. Provider APIs
#: answer JSON; HTML means the request left the API surface for a web edge,
#: which is a route-PREFIX defect rather than a missing model. Matched on
#: shape, with no provider name in it.
_HTML_PREFIXES = ("<!doctype", "<html", "<?xml", "<head", "<body")


def _is_html(body: str) -> bool:
    """Does this body open as an HTML document?

    Substring over the head rather than `startswith`, because a gateway can
    prepend a status line, a BOM or blank lines and the body is still HTML.
    The window is bounded so a JSON error that merely QUOTES a tag deep in a
    provider message cannot be mistaken for a page.
    """
    head = body.lstrip()[:200].lower()
    return any(prefix in head for prefix in _HTML_PREFIXES)


def classify(status: int, body: str) -> str:
    """One verdict per response, always a member of :data:`VERDICTS`.

    Classification order distinguishes failures needing different fixes:

    * `dlp_blocked` first among refusals, because it is the only 4xx
      produced by THIS fleet's own control rather than by the provider, and
      calling it `error` (or `unauthorized`) would send a reader to a
      provider's status page for something that never left the box;
    * money before credentials, because an exhausted account answers
      401/403 at several providers and calling that `unauthorized` sends
      someone to rotate a working key;
    * the proxy's own refusal (`route_unconfigured`) before the generic 400
      bucket, because it is the only verdict here that no provider can fix;
    * `unauthorized` before the HTML test, because a 401 challenge page is
      an HTML body and it is still a credential problem — the path was
      right enough to be refused by the API;
    * `wrong_path` (HTML body) before `not_served` (404), because a 404
      that is HTML is a route-prefix defect, not a missing model;
    * `not_served` (404) last among the classified verdicts, because it is
      the answer when nothing above applies: the listener is there, the
      path is not.
    """
    lowered = body.lower()
    if status == 200:
        return "servable"
    if status == 0:
        # `request()` returns status 0 with `"{ExceptionName}: {message}"`
        # for every transport failure. A timeout is a listener that took
        # the connection and did not answer; a refusal is one that is not
        # there. Same red, different next step.
        if "timeout" in lowered or "timed out" in lowered:
            return "timeout"
        return "unreachable"
    if any(marker in lowered for marker in DLP_BLOCK_MARKERS):
        return "dlp_blocked"
    if status == 402 or any(marker in lowered for marker in UNFUNDED_MARKERS):
        return "unfunded"
    if status in (401, 403):
        return "unauthorized"
    if ROUTE_UNCONFIGURED_MARKER in lowered:
        return "route_unconfigured"
    if status == 429:
        return "cooled_down"
    if _is_html(body):
        return "wrong_path"
    if status == 404:
        return "not_served"
    return "error"


def probe(
    base_url: str,
    *,
    wire: str,
    model: str,
    path: str | None = None,
    headers: dict[str, str] | None = None,
    timeout: float,
) -> ProbeResult:
    """Convenience wrapper: one `request()` + `classify()`, as a result dict.

    Callers needing their own envelope can use `request` and `classify`
    separately; this wrapper supplies only status, body and verdict.
    """
    status, body = request(
        base_url, wire=wire, model=model, path=path, headers=headers, timeout=timeout
    )
    return {"http_status": status, "body": body, "verdict": classify(status, body)}
