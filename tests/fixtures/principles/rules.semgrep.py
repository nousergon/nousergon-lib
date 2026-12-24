"""Input for `semgrep scan --test`: `ruleid` marks code a review rejected, `ok` marks accepted code."""

import argparse
import json
import logging
import traceback

import boto3
import yaml
from botocore.exceptions import ClientError
from pydantic import BaseModel

from nousergon_lib.fleet_check_result import emit_result, failure_location

logger = logging.getLogger(__name__)
parser = argparse.ArgumentParser()


class Config(BaseModel):
    check_id: str


class Unmeasured(Exception):
    """Our own error: its author wrote the text."""


def publish_metric(namespace, healthy):
    # ruleid: hand-written-metric-beside-check-record
    boto3.client("cloudwatch").put_metric_data(
        Namespace=namespace, MetricData=[{"MetricName": "host_healthy", "Value": int(healthy), "Unit": "Count"}]
    )


def publish_heartbeat(namespace, status):
    if status == "ok":
        # ruleid: hand-written-metric-beside-check-record
        boto3.client("cloudwatch").put_metric_data(
            Namespace=namespace, MetricData=[{"MetricName": "deploy", "Value": 1, "Unit": "Count"}]
        )


def publish_counts(namespace, counts):
    # ok: hand-written-metric-beside-check-record
    boto3.client("cloudwatch").put_metric_data(
        Namespace=namespace,
        MetricData=[{"MetricName": name, "Value": float(count), "Unit": "Count"} for name, count in counts.items()],
    )
    # ok: hand-written-metric-beside-check-record
    boto3.client("cloudwatch").put_metric_data(
        Namespace=namespace, MetricData=[{"MetricName": "rows", "Value": int(counts["rows"]), "Unit": "Count"}]
    )


def probe(load_registry, io):
    try:
        load_registry()
    except Exception as exc:
        # ruleid: library-error-text-in-published-check
        problem = f"population unknown: {type(exc).__name__}: {exc}"[:300]
        io.publish_check(status="error", summary=f"NOT MEASURED: {problem}")


def write_rows(connect, rows):
    connection = None
    try:
        connection = connect()
    except Exception as exc:
        # ruleid: library-error-text-in-published-check
        return {"rows": len(rows), "error": f"{type(exc).__name__}: {exc}"[:300].replace("\n", " ")}
    finally:
        if connection is not None:
            connection.close()


def report(measure):
    try:
        summary = measure()
    except Exception as exc:
        # ruleid: library-error-text-in-published-check
        summary = str(exc) if isinstance(exc, Unmeasured) else f"{type(exc).__name__}: {exc}"[:400]
    emit_result(summary=summary)


def load_settings(load):
    try:
        return load()
    except (OSError, ValueError) as exc:
        # ruleid: library-error-text-in-published-check
        parser.error(str(exc))


def reason(exc: BaseException) -> str:
    # ruleid: library-error-text-in-published-check
    return f"{type(exc).__name__}: {exc}".splitlines()[0][:200]


def envelope_landed(read, key):
    try:
        return read(key)
    except ClientError as exc:
        # ruleid: library-error-text-in-published-check
        logger.error("check envelope not readable at %s: %s", key, exc)
        return False


def log_failure(measure):
    try:
        measure()
    except Exception:
        # ruleid: library-error-text-in-published-check
        emit_result(summary=traceback.format_exc())


def every_form_of_f_string(measure):
    try:
        measure()
    except Exception as exc:
        # ruleid: library-error-text-in-published-check
        emit_result(summary=f"not measured: {exc!r}")
        # ruleid: library-error-text-in-published-check
        emit_result(summary=f"{exc!s:>40}")
        # ruleid: library-error-text-in-published-check
        emit_result(summary="not measured: " f"{exc}")
        # ruleid: library-error-text-in-published-check
        emit_result(summary=f"{exc or 'no text'}")
        # ok: library-error-text-in-published-check
        emit_result(summary="failed " f"with code {exc.code} at {failure_location(exc)}")
        # ok: library-error-text-in-published-check
        failures = [{exc}, {exc: 1}, {"error": exc}]
        return failures


def safe_report(measure):
    try:
        summary = measure()
    except Exception as exc:
        # ok: library-error-text-in-published-check
        reason = str(exc) if isinstance(exc, Unmeasured) else type(exc).__name__
        summary = f"not recorded: {reason}"
    emit_result(summary=summary)


def safe_reason(exc: BaseException) -> str:
    if isinstance(exc, Unmeasured):
        # ok: library-error-text-in-published-check
        return str(exc)
    return type(exc).__name__


def own_error(measure):
    try:
        measure()
    except Unmeasured as exc:
        # ok: library-error-text-in-published-check
        parser.error(str(exc))


def absent(read):
    try:
        read()
    except Exception as exc:
        # ok: library-error-text-in-published-check
        return "NoSuchKey" in str(exc)


def location_only(run):
    try:
        run()
    except Exception as exc:
        # ok: library-error-text-in-published-check
        return failure_location(exc)


def main(argv=None):
    args = parser.parse_args(argv)
    # ruleid: rejected-config-value-in-traceback
    config = Config.model_validate(yaml.safe_load(args.config.read_text()))
    try:
        # ok: rejected-config-value-in-traceback
        config = Config.model_validate(yaml.safe_load(args.config.read_text()))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.error("config refused: %s", type(exc).__name__)
        return 2
    try:
        # ok: rejected-config-value-in-traceback
        config = Config.model_validate(yaml.safe_load(args.config.read_text()))
    except ValueError:
        return 2
    else:
        logger.info("config read")
    try:
        # ok: rejected-config-value-in-traceback
        config = Config.model_validate(yaml.safe_load(args.config.read_text()))
    except ValueError:
        return 2
    finally:
        logger.info("config read")
    try:
        # ok: rejected-config-value-in-traceback
        config = Config.model_validate(yaml.safe_load(args.config.read_text()))
    except ValueError:
        return 2
    else:
        logger.info("config accepted")
    finally:
        logger.info("config read")
    try:
        # ruleid: rejected-config-value-in-traceback
        config = Config.model_validate(yaml.safe_load(args.config.read_text()))
    finally:
        logger.info("config read")
    # ok: rejected-config-value-in-traceback
    print(json.dumps(Config.model_validate(config).model_dump()))
    return 0


def install(run, name: str = "tool") -> None:  # a header with a colon in it
    # ok: fleet-dependency-pin-home
    """Install what the lock names. A lock with krepis==0.54.0 failed."""
    # ok: fleet-dependency-pin-home
    # nousergon-lib==0.124.130 was the last release without it.
    run(name)  # ok: fleet-dependency-pin-home
    run(name)  # as krepis==0.54.0 did
    # ruleid: fleet-dependency-pin-home
    run(name, "krepis==0.54.0")  # why
    # ruleid: fleet-dependency-pin-home
    run("""pip install 'nousergon-lib @ git+https://example.com/lib@v0.124.130#egg=lib'""")


class Installer:
    # ok: fleet-dependency-pin-home
    """Replaces krepis==0.54.0."""

    # ruleid: fleet-dependency-pin-home
    needs = ["krepis==0.54.0"]


# The inline metadata of a script is what an installer reads.
# ruleid: fleet-dependency-pin-home
# dependencies = ["krepis==0.54.0"]
# ruleid: fleet-dependency-pin-home
#   "krepis==0.54.0",
# ruleid: fleet-dependency-pin-home
# constraint-dependencies = ["krepis==0.54.0"]
