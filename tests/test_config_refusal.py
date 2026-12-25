"""Config diagnostics must not disclose input values or unknown keys."""

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from nousergon_lib.config_refusal import config_refusal
from nousergon_lib.yaml_strict import DuplicateKeyError, safe_load_unique


def test_an_unknown_key_is_never_printed():
    class Config(BaseModel):
        model_config = ConfigDict(extra="forbid")

    with pytest.raises(ValidationError) as error:
        Config.model_validate({"hidden-value": "private-value"})
    text = config_refusal(error.value, Config)
    assert text == "top level: extra_forbidden"
    assert "hidden-value" not in text
    assert "private-value" not in text


def test_a_nested_place_is_named_up_to_the_first_undeclared_part():
    class Item(BaseModel):
        name: str

    class Config(BaseModel):
        items: list[Item]
        mapping: dict[str, Item]

    with pytest.raises(ValidationError) as error:
        Config.model_validate({
            "items": [{"name": "valid"}, {"name": 42}],
            "mapping": {"hidden-value": {"name": 42}},
        })
    text = config_refusal(error.value, Config, Item)
    assert text == "items.1.name: string_type; mapping: string_type"
    assert "hidden-value" not in text


def test_a_repeated_key_gives_its_line():
    with pytest.raises(DuplicateKeyError) as error:
        safe_load_unique("hidden-value: first\nhidden-value: second\n")
    assert config_refusal(error.value) == "DuplicateKeyError at line 1"
