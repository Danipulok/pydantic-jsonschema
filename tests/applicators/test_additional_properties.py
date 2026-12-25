"""Tests for the `additionalProperties` applicator."""

import json
from types import MappingProxyType
from typing import Any, Final, cast

import pytest
from inline_snapshot import snapshot
from pydantic import (
    BaseModel,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    ValidationError,
    computed_field,
    model_serializer,
)
from pydantic_core import PydanticSerializationError

from pydantic_jsonschema import to_model
from pydantic_jsonschema.rules import After, ByPath, Dump, Rule
from pydantic_jsonschema.schema import Schema

__all__: list[str] = []

_PATTERNS: Final[dict[str, Any]] = {"^s_": {"type": "string"}}
_DECLARED: Final[dict[str, Any]] = {"k": {"type": "boolean"}}
_INTEGER: Final[dict[str, str]] = {"type": "integer"}
_VALUES_PATH: Final[str] = "/properties/p/additionalProperties"
# A map property whose values any pattern match or other key leaves unchecked.
_OPEN_MAP: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "p": {
            "type": "object",
            "patternProperties": {"^s_": {}},
            "additionalProperties": {},
        },
    },
}

_OBJECT_SHAPES: Final[tuple[Any, ...]] = (
    pytest.param(
        {"type": "object", "patternProperties": _PATTERNS, "additionalProperties": _INTEGER},
        id="typed-schema",
    ),
    pytest.param(
        {"type": "object", "patternProperties": _PATTERNS, "additionalProperties": False},
        id="typed-false",
    ),
    pytest.param(
        {"patternProperties": _PATTERNS, "additionalProperties": _INTEGER},
        id="untyped-schema",
    ),
    pytest.param(
        {"patternProperties": _PATTERNS, "additionalProperties": False},
        id="untyped-false",
    ),
    pytest.param(
        {
            "type": "object",
            "properties": _DECLARED,
            "patternProperties": _PATTERNS,
            "additionalProperties": _INTEGER,
        },
        id="properties-patterns-schema",
    ),
    pytest.param(
        {
            "type": "object",
            "properties": _DECLARED,
            "patternProperties": _PATTERNS,
            "additionalProperties": False,
        },
        id="properties-patterns-false",
    ),
    pytest.param(
        {"type": "object", "properties": _DECLARED, "additionalProperties": _INTEGER},
        id="properties-schema",
    ),
)


def _validates(
    node: dict[str, Any],
    /,
    *,
    value: dict[str, Any],
    root: bool,
) -> bool:
    """Tell whether the model built from `node` accepts `value`, at the root or as a property."""
    schema: dict[str, Any] = node if root else {"type": "object", "properties": {"p": node}}
    model = to_model(Schema.model_validate(schema))

    try:
        model.model_validate(value if root else {"p": value})
    except ValidationError:
        return False

    return True


class _Unset(BaseModel):
    """A map value whose only field keeps its default `None`."""

    value: int | None = None


class _Computed(BaseModel):
    """A map value whose only output is a computed field."""

    @computed_field
    def label(self) -> str:
        """Return a constant, so the dump shows whether the field was kept."""
        return "x"


class _ModeAware(BaseModel):
    """A map value that dumps as the name of the dump mode, as a redacting serializer reads it."""

    @model_serializer(mode="wrap")
    def _mode(
        self,
        handler: SerializerFunctionWrapHandler,
        info: SerializationInfo,
    ) -> str:
        """Return the mode the caller chose."""
        del handler
        return info.mode


class _JsonRefused(BaseModel):
    """A map value whose own serializer refuses a JSON dump and allows a Python one."""

    @model_serializer(mode="wrap")
    def _refuse(
        self,
        handler: SerializerFunctionWrapHandler,
        info: SerializationInfo,
    ) -> str:
        """Raise in JSON mode only."""
        del handler
        if info.mode_is_json():
            msg: str = "no JSON form"
            raise ValueError(msg)
        return "python"


class _Wrapped(BaseModel):
    """A map value whose own serializer wraps the dump of what it holds."""

    item: Any = None

    @model_serializer(mode="wrap")
    def _wrap(
        self,
        handler: SerializerFunctionWrapHandler,
    ) -> dict[str, Any]:
        """Dump the fields as Pydantic does."""
        dumped: dict[str, Any] = handler(self)
        return dumped


