"""Which red lines a change is on, read from what it changes.

A deterministic reading of a diff against five red lines. No model call. Each rule is a fixed pattern
over the patch (added and removed lines) or, for IAM and alarm JSON, over both parsed versions:

1. access widening (an IAM/trust statement that allows more, a removed Deny, a new token scope or
   secret reference in a workflow, an IAM grant in a template);
2. trading risk limits and position sizing;
3. removing or loosening a check, alarm, limit, hold or approval step;
4. deleting production data in a way that cannot be undone;
5. raising a budget or spend limit.

Adding or tightening a guard, rewording prose, registry status rows, regenerated files and comments are
not red lines. Where content cannot be graded the classifier FAILS CLOSED: the change is put on a red
line and the finding says why (an unreadable diff, an IAM document using ``Not*`` keys, or the guard
code itself, whose loosening a diff rule cannot tell from tightening).

Which paths are guard code, the authority card, trading configuration, generated files, decommission
manifests and infrastructure templates is the caller's :class:`~nousergon_lib.redline.policy.RedLinePolicy`.

Known limits (best in class would be a semantic diff per file type; this is not that, and says so): a
loosening hidden in ordinary code logic (an edited ``if`` in a module that is not a check script) is not
detected; that is what CI's tests and an independent review at the exact head are for. Adding a paid
service is not detected unless it adds a budget key.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal, Protocol, cast

from nousergon_lib.redline.policy import RedLinePolicy

RED_LINES = {
    1: "access widening",
    2: "trading risk or position sizing",
    3: "removing or loosening a check, alarm, limit, hold or approval step",
    4: "an irreversible delete",
    5: "raising a budget or spend limit",
}

DOC_SUFFIXES = (".md", ".rst")
#: Templates and scripts where an added ARN, action or principal is an access grant.
TEMPLATE_SUFFIXES = (".yaml", ".yml", ".tf", ".hcl", ".json", ".sh", ".template")
OPAQUE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".pdf", ".woff", ".woff2")


@dataclass(frozen=True)
class Finding:
    line: int
    path: str
    rule: str
    detail: str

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
    if suffix in (".js", ".ts", ".tsx", ".go", ".java", ".jsonc"):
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
    p = PurePosixPath(path)
    return "tests" in p.parts or p.name.startswith("test_") or p.name.endswith("_test.py") or p.name == "conftest.py"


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


_BOOL = {"true": True, "false": False, "yes": True, "no": False, "on": True, "off": False}
LIMIT_UP = {"max", "maximum", "limit", "limits", "cap", "ceiling", "quota", "allowance", "headroom", "burst"}
LIMIT_DOWN = {"min", "minimum", "floor"}
LIMIT_ANY = {"threshold", "tolerance", "grace"}
#: A duration is not a limit on access or spend (`CLAUDE_CREDIT_MAX_AGE_SECONDS`, `BUDGET_IDLE_SECONDS`).
TIME = {"seconds", "secs", "sec", "s", "ms", "minutes", "mins", "hours", "days", "age", "ttl", "timeout", "interval",
        "delay", "sleep", "period"}
BUDGET = {"budget", "budgets", "spend", "usd", "dollars", "credit", "cost"}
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


def _template_findings(c: Change) -> list[Finding]:
    """An infrastructure tree's templates and scripts (not its tests); a grant in its other code is
    the general ``iam-grant-in-script`` rule's, which this class turns off."""
    if is_test(c.path) or not c.path.endswith(TEMPLATE_SUFFIXES):
        return []
    hits = [ln.strip() for ln in code_lines(c.path, c.added) if _IAM_LINE.search(ln)]
    return [Finding(1, c.path, "iam-grant-in-template", hits[0])] if hits else []


# ---------------------------------------------------------------------------
# Workflows, alarms, tests, checks, deletes
# ---------------------------------------------------------------------------

_WRITE_SCOPE = re.compile(r"^\s*(?:permissions\s*:\s*write-all|[a-z-]+\s*:\s*write)\s*$")
_SECRET = re.compile(r"secrets\.([A-Za-z_][A-Za-z0-9_]*)|secrets\s*:\s*inherit")
_LOOSEN = re.compile(
    r"pytest\.mark\.(?:skip|skipif|xfail)\b|pytest\.skip\(|unittest\.skip|--no-verify\b|--exit-zero\b"
    r"|continue-on-error\s*:\s*true|allow_failure|^\s*paths-ignore\s*:")
