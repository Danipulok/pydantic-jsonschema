"""Tests for the `allOf` applicator."""

from typing import Any, Final
from uuid import UUID

import pytest
from inline_snapshot import snapshot
from pydantic import ValidationError

from pydantic_jsonschema import (
    to_model,
)
from pydantic_jsonschema.applicators import Not
from pydantic_jsonschema.applicators._base import AnnotationType
from pydantic_jsonschema.exceptions import SchemaReferenceError
from pydantic_jsonschema.rules import After, ByPath, Rule
from pydantic_jsonschema.schema import Schema
from tests.conftest import SchemaRaw, dump_errors

__all__: list[str] = []

_OBJECT: Final[SchemaRaw] = {"type": "object"}
_OBJECT_X: Final[SchemaRaw] = {"type": "object", "properties": {"x": {"type": "integer"}}}
_ARRAY: Final[SchemaRaw] = {"type": "array"}
_NUMBER: Final[SchemaRaw] = {"type": "number"}
_STRING: Final[SchemaRaw] = {"type": "string"}
_REQUIRED_B: Final[SchemaRaw] = {"type": "object", "required": ["b"]}
_REQUIRED_C: Final[SchemaRaw] = {"type": "object", "required": ["c"]}
_CLOSED_A: Final[SchemaRaw] = {
    "type": "object",
    "properties": {"a": {}},
    "additionalProperties": False,
}

_OPEN_B: Final[SchemaRaw] = {"type": "object", "properties": {"b": {}}}
_EXTENDS_A: Final[SchemaRaw] = {"allOf": [{"$ref": "#/$defs/A"}], "required": ["a"]}
_INTEGER_A: Final[SchemaRaw] = {"type": "object", "properties": {"a": {"type": "integer"}}}
_BESIDE: Final[str] = "Value does not match the keywords beside `allOf`"
_NOT: Final[str] = "Value must not match the `not` schema"
_BRANCH_1: Final[str] = "Value error, Value does not match `allOf[1]`"
_BASE: Final[SchemaRaw] = {
    "type": "object",
    "properties": {"base": {"type": "integer"}},
    "required": ["base"],
}

_INLINE: Final[SchemaRaw] = {"type": "object", "properties": {"inline": {"type": "integer"}}}


def _ref_and_inline(
    inline: SchemaRaw,
    /,
    *,
    beside: SchemaRaw | None = None,
) -> SchemaRaw:
    """Return an `allOf` of a `$ref` to `_BASE` and `inline`, with `beside` keywords next to it."""
    return {"allOf": [{"$ref": "#/$defs/Base"}, inline], "$defs": {"Base": _BASE}, **(beside or {})}


