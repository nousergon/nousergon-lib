"""Refuse new generic modules in a private repository (console entry: ``nousergon-private-repo-check``).

Public by default: code that holds no private fact belongs in a public repository. This module
classifies tracked Python files and top-level GitHub Actions workflows as

* ``private`` -- the file is mostly private facts, or embeds one (an issue body, a personal email
  address, a credential value, an unfixed weakness);
* ``split``   -- logic plus a few named private settings that could be read from config;
* ``generic`` -- no rule matched.

``refuse_generic`` grades a change (the three-dot ``base...head`` set a pull request shows). A
Python module the change ADDS that classifies as generic is refused: it belongs in a public home.
A generic file the change only edits, renames, or that is a test or package marker, is a warning.
A reviewed exemption file at the head lets a module the rules cannot read as private (strategy
logic, for example) stay, with a written reason and a re-examination date.

Every deployment-specific fact is an INPUT, never a constant here:

* account IDs, bucket names and SSM parameter prefixes come from the operator's private
  environment registry, ``--environments``. Without it those three checks are skipped and the run
  says so: fewer facts can only make more files read as generic, so skipping never lets one through;
* registered resource names, organisation hostname suffixes and ruling authors come from
  ``--resource-catalog`` (a JSON file the private repository owns). Without it those three checks
  are skipped and the run says so;
* credential-shaped values are found by ``gitleaks`` with the library's packaged config.

Exit codes are the contract: 0 nothing refused, 1 at least one new generic module, 2 could not
grade (missing scanner, bad input file, unreachable merge base). Stdlib + ``pyyaml``.

Deterministic matching can miss implicit strategy, prose or an undocumented weakness, which is
what the exemption file is for; it can never prove a file private, only find named facts.
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from typing import cast

from nousergon_lib.cost_gate.grade import MergeBaseUnreachable, merge_base, resolve_root

CLASSES = ("private", "split", "generic")
WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
ASSIGNMENT = re.compile(r"^\s*(?:-\s+)?([A-Za-z_][A-Za-z_0-9.-]*)\s*[:=]")
MAX_SPLIT_SETTINGS = 8
TEST_FILE = re.compile(r"(?:^|/)(?:tests?/|test_[^/]*\.py$|[^/]*_test\.py$|conftest\.py$)")
DEFAULT_EXEMPTIONS = "governance/private-code-exemptions.json"
DEFAULT_PUBLIC_HOME = "a public repository"
_PACKAGE = Path(__file__).resolve().parent
DEFAULT_GITLEAKS_CONFIG = _PACKAGE / "egress" / "gitleaks-custom.toml"
CATALOG_KEYS = frozenset({"resource_names", "hostname_suffixes", "ruling_authors"})
_REEXAM = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Shapes that are private wherever they appear. Deployment values are matched in Facts below.
RULES = {
    "GitHub configuration secret reference": re.compile(r"\bsecrets\.(?!GITHUB_TOKEN\b)[A-Z][A-Z_0-9]+\b"),
    "Lambda log group": re.compile(r"(?<![\w/-])/aws/lambda/[A-Za-z0-9_.-]+"),
    "AWS resource name": re.compile(
        r"\b(?:FunctionName|StateMachineName|LogGroupName|RoleName|QueueName|StackName|TableName|"
        r"Bucket|RoleArn|Cluster|Service|TargetGroupName|RuleName|ScheduleName)['\"]?\s*[:=]\s*"
        r"""['"](?:[A-Za-z0-9_]+[-./])+[A-Za-z0-9_.-]+['"]"""
        r"|--(?:function-name|state-machine-name|log-group-name|role-name|queue-name|stack-name|"
        r"table-name|bucket|cluster|service|rule|group-name)(?:=|\s+)['\"]?[A-Za-z0-9_]+(?:[-./][A-Za-z0-9_]+)+",
        re.IGNORECASE,
    ),
    "AWS resource ARN": re.compile(r"\barn:(?:aws|aws-cn|aws-us-gov):[\w-]+:[\w-]*:(?:[0-9]{12})?:[\w./:-]+"),
    "EC2 instance ID": re.compile(r"\bi-[0-9a-f]{8,17}\b"),
    "AWS resource ID": re.compile(r"\b(?:subnet|vpc|sg|vol|snap|ami)-[0-9a-f]{8,17}\b"),
    "S3 bucket URI": re.compile(r"\bs3://(?!example[-./]|test[-./]|dummy[-./])[a-z0-9][a-z0-9.-]+"),
    "private network IP": re.compile(
        r"\b(?:10\.[0-9]{1,3}|172\.(?:1[6-9]|2[0-9]|3[01])|192\.168)(?:\.[0-9]{1,3}){2}\b"
    ),
    "private issue text": re.compile(r"\b(?:private|internal) issue (?:body|text)\s*[:=]\s*\S", re.IGNORECASE),
    "personal email address": re.compile(
        r"\b(?:[A-Z0-9._%+-]+)@(?:gmail\.com|icloud\.com|outlook\.com|yahoo\.com|proton(?:mail)?\.com)\b",
        re.IGNORECASE,
    ),
    "deployment home path": re.compile(
        r"/(?:Users|home)/(?!runner/|ubuntu/|ec2-user/|linuxbrew/|example/)[A-Za-z][\w-]*/"
    ),
    "unfixed security weakness": re.compile(
        r"\b(?:TODO|FIXME|known (?:issue|weakness))\b.{0,100}"
        r"\b(?:authentication bypass|live vulnerability|unfixed vulnerability|credential leak)\b",
        re.IGNORECASE,
    ),
}
# Managed-hosting suffixes whose hostnames name one deployment. Organisation domains are catalog input.
HOSTING_SUFFIXES = ("neon.tech", "compute.internal", "rds.amazonaws.com")
# A Tailscale MagicDNS name is <host>.<tailnet>.ts.net: only a host inside a named tailnet is a deployment.
# A bare <label>.ts.net (Tailscale's own site, a docs example) names no deployment.
TAILNET_SUFFIX = r"[a-z0-9-]+\.ts\.net"

