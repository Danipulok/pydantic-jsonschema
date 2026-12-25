"""Tests for object-keyword validators (`minProperties` / `dependentRequired` / `required`)."""

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Any

import pytest
from inline_snapshot import Is, snapshot
from pydantic import ValidationError

from pydantic_jsonschema import (
    to_model,
)
from pydantic_jsonschema.schema import Schema
from tests.builders.schemas import TOO_LONG_DICT_MESSAGE
from tests.conftest import SchemaRaw, dump_errors

__all__: list[str] = []


class TestPropertyCount:
    """Tests for `minProperties` / `maxProperties` enforcement."""

    def test_min_properties_object_on_any_mapping(self) -> None:
        """Test `minProperties` on an object model counts the keys of any mapping input."""
        schema = Schema.model_validate(
            {"type": "object", "properties": {"a": {"type": "integer"}}, "minProperties": 2}
        )

        model = to_model(schema)

        with pytest.raises(ValidationError, match="at least `2` properties"):
            model.model_validate(MappingProxyType({"a": 1}))

    def test_min_properties_object(self) -> None:
        """Test `minProperties` on an object with declared properties."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                "minProperties": 2,
            }
        )

        model = to_model(schema)

        assert model.model_validate({"a": 1, "b": 2}).model_dump() == snapshot({"a": 1, "b": 2})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": 1})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Object must have at least `2` properties",
                    "input": {"a": 1},
                }
            ]
        )

        # Non-mapping input passes through the count validator and is rejected by type validation.
        with pytest.raises(ValidationError):
            model.model_validate(5)

    def test_max_properties_counts_extra_keys(self) -> None:
        """Test `maxProperties` counts `extra` keys, not only declared fields."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"a": {"type": "integer"}},
                "maxProperties": 1,
            }
        )

        model = to_model(schema)

        assert model.model_validate({"a": 1}).model_dump() == snapshot({"a": 1})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": 1, "extra": 2})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Object must have at most `1` properties",
                    "input": {"a": 1, "extra": 2},
                }
            ]
        )

    def test_property_count_dict_root(self) -> None:
        """Test `minProperties` / `maxProperties` on a dict-root object (no declared properties)."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "additionalProperties": {"type": "integer"},
                "minProperties": 1,
                "maxProperties": 2,
            }
        )

        model = to_model(schema)

        assert model.model_validate({"a": 1, "b": 2}).model_dump() == snapshot({"a": 1, "b": 2})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "too_short",
                    "loc": (),
                    "msg": "Dictionary should have at least 1 item after validation, not 0",
                    "input": {},
                }
            ]
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": 1, "b": 2, "c": 3})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "too_long",
                    "loc": (),
                    "msg": Is(TOO_LONG_DICT_MESSAGE),
                    "input": {"a": 1, "b": 2, "c": 3},
                }
            ]
        )


class TestDependentRequired:
    """Tests for `dependentRequired` enforcement."""

    def test_dependent_required(self) -> None:
        """Test a trigger property makes its dependent properties required."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "credit_card": {"type": "integer"},
                    "billing_address": {"type": "string"},
                    "cvv": {"type": "integer"},
                },
                "dependentRequired": {"credit_card": ["billing_address", "cvv"]},
            }
        )

        model = to_model(schema)

        # Trigger absent -> no dependency applies.
        assert model.model_validate({}).model_dump() == snapshot({})

        # Trigger present with all dependents.
        assert model.model_validate(
            {"credit_card": 1, "billing_address": "x", "cvv": 2}
        ).model_dump() == snapshot({"credit_card": 1, "billing_address": "x", "cvv": 2})

        # Trigger present, dependents missing.
        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"credit_card": 1})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Property `credit_card` requires `billing_address`, `cvv`",
                    "input": {"credit_card": 1},
                }
            ]
        )

        # Non-mapping input passes through and is rejected by type validation.
        with pytest.raises(ValidationError):
            model.model_validate(5)


class TestUndeclaredRequired:
    """Tests for `required` naming a property that `properties` does not declare."""

    @pytest.mark.parametrize(
        ("schema_raw", "valid", "invalid"),
        [
            pytest.param(
                {"type": "object", "properties": {"a": {}}, "required": ["b"]},
                {"b": 1},
                {"a": 1},
                id="root",
            ),
            pytest.param(
                {
                    "type": "object",
                    "properties": {
                        "p": {"type": "object", "properties": {"a": {}}, "required": ["b"]},
                    },
                    "required": ["p"],
                },
                {"p": {"b": 1}},
                {"p": {"a": 1}},
                id="nested",
            ),
        ],
    )
    def test_undeclared_required(
        self,
        *,
        schema_raw: SchemaRaw,
        valid: dict[str, Any],
        invalid: dict[str, Any],
    ) -> None:
        """Test an undeclared required property must be present."""
        model = to_model(Schema.model_validate(schema_raw))

        assert model.model_validate(valid).model_dump(exclude_unset=True) == valid

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate(invalid)

        assert [error["msg"] for error in exc_info.value.errors()] == [
            "Value error, Object must have the properties `b`"
        ]

        # Non-mapping input passes through and is rejected by type validation.
        with pytest.raises(ValidationError):
            model.model_validate(5)


