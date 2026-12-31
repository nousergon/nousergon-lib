# Review rubric
<!-- Generated from review_rubric.py, which says how. Edit that file, not this one. -->

Builders and reviewers read this same file. The author answers every line in the pull request body; the reviewer uses the lines to look for defects and passes or fails by the rule below.

Each line has a stable id. This rubric has 14 lines. A new kind of finding adds a line. A kind that repeats also gets an automated check.

**Pass or fail.** A change fails only when a defect is shown, with all three of these:
1. **Real trigger:** a caller, file, setting or past event that exists today causes it. For a leak, lost data, a wrong trade or wrong spend, something normal use could plausibly cause is enough.
2. **Material harm:** something breaks or gives wrong results in use, a secret or private data gets out, money or trading is at risk, data is lost, a guard is loosened, or there is no way back.
3. **This change causes it,** or the change doesn't do what it claims.

Everything else goes into the answer as a note with its file and line, and the change passes. A missed section below is such a note unless it does material harm. The 14 lines only say where to look; a review doesn't judge them one by one. A re-review looks only at the earlier findings and what changed since.

## How to answer
The pull request body holds one fenced `yaml` block like this one, with an entry for every numbered line below. The example shows three of them. `python -m nousergon_lib.pr_rubric --blank` prints the whole block to fill in.

```yaml
rubric:
  1a: {status: met, evidence: "loader.py:41 raises on an unreadable file; test_unreadable_file_is_error"}
  1c: {status: not_applicable, evidence: "stores nothing and calls nothing external"}
  1d: {status: unknown, evidence: "alarm not yet seen firing; needs a live run"}
```

The status is one of these words:
- `met` passes: the change meets the line, and the evidence says where to see it.
- `not_applicable` passes: the line cannot apply to this change, and the evidence says why.
- `unknown` fails: you are unsure, have not tested it or have not met it yet, so the change is not ready for review.

Evidence is always needed: words, not only one of todo, tbd, fixme, xxx, n/a, none, met, not_applicable, unknown.

Keep the block in the shape shown, with one entry per id. It is a fence labelled exactly `yaml` at the top level of the body; one in a list, a quote or a comment does not count. Every top-level `yaml` fence must hold one YAML document that PyYAML's safe loader reads, with keys that differ as text, without anchors, aliases, merge keys, custom tags or tabs as separators, at most 20000 characters and 20 levels. Exactly one has the key `rubric`. Give any other example another label.

`python -m nousergon_lib.pr_rubric BODY.md` checks the form and names each rule the block breaks. It needs `pip install "nousergon-lib[pr-body]"`. The reviewer checks that the evidence is true and that a line marked as not applying really does not apply.

## 1. Fixes the whole class of failure, and adds the alarm that would have caught it
- **1a Fail closed.** Missing, stale, partial, malformed or unreadable data gives "unknown" or an error. It is never healthy, zero or empty, and it never overwrites good stored state.
- **1b Really measured.** A check says "ok" only after making every comparison it was configured to make. Nothing measured, a missing mapping or a skipped branch is an error.
- **1c Safe to run twice.** A rerun, a rerun after a failure at any step, and two overlapping runs all end in the same correct state. No alert is lost or repeated.
- **1d Seen when it stops.** Failure and silence both reach a stored record and an alarm someone acts on. A failed publish never leaves an old "ok" standing past its cadence.
- **1e No leaks.** No secret, rejected input value or raw exception text appears in a record, log, message or exit text. Report the exception type and code location only.

## 2. Solves it the standard way, and adds nothing that already exists
- **2a Standard named.** The change names the platform feature, standard or package considered, and why it does or does not fit.
- **2b Reuses the shared path.** Publishing, config loading, HTTP, installing, deploying and scheduling use the existing nousergon-lib or krepis module. A second implementation needs a reason.
- **2c Whole syntax.** A parser or pattern covers the forms in use and refuses the rest. Prefer a real parser.
- **2d True to the real tool.** Test fakes fail in the ways the real service fails. Each test covers a line or branch that nothing else covers, or keeps a real failure out of production, and is named for the failure it prevents.

## 3. Deletes what it replaces, and leaves nothing unused
- **3a Replaced code goes.** The change deletes what it replaces, or names where and when that happens.
- **3b Everything has a caller.** New code has a production caller in this change, or the named next change adds it. A new setting has one name, and something reads it. Runtime dependencies are declared as runtime.

## 4. Keeps one home for each fact
- **4a No fact typed twice.** A value, rule or list lives in one place and everything else reads it.
- **4b Private and per-operator facts are config.** Public code holds no account, host, resource name, price or operator-specific constant.
- **4c Claims match the code.** Docs and the pull request body say only what the code does and what was actually run, at this head.