# What a PUBLIC repository must not publish: the shapes above, minus documentation placeholders. This
# is their one home; the tests that scan this package and this repository read them from here. They
# are shapes, never a deployment's own names: a public pattern that spelled a name would publish it.
_PLACEHOLDER_NAME = r"(?!(?:example|test|dummy)(?![a-z0-9]))"
IDENTIFIER_SHAPES = {
    # AWS documents 123456789012; one repeated digit is no real account either. The last group of a
    # UUID is 12 characters too, and can be all digits.
    "account ID": re.compile(
        r"(?<![0-9A-Za-z.])(?<![0-9a-f]{4}-)(?!123456789012|210987654321|(\d)\1{11})\d{12}(?![0-9A-Za-z])"
    ),
    "S3 bucket ARN": re.compile(rf"\barn:aws[a-z-]*:s3:::{_PLACEHOLDER_NAME}[a-z0-9]"),
    "S3 bucket URI": re.compile(rf"(?!s3://(?:b|bucket|other-bucket|test|minio)(?![\w-])){RULES['S3 bucket URI'].pattern}"),
    "S3 bucket setting": re.compile(
        r"bucket(?:_?name)?['\"]?\s*(?::\s*(?:str|Final\[str\])\s*=|[:=])\s*['\"]?"
        rf"{_PLACEHOLDER_NAME}[a-z0-9][a-z0-9.]*-[a-z0-9.-]+",
        re.IGNORECASE,
    ),
    "EC2 instance ID": re.compile(rf"(?!i-0(?:123456789|abc1234)){RULES['EC2 instance ID'].pattern}"),
    "AWS resource ID": re.compile(rf"(?![a-z]+-0123456789){RULES['AWS resource ID'].pattern}"),
    # A path set on an ssm-named key, or a whole value that is a path prefix (`role: /team/`).
    "SSM parameter path": re.compile(
        rf"ssm[\w-]*['\"]?\s*(?::\s*(?:str|Final\[str\])\s*=|[:=])\s*['\"]?/{_PLACEHOLDER_NAME}[a-z][\w.-]*/"
        rf"|^\s*[\w-]+['\"]?:\s*['\"]?/{_PLACEHOLDER_NAME}[a-z][\w./-]*/['\"]?,?\s*(?:#.*)?$",
        re.IGNORECASE,
    ),
    "private network IP": RULES["private network IP"],
    "deployment hostname": re.compile(
        rf"\b[a-z0-9][a-z0-9.-]*\.(?:{'|'.join(map(re.escape, HOSTING_SUFFIXES))}|{TAILNET_SUFFIX})\b", re.IGNORECASE
    ),
}