#: `|| true` and `set +e` are ordinary best-effort shell; they loosen a check only on a check's line
#: or in a workflow.
_SWALLOW = re.compile(r"\|\|\s*(?:true|:)\s*$|\|\|\s*true\b|^\s*set \+e\b")
_CHECK_CMD = re.compile(r"pytest|ruff|pyright|mypy|gitleaks|\bchecks?\b|\bcheck[-_]|lint|verify|\btest")
#: `actions/checkout` fetches the tree; it checks nothing, so a condition on it skips no guard.
_CHECKOUT = re.compile(r"actions/checkout@")
_EXEMPT_NAME = re.compile(r"allow-?list|exempt|grandfather|waiver|carve-?out", re.IGNORECASE)
CONFIG_SUFFIXES = (".json", ".yaml", ".yml", ".toml")
_EXEMPT_LINE = re.compile(r"grandfather|exempt|allow-?list|carve-?out|waive|bypass", re.IGNORECASE)
_CHECK_SCRIPT = re.compile(r"^(?:check|lint|gate|guard|verify|validate)[_-]|[_-](?:check|gate|guard|lint)\.py$")
_GUARD_STMT = re.compile(r"\b(?:raise|sys\.exit|assert|return\s+(?:False|1)\b|exit\s+[1-9]|fail|refuse)")
_DELETE = re.compile(
    r"\bdelete-(?:bucket|objects?|table|stack|db-instance|db-cluster|secret|parameters?|function|role"
    r"|role-policy|policy|alarms|log-group|repository|snapshot|user|cluster|backup)\b|\bs3\s+(?:rm|rb)\b"
    r"|\bs3api\s+delete|(?<!:)\bDelete(?:Bucket|Objects?|Table|Secret|DBInstance|LogGroup|Stack)\b"
    r"|\.delete_(?:bucket|objects?|table|secret|stack|db_instance|log_group|parameters?)\("
    r"|\bDROP\s+(?:TABLE|SCHEMA|DATABASE)\b|\bTRUNCATE\b|\bDELETE\s+FROM\s+[\w.\"]+\s*(?:;|[\"']|$)|terminate[-_]instances"
    r"|\bpush\s+(?:--force|-f)\b|force_destroy|\bsync\b.*\s--delete\b")


#: An added `if:` skips the step or job it sits on, so it is red line 3 only when that step or job is a
#: guard: in the words of :data:`_GUARD_PATH`, running a check :data:`_CHECK_CMD` names, or labelled
#: with a context the policy's ``required_contexts`` name. `success()` is the condition
#: GitHub already applies, so a condition equal to it skips nothing anywhere. Removing or tightening a
#: condition stays graded as it was: the line shows up as `workflow-line-removed`, and `|| true` or
#: `continue-on-error` on a check as `check-skipped`.
_NO_SKIP_CONDITION = re.compile(r"^\s*(?:-\s*)?if\s*:\s*(?:\$\{\{\s*)?success\(\s*\)\s*(?:\}\})?\s*(?:#.*)?$",
                                re.IGNORECASE)
#: A key line of a workflow, with its list dash if it has one: the key, and its column either way
#: (`- name:` sits two columns right of its `-`).
_KEY = re.compile(r"^\s*(?:-\s+)?([A-Za-z_][\w-]*)\s*:")
_IF = re.compile(r"^\s*(?:-\s*)?if\s*:")


def _guard_line(line: str, labels: list[str]) -> bool:
    """A step or job line that is a guard: in a guard's words (:data:`_GUARD_PATH`), or naming a check to
    run or call (:data:`_CHECK_CMD`) in a `run:` or `uses:`. A `name:` holds by the ruleset's exact
    label in ``labels`` or a guard word in it; an `if:` says nothing about what its own step guards, or
    `success()` could never clear a guard."""
    if _KEY.match(line) is None:
        return False
    name, _, value = line.strip().partition(":")
    if name == "if":
        return False
    if name == "name":
        return _GUARD_PATH.search(value) is not None or value.strip().strip("'\"") in labels
    if _CHECKOUT.search(value) is not None:
        return False
    return _GUARD_PATH.search(value) is not None or _CHECK_CMD.search(value) is not None