class _Secret(BaseModel):
    """A map value with a field a caller hides, beside two that can fail the first dump."""

    item: Any = None
    count: int = 0
    private: str = "hidden"


def _map_model(
    *,
    patterns: dict[str, Any],
    rules: list[Rule] | None = None,
) -> type[BaseModel]:
    """Build a model whose property `p` is an integer map beside `patterns`."""
    return to_model(
        Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "p": {
                        "type": "object",
                        "patternProperties": patterns,
                        "additionalProperties": _INTEGER,
                    },
                },
            }
        ),
        rules=rules,
    )


class TestAdditionalProperties:
    """`additionalProperties` checks only the keys no property names and no pattern matches."""

    @pytest.mark.parametrize("node", _OBJECT_SHAPES)
    @pytest.mark.parametrize("root", [True, False])
    def test_covered_keys_skip_it(
        self,
        node: dict[str, Any],
        *,
        root: bool,
    ) -> None:
        """A declared or pattern-matched key is checked by its own keyword alone."""
        value: dict[str, Any] = {}
        if "properties" in node:
            value["k"] = True
        if "patternProperties" in node:
            value["s_a"] = "x"

        assert _validates(
            node,
            value=value,
            root=root,
        )

    @pytest.mark.parametrize("node", _OBJECT_SHAPES)
    @pytest.mark.parametrize("root", [True, False])
    def test_other_keys_are_checked(
        self,
        node: dict[str, Any],
        *,
        root: bool,
    ) -> None:
        """A key nothing else covers must satisfy `additionalProperties`."""
        assert not _validates(
            node,
            value={"z": "x"},
            root=root,
        )

    @pytest.mark.parametrize("node", _OBJECT_SHAPES)
    @pytest.mark.parametrize("root", [True, False])
    def test_other_keys_pass_a_schema(
        self,
        node: dict[str, Any],
        *,
        root: bool,
    ) -> None:
        """A key nothing else covers is allowed where its value satisfies the schema."""
        forbidden: bool = node["additionalProperties"] is False

        accepted: bool = _validates(
            node,
            value={"z": 1},
            root=root,
        )

        assert accepted is not forbidden

    def test_messages(self) -> None:
        """A refused key names the keyword, and a bad value fails as the map's value type."""
        errors: list[Any] = []
        for additional in (False, _INTEGER):
            model = to_model(
                Schema.model_validate(
                    {
                        "type": "object",
                        "patternProperties": _PATTERNS,
                        "additionalProperties": additional,
                    }
                )
            )

            with pytest.raises(ValidationError) as exc_info:
                model.model_validate({"z": "x"})
            errors.extend(exc_info.value.errors())

        assert [error["msg"] for error in errors] == snapshot(
            [
                "Value error, Property `z` is not allowed by `additionalProperties: false`",
                "Input should be a valid integer, unable to parse string as an integer",
            ]
        )

    def test_ref(self) -> None:
        """A subschema pointing at a `$ref` resolves once the whole schema is converted."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": _DECLARED,
                    "additionalProperties": {"$ref": "#/$defs/Count"},
                    "$defs": {"Count": {"type": "integer", "minimum": 0}},
                }
            )
        )

        assert model.model_validate({"k": True, "z": 1}).model_dump() == snapshot(
            {"k": True, "z": 1}
        )

        with pytest.raises(ValidationError):
            model.model_validate({"k": True, "z": -1})

    @pytest.mark.parametrize(
        ("value", "accepted"),
        [
            pytest.param({"z": 0}, True, id="valid"),
            pytest.param({"z": -1}, False, id="below-minimum"),
            pytest.param({"a_s": "x"}, True, id="pattern-matched-anywhere"),
        ],
    )
    def test_inline_constraints_and_unanchored_patterns(
        self,
        *,
        value: dict[str, Any],
        accepted: bool,
    ) -> None:
        """An inline bound applies to the extra values, and a pattern matches anywhere in a key."""
        node: dict[str, Any] = {
            "type": "object",
            "properties": _DECLARED,
            "patternProperties": {"_s": {"type": "string"}},
            "additionalProperties": {"type": "integer", "minimum": 0},
        }

        assert (
            _validates(
                node,
                value=value,
                root=False,
            )
            is accepted
        )

    def test_any_mapping_input(self) -> None:
        """A mapping that is not a `dict` is checked too."""
        model = to_model(
            Schema.model_validate(
                {"type": "object", "patternProperties": _PATTERNS, "additionalProperties": False}
            )
        )

        with pytest.raises(ValidationError, match="Property `z` is not allowed"):
            model.model_validate(MappingProxyType({"z": 1}))

    def test_key_that_is_not_a_string(self) -> None:
        """A key that is not a string is matched by its text."""
        model = to_model(
            Schema.model_validate(
                {"type": "object", "patternProperties": _PATTERNS, "additionalProperties": False}
            )
        )

        with pytest.raises(ValidationError, match="Property `1` is not allowed"):
            model.model_validate({1: "x"})

    def test_values_are_converted(self) -> None:
        """A value the keyword covers comes out converted, as a typed map gives it."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {
                        "p": {
                            "type": "object",
                            "patternProperties": _PATTERNS,
                            "additionalProperties": {
                                "type": "object",
                                "properties": {"v": {"type": "integer"}},
                            },
                        },
                    },
                }
            )
        )

        instance = model.model_validate({"p": {"k": {"v": "1"}, "s_a": "x"}})

        assert isinstance(vars(instance)["p"]["k"], BaseModel)
        assert instance.model_dump() == snapshot({"p": {"k": {"v": 1}, "s_a": "x"}})

    def test_model_extras_stay_as_given(self) -> None:
        """A model checks its extra values and keeps them as given, as its `extra` setting does."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": _DECLARED,
                    "additionalProperties": {
                        "type": "object",
                        "properties": {"v": {"type": "integer"}},
                    },
                }
            )
        )

        instance = model.model_validate({"z": {"v": "1"}})

        assert instance.model_extra == snapshot({"z": {"v": "1"}})

        with pytest.raises(ValidationError, match="Property `z` does not satisfy"):
            model.model_validate({"z": {"v": "x"}})

    def test_rule_on_the_values(self) -> None:
        """A rule at the keyword's path changes the values it covers."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {
                        "p": {
                            "type": "object",
                            "patternProperties": _PATTERNS,
                            "additionalProperties": _INTEGER,
                        },
                    },
                }
            ),
            rules=[
                Rule(
                    ByPath(_VALUES_PATH),
                    After(lambda value: value + 100),
                ),
            ],
        )

        assert model.model_validate({"p": {"k": 1}}).model_dump() == snapshot({"p": {"k": 101}})

    @pytest.mark.parametrize(
        ("patterns", "value"),
        [
            pytest.param(_PATTERNS, {"k": 1, "s_a": "x"}, id="patterns"),
            pytest.param({}, {"k": 1}, id="no-patterns"),
        ],
    )
    def test_strict_mode(
        self,
        *,
        patterns: dict[str, Any],
        value: dict[str, Any],
    ) -> None:
        """Strict validation reaches the values the keyword covers, and only those."""
        model = _map_model(patterns=patterns)

        assert model.model_validate({"p": value}, strict=True).model_dump() == {"p": value}

        with pytest.raises(ValidationError, match="Input should be a valid integer"):
            model.model_validate({"p": {"k": "1"}}, strict=True)

    @pytest.mark.parametrize("patterns", [_PATTERNS, {}])
    def test_mapping_that_is_not_a_dict(self, patterns: dict[str, Any]) -> None:
        """A `Mapping` other than a `dict` is converted in lax mode and refused in strict mode."""
        model = _map_model(patterns=patterns)
        value = MappingProxyType({"k": 1})

        assert model.model_validate({"p": value}).model_dump() == {"p": {"k": 1}}

        with pytest.raises(ValidationError, match="Input should be a valid dictionary"):
            model.model_validate({"p": value}, strict=True)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param({b"s_a": "1", "s_a": "x"}, id="converted-first"),
            pytest.param({"s_a": "x", b"s_a": "1"}, id="converted-last"),
        ],
    )
    def test_converted_key_given_twice(self, value: dict[str | bytes, str]) -> None:
        """A converted key equal to a key a pattern matched is refused, whichever comes first."""
        model = _map_model(patterns=_PATTERNS)
        data: dict[str, dict[str | bytes, str]] = {"p": value}

        with pytest.raises(ValidationError, match="'s_a' is given twice"):
            model.model_validate(data)

    def test_converted_key_and_order(self) -> None:
        """A key the map converts stays converted, and the other keys keep their input order."""
        model = _map_model(patterns=_PATTERNS)

        instance = model.model_validate({"p": {"k": "1", "s_a": "x", b"z": "2", "m": 3}})

        assert list(instance.model_dump()["p"].items()) == snapshot(
            [("k", 1), ("s_a", "x"), ("m", 3), ("z", 2)]
        )

    @pytest.mark.parametrize(
        ("filters", "expected"),
        [
            pytest.param({"exclude": {"p": {"k"}}}, {"p": {"s_a": "x"}}, id="exclude-other"),
            pytest.param({"exclude": {"p": {"s_a"}}}, {"p": {"k": 1}}, id="exclude-matched"),
            pytest.param({"include": {"p": {"s_a"}}}, {"p": {"s_a": "x"}}, id="include-matched"),
            pytest.param({"include": {"p": {}}}, {"p": {}}, id="include-none"),
        ],
    )
    def test_dump_filters(
        self,
        *,
        filters: dict[str, Any],
        expected: dict[str, Any],
    ) -> None:
        """`include` and `exclude` drop the keys they name, matched by a pattern or not."""
        instance = _map_model(patterns=_PATTERNS).model_validate({"p": {"k": 1, "s_a": "x"}})

        assert instance.model_dump(**filters) == expected
        assert json.loads(instance.model_dump_json(**filters)) == expected

    @pytest.mark.parametrize(
        ("options", "item"),
        [
            pytest.param({"exclude_none": True}, _Unset, id="exclude-none"),
            pytest.param({"exclude_defaults": True}, _Unset, id="exclude-defaults"),
            pytest.param({"exclude_unset": True}, _Unset, id="exclude-unset"),
            pytest.param({"exclude_computed_fields": True}, _Computed, id="exclude-computed"),
        ],
    )
    def test_dump_options_reach_matched_values(
        self,
        options: dict[str, Any],
        item: type[BaseModel],
    ) -> None:
        """A dump option such as `exclude_none` reaches a value a pattern matches too."""
        model = to_model(Schema.model_validate(_OPEN_MAP))

        instance = model(p={"s_a": item(), "k": item()})

        assert instance.model_dump(**options) == snapshot({"p": {"s_a": {}, "k": {}}})
        assert instance.model_dump_json(**options) == snapshot('{"p":{"s_a":{},"k":{}}}')

    def test_custom_mode_reaches_matched_values(self) -> None:
        """A dump mode of the caller's own reaches a value a pattern matches too."""
        model = to_model(Schema.model_validate(_OPEN_MAP))

        instance = model(p={"s_a": _ModeAware(), "k": _ModeAware()})

        assert instance.model_dump(mode="redact") == snapshot(
            {"p": {"s_a": "redact", "k": "redact"}}
        )

    def test_fallback_reaches_matched_values(self) -> None:
        """The caller's `fallback` takes a matched value too, and the rest keep the dump mode."""
        model = to_model(Schema.model_validate(_OPEN_MAP))

        instance = model(
            p={
                "s_a": object(),
                "s_b": _ModeAware(),
                "s_c": _Wrapped(item=object()),
                "k": object(),
            },
        )

        assert instance.model_dump(fallback=lambda _: "fallback") == snapshot(
            {
                "p": {
                    "s_a": "fallback",
                    "s_b": "python",
                    "s_c": {"item": "fallback"},
                    "k": "fallback",
                }
            }
        )

        assert instance.model_dump_json(fallback=lambda _: "fallback") == snapshot(
            '{"p":{"s_a":"fallback","s_b":"json","s_c":{"item":"fallback"},"k":"fallback"}}'
        )

        assert instance.model_dump_json(
            fallback=lambda _: "fallback",
            exclude={"p": {"s_a", "s_c"}},
        ) == snapshot('{"p":{"s_b":"json","k":"fallback"}}')

    @pytest.mark.parametrize(
        "name",
        [
            "s_a",
            "k",
        ],
    )
    def test_serializer_error_reaches_the_caller(self, name: str) -> None:
        """A value's own serializer error is raised beside a `fallback`, matched or not."""
        model = to_model(Schema.model_validate(_OPEN_MAP))

        instance = model(p={name: _JsonRefused()})

        assert instance.model_dump(fallback=lambda _: "fallback") == {"p": {name: "python"}}
        with pytest.raises(PydanticSerializationError, match="no JSON form"):
            instance.model_dump_json(fallback=lambda _: "fallback")

    @pytest.mark.parametrize(
        "name",
        [
            "s_a",
            "k",
        ],
    )
    def test_warnings_policy_reaches_matched_values(self, name: str) -> None:
        """The caller's `warnings` policy holds for a value a pattern matches too."""
        model = to_model(Schema.model_validate(_OPEN_MAP))

        # Built without validation, so the dump meets a value its field type does not expect.
        instance = model(p={name: _Unset.model_construct(value=cast("int", "x"))})

        with pytest.warns(UserWarning, match="Expected `int"):
            instance.model_dump_json()
        assert instance.model_dump(warnings=False) == {"p": {name: {"value": "x"}}}
        with pytest.raises(PydanticSerializationError, match="Expected `int"):
            instance.model_dump(warnings="error")

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(_Secret(item=object()), id="fallback"),
            # Built without validation, so the dump meets a value its field type does not expect.
            pytest.param(_Secret.model_construct(count=cast("int", "x")), id="warning"),
        ],
    )
    @pytest.mark.parametrize(
        "filters",
        [
            {"exclude": {"p": {"s_a": {"private"}}}},
            {"exclude": {"p": {"__all__": {"private"}}}},
            {"include": {"p": {"s_a": {"item", "count"}}}},
        ],
    )
    def test_filter_inside_a_failed_value_refuses(
        self,
        value: _Secret,
        filters: dict[str, Any],
    ) -> None:
        """A matched value that fails its dump is refused when the caller filters inside it."""
        # Required, since Pydantic 2.13 turns an error inside an optional field into a
        #  warning and dumps the value again by inference, filters kept.
        model = to_model(Schema.model_validate({**_OPEN_MAP, "required": ["p"]}))

        instance = model(p={"s_a": value})

        with pytest.raises(PydanticSerializationError, match="Cannot filter inside 's_a'"):
            instance.model_dump_json(fallback=lambda _: "fallback", **filters)

    def test_whole_value_filter_keeps_the_fallback(self) -> None:
        """A filter that takes a failed matched value whole leaves it to the caller's `fallback`."""
        model = to_model(Schema.model_validate(_OPEN_MAP))

        instance = model(p={"s_a": _Secret(item=object()), "k": 1})

        assert instance.model_dump_json(
            fallback=lambda _: "fallback",
            include={"p": {"s_a": True}},
        ) == snapshot('{"p":{"s_a":{"item":"fallback","count":0,"private":"hidden"}}}')

    def test_dump_rule_on_the_values(self) -> None:
        """A dump rule at the keyword's path changes the values it covers, in both modes."""
        model = _map_model(
            patterns=_PATTERNS,
            rules=[
                Rule(
                    ByPath(_VALUES_PATH),
                    Dump(lambda value: value * 10),
                ),
            ],
        )

        instance = model.model_validate({"p": {"k": 1, "s_a": "x"}})

        assert instance.model_dump() == snapshot({"p": {"k": 10, "s_a": "x"}})
        assert instance.model_dump_json() == snapshot('{"p":{"k":10,"s_a":"x"}}')

    @pytest.mark.parametrize(
        ("value", "accepted"),
        [
            pytest.param({"k": 1, "s_a": "x"}, True, id="two-keys"),
            pytest.param({"k": 1}, False, id="one-key"),
            pytest.param({"k": 1, "s_a": "x", "s_b": "y"}, False, id="three-keys"),
        ],
    )
    def test_length_counts_every_key(
        self,
        *,
        value: dict[str, Any],
        accepted: bool,
    ) -> None:
        """`minProperties` and `maxProperties` count the keys a pattern matches too."""
        node: dict[str, Any] = {
            "type": "object",
            "patternProperties": _PATTERNS,
            "additionalProperties": _INTEGER,
            "minProperties": 2,
            "maxProperties": 2,
        }

        assert (
            _validates(
                node,
                value=value,
                root=False,
            )
            is accepted
        )

    def test_map_that_is_not_a_mapping(self) -> None:
        """Input that is not a mapping fails as a map, and such a value built unchecked dumps."""
        model = _map_model(patterns=_PATTERNS)

        with pytest.raises(ValidationError, match="Input should be a valid dictionary"):
            model.model_validate({"p": [1]})

        instance = model.model_construct(p=[1])

        with pytest.warns(UserWarning, match="Expected `dict"):
            dumped = instance.model_dump()

        assert dumped == snapshot({"p": [1]})

    def test_recursive_ref(self) -> None:
        """A `$ref` back to the definition holding the keyword resolves."""
        node: dict[str, Any] = {
            "type": "object",
            "patternProperties": _PATTERNS,
            "additionalProperties": {"$ref": "#/$defs/Node"},
        }

        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {"p": {"$ref": "#/$defs/Node"}},
                    "$defs": {"Node": node},
                }
            )
        )

        assert model.model_validate({"p": {"k": {"s_a": "x"}}}).model_dump() == snapshot(
            {"p": {"k": {"s_a": "x"}}}
        )

        with pytest.raises(ValidationError):
            model.model_validate({"p": {"k": {"s_a": 1}}})

    def test_non_mapping_input(self) -> None:
        """Input that is not a mapping is left for type validation to reject."""
        model = to_model(
            Schema.model_validate(
                {"type": "object", "properties": _DECLARED, "additionalProperties": _INTEGER}
            )
        )

        with pytest.raises(ValidationError):
            model.model_validate("not a mapping")


