"""The cost ledger: every cost line's month, kept in Postgres and published as the cost page's one table.

Generic and deterministic, with no model call. The operator's file names the bucket, the keys, the
schema and every budget (:mod:`.config`); a deployment's figures never live in this package. Run it
with ``python -m nousergon_lib.costs.ledger --config FILE --publish`` (:mod:`.run`). Forecasts use
:func:`nousergon_lib.costs.forecast_line`, credits :func:`nousergon_lib.costs.split_credit`, and the
total counts paid spend only.
"""