class _YamlMark(Protocol):
    """Where a node starts or ends: its 0-based line and its column."""

    line: int
    column: int


class _YamlNode(Protocol):
    """What this module reads of a composed PyYAML node: where it sits, its `value` (its children, or a
    scalar's text) and a scalar's `style`. PyYAML ships no type information, so the module is cast to
    `_YamlParser` and each node to this, once, before either is read."""

    value: object
    style: object
    start_mark: _YamlMark
    end_mark: _YamlMark


class _YamlLoader(Protocol):
    """A PyYAML parser, read to its end: the stream's end is the one state only a complete read reaches."""

    def check_event(self) -> bool: ...

    def get_event(self) -> object: ...

    def dispose(self) -> None: ...


class _YamlParser(Protocol):
    """The PyYAML names this module reads, typed: the loader, its error, the node classes it tells
    apart, and `compose`. An `isinstance` check against a node class narrows an untyped node."""

    YAMLError: type[Exception]
    SafeLoader: Callable[[str], _YamlLoader]
    SequenceNode: type[_YamlNode]
    MappingNode: type[_YamlNode]
    ScalarNode: type[_YamlNode]

    def compose(self, stream: str, *, Loader: Callable[[str], _YamlLoader]) -> _YamlNode: ...


#: A line of a workflow as YAML places it, one of: `key` (a mapping key, with its column and name),
#: `item` (the `- ` that opens a step or a job), `text` (inside a `run: |` body, which YAML does not
#: read as workflow keys), `blank` (YAML placed nothing there: a comment, an empty line).
_YamlLine = tuple[str, int, str]


class _Yaml:
    """The parts of PyYAML this module reads, typed, so no untyped value leaves it."""

    def __init__(self, text: str) -> None:
        import yaml
        self._yaml = yaml
        self.text = text

    def events_read_to_end(self) -> bool:
        """Whether the parser reaches the stream's end. An error is raised only when the parser reaches
        it, and `compose` checks the boundary before building: a file whose last lines break it composes
        to nothing without saying so. So the events are drained first."""
        parse = cast(_YamlParser, self._yaml)
        loader = parse.SafeLoader(self.text)
        try:
            while loader.check_event():
                loader.get_event()
        except parse.YAMLError:
            return False
        finally:
            loader.dispose()
        return True

    def placed(self) -> list[tuple[int, str, int, str]] | None:
        """(line, kind, column, key) for each line YAML places something on: a mapping key, the `- ` of a
        step or a job, a line of a `run: |` body. None: not a workflow document."""
        parse = cast(_YamlParser, self._yaml)
        try:
            root = parse.compose(self.text, Loader=parse.SafeLoader)
        except parse.YAMLError:
            return None
        head = self.text.splitlines()
        placed: list[tuple[int, str, int, str]] = []
        _yaml_placed(parse, root, head, placed, ends_in_newline=self.text.endswith("\n"))
        return placed


def _yaml_placed(parse: _YamlParser, node: _YamlNode, head: list[str],
                 placed: list[tuple[int, str, int, str]], *, ends_in_newline: bool) -> None:
    """Add what YAML places on each line to ``placed``, walking this node and its children."""
    if isinstance(node, parse.SequenceNode):
        for item in cast(list[_YamlNode], node.value):
            mark = item.start_mark
            if mark.line < len(head) and head[mark.line].lstrip().startswith("-"):
                placed.append((mark.line, "item", mark.column, ""))  # a step or a job opens here
            _yaml_placed(parse, item, head, placed, ends_in_newline=ends_in_newline)
    elif isinstance(node, parse.MappingNode):
        for key, value in cast(list[tuple[_YamlNode, _YamlNode]], node.value):
            mark = key.start_mark
            placed.append((mark.line, "key", mark.column, str(key.value)))
            _yaml_placed(parse, value, head, placed, ends_in_newline=ends_in_newline)
    elif isinstance(node, parse.ScalarNode) and node.style in ("|", ">"):
        body_end = node.end_mark.line if ends_in_newline else node.end_mark.line - 1
        placed.extend((line, "text", 0, "") for line in range(node.start_mark.line + 1, body_end))


