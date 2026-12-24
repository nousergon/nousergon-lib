"""Say why a config was refused without quoting its values or unknown keys."""

from __future__ import annotations

import yaml
from pydantic import BaseModel, ValidationError

from nousergon_lib.fleet_check_result import failure_location


def config_refusal(exc: Exception, *models: type[BaseModel]) -> str:
    """Report declared field names, list positions and error types, never error messages."""
    names = {name for model in models for name in model.model_fields}

    def declared(loc: tuple[int | str, ...]) -> str:
        kept: list[str] = []
        for part in loc:
            if part not in names and not (isinstance(part, int) and kept and kept[-1] in names):
                break
            kept.append(str(part))
        return ".".join(kept) or "top level"

    if isinstance(exc, ValidationError):
        return "; ".join(
            f"{declared(error['loc'])}: {error['type']}"
            for error in exc.errors(include_url=False, include_context=False, include_input=False)
        )
    if isinstance(exc, yaml.MarkedYAMLError) and exc.problem_mark is not None:
        return f"{type(exc).__name__} at line {exc.problem_mark.line + 1}"
    return failure_location(exc)
