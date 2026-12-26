"""Read a check's config file and say why it was refused."""

from __future__ import annotations

import argparse
import json
from collections.abc import Sequence
from pathlib import Path
from typing import TypeVar

import yaml
from pydantic import BaseModel

from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.yaml_strict import safe_load_unique

ConfigT = TypeVar("ConfigT", bound=BaseModel)


def read_config(
    parser: argparse.ArgumentParser,
    argv: Sequence[str] | None,
    model: type[ConfigT],
    *parts: type[BaseModel],
    component: str,
) -> tuple[ConfigT, bool] | None:
    """Parse ``--config`` and ``--publish``, then load and validate the config.

    Returns the config and whether ``--publish`` was given, or ``None`` after
    printing one refusal line naming the field and error kind, never a value.
    """
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument("--publish", action="store_true",
                            help="store the record; only the unit file passes this")
    args, unknown = parser.parse_known_args(argv)
    if unknown:
        parser.error("unrecognized arguments")  # argparse's own text repeats them
    try:
        config = model.model_validate(safe_load_unique(args.config.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(json.dumps({"component": component, "step": "config", "status": "error",
                          "reason": config_refusal(exc, model, *parts)}), flush=True)
        return None
    return config, bool(args.publish)
