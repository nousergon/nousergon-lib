"""The review rubric answers in a pull request body, checked for form.

``review_rubric`` holds the rubric, the statuses and the rules this module
applies. Whether the evidence is true, and whether a line really does not apply,
is the reviewer's job. Problems name an id or a line number, never text from the
body.

``python -m nousergon_lib.pr_rubric --blank`` prints the block to fill in, and
``python -m nousergon_lib.pr_rubric BODY.md`` checks a body. Only the check needs
the ``[pr-body]`` extra.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import cast

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from nousergon_lib.review_rubric import (
    EVIDENCE_RULE,
    FENCE_RULE,
    LINES,
    MAX_DEPTH,
    MAX_FENCE,
    PLACEHOLDERS,
    STATUSES,
)
from nousergon_lib.yaml_strict import safe_load_unique

RUBRIC_FILE = "review-rubric.md"


IDS = tuple(line.id for line in LINES)
PASSES = {status.name: status.passes for status in STATUSES}


class Answer(BaseModel):
    """One rubric line's answer."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: str
    evidence: str


class Block(BaseModel):
    """The whole fenced block."""

    model_config = ConfigDict(strict=True, extra="forbid")

    rubric: dict[str, Answer]


def blank_block() -> str:
    """The block to fill in. It fails the check until every line is answered."""
    failing = next(name for name, passes in PASSES.items() if not passes)
    lines = [f'  {name}: {{status: {failing}, evidence: ""}}' for name in IDS]
    return "\n".join(["```yaml", "rubric:", *lines, "```"])


def _load(source: str) -> object:
    """``source`` through the strict loader. An alias or deep nesting can make a short text expensive to
    load, so the first one ends the reading."""
    depth = documents = 0
    events = cast(Iterator[yaml.Event], yaml.parse(source, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]
    for event in events:
        documents += isinstance(event, yaml.DocumentStartEvent)
        depth += isinstance(event, yaml.CollectionStartEvent) - isinstance(event, yaml.CollectionEndEvent)
        if len(source) > MAX_FENCE or depth > MAX_DEPTH or getattr(event, "anchor", None) is not None:
            raise yaml.MarkedYAMLError(problem_mark=event.start_mark)
    if not documents:
        raise yaml.YAMLError("no document")
    return safe_load_unique(source)


def _bare(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def check_rubric(body: str) -> list[str]:
    """What is wrong with the rubric block in ``body``; empty when every line is answered."""
    from markdown_it import MarkdownIt  # only [pr-body] installs it

    blocks: list[object] = []
    problems: list[str] = []
    for token in MarkdownIt("commonmark").parse(body):
        if token.type != "fence" or token.level or token.info.strip() != "yaml" or not token.map:
            continue
        try:
            loaded = _load(token.content)
        # PyYAML raises more than its own error on a bad tag, date or number.
        except (
            yaml.YAMLError,
            ArithmeticError,
            AttributeError,
            LookupError,
            RecursionError,
            TypeError,
            ValueError,
        ) as error:
            mark = getattr(error, "problem_mark", None)
            line = token.map[0] + 2 + (mark.line if isinstance(mark, yaml.Mark) else 0)
            problems.append(f"line {line}: this `yaml` fence does not load; it must hold {FENCE_RULE}")
            continue
        if isinstance(loaded, dict) and "rubric" in loaded:
            blocks.append(cast(object, loaded))
    if problems:
        return problems
    if len(blocks) != 1:
        return [
            f"{len(blocks)} top-level `yaml` fences with the key `rubric`; exactly one is needed, see {RUBRIC_FILE}"
        ]
    try:
        answers = Block.model_validate(blocks[0]).rubric
    except ValidationError as error:
        named = {str(problem["loc"][1]) for problem in error.errors() if len(problem["loc"]) > 1}
        shape = "must hold a status and evidence, both text, and nothing else"
        return [f"{name}: {shape}" for name in IDS if name in named] or [
            f"the block must hold `rubric:` with one entry per id in {RUBRIC_FILE}, and nothing else"
        ]
    if set(answers) - set(IDS):
        problems.append(f"the block has an id that is not in {RUBRIC_FILE}")
    empty = {_bare(word) for word in (*PLACEHOLDERS, *PASSES)}
    for name in IDS:
        answer = answers.get(name)
        if answer is None:
            problems.append(f"{name}: missing")
        elif answer.status not in PASSES:
            problems.append(f"{name}: status must be one of {', '.join(PASSES)}")
        elif _bare(answer.evidence) in empty or not any(char.isalpha() for char in answer.evidence):
            problems.append(f"{name}: evidence needs {EVIDENCE_RULE}")
        elif not PASSES[answer.status]:
            problems.append(f"{name}: {answer.status}, so not ready for review")
    return problems


def main() -> int:
    """Exit 1 when the rubric is not fully answered, 2 when it could not be checked."""
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.pr_rubric",
        description="Check the form of the rubric answers in a pull request body. "
        "Whether the evidence is true, and whether a line really does not apply, is the reviewer's job.",
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("body", nargs="?", type=Path, help="file holding the pull request body")
    source.add_argument("--blank", action="store_true", help="print the block to fill in")
    args = parser.parse_args()
    try:
        if args.blank:
            print(blank_block())
            return 0
        problems = check_rubric(args.body.read_text(encoding="utf-8"))
    except (ImportError, OSError, ValueError) as error:
        print(f"the rubric could not be checked: {type(error).__name__}")
        return 2
    print("\n".join(problems) or "every rubric line is answered; the reviewer checks the evidence")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