def _yaml_lines(text: str) -> list[_YamlLine] | None:
    """Every line of a workflow's whole text, marked with the structure YAML gives it, ``None`` when the
    text cannot be read to its end — a text that does not parse may be a workflow with a mistake or a
    read cut short mid-step, and neither gets a verdict about a condition. A line YAML placed nothing on
    (a comment, an empty line) is part of whatever is around it."""
    if not text or not text.endswith("\n"):
        return None
    read = _Yaml(text)
    if not read.events_read_to_end():
        return None
    placed = read.placed()
    if placed is None:
        return None
    lines: list[_YamlLine] = [("blank", 0, "")] * len(text.splitlines())
    for line, kind, column, key in placed:
        if line < len(lines):
            lines[line] = (kind, column, key)
    out: list[_YamlLine] = []
    last: _YamlLine = ("blank", 0, "")
    for line in lines:
        last = last if line[0] == "blank" else line
        out.append(last)
    return out


def _block_bounds(line: int, yaml_lines: list[_YamlLine]) -> tuple[int, int]:
    """The lines of the step or job the key on (0-based) ``line`` is in, as YAML indents them: from the
    `- ` that opens its item (a step) or the key that opens it (a job), to the next item or the next key
    less indented than the block's outermost key."""
    top = yaml_lines[line][1]
    start = line
    while start > 0:
        kind, column, _ = yaml_lines[start - 1]
        if kind == "item" or (kind == "key" and column < top):
            break
        top = min(top, column) if kind == "key" else top
        start -= 1
    end = line + 1
    while end < len(yaml_lines):
        kind, column, _ = yaml_lines[end]
        if kind == "item" or (kind == "key" and column < top):
            break
        end += 1
    return start, end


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
    """Judge the patch's added conditions using the whole workflow to locate their guards."""
    if read is None or (yaml_lines := _yaml_lines(read)) is None:
        # The conditions are visible in the diff, but their block cannot be determined.
        return [ln.strip() for ln in c.added if _IF.match(ln) and not _NO_SKIP_CONDITION.match(ln)]
    added_numbers = _added_new_line_numbers(c.patch or "")
    lines = read.splitlines()
    out: list[str] = []
    for number, raw in enumerate(lines):
        if number not in added_numbers or not _IF.match(raw) or _NO_SKIP_CONDITION.match(raw):
            continue
        kind, own, _ = yaml_lines[number]
        if kind == "text":
            continue  # a line in a `run: |` body is the script's, and skips no step
        start, end = _block_bounds(number, yaml_lines)
        keys = [at for at in range(start, end) if yaml_lines[at][0] == "key"]
        if own > min(yaml_lines[at][1] for at in keys):
            continue  # under `with:` or `matrix:`: an input's condition, not the step's own
        if any(_guard_line(lines[at], labels) for at in keys):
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
        gone = [r.strip() for r in _removed_code(c)
                if not re.match(r"^\s*-?\s*(?:name|run-name|description)\s*:", r)]
        if gone:
            out.append(Finding(3, c.path, "workflow-line-removed", gone[0]))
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


def _trading(c: Change, scope: Scope) -> list[Finding]:
    changed = c.status != "removed" and (code_lines(c.path, c.added) or code_lines(c.path, c.removed))
    return [Finding(2, c.path, "trading-config", "changes trading configuration")] if changed else []