class TestObjectWithoutProperties:
    """Tests for the keywords of an object with no `properties`."""

    @pytest.mark.parametrize(
        ("keywords", "valid", "invalid"),
        [
            pytest.param({"required": ["a"]}, {"a": 1}, {"b": 1}, id="required"),
            pytest.param({"minProperties": 1}, {"a": 1}, {}, id="min-properties"),
            pytest.param(
                {"dependentRequired": {"a": ["b"]}},
                {"a": 1, "b": 2},
                {"a": 1},
                id="dependent-required",
            ),
            pytest.param({"propertyNames": {"maxLength": 1}}, {"a": 1}, {"ab": 1}, id="names"),
            pytest.param(
                {"patternProperties": {"^x": {"type": "integer", "minimum": 2}}},
                {"x1": 2},
                {"x1": 1},
                id="pattern-properties",
            ),
            pytest.param(
                {"dependentSchemas": {"a": {"type": "object", "required": ["b"]}}},
                {"a": 1, "b": 2},
                {"a": 1},
                id="dependent-schemas",
            ),
        ],
    )
    @pytest.mark.parametrize(
        "values",
        [
            pytest.param({}, id="any-values"),
            pytest.param({"additionalProperties": {"type": "integer"}}, id="schema-values"),
        ],
    )
    @pytest.mark.parametrize("container", [dict, MappingProxyType])
    def test_nested_object_keyword(
        self,
        *,
        keywords: SchemaRaw,
        valid: dict[str, Any],
        invalid: dict[str, Any],
        values: SchemaRaw,
        container: Callable[[dict[str, Any]], Mapping[str, Any]],
    ) -> None:
        """Test a nested object with no `properties` checks its object keywords on any mapping."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"p": {"type": "object", **values, **keywords}},
                "required": ["p"],
            }
        )

        model = to_model(schema)

        instance = model.model_validate({"p": container(valid)})
        assert type(vars(instance)["p"]) is dict
        assert instance.model_dump() == {"p": valid}

        data: dict[str, Mapping[str, Any]] = {"p": container(invalid)}

        with pytest.raises(ValidationError):
            model.model_validate(data)

    @pytest.mark.parametrize(
        "host",
        [
            pytest.param({}, id="untyped"),
            pytest.param({"anyOf": [{}]}, id="any-of"),
        ],
    )
    @pytest.mark.parametrize(
        ("keywords", "invalid"),
        [
            pytest.param({"required": ["y"]}, {}, id="required"),
            pytest.param({"properties": {"y": {"type": "string"}}}, {"y": 1}, id="properties"),
        ],
    )
    def test_untyped_object_keyword_on_any_mapping(
        self,
        *,
        host: SchemaRaw,
        keywords: SchemaRaw,
        invalid: dict[str, Any],
    ) -> None:
        """Test object keywords beside a host that is not an object check any mapping input."""
        schema = Schema.model_validate(
            {"type": "object", "properties": {"p": {**host, **keywords}}, "required": ["p"]}
        )

        model = to_model(schema)

        data: dict[str, Mapping[str, Any]] = {"p": MappingProxyType(invalid)}

        with pytest.raises(ValidationError):
            model.model_validate(data)

    def test_root_object_keyword(self) -> None:
        """Test a root object with schema-valued `additionalProperties` checks `required`."""
        schema = Schema.model_validate(
            {"type": "object", "additionalProperties": {"type": "integer"}, "required": ["a"]}
        )

        model = to_model(schema)

        assert model.model_validate({"a": 1}).model_dump() == {"a": 1}

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"b": 1})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Object must have the properties `a`",
                    "input": {"b": 1},
                }
            ]
        )

    def test_non_mapping_input(self) -> None:
        """Test the checks leave a non-mapping input to the `dict` validation."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"p": {"type": "object", "required": ["a"]}},
                "required": ["p"],
            }
        )

        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"p": 5})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "dict_type",
                    "loc": ("p",),
                    "msg": "Input should be a valid dictionary",
                    "input": 5,
                }
            ]
        )

    @pytest.mark.parametrize(
        ("value", "dumped"),
        [
            pytest.param({"$ref": "#/$defs/T"}, {"$ref": "#/$defs/Model"}, id="ref"),
            pytest.param(
                {"type": "array", "items": {"$ref": "#/$defs/T"}},
                {"items": {"$ref": "#/$defs/Model"}, "type": "array"},
                id="list",
            ),
            pytest.param(
                {"anyOf": [{"$ref": "#/$defs/T"}, {"type": "null"}]},
                {"anyOf": [{"$ref": "#/$defs/Model"}, {"type": "null"}]},
                id="optional",
            ),
        ],
    )
    def test_dump_recursive_keyword(
        self,
        *,
        value: SchemaRaw,
        dumped: SchemaRaw,
    ) -> None:
        """Test a keyword whose value reaches back to the enclosing def dumps a `$ref` to it."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"t": {"$ref": "#/$defs/T"}},
                "required": ["t"],
                "$defs": {
                    "T": {
                        "type": "object",
                        "properties": {
                            "m": {"type": "object", "patternProperties": {"^x": value}},
                        },
                    },
                },
            }
        )

        assert to_model(schema).model_json_schema() == {
            "$defs": {
                "Model": {
                    "additionalProperties": True,
                    "properties": {
                        "m": {
                            "additionalProperties": True,
                            "patternProperties": {"^x": dumped},
                            "title": "M",
                            "type": "object",
                        }
                    },
                    "title": "Model",
                    "type": "object",
                }
            },
            "additionalProperties": True,
            "properties": {"t": {"$ref": "#/$defs/Model"}},
            "required": ["t"],
            "title": "Model",
            "type": "object",
        }

    def test_dump_carries_keywords(self) -> None:
        """Test `model_json_schema()` emits the object keywords of the dict mapping."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "p": {
                        "type": "object",
                        "required": ["a"],
                        "dependentRequired": {"a": ["b"]},
                        "propertyNames": {"maxLength": 1},
                    }
                },
                "required": ["p"],
            }
        )

        assert to_model(schema).model_json_schema() == snapshot(
            {
                "additionalProperties": True,
                "properties": {
                    "p": {
                        "additionalProperties": True,
                        "dependentRequired": {"a": ["b"]},
                        "propertyNames": {"maxLength": 1},
                        "required": ["a"],
                        "title": "P",
                        "type": "object",
                    }
                },
                "required": ["p"],
                "title": "Model",
                "type": "object",
            }
        )


