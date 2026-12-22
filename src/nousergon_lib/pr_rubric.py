"""The review rubric answers in a pull request body, checked for form.

``RUBRIC`` declares the line ids and the statuses. ``review-rubric.md`` is the
prose for them, says how to answer, and is never read here; a test holds the
two together. Whether the evidence is true, and whether a line really does not
apply, is the reviewer's job. Problems name an id or a line number, never text
from the body.

``python -m nousergon_lib.pr_rubric --blank`` prints the block to fill in, and
``python -m nousergon_lib.pr_rubric BODY.md`` checks a body. Only the check needs
the ``[pr-body]`` extra.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple, cast

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from nousergon_lib.yaml_strict import safe_load_unique

RUBRIC_FILE = "review-rubric.md"


class Rubric(NamedTuple):
    """The rubric's line ids, and the statuses that pass and fail."""

    ids: tuple[str, ...]
    passing: tuple[str, ...]
    failing: tuple[str, ...]


RUBRIC = Rubric(
    ids=("1a", "1b", "1c", "1d", "1e", "2a", "2b", "2c", "2d", "3a", "3b", "4a", "4b", "4c"),
    passing=("met", "not_applicable"),
    failing=("unknown",),
)
STATUSES = (*RUBRIC.passing, *RUBRIC.failing)
#: Refused when one is the whole evidence, whatever its case and punctuation. So is a status word.
PLACEHOLDERS = ("todo", "tbd", "fixme", "xxx", "n/a", "none")
#: What a fence may cost to load. A filled block is a few thousand characters, three levels deep.
MAX_FENCE = 20_000
MAX_DEPTH = 20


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
    lines = [f'  {name}: {{status: {RUBRIC.failing[0]}, evidence: ""}}' for name in RUBRIC.ids]
    return "\n".join(["```yaml", "rubric:", *lines, "```"])


def _load(source: str) -> object:
    """``source`` through the strict loader. An alias or deep nesting can make a short text expensive to
    load, so the first one ends the reading."""
    depth = 0
    events = cast(Iterator[yaml.Event], yaml.parse(source, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]
    for event in events:
        depth += isinstance(event, yaml.CollectionStartEvent) - isinstance(event, yaml.CollectionEndEvent)
        if len(source) > MAX_FENCE or depth > MAX_DEPTH or getattr(event, "anchor", None) is not None:
            raise yaml.MarkedYAMLError(problem_mark=event.start_mark)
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
        # PyYAML raises more than its own error on a bad tag or date.
        except (yaml.YAMLError, ValueError, TypeError, LookupError, AttributeError, RecursionError) as error:
            mark = getattr(error, "problem_mark", None)
            line = token.map[0] + 2 + (mark.line if isinstance(mark, yaml.Mark) else 0)
            problems.append(
                f"line {line}: this `yaml` fence does not load; it needs valid YAML without repeated keys, "
                f"anchors or aliases, at most {MAX_FENCE} characters and {MAX_DEPTH} levels"
            )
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
        return [f"{name}: {shape}" for name in RUBRIC.ids if name in named] or [
            f"the block must hold `rubric:` with one entry per id in {RUBRIC_FILE}, and nothing else"
        ]
    if set(answers) - set(RUBRIC.ids):
        problems.append(f"the block has an id that is not in {RUBRIC_FILE}")
    empty = {_bare(word) for word in (*PLACEHOLDERS, *STATUSES)}
    for name in RUBRIC.ids:
        answer = answers.get(name)
        if answer is None:
            problems.append(f"{name}: missing")
        elif answer.status not in STATUSES:
            problems.append(f"{name}: status must be one of {', '.join(STATUSES)}")
        elif _bare(answer.evidence) in empty or not any(char.isalpha() for char in answer.evidence):
            problems.append(f"{name}: evidence needs words, not only one of {', '.join((*PLACEHOLDERS, *STATUSES))}")
        elif answer.status in RUBRIC.failing:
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
