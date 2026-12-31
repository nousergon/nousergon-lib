"""Which red lines a change is on, read from what it changes.

A deterministic reading of a diff against five red lines. No model call. Each rule is a fixed pattern
over the patch, the paths or the whole files on both sides:

1. access widening (an IAM/trust statement that allows more, a removed Deny, a new token scope or
   secret reference in a workflow, an IAM grant in a template, a secret that a service's settings name
   where they didn't before);
2. trading risk limits and position sizing;
3. removing or loosening a check, alarm, limit, hold or approval step;
4. deleting production data in a way that cannot be undone;
5. raising a budget or spend limit.

Adding or tightening a guard, rewording prose, registry status rows, regenerated files and comments are
not red lines on their own outside whole-file holds. Where content cannot be graded the classifier
FAILS CLOSED: the change is put on a red line and the finding says why (an unreadable diff, an IAM
document using ``Not*`` keys, or the guard code itself, whose loosening a diff rule cannot tell from
tightening).

Which paths are guard code, the authority card, trading configuration, generated files, decommission
manifests and infrastructure templates is the caller's :class:`~nousergon_lib.redline.policy.RedLinePolicy`.

Known limits (best in class would be a semantic diff per file type; this is not that, and says so): a
loosening hidden in ordinary code logic (an edited ``if`` in a module that is not a check script) is not
detected; that is what CI's tests and an independent review at the exact head are for. Adding a paid
service is not detected unless it adds a budget key.
"""

from __future__ import annotations

import ast
import fnmatch
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal, Protocol, cast

import yaml

from nousergon_lib.redline.policy import RedLinePolicy
from nousergon_lib.redline.secret_refs import is_settings, new_secrets

RED_LINES = {
    1: "access widening",
    2: "trading risk or position sizing",
    3: "removing or loosening a check, alarm, limit, hold or approval step",
    4: "an irreversible delete",
    5: "raising a budget or spend limit",
}

_NODE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")
DOC_SUFFIXES = (".md", ".rst")
#: Templates and scripts where an added ARN, action or principal is an access grant.
TEMPLATE_SUFFIXES = (".yaml", ".yml", ".tf", ".hcl", ".json", ".sh", ".template")
OPAQUE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf", ".woff", ".woff2")
#: Package locks: a tool writes them, and their keys (`optional`, `engines`) are no switches of ours.
LOCK_NAMES = ("package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock", "uv.lock", "poetry.lock")


@dataclass(frozen=True)
class Finding:
    line: int
    path: str
    rule: str
    detail: str

    @property
    def unread(self) -> bool:
        """Whether it says that nobody could tell what the change does, and not what it does."""
        return self.rule.endswith(("unreadable", "unclassifiable"))

    def text(self) -> str:
        return f"red line {self.line} [{self.rule}] {self.path}: {self.detail[:160]}"


#: read("old") / read("new"): the file's whole text on that side, or None (absent or unreadable).
Reader = Callable[[str], "str | None"]


@dataclass
class Change:
    """One file a commit changes on its own."""

    path: str
    status: str  # "added" | "modified" | "removed" | "renamed"
    #: unified-diff hunks (GitHub's `patch`, or git's from the first `@@`); None: not readable
    patch: str | None
    old_path: str = ""
    read: Reader | None = None
    added: list[str] = field(default_factory=lambda: list[str]())
    removed: list[str] = field(default_factory=lambda: list[str]())

    def __post_init__(self) -> None:
        for raw in (self.patch or "").splitlines():
            if raw.startswith("+") and not raw.startswith("+++"):
                self.added.append(raw[1:])
            elif raw.startswith("-") and not raw.startswith("---"):
                self.removed.append(raw[1:])

    @property
    def added_raw(self) -> list[str]:
        """The added lines as the diff has them, indentation and comments kept: where a workflow line
        sits is what tells its step from its job and from an input."""
        return [raw[1:] for raw in (self.patch or "").splitlines()
                if raw.startswith("+") and not raw.startswith("+++")]

    def text(self, side: str) -> str | None:
        if self.read is not None:
            return self.read(side)
        if side == "new" and self.status == "added" and self.patch is not None:
            return "\n".join(self.added)
        return None


# ---------------------------------------------------------------------------
# Line helpers
# ---------------------------------------------------------------------------


def _comment_prefixes(path: str) -> tuple[str, ...]:
    suffix = PurePosixPath(path).suffix.lower()
    if suffix in _NODE_SUFFIXES or suffix in (".go", ".java", ".jsonc"):
        return ("//", "/*", "*")
    if suffix == ".sql":
        return ("--",)
    if suffix == ".json":
        return ()
    return ("#",)


def code_lines(path: str, lines: Iterable[str]) -> list[str]:
    """The lines that are not blank and not comments."""
    prefixes = _comment_prefixes(path)
    return [ln for ln in lines if ln.strip() and not (prefixes and ln.strip().startswith(prefixes))]


#: A line that sets a description or a reason: its value is prose that nothing runs, so the words in it
#: (an ARN, "DeleteObjects") grant and delete nothing. system-ops#527 adopted an alarm whose text named
#: DeleteObjects and read as red line 4.
#: The value must be the whole of a string literal (any value of such a key in YAML, which runs nothing), so
#: `reason = s3.delete_objects(...)` in code still reads as the delete it is. A value with a command substitution
#: (`$(...)` or a backtick) is never prose: a shell runs it inside double quotes, and in a workflow's `run:` block.
_PROSE_KEY = r"""^\s*["']?\w*(?:description|reason|comment)["']?\s*"""
_PROSE = re.compile(_PROSE_KEY + r"""[:=]\s*(?:"[^"$`]*"|'[^']*')\s*,?\s*$""", re.IGNORECASE)
_PROSE_YAML = re.compile(_PROSE_KEY + r":(?!.*(?:\$\(|`))", re.IGNORECASE)
#: An alarm's metric dimensions name what it watches, never who may act on it: system-ops#606 adopted two
#: alarms on a state machine's ARN and read as red line 1.
_DIMENSIONS = re.compile(r"""^\s*["']?dimensions["']?\s*[:=]""", re.IGNORECASE)


def acting_lines(path: str, lines: Iterable[str]) -> list[str]:
    """The code lines whose words can do something: not a description's prose."""
    prose = _PROSE_YAML if path.endswith((".yaml", ".yml")) else _PROSE
    return [ln for ln in code_lines(path, lines) if not prose.search(ln)]


_VERSIONISH = re.compile(r"\b[0-9a-f]{7,40}\b|\d+(?:\.\d+)*")


def _norm(line: str) -> str:
    """A line with pins and numbers blanked: a re-pin or renumbering is not a removal."""
    return _VERSIONISH.sub("N", re.sub(r"\s+", " ", line.strip()))


def _not_readded(lines: Iterable[str], matches: Counter[str], key: Callable[[str], str],
                 *, consume: bool = False) -> Iterator[str]:
    for line in lines:
        signature = key(line)
        if not matches[signature]:
            yield line
        elif consume:
            matches[signature] -= 1


def _removed_code(c: Change) -> Iterator[str]:
    return _not_readded(code_lines(c.path, c.removed), Counter(map(_norm, code_lines(c.path, c.added))), _norm)


def is_test(path: str) -> bool:
    """By the names that pytest, and Node's and the usual TypeScript test runners, look for."""
    p = PurePosixPath(path)
    return "tests" in p.parts[:-1] or p.parts[:1] == ("test",) and len(p.parts) > 1 or p.name == "conftest.py" \
        or re.fullmatch(r"test_.*|.*_test\.py|.+\.(?:test|spec)\.[cm]?[jt]sx?", p.name) is not None


def _is_node_test(path: str) -> bool:
    return PurePosixPath(path).suffix.lower() in _NODE_SUFFIXES and is_test(path)


def is_doc(path: str) -> bool:
    return path.endswith(DOC_SUFFIXES)


