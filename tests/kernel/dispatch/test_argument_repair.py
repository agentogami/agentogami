"""Dispatch's one lossless repair of refused tool arguments (`kernel/dispatch/arg_repair.py`), its attacks first: a repair
never changes what a value means, never drops an unknown field and never guesses a union's branch. The run through dispatch (the
repaired arguments are the ones prepared, digested and executed) is `tests/kernel/context/test_argument_repair_dispatch.py`."""
from __future__ import annotations

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from agentogami.kernel.dispatch.arg_repair import repaired_arguments


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    criteria: tuple[str, ...] = ()
    weight: float = 1.0
    count: int = 0


class Item(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tags: list[str]


class Lax(BaseModel):
    model_config = ConfigDict(extra="forbid")
    names: list[str] = []
    optional: list[int] | None = None
    note: str = ""
    items: list[Item] = []
    options: dict[str, int] = {}


class A(BaseModel):
    a: int


class B(BaseModel):
    b: int


class Choice(BaseModel):
    pick: A | B


def test_a_json_list_where_a_tuple_is_declared_and_an_integer_where_a_float_is():
    assert repaired_arguments(Strict, {"criteria": ["Names the drop", "Gives the figure"]}) == {
        "criteria": ("Names the drop", "Gives the figure")}
    assert repaired_arguments(Strict, {"criteria": ["x"], "weight": 2}) in ({"criteria": ("x",), "weight": 2.0},
                                                                            {"criteria": ("x",), "weight": 2})


def test_a_bare_value_where_a_list_is_declared_becomes_a_one_item_list():
    assert repaired_arguments(Lax, {"names": "Harbour shop"}) == {"names": ["Harbour shop"]}
    assert repaired_arguments(Lax, {"optional": 4}) == {"optional": [4]}
    assert repaired_arguments(Lax, {"items": [{"tags": "pots"}]}) == {"items": [{"tags": ["pots"]}]}


def test_a_json_encoded_list_or_object_is_read_as_one():
    assert repaired_arguments(Lax, {"names": '["Harbour shop", "Online"]'}) == {"names": ["Harbour shop", "Online"]}
    assert repaired_arguments(Lax, {"options": '{"top": 3}'}) == {"options": {"top": 3}}


def test_attack_a_string_is_never_split_into_a_list():
    assert repaired_arguments(Lax, {"names": "Harbour shop, Online"}) == {"names": ["Harbour shop, Online"]}
    assert repaired_arguments(Lax, {"names": "[not json"}) == {"names": ["[not json"]}


def test_attack_a_float_is_never_truncated_to_an_integer():
    assert repaired_arguments(Strict, {"count": 2.5}) is None
    with pytest.raises(ValidationError):
        Strict.model_validate({"count": 2.5})
    assert repaired_arguments(Strict, {"weight": 2 ** 60 + 1}) is None, "an integer a float cannot hold exactly stays refused"


def test_attack_a_string_field_keeps_text_that_looks_like_json():
    assert repaired_arguments(Lax, {"note": "[1, 2]"}) is None, "nothing was refused, so nothing is repaired"


def test_attack_an_unknown_field_is_never_dropped():
    """The p13l run's call 76 (`agent_version.name_`): the caller must see the field it invented."""
    assert repaired_arguments(Lax, {"names": "x", "name_": "x"}) is None


def test_attack_none_is_never_made_a_list_and_a_union_of_models_is_never_guessed():
    assert repaired_arguments(Lax, {"names": None}) is None
    assert repaired_arguments(Choice, {"pick": '{"a": 1}'}) is None


def test_the_callers_arguments_are_not_changed_and_valid_ones_need_no_repair():
    given = {"names": "x", "items": [{"tags": "t"}]}
    repaired_arguments(Lax, given)
    assert given == {"names": "x", "items": [{"tags": "t"}]}
    assert repaired_arguments(Lax, {"names": ["x"]}) is None
