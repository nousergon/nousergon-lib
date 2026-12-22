"""The review rubric answers in a pull request body, checked for form.

``review-rubric.md`` holds the rubric's lines and says how to answer them: one
fenced ``yaml`` block, one entry per line. This module only checks that form.
Whether the evidence is true, and whether a line really does not apply, is the
reviewer's job. Problems name an id or a line number, never text from the body.

``python -m nousergon_lib.pr_rubric --blank`` prints the block to fill in, and
``python -m nousergon_lib.pr_rubric BODY.md`` checks a body. Needs ``[pr-body]``.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal, cast

import yaml
from markdown_it import MarkdownIt
from pydantic import AfterValidator, BaseModel, ConfigDict, ValidationError

from nousergon_lib.yaml_strict import safe_load_unique

RUBRIC_FILE = "review-rubric.md"
MIN_EVIDENCE = 10
_UNFINISHED = re.compile(r"\b(todo|tbd|fixme|xxx)\b", re.IGNORECASE)


def _evidence(text: str) -> str:
    if len(text.strip()) < MIN_EVIDENCE or _UNFINISHED.search(text):
        raise ValueError("not evidence")
    return text


class Answer(BaseModel):
    """One rubric line's answer."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["met", "not_applicable", "unknown"]
    evidence: Annotated[str, AfterValidator(_evidence)]


class Block(BaseModel):
    """The whole fenced block."""

    model_config = ConfigDict(strict=True, extra="forbid")

    rubric: dict[str, Answer]


_FIELD_RULES = {
    "status": "status must be met, not_applicable or unknown",
    "evidence": f"evidence must be text of at least {MIN_EVIDENCE} characters, without todo, tbd, fixme or xxx",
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


def _opens_rubric(source: str) -> bool:
    """Whether the first key of ``source`` is ``rubric``, even if a later line is not valid YAML."""
    try:
        events = cast(Iterator[yaml.Event], yaml.parse(source, Loader=yaml.SafeLoader))  # pyright: ignore[reportUnknownMemberType]
        for event in events:
            if isinstance(event, yaml.ScalarEvent):
                return event.value == "rubric"
    except yaml.YAMLError:
        pass
    return False


def rubric_blocks(body: str) -> list[tuple[int, str]]:
    """The first line number and text of each top-level ``yaml`` fence that opens with ``rubric:``."""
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
    try:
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
    except (OSError, ValueError) as error:
        print(f"the rubric could not be checked: {type(error).__name__}")
        return 2
    print("\n".join(problems) or "every rubric line is answered; the reviewer checks the evidence")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
