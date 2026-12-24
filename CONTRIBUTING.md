# Contributing

Thank you for your interest. Before any contribution can be accepted, please
read the two policies below — they are required and exist to keep the
project's licensing options intact.

## 1. Developer Certificate of Origin (DCO)

All commits must be signed off (`git commit -s`), certifying the
[Developer Certificate of Origin 1.1](https://developercertificate.org/).
Pull requests containing commits without a `Signed-off-by:` line will not be
merged.

## 2. Inbound license

By submitting a contribution, you agree that your contribution is licensed to
the project under the **MIT License**, regardless of the project's outbound
license. This permits the project to distribute your contribution under its
current license (see LICENSE) and under commercial licenses. If you cannot
contribute under these terms, please open an issue instead of a pull request.

## Scope

Issues and discussions are welcome. Substantial changes should start as an
issue before any code is written.

## Running the test suite

`.github/workflows/test.yml` is the source of truth for how the tests run.
Run the commands its install and pytest steps use:

```bash
pip install -e ".[dev,rag,rag-parquet,rag-local-ann,arcticdb,quant,quant-xs,quant-stats,contracts,github-app]" pytest-cov
python -m pytest -q -n auto --cov --cov-report=term-missing
```

A pull request runs only the test files that import what it changed, directly or through other modules; the merge
queue runs them all. The same for your uncommitted work:

```bash
python -m pytest -q -n auto --impacted --impacted-git-mode=unstaged
```

## Date-axis review chokepoint

This repo consumes `krepis.dates` and/or `krepis.trading_calendar`. Two axes
exist and must not be conflated:

- **knowledge date** — the last CLOSED session; correct for anything computed
  FROM data.
- **event date** — the session a physical event belongs to.

`krepis.dates` holds the full text. When reviewing a PR that adds a new
date-axis callsite, say which one it is before approving.
