"""Tests for object keywords on a schema that does not convert to an object model."""

import pytest
from inline_snapshot import snapshot
from pydantic import BaseModel, ValidationError

from pydantic_jsonschema import (
    to_model,
)
from pydantic_jsonschema.rules import ByFunc, MatchContext, ModelAfter, Rule
from pydantic_jsonschema.schema import Schema
from tests.conftest import SchemaRaw, dump_errors

__all__: list[str] = []


class TestIfObject:
    """Tests for `IfObject` enforcement."""

    @pytest.mark.parametrize(
        ("field_schema", "valid", "invalid"),
        [
            pytest.param(
                {"properties": {"y": {"type": "string"}}},
                {"y": "1"},
                {"y": 1},
                id="untyped-properties",
            ),
            pytest.param(
                {"additionalProperties": {"type": "string"}},
                {"y": "1"},
                {"y": 1},
                id="untyped-additional-properties",
            ),
            pytest.param(
                {"patternProperties": {"^y$": {"type": "string"}}},
                {"y": "1"},
                {"y": 1},
                id="untyped-pattern-properties",
            ),
            pytest.param(
                {"propertyNames": {"maxLength": 1}},
                {"y": 1},
                {"yy": 1},
                id="untyped-property-names",
            ),
            pytest.param(
                {
                    "patternProperties": {"^s_": {"type": "string"}},
                    "additionalProperties": {"type": "integer"},
                },
                {"s_a": "x"},
                {"s_a": 1},
                id="untyped-pattern-and-additional-properties",
            ),
            pytest.param({"minProperties": 1}, {"y": 1}, {}, id="untyped-min-properties"),
            pytest.param(
                {"maxProperties": 1},
                {"y": 1},
                {"y": 1, "z": 2},
                id="untyped-max-properties",
            ),
            pytest.param(
                {"dependentRequired": {"y": ["z"]}},
                {"z": 1},
                {"y": 1},
                id="untyped-dependent-required",
            ),
            pytest.param(
                {"dependentSchemas": {"y": {"required": ["z"]}}},
                {"z": 1},
                {"y": 1},
                id="untyped-dependent-schemas",
            ),
            pytest.param(
                {"type": "object", "patternProperties": {"^y$": {"type": "string"}}},
                {"y": "1"},
                {"y": 1},
                id="typed-pattern-properties",
            ),
            pytest.param(
                {"type": "object", "propertyNames": {"maxLength": 1}},
                {"y": 1},
                {"yy": 1},
                id="typed-property-names",
            ),
            pytest.param(
                {"type": "object", "dependentRequired": {"y": ["z"]}},
                {"z": 1},
                {"y": 1},
                id="typed-dependent-required",
            ),
            pytest.param(
                {"type": "object", "dependentSchemas": {"y": {"required": ["z"]}}},
                {"z": 1},
                {"y": 1},
                id="typed-dependent-schemas",
            ),
        ],
    )
    def test_object_keywords_field(
        self,
        field_schema: SchemaRaw,
        valid: SchemaRaw,
        invalid: SchemaRaw,
    ) -> None:
        """Test a mapping is checked against the object keywords and keeps its value."""
        schema = Schema.model_validate(
            {"type": "object", "properties": {"a": field_schema}, "required": ["a"]}
        )

        model = to_model(schema)

        assert model.model_validate({"a": valid}).model_dump() == {"a": valid}

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": invalid})

        assert {error["loc"][0] for error in dump_errors(exc_info.value)} == {"a"}

    @pytest.mark.parametrize(
        ("host", "valid", "invalid"),
        [
            pytest.param(
                {"type": ["object", "null"]},
                {"y": "1"},
                {"y": 1},
                id="type-list",
            ),
            pytest.param(
                {"type": ["object", "null"]},
                None,
                {},
                id="type-list-other-type",
            ),
            pytest.param(
                {"anyOf": [{"type": "object"}, {"type": "null"}]},
                {"y": "1"},
                {"y": 1},
                id="any-of",
            ),
            pytest.param(
                {"oneOf": [{"type": "object"}, {"type": "null"}]},
                {"y": "1"},
                {"y": 1},
                id="one-of",
            ),
            pytest.param(
                {"type": "object", "anyOf": [{"required": ["y"]}, {"required": ["z"]}]},
                {"y": "1"},
                {"z": 1},
                id="typed-any-of",
            ),
            pytest.param(
                {"enum": [{"y": "1"}, {"y": 1}, None]},
                {"y": "1"},
                {"y": 1},
                id="enum",
            ),
        ],
    )
    @pytest.mark.parametrize("root", [True, False])
    def test_object_keywords_beside_another_host(
        self,
        host: SchemaRaw,
        valid: SchemaRaw | None,
        invalid: SchemaRaw,
        *,
        root: bool,
    ) -> None:
        """Test object keywords beside a host that is not an object model check objects."""
        node: SchemaRaw = {**host, "properties": {"y": {"type": "string"}}, "required": ["y"]}
        schema: SchemaRaw = node if root else {"type": "object", "properties": {"a": node}}
        model = to_model(Schema.model_validate(schema))

        model.model_validate(valid if root else {"a": valid})

        with pytest.raises(ValidationError):
            model.model_validate(invalid if root else {"a": invalid})

    @pytest.mark.parametrize("root", [True, False])
    def test_object_keywords_beside_const(self, *, root: bool) -> None:
        """Test object keywords beside `const` reject the constant when it breaks them."""
        node: SchemaRaw = {"const": {"y": 1}, "properties": {"y": {"type": "string"}}}
        schema: SchemaRaw = node if root else {"type": "object", "properties": {"a": node}}
        model = to_model(Schema.model_validate(schema))

        with pytest.raises(ValidationError):
            model.model_validate({"y": 1} if root else {"a": {"y": 1}})

    def test_object_keywords_untyped_root_with_defs(self) -> None:
        """Test an untyped root declaring `$defs` checks its object keywords."""
        schema = Schema.model_validate(
            {
                "$defs": {"N": {"type": "integer"}},
                "properties": {"a": {"$ref": "#/$defs/N"}},
                "required": ["a"],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"a": 1}).model_dump() == snapshot({"a": 1})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": "x"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "int_parsing",
                    "loc": ("a",),
                    "msg": "Input should be a valid integer, unable to parse string as an integer",
                    "input": "x",
                }
            ]
        )

    def test_object_keywords_union_branch(self) -> None:
        """Test an untyped union branch applies its object keywords to objects only."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "v": {"anyOf": [{"minimum": 0, "required": ["a"]}, {"type": "string"}]}
                },
                "required": ["v"],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"v": "s"}).model_dump() == snapshot({"v": "s"})
        assert model.model_validate({"v": {"a": 1}}).model_dump() == snapshot({"v": {"a": 1}})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"v": {}})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("v", "function-wrap[_validate()]"),
                    "msg": "Value error, Object must have the properties `a`",
                    "input": {},
                },
                {
                    "type": "string_type",
                    "loc": ("v", "str"),
                    "msg": "Input should be a valid string",
                    "input": {},
                },
            ]
        )

    def test_object_keywords_union_branch_with_applicator(self) -> None:
        """Test an untyped union branch with `not` keeps its constraints, as on a typed one."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "v": {
                        "anyOf": [
                            {"minimum": 5, "not": {"const": 7}, "required": ["a"]},
                            {"type": "string"},
                        ]
                    }
                },
                "required": ["v"],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"v": 6}).model_dump() == snapshot({"v": 6})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"v": 3})

        assert [error["type"] for error in dump_errors(exc_info.value)] == snapshot(
            ["greater_than_equal", "string_type"]
        )

    @pytest.mark.parametrize(
        "property_name",
        [
            pytest.param("_id", id="leading-underscore"),
            pytest.param("model_validate", id="model-method"),
        ],
    )
    def test_object_keywords_untyped_renamed_field(self, property_name: str) -> None:
        """Test an untyped schema checks a property whose field Pydantic would refuse."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "a": {
                        "properties": {property_name: {"type": "string"}},
                        "required": [property_name],
                    }
                },
                "required": ["a"],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"a": {property_name: "v"}}).model_dump() == {
            "a": {property_name: "v"}
        }

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": {property_name: 1}})

        assert [error["type"] for error in dump_errors(exc_info.value)] == ["string_type"]

    def test_object_keywords_untyped_shadowing_property(self) -> None:
        """Test an untyped schema checks a property shadowing a `BaseModel` attribute, with its warning."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "a": {"properties": {"copy": {"type": "string"}}, "required": ["copy"]}
                },
                "required": ["a"],
            }
        )

        with pytest.warns(UserWarning, match='Field name "copy"'):
            model = to_model(schema)

        assert model.model_validate({"a": {"copy": "v"}}).model_dump() == {"a": {"copy": "v"}}

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": {"copy": 1}})

        assert [error["type"] for error in dump_errors(exc_info.value)] == ["string_type"]

    def test_object_keywords_untyped_non_object(self) -> None:
        """Test an untyped schema's object keywords pass every non-object value."""
        schema = Schema.model_validate(
            {"type": "object", "properties": {"a": {"required": ["y"]}}, "required": ["a"]}
        )

        model = to_model(schema)

        assert model.model_validate({"a": 5}).model_dump() == snapshot({"a": 5})
        assert model.model_validate({"a": [1]}).model_dump() == snapshot({"a": [1]})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"a": {}})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("a",),
                    "msg": "Value error, Object must have the properties `y`",
                    "input": {},
                }
            ]
        )

    def test_object_keywords_recursive_def(self) -> None:
        """Test an untyped `$defs` body referencing itself is checked at every depth."""
        schema = Schema.model_validate(
            {
                "$defs": {
                    "Node": {
                        "properties": {
                            "child": {"$ref": "#/$defs/Node"},
                            "value": {"type": "integer"},
                        },
                        "required": ["value"],
                    }
                },
                "type": "object",
                "properties": {"root": {"$ref": "#/$defs/Node"}},
            }
        )

        model = to_model(schema)

        nested = {"root": {"value": 1, "child": {"value": 2}}}
        assert model.model_validate(nested).model_dump() == snapshot(
            {"root": {"value": 1, "child": {"value": 2}}}
        )

        # A second input reuses the adapter the first one built.
        assert model.model_validate({"root": {"value": 3}}).model_dump() == snapshot(
            {"root": {"value": 3}}
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"root": {"value": 1, "child": {}}})

        # `root` and `child` are optional, so their annotation is a union with `MISSING`, whose
        #  error list and locations differ between the supported `pydantic` versions.
        missing = [
            error["loc"][-1] for error in dump_errors(exc_info.value) if error["type"] == "missing"
        ]

        assert missing == ["value"]

    def test_object_keywords_recursive_dict_def(self) -> None:
        """Test an untyped `dict`-shaped `$defs` body referencing itself is checked."""
        schema = Schema.model_validate(
            {
                "$defs": {
                    "T": {
                        "propertyNames": {"maxLength": 3},
                        "additionalProperties": {"$ref": "#/$defs/T"},
                    }
                },
                "type": "object",
                "properties": {"t": {"$ref": "#/$defs/T"}},
                "required": ["t"],
            }
        )

        model = to_model(schema)

        nested: SchemaRaw = {"t": {"abc": {"de": {}}}}
        assert model.model_validate(nested).model_dump() == snapshot({"t": {"abc": {"de": {}}}})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"t": {"abc": {"long": {}}}})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("t", "abc"),
                    "msg": "Value error, Property name `long` does not satisfy the `propertyNames` schema",
                    "input": {"long": {}},
                }
            ]
        )

    @pytest.mark.parametrize(
        "marker",
        [
            pytest.param({"title": "Checked"}, id="title"),
            pytest.param({"x-checked": True}, id="custom-key"),
        ],
    )
    def test_object_keywords_untyped_keep_metadata_for_rules(self, marker: SchemaRaw) -> None:
        """A rule matching an untyped object's title or custom key reaches the model it becomes."""

        def is_checked(context: MatchContext) -> bool:
            return context.schema.title == "Checked" or bool(
                (context.schema.model_extra or {}).get("x-checked")
            )

        def reject_negative(model: BaseModel) -> BaseModel:
            if vars(model)["x"] < 0:
                msg: str = "negative"
                raise ValueError(msg)
            return model

        node: SchemaRaw = {**marker, "properties": {"x": {"type": "integer"}}}
        model = to_model(
            Schema.model_validate({"type": "object", "properties": {"f": node}}),
            rules=[
                Rule(ByFunc(is_checked), ModelAfter(reject_negative)),
            ],
        )

        model.model_validate({"f": {"x": 1}})

        with pytest.raises(ValidationError, match="negative"):
            model.model_validate({"f": {"x": -1}})
