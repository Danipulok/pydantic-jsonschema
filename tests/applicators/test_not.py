"""Tests for the `not` applicator."""

import pytest
from inline_snapshot import Is, snapshot
from pydantic import JsonValue, ValidationError

from pydantic_jsonschema import (
    to_model,
)
from pydantic_jsonschema.schema import Schema
from tests.builders.schemas import NEXT_MODEL_REF
from tests.conftest import dump_errors

__all__: list[str] = []


class TestNot:
    """Tests for `not` enforcement."""

    def test_not_untyped_object_keywords(self) -> None:
        """Test an untyped `not` subschema rejects only objects matching its object keywords."""
        schema = Schema.model_validate(
            {"type": "object", "properties": {"x": {}}, "not": {"required": ["y"]}}
        )

        model = to_model(schema)

        assert model.model_validate({"x": 1}).model_dump() == snapshot({"x": 1})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"x": 1, "y": 2})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": {"x": 1, "y": 2},
                }
            ]
        )

    def test_not_scalar(self) -> None:
        """Test `not` on a scalar root value (a forbidden constant)."""
        schema = Schema.model_validate({"type": "string", "not": {"const": "admin"}})
        model = to_model(schema)

        assert model.model_validate("alice").model_dump() == snapshot("alice")

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate("admin")

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": "admin",
                }
            ]
        )

    def test_not_field(self) -> None:
        """Test `not` on an object property."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"name": {"type": "string", "not": {"const": "root"}}},
                "required": ["name"],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"name": "bob"}).model_dump() == snapshot({"name": "bob"})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"name": "root"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("name",),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": "root",
                }
            ]
        )

    def test_not_root_object(self) -> None:
        """Test `not` on a root object model (wrapped via a `before` validator)."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"role": {"type": "string"}},
                "not": {
                    "type": "object",
                    "properties": {"secret": {"type": "integer"}},
                    "required": ["secret"],
                },
            }
        )

        model = to_model(schema)

        assert model.model_validate({"role": "user"}).model_dump() == snapshot({"role": "user"})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"role": "user", "secret": 1})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": {"role": "user", "secret": 1},
                }
            ]
        )

    def test_not_ref(self) -> None:
        """Test `not` pointing at a `$ref` (resolved via the bound namespace)."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "not": {"$ref": "#/$defs/Banned"},
                "properties": {"x": {"type": "integer"}},
                "$defs": {
                    "Banned": {
                        "type": "object",
                        "properties": {"evil": {"type": "integer"}},
                        "required": ["evil"],
                    },
                },
            }
        )

        model = to_model(schema)

        assert model.model_validate({"x": 1}).model_dump() == snapshot({"x": 1})

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"evil": 1})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": {"evil": 1},
                }
            ]
        )

    def test_not_on_a_referenced_object(self) -> None:
        """Test `not` on an object definition is checked where a `$ref` uses it."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"item": {"$ref": "#/$defs/Item"}},
                "required": ["item"],
                "$defs": {
                    "Item": {
                        "type": "object",
                        "properties": {"a": {"type": "integer"}},
                        "not": {"type": "object", "required": ["zz"]},
                    },
                },
            }
        )

        model = to_model(schema)

        assert model.model_validate({"item": {"a": 1}}).model_dump(exclude_unset=True) == snapshot(
            {"item": {"a": 1}}
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"item": {"a": 1, "zz": 1}})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("item",),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": {"a": 1, "zz": 1},
                }
            ]
        )

    def test_not_over_a_one_of_referring_back(self) -> None:
        """Test `not` over a discriminated `oneOf` that refers back to its own def."""
        schema = Schema.model_validate(
            {
                "$ref": "#/$defs/Node",
                "$defs": {
                    "Leaf": {
                        "type": "object",
                        "properties": {"kind": {"const": "leaf"}},
                        "required": ["kind"],
                    },
                    "Node": {
                        "type": "object",
                        "properties": {
                            "kind": {"const": "node"},
                            "x": {
                                "not": {
                                    "oneOf": [{"$ref": "#/$defs/Leaf"}, {"$ref": "#/$defs/Node"}]
                                }
                            },
                        },
                        "required": ["kind", "x"],
                    },
                },
            }
        )

        model = to_model(schema)

        assert model.model_validate({"kind": "node", "x": 5}).model_dump() == snapshot(
            {"kind": "node", "x": 5}
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"kind": "node", "x": {"kind": "leaf"}})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("x",),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": {"kind": "leaf"},
                }
            ]
        )

    @pytest.mark.parametrize(
        "branch",
        [
            pytest.param(
                {"type": "object", "properties": {"a": {"type": "integer"}}},
                id="inline",
            ),
            pytest.param({"$ref": "#/$defs/Item"}, id="ref"),
        ],
    )
    def test_not_beside_a_one_branch_any_of(self, *, branch: dict[str, JsonValue]) -> None:
        """Test `not` beside an `anyOf` that collapses to its one object branch is checked."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "item": {
                        "anyOf": [branch],
                        "not": {"type": "object", "required": ["zz"]},
                    },
                },
                "required": ["item"],
                "$defs": {
                    "Item": {"type": "object", "properties": {"a": {"type": "integer"}}},
                },
            }
        )

        model = to_model(schema)

        assert model.model_validate({"item": {"a": 1}}).model_dump(exclude_unset=True) == snapshot(
            {"item": {"a": 1}}
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"item": {"a": 1, "zz": 1}})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("item",),
                    "msg": "Value error, Value must not match the `not` schema",
                    "input": {"a": 1, "zz": 1},
                }
            ]
        )


class TestNotJsonSchema:
    """`not` round-trips into the dumped JSON Schema."""

    def test_not_round_trips(self) -> None:
        """A converted model re-emits its `not` keyword on `model_json_schema()`."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {"x": {"type": "integer", "not": {"const": 5}}},
                    "required": ["x"],
                }
            )
        )

        assert model.model_json_schema()["properties"]["x"] == snapshot(
            {"not": {"const": 5, "type": "integer"}, "title": "X", "type": "integer"}
        )

    def test_not_root_object_round_trips(self) -> None:
        """A root-object `not` (applied via the model wrapper) also re-emits its keyword."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {"role": {"type": "string"}},
                    "not": {
                        "type": "object",
                        "properties": {"secret": {"type": "integer"}},
                        "required": ["secret"],
                    },
                }
            )
        )

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {
                    "Model": {
                        "additionalProperties": True,
                        "properties": {"secret": {"title": "Secret", "type": "integer"}},
                        "required": ["secret"],
                        "title": "Model",
                        "type": "object",
                    }
                },
                "additionalProperties": True,
                "not": {"$ref": "#/$defs/Model"},
                "properties": {"role": {"title": "Role", "type": "string"}},
                "title": "Model",
                "type": "object",
            }
        )

    def test_not_recursive_ref_round_trips(self) -> None:
        """A recursive `not` branch keeps its `$ref` resolvable from the document root."""
        model = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {"a": {"not": {"$ref": "#/$defs/Node"}}},
                    "required": ["a"],
                    "$defs": {
                        "Node": {
                            "type": "object",
                            "properties": {"next": {"$ref": "#/$defs/Node"}},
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
                        "properties": {"next": Is(NEXT_MODEL_REF)},
                        "title": "Model",
                        "type": "object",
                    }
                },
                "additionalProperties": True,
                "properties": {"a": {"not": {"$ref": "#/$defs/Model"}, "title": "A"}},
                "required": ["a"],
                "title": "Model",
                "type": "object",
            }
        )