def published_identifiers(text: str) -> list[tuple[int, str]]:
    """``(line, kind)`` of every deployment identifier in ``text``. The value is never returned."""
    return [
        (number, kind)
        for number, line in enumerate(text.splitlines(), 1)
        for kind, shape in IDENTIFIER_SHAPES.items()
        for _ in shape.finditer(line)
    ]


SETTING_RULES = {
    "prices or budgets": re.compile(
        r"(?:[A-Z0-9]+_)*(?:PRICE|PRICING|BUDGET|COST|SPEND|RATE).*"
        r"(?:USD|CENTS|MICROS|PER_TOKEN|PER_MILLION)(?:_[A-Z0-9]+)*"
        r"|(?:USD|CENTS|MICROS).*(?:PRICE|PRICING|BUDGET|COST|SPEND|RATE)"
    ),
    "trading strategy, positions, signals or performance": re.compile(
        r"(?:[A-Z0-9]+_)*(?:ENTRY|EXIT|SIGNAL|STOP_LOSS|TAKE_PROFIT|ORDER|POSITION|PORTFOLIO|ALPHA|CHAMPION|STRATEGY|"
        r"SHARPE|SORTINO|DRAWDOWN).*(?:THRESHOLD|WEIGHT|PCT|BPS|LIMIT|SIZING|RETURN|MODEL|LOOKBACK|"
        r"TICKERS|SYMBOLS|SHARPE|SORTINO|DRAWDOWN)(?:_[A-Z0-9]+)*"
    ),
    "vendor terms or customer data": re.compile(r"(?:VENDOR_(?:TERMS|DISCOUNT)|CUSTOMER_(?:NAME|EMAIL|LIST|ID))"),
    "deployment resource, hostname, IP or instance ID": re.compile(
        r"(?:[A-Z_0-9]+_)?(?:BUCKET(?:_NAME)?|QUEUE(?:_NAME|_URL)|TABLE_NAME|FUNCTION_NAME|ROLE_ARN|"
        r"SECRET_ARN|PARAMETER_NAME|LOG_GROUP(?:_NAME)?|STATE_MACHINE(?:_NAME)?|STACK_NAME|ROLE_NAME|"
        r"CLUSTER_NAME|SERVICE_NAME|RULE_NAME|SCHEDULE_NAME|TOPIC_NAME|HOSTNAME|INSTANCE_ID|SECURITY_GROUP_ID|"
        r"SUBNET_ID|VPC_ID)"
    ),
}
EXPERIMENT_MEASUREMENT = re.compile(
    r"(?:W[0-9]+_TARGET_(?:MEAN|T)|COST_PER_SIDE|(?:[A-Z_]+_)?(?:TARGET|BASELINE|OBSERVED)_(?:SHARPE|RETURN|ALPHA))"
)
EMBEDDED = frozenset({"private issue text", "personal email address", "unfixed security weakness", "credential value"})
_NEVER = re.compile(r"(?!)")


class InputError(ValueError):
    """An input file (registry, catalog or exemptions) is missing or malformed."""


def _alternatives(names: Iterable[str]) -> str:
    return "|".join(re.escape(name) for name in sorted(set(names), key=lambda n: (-len(n), n)))


