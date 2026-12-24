# nousergon-lib

[![Python](https://img.shields.io/pypi/pyversions/nousergon-lib)](https://pypi.org/project/nousergon-lib/)
[![License](https://img.shields.io/github/license/nousergon/nousergon-lib)](LICENSE)
[![Coverage](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/nousergon/nousergon-lib/badges/coverage.json)](https://github.com/nousergon/nousergon-lib/actions/workflows/test.yml)

The shared Python library of the [Nous Ergon](https://nousergon.ai) products. It holds the code that more than one repository needs to deploy, watch and review itself: scheduled checks, host deployment, release and merge tooling, cost records and gates. General AWS and LLM building blocks live in [krepis](https://github.com/nousergon/krepis).

It holds no trading logic, model weights or agent prompts. Deployment facts are inputs, never code.

## Install

```bash
pip install nousergon-lib
```

Releases are frequent, and before 1.0 a minor version may break a caller. Pin an exact version. The optional extras are listed in [`pyproject.toml`](pyproject.toml); a module that needs one names it when the import fails.

## Modules

Each module's docstring is its documentation: what it does, its configuration and its command line. Read it with `python -m pydoc nousergon_lib.<module>`. Most checks and tools run as `python -m nousergon_lib.<module> --help`.

| Area | Modules |
|---|---|
| Scheduled checks | `run_check` runs one check: measure, derive the verdict, publish it, return the exit status. Built on it: `actions_billing`, `alert_delivery`, `open_asks`, `repo_lines`, `retired_uses`, `spend`, `success_share`, `workflow_health` |
| Records | `run_manifest` (one record per execution), `agent_heartbeat` (heartbeat and structured log line), `fleet_check_result`, `component_registry` (one YAML declaration per component), `console_metrics` (check results into Postgres), `costs` (FOCUS cost lines) |
| Hosts | `host_deploy` and `host_release` bring a systemd host to its product's configuration and hash-locked release; `host_files` checks nginx and cloud-init files; `release_channel` publishes the release and `release_follow` moves a pin to it |
| Pull requests | `agent_pr` opens and merges as a GitHub App, `github_app` mints its tokens, `merge_policy`, `redline`, `pr_rubric`, `review_rubric`, `principles_review`, `cost_gate`, `private_repo_check` |
| GitHub | `github_http`, `github_repos`, `merge_queue`, `workflow_dispatch`, `cron`, `action_pins` |
| Arena | `arena` scores challengers against a champion; `gates` reads the phase ladder |
| Data | `arcticdb`, `artifact_freshness`, `artifact_resolution`, `contracts`, `preflight` |
| AWS | `spot_dispatch`, `sf_recovery`, `env` (one setting selects the environment) |

`alerts`, `cost`, `dates`, `ec2_spot`, `http_retry`, `locks`, `logging`, `secrets`, `telegram` and `trading_calendar` re-export krepis modules for existing callers. Import krepis in new code.

The other modules are helpers of these or serve older products that are being retired. Do not add a caller to one.

## Shared policy

`nousergon_lib.merge_policy` says who writes a change, who reviews it and what it waits for before it merges, from its complexity label and whether it is a red line. A low change that is no red line merges on green checks. Mid, high, missing, unknown and ambiguous complexity need a pass on that exact head from another model family. A red line needs that pass and the owner's approval.

`nousergon_lib.redline` says what a red line is. Its rules read the change; a repository adds its own paths in `redline-policy.yaml` at its root, read from the base of a change by both the pull request check and `agent_pr`. `python -m nousergon_lib.redline.approval --approver LOGIN` checks the owner's approval in GitHub Actions.

## OpenTofu modules

`tofu/` is not part of the Python package. Pin a module by commit: `source = "git::https://github.com/nousergon/nousergon-lib.git//tofu/edge-proxy?ref=<commit>"`.

- `edge-proxy`: one Cloudflare Worker that proxies one path of each public host to another origin, its routes, and checks on every route in the zone. A route of its own that was lost or changed shows as a pending change, so a nightly check must run `tofu plan -detailed-exitcode` and treat 2 as a failure. Pass the maps from `locals`: OpenTofu prints the call's own line when it refuses a value. A failed live check names the configured route.

## Development

```bash
git clone https://github.com/nousergon/nousergon-lib.git
cd nousergon-lib
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev,rag,rag-parquet,rag-local-ann,arcticdb,quant,quant-xs,quant-stats,contracts,github-app]"
pytest
```

Code belongs here when at least two repositories would otherwise keep their own copy. See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

AGPL-3.0-only — see [LICENSE](LICENSE) and [NOTICE](NOTICE). Versions up to and
including `0.59.8` were released under the MIT License and remain available
under those terms; all subsequent versions (`0.60.0`+) are AGPL-3.0-only.
Commercial licenses are available — contact brian@nousergon.ai. External
contributions require DCO sign-off under the MIT inbound license (see
[CONTRIBUTING.md](CONTRIBUTING.md)).
