"""``raise_for_boto_error`` turns an AWS error into the exception its callers handle."""

from __future__ import annotations

import pytest

from nousergon_lib.pipeline_status.read import (
    PipelineStatusError,
    SFNAccessDenied,
    SFNNoExecutions,
    SFNThrottled,
    paged_execution_history,
    raise_for_boto_error,
)


def _aws_error(code: str, message: str = "test") -> Exception:
    exc = Exception(message)
    exc.response = {"Error": {"Code": code, "Message": message}}  # type: ignore[attr-defined]
    return exc


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        ("AccessDeniedException", SFNAccessDenied),
        ("ThrottlingException", SFNThrottled),
        ("ExecutionDoesNotExist", SFNNoExecutions),
        ("SomethingNew", PipelineStatusError),
    ],
)
def test_each_aws_error_code_becomes_its_own_exception(code: str, expected: type[Exception]) -> None:
    exc = _aws_error(code)
    with pytest.raises(PipelineStatusError) as caught:
        raise_for_boto_error(exc, "ListExecutions")
    assert type(caught.value) is expected
    assert "ListExecutions" in str(caught.value)
    assert caught.value.__cause__ is exc


def _advice(message: str) -> str:
    """What the error tells the reader to do, without AWS's own words, which name the role too."""
    with pytest.raises(SFNAccessDenied) as caught:
        raise_for_boto_error(_aws_error("AccessDeniedException", message), "ListExecutions")
    return str(caught.value).partition("Boto3 detail:")[0]


def test_the_advice_names_the_role_that_was_denied() -> None:
    message = "User: arn:aws:sts::123456789012:assumed-role/some-reader-role/i-0 is not authorized"
    assert "the calling role (some-reader-role)" in _advice(message)


def test_the_advice_names_no_role_when_aws_names_none() -> None:
    assert "the calling role (see the boto3 detail" in _advice("access denied, no principal given")


def test_a_denied_history_read_names_its_own_action() -> None:
    class Denied:
        def get_execution_history(self, **_: object) -> dict[str, object]:
            raise _aws_error("AccessDeniedException")

    with pytest.raises(SFNAccessDenied, match="states:GetExecutionHistory denied"):
        paged_execution_history(Denied(), "arn:aws:states:us-east-1:123456789012:execution:m:1")  # type: ignore[arg-type]