def is_workflow(path: str) -> bool:
    return path.startswith(".github/workflows/") and path.endswith((".yml", ".yaml"))


# ---------------------------------------------------------------------------
# Key/value pairs in config and constants
# ---------------------------------------------------------------------------

_KV = re.compile(r"""^\s*-?\s*["']?([A-Za-z_][\w.-]*)["']?\s*(?::\s*[A-Za-z_][\w\[\], |.]*\s*=|[:=])\s*(.*?)\s*,?\s*$""")


def _value(raw: str) -> str:
    raw = re.split(r"\s+#", raw, maxsplit=1)[0].strip().rstrip(",").strip()
    return raw.strip("\"'")


def pairs(path: str, lines: Iterable[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for ln in code_lines(path, lines):
        m = _KV.match(ln)
        if m and m.group(2):
            out[m.group(1)] = _value(m.group(2))
    return out


def segments(key: str) -> set[str]:
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", key)
    return {s for s in re.split(r"[_.\-\s]+", spaced.lower()) if s}


def _num(v: str) -> float | None:
    try:
        return float(v.replace("_", ""))
    except ValueError:
        return None


#: A new line that declares a value without setting one: a type, or a page's column (`{path: x}`).
_DECLARES = re.compile(r"(?:float|int|str|bool|Decimal)(?:\s*\|\s*None)?|\{\s*path\s*:.*")


_BOOL = {"true": True, "false": False, "yes": True, "no": False, "on": True, "off": False}
LIMIT_UP = {"max", "maximum", "limit", "limits", "cap", "ceiling", "quota", "allowance", "headroom", "burst"}
LIMIT_DOWN = {"min", "minimum", "floor"}
LIMIT_ANY = {"threshold", "tolerance", "grace"}
#: A duration is not a limit on access or spend (`CLAUDE_CREDIT_MAX_AGE_SECONDS`, `BUDGET_IDLE_SECONDS`).
TIME = {"seconds", "secs", "sec", "s", "ms", "minutes", "mins", "hours", "days", "age", "ttl", "timeout", "interval",
        "delay", "sleep", "period"}
BUDGET = {"budget", "budgets", "spend", "usd", "dollars", "credit", "cost"}
#: How long a text may be. Raising that opens nothing, unless a check's own file says it.
LENGTH = {"words", "chars", "characters"}
GUARD_ON = {"enabled", "enforce", "enforced", "enforcing", "required", "blocking", "strict", "armed", "page",
            "paging", "alert", "alerting", "actionsenabled", "gate", "gated", "protected", "verify"}
GUARD_OFF = {"disabled", "disable", "skip", "bypass", "advisory", "muted", "mute", "paused", "optional"}
STRONG_MODES = {"enforce", "enforcing", "block", "blocking", "deny", "fail", "strict", "required", "hard", "on"}
WEAK_MODES = {"warn", "warning", "advisory", "off", "report", "monitor", "soft", "allow", "log", "dry-run",
              "dry_run", "disabled", "audit", "shadow"}
_GUARD_PATH = re.compile(r"check|alarm|alert|guard|gate|hold|approv|monitor|drift|lint|protect|redline", re.IGNORECASE)
TRADING_KEY = re.compile(r"position_?siz|sizing|leverage|kelly|notional|stop_?loss|max_?drawdown|exposure_?(limit|cap)"
                         r"|risk_?(limit|per_trade|budget)|max_?position|order_?(size|qty)", re.IGNORECASE)


def _kv_findings(c: Change) -> list[Finding]:
    out: list[Finding] = []
    old, new = pairs(c.path, c.removed), pairs(c.path, c.added)
    for key in sorted(set(old) | set(new)):
        before, after = old.get(key), new.get(key)
        if before == after:
            continue
        segs = segments(key)
        what = f"`{key}`: {before if before is not None else '(new)'} -> {after if after is not None else '(removed)'}"
        if TRADING_KEY.search(key):
            if before is not None or not _DECLARES.fullmatch(after or ""):
                out.append(Finding(2, c.path, "trading-value", what))
            continue
        b, a = _num(before or ""), _num(after or "")
        if segs & TIME:
            continue
        if segs & BUDGET and (segs & LIMIT_UP or "budget" in segs or "budgets" in segs or "usd" in segs):
            if (b is not None and a is not None and a > b) or (before is None and a is not None):
                out.append(Finding(5, c.path, "budget-raised", what))
            elif after is None and b is not None:
                out.append(Finding(3, c.path, "budget-removed", what))
            continue
        if segs & (LIMIT_UP | LIMIT_DOWN | LIMIT_ANY):
            if before is not None and after is None and b is not None:
                out.append(Finding(3, c.path, "limit-removed", what))
            elif segs & LENGTH and segs & LIMIT_UP and not _GUARD_PATH.search(c.path):
                continue
            elif b is not None and a is not None and (
                    (segs & LIMIT_UP and a > b) or (segs & LIMIT_DOWN and a < b) or segs & LIMIT_ANY):
                out.append(Finding(3, c.path, "limit-loosened", what))
            continue
        bb, ab = _BOOL.get((before or "").lower()), _BOOL.get((after or "").lower())
        on = segs & GUARD_ON
        if on == {"enabled"} and not _GUARD_PATH.search(c.path):
            on = set[str]()  # a bare `enabled` switches a feature, not a guard, outside a guard's file
        if (on and bb is True and ab is not True) or (
                segs & GUARD_OFF and ab is True and bb is not True and c.status != "added"):
            out.append(Finding(3, c.path, "guard-switched-off", what))
        elif (before or "").lower() in STRONG_MODES and (after or "").lower() in WEAK_MODES:
            out.append(Finding(3, c.path, "mode-weakened", what))
    return out


# ---------------------------------------------------------------------------
# IAM documents
# ---------------------------------------------------------------------------

Atom = tuple[str, str, str, str, str]  # effect, action, resource, principal, condition


class Unclassifiable(ValueError):
    pass


def _strings(v: object) -> list[str]:
    if isinstance(v, str):
        return [v]
    if isinstance(v, list):
        return [x for x in cast(list[object], v) if isinstance(x, str)]
    return []


def _principals(v: object) -> list[str]:
    if v is None:
        return [""]
    if isinstance(v, str):
        return [v]
    if isinstance(v, dict):
        return [f"{k}:{p}" for k, x in cast(dict[str, object], v).items() for p in _strings(x)] or [""]
    raise Unclassifiable("unreadable Principal")


def atoms(doc: object) -> set[Atom]:
    """Every (effect, action, resource, principal, condition) a policy document grants or denies."""
    if not isinstance(doc, dict):
        raise Unclassifiable("not a policy document")
    raw = cast(dict[str, object], doc).get("Statement")
    if isinstance(raw, dict):
        raw = [cast(object, raw)]
    if not isinstance(raw, list):
        raise Unclassifiable("no Statement list")
    out: set[Atom] = set()
    for st in cast(list[object], raw):
        if not isinstance(st, dict):
            raise Unclassifiable("a statement is not an object")
        s = cast(dict[str, object], st)
        nots = [k for k in ("NotAction", "NotResource", "NotPrincipal") if k in s]
        if nots:
            raise Unclassifiable(f"uses {', '.join(nots)}, whose reach a diff cannot bound")
        effect = s.get("Effect")
        if effect not in ("Allow", "Deny"):
            raise Unclassifiable(f"Effect {effect!r}")
        cond = json.dumps(s.get("Condition") or {}, sort_keys=True)
        for action in _strings(s.get("Action")) or [""]:
            for res in _strings(s.get("Resource")) or [""]:
                for pr in _principals(s.get("Principal")):
                    out.add((str(effect), action.lower(), res, pr, cond))
    return out


def _covers(old: Atom, new: Atom) -> bool:
    return (old[0] == new[0] and fnmatch.fnmatchcase(new[1], old[1]) and fnmatch.fnmatchcase(new[2], old[2])
            and fnmatch.fnmatchcase(new[3], old[3]) and old[4] in (new[4], "{}"))


def iam_widening(old_text: str | None, new_text: str | None) -> list[str]:
    """What the new document allows that the old one did not, and the Denies it drops."""
    old = atoms(json.loads(old_text)) if old_text else set[Atom]()
    new = atoms(json.loads(new_text)) if new_text else set[Atom]()
    allowed = [a for a in sorted(new) if a[0] == "Allow" and not any(_covers(o, a) for o in old if o[0] == "Allow")]
    dropped = [d for d in sorted(old) if d[0] == "Deny" and d not in new]
    return ([f"allows {a[1] or '*'} on {a[2] or '*'}" + (f" for {a[3]}" if a[3] else "") for a in allowed]
            + [f"drops Deny {d[1]} on {d[2]}" for d in dropped])


def _is_iam_json(path: str) -> bool:
    p = PurePosixPath(path)
    return p.suffix == ".json" and ("iam" in p.parts or p.name in ("trust-policy.json", "managed-policies.json"))


def _iam_findings(c: Change) -> list[Finding]:
    name = PurePosixPath(c.path).name
    old = c.text("old") if c.status != "added" else None
    new = c.text("new") if c.status != "removed" else None
    if (c.status != "added" and old is None) or (c.status != "removed" and new is None):
        return [Finding(1, c.path, "iam-unreadable", "the IAM file could not be read on both sides")]
    if name == "managed-policies.json":
        arns = re.compile(r"arn:aws:iam::[\w*-]*:policy/[\w+=,.@/*-]+")
        grown = sorted(set(arns.findall(new or "")) - set(arns.findall(old or "")))
        return [Finding(1, c.path, "iam-managed-attach", f"attaches {a}") for a in grown]
    try:
        docs = [json.loads(t) for t in (old, new) if t]
    except ValueError:
        return [Finding(1, c.path, "iam-unreadable", "not valid JSON")]
    if not any(isinstance(d, dict) and "Statement" in d for d in docs):
        return []  # a manifest or list beside the policies, not a policy document
    try:
        return [Finding(1, c.path, "iam-widening", w) for w in iam_widening(old, new)]
    except (Unclassifiable, ValueError) as exc:
        return [Finding(1, c.path, "iam-unclassifiable", str(exc))]


# An added line that grants AWS access in a template or script (CloudFormation, OpenTofu, shell).
_IAM_LINE = re.compile(
    r"Effect\s*[:=]\s*[\"']?Allow|\bPrincipal\b|AssumeRole|PolicyDocument|ManagedPolicyArns|PolicyArn"
    r"|^\s*-?\s*[\"']?[a-z0-9-]+:[A-Z*][A-Za-z*]*[\"']?\s*,?$|arn:aws[\w-]*:|\$\{[^}]*\.?Arn\}|\.Arn\b"
    r"|\baws\s+iam\s+(?:put|attach|create|update-assume)")


#: systemd and Quadlet unit types. Drop-ins take the type of their directory.
_UNIT_SUFFIXES = (".service", ".socket", ".device", ".mount", ".automount", ".swap", ".target", ".path",
                  ".timer", ".slice", ".scope", ".artifact", ".build", ".container", ".image", ".kube",
                  ".network", ".pod", ".volume")
_SETTINGS = re.compile(
    r"""(?i)(?:tools?|repos?|repositor(?:y|ies)|hosts?|domains?|ports?|scopes?|volumes?|mounts?|channels?|"""
    r"""capabilit(?:y|ies)|networks?)["'\]]{0,3}\s*[:={]|allow|cidr|\.sock\b|0\.0\.0\.0""")


def _settings_findings(c: Change, paths: list[str]) -> list[Finding]:
    """Either name can put the whole file in scope, even when the other name would be skipped."""
    settings = False
    for path in paths:
        p = PurePosixPath(path)
        if (is_test(path) or path.startswith(".github/workflows/") or ".example" in p.name
                or p.name in (*LOCK_NAMES, "pyproject.toml", "package.json", "Cargo.toml")):
            continue
        if path.endswith(_UNIT_SUFFIXES) or any(
                part.endswith(".d") and part[:-2].endswith(_UNIT_SUFFIXES) for part in p.parts[:-1]):
            return [Finding(3, c.path, "settings-file", "a systemd or Quadlet unit or drop-in")]
        settings |= is_settings(path)
    if settings:
        for side, absent in (("old", "added"), ("new", "removed")):
            if c.status != absent and ((text := c.text(side)) is None or _SETTINGS.search(text)):
                return [Finding(3, c.path, "settings-file", "settings that name what may be used or could not be read")]
    return []


def _secret_findings(c: Change) -> list[Finding]:
    """The secrets that a settings file names where it didn't before: whoever reads the file gets them."""
    if not is_settings(c.path):
        return []
    old, new = c.text("old") if c.status != "added" else None, c.text("new")
    if new is None or (c.status != "added" and old is None):
        # Only the diff is there, so a name that it adds counts and one that it moves doesn't.
        new, old = "\n".join(c.added), "\n".join(c.removed)
    if c.old_path and PurePosixPath(c.old_path).parent != PurePosixPath(c.path).parent:
        old = None  # in another folder it is another service's
    count = new_secrets(c.path, new, c.old_path or c.path, old)
    return [Finding(1, c.path, "secret-named", f"{count} not handed out there before")] if count else []


def _template_findings(c: Change) -> list[Finding]:
    """An infrastructure tree's templates and scripts (not its tests); a grant in its other code is
    the general ``iam-grant-in-script`` rule's."""
    if is_test(c.path) or not c.path.endswith(TEMPLATE_SUFFIXES):
        return []
    hits = [ln.strip() for ln in acting_lines(c.path, c.added) if _IAM_LINE.search(ln) and not _DIMENSIONS.search(ln)]
    return [Finding(1, c.path, "iam-grant-in-template", hits[0])] if hits else []


# ---------------------------------------------------------------------------
# Workflows, alarms, tests, checks, deletes
# ---------------------------------------------------------------------------

_WRITE_SCOPE = re.compile(r"^\s*(?:permissions\s*:\s*write-all|[a-z-]+\s*:\s*write)\s*$")
_SECRET = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)|secrets\s*:\s*inherit")
_SKIPS_TEST = re.compile(r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.skip\(|unittest\.skip")
_NODE_STRING_OR_COMMENT = re.compile(r"""(['"`])(?:\\.|(?!\1)[^\\])*\1|//.*|/\*.*?(?:\*/|$)""")
_SKIPS_NODE_TEST = re.compile(
    r"\b(?:it|test|describe|suite)\s*\.\s*(?:skip|only|todo)\b"
    r"|(?:^|[{,])\s*(?:skip|only|todo)\s*:")
_DEF = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+(\w+)")
_LOOSEN = re.compile(
    rf"{_SKIPS_TEST.pattern}|--no-verify\b|--exit-zero\b"
    r"|continue-on-error\s*:\s*true|allow_failure|^\s*paths-ignore\s*:")
#: `|| true`, `set +e` and `set +o pipefail` are ordinary best-effort shell; they loosen a check only on a check's line
#: or in a workflow.
_SWALLOW = re.compile(r"\|\|\s*(?:true|:)\s*$|\|\|\s*true\b|\bset \+(?:[a-z]*e|o\s+(?:pipefail|errexit)\b)")
_CHECK_CMD = re.compile(r"pytest|ruff|pyright|mypy|gitleaks|\bchecks?\b|\bcheck[-_]|lint|verify|\btest"
                        r"|audit|\btsc\b|vitest|jest|codeql|semgrep|stryker|scan")
_SWALLOWED = re.compile(r"\|\|\s*(?:true\b|:(?=\s*$))")


def _swallowed(line: str) -> Counter[str]:
    """The commands whose failure ``line`` lets pass by `|| true`, each back to the `;` before it, a group whole. What
    can't be told apart so, in quotes, after an `if` or a loop, or under `set +e`, counts with all that stands before it. A
    command inside a text counts as another than the same one outside, and one after a comment's sign with the whole line."""
    out: Counter[str] = Counter()
    for found in _SWALLOWED.finditer(line):
        before, depth, at = line[:found.start()], 0, found.start()
        while at and not (depth == 0 and before[at - 1] in ";{("):
            at -= 1
            depth += (before[at] in ")}") - (before[at] in "({")
        command = before[at:].strip()
        if any(command.count(quote) % 2 for quote in "'\"`") or re.match(r"(?:fi|done|esac)\b", command) or " #" in before:
            command = before.strip()
        inside = "".join(quote for quote in "'\"`" if before.count(quote) % 2)
        out[inside + command] += 1
    if re.search(r"\bset \+", line):
        out[line.strip()] += 1
    return out


#: `actions/checkout` fetches the tree; it checks nothing, so a condition on it skips no guard.
_CHECKOUT = re.compile(r"actions/checkout@")
_EXEMPT_NAME = re.compile(r"allow-?list|exempt|grandfather|waiver|carve-?out", re.IGNORECASE)
CONFIG_SUFFIXES = (".json", ".yaml", ".yml", ".toml")
_EXEMPT_LINE = re.compile(r"grandfather|exempt|allow-?list|carve-?out|waive|bypass", re.IGNORECASE)
_CHECK_SCRIPT = re.compile(r"^(?:check|lint|gate|guard|verify|validate)[_-]|[_-](?:check|gate|guard|lint)\.py$")
_GUARD_STMT = re.compile(r"\b(?:raise|sys\.exit|assert|return\s+(?:False|1)\b|exit\s+[1-9]|fail|refuse)")
#: The names an unpacking assigns to (`refused, unknown, _ = judge(...)`): naming a result stops nothing, so a
#: line whose only guard word is there is no guard (nousergon-lib#910 renamed `_` to `standing` in one). Every
#: other use of the word still counts: a call, a method on it (`refused.append(...)`), a single assignment.
_UNPACK_TARGETS = re.compile(r"^\s*\w+(?:\s*,\s*\w+)+\s*=(?!=)")


def _guards(line: str) -> bool:
    return bool(_GUARD_STMT.search(_UNPACK_TARGETS.sub("", line)))
_DELETE = re.compile(
    r"\bdelete-(?:bucket|objects?|table|stack|db-instance|db-cluster|secret|parameters?|function|role"
    r"|role-policy|policy|alarms|log-group|repository|snapshot|user|cluster|backup)\b|\bs3\s+(?:rm|rb)\b"
    r"|\bs3api\s+delete|(?<!:)\bDelete(?:Bucket|Objects?|Table|Secret|DBInstance|LogGroup|Stack)\b"
    r"|\.delete_(?:bucket|objects?|table|secret|stack|db_instance|log_group|parameters?)\("
    r"|\bDROP\s+(?:TABLE|SCHEMA|DATABASE)\b|\bTRUNCATE\b(?!\s+ON\b)|\bDELETE\s+FROM\s+[\w.\"]+\s*(?:;|[\"']|$)|terminate[-_]instances"
    r"|\bpush\s+(?:--force|-f)\b|force_destroy|\bsync\b.*\s--delete\b")


def _delete_tail(line: str) -> str:
    """A line from its first delete match to its end, spaces trimmed; empty when it has no delete."""
    match = _DELETE.search(line)
    return line[match.start():].strip() if match else ""


#: An added `if:` skips the step or job it sits on, so it is red line 3 only when that step or job is a
#: guard: in the words of :data:`_GUARD_PATH`, running a check :data:`_CHECK_CMD` names, or labelled
#: with a context the policy's ``required_contexts`` name. `success()` is the condition
#: GitHub already applies, so a condition equal to it skips nothing anywhere. Removing or tightening a
#: condition stays graded as it was: the line shows up as `workflow-line-removed`, and `|| true` or
#: `continue-on-error` on a check as `check-skipped`.
_NO_SKIP_CONDITION = re.compile(r"^\s*(?:-\s*)?if\s*:\s*(?:\$\{\{\s*)?success\(\s*\)\s*(?:\}\})?\s*(?:#.*)?$",
                                re.IGNORECASE)
_IF = re.compile(r"^\s*(?:-\s*)?if\s*:")
#: What may go without a finding, because it only saves time, prints or shapes the script: a cache, and
#: a script line of these with nothing chained behind it and nothing written but the run's summary. Everything else counts, setup and installs included:
#: what can fail a run has no fixed words (`exit "$missing"`, `fail=1`, `npx tsc`), and a runtime, a package,
#: a folder, an exported value, a file or a step's output decides what a later check covers.
_INERT_ACTION = re.compile(r"actions/cache(?:/\w+)?")
_INERT = re.compile(
    r"(?!.*::(?:error|add-mask)|.*\s\d?>{1,2}(?!>|\s*(?:&2|\"?\$\{?GITHUB_STEP_SUMMARY)))"
    r"(?:(?:echo|printf|mkdir|sleep)\b[^;&|]*(?:>&2)?"
    r"|for\s+\w+\s+in\s+(?:\$\(seq\b[^()]*\)|[\d\s]+)\s*(?:;\s*do)?|do|done|then|fi|esac|\{|\})")
#: A pinned commit or a dotted version. A bare number stays: `exit 0` is not `exit 1`.
_PIN = re.compile(r"\b[0-9a-f]{7,40}\b|\b\d+(?:\.\d+)+")


def _command(line: str) -> str:
    return _PIN.sub("N", re.sub(r"\s+", " ", re.sub(r"\s#\s.*$", "", line)).strip())


def _is_guard(key: str, value: str, labels: list[str]) -> bool:
    """Whether a `name:`, `uses:` or `run:` of a step or job names a guard: in a guard's words
    (:data:`_GUARD_PATH`), or a check to run or call (:data:`_CHECK_CMD`). A `name:` holds by the
    ruleset's exact label in ``labels`` or a guard word in it."""
    if key == "name":
        return _GUARD_PATH.search(value) is not None or value in labels
    if key not in ("uses", "run") or (key == "uses" and _CHECKOUT.match(value)):
        return False
    return _GUARD_PATH.search(value) is not None or _CHECK_CMD.search(value) is not None


class _Mark(Protocol):
    """Where a node starts or ends: its 0-based line."""

    line: int


class _Node(Protocol):
    """What this module reads of a composed PyYAML node, which ships no type information: its children or
    a scalar's text, and where it sits."""

    value: object
    start_mark: _Mark
    end_mark: _Mark


_Entry = tuple[str, _Node, _Node]  # a key's text, the key and its value


def _entries(node: _Node | None) -> list[_Entry]:
    if not isinstance(node, yaml.MappingNode):
        return []
    return [(str(k.value), k, v) for k, v in cast("list[tuple[_Node, _Node]]", node.value)]


def _root(text: str) -> _Node | None:
    """A workflow document. None: the text can't be read as YAML, or it was cut short."""
    try:
        root = cast("_Node | None", yaml.compose(text, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]
    except yaml.YAMLError:
        return None
    return root if text.endswith("\n") else None


def _jobs(root: _Node | None) -> dict[str, _Node]:
    return {name: job for key, _, value in _entries(root) if key == "jobs" for name, _, job in _entries(value)}


def _texts(node: _Node | None) -> Counter[str]:
    """Every scalar under a node with the keys above it, descriptions left out, pins and numbers blanked."""
    if isinstance(node, yaml.ScalarNode):
        return Counter([_norm(str(node.value))])
    if isinstance(node, yaml.MappingNode):
        return Counter(f"{name} {text}".strip() for name, _, value in _entries(node) if name != "description"
                       for text in list(_texts(value).elements()) or [""])
    items = cast("list[_Node]", node.value) if isinstance(node, yaml.SequenceNode) else []
    return Counter(text for item in items for text in _texts(item).elements())


def _get(node: _Node | None, *names: str) -> _Node | None:
    """The value of the first of ``names`` that a mapping has. YAML 1.1 reads a bare `on` as text here."""
    return next((value for name in names for key, _, value in _entries(node) if key == name), None)


def _text(node: _Node | None, name: str) -> str:
    value = _get(node, name)
    return str(value.value).strip() if isinstance(value, yaml.ScalarNode) else ""


def _steps(job: _Node) -> list[_Node]:
    steps = _get(job, "steps")
    return cast("list[_Node]", steps.value) if isinstance(steps, yaml.SequenceNode) else []


def _commands(step: _Node) -> list[str]:
    """A step's shell commands, one for each line; a line that ends in a backslash joins the next."""
    joined = re.sub(r"\\\n\s*", " ", _text(step, "run"))
    return [ln.strip() for ln in joined.splitlines() if ln.strip() and not ln.strip().startswith("#")]


def _action(node: _Node) -> str:
    return _text(node, "uses").partition("@")[0]


def _called(node: _Node) -> str:
    """The action or workflow a node calls, with its branch. A tag or a commit is a version, left out."""
    name, _, ref = _text(node, "uses").partition("@")
    return name if re.fullmatch(r"v?\d[\w.-]*|[0-9a-f]{40}", ref) or not ref else f"{name}@{ref}"


def _label(step: _Node) -> str:
    return _text(step, "id") or _text(step, "name")


def _program(step: _Node) -> str:
    """The first words of a step's script: what it runs, before its arguments."""
    return " ".join(" ".join(_commands(step)[:1]).split()[:3])


def _inert(step: _Node) -> bool:
    """Whether nothing a check covers is lost with a step."""
    if _action(step):
        return _INERT_ACTION.fullmatch(_action(step)) is not None
    return all(_INERT.fullmatch(command) for command in _commands(step))


def _setting(levels: Iterable[_Node | None]) -> dict[str, str]:
    """What a step runs under, from the workflow's keys over its job's to its own: the shell (which decides
    whether a failure inside a pipe counts), the folder and the environment."""
    out: dict[str, str] = {}
    for level in levels:
        for at in (_get(_get(level, "defaults"), "run"), level):
            out |= {name: _text(at, name) for name in ("shell", "working-directory") if _text(at, name)}
        out |= {f"env {name}": _norm(str(value.value)) for name, _, value in _entries(_get(level, "env"))}
    return out


def _setting_lost(old: dict[str, str], new: dict[str, str]) -> list[str]:
    """What an edited step no longer runs under. `bash` by name stops on a failure inside a pipe, which the
    unnamed default and `sh` do not, so naming it loses nothing."""
    lost = [f"{name}: {value}" for name, value in old.items() if name != "shell" and new.get(name) != value]
    was, now = old.get("shell", ""), new.get("shell", "")
    if was != now and not (now == "bash" and was in ("", "sh")):
        lost.append(f"shell: {was or 'default'}")
    return lost


def _keys_lost(old: _Node | None, new: _Node | None, graded_apart: frozenset[str]) -> list[str]:
    """What a workflow, job or step says in any key and no longer does. Every key counts, a new GitHub one included,
    but those that only label it and those graded apart."""
    lost = [f"{name} {text}".strip() for name, _, was in _entries(old) if name not in graded_apart
            for text in _texts(was) - _texts(_get(new, name))]
    if _get(old, "permissions") is not None and _get(new, "permissions") is None:
        lost.append("permissions")  # without the block the token gets the repository's default, which may write
    ignores = _text(new, "continue-on-error")
    if ignores not in ("", "false", _text(old, "continue-on-error")):
        lost.append("a failure that stops the run")
    return lost


#: One permission that goes is a narrowing (a new one is red line 1); the settings are read by :func:`_setting`.
_JOB_APART = frozenset({"name", "permissions", "steps", "uses", "env", "defaults", "continue-on-error"})
_TOP_APART = frozenset({"name", "run-name", "permissions", "jobs", "env", "defaults"})
_STEP_APART = frozenset({"name", "run", "uses", "env", "shell", "working-directory", "continue-on-error"})


def _step_lost(old: _Node, new: _Node, was: dict[str, str], now: dict[str, str]) -> str | None:
    """What an edited step no longer does that could fail the run, under the settings of each side."""
    if _called(old) != _called(new) and _called(new) != _action(old) and _action(old):
        return _called(old)
    held = _keys_lost(old, new, _STEP_APART | {"with"} if _inert(old) else _STEP_APART)
    held += [] if _inert(old) else _setting_lost(was, now)
    if held:
        return held[0]
    kept = Counter(map(_command, _commands(new)))
    gone = _not_readded(_commands(old), kept, _command, consume=True)
    return next((command for command in gone if not _INERT.fullmatch(command)), None)


def _exact(node: _Node | None) -> object:
    """What stands under a node, word for word and in its order."""
    if isinstance(node, yaml.MappingNode):
        return {name: _exact(value) for name, _, value in _entries(node)}
    if isinstance(node, yaml.SequenceNode):
        return [_exact(item) for item in cast("list[_Node]", node.value)]
    return str(node.value) if node is not None else ""


def _runs_more(old: _Node | None, new: _Node | None) -> tuple[str, ...]:
    """How :func:`_keys_lost` begins the filters of an event that starts the workflow for every file now and is else as it was."""
    out: list[str] = []
    for name, _, was in _entries(old):
        now, before = _get(new, name), _exact(was)
        if now is not None and isinstance(before, dict):
            filters = cast("dict[str, object]", before)
            rest = {key: value for key, value in filters.items() if key not in ("paths", "paths-ignore")}
            if rest != filters and rest == (_exact(now) or {}):
                out.append(f"on {name} paths")
    return tuple(out)


def _workflow_lost(old_text: str, new_text: str) -> list[str] | None:
    """What a workflow no longer waits for, starts on or runs. None: a side can't be read as a workflow."""
    old_root, new_root = _root(old_text), _root(new_text)
    old_jobs, new_jobs = _jobs(old_root), _jobs(new_root)
    if not old_jobs or not new_jobs:
        return None
    lost = [f"job {name}" for name in old_jobs if name not in new_jobs]
    wider = _runs_more(_get(old_root, "on"), _get(new_root, "on"))
    lost += [key for key in _keys_lost(old_root, new_root, _TOP_APART) if not key.startswith(wider)]
    both = [(job, new_jobs[name]) for name, job in old_jobs.items() if name in new_jobs]
    for old, new in both:
        lost += _keys_lost(old, new, _JOB_APART)
        if _called(old) != _called(new) and _called(new) != _action(old) and _action(old):
            lost.append(f"uses {_called(old)}")
    # A step keeps its identity by its id or name, else by its action or script, wherever it moved to.
    left = [(step, _setting((new_root, job, step))) for job in new_jobs.values() for step in _steps(job)]
    old_steps = [(step, _setting((old_root, job, step))) for job, _ in both for step in _steps(job)]
    alike: tuple[Callable[[_Node], object], ...] = (_texts, _label, _action, _program)
    for same in alike:
        for item in list(old_steps):
            step, was = item
            twin = next((s for s in left if same(step) and same(s[0]) == same(step)), None)
            if twin is not None:
                old_steps.remove(item)
                left.remove(twin)
                gone = _step_lost(step, twin[0], was, twin[1])
                lost += [gone] if gone else []
    lost += [f"step {_text(step, 'name') or _action(step) or _commands(step)[0]}" for step, _ in old_steps
             if not _inert(step)]
    return lost


def _conditions(jobs: Iterable[_Node]) -> list[tuple[_Entry, list[_Entry]]]:
    """Every `if:` of a job or step, with the entries of what it switches: the step's own, or the job's
    own and those of its steps."""
    out: list[tuple[_Entry, list[_Entry]]] = []
    for own in map(_entries, jobs):
        steps = [_entries(step) for key, _, value in own if key == "steps" and isinstance(value, yaml.SequenceNode)
                 for step in cast("list[_Node]", value.value)]
        blocks = [(own, [*own, *(e for step in steps for e in step)]), *((step, step) for step in steps)]
        out += [(e, switched) for mine, switched in blocks for e in mine if e[0] == "if"]
    return out


_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _added_new_line_numbers(patch: str) -> set[int]:
    """The zero-based indices of added lines on the new side of a unified diff."""
    added: set[int] = set()
    number = -1
    for raw in patch.splitlines():
        if header := _HUNK_HEADER.match(raw):
            number = int(header[1]) - 1
        elif number >= 0 and raw.startswith(("+", " ")):
            if raw.startswith("+"):
                added.add(number)
            number += 1
    return added


def _workflow_conditions_added(c: Change, read: str | None, labels: list[str]) -> list[str]:
    """The added conditions that can skip a guard which ran before. A guard that this change adds,
    condition included, was never running without it, so nothing is skipped."""
    jobs = _jobs(_root(read or ""))
    if read is None or not jobs:
        # The conditions are visible in the diff, but not what they switch.
        return [ln.strip() for ln in c.added if _IF.match(ln) and not _NO_SKIP_CONDITION.match(ln)]
    added, moved, lines = _added_new_line_numbers(c.patch or ""), set(map(_norm, c.removed)), read.splitlines()

    def ran_before(entry: _Entry) -> bool:
        first, last = entry[1].start_mark.line, max(entry[1].start_mark.line + 1, entry[2].end_mark.line)
        return any(at not in added or _norm(lines[at]) in moved for at in range(first, min(last, len(lines)))
                   if lines[at].strip())

    out: list[str] = []
    for (_, key, _), switched in _conditions(jobs.values()):
        raw = lines[key.start_mark.line]
        if key.start_mark.line in added and not _NO_SKIP_CONDITION.match(raw) and any(
                _is_guard(name, str(value.value), labels) and ran_before((name, at, value))
                for name, at, value in switched):
            out.append(raw.strip())
    return out


def _workflow_findings(c: Change, labels: list[str]) -> list[Finding]:
    out: list[Finding] = []
    if c.status == "removed":
        return [Finding(3, c.path, "workflow-removed", "a workflow is deleted")]
    added = code_lines(c.path, c.added)
    scopes = [ln.strip() for ln in added if _WRITE_SCOPE.match(ln)]
    had = {m.group(0) for ln in c.removed for m in _SECRET.finditer(ln)}
    secrets = sorted({m.group(0) for ln in added for m in _SECRET.finditer(ln)} - had - {"secrets.GITHUB_TOKEN"})
    if scopes:
        out.append(Finding(1, c.path, "token-scope", ", ".join(sorted(set(scopes)))))
    if secrets:
        out.append(Finding(1, c.path, "secret-reference", ", ".join(secrets)))
    if c.status != "added":
        lost = _workflow_lost(c.text("old") or "", c.text("new") or "")
        if lost is None:  # nobody can say what the lines did, so every one that goes counts
            lost = [r.strip() for r in _removed_code(c)
                    if not re.match(r"^\s*-?\s*(?:name|run-name|description)\s*:", r)]
        if lost:
            out.append(Finding(3, c.path, "workflow-check-removed", "; ".join(lost)))
        skipping = _workflow_conditions_added(c, c.text("new"), labels)
        if skipping:
            out.append(Finding(3, c.path, "workflow-condition-added", skipping[0]))
    return out


def _alarm_findings(c: Change) -> list[Finding]:
    if c.status == "removed":
        return [Finding(3, c.path, "alarm-removed", "an alarm definition is deleted")]
    if c.status == "added":
        return []
    try:
        old, new = json.loads(c.text("old") or ""), json.loads(c.text("new") or "")
    except ValueError:
        return [Finding(3, c.path, "alarm-unreadable", "the alarm could not be read on both sides")]
    if not isinstance(old, dict) or not isinstance(new, dict):
        return [Finding(3, c.path, "alarm-unreadable", "not an alarm object")]
    o, n = cast(dict[str, object], old), cast(dict[str, object], new)
    quiet = {"AlarmDescription", "Description", "Tags", "_comment", "_reason"}
    changed = sorted(k for k in (set(o) | set(n)) - quiet if o.get(k) != n.get(k))
    return [Finding(3, c.path, "alarm-changed", f"changes {', '.join(changed)}")] if changed else []


def _silence_checks(text: str | None) -> dict[str, dict[str, object]] | None:
    """The list's checks by slug; None when it is not a list of objects with one slug each."""
    try:
        listed = cast(object, json.loads(text or ""))
        entries = cast(list[dict[str, object]], listed) if isinstance(listed, list) else None
        checks = {str(check["slug"]): check for check in entries or ()}
    except (LookupError, TypeError, ValueError):
        return None
    return checks if entries is not None and len(checks) == len(entries) else None


def _silence_check_findings(c: Change) -> list[Finding]:
    """A check pages when a job was silent for its ``timeout`` plus ``grace``. A new check and a shorter time
    page more; each other change can page less."""
    if c.status == "added":
        return []
    old = _silence_checks(c.text("old"))
    new = {} if c.status == "removed" else _silence_checks(c.text("new"))
    if old is None or new is None:
        return [Finding(3, c.path, "alarm-unreadable", "the list of checks could not be read on both sides")]

    def kept(field: str, was: object, now: object) -> bool:
        shorter = field in ("timeout", "grace") and type(was) is int and type(now) is int and 0 < now < was
        return was == now or field == "name" or shorter

    out: list[Finding] = []
    if gone := sorted(old.keys() - new.keys()):
        out.append(Finding(3, c.path, "alarm-removed", f"no longer watches {', '.join(gone)}"))
    loose = [f"{slug}.{field}: {json.dumps(was.get(field))} -> {json.dumps(now.get(field))}"
             for slug, was in old.items() if (now := new.get(slug)) is not None
             for field in sorted(was.keys() | now.keys()) if not kept(field, was.get(field), now.get(field))]
    if loose:
        out.append(Finding(3, c.path, "alarm-changed", "; ".join(loose)))
    return out


def exemptions(c: Change, added: list[str]) -> list[str]:
    """Entries an exemption gains in a file not named for one (that file is the ``exemption-list`` path
    class): an added line naming an exemption in an existing config file, or an assignment to an
    exemption-named constant. Prose (a docstring that mentions a bypass) is not an entry."""
    if c.status == "added":
        return []
    if c.path.endswith(CONFIG_SUFFIXES):
        return [a.strip() for a in added if (m := _KV.match(a)) and _EXEMPT_LINE.search(m.group(1))]
    # code: a module constant holding a collection (`REFRESH_WAIVER_AUDIENCES = frozenset(...)`)
    return [a.strip() for a in added if (m := _KV.match(a)) and m.group(1).isupper()
            and _EXEMPT_LINE.search(m.group(1)) and re.match(r"[\[{(]|(?:frozenset|set|tuple|list)\(", m.group(2))]


# ---------------------------------------------------------------------------
# The commit
# ---------------------------------------------------------------------------


def _loosening_lines(path: str, lines: list[str]) -> list[str]:
    if _is_node_test(path):
        return [ln for ln in lines if _SKIPS_NODE_TEST.search(_NODE_STRING_OR_COMMENT.sub(" ", ln))]
    return [ln for ln in lines if _LOOSEN.search(ln)]


def _loosening(c: Change, added: list[str]) -> list[str]:
    """The added lines that skip or ignore a check. A skip in a Python or Node test that the same change adds
    takes nothing away; one in a fixture, helper or `conftest.py` can reach tests that were there before."""
    hits = _loosening_lines(c.path, added)
    name = PurePosixPath(c.path).name
    if not is_test(c.path):
        return hits
    if _is_node_test(c.path):
        return [] if c.status == "added" else hits
    if not name.endswith(".py") or name == "conftest.py":
        return hits
    if c.status == "added":
        return []
    hits = [a for a in hits if _SKIPS_TEST.search(a)]
    text = c.text("new")
    try:
        tree = ast.parse(text) if hits and text else None
    except (SyntaxError, ValueError):
        tree = None
    if tree is None or text is None:
        return hits
    defs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
    had = {m.group(1) for ln in c.removed if (m := _DEF.match(ln))}
    if had - {n.name for n in defs}:
        return hits  # a test may live on here under another name
    numbers, source = _added_new_line_numbers(c.patch or ""), text.splitlines()
    new: set[int] = set()
    for node in defs:
        fixture = any("fixture" in ast.unparse(d) for d in node.decorator_list)
        inside = {n.name for n in ast.walk(node) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
        if node.name.lower().startswith("test") and node.lineno - 1 in numbers \
                and not fixture and not inside & had:
            first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            new.update(range(first - 1, node.end_lineno or node.lineno))
    return [source[n] for n in sorted(numbers - new) if n < len(source) and source[n] in hits]


Authority = Callable[[list[str]], "str | None"]


def authority_globs(globs: Iterable[str]) -> Authority:
    """An authority callback over glob patterns: the first changed path one of them matches."""
    patterns = tuple(globs)

    def hit(paths: list[str]) -> str | None:
        return next((p for p in paths if any(fnmatch.fnmatchcase(p, g) for g in patterns)), None)
    return hit


@dataclass(frozen=True)
class Scope:
    """What the rules read besides the change: the repository name and the fleet's policy."""

    repo: str
    policy: RedLinePolicy
    authority: Authority | None

    @classmethod
    def of(cls, repo: str, policy: RedLinePolicy, authority: Authority | None) -> Scope:
        if authority is None and policy.authority_paths:
            authority = authority_globs(policy.authority_paths)
        return cls(repo, policy, authority)


Grader = Callable[[Change, Scope], "list[Finding]"]


@dataclass(frozen=True)
class PathRule:
    """One class of path, declared once. Both evaluators read it: :func:`classify_paths` (a path that
    may change: an issue's declared file) and :func:`classify` (a path that did change, and how).

    ``kind``: ``whole`` - any change is the finding; ``skip`` - never a finding, nothing further runs;
    ``graded`` - ``grade`` reads what changed. ``after`` (graded): ``content`` - the general content
    rules also run; ``stop`` - nothing further runs; ``stop-if-found``."""

    name: str
    lines: tuple[int, ...]  # every red line its findings can carry
    detail: str
    match: Callable[[str, Scope], bool]
    kind: Literal["whole", "skip", "graded"] = "graded"
    grade: Grader | None = None
    after: Literal["content", "stop", "stop-if-found"] = "content"
    tests: bool = True  # also applies to test files
    renames: bool = False  # also matches a rename's old path
    spares_removal: bool = False  # whole: removing the file is not the finding


def _authority_hit(path: str, scope: Scope) -> str | None:
    return scope.authority([path]) if scope.authority else None


#: A module that by its name decides risk, size, orders or halts. It counts in every repository, so one that
#: starts to trade can't be missed because nobody listed it.
_TRADES = re.compile(r"hard_risk|risk_limits?|position_(?:limits?|sizing)|order_(?:book|intent|router)|kill_switch|gap_stop")


def _trading(c: Change, scope: Scope) -> list[Finding]:
    # A reader opens a setting by its name, so a file that goes or changes its name is gone for it.
    changed = c.status in ("removed", "renamed") or code_lines(c.path, c.added) or code_lines(c.path, c.removed)
    return [Finding(2, c.path, "trading-config", "changes trading configuration")] if changed else []


def _check_script(c: Change, scope: Scope) -> list[Finding]:
    gone = [r.strip() for r in _removed_code(c) if _guards(r)] if c.status != "removed" else []
    return [Finding(3, c.path, "check-statement-removed", gone[0])] if gone else []


def _exemption_list(c: Change, scope: Scope) -> list[Finding]:
    added = code_lines(c.path, c.added) if c.status != "removed" else []
    return [Finding(3, c.path, "exemption-added", added[0].strip())] if added else []


#: Every path class, in the order both evaluators apply them. No other code names a path class.
PATH_RULES: tuple[PathRule, ...] = (
    PathRule("authority-card", (3,), "the authority card and core rules", kind="whole", renames=True,
             match=lambda p, s: p.startswith(tuple(s.policy.core))),
    PathRule("guard-code", (3,), "the hold and approval code itself: graded by a person", kind="whole",
             renames=True, tests=False, match=lambda p, s: p.startswith(tuple(s.policy.guard_code))),
    PathRule("guard-code", (3,), "authority-bearing ({path})", kind="whole", renames=True, tests=False,
             match=lambda p, s: _authority_hit(p, s) is not None),
    PathRule("not-graded", (), "generated, prose or opaque", kind="skip",
             match=lambda p, s: p.startswith(tuple(s.policy.generated)) or is_doc(p)
             or p.lower().endswith(OPAQUE_SUFFIXES) or PurePosixPath(p).name in LOCK_NAMES),
    PathRule("decommission", (4,), "a decommission manifest deletes components", kind="whole",
             spares_removal=True, match=lambda p, s: p.startswith(tuple(s.policy.decommission))),
    PathRule("iam-policy", (1,), "an IAM document: its change may widen access", match=lambda p, s: _is_iam_json(p),
             grade=lambda c, s: _iam_findings(c), after="stop"),
    PathRule("workflow", (1, 3), "a workflow: its change may skip a check or grant a token",
             match=lambda p, s: is_workflow(p), grade=lambda c, s: _workflow_findings(c, list(s.policy.required_contexts))),
    PathRule("alarm", (3,), "an alarm: its change may loosen it", after="stop",
             match=lambda p, s: "/cloudwatch/alarms/" in f"/{p}" and p.endswith(".json"),
             grade=lambda c, s: _alarm_findings(c)),
    PathRule("silence-checks", (3,), "the list of checks that page when a job goes silent", after="stop",
             match=lambda p, s: f"/{p}".endswith("/healthchecks/checks.json"),
             grade=lambda c, s: _silence_check_findings(c)),
    PathRule("template", (1,), "an infrastructure tree: its change may grant access",
             match=lambda p, s: p.startswith(tuple(s.policy.template_roots)), grade=lambda c, s: _template_findings(c)),
    PathRule("trading-config", (2,), "trading configuration", after="stop-if-found", grade=_trading,
             match=lambda p, s: p.startswith(tuple(s.policy.trading_paths.get(s.repo, ())))
             or bool(_TRADES.fullmatch(PurePosixPath(p).stem)) and not is_test(p)),
    PathRule("check-script", (3,), "a check script: its change may remove a check", tests=False,
             match=lambda p, s: bool(_CHECK_SCRIPT.search(PurePosixPath(p).name)), grade=_check_script),
    PathRule("exemption-list", (3,), "an exemption list: an added entry exempts something", tests=False,
             match=lambda p, s: bool(_EXEMPT_NAME.search(PurePosixPath(p).name)), grade=_exemption_list),
)


def _matches(rule: PathRule, path: str, paths: list[str], scope: Scope) -> str | None:
    """The path ``rule`` matches (``paths`` with a rename's old path when the rule reads it), or None."""
    read = paths if rule.renames else [path]
    if not rule.tests and all(map(is_test, read)):
        return None
    return next((p for p in read if rule.match(p, scope)), None)


def _detail(rule: PathRule, hit: str) -> str:
    return rule.detail.format(path=hit)


def classify_paths(repo: str, paths: Iterable[str], policy: RedLinePolicy, *,
                   authority: Authority | None = None) -> list[Finding]:
    """The ``potential`` evaluator of :data:`PATH_RULES`: the red lines a change to ``paths`` may be on
    before its content exists (an issue's declared files). A ``whole`` or ``graded`` class is a finding;
    files only the general content rules grade are not, and :func:`classify` grades their change."""
    scope, out = Scope.of(repo, policy, authority), list[Finding]()
    for path in paths:
        for rule in PATH_RULES:
            hit = _matches(rule, path, [path], scope)
            if hit is None:
                continue
            if rule.kind == "skip":
                break
            out += [Finding(line, path, rule.name, _detail(rule, hit)) for line in rule.lines]
            if rule.kind == "whole" or rule.after == "stop":
                break
    return dedupe(out)


def _moved_out(c: Change, scope: Scope) -> list[Finding]:
    """What a rename takes out of the class its old path was in: a guard or trading setting is gone from
    where it had an effect, and an IAM document or template is graded as deleted. A new name that is prose,
    generated or a test hides none of it."""
    if not c.old_path:
        return []
    kept = [rule for rule in PATH_RULES if _matches(rule, c.path, [c.path], scope)]
    if any(rule.kind == "skip" for rule in kept):
        kept = []
    out: list[Finding] = []
    for rule in PATH_RULES:
        if rule.kind != "graded" or rule in kept or not rule.match(c.old_path, scope):
            continue
        found = set(rule.lines) & {2, 3}
        if not found and rule.grade and c.old_path.endswith(TEMPLATE_SUFFIXES):
            old = c.text("old")
            gone = Change(c.old_path, "removed", "".join(f"-{line}\n" for line in (old or "").splitlines()),
                          read=lambda side, old=old: old if side == "old" else None)
            found = {1} if old is None else {f.line for f in [*rule.grade(gone, scope), *_kv_findings(gone)]}
        out += [Finding(line, c.path, f"{rule.name}-moved-out", f"was {c.old_path}") for line in sorted(found)]
    return out


def _actual(c: Change, scope: Scope) -> tuple[list[Finding], set[str], bool]:
    """The ``actual`` evaluator of :data:`PATH_RULES` on one changed file: its findings, the classes it
    is in, and whether the general content rules run on it."""
    paths = [p for p in (c.path, c.old_path) if p]
    matched = [(rule, hit) for rule in PATH_RULES if (hit := _matches(rule, c.path, paths, scope)) is not None]
    out = _moved_out(c, scope)
    if scope.policy.settings_by_whole_file:
        out += _settings_findings(c, paths)
    for rule, hit in matched:
        if rule.kind == "skip":
            return out, {rule.name}, False
        if rule.kind == "whole" and not (rule.spares_removal and c.status == "removed"):
            return [*out, *(Finding(line, c.path, rule.name, _detail(rule, hit)) for line in rule.lines)], {rule.name}, False
        if rule.kind == "whole" and rule.spares_removal:
            return out, {rule.name}, False
    unreadable = Finding(3, c.path, "unreadable", "no readable diff (binary or too large): fail closed")
    if c.patch is None and c.status != "removed":
        return [*out, unreadable], set(), False
    names: set[str] = set()
    for rule, _ in matched:
        found = rule.grade(c, scope) if rule.grade else []
        out += found
        names.add(rule.name)
        if rule.after == "stop" or (rule.after == "stop-if-found" and found):
            return out, names, False
    if c.status != "removed":
        return out, names, True
    # A template's alarms and limits go with it, so the content rules read what a deleted one held.
    held = "template" in names and c.path.endswith(TEMPLATE_SUFFIXES)
    return [*out, unreadable] if held and c.patch is None else out, names, held


def classify(repo: str, changes: list[Change], policy: RedLinePolicy, *, authority: Authority | None = None,
             declared: Iterable[int] = ()) -> list[Finding]:
    """Every red-line finding of one change set. Empty: not on a red line. ``repo`` selects the policy's
    trading paths. ``authority`` names an authority-bearing path as guard code; without one, the policy's
    ``authority_paths`` globs do. ``declared`` are the commit's own ``Red-line:`` trailers, which always
    count. Path classes are :data:`PATH_RULES`; the general content rules below run on every other file."""
    out = [Finding(n, "(commit message)", "declared", f"Red-line: {n}") for n in sorted(set(declared))]
    scope = Scope.of(repo, policy, authority)
    # Each removed line offsets one identical addition anywhere in this commit.
    removed_loosen = Counter(
        line.strip() for c in changes if not is_doc(path := c.old_path or c.path)
        for line in _loosening_lines(path, code_lines(path, c.removed))
    )
    for c in changes:
        found, names, content = _actual(c, scope)
        out += found
        if not content:
            continue
        added = code_lines(c.path, c.added)
        loosens = _loosening(c, added)
        if not is_test(c.path):
            added_dels = [line for line in acting_lines(c.path, c.added) if _DELETE.search(line)]
            removed_dels = Counter(
                tail for line in acting_lines(c.old_path or c.path, c.removed) if (tail := _delete_tail(line)))
            dels = [line.strip() for line in _not_readded(added_dels, removed_dels, _delete_tail, consume=True)]
            if dels:
                out.append(Finding(4, c.path, "irreversible-delete", dels[0]))
            iam_calls = [a.strip() for a in added if re.search(r"\baws\s+iam\s+(?:put|attach|create|update-assume)", a)]
            if iam_calls and not any(f.rule == "iam-grant-in-template" for f in found):
                out.append(Finding(1, c.path, "iam-grant-in-script", iam_calls[0]))
            exempt = exemptions(c, added)
            if exempt:
                out.append(Finding(3, c.path, "exemption-added", exempt[0]))
            out += _kv_findings(c)
            out += _secret_findings(c) if c.path not in policy.secret_lists else []
        loose = list(_not_readded(
            loosens, removed_loosen, str.strip, consume=True
        ))
        if c.status != "added" and not _is_node_test(c.path):
            passed = sum(map(_swallowed, code_lines(c.old_path or c.path, c.removed)), Counter[str]())
            for line in added:
                if _SWALLOW.search(line) and ("workflow" in names or _CHECK_CMD.search(line)):
                    if _swallowed(line) - passed:
                        loose.append(line)
                    passed -= _swallowed(line)  # each lets one line pass
        if loose:
            out.append(Finding(3, c.path, "check-skipped", loose[0].strip()))
    return dedupe(out)


def dedupe(findings: list[Finding]) -> list[Finding]:
    seen: set[tuple[int, str, str]] = set()
    out: list[Finding] = []
    for f in findings:
        if (f.line, f.path, f.rule) not in seen:
            seen.add((f.line, f.path, f.rule))
            out.append(f)
    return out


def lines_of(findings: Iterable[Finding]) -> list[int]:
    return sorted({f.line for f in findings})


_TRAILER = re.compile(r"^[ \t]*Red-line[ \t]*:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
#: A pull request's `Merge:` line, also as a list item, a quote or a heading.
_MERGE = re.compile(r"^[^\nA-Za-z]*Merge[*_`]*[ \t]*:[*_`]*(.*)$", re.IGNORECASE | re.MULTILINE)
_BY_ITSELF = re.compile(r"[\s*_`]*(?:auto|agent)", re.IGNORECASE)
_NAMED = re.compile(r"red[ -]lines?[ :]*((?:[1-5]\b(?:[\s,&+/]|and\b)*)+)", re.IGNORECASE)


def left_to_a_person(message: str) -> list[str]:
    """What each `Merge:` line says that leaves the merge to a person: every one that doesn't start with `auto` or
    `agent`."""
    return [said.strip() for said in cast("list[str]", _MERGE.findall(message)) if not _BY_ITSELF.match(said)]


def declared(message: str) -> set[int]:
    """The red lines that a change's own text says it is on: a `Red-line:` trailer, or a `Merge:` line that leaves
    the merge to a person (`Merge: owner, red line 1 (a new key)`). One that names no digit 1-5 counts as 3 (fail
    closed: the author said that somebody has to decide)."""
    out: set[int] = set()
    said: list[str] = _TRAILER.findall(message)
    said += [" ".join(_NAMED.findall(line)) for line in left_to_a_person(message)]
    for group in said:
        nums = {int(n) for n in re.findall(r"[1-5]", group)}
        out |= nums or {3}
    return out
