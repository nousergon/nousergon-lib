# nousergon-lib

[![Python](https://img.shields.io/pypi/pyversions/nousergon-lib)](https://pypi.org/project/nousergon-lib/)
[![License](https://img.shields.io/github/license/nousergon/nousergon-lib)](LICENSE)
[![Coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/nousergon/nousergon-lib/badges/coverage.json)](https://github.com/nousergon/nousergon-lib/actions/workflows/test.yml)

`nousergon-lib` is a Python library of shared building blocks: checks for scheduled jobs, AWS and GitHub automation, cost control, document retrieval, and portfolio and signal statistics.
[Nous Ergon](https://nousergon.ai) built it for its own research and trading systems, so some modules assume that system's file layout; those are listed last.

## Install

Python 3.11 or newer.

```bash
pip install nousergon-lib
pip install "nousergon-lib[arcticdb]"   # with an extra
```

A new version is released on almost every merge, so pin the one you tested. A module that needs an extra fails on import or first use without it.

| Extra | For |
|---|---|
| `arcticdb` | `arcticdb`, and the ArcticDB checks in `preflight` |
| `artifact-completeness-parquet` | Counting parquet rows in `artifact_freshness` |
| `console-metrics` | `console_metrics` |
| `contracts` | `contracts` |
| `costs-ledger` | `costs.ledger` |
| `flow_doctor` | Error reports through flow-doctor in `krepis.logging` |
| `gates` | Validating a ladder document in `gates` |
| `github_app` | `github_app`, `agent_pr`, `issue_expiry`, `open_asks`, `workflow_dispatch` |
| `postgres` | `actions_billing`, `alerts_catalog`, `issue_ledger`, `success_share` |
| `pr-body` | Checking a body with `pr_rubric` |
| `quant` | `quant.factor_risk` |
| `quant-stats` | `quant.stats` |
| `rag` | `rag`; it also needs `pip install voyageai` |
| `rag-parquet`, `rag-local-ann` | `rag.parquet_mirror`, `rag.local_ann` |
| `repo-lines` | `repo_lines` |
| `rerank` | `rag.rerank`; installs torch and downloads a model of about 600 MB |
| `series-contract` | `series_contract` |
| `dev`, `type-check` | Working on this package |

## Examples

These run offline with the plain install.

Risk figures for a return series (standard library only):

```python
from nousergon_lib.quant.risk_measures import historical_cvar
from nousergon_lib.quant.riskstats import max_drawdown, sharpe_ratio

returns = [0.010, -0.020, 0.015, -0.005, 0.008, -0.012, 0.004, 0.011]
print(round(sharpe_ratio(returns), 2))                      # 1.76
print(historical_cvar(returns, confidence=0.75))            # 0.016
print(round(max_drawdown([100, 105, 98, 110]), 3))          # -0.067
```

A scheduled check. The code says what it measured; `run_check` derives the verdict. Without `publish=True` it prints the record and returns 1; with it, it stores the record in S3 and returns 0 for ok, 3 for attention and 1 for an error:

```python
import shutil
from datetime import datetime, timedelta, timezone

from nousergon_lib.run_check import Measurement, run_check

started = datetime.now(timezone.utc)


def measure():
    free = shutil.disk_usage("/").free / 1e9
    yield Measurement(key="disk", state="ok" if free > 5 else "attention", detail=f"{free:.0f} GB free",
                      observed_at=datetime.now(timezone.utc), max_age=timedelta(minutes=5), final_at=started)


status = run_check("disk-space", measure, label="Disk space", expected=("disk",), bucket="example-bucket",
                   cadence_minutes=60, grace_minutes=30)
```

The NYSE calendar, 2016 to 2032. It comes from [krepis](https://github.com/nousergon/krepis), which this package installs:

```python
from datetime import date

from krepis.trading_calendar import add_trading_days, is_trading_day

print(is_trading_day(date(2026, 12, 25)))        # False
print(add_trading_days(date(2026, 12, 24), 1))   # 2026-12-28
```

## Modules

All are under `nousergon_lib`. This list says what each is for. How to use one, its settings and its limits are in its docstring (`python -m pydoc nousergon_lib.run_check`); those marked † are also commands (`python -m nousergon_lib.<name> --help`).

**Moved to krepis.** These names only re-export the public, MIT-licensed `krepis` package. New code imports `krepis.<name>`: `alerts`, `cost`, `dates`, `ec2_spot`, `email_sender`, `http_retry`, `locks`, `logging`, `metrics`, `secrets`, `ssm_dispatcher`, `ssm_log_capture`, `telegram`, `trading_calendar`, `yfinance_quiet`.

### Scheduled jobs and monitoring

- `run_check`: Run one scheduled check: measure, derive the verdict, publish it, set the exit status.
- `fleet_check_result`: The record that every check publishes.
- `component_registry` †: Read and check one YAML declaration per running component.
- `console_metrics` †: Copy check results and component rows into Postgres for dashboards.
- `table_copy` †: Copy one Postgres schema into a SQLite file on S3, for an agent that writes its own SQL.
- `alerts_catalog` †: Load the alert sorter's runs into Postgres as fault episodes and events, with console views.
- `issue_expiry` †: Close the open issues that nobody will finish, so that every open issue is one that somebody will.
- `issue_ledger` †: Keep every started issue on one ledger in Postgres until it is done with proof or dropped with a reason.
- `review_wait` †: The open pull requests that wait for a review, and for how long.
- `success_share` †: The share of each job's runs that finished correctly, reruns included.
- `alert_delivery` †, `alert_transport_probe`: Prove that an alert sent from here arrives.
- `agent_heartbeat`: Heartbeats and structured log lines for agents.
- `box_units` †: The state, memory and CPU of a host's systemd units.
- `preflight`: Check environment variables, S3 and ArcticDB before a job starts.
- `artifact_freshness`: Find S3 files that are missing or late.
- `pg_schema`: The SQL that makes a Postgres schema only when it is missing, for a login that may not make one.
- `artifact_resolution`: Find the newest dated S3 file within a window.
- `run_identity`, `run_manifest`: Run ids, and one record of what each run read, wrote and cost.
- `phase_registry`: Run a long job in phases with checkpoints and time limits.
- `guard_mode`: Let a new guard observe before it can stop a job.
- `gates`: Judge project phases from stored evidence, and report on them.
- `healthchecks` †: Keep the checks at Healthchecks, the outside watcher of silent jobs, as one list declares.
- `open_asks` †: Close the GitHub issues that have met their own closing condition, and list the other asks.
- `decision_sheet` †: Check that a written request for a decision has its required parts.

### AWS and hosts

- `env` †: Look up accounts, buckets and other resources by role, per environment.
- `spot_dispatch`: Start EC2 spot instances from a Lambda, falling back to on-demand.
- `dispatch_lease`: Let only one run of a job hold its lane, with a lease in S3.
- `vcpu_responder`: Lambda that stops unexpected EC2 instances when a vCPU alarm fires.
- `sf_recovery`: Lambda that restarts a failed Step Functions run after a fix.
- `host_deploy` †, `host_release`: Install hash-locked releases on a systemd host, and roll back.
- `host_files`: Check nginx and cloud-init files before they merge.
- `release_channel` †, `release_follow` †: Publish a tested wheel as a release; open pull requests that move release pins.
- `retired_uses` †: Find systemd units that still use a retired repository.
- `security_findings` †: Report the open security findings: GitHub's three alert lists, container image scans (and start the next one), and host patch compliance.
- `alarm_authorship`, `shell_contracts`, `shell_guards`, `systemd_install_guard`: Static checks on alarm, start-up and install scripts.

### Cost

- `cost_gate`: Refuse a change that adds spend with no budget line (`nousergon-cost-gate`).
- `costs`: Forecasts, a daily cost ledger, a check of which IAM grants can spend, and a check of Neon usage and compute limits. Commands: `costs.ledger` †, `costs.capability` †, `costs.neon` †.
- `spend`: Month-to-date spend per provider against a budget, and how long each prepaid credit lasts. Command: `spend.monitor` †.
- `actions_billing` †: Daily GitHub Actions minutes against a cap.
- `actions_workflows` †: Actions minutes of private repositories by repository and workflow, the settled day and today's pace against caps.

### GitHub and pull requests

- `github_http`, `github_repos`: GitHub REST calls with retries; organisation-wide lists that are never silently cut.
- `github_app`, `agent_pr` †: Short-lived App tokens; push an agent's branch, open and merge pull requests as the App (see below).
- `redline`, `merge_policy`, `review_policy`: Which changes need the owner's approval (`nousergon-redline`), and who reviews; `review_policy` is an old name.
- `merge_queue`: Which workflows are ready for a merge queue.
- `issue_sync`: Keep one open issue per failing subject.
- `workflow_health` †, `workflow_health_semantics` †: Find workflows that stopped or keep failing; declare a failure that is a finding.
- `workflow_dispatch` †: Start workflows on time from a host timer.
- `workflow_oidc_permissions` †, `pr_path_guard` †, `action_pins`: Static checks on workflow files.
- `cron`: Read GitHub Actions schedules and work out how often they run.
- `pr_body_shape`, `pr_rubric` †, `review_rubric`: Check a pull request body and its review answers.
- `principles_review` †: Run review tools on a change and report only new findings.
- `private_repo_check` †: Refuse general code in a private repository.
- `repo_lines` †, `repo_roster`: Count lines per repository; read a list of repositories by role.

### Language models and retrieval

- `rag`: Store and search filings and transcripts in Postgres with pgvector.
- `egress`: Proxy that blocks secrets in requests to a model provider (`llm-egress-proxy`).
- `llm_endpoint_probe`: Test a model endpoint with a one-token request.
- `prompt_shape` †: Stop prompt changes that break prompt caching.
- `decision_capture`, `eval_artifacts`: Store an agent's decisions, and judgments about them, in S3.
- `sft`: Records for fine-tuning data.
- `context`: Collect the `AGENTS.md` files that apply to a folder.

### Market data and statistics

- `quant`: Risk, returns, attribution, factor models, transaction cost; `quant.stats` judges signals.
- `arena`: Compare a champion with challengers without inflating false wins.
- `series_contract`: Check a price series for gaps, stale rows and outliers.
- `sources`: Shapes and interfaces for news, analyst and filing sources.
- `arcticdb`: Open and read ArcticDB libraries on S3.

### Checks and tests

- `testing`: Find new tests that run no new code, swallowed exceptions, and secrets read from the environment. Command: `testing.new_tests` †.
- `pytest_time_shift`: Run a test suite as if it were some days later.
- `registry_validation`: Commands that check pinned actions and registries.
- `principles`: The rules that `principles_review` reads.
- `scan_exclusions`, `yaml_cache`, `yaml_strict`, `config_refusal`: Folders to skip in a scan; YAML parsed once; YAML that refuses repeated keys; say why a config was refused, without quoting it.

### Made for Nous Ergon's own systems

- `agent_schemas`, `contracts` †: Shapes of model output and exchanged files.
- `signals`, `universe`, `decision_set`: Read the signals file; which tickers are in scope.
- `config`: Find an experiment's config file.
- `pipeline_status`, `rehearsal`, `health`: State of the pipelines, test runs, and module health files.
- `collector_results`, `flow_doctor_fleet`: Send collector failures to flow-doctor.
- `groom_eligibility`: Which issues an automated worker may take.

## GitHub App access

`git-credential-github-app` gives Git a short-lived App token, and `nousergon-agent-pr` pushes an agent's branch, opens, reviews and merges pull requests as the App. Both need the `github_app` extra and one YAML file, where each mode lists its permissions and repositories; `nousergon-agent-pr` uses the modes `push`, `open`, `merge` and `review`. Give `review` an App of its own: GitHub lets no login approve what it opened. `ssm_prefix` names the AWS SSM parameters `github_app_id`, `github_app_installation_id` and `github_app_private_key`:

```yaml
github_app:
  owner: acme
  ssm_prefix: /example/
  modes:
    push: {permissions: {contents: write}, repositories: [widgets]}
```

```bash
git config credential.https://github.com.useHttpPath true
git config credential.https://github.com.helper "github-app --config /path/app.yaml --mode push"
git-credential-github-app --config /path/app.yaml --mode push token widgets   # print a token
```

A repository outside the mode gets no token and exit status 1. Each request logs one line to stderr with its `outcome` and `reason`, never the token.
`nousergon-agent-pr request` takes its workflow from `--workflow` or `AGENT_PR_WORKFLOW`.

`nousergon_lib.agent_pr_lambda` runs the same commands as an AWS Lambda, and `nousergon-agent-pr-call` asks it. Use it where a workflow run is billed.

## OpenTofu module

`tofu/edge-proxy` is not in the Python package. It is one Cloudflare Worker that proxies a path of each public host to another origin; [main.tf](tofu/edge-proxy/main.tf) describes its variables. Pin it by commit: `source = "git::https://github.com/nousergon/nousergon-lib.git//tofu/edge-proxy?ref=<commit>"`. Run `tofu plan -detailed-exitcode` every night and treat exit status 2 as a failure: a route that was lost or changed shows as a pending change. Pass the maps from `locals`, because OpenTofu prints the call's own line when it refuses a value.

## Contributing, security, license

[CONTRIBUTING.md](CONTRIBUTING.md) has the sign-off rule and the test setup. Report a weakness as [SECURITY.md](SECURITY.md) says, not in an issue.

AGPL-3.0-only: see [LICENSE](LICENSE) and [NOTICE](NOTICE). Versions up to 0.59.8 are MIT. Commercial licenses: brian@nousergon.ai.
