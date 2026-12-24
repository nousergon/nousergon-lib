# nousergon-lib

> Part of [**Crucible**](https://nousergon.ai) — a [Nous Ergon](https://nousergon.ai) product: a harness for rigorous AI/ML experiments in finance, an equity research-and-trading system instrumented end-to-end. Repo and S3 names use the underlying project codename `alpha-engine`.

[![Part of Crucible](https://img.shields.io/badge/Part_of-Crucible-1a73e8?style=flat-square)](https://nousergon.ai)
[![Python](https://img.shields.io/pypi/pyversions/nousergon-lib)](https://pypi.org/project/nousergon-lib/)
[![License](https://img.shields.io/github/license/nousergon/nousergon-lib)](LICENSE)
[![Coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/nousergon/nousergon-lib/badges/coverage.json)](https://github.com/nousergon/nousergon-lib/actions/workflows/test.yml)
[![Phase 2 · Reliability](https://img.shields.io/badge/Phase_2-Reliability-e9c46a?style=flat-square)](https://github.com/nousergon/nousergon-docs#phase-trajectory)

Shared utility library used by all 6 modules of Nous Ergon. Cross-cutting concerns only — logging, freshness checks, trading-calendar arithmetic, ArcticDB helpers, agent-decision capture, LLM cost tracking. No proprietary trading logic, no model weights, no agent prompts.

The lib's job is to keep the same code from being maintained six times.

---

## Install

```
# requirements.txt
nousergon-lib @ git+https://github.com/nousergon/nousergon-lib@v0.4.0
```

Tagged releases: `v0.1.0`, `v0.2.0`, `v0.3.0`, `v0.4.0`, etc. Consumers pin to a specific tag. Breaking changes bump the minor version while Alpha Engine is in pre-1.0.

```bash
# With optional extras
pip install "nousergon-lib[arcticdb] @ git+https://github.com/nousergon/nousergon-lib@v0.4.0"
```

| Extra | Pulls in | When you need it |
|---|---|---|
| `[arcticdb]` | `arcticdb`, `pandas` | Anything that calls `check_arcticdb_fresh` or the ArcticDB read/write helpers |
| `[flow_doctor]` | `flow-doctor` | Logging integration that escalates ERROR-level events to flow-doctor |
| `[rag]` | `psycopg2-binary`, `pgvector`, `numpy` | The `rag` submodule — Neon pgvector RAG retrieval/ingestion |
| `[rag-parquet]` | `pandas`, `pyarrow` | `rag.parquet_mirror` — S3 parquet batch-tier mirror written at ingest time |
| `[rag-local-ann]` | `pandas`, `pyarrow`, `hnswlib` | `rag.local_ann` — in-process HNSW index over the parquet tier for batch consumers (no Neon egress) |
| `[dev]` | `pytest`, lint tooling | Local development |

## Shared policy

`nousergon_lib.merge_policy` says who writes a change, who reviews it and what it waits for before it merges, from its complexity label and whether it is a red line. A low change that is no red line merges on green checks. Mid, high, missing, unknown and ambiguous complexity need a pass on that exact head from another model family. A red line needs that pass and the owner's approval.

`nousergon_lib.redline` says what a red line is. Its rules read the change; a repository adds its own paths in `redline-policy.yaml` at its root, read from the base of a change by both the pull request check and `agent_pr`. `python -m nousergon_lib.redline.approval --approver LOGIN` checks the owner's approval in GitHub Actions.

## OpenTofu modules

`tofu/` is not part of the Python package. Pin a module by commit: `source = "git::https://github.com/nousergon/nousergon-lib.git//tofu/edge-proxy?ref=<commit>"`.

- `edge-proxy`: one Cloudflare Worker that proxies one path of each public host to another origin, its routes, and checks on every route in the zone. A route of its own that was lost or changed shows as a pending change, so a nightly check must run `tofu plan -detailed-exitcode` and treat 2 as a failure. Pass the maps from `locals`: OpenTofu prints the call's own line when it refuses a value. A failed live check names the configured route.

## Modules

### `logging` — structured logging + flow-doctor attach

Replaces the near-identical `log_config.py` copies that used to live in alpha-engine-data and alpha-engine-executor. Consumers call `setup_logging` once at process startup:

```python
from nousergon_lib.logging import setup_logging

setup_logging("data-collector", flow_doctor_yaml="/path/to/flow-doctor.yaml")
```

- Text mode by default; JSON via `ALPHA_ENGINE_JSON_LOGS=1`
- **Flow-doctor is default-on (0.58.0+):** it attaches an ERROR-level handler whenever a `flow_doctor_yaml` is provided (requires `[flow_doctor]` extra). `FLOW_DOCTOR_DISABLED=1` is the kill switch; test runs auto-disable unless `FLOW_DOCTOR_ALLOW_IN_TESTS=1`. Deployed runtimes (Lambda, or `ALPHA_ENGINE_DEPLOYED=1`) fail loud on misconfig; local dev/CI logs a WARNING and skips.
- Wrap an entrypoint in `guard_entrypoint()` (context manager) or `@monitor_handler` (Lambda decorator) so an uncaught `raise` is also captured — not just `logger.error()` records. Both no-op when flow-doctor is inactive.

### `preflight` — fail-fast connectivity + freshness checks

Runs at the top of every entrypoint, before any real work starts. Primitives live on `BasePreflight`; each consumer subclasses and overrides `run()`:

```python
from nousergon_lib.preflight import BasePreflight

class DataPreflight(BasePreflight):
    def __init__(self, bucket, mode):
        super().__init__(bucket)
        self.mode = mode

    def run(self):
        self.check_env_vars("AWS_REGION")
        if self.mode == "phase1":
            self.check_env_vars("FRED_API_KEY", "POLYGON_API_KEY")
        self.check_s3_bucket()
        if self.mode == "daily":
            self.check_arcticdb_fresh("universe", "SPY", max_stale_days=4)
```

Failed checks raise `RuntimeError` with an explanatory message. Consumers catch nothing — the raise propagates up through `main()` → non-zero exit → Step Function `HandleFailure` → flow-doctor notification. The point is to fail before paying for any LLM calls or downstream work.

### `arcticdb` — read/write helpers + symbol enumeration

Wrappers around the ArcticDB Python client. Standardizes the URI format, library naming, and read paths so each consumer doesn't reinvent the connection logic.

### `dates` — trading-day arithmetic

`now_dual()` returns a `(calendar_date, trading_day)` pair following the rule `trading_day = last_closed_trading_day(now)`. Strictly backward-looking; never ahead. `session_for_timestamp(ts)` resolves any timestamp to its trading session. Used at every artifact-write site to prevent calendar/trading-day drift between modules.

### `trading_calendar` — NYSE holiday detection

Pure-Python NYSE calendar through 2030. No `pandas-market-calendars` dependency.

### `env` — environment registry resolver (environment is one setting)

The only reader of the fleet environment registry (the operator's private YAML file; this library ships the schema and the loader, no values). Resolves the environment from `NE_ENV` (default `prod`) and returns its account, region, buckets, stores, stacks, topics, instances, SSM prefixes, LLM cap, universe and schedule times (ET) by role, so code never names a literal. Unknown environments, roles and registry keys raise. `NE_ENV_REGISTRY` (or `registry=`) names the file and is required: with neither, it raises. CLI: `python -m nousergon_lib.env check|show`; `check --registry <path>` also exits 1 when a non-default environment is not isolated from the default one (shared account or bucket, order routes, unmuted pages, fixed instances, same start times). It compares the resource names themselves, whatever role either environment gives them, and the roles both ways: one that is missing, or that the default environment lacks, is an error (a role removed from every environment at once is not seen). The operator names each allowed exception with `--default-route`, `--default-only`, `--shared-store` and `--same-time`.

```python
from nousergon_lib import env
e = env.resolve()            # NE_ENV, else the registry default
e.bucket("research"); e.topic_arn("pages"); e.s3_uri("crucible")
```

### `artifact_freshness` — absence-driven S3 artifact monitoring substrate

The lib-side piece of the artifact-freshness-monitor arc closing the silent absence-of-artifact bug class. SF Catch, flow-doctor, and substrate-health-check are all event-driven (failure → alert); this module is the substrate for the absence-driven complement (silence → alert).

```python
from datetime import datetime, date, timezone
from nousergon_lib.artifact_freshness import (
    ArtifactSpec, check_freshness, resolve_dedup_key,
)
from nousergon_lib.alerts import publish

spec = ArtifactSpec(
    artifact_id="backtest_pit_parity",
    s3_bucket="example-research-bucket",
    s3_key_template="backtest/{date}/pit_parity.json",
    cadence="saturday_sf",
    sla_minutes_after_cron=180,
    severity="warning",
    owner_repo="alpha-engine-backtester",
    created_at=date(2026, 5, 27),
)
result = check_freshness(s3_client, spec, datetime.now(timezone.utc))
if result.state in ("missing", "stale", "probe_failed"):
    publish(
        f"[{result.state}] {spec.artifact_id}: {result.reason}",
        severity=spec.severity,
        dedup_key=resolve_dedup_key(spec, datetime.now(timezone.utc)),
    )
```

Pure function — `check_freshness(s3_client, spec, now)` returns a `CheckResult` with no side effects beyond the injected `s3_client.head_object`. NYSE-holiday-aware (Memorial Day Monday weekday-SF cron returns `state="fresh"` with a holiday reason). Recovery-substitution-aware (canonical 404 + recovery-key fresh ⇒ `state="fresh"` with `recovery_substituted=True`). Grace-period gate for newly-onboarded specs (default 2 cycles).

The freshness-monitor Lambda (`alpha-engine-data/lambdas/freshness_monitor/`, ships in a follow-up PR) walks the `alpha-engine-config/private-docs/ARTIFACT_REGISTRY.yaml` SoT, calls this substrate per row, and routes via `nousergon_lib.alerts.publish` with the resolved dedup key.

### `artifact_resolution` — windowed S3 artifact resolution (consumer side)

The CONSUMER half of the artifact-resilience principle (alpha-engine-config#1190): resolve a dated S3 artifact to the **freshest instance within a trailing window**, never to one exact run-date key — so a partial / retried / off-cycle Saturday SF run still resolves instead of reading N/A. The "clean Saturday run" is redefined as "the freshest required artifacts exist within their freshness window," however many partial runs produced them.

```python
from nousergon_lib.artifact_resolution import get_json_windowed

# Walks back day-by-day from run_date (default 10d); skips corrupt mid-writes,
# returns the freshest GOOD instance + its real provenance date.
doc, src_date, age_days, key = get_json_windowed(
    s3_client, "example-research-bucket", "backtest/{date}/e2e_lift.json", run_date,
)
if doc is None:
    ...  # genuinely N/A past the window — never silently graded "today"
```

Single source of truth, consolidating ≥4 independent reimplementations of this scan (`crucible-evaluator` `get_json_windowed`, `crucible-executor` `read_signals_with_fallback` + `eod_reconcile`, `crucible-predictor`/`backtester` signal-fallback). `resolve_windowed_artifact` is the generic HEAD-only resolver (returns a `ResolvedArtifact` with the freshest key) and supports a `latest`-pointer-first fast path. Fail-loud: a missing key keeps the scan walking back; a corrupt half-written JSON candidate is skipped to the last good one; any other S3 error (auth / throttle / wrong-bucket) is raised. Mirror of the same "freshest within a window, never the exact key" rule the `artifact_freshness` monitor enforces on the alerting side.

### `decision_set` — the fleet's shared decision-set resolver

`signals/{date}/signals.json::universe` is a **sizing envelope** (one row per name on the whole ~900-name scanner board, so the executor can size and exit anything it might hold) — it is not a scope, but it is the easiest ticker list in the system to reach, so per-ticker stages kept reading it as if it were one (alpha-engine-config#5809). The correct artifact is `universe_membership/{date}/membership.json`, published by the scanner with named cuts (`scanner_candidates`@60, `attractiveness_top_20`@25, ...). This module resolves any named cut by an O(1) `latest.json` pointer read, unions in held positions (a position needs evidence whether or not it ranks this cycle), and drops non-equity identifiers (e.g. Metron's Treasury CUSIPs) with a strict ticker regex:

```python
from nousergon_lib.decision_set import load_decision_set, DecisionSetUnavailable, CUT_SCANNER_CANDIDATES

try:
    result = load_decision_set(cut=CUT_SCANNER_CANDIDATES, bucket="example-research-bucket")
except DecisionSetUnavailable:
    ...  # raised, never widened to signals.json::universe — see module docstring
tickers = result["tickers"]
```

Lifted from `nousergon-data/rag/pipelines/_rag_scope.py` (config-I5700, the first of two independent implementations — the second is `alpha-engine-predictor/inference/stages/load_universe.py`) and generalized from one hardcoded cut to any named cut. **Fail-loud, no fallback:** `DecisionSetUnavailable` is raised on a missing membership artifact or an empty/absent named cut — there is deliberately no fallback to `signals.json::universe`, since that fallback is the defect this module exists to remove.

### `decision_capture` — agent decision audit logger

Captures every agent decision as a structured artifact: prompt metadata (id + version), input snapshot, agent output, and cost. Each decision becomes replayable, auditable, and attributable to a specific prompt revision. Backbone of the Phase 2 measurement substrate.

### `cost` — LLM cost tracking

Token-aware cost computation following Anthropic's prompt-caching semantics (cache-write vs cache-read pricing). Used by every LLM call site to attach a `cost_usd` to its output.


### `cost_gate` — pre-merge cost gate (console entry: `nousergon-cost-gate`)

Prices the **diff**: refuses a change that adds spend with no budget line. Grades four
classes over the lines a branch ADDS — SDK client constructions, entitlement strings,
new always-on CloudFormation resources, and new schedules (retry bound + target billing
service, read structurally from the head tree; GitHub Actions crons on private repos
only, where minutes bill). Every other cost control is detective-after-spend; this is
the preventive one, so the exit codes are the contract: **0** clean, **1** findings,
**2** *could not grade*, with the cause named — 2 is never folded into 1, and
`--warn-only` downgrades findings without ever downgrading 2. It deepens a shallow CI
clone itself rather than exiting 128 on an unreachable merge base.

The approved set comes from the **prefix-only cost SSoT packaged with this library**
(`cost_gate/data/`) and from nowhere else, so widening the gate means editing a source
document in a reviewed PR — there is no second registry. That document is *generated by
allowlist* from a private source and carries service names, billing prefixes and no
amounts; `tests/test_cost_gate_no_leak.py` asserts that over the serialised bytes and
over a closed key set. `--ssot` / `--resource-map` substitute another copy, which the
tests prove grades identically.

Shipped here rather than as a reusable workflow because a public repo structurally
cannot call a private one, and a cross-repo fetch would need a credential in every
caller: every repo runs the same grader from the library it already pins. Stdlib +
`pyyaml` only.

```bash
nousergon-cost-gate --base origin/main --head HEAD --repo-visibility public
```

### `workflow_health_semantics` — finding-surface declaration guard (console entry: `workflow-health-semantics`)

A workflow can declare, in its own file, that a named step's non-zero exit is a
FINDING rather than a break (`WORKFLOW_HEALTH_SEMANTICS: finding-surface`), or that it
is operator-gated (`operator-gated`). That declaration is a mute, so it drifts toward
silence: rename the step and the mute no longer matches anything. This guard reads the
declared step names and the workflow's own `steps[].name` from the **same file**, and
exits non-zero on a step that does not exist, a missing issue or reason, an undeclared
`continue-on-error` step, or a semantics value outside the closed vocabulary. Every
declaring repo runs it as a pull-request check from the library version it pins; the
fleet's sched-health reconciler imports the same functions, so the guard and the grader
cannot disagree. Stdlib + `pyyaml` only.

```bash
workflow-health-semantics --workflow-dir .github/workflows
```

### `workflow_health` — scheduled workflows that stopped, never ran, or keep failing

Reads each repository named in the caller's config file through the GitHub REST API and
states one `Measurement` for it, so `run_check` derives the verdict, stores the record and
sets the exit status. A workflow is ok only while its newest successful scheduled run is
younger than its schedule allows. One that cannot be measured is `unknown`, never healthy. A
known failure can be declared with the last day on which it is accepted. The config format
is in the module's help. Without `--publish` nothing is stored.

```bash
python -m nousergon_lib.workflow_health --config workflow-health.yaml
```

### `workflow_dispatch` — start workflows at a fixed time from a host timer

GitHub starts scheduled workflows hours late under load. `python -m nousergon_lib.workflow_dispatch --config FILE [--publish]`
mints a GitHub App token with `actions: write` for each configured repository (`github_app`) and sends one
`workflow_dispatch` event per target through `github_http`. A target is `ok` only on HTTP 204, `attention` on any other
answer and `unknown` when no token or no answer came; `run_check` derives the verdict. Without `--publish` it mints the
tokens and starts nothing. No output holds a token or a response body. Needs the `[github-app]` extra.

### `workflow_filters` — GitHub Actions filter grammar and trigger-scope audit

Evaluates `branches`/`paths` filters with GitHub's documented pattern grammar (`*` stops at
`/`, `?`/`+` act on the preceding character, ordered `!` exclusions, last match wins) on
concrete inputs. `audit_workflow_scope(root, exemptions, min_push_triggers=N)` returns every
push-to-main or pull-request trigger that is neither path-scoped nor exempt with a written
reason and an `EXEMPT(` signpost. Scope is graded by effect against `git ls-files`: a `paths`
allow-list may not admit a new file of an unseen type at the root or in a new top-level
directory, and no filter may admit more than `MAX_ADMITTED_SHARE` (85%) of tracked files.
Each consumer keeps only its exemptions and one test asserting the audit returns `[]`.

### `private_repo_check` — refuse new generic modules in a private repository (console entry: `nousergon-private-repo-check`)

Grades the three-dot `base...head` set a pull request shows. Each changed Python file or
top-level workflow is classified `private`, `split` or `generic` by named private-fact rules
(credential values found by `gitleaks` with the packaged config, account IDs, buckets, SSM
prefixes, ARNs, instance IDs, hostnames, budgets, strategy settings and similar). A generic
module the change **adds** is refused; an edited, renamed, test or `__init__.py` file is only
warned. A reviewed exemption file read at the head (`--exemptions`, default
`governance/private-code-exemptions.json`, each entry a `reason` and a `reexam` date) turns a
refusal into a notice; a malformed or stale entry cannot be graded.

Deployment facts are inputs, never constants: account IDs, buckets and SSM prefixes come from
the operator's environment registry (`--environments`); registered resource names,
organisation hostname suffixes and ruling authors come from `--resource-catalog` (JSON with
`resource_names`, `hostname_suffixes`, `ruling_authors`). Without a
catalog its three checks are skipped; without a registry those facts are recognised by shape,
which misses some. Either way the run prints a notice. Exit **0** nothing refused, **1** a new generic
module, **2** could not grade. Needs `git` and `gitleaks` on `PATH`; stdlib + `pyyaml`.

```bash
nousergon-private-repo-check --base origin/main --head HEAD --environments environments.yaml --resource-catalog catalog.json
```

### `agent_schemas` — canonical LLM-output Pydantic schemas

Shared contract surface for the 14 LLM-output classes used in `with_structured_output(...)` calls across the research pipeline (sector quant + qual + peer review, macro economist + critic, held-stock thesis update, CIO, eval-judge rubric). Lives here so downstream tooling — replay harness in alpha-engine-backtester, future cheap-model-concordance signals — can validate against the canonical contract without a heavy cross-repo dep on research.

```python
from nousergon_lib.agent_schemas import (
    QuantAnalystOutput,
    JointFinalizationOutput,
    CIORawOutput,
    HeldThesisUpdateLLMOutput,
    resolve_schema_for_agent,
)

# Dispatch by captured agent_id (e.g. "sector_quant:technology" → QuantAnalystOutput)
schema = resolve_schema_for_agent(agent_id)
```

`SCHEMA_BY_AGENT_ID_BASE` covers the 6 canonical agent families: `sector_quant`, `sector_qual`, `sector_peer_review`, `macro_economist`, `ic_cio`, `thesis_update`. Validators that defend observed LLM failure modes (sector-modifier clamp, JSON-string-as-list parser, `min_length=1` on CIO decisions) move with their classes.

### `pillars` — canonical 6-pillar attractiveness scoring shapes

Pydantic shapes for the institutional / SOTA refactor of research-module composite scoring — replaces the opaque `quant_score + qual_score` two-bucket model with a canonical 6-pillar decomposition: **Quality / Value / Momentum / Growth / Stewardship / Defensiveness**. Pillar set is the AQR Style Premia / Morningstar Economic Moat / Greenblatt / Piotroski / Fama-French / Asness "QMJ" consensus.

```python
from nousergon_lib.pillars import (
    PILLARS,
    MoatAssessment,
    PillarSubscore,
    QualitativePillarAssessment,
)

# Qual Analyst emits via with_structured_output(QualitativePillarAssessment).
# Each of the 6 PillarSubscore fields carries 0-100 + confidence + evidence;
# the Quality pillar additionally carries a structured MoatAssessment
# (Morningstar wide/narrow/none + 6-archetype primary moat type + trend) —
# the qualitative core of Quality, persisted per ticker for time-series
# trend tracking.
```

Each `PillarSubscore` decomposes into optional `quant_component` (from the factor substrate) + `qual_component` (from the agent rubric) for traceability through the composite scoring layer. Catalyst is preserved as an orthogonal `catalyst_horizon_modulation: int ∈ [-20, 20]` (a horizon shift on near-term attractiveness), not a 7th pillar weight.

Origin: 2026-05-20 attractiveness-pillars-260520 plan-doc arc. Phase 1 (this module) ships the schema layer; Phases 2-7 wire it through alpha-engine-research, alpha-engine-data, alpha-engine-backtester, and alpha-engine-dashboard.

### `rag` — semantic retrieval over SEC filings, transcripts, and theses

Neon pgvector backbone shared by `alpha-engine-research` (qual analyst's `query_filings` tool) and `alpha-engine-data` (weekly RAGIngestion step). Re-exports a small surface — `retrieve`, `ingest_document`, `document_exists`, `embed_texts`, `get_connection`, `is_available` — and ships the canonical `schema.sql` as package data.

```python
from nousergon_lib.rag import retrieve

results = retrieve(
    query="competitive risks and market position",
    tickers=["AAPL"],
    doc_types=["10-K", "10-Q", "earnings_transcript"],
    top_k=8,
)
```

Requires the `[rag]` extra. Embeddings are Voyage `voyage-3-lite` (512d); the database backend is Neon Postgres with pgvector + HNSW indexes.

#### S3 parquet batch tier + local ANN (config#2958)

`ingest_document` mirrors every document + its chunks to `s3://<research-bucket>/rag/parquet/doc_type=.../filed_date=.../<doc_id>.parquet` (Hive-partitioned, append-only, best-effort relative to the Neon insert — see `parquet_mirror.py`'s module docstring). Batch consumers (`filing_change_detection`, evals, backtests) read this partition set instead of querying Neon, so a full-corpus batch scan costs **zero Neon egress**:

```python
from nousergon_lib.rag.local_ann import list_parquet_keys, load_corpus_dataframe, build_local_ann_index

keys = list_parquet_keys(doc_type="10-K")
corpus = load_corpus_dataframe(keys)          # plain DataFrame — groupby/aggregate consumers stop here
index = build_local_ann_index(corpus)         # HNSW cosine index — nearest-neighbor consumers use this
matches = index.query(query_embedding, k=8)
```

Requires `[rag-parquet]` (mirror write path) and/or `[rag-local-ann]` (batch read + ANN path) in addition to `[rag]`. Neon remains the sole live low-latency retrieval path (pgvector HNSW + tsvector hybrid) — this tier is additive, not a replacement.

### `ssm_dispatcher` — SSM send-command + poll chokepoint

Canonical Python primitive for the `run_ssm` bash helper that previously appeared as a ~54-line mirror across each dispatcher script that drives a spot instance over the SSM transport. The pre-lift shape — base64-wrap the script body, `aws ssm send-command --document-name AWS-RunShellScript`, loop on `get-command-invocation`, stream the `StandardOutputContent` delta, propagate the inner exit — now lives in one place where the polling cadence, error-class handling, and S3 output-key layout match across every consumer.

```bash
python -m nousergon_lib.ssm_dispatcher run \
  --instance-id "$INSTANCE_ID" \
  --description "bootstrap" \
  --timeout 3600 \
  --output-bucket "$S3_BUCKET" \
  --output-key-prefix "${S3_STAGING_PREFIX}/ssm-output" \
  --region "$AWS_REGION" \
  --script-stdin <<'BOOTSTRAP'
set -eo pipefail
export HOME=/home/ec2-user AWS_REGION=us-east-1
# ...the script body the SSM target will execute...
BOOTSTRAP
```

Exit 0 on `Success`; exit 1 on any terminal non-Success status, send-command failure, or unrecoverable poll failure; exit 2 on bad CLI input. `InvocationDoesNotExist` during the first 60s after SendCommand counts as a registration race and keeps polling — closes the 2026-05-23 Saturday SF substrate weakness at the chokepoint rather than per-SF-JSON Retry block.

### `sf_recovery` — restart a failed fleet Step Functions run after a fix

An AWS Lambda handler (`nousergon_lib.sf_recovery.handler`), packaged as this wheel with its declared dependencies; boto3 comes from the Lambda runtime. An agent that holds no Step Functions verb invokes it with `{"state_machine", "failed_execution_arn", "fix_ref", "input", "requested_by"}`; it starts the deployed definition only if the run failed or is degraded, is the latest for its run_date, the fix is merged to `main`, the market-hours gate says closed and outside [08:00, 09:30) ET, and the input carries no `market_hours_override`. Every decision is written to S3 before anything starts and published to SNS; `{"drill": true}` checks the live dependencies and starts nothing. Every account value (prefixes, bucket, topic, gate function, token parameter) comes from the environment the deployment sets; see `Settings.from_env`.

### `ssm_log_capture` — SSM-step log capture + S3 ship-on-exit chokepoint

Pairs with `ssm_dispatcher` on the SSM target side. The dispatcher script tells the target instance to invoke `python -m nousergon_lib.ssm_log_capture run --slug X --log /var/log/X.log -- bash <launcher>`; the target wrapper tees the launcher's stdout/stderr to a local log file and to its own stdout (so the SSM `StandardOutputContent` channel still surfaces output to the dispatcher), then on exit ships the full local log to `s3://<research-bucket>/_ssm_logs/{slug}/{date}/{host}-{time}.log` regardless of the inner exit code. Replaces the inline `trap 'aws s3 cp ...' EXIT` pattern that broke under ASL `States.Array` escape semantics (2026-05-22 Friday-PM dry-pass catch).

### `ec2_spot` — capacity-resilient spot-launch chokepoint

Rotates across `(instance_type × subnet)` combinations on `InsufficientInstanceCapacity` / `InsufficientHostCapacity` / `Unsupported` / `InvalidAvailabilityZone` / `SpotMaxPriceTooLow`; non-capacity errors raise immediately. CLI exit 64 distinguishes capacity exhaustion from generic failure. Replaces the hardcoded single-subnet + single-instance-type launch pattern that mirrored across each dispatcher; landed 2026-05-22 after the third-recurrence-in-a-month spot-launch fragility.

### `spot_dispatch` — shared Lambda-dispatcher primitives (concurrency lock, launch-with-fallback, terminate-on-failure)

Extracted (config#2106) from two independent implementations of the same three primitives — `scheduled-groom-dispatcher/index.py` (config#1432) and `ci-watch-dispatcher/index.py` (config#2001), both in `nousergon-data` — after a third dispatcher (`sf-watch-spot-dispatcher`) was about to become a third independent copy. `launch_with_fallback()` wraps `ec2_spot.launch()` with the spot-then-on-demand-on-`SpotCapacityExhausted` fallback (or immediate on-demand via `force_on_demand`). `wait_ssm_online()` blocks until an instance is running and its SSM agent registers Online. `send_async_command()` fires a detached `AWS-RunShellScript` SSM command with a CloudWatch-logged output config. `running_instance_ids(tag_name, discriminator_tags)` is a fail-safe-open (never blocks a launch on a broken check) tag-based concurrency lock — callers supply whatever discriminator tags define "the same unit of work" for their dispatcher (a groom tier, a `(repo, sha)` pair, an `(cadence, pipeline)` pair). `terminate_on_failure()` is a best-effort, never-raising cleanup for a box whose post-launch steps failed before its own on-box watchdog was armed. Deliberately no opinion on raise-vs-return-clean failure posture — callers wrap these (which raise) in their own try/except if they need a fail-soft synchronous contract, exactly as `ci-watch-dispatcher` already does around `ec2_spot`'s exceptions.

### `locks` — producer-side writer locks via S3 conditional PUT

`universe_writer_lock(writer_id, ttl_seconds=3600)` context manager that uses `PutObject(IfNoneMatch="*")` to claim a single-writer lease on `s3://<research-bucket>/locks/universe-writer.lock`. The first writer's conditional PUT succeeds; subsequent writers get `LockHeldByAnotherWriterError` carrying the live `LockHolder` body (writer_id + started_at + ttl_epoch + hostname + pid) for operator diagnostics. Soft-TTL self-recovery deletes-and-re-acquires when the on-disk lock's `ttl_epoch` has elapsed; the operator-side S3 lifecycle on `locks/` (expires-after-days=1) is the hard backstop. Release on context exit is best-effort and never masks an inner exception. Closes the producer-side half of the same single-writer-per-resource invariant the SF MutualExclusionGuard (DynamoDB-side) covers at the Step Function entry point; the lib lift is the chokepoint that picks up the third adopter for free (predictor weight-promote, backfill loops, etc.).

### `dispatch_lease` — per-lane singleton dispatch lease (async-hold, TTL + forced override)

`acquire_lease(lock_key, owner_id=..., ttl_seconds=..., force=False)` / `release_lease(lock_key)` (alpha-engine-config-I6460, groom-sweep-policy.md §5.9). Same S3 `PutObject(IfNoneMatch="*")` + soft-TTL mechanism as `locks.universe_writer_lock`, exposed as an explicit acquire/release pair instead of a context manager because a scheduled dispatcher's actual unit of work (a spot box it launches and detaches from) outlives the process holding the lease — there is no live `with` block to hold open for the box's multi-hour run. `acquire_lease` never retries against a live, unexpired conflicting holder and never blocks: a caller that cannot take the lease gets back the conflicting `LeaseHolder` and yields immediately (§5.9: "does not queue behind the holder and does not run beside it"). A stale lease (elapsed `ttl_epoch`) self-recovers with no operator action. `force=True` skips the TTL/liveness check entirely for a caller that has already independently confirmed (via live infra state, never inferred by this module) that the recorded holder is dead — e.g. a bounded Step-Functions relaunch after a spot-reclaim check — and still reports a conflict rather than looping if a third party wins the race in the same instant. First adopter: `scheduled-groom-dispatcher`'s per-tier launch guard.

### `config` — experiment-package-first config resolution

`resolve_experiment_config(subdir, filename, *, repo_root, extra_fallbacks=(), ...)` is the canonical lift of the experiment-package-first config-resolution pattern mirrored inline across the five Alpha Engine entrypoints (`alpha-engine-research/config.py::_find_config`, `alpha-engine-data/weekly_collector.py::load_config`, `crucible-executor/executor/config_loader.py`, `crucible-backtester/pipeline_common.py::load_config`, and `crucible-predictor/config.py`). It searches, in order: the experiment-package copy `<root>/experiments/$ALPHA_ENGINE_EXPERIMENT_ID/<subdir>/<file>` (default experiment `reference`, baked in) for each config root, then the legacy top-level `<root>/<subdir>/<file>`, then the repo-local fallback — where the config roots are `~/alpha-engine-config` and `<repo_root>/../alpha-engine-config`. Returns the ordered candidate list by default, or (with `resolve=True`) the first existing path, raising `FileNotFoundError` with every searched path named. Per-repo specifics are preserved as opt-in options with majority-default behavior: `github_workspace` adds research's `$GITHUB_WORKSPACE/alpha-engine-config` CI root, `resolve_symlinks` switches to executor's `os.path.realpath`+`isfile` semantics, `exclude_suffixes=(".example",)` is executor's never-resolve-the-template guard, and `repo_local_fallback`/`extra_fallbacks` cover the subdir-flattened (`config/<file>`) and multi-fallback local layouts. IO-agnostic (returns paths, not parsed config) so each consumer keeps its own parse/validate tail. Stdlib only.

### `quant` — portfolio analytics engine (factor risk, VaR/CVaR, attribution, returns)

The shared institutional-analytics engine: pure, front-end- and data-source-agnostic functions that *describe and measure* a portfolio (performance, risk, attribution) with **no advisory logic** — it sits on the "analytics, not advice" side of the line. Lifted from robodashboard's `analytics/` after the 2026-06-03 cross-repo leverage audit, so both the alpha-engine fleet and robodashboard consume one engine instead of parallel reimplementations. Import the submodule you need (the package keeps no eager imports, so the stdlib-only modules import without numpy):

- **`quant.factor_risk`** — statistical factor risk model `Σ = B·F·Bᵀ + D`, **Option B** (time-series factor-ETF estimator): `estimate_factor_model` (regress holdings on given factor return series), `portfolio_risk` (ex-ante vol + factor/idio split + per-factor variance contribution), `tracking_error`, `benchmark_exposure`, and a numpy-only `ledoit_wolf_cov` (no sklearn). The estimator-agnostic consumption core (`portfolio_risk`/`tracking_error`) consumes any `FactorRiskModel` (B, F, D). **Needs numpy** — `pip install "nousergon-lib[quant]"`.
- **`quant.factor_risk_xs`** — same `Σ = B·F·Bᵀ + D` model, **Option A** (universe-wide cross-sectional Fama-MacBeth estimator): take *exogenous* per-ticker loadings `B` and infer factor returns `f_t` via a cross-sectional OLS at each date → `F`/`D` (`build_factor_risk_model`, `cross_sectional_factor_returns`, `estimate_factor_covariance`, `estimate_idiosyncratic_variance`). **Needs pandas + scikit-learn** — `pip install "nousergon-lib[quant-xs]"` (kept separate so numpy-only consumers stay light).
- **`quant.risk_measures`** — parametric (Gaussian, Acklam inverse-normal, no scipy) + historical VaR & CVaR, as positive loss fractions at a horizon (stdlib).
- **`quant.riskstats`** — `volatility`, `sharpe_ratio`, `sortino_ratio`, `downside_deviation`, `max_drawdown` (stdlib). The fleet's **only** implementation of these statistics (config-I7597); variants are arguments (`periods_per_year`, `denominator`), never second implementations.
- **`quant.returns`** — `xirr` (money-weighted, Newton + bisection), `time_weighted_return` (GIPS), `cumulative_return`, `annualize` (stdlib).
- **`quant.attribution`** — single-period Brinson-Fachler decomposition (`brinson_fachler`) + multi-period Cariño linking (`link_periods`) (stdlib).
- **`quant.stats`** — strategy/signal-quality evaluation metrics (lifted from the backtester's `analysis/`): `dsr` (Probabilistic + Deflated Sharpe, López de Prado), `information_coefficient` (Spearman rank IC), `expectancy` (hit-rate × win/loss decomposition), `multiple_testing` (Benjamini-Hochberg FDR), `risk_matched_benchmark` (EW-high-vol + beta-matched-SPY baselines + Information Ratio), `regime_sortino` (regime-stratified cross-sectional pick-alpha Sortino). **Needs pandas + scipy** — `pip install "nousergon-lib[quant-stats]"` (scipy is only the IC p-value; numpy fallback otherwise).

### `arena` — the shared champion/challenger scoring engine

`nousergon_lib.arena` is the fleet's single implementation of
`nous-ergon-ops/policies/champion-challenger-policy.md`, so all four swappable slots — universe cut, selection producer, model (M), strategy (S) — run one set of rules instead of four drifting copies. Pure compute: stdlib only, no numpy, importable from a Lambda.

- **`arena.arms`** — the append-only, immutable arm register. An arm is a **recipe** (features, hyperparameters, training-window rule and refit cadence) and its id encodes its own spec hash, so a changed recipe is necessarily a NEW arm and cannot inherit a record. A scheduled refit is recorded and changes nothing: the score series stays continuous across every refit. Lifecycle is an event fold, not a mutable row, so `retired_date` is queryable without there being a field to overwrite.
- **`arena.ladder`** — the per-arm score ladder: 1, 2, 3, … N-week scores, every rung recomputed every cycle. The track record. There is deliberately **no** best-rung selector; picking the flattering horizon would turn a pre-registered statistic into a search over 52 of them.
- **`arena.window`** — longest-common-window pairing. Two arms are compared only over dates on which **both** produced, paired per date, and the intersection is reported alongside the metric. An empty intersection is `unmeasurable` with a reason, never a tie.
- **`arena.confseq`** — an anytime-valid confidence sequence (Robbins normal-mixture boundary, Howard et al. 2021 §3.5) on the paired per-date difference. Valid at every stopping time, so a weekly look does not inflate the false-promotion rate the way 52 fixed-sample tests a year do. It subsumes minimum-evidence floors, which is why `thin_evidence`-style gates are removed rather than retuned.
- **`arena.ranking`** — Condorcet-style pairwise-wins ranking, which is how arms of very different ages are ranked without ever comparing incomparable windows: every pair is judged on its own overlap, and an arm's standing is its count of pairwise losses.
- **`arena.engine`** — `run_cycle()`: the pointer decision (free movement in both directions, no cooldown), the cap-with-grace retirement rule, hard serving preconditions that outrank any lead, a hard `TrainingIntegrityError` when any arm's fit is unsound, and the `arena_cycle` artifact.

```python
from nousergon_lib.arena import ArenaConfig, ArmRegister, ArmSeries, run_cycle
```

### `gates` — the phase-gate engine (clauses, readings, ladder)

`nousergon_lib.gates` is the fleet's single gate engine, lifted from `crucible/crucible/gate.py` on
its second adoption (data collector plan §4.1, `alpha-engine-config-I10748`). Three rules, carried
over verbatim in meaning:

1. **A gate reads; it never runs.** Every clause is evaluated against artifacts already written, so
   a merge can never satisfy a gate.
2. **A clause is MET, UNMET or UNMEASURABLE, and UNMEASURABLE is never met.** An absent artifact is
   UNMET with the missing key named; a read that failed is UNMEASURABLE, which is a fact about *our
   reading* and renders red rather than being folded into "unmet".
3. **The gate's job succeeds when the MEASUREMENT succeeds.** The ladder is written and the process
   exits non-zero unless the gate is met, so nobody reads "not there yet" as "done".

- **`gates.clause`** — `Clause`, `unmeasurable()`, and `contained()`/`contain_clause_exceptions()`:
  every `_clause_*` function in a module is wrapped at import so a clause that raises becomes one
  UNMEASURABLE row instead of darkening the whole ladder. One unguarded client construction in one
  crucible clause took down every phase gate in the system on 2026-09-09; the containment lives in
  the engine so a clause author cannot forget it.
- **`gates.result`** — `GateResult`: `met_ratio` is `None`, never `0.0`, when nothing was measured
  *or* when any clause is unmeasurable — a ratio computed over a partial read is an overclaim.
- **`gates.ladder`** — `Phase`, `build_ladder()`, `ladder_payload()` and the shipped
  `phase_ladder.v1` JSON Schema. Five states (`MET`/`UNMET`/`UNMEASURED`/`UNMEASURABLE`/
  `OUT_OF_ORDER`), each with a declared `observability-policy` §8.3 console rendering;
  `UNMEASURED` renders `UNREPORTED` and counts against the transparency gap.
- **`gates.faults`** — `fault_excused_run_ids()`: only an `induced` record, matched on `run_id`
  alone, excuses anything. This is the one mechanism in a gate capable of turning a red clause
  green, so its refusals are the design.
- **`gates.store`** — a two-method `GateStore` Protocol, so the engine binds to no repo's store
  class, plus reads that keep *absent* and *could not read* apart.

**No clause definitions live here.** They stay in the repo that owns the thing being graded
(`architecture.d/146` rule 1) — `crucible` grades crucible, `nousergon-data`'s `data_gate` grades
the data collector. Needs the `gates` extra (`jsonschema`) for ladder validation.

```python
from nousergon_lib.gates import Clause, GateResult, Phase, build_ladder, ladder_payload
```

### `gates.labels` — gate label grammar

`nousergon_lib.gates.labels` parses `gate:<family>[:<qualifier>]` labels and
builds date-qualified labels for scheduled runs. Use `gate_families()` for
label sets or `match_family()` for individual labels so a qualifier does not
change how a label is classified. `gate_date()` reads calendar dates from
qualifiers, and `sf_gate_label()` builds scheduled-run labels using Saturday
or weekday cadence.

### `gates.console_ruling` / `gates.gate_comment_ask_contract` — ruling and Ask comments

`nousergon_lib.gates.console_ruling` recognises an operator's console ruling
comment (`**Operator decision <YYYY-MM-DD>: <option>**`). `is_console_ruling_body()`
discriminates structurally: a ruling quoted on a `>` line is not a ruling, so an
echo of a ruling cannot itself be read as one, whoever posted it. It also holds
the `gate-retired` marker label and the ruling-override marker readers share.

`nousergon_lib.gates.gate_comment_ask_contract` grades the legacy gating-comment
contract: `classify_ask_block()` returns an `AskStatus` for the newest
`**Ask:**` comment among the last ten, requiring an `**Options:**` block with
one option marked `(recommended)`. New callers should grade the item body
instead.

### `gates.report` / `gates.tracker` — the daily accountability report core

`nousergon_lib.gates.report` is the system-agnostic half of a daily report that reads artifacts it
does not own and pushes a pointer at an operator, lifted from `crucible/crucible/morning.py` on its
second adoption (alpha-engine-config-I10951). Imported by path, not re-exported from
`nousergon_lib.gates`, because `Read` and `DocumentRead` are different records for different jobs.

- **`staleness()`** — the bolded first-line headline. An unparseable *or absent* `generated_at` is
  STALE; freshness is never assumed from a timestamp nobody could read.
- **`read_optional()` → `Read`** — present / absent / **DENIED** as three distinct facts.
  `read_required()` raises. A denial rendered as absence hides an IAM gap behind a normal-looking
  report — measured live, since S3 answers 403 for a *missing* key when the caller also lacks
  `s3:ListBucket`, so absence is a listing, not a get.
- **`moved_since()` → `MovedResult`** — the previous-reading diff, with `ABSENT`/`VANISHED`
  sentinels and a `cannot_say` that is never rendered as "nothing moved".
- **`wire_budget()` / `assert_within_budget()`** — the transport-prefix arithmetic against what
  `krepis.alerts` actually prepends, pinned by a test against krepis' own formatter. Over budget
  RAISES; it never truncates, because a truncated report arrives reading complete.
- **`deliver()`** — `silent=False`, `dedup_key=None`, `sns=False`, an EXPLICIT destination, and an
  `UndeliveredError` on the muted/dedup-suppressed publish krepis reports as `any_ok=True`.
- **`filter_withheld_clauses()`** — a withheld clause is REPLACED by a counting marker, never
  silently dropped. **`resolve_trigger()`** — `GITHUB_EVENT_NAME` first, because a workflow's own
  `env:` block cannot forge a reserved prefix. **`history_row()` / `render_history_index()`** — the
  rolling index, last row per trading day, newest first, corrupt rows named in place.

`nousergon_lib.gates.tracker` is the rolling-issue adapter it posts through: `Tracker` over a
`TrackerConfig(repo, token_var, app_ssm_prefix_var)`, find-or-create by title (two open issues with
that title is a loud error, never a pick), comment, and a body PATCH whose payload is a literal
`{"body": ...}`. **It carries no close method** — closing an issue is a human's authority, and the
absence of the method is the control. Credential: the named env var, else a short-lived installation
token minted through `nousergon_lib.github_app` narrowed to `issues: write`.

**The ordering invariant belongs to the caller:** post the tracker comment BEFORE rendering the
headline, because the headline's indispensable content is that comment's permalink. Both tracker
calls raise, so a failed post means the job's manifest is `failed` and no message is sent.

### `github_app` — App installation tokens and the Git credential helper (console entry: `git-credential-github-app`)

`installation_token()` mints a short-lived token narrowed by permissions and repositories. The helper
puts it behind Git's credential-helper protocol. Every grant is a **mode** in the operator's own
config: exact permissions (GitHub's documented repository permission names, `read`/`write` only) and an
explicit repository allow-list. The library holds no grant. The config names the SSM parameter *name*
prefix that holds the App credentials, never their values. Nothing is cached on disk. Each request writes one `key=value` line to stderr
(`op`, `mode`, `repo`, `outcome=issued|refused|mint_failed`, a stable `reason` code, `status`), never the
token. Every failure, a bad config file included, ends in that one event; a host alarms on
`outcome=refused|mint_failed`. `mode_token()` raises the same pair as `CredentialError` (`outcome`,
`reason`: `secret_unavailable` when the App key cannot be read, `mint` when the provider is unavailable,
`malformed` when it returns no usable token, else `unexpected_<ExceptionClass>`); both entry points reach
the provider through one boundary that catches every exception, so no failure leaves either untyped.

```yaml
github_app:                      # top-level key of the operator's YAML config
  owner: <org>
  ssm_prefix: <ssm-name-prefix>   # a parameter NAME prefix; reads <prefix>github_app_id, _installation_id, _private_key
  modes:
    <mode>: {permissions: {<repository-permission>: read|write}, repositories: [<repo>]}
```

`git config credential.https://github.com.helper "github-app --config <file> --mode <mode>"` and
`credential.https://github.com.useHttpPath true`. `git-credential-github-app --config <file> --mode <mode>
token <repo>` prints a token for API calls. In-process callers use `CredentialConfig.load()` and
`mode_token(config, mode, repo)`. A repository or owner outside the mode exits 1 with nothing minted. The file is
read with `nousergon_lib.yaml_strict.safe_load_unique` (`UniqueKeyLoader`: PyYAML's safe loader refusing a
repeated key at any depth), the one duplicate-refusing loader for fleet config readers.

### `agent_pr` — agent pull requests opened and merged as the App (console entry: `nousergon-agent-pr`)

`open` and `merge` run in the operator's own workflow, where the App's credentials are; `request` runs in an agent's
session, asks that workflow to do it and waits for the result. Which repositories each may act on is the `open` and
`merge` modes of the `github_app` config above. `merge` lands one exact commit, by the merge queue or by squash, and
refuses a moved head, a draft, a check that is not green, and a change that is on a red line or can't be classified.
It never approves. Every step prints one JSON line; a refusal carries a fixed `reason`.

```bash
export AGENT_PR_WORKFLOW=<owner>/<repo>/agent-pr.yml
nousergon-agent-pr request open --repo <name> --head <pushed-branch> --title "<title>" --body-file body.md
nousergon-agent-pr request merge --repo <name> --pull <number> --head <full-commit-sha>
```

### `release_follow` — a pull request for each followed pin that a newer release has passed

`python -m nousergon_lib.release_follow --config FILE [--dry-run]` runs in a configuration repository's own
scheduled workflow. The file lists the product configurations whose `deploy.release` pin may move. For each, it finds
the newest release where the deploy section says the lock comes from (a GitHub release asset through
`release_url_template`, or PyPI for a `lock_path` compiled by `uv pip compile`), hashes the lock, and, when the pin
is behind, commits the moved line (and lock) to `release-follow/<product>` and asks `agent_pr` to open one
pull request. Each product has one branch and at most one open proposal: a newer release, or a proposal that no
longer merges, rebuilds that branch on the current base and retitles the open pull request. A version whose proposal a
person closed without merging is not offered again. A release without its lock, an
unreadable file, or a pin still behind after `max_behind_hours` fails the run with a fixed reason.

### `component_registry` — one declaration per component, from several folders

One YAML file per component says what runs it, how often, which repository repairs it and which of its alerts are special. It holds only what a program reads. `load(*folders)` reads
folders from several homes as one registry, gives each row with the file it came from, and raises if an id or alias
is declared in two of them or any file can't be read. `python -m nousergon_lib.component_registry FOLDER... [--beside FOLDER]` checks every field too.

### `egress.routes` — published LLM egress-proxy route contract

`nousergon_lib.egress.routes` publishes, as a versioned artifact with a JSON Schema beside it, **which upstream hosts a multi-tenant LLM egress-proxy deployment serves and how each is authenticated** — `box_upstream_hosts()`, `laptop_upstream_hosts()`, `upstream_hosts(table)`, `table(name)`, `load_contract()`, `load_schema()`. A request naming a host absent from the table is refused by the proxy with `unknown upstream host`, so anything deciding which model rows are *servable* has to know the table; publishing it here is what lets a consumer read it with **no credential** instead of checking out the private repo that configures the proxy (alpha-engine-config-I8337). The artifact carries upstream host, path prefix and auth mode only — no key-environment names, no ports, no host of ours — and `tests/test_egress_routes_contract.py` asserts that. Deployments are never unioned: `box` and `laptop` are different tables. Stdlib only.

### `testing.debug_swallow_guard` — class guard for invisible exception swallows

`find_debug_only_swallows(source_dir)` AST-walks a directory of `*.py` files for `except Exception`
handlers whose entire body is a bare `pass` or a `logger.debug(...)` call — the shape that goes
unrecorded anywhere when a repo's root logger runs at INFO (alpha-engine-config-I10031,
`crucible-executor-PR547`). `load_allowlist`, `check_against_allowlist` and
`check_allowlist_entries_self_contained` diff the live sites against a repo-local
`.debug-swallow-allowlist.yaml` (same `schema_version: 1` shape as `.provider-linkage-allowlist.yaml`)
so a consumer's own `tests/test_no_debug_only_swallows.py` is a few lines calling these four
functions rather than a copy of the AST walk (alpha-engine-config-I10226 — lifted on second
adoption per `policy-shared-code` once the class was measured in five sibling repos). Stdlib +
`pyyaml` only.

### `testing.new_tests` — which new tests run no new code

`python -m nousergon_lib.testing.new_tests --run` runs the whole suite and lists each new test function whose lines are all run by other tests too, with the test that shares most of them. It is a question, not a check: a listed test is fine if it checks a new input or result, and the exit status is 0 either way. Mark one with `@pytest.mark.regression("what broke")` to have it only counted (`--marker` names another marker). A missing file, one without contexts, one from a few test files, or one older than any Python file prints "Not measured". Needs `pytest-cov`.

Each repository opts in. In CI it needs a checkout with `fetch-depth: 2` (so that `HEAD^1`, the pull request's base, is there) and, on Python 3.14, `COVERAGE_CORE=ctrace`: that version's default core credits a line only to the first test that ran it, so the report would wrongly list nothing.

```yaml
- run: python -m pytest --cov --cov-context=test
  env: {COVERAGE_CORE: ctrace}
- run: python -m nousergon_lib.testing.new_tests --data .coverage --base HEAD^1 | tee -a "$GITHUB_STEP_SUMMARY"
  if: github.event_name == 'pull_request'
  continue-on-error: true
```

### `http_retry` — bounded-backoff transient-API retry chokepoint

`request_with_retry(url, *, params, session, transient_status, ...)` returns the final `requests.Response` after retrying the transient class — 429 + 5xx responses (honoring `Retry-After`) and `Timeout`/`ConnectionError` network errors — with exponential backoff + full jitter; an exhausted network error raises `HttpRetryError` (api-key-scrubbed), while a persistent transient-status response is returned for the caller to interpret (so a 403, not in the transient set, is handed back for e.g. polygon's `PolygonForbiddenError` conversion). Also exposes the low-level `backoff_delay(attempt, *, base, cap, retry_after)` and `scrub_api_keys(msg)` (masks `api_key=`/`apiKey=` querystring values) for consumers with bespoke loops (the rate-limited `polygon_client` keeps its own loop + 403 + JSON parse and reuses just the delay math + scrubber). Consolidates the four mirrored alpha-engine-data retry sites (FRED fetch, polygon client, preflight reachability, FRED repair) into one policy so they stop drifting (L4499). Stdlib + `requests` only.

```python
from nousergon_lib.quant.risk_measures import historical_cvar
from nousergon_lib.quant.factor_risk import estimate_factor_model, portfolio_risk
```

### `github_http` / `github_repos` — GitHub REST with GitHub-specific retry, and truncation-safe org reads

`github_http.safe_urlopen(req, *, timeout=None, absent_ok=False)` enforces https, bounds every call with a default timeout, and retries on top of `krepis.http_retry.call_with_retry` using GitHub's own rules: 429/5xx and dropped connections; a 403 only on rate-limit evidence (`x-ratelimit-remaining: 0`, `Retry-After`, or a "rate limit" body), waiting until `Retry-After` or `x-ratelimit-reset`, capped; a 404 on a `/repos/{owner}/{name}/…` sub-resource only while the repository itself resolves. A persistent rate-limit 403 raises `GitHubRateLimitFault` and a persistent sub-resource 404 raises `GitHubApiFault` (both `HTTPError`s), so the message says the token's scope is not the cause. `api_json(method, path, token, body)` is one REST call returning `(json, Link)`.

`github_repos` takes the organisation as an argument: `list_org_repos(org, token)` and `list_org_repos_archived_flags(org, token)` page `/orgs/{org}/repos` live; `search_prs_org_wide(org, query_suffix, token, ...)` and `gh_search_prs_org_wide(org, gh_json_fn, search_args, ...)` search open PRs org-wide and fall back to a per-repository loop; `open_issues(repo, fields=...)`, `open_issue_count(repo)` and `search_issues(repo, search, fields=...)` raise rather than return a truncated listing. Each accepts an injected transport (`rest_fn` / `gh_json_fn`). Stdlib + `krepis` only.

### `run_check` — one verdict for every scheduled check

`run_check(check_id, measure, *, label, expected, bucket, cadence_minutes, grace_minutes, publish=False, on_published=None)` runs `measure()`, derives the verdict, publishes the record the console reads and returns the exit status. `measure` returns `Measurement(key, state, detail, observed_at, max_age, final_at)` with state `ok`, `attention` or `unknown`; it never states a verdict. `expected` is a tuple or frozenset of the keys the check's configuration declares, fixed before measuring. The verdict is `error` when nothing is declared, a declared key is missing, a key is undeclared or measured twice, a measurement is `unknown`, older than its `max_age` when the run ends, `ok` with a `final_at` later than its reading or the start of the run, or not a valid `Measurement`, or `measure` raises (published as the exception type and code location, never its text); `attention` when any measurement says so; else `ok`. A refused measurement is published as the rule it broke, with the declared key it measured or, if it is invalid or its key is not declared, its position. An undeclared key and a refused measurement's detail are never published. During the run, log records from other packages show only logger name and level, warnings only their category, and uncaught exceptions only type and code location; this holds for the whole process, so a second `run_check` in it at the same time is refused. An interrupt returns 130.

The exit status is 0 only for a published `ok`, 3 only for a published `attention`, and 1 for an `error` or a failed publish, so anything but `ok` fails the systemd unit that runs the check, and the unit's failure hook is the alarm. `run_check` does not page. The record says when it goes stale: `valid_until` is the start plus the cadence plus the grace. `on_published()` runs after an `ok` or `attention` record is stored, and a check that reports an event once marks it as reported there, so an event in an `error` run is reported again; if it raises, the exit status is not 0. Without `publish` nothing is written: the record is printed and the exit status is 1. Run each check id from one unit, which alone publishes; two processes publishing one check id at once are not supported. Import it with `from nousergon_lib.run_check import Measurement, run_check`.

### `spend` — month-to-date spend per line, as one document and one check

`python -m nousergon_lib.spend.monitor --config FILE --publish` reads each configured line's month-to-date dollars (DeepInfra so far), writes `<document>YYYY-MM.json` and runs as one `run_check`. A row's `status` is `ok` only when this run read the line; a failed read is `error` with no figure, never zero. A line is `attention` while it is past a threshold in `alert_at_percent` that no published record has reported this month. The document marks it as reported only after a record that is not `error` is stored, so a failed or killed run repeats a report and never loses it. After that the line is `ok`, which means "nothing new to act on", and its detail gives the share of the budget spent. While the check is already failing, a service that messages only on a change sends nothing for any new threshold, on the same line or another: read the record. A reading below one from earlier in the month counts as unread; if the provider corrected its bill, the operator may delete the month's document, and then every line reports the thresholds it is past again. A threshold passed after the month's last run is not reported. An unreadable line keeps its last good reading for `max_unread_hours`, then the check is an error. The config is `spend.models.SpendConfig`. The document is replaced only if it is still the version the run read; a conflict fails the run and is not retried. The caller needs read, write and list permission on the prefix. Without `--publish` nothing is written.

### `alert_delivery` — does an alert sent from here reach the alert log

`python -m nousergon_lib.alert_delivery --bus BUS --log s3://BUCKET/PREFIX/ --identity NAME --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]` sends one alert marked as a synthetic probe to the EventBridge bus and looks for its nonce in the log that readers of alerts use. It is `attention` when the bus answers that it did not take it or it does not arrive in time, and `unknown` when the call itself fails or the log can't be read. The probe is also the log's coverage marker: readers close nothing while the last one is too old, so run it well within the longest gap they allow. Without `--publish` nothing is sent. The caller needs `events:PutEvents` on the bus and read and list on the log.

### `costs.ledger` — every cost line's month, in Postgres and as the cost page's one table

`python -m nousergon_lib.costs.ledger --config FILE --publish` (extra `[costs-ledger]`) reads the CUR 2.0 export's parquet files, the spend monitor's provider snapshot and `spend` documents, folds one row per line per day into two Postgres tables, and publishes `table.json` and `health.json` under its prefix. Forecasts use `costs.forecast_line` (recent pace; fixed fees and configured one-off days stay out of the pace; stopped lanes hold their month to date), credits `costs.split_credit`, and the total row and the AWS subtotal row count paid spend only: credit is never cash, and an unknown split is unknown. Rows are written only in the first five minutes of each UTC hour, from an outbox kept in `$STATE_DIRECTORY`; a failed or ambiguous commit is replayed and only a later reading of a day replaces it. `shadow: true` (required, no default) writes under `<prefix>shadow/` and to `_shadow` tables and never pages. The bucket, keys, schema and every budget come from the operator's file (`costs.ledger.config.LedgerConfig`); this package holds none. Without `--publish` it prints the lines and the reconciliation and writes nothing.

With a `review:` block (`costs.ledger.config.ReviewSpec`), each run also closes the month before (`costs.ledger.review`), from `not_before_day` of the month (default 3) and from the required `first_month` on: each line's final figure against the budget the ledger held at month end, AWS per service from the closed record and other providers from the expense collector's month-close bill (`<reconciliation_prefix>YYYY-MM.json`), else the ledger's month-end month to date marked not final. A month is FINAL only when every row of its export carries `bill_invoice_id`, otherwise PRELIMINARY; no invoicing or Cost Explorer call. A stored FINAL without that evidence is left exactly as stored (`kept`), and rebuilt only as a restatement when the export total differs from its stored `export_total_usd`. It writes `YYYY-MM.json`, `YYYY-MM.md` and `latest.json` under its own `output_prefix` (its own `shadow` adds `shadow/`), only when the report changed apart from its time, so a report another writer put there is restored by the next run. A prefix that overlaps the ledger's is refused when the file loads, and a write outside its own before any request. A source it cannot read fails the run and keeps the stored report.

### `costs.capability` — every IAM grant that can spend names a budgeted service

`python -m nousergon_lib.costs.capability --config FILE [--publish | --report] [--verify-breakers]` reads every role, user, group and attached managed policy document with one IAM call (`iam:GetAccountAuthorizationDetails`, through an injected boto3-style client) and maps each grant to a service line in the operator's file (`costs.capability.CapabilityConfig`). A wildcard, an unknown prefix, a bare $0 line, a free prefix used outside its `free_actions`, a spend-bearing user or group without an in-date declaration, a per-request biller with no control, an unbounded creation grant, and a stale or expired declaration are findings; a launch-capable principal with no permissions boundary is a non-failing notice. A `deny` line's breaker is declared in `breaker_services`. With `--verify-breakers` (or a `BudgetsReader` passed in), only declared breakers whose budget carries an action not in `EXECUTION_FAILURE` count, and a failed Budgets read counts none and words each affected finding "breaker live state unknown (Budgets read failed: <code>)"; without it the report and the record say the breakers are declared, not verified live. Zero graded actions on the gated roles, or an unreadable account, is UNGRADED. The check runs as one `run_check` with the keys `iam`, `coverage` and `boundary`; `--report` prints the text report instead and exits 0 (pass), 1 (findings) or 2 (UNGRADED), publishing nothing.

### `actions_billing` — daily GitHub Actions minutes against a daily cap

`python -m nousergon_lib.actions_billing --org ORG --daily-cap N --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]` (`--help` lists the rest) reads the organization's billing usage report, writes one `actions_usage_daily` row for each of the newest settled UTC days and grades those days through `run_check`. It counts every Actions minute billed to the organization except standard runners in public repositories, which are free. GitHub says what is public now, not what was, so each run first stores the list of repositories in `github_repository_snapshots`, and a day is judged only by the lists from the last one before it to the first one after it. If they do not all agree about a repository that used minutes, the day is `unknown`. So the first days after the first run are `unknown`. A day with no usage line, or with any line that cannot be used, is `unknown` too; a day with only free minutes is `ok`. An `unknown` day is not stored, and a row is never replaced by one with a lower total of all lines. A day over the cap is `attention`. Days that have not settled are not graded, stored or mentioned, so a breach is reported only once its day has settled. A row is replaced only by a run that started later by the database's clock. Without `--publish` nothing is stored or published, and the stored lists are only read. The token (billing, and the list of all repositories) and database come from `GITHUB_BILLING_TOKEN` and `DATABASE_URL`. Needs the `[postgres]` extra.

### `success_share` — the share of each component's runs that finished correctly, reruns included

`python -m nousergon_lib.success_share --config FILE [--publish]` counts, once a day, the runs of each declared systemd timer and scheduled GitHub Actions workflow from the journal and GitHub's run list, stores them, and grades the last four weeks against one target through `run_check`. The jobs report nothing themselves. The config format and the rules are in the module's docstring (`--help` prints it). Needs the `[postgres]` extra.

### `open_asks` — which open asks have met their closing condition

`python -m nousergon_lib.open_asks --repo OWNER/NAME [--repo OWNER/NAME] --label LABEL [--label LABEL] --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]` reads the `Closes-when:` line of every open issue with one of the labels and measures it with `gates.closes_when`. Each ask gets one row in `ops/checks/open-asks/rows.json`: `MET`, `UNMET`, `UNMEASURABLE`, `NO_LINE` or `BAD_LINE`, with its conditions. It closes nothing. A repository that can't be read makes the `run_check` record an error and leaves the rows as they were. The token comes from `GITHUB_TOKEN`.

### `repo_lines` — lines per repository, once a day

`python -m nousergon_lib.repo_lines --org ORG --bucket BUCKET --cadence-minutes N --grace-minutes N [--publish]` counts the default branch of each repository in the organization that is not archived, with pygount, and writes one `repo_lines_daily` row per repository and day: `code`, `config`, `docs`, `unknown_files`, `generated_files` and the figures per language. The last 90 days are published as `ops/checks/repo-lines/rows.json`. The view `repo_lines_page` has each repository's newest total with `change_1d`, `change_7d` and `change_30d`, null where the earlier day is unknown, and leaves out a repository that is archived or gone. A day that a change needs and the table lacks is counted from the repository's own history. A repository that can't be counted is `unknown` in the `run_check` record and gets no row. There is no limit to pass or fail. The token and database come from `GITHUB_TOKEN` and `DATABASE_URL`. Needs the `[repo-lines]` extra.

### `console_metrics` — check results and component rows in Postgres, once an hour

`python -m nousergon_lib.console_metrics --bucket BUCKET --registry-repo OWNER/NAME [--product-map FILE] [--schema NAME] --cadence-minutes N --grace-minutes N [--publish]` downloads the registry repository at its default branch's newest commit and reads every `observability.d` folder in it as one registry, whole or not at all. A row's product is the first folder of its path. It then reads each component's newest `run_check` record from the bucket (`ops/checks/<check_id>/latest.json`, through the row's `state_from` or its own id), and writes the tables `component`, `check_result` and `metric_day` and the views `component_now`, `metric_day_product`, `metric_latest` and `run_success_7d` in one transaction. A row's optional `metrics` list (`name`, `block`, `unit`, `subject`) says which numbers of the check's day rows and findings go to `metric_day`. A component with no result is `unknown`; a scheduled one is `stale` past its cadence times 1.5 plus two hours. The rules are in the module's docstring (`--help` prints it). The token and database come from `GITHUB_TOKEN` and `DATABASE_URL`. Needs the `[console-metrics]` extra.

### `alerts_catalog` — the alert sorter's catalog in Postgres, once an hour

`python -m nousergon_lib.alerts_catalog --bucket BUCKET --prefix PREFIX [--check-id ID] [--console-schema NAME] [--stale-after-minutes N] --cadence-minutes N --grace-minutes N [--publish]` loads each run folder of yesterday and today that the alert sorter (nousergon/alert-sorter) wrote under `PREFIX dt=<day>/<run time>/`, oldest first, into the Postgres schema `alerts`: `fault` episodes (one open row per component and condition), `event` rows keyed by `(source, source_id)` and kept 90 days, and one `load` row per run with its counts, and, in the console's schema (`--console-schema`, default `console`), the views `fault_open` (each open fault with its `age_hours`) and `sent_per_day` (events each channel delivered per UTC day, from `sent_to`), which the console reads by name and column. Each run loads in one transaction; a run already in `alerts.load` is skipped, and a folder without `complete` is skipped and logged, never a failure. The `run_check` record is an error when a run could not be loaded or `alerts.load` has no row, and `attention` when its newest run is older than `--stale-after-minutes` (default 180). A failure is logged by a fixed reason: the SQLSTATE, a connection class or the AWS error code. The database comes from `DATABASE_URL`. Needs the `[postgres]` extra.

### `retired_uses` — units of a host that still use a retired repository

`python -m nousergon_lib.retired_uses --config FILE [--publish]` reads every loaded systemd unit: its file, its drop-ins and the command lines of its processes. A unit that a release installed and that still names a retired repository is `attention`; the other units that do are named and counted, so an operator sees how many are left to move. It is the host's side of `host_deploy check-repository`, which refuses the same names before a merge, and it uses the same rule for them. It runs without privileges, and so opens no environment file. The config format is in the module's docstring.

### `repo_roster` — a validated YAML roster that classifies an organisation's repositories by role

Every function takes the roster path first; the lib holds no roster and no default location, so a consumer binds its own path. `backlog_repos(path)`, `code_repos(path)` and `all_repos(path)` return repositories in file order; `excluded_repos(path)` returns role-less rows with their mandatory `exclusion_reason` and ISO `reexam` date; `mirrors(path)` returns the declared literal copies held by consumers that cannot read the roster, and `expected_mirror_entries(path, row)` the exact list each must equal (`qualified` `owner/name` or `bare` `name`). `load_rows(path)` and `repos_with_role(path, role)` expose the validated rows. A missing file, invalid YAML, a malformed or duplicate row, an unknown role or form, or a role-less row without its reason and date raises `RepoRosterError`; there is no fallback list. Parses are cached per resolved path; `cache_clear()` drops them. PyYAML only.

### `scan_exclusions` / `yaml_cache` — helpers for checks that read a checkout

`scan_exclusions.EXCLUDED_DIR_NAMES` is the one set of directory names a repo-tree scanner never walks (`.worktrees`, `.git`, virtualenvs, `node_modules`, tool caches, `build`/`dist`); `is_excluded(path, root)` tests only directory components, and `iter_files(root, pattern)` yields matching files in sorted order with those directories skipped, so a count never includes a second checkout of the same repo. `yaml_cache.safe_load(text)` is `yaml.safe_load` parsed once per text per process, returning a deep copy and never caching an error. Stdlib + PyYAML.

### `workflow_oidc_permissions` / `prompt_shape` — static lints over a checkout

`python -m nousergon_lib.workflow_oidc_permissions [--dir .github/workflows] [--changed FILE ...]` fails when a job uses `aws-actions/configure-aws-credentials` without `id-token: write` granted at workflow level, or in its own job-level `permissions:` block (which replaces the workflow-level one). Without that grant the action falls back to the runner's ambient credentials and fails later with an `sts:TagSession` denial that reads as an IAM problem. A `# oidc-permissions: exempt -- <reason>` comment in the file opts it out; an unparseable file is a violation. `check_workflow(path)` returns the findings. PyYAML only.

`python -m nousergon_lib.prompt_shape --prompts-dir DIR --baseline FILE [--report | --update-baseline]` is a one-way ratchet on prompt-cache shape: for each `*.txt` template it counts the static lines stranded below the first volatile placeholder (`VOLATILE_PLACEHOLDERS`: dates, run ids, per-item fan-out fields), and fails when a prefix template's count rises above its baseline entry, a new prefix template has no entry, or an entry names a deleted template. `*_user.txt` templates are the post-breakpoint user turn and are never gated. Stdlib only.

## How it's used

All six Nous Ergon module repos depend on this lib:

| Module | Repo | What it imports from here |
|---|---|---|
| Data | [`alpha-engine-data`](https://github.com/nousergon/nousergon-data) | `logging`, `preflight`, `arcticdb`, `dates`, `trading_calendar`, `rag` (ingestion), `ec2_spot` + `ssm_log_capture` + `ssm_dispatcher` (spot launchers) |
| Research | [`alpha-engine-research`](https://github.com/nousergon/crucible-research) | `logging`, `decision_capture`, `cost`, `dates`, `rag` (retrieval), `agent_schemas` (canonical LLM-output contracts) |
| Predictor | [`alpha-engine-predictor`](https://github.com/nousergon/crucible-predictor) | `logging`, `preflight`, `arcticdb`, `dates`, `ec2_spot` + `ssm_log_capture` + `ssm_dispatcher` (spot launcher) |
| Executor | [`alpha-engine`](https://github.com/nousergon/crucible-executor) | `logging`, `preflight`, `arcticdb`, `dates`, `trading_calendar` |
| Backtester | [`alpha-engine-backtester`](https://github.com/nousergon/crucible-backtester) | `logging`, `preflight`, `arcticdb`, `dates`, `agent_schemas` (replay-harness Pydantic validation), `ec2_spot` + `ssm_log_capture` + `ssm_dispatcher` (spot launcher) |
| Dashboard | [`alpha-engine-dashboard`](https://github.com/nousergon/crucible-dashboard) | `logging`, `arcticdb`, `dates`, hosts the SSM-target `.venv` that `ssm_dispatcher` invokes via `python -m` |

## Development

```bash
git clone https://github.com/nousergon/nousergon-lib.git
cd nousergon-lib
pip install -e ".[dev,arcticdb,flow_doctor]"
pytest
```

## Scope discipline

This repo is intentionally narrow. Code lands here when **at least two consumers would otherwise maintain their own copy**. New modules land as their own minor release with per-consumer adoption — no lockstep updates.

Code that **does not** belong here:
- Anything tunable (scoring weights, risk thresholds, sizing parameters) → `alpha-engine-config` (private)
- Agent prompts → `alpha-engine-config` (private)
- Module-specific business logic → that module's repo

## License

AGPL-3.0-only — see [LICENSE](LICENSE) and [NOTICE](NOTICE). Versions up to and
including `0.59.8` were released under the MIT License and remain available
under those terms; all subsequent versions (`0.60.0`+) are AGPL-3.0-only.
Commercial licenses are available — contact brian@nousergon.ai. External
contributions require DCO sign-off under the MIT inbound license (see
[CONTRIBUTING.md](CONTRIBUTING.md)).