class TestModelKeywordsDump:
    """Tests for the object keywords of a model that no field carries."""

    @pytest.mark.parametrize(
        ("keywords", "valid", "invalid"),
        [
            pytest.param(
                {"required": ["r", "z"]},
                {"r": 1, "z": 1},
                {"r": 1},
                id="required",
            ),
            pytest.param(
                {"minProperties": 2},
                {"r": 1, "z": 1},
                {"r": 1},
                id="min-properties",
            ),
            pytest.param(
                {"maxProperties": 1},
                {"r": 1},
                {"r": 1, "z": 1},
                id="max-properties",
            ),
            pytest.param(
                {"dependentRequired": {"r": ["z"]}},
                {"r": 1, "z": 1},
                {"r": 1},
                id="dependent-required",
            ),
        ],
    )
    def test_keyword_round_trip(
        self,
        *,
        keywords: SchemaRaw,
        valid: dict[str, Any],
        invalid: dict[str, Any],
    ) -> None:
        """Test the keyword dumps, so the dumped schema checks it too."""
        schema = Schema.model_validate(
            {"type": "object", "properties": {"r": {"type": "integer"}}, **keywords}
        )

        model = to_model(schema)
        dumped = to_model(Schema.model_validate(model.model_json_schema()))

        for checked in (model, dumped):
            assert checked.model_validate(valid).model_dump(exclude_unset=True) == valid

            with pytest.raises(ValidationError):
                checked.model_validate(invalid)

    def test_dump_merges_required(self) -> None:
        """Test an undeclared `required` property joins the `required` of the fields."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"r": {"type": "integer"}},
                "required": ["r", "z"],
                "maxProperties": 2,
            }
        )

        assert to_model(schema).model_json_schema() == snapshot(
            {
                "additionalProperties": True,
                "maxProperties": 2,
                "properties": {"r": {"title": "R", "type": "integer"}},
                "required": ["r", "z"],
                "title": "Model",
                "type": "object",
            }
        )

    @pytest.mark.parametrize(
        "keywords",
        [
            pytest.param({"propertyNames": {"maxLength": 3}}, id="property-names"),
            pytest.param({"not": {"type": "object", "required": ["zz"]}}, id="not"),
        ],
    )
    def test_dump_keeps_the_description(self, *, keywords: SchemaRaw) -> None:
        """Test a model subclassed for its keywords keeps the schema's `description`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "description": "A thing.",
                "properties": {"r": {"type": "integer"}},
                **keywords,
            }
        )

        assert to_model(schema).model_json_schema()["description"] == "A thing."
