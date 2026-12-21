"""Failure prevented: this public repository publishes a deployment's private facts.

A data file under the package also ships in every wheel. The environment registry and the
transparency inventory both reached PyPI that way until they became files the operator supplies.
The shapes come from ``nousergon_lib.private_repo_check``, their one home; a finding names the file,
line and kind, never the value.
"""

from __future__ import annotations

import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

import nousergon_lib
from nousergon_lib.private_repo_check import published_identifiers

PACKAGE = Path(nousergon_lib.__file__).resolve().parent
ROOT = Path(__file__).resolve().parent.parent

#: Package versions and hashes; redacted historical findings; the shapes' own examples.
SKIP = frozenset(
    {"uv.lock", ".gitleaks-baseline.json", "tests/test_private_repo_check.py", "tests/test_published_identifiers.py"}
)
#: Functional values in code whose consumers must first read them from private config, counted when
#: this scan landed. A ceiling per file and kind: lower it with each fix, never raise it.
CEILING: Counter[tuple[str, str]] = Counter(
    {
        (".github/workflows/changelog.yml", "account ID"): 1,
        ("scripts/hardcoded_env_refs.py", "account ID"): 1,
        ("src/nousergon_lib/decision_capture.py", "S3 bucket setting"): 1,
        ("src/nousergon_lib/dispatch_lease.py", "S3 bucket setting"): 1,
        ("src/nousergon_lib/fleet_check_result.py", "S3 bucket setting"): 1,
        ("src/nousergon_lib/flow_doctor_fleet.py", "SSM parameter path"): 6,
        ("src/nousergon_lib/github_app.py", "SSM parameter path"): 1,
        ("src/nousergon_lib/health.py", "S3 bucket setting"): 1,
        ("src/nousergon_lib/pipeline_status/completion_marker.py", "S3 bucket setting"): 1,
        ("src/nousergon_lib/pipeline_status/coverage.py", "S3 bucket setting"): 2,
        ("src/nousergon_lib/pipeline_status/registry.py", "S3 bucket URI"): 2,
        ("src/nousergon_lib/quant/stats/trial_accumulator.py", "S3 bucket setting"): 1,
        ("src/nousergon_lib/rag/parquet_mirror.py", "S3 bucket setting"): 1,
    }
)


def test_no_packaged_data_file_publishes_a_deployment_identifier() -> None:
    files = [
        path
        for path in PACKAGE.rglob("*")
        if path.is_file() and path.suffix not in {".py", ".pyc", ".pyi"} and "__pycache__" not in path.parts
    ]
    assert files, "the package's data files were not found, so nothing was checked"
    found = {
        str(path.relative_to(PACKAGE)): findings
        for path in files
        if (findings := published_identifiers(path.read_text(encoding="utf-8")))
    }
    assert not found, f"packaged data publishes private facts; let the caller supply them: {found}"


def test_no_tracked_file_publishes_a_new_deployment_identifier() -> None:
    git = shutil.which("git")
    assert git, "git is required to list the published files"
    listed = subprocess.run([git, "ls-files", "-z"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
    found: dict[tuple[str, str], list[int]] = {}
    for name in filter(None, listed.split("\0")):
        path = ROOT / name
        if name in SKIP or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for line, kind in published_identifiers(text):
            found.setdefault((name, kind), []).append(line)
    new = [
        f"{name} lines {lines}: {kind} ({len(lines)}, ceiling {CEILING[name, kind]})"
        for (name, kind), lines in sorted(found.items())
        if len(lines) > CEILING[name, kind]
    ]
    assert not new, (
        "deployment identifiers in a public repository; take the value from the caller's private config, "
        "or use a documentation placeholder such as 123456789012 or s3://example-bucket:\n" + "\n".join(new)
    )


@pytest.mark.parametrize(
    ("text", "kinds"),
    [
        ("arn:aws:sns:us-east-1:987654321098:alerts", ["account ID"]),
        ("987654321098.dkr.ecr.us-east-1", ["account ID"]),
        ("logs-987654321098-us-east-1", ["account ID"]),
        ("arn:aws:s3:::acme-prod-data/*", ["S3 bucket ARN"]),
        ("s3://acme-prod-data/key", ["S3 bucket URI"]),
        ("s3://bucket-of-record/key", ["S3 bucket URI"]),
        ("  bucket: acme-prod-data", ["S3 bucket setting"]),
        ('DEFAULT_BUCKET: Final[str] = "acme-prod-data"', ["S3 bucket setting"]),
        ('"s3_bucket": "acme-prod-data"', ["S3 bucket setting"]),
        ("box i-0fedcba987654321f", ["EC2 instance ID"]),
        ("sg-0fedcba987654321f", ["AWS resource ID"]),
        ('ssm_prefix: "/acme-prod/"', ["SSM parameter path"]),
        ('DEFAULT_SSM_PREFIX = "/acme/groom/"', ["SSM parameter path"]),
        ("      jobs: /acme-prod/", ["SSM parameter path"]),
        ("http://10.1.2.3:8080", ["private network IP"]),
        ("box.sample-tailnet.ts.net", ["deployment hostname"]),
        ("db.abc123.us-east-1.rds.amazonaws.com", ["deployment hostname"]),
        # Documentation placeholders and look-alikes stay usable.
        ("arn:aws:sns:us-east-1:123456789012:alerts", []),
        ("arn:aws:iam::aws:policy/ReadOnlyAccess", []),
        ("8d0c1f2e-0000-4000-8000-987654321098", []),
        ("s3://bucket/key and s3://example-bucket/key", []),
        ('bucket="example-bucket" and "s3_bucket": "b"', []),
        ('ssm_prefix="/example/groom/"', []),
        ('"path_prefix": "/v1/openai",', []),
        ("AWS::S3::Bucket: s3", []),
        ("i-am-not-an-instance, updated: 2026-09-20", []),
    ],
)
def test_each_shape_fires_and_placeholders_pass(text: str, kinds: list[str]) -> None:
    assert [kind for _, kind in published_identifiers(text)] == kinds