class TestAllOf:
    """Tests for `allOf` enforcement beyond the branch that produces the value."""

    @pytest.mark.parametrize(
        ("schema_raw", "valid", "invalid", "loc", "msg"),
        [
            pytest.param(
                {"type": "string", "allOf": [{"minLength": 2}, {"maxLength": 3}]},
                "abc",
                "abcd",
                (),
                "Value does not match `allOf[1]`",
                id="string-branches",
            ),
            pytest.param(
                {"type": "string", "maxLength": 3, "allOf": [{"minLength": 2}]},
                "abc",
                "abcd",
                (),
                _BESIDE,
                id="string-own-keyword",
            ),
            pytest.param(
                {"allOf": [{"type": "integer"}, {"minimum": 5}]},
                7,
                1,
                (),
                "Value does not match `allOf[1]`",
                id="untyped-scalar-branches",
            ),
            pytest.param(
                {"type": "object", "allOf": [{"minProperties": 1}]},
                {"a": 1},
                5,
                (),
                _BESIDE,
                id="object-type-over-untyped-branch",
            ),
            pytest.param(
                {
                    "type": "integer",
                    "allOf": [{"$ref": "#/$defs/Small"}],
                    "$defs": {
                        "Small": {"maximum": 9},
                    },
                },
                7,
                7.5,
                (),
                _BESIDE,
                id="ref-branch",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {"a": {"type": "integer"}},
                    "allOf": [{"type": "object", "additionalProperties": {"type": "integer"}}],
                },
                {"a": 1},
                {"a": 1, "b": "x"},
                (),
                "Value does not match `allOf[0]`",
                id="object-properties-over-untyped-branch",
            ),
            pytest.param(
                {"allOf": [{"type": "string"}], "not": {"const": "x"}},
                "y",
                "x",
                (),
                _NOT,
                id="root-not",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {"s": {"allOf": [{"type": "string"}, {"maxLength": 2}]}},
                    "required": ["s"],
                },
                {"s": "ab"},
                {"s": "abc"},
                ("s",),
                "Value does not match `allOf[1]`",
                id="property",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {"s": {"allOf": [{"type": "string"}], "maxLength": 2}},
                    "required": ["s"],
                },
                {"s": "ab"},
                {"s": "abc"},
                ("s",),
                _BESIDE,
                id="property-own-keyword",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {"s": {"$ref": "#/$defs/S"}},
                    "required": ["s"],
                    "$defs": {"S": {"allOf": [{"type": "string"}], "maxLength": 2}},
                },
                {"s": "ab"},
                {"s": "abc"},
                ("s",),
                _BESIDE,
                id="ref-own-keyword",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {
                        "s": {"anyOf": [{"allOf": [{"type": "string"}], "maxLength": 2}]},
                    },
                    "required": ["s"],
                },
                {"s": "ab"},
                {"s": "abc"},
                ("s",),
                _BESIDE,
                id="any-of-branch-own-keyword",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {"s": {"$ref": "#/$defs/S"}},
                    "required": ["s"],
                    "$defs": {"S": {"allOf": [{"type": "string"}], "not": {"const": "x"}}},
                },
                {"s": "y"},
                {"s": "x"},
                ("s",),
                _NOT,
                id="ref-not",
            ),
        ],
    )
    def test_all_of_value(
        self,
        *,
        schema_raw: SchemaRaw,
        valid: AnnotationType,
        invalid: AnnotationType,
        loc: tuple[str, ...],
        msg: str,
    ) -> None:
        """Test a value produced by one branch is checked against the rest of the schema."""
        model = to_model(Schema.model_validate(schema_raw))

        assert model.model_validate(valid).model_dump() == valid

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate(invalid)

        assert dump_errors(exc_info.value) == [
            {
                "type": "value_error",
                "loc": loc,
                "msg": f"Value error, {msg}",
                "input": invalid[loc[0]] if loc else invalid,
            }
        ]

    def test_all_of_untyped_bound_skips_other_types(self) -> None:
        """Test a branch bound without `type` passes a value it does not apply to."""
        schema = Schema.model_validate({"allOf": [{"type": "string"}, {"minimum": 5}]})
        model = to_model(schema)

        assert model.model_validate("a").model_dump() == snapshot("a")

    def test_all_of_own_format(self) -> None:
        """Test a `format` beside `allOf` is checked with the registered format type."""
        schema = Schema.model_validate(
            {"type": "string", "format": "uuid", "allOf": [{"minLength": 1}]}
        )

        model = to_model(schema, formats={"uuid": UUID})

        assert model.model_validate(
            "0192d6e4-0000-7000-8000-000000000000"
        ).model_dump() == snapshot("0192d6e4-0000-7000-8000-000000000000")

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate("abc")

        assert [error["msg"] for error in dump_errors(exc_info.value)] == snapshot(
            ["Value error, Value does not match the keywords beside `allOf`"]
        )

    @pytest.mark.parametrize(
        ("value", "msg"),
        [
            pytest.param(
                {},
                "Value error, Value does not match the keywords beside `allOf`",
                id="object",
            ),
            pytest.param(
                "a",
                "Input should be a valid dictionary or instance of Model",
                id="string",
            ),
        ],
    )
    def test_all_of_type_conflicting_with_object_branches(
        self,
        value: SchemaRaw | str,
        msg: str,
    ) -> None:
        """Test a non-object `type` beside object branches rejects objects and its own type."""
        schema = Schema.model_validate({"type": "string", "allOf": [{"type": "object"}]})
        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate(value)

        assert [error["msg"] for error in dump_errors(exc_info.value)] == [msg]

    @pytest.mark.parametrize(
        ("schema_raw", "payload", "checked"),
        [
            pytest.param(
                {
                    "type": "object",
                    "properties": {"a": {"type": "integer"}},
                    "allOf": [{"type": "object", "properties": {"b": {"type": "integer"}}}],
                    "not": {"const": {"a": 2}},
                },
                {"a": 1},
                {"a": 1},
                id="root-object",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {
                        "p": {
                            "allOf": [{"type": "object", "properties": {"a": {"type": "integer"}}}],
                            "not": {"const": {"a": 2}},
                        },
                    },
                },
                {"p": {"a": 1}},
                {"a": 1},
                id="nested-property",
            ),
        ],
    )
    def test_all_of_not_runs_once(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        schema_raw: SchemaRaw,
        payload: dict[str, int | dict[str, int]],
        checked: dict[str, int],
    ) -> None:
        """Test a `not` beside an object `allOf` runs once per value, at the root and nested."""
        inputs: list[AnnotationType] = []
        validate = Not.validate

        def record(self: Not, data: AnnotationType, /) -> AnnotationType:
            inputs.append(data)
            return validate(self, data)

        monkeypatch.setattr(Not, "validate", record)
        model = to_model(Schema.model_validate(schema_raw))

        model.model_validate(payload)

        assert inputs == [checked]

    def test_all_of_recursive_own_keywords(self) -> None:
        """Test the keywords beside `allOf` in a recursive def resolve its `$ref`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"t": {"$ref": "#/$defs/T"}},
                "required": ["t"],
                "$defs": {
                    "T": {
                        "type": "array",
                        "allOf": [{"type": "array"}],
                        "items": {"$ref": "#/$defs/T"},
                        "maxItems": 1,
                    },
                },
            }
        )

        model = to_model(schema)

        assert model.model_validate({"t": [[[]]]}).model_dump() == snapshot({"t": [[[]]]})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"t": [[], []]})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("t",),
                    "msg": "Value error, Value does not match the keywords beside `allOf`",
                    "input": [[], []],
                }
            ]
        )

    @pytest.mark.parametrize(
        ("own", "valid", "invalid"),
        [
            pytest.param(
                {"anyOf": [{"type": "integer"}], "not": {"const": 3}},
                4,
                3,
                id="any-of-not",
            ),
            pytest.param({"anyOf": [{"type": "integer"}], "maximum": 5}, 4, 9, id="any-of-bound"),
            pytest.param(
                {"enum": ["a", "abcd"], "not": {"const": "a"}},
                "abcd",
                "a",
                id="enum-not",
            ),
            pytest.param({"enum": ["a", "abcd"], "maxLength": 3}, "a", "abcd", id="enum-bound"),
        ],
    )
    def test_all_of_beside_preceding_keyword(
        self,
        *,
        own: SchemaRaw,
        valid: AnnotationType,
        invalid: AnnotationType,
    ) -> None:
        """Test the keywords beside an `allOf` that `enum` or `anyOf` overrides are checked."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"p": {"allOf": [{"type": ["integer", "string"]}], **own}},
                "required": ["p"],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"p": valid}).model_dump() == {"p": valid}

        with pytest.raises(ValidationError):
            model.model_validate({"p": invalid})