class TestAdditionalPropertiesJsonSchema:
    """`additionalProperties` round-trips into the dumped JSON Schema in place of the host's."""

    @pytest.mark.parametrize(
        "additional",
        [
            pytest.param(_INTEGER, id="schema"),
            pytest.param(False, id="false"),
        ],
    )
    def test_model_round_trips(self, *, additional: dict[str, str] | bool) -> None:
        """A model re-emits the keyword beside its `properties` and `patternProperties`."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": _DECLARED,
                    "patternProperties": _PATTERNS,
                    "additionalProperties": additional,
                }
            )
        )

        assert model.model_json_schema() == {
            "additionalProperties": additional,
            "patternProperties": _PATTERNS,
            "properties": {"k": {"title": "K", "type": "boolean"}},
            "title": "Model",
            "type": "object",
        }

    def test_inherited_keyword_keeps_its_own_names(self) -> None:
        """An inherited keyword is dumped with the names it was built from, under `allOf`."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {"b": {"type": "string"}},
                    "allOf": [{"$ref": "#/$defs/A"}],
                    "additionalProperties": _INTEGER,
                    "$defs": {
                        "A": {
                            "type": "object",
                            "properties": {"a": _INTEGER},
                            "additionalProperties": {"type": ["string", "integer"]},
                        },
                    },
                }
            )
        )

        assert model.model_validate({"a": 1, "b": "x"}).model_dump() == {"a": 1, "b": "x"}
        assert model.model_json_schema() == snapshot(
            {
                "additionalProperties": True,
                "allOf": [
                    {
                        "additionalProperties": {
                            "anyOf": [{"type": "string"}, {"type": "integer"}]
                        },
                        "properties": {"a": {}},
                    },
                    {"additionalProperties": {"type": "integer"}, "properties": {"b": {}}},
                ],
                "properties": {
                    "a": {"title": "A", "type": "integer"},
                    "b": {"title": "B", "type": "string"},
                },
                "title": "Model",
                "type": "object",
            }
        )

    def test_own_keyword_wins_over_an_inherited_one(self) -> None:
        """A model's own `additionalProperties: false` stays in its dump beside an inherited one."""
        model = to_model(
            Schema.model_validate(
                {
                    "$ref": "#/$defs/Child",
                    "$defs": {
                        "Base": {
                            "type": "object",
                            "properties": {"a": _INTEGER},
                            "additionalProperties": _INTEGER,
                        },
                        "Child": {
                            "allOf": [{"$ref": "#/$defs/Base"}],
                            "properties": {"a": _INTEGER},
                            "additionalProperties": False,
                        },
                    },
                }
            )
        )

        rebuilt = to_model(Schema.model_validate(model.model_json_schema()))

        assert model.model_json_schema()["additionalProperties"] is False
        for each in (model, rebuilt):
            with pytest.raises(ValidationError):
                each.model_validate({"a": 1, "z": 1})

    @pytest.mark.parametrize(
        "additional",
        [
            pytest.param(_INTEGER, id="schema"),
            pytest.param(False, id="false"),
        ],
    )
    def test_map_round_trips(self, *, additional: dict[str, str] | bool) -> None:
        """A map property re-emits the keyword beside its `patternProperties`."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {
                        "p": {
                            "type": "object",
                            "patternProperties": _PATTERNS,
                            "additionalProperties": additional,
                        },
                    },
                }
            )
        )

        assert model.model_json_schema()["properties"]["p"] == {
            "additionalProperties": additional,
            "patternProperties": {"^s_": {"type": "string"}},
            "title": "P",
            "type": "object",
        }
