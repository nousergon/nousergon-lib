"""``yaml_cache.safe_load`` is a drop-in for ``yaml.safe_load``: same result,
one parse per text per process, errors never cached, and no caller can see
another's mutation."""

from __future__ import annotations

import pytest
import yaml

from nousergon_lib import yaml_cache

_DOC = "on: [push]\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"


def test_result_equals_yaml_safe_load() -> None:
    assert yaml_cache.safe_load(_DOC) == yaml.safe_load(_DOC)


def test_a_text_is_parsed_once_per_process(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    real = yaml.safe_load

    def counting(text: str) -> object:
        calls.append(text)
        return real(text)

    monkeypatch.setattr(yaml_cache.yaml, "safe_load", counting)
    text = _DOC + "# unique to test_a_text_is_parsed_once_per_process\n"
    first = yaml_cache.safe_load(text)
    second = yaml_cache.safe_load(text)
    assert first == second
    assert len(calls) == 1


def test_changed_text_is_parsed_again() -> None:
    assert (yaml_cache.safe_load("k: 1\n"), yaml_cache.safe_load("k: 2\n")) == ({"k": 1}, {"k": 2})


def test_each_caller_gets_its_own_copy() -> None:
    text = _DOC + "# unique to test_each_caller_gets_its_own_copy\n"
    first = yaml_cache.safe_load(text)
    first["jobs"]["a"]["steps"].clear()
    assert yaml_cache.safe_load(text)["jobs"]["a"]["steps"] == [{"run": "echo hi"}]


def test_a_parse_error_raises_on_every_call() -> None:
    for _ in range(2):
        with pytest.raises(yaml.YAMLError):
            yaml_cache.safe_load("key: [unclosed\n")