@dataclass(frozen=True)
class Facts:
    """The deployment's private values, compiled to matchers. Empty fields match nothing."""

    account_ids: frozenset[str] = frozenset()
    bucket_names: frozenset[str] = frozenset()
    ssm_prefixes: frozenset[str] = frozenset()
    resource_names: frozenset[str] = frozenset()
    hostname_suffixes: frozenset[str] = frozenset()
    ruling_authors: frozenset[str] = frozenset()
    catalog_loaded: bool = False
    environment_loaded: bool = False

    def matchers(self) -> dict[str, re.Pattern[str]]:
        """Fact name -> pattern over one source line."""

        def pattern(names: Iterable[str], template: str, flags: int = 0) -> re.Pattern[str]:
            alts = _alternatives(names)
            return re.compile(template.format(alts), flags) if alts else _NEVER

        prefixes = (prefix.strip("/") for prefix in self.ssm_prefixes if prefix.strip("/"))
        # Bare names are matched only when they carry a hyphen: a one-word name is an ordinary word.
        resources = (name for name in self.resource_names if "-" in name)
        return {
            "account ID": pattern(self.account_ids, r"(?<!\d)(?:{})(?!\d)"),
            "deployment bucket name": pattern(self.bucket_names, r"(?<![\w-])(?:{})(?![\w-])"),
            "SSM parameter path or prefix": pattern(
                prefixes, r"(?<![\w/-])/(?:{})(?:/[A-Za-z0-9_.-]+)*(?:/|(?=['\"}}\s]|$))"
            ),
            "deployment hostname": re.compile(
                rf"\b[a-z0-9][a-z0-9.-]*\.(?:{_alternatives((*HOSTING_SUFFIXES, *self.hostname_suffixes))}"
                rf"|{TAILNET_SUFFIX})\b",
                re.IGNORECASE,
            ),
            "registered AWS resource name": pattern(resources, r"(?<![\w.-])(?:{})(?![\w.-])"),
            "private ruling": pattern(
                self.ruling_authors,
                r"\b(?:{})(?:'s|’s)?\s+(?:ruled|approved|decided|ruling|direction|exception|standing (?:limit|order))\b",
                re.IGNORECASE,
            ),
        }


def _string_list(doc: dict[str, object], key: str, where: str) -> frozenset[str]:
    value = doc.get(key, [])
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in cast(list[object], value)):
        raise InputError(f"{where}: {key} must be a list of non-empty strings")
    return frozenset(cast(list[str], value))