class TestAllOfObjects:
    """Tests for `allOf` over object branches."""

    def test_all_of_untyped_object_branches(self) -> None:
        """Test an untyped `allOf` over two object branches requires the fields of both."""
        schema = Schema.model_validate(
            {
                "allOf": [
                    {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]},
                    {"type": "object", "properties": {"y": {"type": "integer"}}, "required": ["y"]},
                ]
            }
        )

        model = to_model(schema)

        assert model.model_validate({"x": 1, "y": 2}).model_dump() == snapshot({"x": 1, "y": 2})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"x": 1})

        assert dump_errors(exc_info.value) == snapshot(
            [{"type": "missing", "loc": ("y",), "msg": "Field required", "input": {"x": 1}}]
        )

    @pytest.mark.parametrize(
        "schema_raw",
        [
            pytest.param(
                {
                    "allOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/A"}],
                    "$defs": {"A": {"type": "object", "properties": {"a": {"type": "integer"}}}},
                },
                id="ref",
            ),
            pytest.param(
                {
                    "type": "object",
                    "allOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/A"}],
                    "$defs": {"A": {"type": "object", "properties": {"a": {"type": "integer"}}}},
                },
                id="typed-ref",
            ),
            pytest.param(
                {
                    "allOf": [
                        {"type": "object", "properties": {"a": {"type": "integer"}}},
                        {"type": "object", "properties": {"a": {"type": "integer"}}},
                    ]
                },
                id="inline",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {"b": {"type": "integer"}},
                    "allOf": [
                        {"type": "object", "properties": {"a": {"type": "integer"}}},
                        {"type": "object", "properties": {"a": {"type": "integer"}}},
                    ],
                },
                id="inline-beside-properties",
            ),
            pytest.param(
                {
                    "allOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}],
                    "$defs": {"A": _INTEGER_A, "B": _EXTENDS_A},
                },
                id="extended-ref",
            ),
            pytest.param(
                {
                    "allOf": [
                        {"$ref": "#/$defs/A"},
                        {**_EXTENDS_A, "type": "object", "properties": {"b": {}}},
                    ],
                    "$defs": {"A": _INTEGER_A},
                },
                id="extended-beside-properties",
            ),
        ],
    )
    def test_all_of_shared_object_branch(self, schema_raw: SchemaRaw) -> None:
        """Test an object branch repeated or extended by another `allOf` branch is one base."""
        model = to_model(Schema.model_validate(schema_raw))

        assert model.model_validate({"a": "1"}).model_dump(exclude_unset=True) == snapshot({"a": 1})

    @pytest.mark.parametrize(
        ("schema_raw", "payload"),
        [
            pytest.param(
                {"type": "object", "allOf": [{"$ref": "#/$defs/R"}], "maxProperties": 2},
                {"toolong": 1},
                id="beside-keyword",
            ),
            pytest.param(
                {
                    "type": "object",
                    "allOf": [
                        {"$ref": "#/$defs/R"},
                        {"type": "object", "propertyNames": {"minLength": 2}},
                    ],
                },
                {"toolong": 1},
                id="beside-object-branch-ref-check",
            ),
            pytest.param(
                {
                    "type": "object",
                    "allOf": [
                        {"$ref": "#/$defs/R"},
                        {"type": "object", "propertyNames": {"minLength": 2}},
                    ],
                },
                {"a": 1},
                id="beside-object-branch-own-check",
            ),
        ],
    )
    def test_all_of_keeps_applicators_of_a_ref_model(
        self,
        schema_raw: SchemaRaw,
        payload: dict[str, int],
    ) -> None:
        """Test an `allOf` over a model from another conversion keeps every applicator."""
        referenced = to_model(
            Schema.model_validate(
                {"type": "object", "properties": {"a": {}}, "propertyNames": {"maxLength": 1}}
            )
        )

        model = to_model(
            Schema.model_validate(schema_raw),
            refs={"#/$defs/R": referenced},
        )

        with pytest.raises(ValidationError, match="propertyNames"):
            model.model_validate(payload)

    def test_all_of_type_list(self) -> None:
        """Test an `allOf` beside a list `type` converts, and its object branch still applies."""
        schema = Schema.model_validate(
            {
                "type": ["object", "null"],
                "allOf": [
                    {"type": "object", "properties": {"x": {"type": "integer"}}, "required": ["x"]}
                ],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"x": 1}).model_dump() == snapshot({"x": 1})

        with pytest.raises(ValidationError):
            model.model_validate(None)

    def test_all_of_one_of_required_branch(self) -> None:
        """Test a `oneOf` of typed `required` branches beside object branches matches one."""
        schema = Schema.model_validate(
            {
                "allOf": [
                    {"type": "object", "properties": {"k": {}}},
                    {
                        "oneOf": [
                            {"type": "object", "required": ["a"]},
                            {"type": "object", "required": ["b"]},
                        ]
                    },
                ]
            }
        )

        model = to_model(schema)

        assert model.model_validate({"a": 1}).model_dump() == snapshot({"a": 1})

        with pytest.raises(ValidationError):
            model.model_validate({"a": 1, "b": 1})

        with pytest.raises(ValidationError):
            model.model_validate({})

    def test_all_of_untyped_properties_over_object_branches(self) -> None:
        """Test an untyped schema with `properties` over object branches builds one object model."""
        schema = Schema.model_validate(
            {
                "properties": {"y": {"type": "integer"}},
                "required": ["y"],
                "allOf": [{"type": "object", "properties": {"x": {"type": "integer"}}}],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"x": "1", "y": "2"}).model_dump() == snapshot({"x": 1, "y": 2})

    @pytest.mark.parametrize(
        ("schema_raw", "msg"),
        [
            pytest.param(
                {"allOf": [_CLOSED_A, _OPEN_B]},
                "Value error, Value does not match `allOf[0]`",
                id="closed-first",
            ),
            pytest.param(
                {"type": "object", "allOf": [_OPEN_B, _CLOSED_A]},
                "Value error, Value does not match `allOf[1]`",
                id="closed-last",
            ),
            pytest.param(
                {"allOf": [{"$ref": "#/$defs/A"}, _OPEN_B], "$defs": {"A": _CLOSED_A}},
                "Value error, Value does not match `allOf[0]`",
                id="closed-ref",
            ),
            pytest.param(
                {"type": "object", "properties": {"b": {}}, "allOf": [_CLOSED_A]},
                "Value error, Value does not match `allOf[0]`",
                id="beside-properties",
            ),
            pytest.param(
                {"allOf": [_CLOSED_A]},
                "Extra inputs are not permitted",
                id="closed-only",
            ),
        ],
    )
    def test_all_of_closed_object_branch(
        self,
        *,
        schema_raw: SchemaRaw,
        msg: str,
    ) -> None:
        """Test a branch with `additionalProperties: false` rejects the keys of the rest."""
        model = to_model(Schema.model_validate(schema_raw))

        assert model.model_validate({"a": 1}).model_dump(exclude_unset=True) == {"a": 1}

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": 1, "b": 1})

        assert [error["msg"] for error in dump_errors(exc_info.value)] == [msg]

    @pytest.mark.parametrize(
        ("schema_raw", "valid", "invalid"),
        [
            pytest.param(
                {
                    "allOf": [{"type": "object", "properties": {"b": {}}, "required": ["b"]}],
                    "properties": {"b": {}},
                },
                {"b": 1},
                {},
                id="own-drops-required",
            ),
            pytest.param(
                {
                    "allOf": [{"type": "object", "properties": {"b": {"type": "string"}}}],
                    "properties": {"b": {}},
                },
                {"b": "s"},
                {"b": 1},
                id="own-drops-type",
            ),
            pytest.param(
                {
                    "allOf": [
                        _OPEN_B,
                        {"type": "object", "properties": {"b": {}}, "required": ["b"]},
                    ]
                },
                {"b": 1},
                {},
                id="branch-drops-required",
            ),
            pytest.param(
                {
                    "allOf": [
                        {"type": "object", "properties": {"b": {"type": "string"}}},
                        {"type": "object", "properties": {"b": {"maxLength": 1}}},
                    ],
                },
                {"b": "s"},
                {"b": "ss"},
                id="branch-drops-type",
            ),
            pytest.param(
                {
                    "allOf": [{"$ref": "#/$defs/B"}, _OPEN_B],
                    "$defs": {"B": {"type": "object", "properties": {"b": {"type": "string"}}}},
                },
                {"b": "s"},
                {"b": 1},
                id="ref-drops-type",
            ),
        ],
    )
    def test_all_of_shadowed_object_branch(
        self,
        *,
        schema_raw: SchemaRaw,
        valid: dict[str, Any],
        invalid: dict[str, Any],
    ) -> None:
        """Test a branch whose field another declaration replaces still checks that field."""
        model = to_model(Schema.model_validate(schema_raw))
        dumped = to_model(Schema.model_validate(model.model_json_schema()))

        for checked in (model, dumped):
            assert checked.model_validate(valid).model_dump(exclude_unset=True) == valid

            with pytest.raises(ValidationError):
                checked.model_validate(invalid)

    @pytest.mark.parametrize(
        ("branch", "own", "valid", "invalid"),
        [
            pytest.param(_OBJECT, {"enum": [{"a": 1}]}, {"a": 1}, {"a": 2}, id="enum"),
            pytest.param(_OBJECT, {"const": {"a": 1}}, {"a": 1}, {"a": 2}, id="const"),
            pytest.param(
                _OBJECT,
                {"properties": {"a": {"type": "integer"}}},
                {"a": 1},
                {"a": "s"},
                id="properties",
            ),
            pytest.param(
                _OBJECT,
                {"patternProperties": {"^x": {"type": "integer"}}},
                {"x1": 1},
                {"x1": "s"},
                id="pattern-properties",
            ),
            pytest.param(
                _OBJECT,
                {"propertyNames": {"maxLength": 1}},
                {"a": 1},
                {"ab": 1},
                id="property-names",
            ),
            pytest.param(_OBJECT, {"required": ["b"]}, {"b": 1}, {"a": 1}, id="required"),
            pytest.param(
                {"type": "object", "additionalProperties": {"type": "integer"}},
                {"required": ["a"]},
                {"a": 1},
                {},
                id="required-dict-branch",
            ),
            pytest.param(
                _OBJECT_X,
                {"minProperties": 2},
                {"x": 1, "y": 1},
                {"x": 1},
                id="min-properties",
            ),
            pytest.param(_OBJECT_X, {"maxProperties": 0}, {}, {"x": 1}, id="max-properties"),
            pytest.param(
                _OBJECT_X,
                {"additionalProperties": False},
                {},
                {"x": 1},
                id="no-additional",
            ),
            pytest.param(
                _OBJECT,
                {"dependentRequired": {"a": ["b"]}},
                {"a": 1, "b": 1},
                {"a": 1},
                id="dependent-required",
            ),
            pytest.param(
                _OBJECT,
                {"dependentSchemas": {"a": {"type": "object", "required": ["b"]}}},
                {"a": 1, "b": 1},
                {"a": 1},
                id="dependent-schemas",
            ),
            pytest.param(
                _OBJECT,
                {"anyOf": [_REQUIRED_B, _REQUIRED_C]},
                {"b": 1},
                {"a": 1},
                id="any-of",
            ),
            pytest.param(
                _OBJECT,
                {"oneOf": [_REQUIRED_B, _REQUIRED_C]},
                {"b": 1},
                {"b": 1, "c": 1},
                id="one-of",
            ),
            pytest.param(
                _ARRAY,
                {"items": {"type": "integer"}},
                [1],
                ["s"],
                id="items",
            ),
            pytest.param(
                _ARRAY,
                {"prefixItems": [{"type": "integer"}]},
                [1],
                ["s"],
                id="prefix-items",
            ),
            pytest.param(
                _ARRAY,
                {"contains": {"type": "integer"}},
                [1],
                ["s"],
                id="contains",
            ),
            pytest.param(
                _ARRAY,
                {"contains": {"type": "integer"}, "maxContains": 1},
                [1],
                [1, 2],
                id="max-contains",
            ),
            pytest.param(
                _ARRAY,
                {"contains": {"type": "integer"}, "minContains": 2},
                [1, 2],
                [1],
                id="min-contains",
            ),
            pytest.param(_ARRAY, {"minItems": 1}, [1], [], id="min-items"),
            pytest.param(_ARRAY, {"maxItems": 1}, [1], [1, 2], id="max-items"),
            pytest.param(
                {"$ref": "#/$defs/A"},
                {"maxItems": 1, "$defs": {"A": {"type": "array"}}},
                [1],
                [1, 2],
                id="max-items-ref-branch",
            ),
            pytest.param(
                _ARRAY,
                {"uniqueItems": True},
                [1, 2],
                [1, 1],
                id="unique-items",
            ),
            pytest.param(_NUMBER, {"multipleOf": 2}, 4, 3, id="multiple-of"),
            pytest.param(_NUMBER, {"maximum": 1}, 1, 2, id="maximum"),
            pytest.param(_NUMBER, {"exclusiveMaximum": 1}, 0, 1, id="exclusive-maximum"),
            pytest.param(_NUMBER, {"minimum": 1}, 1, 0, id="minimum"),
            pytest.param(_NUMBER, {"exclusiveMinimum": 1}, 2, 1, id="exclusive-minimum"),
            pytest.param(_STRING, {"minLength": 2}, "ab", "a", id="min-length"),
            pytest.param(_STRING, {"maxLength": 1}, "a", "ab", id="max-length"),
            pytest.param(_STRING, {"pattern": "^a"}, "a", "b", id="pattern"),
        ],
    )
    def test_all_of_checks_every_keyword_beside_it(
        self,
        *,
        branch: SchemaRaw,
        own: SchemaRaw,
        valid: AnnotationType,
        invalid: AnnotationType,
    ) -> None:
        """Test each validating keyword beside `allOf` is checked."""
        model = to_model(Schema.model_validate({"allOf": [branch], **own}))

        assert model.model_validate(valid).model_dump() == valid

        with pytest.raises(ValidationError):
            model.model_validate(invalid)

    @pytest.mark.parametrize(
        "property_schema",
        [
            pytest.param(
                {
                    "oneOf": [{"type": "string"}, {"type": "integer"}],
                    "allOf": [{"type": "string"}],
                    "maxLength": 2,
                },
                id="one-of",
            ),
            pytest.param(
                {"const": "abc", "allOf": [{"type": "string"}], "maxLength": 2},
                id="const",
            ),
        ],
    )
    def test_all_of_property_keywords_beside_producer(self, *, property_schema: SchemaRaw) -> None:
        """Test a property whose `oneOf` or `const` produces the value still checks `maxLength`."""
        schema = Schema.model_validate({"type": "object", "properties": {"s": property_schema}})
        model = to_model(schema)

        with pytest.raises(ValidationError):
            model.model_validate({"s": "abc"})

    @pytest.mark.parametrize(
        "own",
        [
            pytest.param({"maxLength": 1}, id="string"),
            pytest.param({"minimum": 5}, id="number"),
            pytest.param({"minItems": 5}, id="array"),
        ],
    )
    def test_all_of_object_ignores_other_type_keywords(self, own: SchemaRaw) -> None:
        """Test a string, number or array keyword beside an object `allOf` ignores the object."""
        model = to_model(Schema.model_validate({"allOf": [{"type": "object"}], **own}))

        assert model.model_validate({"a": 1, "b": 2}).model_dump() == {"a": 1, "b": 2}

    @pytest.mark.parametrize(
        ("schema_raw", "invalid", "msg"),
        [
            pytest.param(
                {
                    "allOf": [
                        {
                            "type": "object",
                            "properties": {"a": {}},
                            "patternProperties": {"^x": {"type": "integer"}},
                        },
                        {"maxProperties": 3},
                    ]
                },
                {"a": 1, "x1": "s"},
                "Value error, Property `x1` does not satisfy its `patternProperties` schema",
                id="object-branch-applicator",
            ),
            pytest.param(
                {"allOf": [{"allOf": [{"type": "string"}, {"maxLength": 2}]}, {"minLength": 1}]},
                "abc",
                "Value error, Value does not match `allOf[1]`",
                id="nested-all-of",
            ),
            pytest.param(
                {
                    "allOf": [
                        {
                            "type": "object",
                            "properties": {"a": {"type": "integer"}},
                            "not": {"properties": {"a": {"const": 1}}},
                        }
                    ]
                },
                {"a": 1},
                "Value error, Value must not match the `not` schema",
                id="object-branch-not",
            ),
            pytest.param(
                {
                    "allOf": [
                        {
                            "type": "object",
                            "properties": {"a": {"type": "integer"}},
                            "if": {"properties": {"a": {"const": 1}}},
                            "then": {"required": ["b"]},
                        }
                    ]
                },
                {"a": 1},
                "Value error, Value matches `if` but not `then`",
                id="object-branch-if",
            ),
        ],
    )
    def test_all_of_keeps_branch_applicators(
        self,
        schema_raw: SchemaRaw,
        invalid: SchemaRaw | str,
        msg: str,
    ) -> None:
        """Test the applicators of the branch producing the value still run under `AllOf`."""
        model = to_model(Schema.model_validate(schema_raw))

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate(invalid)

        assert [error["msg"] for error in dump_errors(exc_info.value)] == [msg]

    @pytest.mark.parametrize(
        ("first", "second", "invalid", "msg"),
        [
            pytest.param(
                {"required": ["a"]},
                {"required": ["b"]},
                {"a": 1},
                "Value error, Object must have the properties `b`",
                id="required",
            ),
            pytest.param(
                {"dependentRequired": {"a": ["x"]}},
                {"dependentRequired": {"c": ["y"]}},
                {"c": 1},
                "Value error, Property `c` requires `y`",
                id="dependent-required",
            ),
            pytest.param(
                {"minProperties": 1},
                {"maxProperties": 1},
                {"a": 1, "b": 2},
                "Value error, Object must have at most `1` properties",
                id="property-count",
            ),
            pytest.param(
                {"propertyNames": {"maxLength": 3}},
                {"propertyNames": {"minLength": 2}},
                {"a": 1},
                "Value error, Property name `a` does not satisfy the `propertyNames` schema",
                id="applicator",
            ),
            pytest.param(
                {"not": {"required": ["x"]}},
                {"not": {"required": ["y"]}},
                {"y": 1},
                "Value error, Value must not match the `not` schema",
                id="not",
            ),
            pytest.param(
                {"if": {"required": ["a"]}, "then": {"required": ["x"]}},
                {"if": {"required": ["c"]}, "then": {"required": ["y"]}},
                {"c": 1},
                "Value error, Value matches `if` but not `then`",
                id="if",
            ),
        ],
    )
    def test_all_of_checks_every_object_branch(
        self,
        *,
        first: SchemaRaw,
        second: SchemaRaw,
        invalid: SchemaRaw,
        msg: str,
    ) -> None:
        """Test the same object keyword on two object branches is checked for both."""
        schema = Schema.model_validate(
            {"allOf": [{"type": "object", **first}, {"type": "object", **second}]}
        )

        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate(invalid)

        assert [error["msg"] for error in dump_errors(exc_info.value)] == [msg]

    @pytest.mark.parametrize(
        ("invalid", "msg"),
        [
            pytest.param({"inline": 1}, "Field required", id="ref-required"),
            pytest.param({"base": 1}, "Field required", id="inline-required"),
            pytest.param(
                {"base": 1, "inline": 1, "a": 1, "b": 1},
                f"Value error, {_BESIDE}",
                id="keyword-beside",
            ),
            pytest.param({"base": 1, "inline": 1, "z": 1}, f"Value error, {_NOT}", id="not"),
        ],
    )
    def test_all_of_ref_and_inline_object_branches(
        self,
        *,
        invalid: SchemaRaw,
        msg: str,
    ) -> None:
        """Test an `allOf` of a `$ref` and an inline object checks both and the keywords beside."""
        schema = Schema.model_validate(
            {
                "allOf": [
                    {"$ref": "#/$defs/Base"},
                    {
                        "type": "object",
                        "properties": {"inline": {"type": "integer"}},
                        "required": ["inline"],
                    },
                ],
                "maxProperties": 3,
                "not": {"type": "object", "required": ["z"]},
                "$defs": {
                    "Base": {
                        "type": "object",
                        "properties": {"base": {"type": "integer"}},
                        "required": ["base"],
                    }
                },
            }
        )

        model = to_model(schema)

        # Base fields come first only when the branches build one model, the cheap path.
        assert list(model.model_fields) == ["base", "inline"]
        assert model.model_validate({"base": 1, "inline": 2}).model_dump() == snapshot(
            {"base": 1, "inline": 2}
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate(invalid)

        assert [error["msg"] for error in dump_errors(exc_info.value)] == [msg]

    @pytest.mark.parametrize(
        ("schema_raw", "invalid", "msg"),
        [
            pytest.param(
                _ref_and_inline({**_INLINE, "allOf": [{"type": "object", "required": ["deep"]}]}),
                {"base": 1},
                "Value error, Object must have the properties `deep`",
                id="inline-all-of",
            ),
            pytest.param(
                _ref_and_inline({**_INLINE, "additionalProperties": False}),
                {"base": 1, "inline": 1},
                _BRANCH_1,
                id="inline-closed",
            ),
            pytest.param(
                _ref_and_inline({**_INLINE, "type": "array"}),
                {"base": 1, "inline": 1},
                _BRANCH_1,
                id="inline-not-object",
            ),
            pytest.param(
                _ref_and_inline({"type": "object", "additionalProperties": {"type": "integer"}}),
                {"base": 1, "x": "s"},
                _BRANCH_1,
                id="inline-without-properties",
            ),
            pytest.param(
                _ref_and_inline(_INLINE, beside={"type": "array"}),
                {"base": 1},
                f"Value error, {_BESIDE}",
                id="beside-not-object",
            ),
            pytest.param(
                {
                    "allOf": [{"$ref": "#/$defs/Map"}, _INLINE],
                    "$defs": {
                        "Map": {"type": "object", "additionalProperties": {"type": "integer"}}
                    },
                },
                {"inline": 1, "x": "s"},
                "Input should be a valid integer, unable to parse string as an integer",
                id="ref-dict-root",
            ),
        ],
    )
    def test_all_of_ref_and_inline_branch_checked_on_its_own(
        self,
        *,
        schema_raw: SchemaRaw,
        invalid: SchemaRaw,
        msg: str,
    ) -> None:
        """Test a `$ref` and an inline object branch the converter cannot build as one model."""
        model = to_model(Schema.model_validate(schema_raw))

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate(invalid)

        assert [error["msg"] for error in dump_errors(exc_info.value)] == [msg]

    def test_all_of_repeated_ref_and_inline_branch(self) -> None:
        """Test a `$ref` repeated beside an inline object branch keeps one base."""
        schema = Schema.model_validate(
            {
                "allOf": [{"$ref": "#/$defs/Base"}, {"$ref": "#/$defs/Base"}, _INLINE],
                "$defs": {"Base": _BASE},
            }
        )

        model = to_model(schema)

        assert model.model_validate({"base": 1, "inline": 2}).model_dump() == snapshot(
            {"base": 1, "inline": 2}
        )

    def test_all_of_inline_branch_description_stays_off_the_model(self) -> None:
        """Test the `description` of an inline object branch is not dumped as the model's."""
        schema = Schema.model_validate(_ref_and_inline({**_INLINE, "description": "Inline doc."}))

        assert "description" not in to_model(schema).model_json_schema()

    def test_all_of_inline_branch_rule_by_path(self) -> None:
        """Test a `ByPath` rule reaches a property of an inline object branch beside a `$ref`."""
        schema = Schema.model_validate(
            _ref_and_inline({"type": "object", "properties": {"inline": {"type": "string"}}})
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/allOf/1/properties/inline"), After(str.upper)),
            ],
        )

        assert model.model_validate({"base": 1, "inline": "ab"}).model_dump() == snapshot(
            {"base": 1, "inline": "AB"}
        )

    def test_all_of_unresolved_ref_beside_inline_branch(self) -> None:
        """Test an unresolved `$ref` beside an inline object branch names its branch."""
        schema = Schema.model_validate({"allOf": [{"$ref": "#/$defs/Missing"}, _INLINE]})

        with pytest.raises(SchemaReferenceError) as exc_info:
            to_model(schema)

        assert exc_info.value.path == snapshot(["allOf[0]"])


