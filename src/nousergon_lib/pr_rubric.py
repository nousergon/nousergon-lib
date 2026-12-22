"""The review rubric answers in a pull request body, checked for form.

``review-rubric.md`` is the only home of the rubric's lines, the answer format
and the status words; this module reads the ids and statuses from it. Whether
the evidence is true, and whether a line really does not apply, is the
reviewer's job. Problems name an id or a line number, never text from the body.

``python -m nousergon_lib.pr_rubric --blank`` prints the block to fill in, and
``python -m nousergon_lib.pr_rubric BODY.md`` checks a body. Only the check needs
the ``[pr-body]`` extra.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import NamedTuple, cast

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from nousergon_lib.yaml_strict import safe_load_unique

RUBRIC_FILE = "review-rubric.md"
#: Refused when one is the whole evidence, whatever its case and punctuation. So is a status word.
PLACEHOLDERS = ("todo", "tbd", "fixme", "xxx", "n/a", "none")
#: A filled block is a few thousand characters; a longer one is not answers.
MAX_BLOCK = 20_000
#: The document, ``rubric`` and one answer.
_DEPTH = 3
_LINE = re.compile(r"- \*\*(\d[a-z]) [^*]+\.\*\* .+\.")
_STATUS = re.compile(r"- `(\w+)` (passes|fails): .+\.")
_LIST = re.compile(r"\s*(?:[-+]|\*(?!\*)|\d+[.)])")
#: A damaged or quoted ``rubric:`` line still marks its fence as a rubric block.
_RUBRIC_KEY = re.compile(r"^[^\w\n]*rubric[^\w\n]*:", re.MULTILINE | re.IGNORECASE)


class Answer(BaseModel):
    """One rubric line's answer."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: str
    evidence: str


class Block(BaseModel):
    """The whole fenced block."""

    model_config = ConfigDict(strict=True, extra="forbid")

    rubric: dict[str, Answer]


class Rubric(NamedTuple):
    """What the rubric file declares: its line ids, and the statuses that pass and fail."""

    ids: list[str]
    passing: list[str]
    failing: list[str]


def load_rubric() -> Rubric:
    """The packaged rubric. Raises unless every list line has its full form and the count is the stated one."""
    text = files("nousergon_lib").joinpath(RUBRIC_FILE).read_text(encoding="utf-8")
    if not text.replace("\n", "").isprintable():
        raise ValueError(f"{RUBRIC_FILE} holds a control character")
    rubric = Rubric([], [], [])
    for line in text.split("\n"):
        if match := _LINE.fullmatch(line):
            rubric.ids.append(match[1])
        elif match := _STATUS.fullmatch(line):
            (rubric.passing if match[2] == "passes" else rubric.failing).append(match[1])
        elif _LIST.match(line):
            raise ValueError(f"{RUBRIC_FILE} has a damaged line")
    names = [*rubric.ids, *rubric.passing, *rubric.failing]
    if not all(rubric) or len(set(names)) != len(names) or f"This rubric has {len(rubric.ids)} lines." not in text:
        raise ValueError(f"{RUBRIC_FILE} is incomplete")
    return rubric


def blank_block() -> str:
    """The block to fill in. It fails the check until every line is answered."""
    rubric = load_rubric()
    lines = [f'  {name}: {{status: {rubric.failing[0]}, evidence: ""}}' for name in rubric.ids]
    return "\n".join(["```yaml", "rubric:", *lines, "```"])


def _forbidden_line(source: str) -> int | None:
    """The line, from 0, of the first list, anchor, alias or too deep mapping. The answers need none, and
    each can make a short text expensive to load, so this stops at the first one."""
    depth = 0
    events = cast(Iterator[yaml.Event], yaml.parse(source, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]
    for event in events:
        depth += isinstance(event, yaml.MappingStartEvent) - isinstance(event, yaml.MappingEndEvent)
        anchored = isinstance(event, yaml.NodeEvent) and event.anchor is not None
        if anchored or depth > _DEPTH or isinstance(event, yaml.SequenceStartEvent):
            return event.start_mark.line
    return None


def _rubric_blocks(body: str) -> list[tuple[int, str]]:
    """The first line number and text of each top-level fence with a ``rubric:`` line, whatever its label.
    Read from the raw text, so a block YAML cannot read still counts."""
    from markdown_it import MarkdownIt  # only [pr-body] installs it

    return [
        (token.map[0] + 2, token.content)
        for token in MarkdownIt("commonmark").parse(body)
        if token.type == "fence" and token.level == 0 and token.map and _RUBRIC_KEY.search(token.content)
    ]


def _bare(text: str) -> str:
    return "".join(char for char in text.casefold() if char.isalnum())


def check_rubric(body: str) -> list[str]:
    """What is wrong with the rubric block in ``body``; empty when every line is answered."""
    rubric = load_rubric()
    blocks = _rubric_blocks(body)
    if len(blocks) != 1:
        return [f"{'more than one' if blocks else 'no'} top-level rubric block found; see {RUBRIC_FILE}"]
    first, source = blocks[0]
    if len(source) > MAX_BLOCK:
        return [f"the block is longer than {MAX_BLOCK} characters"]
    try:
        if (forbidden := _forbidden_line(source)) is not None:
            return [f"line {first + forbidden}: a list, an anchor, an alias or a nested mapping is not allowed"]
        answers = Block.model_validate(safe_load_unique(source)).rubric
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        line = first + (mark.line if isinstance(mark, yaml.Mark) else 0)
        return [f"line {line}: not valid YAML, or the mapping that starts here repeats a key"]
    except ValidationError as error:
        named = {str(problem["loc"][1]) for problem in error.errors() if len(problem["loc"]) > 1}
        shape = "must hold a status and evidence, both text, and nothing else"
        return [f"{name}: {shape}" for name in rubric.ids if name in named] or [
            f"the block must hold `rubric:` with one entry per id in {RUBRIC_FILE}, and nothing else"
        ]
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError):  # PyYAML's own, on a bad tag or date
        return [f"line {first}: the block holds a value YAML cannot read"]
    statuses = [*rubric.passing, *rubric.failing]
    empty = {_bare(word) for word in (*PLACEHOLDERS, *statuses)}
    problems = [f"the block has an id that is not in {RUBRIC_FILE}"] if set(answers) - set(rubric.ids) else []
    for name in rubric.ids:
        answer = answers.get(name)
        if answer is None:
            problems.append(f"{name}: missing")
        elif answer.status not in statuses:
            problems.append(f"{name}: status must be one of {', '.join(statuses)}")
        elif _bare(answer.evidence) in empty or not any(char.isalpha() for char in answer.evidence):
            problems.append(f"{name}: evidence needs words, not only one of {', '.join((*PLACEHOLDERS, *statuses))}")
        elif answer.status in rubric.failing:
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