def environment_facts(registry: Path | None = None) -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    """Account IDs, bucket names and SSM prefixes of every environment in the registry."""
    import yaml

    if registry is None:
        raise InputError("no environment registry given: pass the operator's private registry file "
                         "(nousergon-lib ships no deployment values)")
    path = registry
    try:
        doc = cast(object, yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as exc:
        raise InputError(f"cannot read the environment registry {path}: {exc}") from None
    environments = cast(dict[str, object], doc).get("environments") if isinstance(doc, dict) else None
    if not isinstance(environments, dict) or not environments:
        raise InputError(f"{path}: expected an `environments` mapping")
    accounts: set[str] = set()
    buckets: set[str] = set()
    prefixes: set[str] = set()
    for name, entry in cast(dict[str, object], environments).items():
        if not isinstance(entry, dict):
            raise InputError(f"{path}: environment {name} must be a mapping")
        row = cast(dict[str, object], entry)
        account = row.get("account")
        if not isinstance(account, str) or not account.isdigit():
            raise InputError(f"{path}: environment {name} needs a numeric string `account`")
        accounts.add(account)
        for key, into in (("buckets", buckets), ("ssm_prefixes", prefixes)):
            values = row.get(key, {})
            if not isinstance(values, dict):
                raise InputError(f"{path}: environment {name}: {key} must be a mapping")
            into.update(str(value) for value in cast(dict[str, object], values).values())
    return frozenset(accounts), frozenset(buckets), frozenset(prefixes)


def load_facts(registry: Path | None = None, catalog: Path | None = None) -> Facts:
    """Build ``Facts`` from the environment registry and the optional resource catalog.

    The catalog is a JSON object with any of ``resource_names``, ``hostname_suffixes`` and
    ``ruling_authors``, each a list of strings. An unknown key is an error, so a typo cannot
    silently switch a check off.
    """
    loaded = registry is not None
    empty: frozenset[str] = frozenset()
    accounts, buckets, prefixes = environment_facts(registry) if registry is not None else (empty, empty, empty)
    if catalog is None:
        return Facts(accounts, buckets, prefixes, environment_loaded=loaded)
    try:
        doc = cast(object, json.loads(catalog.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise InputError(f"cannot read the resource catalog {catalog}: {exc}") from None
    if not isinstance(doc, dict):
        raise InputError(f"{catalog}: expected a JSON object")
    row = cast(dict[str, object], doc)
    unknown = sorted(set(row) - CATALOG_KEYS)
    if unknown:
        raise InputError(f"{catalog}: unknown keys {', '.join(unknown)}; expected {', '.join(sorted(CATALOG_KEYS))}")
    return Facts(
        accounts, buckets, prefixes,
        resource_names=_string_list(row, "resource_names", str(catalog)),
        hostname_suffixes=_string_list(row, "hostname_suffixes", str(catalog)),
        ruling_authors=_string_list(row, "ruling_authors", str(catalog)),
        catalog_loaded=True,
        environment_loaded=loaded,
    )


@dataclass(frozen=True, order=True)
class Finding:
    line: int
    fact: str
    setting: str = ""


def _executable(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"{name} is required on PATH")
    return path


def git(repo: Path, *args: str) -> str:
    """Run git in ``repo`` without a shell and return stdout."""
    return subprocess.check_output([_executable("git"), "-C", str(repo), *args], text=True, encoding="utf-8")


def source_inventory(root: Path, revision: str, paths_only: set[str] | None = None) -> dict[str, str]:
    """Python files and top-level workflows at ``revision`` (regular blobs only; no symlinks or gitlinks)."""
    entries = (entry.split("\t", 1) for entry in git(root, "ls-tree", "-rz", revision).split("\0") if entry)
    paths = sorted(
        path for metadata, path in entries
        if metadata.startswith(("100644 blob ", "100755 blob "))
        and (path.endswith(".py") or WORKFLOW.fullmatch(path))
        and (paths_only is None or path in paths_only)
    )
    selectors = "".join(f"{revision}:{path}\n" for path in paths)
    blobs = subprocess.run(
        [_executable("git"), "-C", str(root), "cat-file", "--batch"], input=selectors.encode(),
        capture_output=True, check=True,
    )
    stream = BytesIO(blobs.stdout)
    sources: dict[str, str] = {}
    for path in paths:
        _, kind, size = stream.readline().split()
        if kind != b"blob":
            raise ValueError(f"{path} is not a regular Git blob")
        sources[path] = stream.read(int(size)).decode("utf-8")
        if stream.read(1) != b"\n":
            raise ValueError(f"{path} has an incomplete Git blob")
    return sources


def credential_hits(sources: dict[str, str], config: Path | None = None) -> dict[str, set[int]]:
    """Lines gitleaks flags as credential-shaped, per path. Values are redacted and never kept."""
    if not sources:
        return {}
    config = config or DEFAULT_GITLEAKS_CONFIG
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        scan = work / "sources"
        report = work / "findings.json"
        for path, source in sources.items():
            file = scan / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(source, encoding="utf-8")
        proc = subprocess.run(
            [_executable("gitleaks"), "dir", "--config", str(config.resolve()), "--redact=100", "--no-banner",
             "--report-format", "json", "--report-path", str(report), "--exit-code", "10", str(scan)],
            capture_output=True, check=False,
        )
        if proc.returncode not in (0, 10) or not report.is_file():
            raise RuntimeError(f"gitleaks classification failed (exit {proc.returncode})")
        findings: dict[str, set[int]] = {}
        for finding in cast(list[dict[str, object]], json.loads(report.read_text(encoding="utf-8"))):
            path = Path(str(finding["File"])).relative_to(scan).as_posix()
            findings.setdefault(path, set()).add(int(cast(int, finding["StartLine"])))
        return findings


def _python_settings(path: str, source: str) -> tuple[dict[int, str], dict[int, str], bool, bool]:
    """Per-line setting names, literal-setting lines, whether the source parsed, and whether it has logic."""
    constants: dict[int, str] = {}
    literal_settings: dict[int, str] = {}
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError:
        return constants, literal_settings, False, False
    has_logic = any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Call, ast.ClassDef)) for node in ast.walk(tree)
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if node.value is None:
            continue
        names = [target.id for target in targets if isinstance(target, ast.Name)]
        if not names:
            continue
        if isinstance(node.value, (ast.Constant, ast.Dict, ast.List, ast.Tuple, ast.Set, ast.JoinedStr)):
            for line in range(node.lineno, (node.end_lineno or node.lineno) + 1):
                constants[line] = names[0]
            value = node.value
            if not isinstance(value, ast.Constant) or (
                value.value is not None and value.value != "" and not isinstance(value.value, bool)
            ):
                literal_settings[node.lineno] = names[0]
    return constants, literal_settings, True, has_logic


def private_findings(
    path: str, source: str, facts: Facts, secrets: Iterable[int] = (),
) -> tuple[str, list[Finding], bool]:
    """``(classification, findings, parsed)`` for one file. Findings name facts and settings, never values."""
    if path.endswith(".py"):
        constants, literal_settings, structured, has_logic = _python_settings(path, source)
    else:
        constants, literal_settings, structured = {}, {}, True
        has_logic = bool(re.search(r"^\s*(?:uses|run):", source, re.MULTILINE))
    workflow_settings = {
        number: match[1]
        for number, line in enumerate(source.splitlines(), 1)
        if WORKFLOW.fullmatch(path) and (match := ASSIGNMENT.match(line))
    }
    constants.update(workflow_settings)
    findings = {Finding(line, "credential value") for line in secrets}
    rules = {**RULES, **facts.matchers()}
    for number, line in enumerate(source.splitlines(), 1):
        setting = constants.get(number, "")
        for fact, pattern in rules.items():
            if pattern.search(line):
                findings.add(Finding(number, fact, "" if fact in EMBEDDED else setting))
        if number in literal_settings or (number in workflow_settings and re.search(r":\s*[\d'\"\[]", line)):
            for fact, pattern in SETTING_RULES.items():
                if pattern.fullmatch(setting.upper()):
                    findings.add(Finding(number, fact, setting))
            if path.startswith("experiments/") and EXPERIMENT_MEASUREMENT.fullmatch(setting.upper()):
                findings.add(Finding(number, "experiment strategy or performance measurement", setting))
    if not findings:
        return "generic", [], structured
    settings = {finding.setting or f"L{finding.line}" for finding in findings}
    embedded = any(finding.fact in EMBEDDED for finding in findings)
    classification = "split" if has_logic and not embedded and len(settings) <= MAX_SPLIT_SETTINGS else "private"
    return classification, sorted(findings), structured


def classify_sources(
    sources: dict[str, str], facts: Facts, gitleaks_config: Path | None = None,
) -> dict[str, str]:
    """Path -> classification for a set of sources (for example ``source_inventory`` of a tree)."""
    secrets = credential_hits(sources, gitleaks_config)
    return {path: private_findings(path, text, facts, secrets.get(path, ()))[0] for path, text in sources.items()}


def load_exemptions(root: Path, head: str, path: str = DEFAULT_EXEMPTIONS) -> dict[str, dict[str, str]]:
    """Reviewed exemptions at ``head``. A malformed or stale entry raises, so the list cannot rot."""
    tracked = set(git(root, "ls-tree", "-r", "--name-only", head).splitlines())
    if path not in tracked:
        return {}
    try:
        data = cast(object, json.loads(git(root, "show", f"{head}:{path}")))
    except json.JSONDecodeError as exc:
        raise InputError(f"{path}: {exc}") from None
    if not isinstance(data, dict):
        raise InputError(f"{path}: expected an object of path -> {{reason, reexam}}")
    out: dict[str, dict[str, str]] = {}
    for exempt, entry in cast(dict[str, object], data).items():
        if not isinstance(entry, dict):
            raise InputError(f"{path}: {exempt}: expected {{reason, reexam}}")
        row = cast(dict[str, object], entry)
        reason, reexam = row.get("reason"), row.get("reexam")
        if not isinstance(reason, str) or not reason.strip():
            raise InputError(f"{path}: {exempt}: a written reason is required")
        if not isinstance(reexam, str) or not _REEXAM.match(reexam):
            raise InputError(f"{path}: {exempt}: reexam must be YYYY-MM-DD")
        if exempt not in tracked:
            raise InputError(f"{path}: {exempt} no longer exists; remove its stale exemption")
        out[exempt] = {"reason": reason, "reexam": reexam}
    return out


@dataclass(frozen=True)
class GenericChanges:
    refused: list[str]
    warned: list[str]
    exempted: list[str] = field(default_factory=lambda: [])


def changed_paths(root: Path, base: str, head: str, diff_filter: str) -> list[str]:
    """Paths ``head`` changed since its merge base with ``base`` (the PR's three-dot set), renames detected."""
    fork = merge_base(base, head, root)
    if fork is None:
        raise MergeBaseUnreachable(
            f"no merge base between {base!r} and {head!r}; fetch the base with history (fetch-depth: 0)"
        )
    out = git(root, "diff", "--name-only", "-z", f"--diff-filter={diff_filter}", "-M", fork, head)
    return [path for path in out.split("\0") if path]


def refuse_generic(
    root: Path, base: str, head: str, facts: Facts,
    exemptions: str = DEFAULT_EXEMPTIONS, gitleaks_config: Path | None = None,
) -> GenericChanges:
    """Refuse generic Python modules ``base...head`` adds; warn on the generic files it only changes.

    A rename is a move, not new code, so rename detection keeps it out of the added set.
    Tests and package markers ship with the module they cover, so they are warned, never refused.
    """
    head = git(root, "rev-parse", "--verify", "--end-of-options", f"{head}^{{commit}}").strip()
    base = git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    added = set(changed_paths(root, base, head, "A"))
    sources = source_inventory(root, head, set(changed_paths(root, base, head, "ACMRT")))
    if not sources:
        return GenericChanges([], [])
    generic = [path for path, kind in classify_sources(sources, facts, gitleaks_config).items() if kind == "generic"]
    new = [
        path for path in generic
        if path in added and path.endswith(".py") and not TEST_FILE.search(path) and Path(path).name != "__init__.py"
    ]
    reviewed = load_exemptions(root, head, exemptions)
    return GenericChanges(
        [path for path in new if path not in reviewed],
        [path for path in generic if path not in new],
        [path for path in new if path in reviewed],
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="nousergon-private-repo-check",
        description="Refuse generic Python modules a change adds to a private repository; warn on edited ones.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="the checkout to grade (default: cwd)")
    parser.add_argument("--base", default="origin/main", help="the PR's base ref (default: origin/main)")
    parser.add_argument("--head", default="HEAD", help="the PR's head ref (default: HEAD)")
    parser.add_argument("--resource-catalog", type=Path,
                        help="JSON of resource_names, hostname_suffixes and ruling_authors; omitted, those are skipped")
    parser.add_argument("--environments", type=Path,
                        help="the operator's environment registry, for account IDs, buckets and SSM prefixes; "
                             "omitted, those are skipped")
    parser.add_argument("--exemptions", default=DEFAULT_EXEMPTIONS,
                        help=f"reviewed exemptions file, read at --head (default: {DEFAULT_EXEMPTIONS})")
    parser.add_argument("--gitleaks-config", type=Path, help="gitleaks config (default: the packaged fleet config)")
    parser.add_argument("--public-home", default=DEFAULT_PUBLIC_HOME,
                        help="where generic code belongs, named in each refusal")
    args = parser.parse_args(argv)
    try:
        root = resolve_root(args.root)
        facts = load_facts(args.environments, args.resource_catalog)
        if not facts.environment_loaded:
            print("::notice::private-repo-check: no --environments given, so account IDs, bucket names "
                  "and SSM prefixes were not checked")
        if not facts.catalog_loaded:
            print("::notice::private-repo-check: no --resource-catalog given, so registered resource names, "
                  "organisation hostnames and ruling authors were not checked")
        changes = refuse_generic(root, args.base, args.head, facts, args.exemptions, args.gitleaks_config)
    except (InputError, RuntimeError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"::error::private-repo-check could not grade: {exc}")
        return 2
    for path in changes.refused:
        print(f"::error file={path}::{path} is a new generic module: it holds no private fact, "
              f"so it belongs in {args.public_home}, not in this private repo")
    for path in changes.warned:
        print(f"::warning file={path}::{path} is generic: its public home is {args.public_home}")
    for path in changes.exempted:
        print(f"::notice file={path}::{path} reads as generic but is exempted in {args.exemptions}")
    print(json.dumps({"check": "private-repo-check", "base": args.base, "head": args.head,
                      "refused": len(changes.refused), "warned": len(changes.warned),
                      "exempted": len(changes.exempted), "catalog": facts.catalog_loaded}, sort_keys=True))
    return int(bool(changes.refused))


if __name__ == "__main__":
    sys.exit(main())