def _check_script(c: Change, scope: Scope) -> list[Finding]:
    gone = [r.strip() for r in _removed_code(c) if _GUARD_STMT.search(r)] if c.status != "removed" else []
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
             or p.lower().endswith(OPAQUE_SUFFIXES)),
    PathRule("decommission", (4,), "a decommission manifest deletes components", kind="whole",
             spares_removal=True, match=lambda p, s: p.startswith(tuple(s.policy.decommission))),
    PathRule("iam-policy", (1,), "an IAM document: its change may widen access", match=lambda p, s: _is_iam_json(p),
             grade=lambda c, s: _iam_findings(c), after="stop"),
    PathRule("workflow", (1, 3), "a workflow: its change may skip a check or grant a token",
             match=lambda p, s: is_workflow(p), grade=lambda c, s: _workflow_findings(c, list(s.policy.required_contexts))),
    PathRule("alarm", (3,), "an alarm: its change may loosen it", after="stop",
             match=lambda p, s: "/cloudwatch/alarms/" in f"/{p}" and p.endswith(".json"),
             grade=lambda c, s: _alarm_findings(c)),
    PathRule("template", (1,), "an infrastructure tree: its change may grant access",
             match=lambda p, s: p.startswith(tuple(s.policy.template_roots)), grade=lambda c, s: _template_findings(c)),
    PathRule("trading-config", (2,), "trading configuration", after="stop-if-found", grade=_trading,
             match=lambda p, s: p.startswith(tuple(s.policy.trading_paths.get(s.repo, ())))),
    PathRule("check-script", (3,), "a check script: its change may remove a check", tests=False,
             match=lambda p, s: bool(_CHECK_SCRIPT.search(PurePosixPath(p).name)), grade=_check_script),
    PathRule("exemption-list", (3,), "an exemption list: an added entry exempts something", tests=False,
             match=lambda p, s: bool(_EXEMPT_NAME.search(PurePosixPath(p).name)), grade=_exemption_list),
)


def _matches(rule: PathRule, path: str, paths: list[str], scope: Scope) -> str | None:
    """The path ``rule`` matches (``paths`` with a rename's old path when the rule reads it), or None."""
    if not rule.tests and is_test(path):
        return None
    return next((p for p in (paths if rule.renames else [path]) if rule.match(p, scope)), None)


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


def _actual(c: Change, scope: Scope) -> tuple[list[Finding], set[str], bool]:
    """The ``actual`` evaluator of :data:`PATH_RULES` on one changed file: its findings, the classes it
    is in, and whether the general content rules run on it."""
    paths = [p for p in (c.path, c.old_path) if p]
    matched = [(rule, hit) for rule in PATH_RULES if (hit := _matches(rule, c.path, paths, scope)) is not None]
    for rule, hit in matched:
        if rule.kind == "skip":
            return [], {rule.name}, False
        if rule.kind == "whole" and not (rule.spares_removal and c.status == "removed"):
            return [Finding(line, c.path, rule.name, _detail(rule, hit)) for line in rule.lines], {rule.name}, False
        if rule.kind == "whole" and rule.spares_removal:
            return [], {rule.name}, False
    if c.patch is None and c.status != "removed":
        return [Finding(3, c.path, "unreadable", "no readable diff (binary or too large): fail closed")], set(), False
    out: list[Finding] = []
    names: set[str] = set()
    for rule, _ in matched:
        found = rule.grade(c, scope) if rule.grade else []
        out += found
        names.add(rule.name)
        if rule.after == "stop" or (rule.after == "stop-if-found" and found):
            return out, names, False
    return out, names, c.status != "removed"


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
        line.strip() for c in changes if not is_doc(c.old_path or c.path)
        for line in code_lines(c.old_path or c.path, c.removed) if _LOOSEN.search(line)
    )
    for c in changes:
        found, names, content = _actual(c, scope)
        out += found
        if not content:
            continue
        added = code_lines(c.path, c.added)
        if not is_test(c.path):
            dels = [a.strip() for a in added if _DELETE.search(a)]
            if dels:
                out.append(Finding(4, c.path, "irreversible-delete", dels[0]))
            iam_calls = [a.strip() for a in added if re.search(r"\baws\s+iam\s+(?:put|attach|create|update-assume)", a)]
            if iam_calls and "template" not in names:
                out.append(Finding(1, c.path, "iam-grant-in-script", iam_calls[0]))
            exempt = exemptions(c, added)
            if exempt:
                out.append(Finding(3, c.path, "exemption-added", exempt[0]))
            out += _kv_findings(c)
        loose = list(_not_readded(
            (a for a in added if _LOOSEN.search(a)), removed_loosen, str.strip, consume=True
        ))
        if c.status != "added":
            loose.extend(a for a in added if _SWALLOW.search(a) and ("workflow" in names or _CHECK_CMD.search(a)))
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


def declared(message: str) -> set[int]:
    """Red lines a `Red-line:` trailer declares. A trailer naming no digit 1-5 counts as 3 (fail
    closed: the author said it is on a red line)."""
    out: set[int] = set()
    for group in _TRAILER.findall(message):
        nums = {int(n) for n in re.findall(r"[1-5]", group)}
        out |= nums or {3}
    return out

