# `cost_gate/data` — public maps, edited here by pull request

Two documents, both **edited in this repository by pull request**. Nothing generates them and there is no derive
command: the map is the public source of truth for what the gate approves.

| File | What it holds |
|---|---|
| `budget_prefixes.yaml` | Cloud service names and the billing prefixes each covers, plus the set of prefixes declared free. **No amounts.** |
| `resource_map.yaml` | `AWS::Service::Type` &rarr; billing prefix, and the two schedule bounds (`max_retry_attempts`, `min_gha_cron_interval_minutes`). |

`aws_iam_prefixes.txt` is public AWS data: it lists every IAM service prefix AWS publishes in its Policy Generator
service map (the URL is in its header). The grader reads it only to tell a glob on a real AWS service (graded) from a
glob on a word AWS does not publish, such as a Slack audience pattern (not an entitlement).

## What these files may not hold

Both maps are **public**. They carry service names, billing prefixes, resource types and two grading bounds — and
nothing else. No budget amounts, no ceilings, no account ids, no resource identifiers and no private names.
`tests/test_cost_gate_no_leak.py` asserts that over the serialised bytes (comments included: a rationale comment is
as public as a data line once the file is pushed) *and* over a closed key set, so a field nobody has thought of yet
cannot appear here at all. Widening the gate means adding a service or a prefix here, in a reviewed pull request.

The two `schedule_rules` numbers are grading bounds rather than spend: a retry ceiling and a cron-interval floor,
shipped so a bound changed here reaches every caller instead of silently diverging from the library's own defaults.

## Why they ship in the package, not behind a fetch

The gate has to run in every repo where spend is *created*, not only in the one where spend is *declared*. A private
reusable workflow cannot be called by a public repo, and a cross-repo fetch would need a credential in every caller.
Shipping the documents as package data means every repo runs the same grader from the library it already pins —
identical behaviour for a public and a private caller, no credential, and a caller whose pin is behind simply grades
against an older map rather than failing open.

## Changing them

Edit the file in a pull request here. The leak checks in `tests/test_cost_gate_no_leak.py` run with the rest of the
suite, so a change that adds an amount, an identifier or a new key shape fails the build rather than the review.