class TestAllOfJsonSchema:
    """`allOf` round-trips into the dumped JSON Schema."""

    def test_all_of_round_trips(self) -> None:
        """A non-object `allOf` re-emits the branches it checks on `model_json_schema()`."""
        model = to_model(
            Schema.model_validate({"type": "string", "allOf": [{"minLength": 2}, {"maxLength": 3}]})
        )

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {"ModelAllOf1": {"maxLength": 3, "title": "ModelAllOf1"}},
                "allOf": [{"$ref": "#/$defs/ModelAllOf1"}, {"type": "string"}],
                "minLength": 2,
                "title": "Model",
            }
        )

    def test_all_of_untyped_round_trips(self) -> None:
        """An untyped `allOf` with no keywords beside it emits only the branches it checks."""
        model = to_model(Schema.model_validate({"allOf": [{"type": "integer"}, {"maximum": 9}]}))

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {"ModelAllOf1": {"maximum": 9.0, "title": "ModelAllOf1"}},
                "allOf": [{"$ref": "#/$defs/ModelAllOf1"}],
                "title": "Model",
                "type": "integer",
            }
        )

    def test_all_of_objects_round_trip(self) -> None:
        """An `allOf` over object branches with only metadata beside it dumps as one model."""
        model = to_model(
            Schema.model_validate(
                {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "$id": "https://example.com/model.json",
                    "type": "object",
                    "allOf": [
                        {"type": "object", "properties": {"x": {"type": "integer"}}},
                        {"type": "object", "properties": {"y": {"type": "integer"}}},
                    ],
                }
            )
        )

        assert model.model_json_schema() == snapshot(
            {
                "additionalProperties": True,
                "properties": {
                    "y": {"title": "Y", "type": "integer"},
                    "x": {"title": "X", "type": "integer"},
                },
                "title": "Model",
                "type": "object",
            }
        )

    def test_all_of_ref_with_metadata_round_trips(self) -> None:
        """A property `allOf` over one `$ref` with only metadata beside it dumps as the `$ref`."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {
                        "address": {
                            "allOf": [{"$ref": "#/$defs/Address"}],
                            "title": "Address",
                            "description": "Home address",
                            "readOnly": True,
                        },
                    },
                    "$defs": {
                        "Address": {
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                        },
                    },
                }
            )
        )

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {
                    "Model": {
                        "additionalProperties": True,
                        "properties": {"city": {"title": "City", "type": "string"}},
                        "title": "Model",
                        "type": "object",
                    }
                },
                "additionalProperties": True,
                "properties": {
                    "address": {
                        "$ref": "#/$defs/Model",
                        "description": "Home address",
                        "title": "Address",
                    }
                },
                "title": "Model",
                "type": "object",
            }
        )

    def test_all_of_titled_branch_round_trips(self) -> None:
        """A titled inline branch keeps its own title as its name."""
        model = to_model(
            Schema.model_validate(
                {"allOf": [{"type": "string"}, {"title": "Short", "maxLength": 3}]}
            )
        )

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {"Short": {"maxLength": 3, "title": "Short"}},
                "allOf": [{"$ref": "#/$defs/Short"}],
                "title": "Model",
                "type": "string",
            }
        )

    def test_all_of_nested_round_trips(self) -> None:
        """An `allOf` producing a nested `allOf` model emits the branches of both."""
        model = to_model(
            Schema.model_validate(
                {"allOf": [{"allOf": [{"type": "string"}, {"maxLength": 3}]}, {"minLength": 2}]}
            )
        )

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {
                    "pydantic_jsonschema__converters___converter__ModelAllOf1__1": {
                        "maxLength": 3,
                        "title": "ModelAllOf1",
                    },
                    "pydantic_jsonschema__converters___converter__ModelAllOf1__2": {
                        "minLength": 2,
                        "title": "ModelAllOf1",
                    },
                },
                "allOf": [
                    {"$ref": "#/$defs/pydantic_jsonschema__converters___converter__ModelAllOf1__1"},
                    {"$ref": "#/$defs/pydantic_jsonschema__converters___converter__ModelAllOf1__2"},
                ],
                "title": "Model",
                "type": "string",
            }
        )

    def test_all_of_repeated_not_round_trips(self) -> None:
        """A `not` beside `allOf` and one in the producing branch are both emitted."""
        model = to_model(
            Schema.model_validate(
                {"allOf": [{"type": "integer", "not": {"const": 1}}], "not": {"const": 2}}
            )
        )

        assert model.model_json_schema() == snapshot(
            {
                "allOf": [
                    {"not": {"const": 1, "type": "integer"}, "title": "Model", "type": "integer"},
                    {"not": {"const": 2, "type": "integer"}},
                ]
            }
        )

    def test_all_of_object_branch_applicators_round_trip(self) -> None:
        """Test the applicators of every object branch are dumped."""
        schema = Schema.model_validate(
            {
                "allOf": [
                    {"type": "object", "propertyNames": {"maxLength": 3}},
                    {"type": "object", "propertyNames": {"minLength": 2}},
                ]
            }
        )

        assert to_model(schema).model_json_schema() == snapshot(
            {
                "allOf": [
                    {
                        "additionalProperties": True,
                        "properties": {},
                        "propertyNames": {"maxLength": 3},
                        "title": "Model",
                        "type": "object",
                    },
                    {"propertyNames": {"minLength": 2}},
                ]
            }
        )

    def test_all_of_object_branch_applicators_beside_properties_round_trip(self) -> None:
        """Test the applicators of every object branch are dumped beside own `properties`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"c": {}},
                "allOf": [
                    {"type": "object", "properties": {"a": {}}, "propertyNames": {"minLength": 1}},
                    {"type": "object", "properties": {"b": {}}, "propertyNames": {"maxLength": 2}},
                ],
            }
        )

        assert to_model(schema).model_json_schema() == snapshot(
            {
                "allOf": [
                    {
                        "additionalProperties": True,
                        "properties": {
                            "b": {"title": "B"},
                            "a": {"title": "A"},
                            "c": {"title": "C"},
                        },
                        "propertyNames": {"minLength": 1},
                        "title": "Model",
                        "type": "object",
                    },
                    {"propertyNames": {"maxLength": 2}},
                ]
            }
        )

    def test_all_of_recursive_closed_branch_round_trip(self) -> None:
        """Test a closed object branch reaching back to its `allOf` def dumps a `$ref` to it."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"t": {"$ref": "#/$defs/T"}},
                "required": ["t"],
                "$defs": {
                    "A": {
                        "title": "A",
                        "type": "object",
                        "properties": {"c": {"type": "array", "items": {"$ref": "#/$defs/T"}}},
                        "additionalProperties": False,
                    },
                    "B": {"type": "object", "properties": {"b": {"type": "integer"}}},
                    "T": {"title": "T", "allOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}]},
                },
            }
        )

        assert to_model(schema).model_json_schema() == snapshot(
            {
                "$defs": {
                    "A": {
                        "additionalProperties": False,
                        "properties": {
                            "c": {"items": {"$ref": "#/$defs/T"}, "title": "C", "type": "array"}
                        },
                        "title": "A",
                        "type": "object",
                    },
                    "T": {
                        "additionalProperties": True,
                        "allOf": [{"$ref": "#/$defs/A"}],
                        "properties": {
                            "b": {"title": "B", "type": "integer"},
                            "c": {"items": {"$ref": "#/$defs/T"}, "title": "C", "type": "array"},
                        },
                        "title": "T",
                        "type": "object",
                    },
                },
                "additionalProperties": True,
                "properties": {"t": {"$ref": "#/$defs/T"}},
                "required": ["t"],
                "title": "Model",
                "type": "object",
            }
        )

    @pytest.mark.parametrize(
        ("pattern", "invalid"),
        [
            pytest.param(
                {"$ref": "#/$defs/B"},
                {"x": {"x": {"a": "s"}}},
                id="ref",
            ),
            pytest.param(
                {"type": "array", "items": {"$ref": "#/$defs/B"}},
                {"x": [{"x": [{"a": "s"}]}]},
                id="list",
            ),
            pytest.param(
                {"anyOf": [{"$ref": "#/$defs/B"}, {"type": "string"}]},
                {"x": {"x": {"a": "s"}}},
                id="union",
            ),
        ],
    )
    def test_all_of_base_reaching_back_round_trip(
        self,
        *,
        pattern: SchemaRaw,
        invalid: dict[str, Any],
    ) -> None:
        """Test an `allOf` base whose keyword reaches back to it dumps a `$ref` to its def."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"t": {"$ref": "#/$defs/T"}},
                "required": ["t"],
                "$defs": {
                    "B": {
                        "type": "object",
                        "properties": {"a": {"type": "integer"}},
                        "patternProperties": {"^x": pattern},
                    },
                    "T": {
                        "allOf": [
                            {"$ref": "#/$defs/B"},
                            {"type": "object", "properties": {"b": {"type": "integer"}}},
                        ],
                    },
                },
            }
        )

        model = to_model(schema)
        dumped = to_model(Schema.model_validate(model.model_json_schema()))

        for checked in (model, dumped):
            with pytest.raises(ValidationError):
                checked.model_validate({"t": invalid})
