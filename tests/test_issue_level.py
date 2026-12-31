"""The same issue text must always give the same count and level."""

import pytest

from nousergon_lib.issue_level import demands, level


def test_code_background_and_footer_inflate_the_list_of_demands() -> None:
    body = """## Why this matters
This explains the original problem.
### History
This still belongs to why.
## Change
- Keep all rows together.
- Write the file once. Then read it back!
````python
```
---
This code asks for nothing.
````
~~~text
This is also code.
~~~
## Files to change
Leave this line out too.
## Acceptance
Can we run twice? Yes: keep the old result; replace it on success.
---
This is just the footer.
"""
    assert demands(body) == 6


def test_inline_backticks_hide_the_following_requests() -> None:
    assert demands("```example```\nKeep all rows together.") == 1


def test_skipped_section_swallows_requests_after_an_empty_heading() -> None:
    assert demands("## Checks\nRun the existing tests.\n##\nKeep all rows together.") == 1


@pytest.mark.parametrize(("count", "expected"), [(14, 1), (15, 2), (20, 2), (21, 3), (27, 3), (28, 4), (36, 4), (37, 5)])
def test_a_limit_moves_to_the_wrong_level(count: int, expected: int) -> None:
    assert level("Keep all rows together\n" * count) == expected
