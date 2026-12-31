"""The review that a pull request asks for: on which commit, since when, and what the reviewer answered.

A pull request asks for a review while it is open, no draft, on a branch of its own repository, and carries the label.
It asked at the latest of three moments: its newest commit was pushed, the label was set, the draft was marked ready.

The answer is the last vote of the reviewer, and counts on the newest commit only. A dismissed vote is none. After a
refusal, a newer request for the same commit asks for a second opinion, so the review is open again.

GitHub's answers are checked against the models here. A value that is missing or has another shape raises, so that a
review never disappears, or gets a time, by a gap in an answer. Everything is read from GitHub on each call.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from typing import Annotated, Literal, NamedTuple, Self
from urllib.parse import quote

from pydantic import AwareDatetime, BaseModel, StrictBool, StringConstraints, TypeAdapter, model_validator

#: GitHub's answer to an API path, with its ``Link`` header.
Get = Callable[[str], tuple[object, str]]
Name = Annotated[str, StringConstraints(min_length=1)]
Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
Verdict = Literal["APPROVED", "CHANGES_REQUESTED"]


class Request(NamedTuple):
    commit: str
    asked: datetime
    #: None while the review is open.
    verdict: Verdict | None
    #: When it was answered, or asked for while it is open.
    at: datetime


class _Named(BaseModel):
    name: Name


class _User(BaseModel):
    login: Name


class _Repository(BaseModel):
    full_name: Name


class _Head(BaseModel):
    ref: Name
    sha: Sha
    #: None: a fork that its owner deleted.
    repo: _Repository | None


class _Base(BaseModel):
    repo: _Repository


class _Pull(BaseModel):
    state: Literal["open", "closed"]
    draft: StrictBool
    labels: list[_Named]
    head: _Head
    base: _Base


class _Push(BaseModel):
    after: Sha
    timestamp: AwareDatetime


class _Event(BaseModel):
    event: Name
    created_at: AwareDatetime
    label: _Named | None = None

    @model_validator(mode="after")
    def _names_its_label(self) -> Self:
        if self.event == "labeled" and self.label is None:
            raise ValueError("a labeled event names no label")
        return self


class _Review(BaseModel):
    #: None: the account no longer exists.
    user: _User | None
    state: Literal["APPROVED", "CHANGES_REQUESTED", "DISMISSED", "COMMENTED", "PENDING"]


class _Vote(BaseModel):
    state: Literal["APPROVED", "CHANGES_REQUESTED", "DISMISSED"]
    commit_id: Sha
    submitted_at: AwareDatetime


_ROWS = TypeAdapter(list[dict[str, object]])


def pages(get: Get, path: str) -> Iterator[dict[str, object]]:
    """Every row of a list, page by page."""
    page, more = 0, True
    while more:
        page += 1
        body, link = get(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        yield from _ROWS.validate_python(body)
        more = 'rel="next"' in link


def _votes(get: Get, place: str, reviewer: str) -> Iterator[_Vote]:
    """The reviewer's votes, oldest first, as GitHub lists them. A comment leaves the last vote as it was."""
    for row in pages(get, f"{place}/reviews"):
        review = _Review.model_validate(row)
        if review.user and review.user.login == reviewer and review.state not in ("COMMENTED", "PENDING"):
            yield _Vote.model_validate(row)


def review_request(get: Get, repo: str, number: int, label: str, reviewer: str) -> Request | None:
    """The review that the pull request asks for now, or None when it asks for none."""
    pull = _Pull.model_validate(get(f"/repos/{repo}/pulls/{number}")[0])
    home = pull.base.repo.full_name
    if (pull.state != "open" or pull.draft or label not in {one.name for one in pull.labels}
            or pull.head.repo is None or pull.head.repo.full_name != home):
        return None
    head = pull.head.sha
    # A commit's own date is its author's clock, so the time is that of the push. The newest 100 hold it:
    # GitHub lists the newest first.
    ref = quote(f"refs/heads/{pull.head.ref}", safe="")
    pushes = map(_Push.model_validate, _ROWS.validate_python(get(f"/repos/{home}/activity?per_page=100&ref={ref}")[0]))
    events = [_Event.model_validate(row) for row in pages(get, f"/repos/{home}/issues/{number}/events")]
    pushed = [push.timestamp for push in pushes if push.after == head]
    labelled = [one.created_at for one in events if one.event == "labeled" and one.label and one.label.name == label]
    if not pushed or not labelled:
        raise LookupError(f"{repo}#{number}: GitHub names no push of its newest commit, or no event that set its label")
    asked = max(*pushed, *labelled, *(one.created_at for one in events if one.event == "ready_for_review"))
    votes = list(_votes(get, f"/repos/{home}/pulls/{number}", reviewer))
    if votes and (last := votes[-1]).commit_id == head and last.state != "DISMISSED" and (
            last.state == "APPROVED" or last.submitted_at >= asked):
        return Request(head, asked, last.state, last.submitted_at)
    return Request(head, asked, None, asked)
