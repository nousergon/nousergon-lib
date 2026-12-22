"""The review rubric answers in a pull request body, checked for form.

``review-rubric.md`` holds the rubric's lines and says how to answer them: one
fenced ``yaml`` block, one entry per line. Only a fence at the top level of the
body, labelled ``yaml`` or ``yml`` and opening with ``rubric:``, counts; one in
a list, a quote or a comment, or with another label, is ignored. This module only checks that form.
Whether the evidence is true, and whether a line really does not apply, is the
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
from itertools import islice
from pathlib import Path
from typing import Annotated, Literal, cast, get_args

import yaml
from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError

from nousergon_lib.yaml_strict import safe_load_unique

RUBRIC_FILE = "review-rubric.md"
MIN_EVIDENCE = 10
MIN_WORDS = 2
UNFINISHED = ("todo", "tbd", "fixme", "xxx")
#: A filled block is a few thousand characters; a longer one is not answers.
MAX_BLOCK = 20_000
#: The document, ``rubric`` and one answer.
_DEPTH = 3
_WORD = re.compile(r"[^\W_]+")

Status = Literal["met", "not_applicable", "unknown"]


def _evidence(text: str) -> str:
    words = _WORD.findall(text.lower())
    if len(text.strip()) < MIN_EVIDENCE or len(words) < MIN_WORDS or set(words) & set(UNFINISHED):
        raise ValueError("not evidence")
    return text


class Answer(BaseModel):
    """One rubric line's answer."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Status
    evidence: Annotated[str, AfterValidator(_evidence)]


class Block(BaseModel):
    """The whole fenced block."""

    model_config = ConfigDict(strict=True, extra="forbid")

    rubric: dict[str, Answer]


_FIELD_RULES = {
    "status": f"status must be one of {', '.join(get_args(Status))}",
    "evidence": f"evidence must be text of at least {MIN_EVIDENCE} characters and {MIN_WORDS} words, "
    f"without {', '.join(UNFINISHED)}",
}


def rubric_ids() -> list[str]:
    """The packaged rubric's ids. Raises unless it holds as many lines as it says."""
    text = files("nousergon_lib").joinpath(RUBRIC_FILE).read_text(encoding="utf-8")
    ids = re.findall(r"^- \*\*(\d[a-z]) [^*]+\*\* \S", text, re.MULTILINE)
    if not ids or len(set(ids)) != len(ids) or f"This rubric has {len(ids)} lines." not in text:
        raise ValueError(f"{RUBRIC_FILE} does not hold the number of lines it states")
    return ids


def blank_block() -> str:
    """The block to fill in. It fails the check until every line is answered."""
    lines = [f'  {name}: {{status: unknown, evidence: ""}}' for name in rubric_ids()]
    return "\n".join(["```yaml", "rubric:", *lines, "```"])


def _events(source: str) -> Iterator[yaml.Event]:
    return cast(Iterator[yaml.Event], yaml.parse(source, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]


def _opens_rubric(source: str) -> bool:
    """Whether ``source`` is a mapping whose first key is ``rubric``, even if a later line is not valid YAML."""
    try:
        opening = list(islice(_events(source), 4))  # stream, document, mapping, first key
    except yaml.YAMLError:
        return False
    return isinstance(opening[-1], yaml.ScalarEvent) and opening[-1].value == "rubric"


def _forbidden_line(source: str) -> int | None:
    """The line, from 0, of the first list, anchor, alias or too deep mapping. The answers need none, and
    each can make a short text expensive to load, so this stops at the first one."""
    depth = 0
    for event in _events(source):
        depth += isinstance(event, yaml.MappingStartEvent) - isinstance(event, yaml.MappingEndEvent)
        anchored = isinstance(event, yaml.NodeEvent) and event.anchor is not None
        if anchored or depth > _DEPTH or isinstance(event, yaml.SequenceStartEvent):
            return event.start_mark.line
    return None


def rubric_blocks(body: str) -> list[tuple[int, str]]:
    """The first line number and text of each fence in ``body`` that counts as a rubric block."""
    from markdown_it import MarkdownIt  # only [pr-body] installs it

    return [
        (token.map[0] + 2, token.content)
        for token in MarkdownIt("commonmark").parse(body)
        if token.type == "fence" and token.level == 0 and token.map
        if token.info.lower().split()[:1] in (["yaml"], ["yml"]) and _opens_rubric(token.content)
    ]


def check_rubric(body: str) -> list[str]:
    """What is wrong with the rubric block in ``body``; empty when every line is answered."""
    ids = rubric_ids()
    blocks = rubric_blocks(body)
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
        return list(dict.fromkeys(_problem(problem["loc"], ids) for problem in error.errors()))
    except (ValueError, TypeError, LookupError, AttributeError, RecursionError):  # PyYAML's own, on a bad tag or date
        return [f"line {first}: the block holds a value YAML cannot read"]
    problems = [f"{name}: missing" for name in ids if name not in answers]
    if set(answers) - set(ids):
        problems.append(f"the block has an id that is not in {RUBRIC_FILE}")
    return problems + [
        f"{name}: unknown, so not ready for review"
        for name in ids
        if name in answers and answers[name].status == "unknown"
    ]


def _problem(loc: tuple[int | str, ...], ids: list[str]) -> str:
    """The rule broken at ``loc``. A key from the body is never repeated."""
    if len(loc) < 2 or loc[0] != "rubric":
        return "the block must hold `rubric:` with one entry per id, and nothing else"
    if loc[1] not in ids:
        return f"the block has an id that is not in {RUBRIC_FILE}"
    rule = _FIELD_RULES.get(str(loc[2])) if len(loc) > 2 else None
    return f"{loc[1]}: {rule or 'must hold status and evidence, and nothing else'}"


def main() -> int:
    """Exit 1 when the rubric is not fully answered, 2 when it could not be checked."""
    parser = argparse.ArgumentParser(
        prog="python -m nousergon_lib.pr_rubric",
        description="Check the form of the rubric answers in a pull request body. "
        "Only a top-level fence labelled yaml or yml that opens with `rubric:` counts. "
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
