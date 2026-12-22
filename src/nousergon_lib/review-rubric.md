# Review rubric

Builders and reviewers read this same file. The author answers every line in the pull request body; the reviewer checks every line against the code.

Each line has a stable id. This rubric has 14 lines. A new kind of finding adds a line. A kind that repeats also gets an automated check.

**What blocks.** A finding fails the change only if it breaks a numbered line on a path production uses. The reviewer cites the line id, the input and the result. Everything else is a note for later and does not fail the change.

**Re-reviews.** Check the earlier findings and the new diff. Do not start over. A new blocking finding in unchanged code counts only if it breaks a line on a production path, and says why the earlier round missed it.

## How to answer
The pull request body holds exactly one fenced `yaml` block that starts with `rubric:` and has one entry for every line below. `python -m nousergon_lib.pr_rubric --blank` prints the block to fill in. This example shows three of the entries:

```yaml
rubric:
  1a: {status: met, evidence: "loader.py:41 raises on an unreadable file; test_unreadable_file_is_error"}
  1c: {status: not_applicable, evidence: "stores nothing and calls nothing external"}
  1d: {status: unknown, evidence: "alarm not yet seen firing; needs a live run"}
```

- `status` is `met`, `not_applicable` or `unknown`. Use `unknown` when you are unsure, have not tested it or have not met it yet. A change with an `unknown` is not ready for review.
- `evidence` is always needed and must be real text. For `not_applicable` it is the reason. If you have none yet, the status is `unknown`.
- `python -m nousergon_lib.pr_rubric BODY.md` names any form rule an answer breaks. It needs `pip install "nousergon-lib[pr-body]"`. It checks the form only. The reviewer checks that the evidence is true and that a `not_applicable` line really does not apply.

## 1. Fixes the whole class of failure, and adds the alarm that would have caught it
- **1a Fail closed.** Missing, stale, partial, malformed or unreadable data gives "unknown" or an error. It is never healthy, zero or empty, and it never overwrites good stored state.
- **1b Really measured.** A check says "ok" only after making every comparison it was configured to make. Nothing measured, a missing mapping or a skipped branch is an error.
- **1c Safe to run twice.** A rerun, a rerun after a failure at any step, and two overlapping runs all end in the same correct state. No alert is lost or repeated.
- **1d Seen when it stops.** Failure and silence both reach a stored record and an alarm someone acts on. A failed publish never leaves an old "ok" standing past its cadence.
- **1e No leaks.** No secret, rejected input value or raw exception text appears in a record, log, message or exit text. Report the exception type and code location only.

## 2. Solves it the standard way, and adds nothing that already exists
- **2a Standard named.** The change names the platform feature, standard or package considered, and why it does or does not fit.
- **2b Reuses the shared path.** Publishing, config loading, HTTP, installing, deploying and scheduling use the existing nousergon-lib or krepis module. A second implementation fails.
- **2c Whole syntax.** A parser or pattern covers every form the real format allows, or refuses what it does not cover. Prefer a real parser.
- **2d True to the real tool.** Test fakes fail in the ways the real service fails. Each test is named for the production failure it prevents.

## 3. Deletes what it replaces, and leaves nothing unused
- **3a Replaced code goes.** The change deletes what it replaces, or names where and when that happens.
- **3b Everything has a caller.** New code has a production caller in this change, or the named next change adds it. Runtime dependencies are declared as runtime.

## 4. Keeps one home for each fact
- **4a No fact typed twice.** A value, rule or list lives in one place and everything else reads it.
- **4b Private and per-operator facts are config.** Public code holds no account, host, resource name, price or operator-specific constant.
- **4c Claims match the code.** Docs and the pull request body say only what the code does and what was actually run, at this head.
