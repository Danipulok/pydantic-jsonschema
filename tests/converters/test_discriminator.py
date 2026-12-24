"""Tests for discriminated `oneOf` unions."""

import pytest
from inline_snapshot import snapshot
from pydantic import ValidationError

from pydantic_jsonschema import (
    to_model,
)
from pydantic_jsonschema.schema import Schema
from tests.conftest import SchemaRaw, dump_errors

__all__: list[str] = []


class TestDiscriminatedOneOf:
    """`oneOf` branches sharing a const tag map to a Pydantic discriminated union."""

    def test_routes_by_tag(self) -> None:
        """A const-tagged `oneOf` validates each branch by its discriminator value."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "pet": {
                    "oneOf": [
                        {
                            "type": "object",
                            "title": "Cat",
                            "properties": {
                                "type": {"const": "cat"},
                                "meow": {"type": "boolean"},
                            },
                            "required": ["type", "meow"],
                        },
                        {
                            "type": "object",
                            "title": "Dog",
                            "properties": {
                                "type": {"const": "dog"},
                                "bark": {"type": "boolean"},
                            },
                            "required": ["type", "bark"],
                        },
                    ],
                },
            },
            "required": ["pet"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        cat = model(pet={"type": "cat", "meow": True})
        assert cat.model_dump() == snapshot({"pet": {"type": "cat", "meow": True}})

        dog = model(pet={"type": "dog", "bark": False})
        assert dog.model_dump() == snapshot({"pet": {"type": "dog", "bark": False}})

    def test_root_level_discriminated_union(self) -> None:
        """A root `oneOf` of tagged objects becomes a discriminated `RootModel`."""
        schema_raw: SchemaRaw = {
            "oneOf": [
                {
                    "type": "object",
                    "title": "Cat",
                    "properties": {"type": {"const": "cat"}, "meow": {"type": "boolean"}},
                    "required": ["type", "meow"],
                },
                {
                    "type": "object",
                    "title": "Dog",
                    "properties": {"type": {"const": "dog"}, "bark": {"type": "boolean"}},
                    "required": ["type", "bark"],
                },
            ],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        pet = model.model_validate({"type": "cat", "meow": True})
        assert pet.model_dump() == snapshot({"type": "cat", "meow": True})

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {
                    "Cat": {
                        "additionalProperties": True,
                        "properties": {
                            "type": {"const": "cat", "title": "Type", "type": "string"},
                            "meow": {"title": "Meow", "type": "boolean"},
                        },
                        "required": ["type", "meow"],
                        "title": "Cat",
                        "type": "object",
                    },
                    "Dog": {
                        "additionalProperties": True,
                        "properties": {
                            "type": {"const": "dog", "title": "Type", "type": "string"},
                            "bark": {"title": "Bark", "type": "boolean"},
                        },
                        "required": ["type", "bark"],
                        "title": "Dog",
                        "type": "object",
                    },
                },
                "discriminator": {
                    "mapping": {"cat": "#/$defs/Cat", "dog": "#/$defs/Dog"},
                    "propertyName": "type",
                },
                "oneOf": [{"$ref": "#/$defs/Cat"}, {"$ref": "#/$defs/Dog"}],
                "title": "Model",
            }
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"type": "fish"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "union_tag_invalid",
                    "loc": (),
                    "msg": "Input tag 'fish' found using 'type' does not match any of the expected tags: 'cat', 'dog'",
                    "input": {"type": "fish"},
                }
            ]
        )

    def test_unknown_tag_rejected(self) -> None:
        """A value whose tag matches no branch is rejected as an invalid tag."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "pet": {
                    "oneOf": [
                        {
                            "type": "object",
                            "title": "Cat",
                            "properties": {"type": {"const": "cat"}},
                            "required": ["type"],
                        },
                        {
                            "type": "object",
                            "title": "Dog",
                            "properties": {"type": {"const": "dog"}},
                            "required": ["type"],
                        },
                    ],
                },
            },
            "required": ["pet"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model(pet={"type": "fish"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "union_tag_invalid",
                    "loc": ("pet",),
                    "msg": "Input tag 'fish' found using 'type' does not match any of the expected tags: 'cat', 'dog'",
                    "input": {"type": "fish"},
                }
            ]
        )

    def test_routing_uses_tag_not_structure(self) -> None:
        """Validation routes by the tag value, then checks that one branch's shape."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "pet": {
                    "oneOf": [
                        {
                            "type": "object",
                            "title": "Cat",
                            "properties": {
                                "type": {"const": "cat"},
                                "meow": {"type": "boolean"},
                            },
                            "required": ["type", "meow"],
                        },
                        {
                            "type": "object",
                            "title": "Dog",
                            "properties": {
                                "type": {"const": "dog"},
                                "bark": {"type": "boolean"},
                            },
                            "required": ["type", "bark"],
                        },
                    ],
                },
            },
            "required": ["pet"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        # Tag says `cat`, so the `cat` branch is checked: its required `meow` is missing.
        #  The error is branch-specific (`pet.cat.meow`), not "matches N oneOf branches".
        with pytest.raises(ValidationError) as exc_info:
            model(pet={"type": "cat", "bark": True})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "missing",
                    "loc": ("pet", "cat", "meow"),
                    "msg": "Field required",
                    "input": {"type": "cat", "bark": True},
                }
            ]
        )

    def test_dump_round_trips_one_of_with_discriminator(self) -> None:
        """A discriminated union dumps back as `oneOf` plus a `discriminator`."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "pet": {
                    "oneOf": [
                        {
                            "type": "object",
                            "title": "Cat",
                            "properties": {"type": {"const": "cat"}},
                            "required": ["type"],
                        },
                        {
                            "type": "object",
                            "title": "Dog",
                            "properties": {"type": {"const": "dog"}},
                            "required": ["type"],
                        },
                    ],
                },
            },
            "required": ["pet"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        assert model.model_json_schema() == snapshot(
            {
                "$defs": {
                    "Cat": {
                        "additionalProperties": True,
                        "properties": {"type": {"const": "cat", "title": "Type", "type": "string"}},
                        "required": ["type"],
                        "title": "Cat",
                        "type": "object",
                    },
                    "Dog": {
                        "additionalProperties": True,
                        "properties": {"type": {"const": "dog", "title": "Type", "type": "string"}},
                        "required": ["type"],
                        "title": "Dog",
                        "type": "object",
                    },
                },
                "additionalProperties": True,
                "properties": {
                    "pet": {
                        "discriminator": {
                            "mapping": {"cat": "#/$defs/Cat", "dog": "#/$defs/Dog"},
                            "propertyName": "type",
                        },
                        "oneOf": [{"$ref": "#/$defs/Cat"}, {"$ref": "#/$defs/Dog"}],
                        "title": "Pet",
                    }
                },
                "required": ["pet"],
                "title": "Model",
                "type": "object",
            }
        )

    def test_from_references(self) -> None:
        """`oneOf` of `$ref` branches with a shared tag becomes discriminated."""
        schema_raw: SchemaRaw = {
            "$defs": {
                "Cat": {
                    "type": "object",
                    "properties": {"kind": {"const": "cat"}},
                    "required": ["kind"],
                },
                "Dog": {
                    "type": "object",
                    "properties": {"kind": {"const": "dog"}},
                    "required": ["kind"],
                },
            },
            "type": "object",
            "properties": {
                "pet": {"oneOf": [{"$ref": "#/$defs/Cat"}, {"$ref": "#/$defs/Dog"}]},
            },
            "required": ["pet"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        assert model(pet={"kind": "dog"}).model_dump() == snapshot({"pet": {"kind": "dog"}})

        with pytest.raises(ValidationError) as exc_info:
            model(pet={"kind": "bird"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "union_tag_invalid",
                    "loc": ("pet",),
                    "msg": "Input tag 'bird' found using 'kind' does not match any of the expected tags: 'cat', 'dog'",
                    "input": {"kind": "bird"},
                }
            ]
        )

    @pytest.mark.parametrize(
        "order",
        [
            pytest.param(("Leaf", "Node", "Tree"), id="union-last"),
            pytest.param(("Tree", "Leaf", "Node"), id="union-first"),
            pytest.param(("Node", "Tree", "Leaf"), id="union-middle"),
        ],
    )
    def test_recursive_references(self, order: tuple[str, ...]) -> None:
        """A `oneOf` of `$ref` branches that refer back to it routes by tag in any `$defs` order."""
        defs: dict[str, SchemaRaw] = {
            "Leaf": {
                "type": "object",
                "properties": {"kind": {"const": "leaf"}, "v": {"type": "integer"}},
                "required": ["kind", "v"],
            },
            "Node": {
                "type": "object",
                "properties": {
                    "kind": {"const": "node"},
                    "children": {"type": "array", "items": {"$ref": "#/$defs/Tree"}},
                },
                "required": ["kind", "children"],
            },
            "Tree": {"oneOf": [{"$ref": "#/$defs/Leaf"}, {"$ref": "#/$defs/Node"}]},
        }

        schema = Schema.model_validate(
            {
                "$defs": {name: defs[name] for name in order},
                "type": "object",
                "properties": {"t": {"$ref": "#/$defs/Tree"}},
                "required": ["t"],
            }
        )

        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"t": {"kind": "node", "children": [{"kind": "leaf", "v": "x"}]}})

        assert [error["loc"] for error in dump_errors(exc_info.value)] == [
            ("t", "node", "children", 0, "leaf", "v")
        ]

    def test_single_value_enum_tag(self) -> None:
        """A single-value `enum` acts as a const tag for discrimination."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "shape": {
                    "oneOf": [
                        {
                            "type": "object",
                            "title": "Circle",
                            "properties": {"kind": {"enum": ["circle"]}},
                            "required": ["kind"],
                        },
                        {
                            "type": "object",
                            "title": "Square",
                            "properties": {"kind": {"enum": ["square"]}},
                            "required": ["kind"],
                        },
                    ],
                },
            },
            "required": ["shape"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        assert model(shape={"kind": "circle"}).model_dump() == snapshot(
            {"shape": {"kind": "circle"}}
        )

        with pytest.raises(ValidationError) as exc_info:
            model(shape={"kind": "triangle"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "union_tag_invalid",
                    "loc": ("shape",),
                    "msg": "Input tag 'triangle' found using 'kind' does not match any of the expected tags: 'circle', 'square'",
                    "input": {"kind": "triangle"},
                }
            ]
        )

    def test_untyped_branches_fall_back_to_one_of(self) -> None:
        """Tagged branches without `type` stay on the `OneOf` path, since they convert to `Any`."""
        schema = Schema.model_validate(
            {
                "$defs": {
                    "Leaf": {
                        "properties": {"kind": {"const": "leaf"}, "v": {"type": "integer"}},
                        "required": ["kind"],
                    },
                    "Node": {"properties": {"kind": {"const": "node"}}, "required": ["kind"]},
                },
                "type": "object",
                "properties": {
                    "t": {"oneOf": [{"$ref": "#/$defs/Leaf"}, {"$ref": "#/$defs/Node"}]}
                },
                "required": ["t"],
            }
        )

        model = to_model(schema)

        assert model.model_validate({"t": {"kind": "leaf", "v": 1}}).model_dump() == snapshot(
            {"t": {"kind": "leaf", "v": 1}}
        )

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"t": {"kind": "leaf", "v": "x"}})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("t",),
                    "msg": "Value error, Input matches 0 `oneOf` branches, expected exactly 1",
                    "input": {"kind": "leaf", "v": "x"},
                }
            ]
        )

    def test_untagged_branches_fall_back_to_one_of(self) -> None:
        """Without a required const tag, `oneOf` keeps the wrap-validator semantics."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "value": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"tag": {"const": "a"}, "x": {"type": "integer"}},
                        },
                        {
                            "type": "object",
                            "properties": {"tag": {"const": "b"}, "y": {"type": "integer"}},
                        },
                    ],
                },
            },
            "required": ["value"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        # No tag field: both untagged branches match, so the `OneOf` validator
        #  reports the multi-branch match instead of routing by a discriminator.
        with pytest.raises(ValidationError) as exc_info:
            model(value={"x": 1})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("value",),
                    "msg": "Value error, Input matches 2 `oneOf` branches, expected exactly 1",
                    "input": {"x": 1},
                }
            ]
        )

    def test_non_distinct_tag_falls_back_to_one_of(self) -> None:
        """A const shared with the same value across branches is not a discriminator."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "value": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"tag": {"const": "same"}, "x": {"type": "integer"}},
                            "required": ["tag"],
                        },
                        {
                            "type": "object",
                            "properties": {"tag": {"const": "same"}, "y": {"type": "integer"}},
                            "required": ["tag"],
                        },
                    ],
                },
            },
            "required": ["value"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model(value={"tag": "same"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("value",),
                    "msg": "Value error, Input matches 2 `oneOf` branches, expected exactly 1",
                    "input": {"tag": "same"},
                }
            ]
        )

    def test_non_scalar_tag_falls_back_to_one_of(self) -> None:
        """A non-scalar const (only `str` / `int` / `bool` / `None` tag) is not a discriminator."""
        schema_raw: SchemaRaw = {
            "type": "object",
            "properties": {
                "value": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {"kind": {"const": 1.5}},
                            "required": ["kind"],
                        },
                        {
                            "type": "object",
                            "properties": {"kind": {"const": 2.5}},
                            "required": ["kind"],
                        },
                    ],
                },
            },
            "required": ["value"],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model(value={"kind": 9.9})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("value",),
                    "msg": "Value error, Input matches 0 `oneOf` branches, expected exactly 1",
                    "input": {"kind": 9.9},
                }
            ]
        )

    @pytest.mark.parametrize(
        ("tag", "field_name"),
        [
            pytest.param("_type", "type_", id="leading-underscore"),
            pytest.param("model_config", "model_config_", id="model-member"),
        ],
    )
    def test_renamed_tag_falls_back_to_one_of(
        self,
        *,
        tag: str,
        field_name: str,
    ) -> None:
        """A tag renamed as a field routes by its property, even beside a key spelled like the field."""
        schema_raw: SchemaRaw = {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {tag: {"const": "cat"}, "meow": {"type": "boolean"}},
                    "required": [tag, "meow"],
                },
                {
                    "type": "object",
                    "properties": {tag: {"const": "dog"}, "bark": {"type": "boolean"}},
                    "required": [tag, "bark"],
                },
            ],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        document = {tag: "dog", field_name: "fish", "bark": False}
        assert model.model_validate(document).model_dump() == document

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({tag: "fish"})

        assert [error["type"] for error in exc_info.value.errors()] == ["value_error"]

    def test_tag_spelled_like_a_renamed_base_field_routes_by_tag(self) -> None:
        """A tag spelled like the field a base gives `_id` routes by the tag, not by `_id`."""
        base: SchemaRaw = {"type": "object", "properties": {"_id": {"type": "string"}}}
        schema_raw: SchemaRaw = {
            "oneOf": [
                {
                    "type": "object",
                    "allOf": [base],
                    "properties": {"id_": {"const": "cat"}},
                    "required": ["id_"],
                },
                {
                    "type": "object",
                    "allOf": [base],
                    "properties": {"id_": {"const": "dog"}},
                    "required": ["id_"],
                },
            ],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        dog = model.model_validate({"id_": "dog", "_id": "cat"})
        assert dog.model_dump() == snapshot({"_id": "cat", "id_": "dog"})

    def test_tag_with_two_field_names_falls_back_to_one_of(self) -> None:
        """Branches that give the tag two field names fall back to `OneOf`."""
        schema_raw: SchemaRaw = {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {"_type": {"const": "cat"}, "type_": {"type": "string"}},
                    "required": ["_type"],
                },
                {
                    "type": "object",
                    "properties": {"_type": {"const": "dog"}},
                    "required": ["_type"],
                },
            ],
        }

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema)

        dog = model.model_validate({"_type": "dog"})
        assert dog.model_dump() == {"_type": "dog"}

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"_type": "fish"})

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, Input matches 0 `oneOf` branches, expected exactly 1",
                    "input": {"_type": "fish"},
                }
            ]
        )

    @pytest.mark.parametrize(
        ("tag", "error_type"),
        [
            pytest.param("kind", "union_tag_invalid", id="kept"),
            pytest.param("_type", "value_error", id="renamed"),
        ],
    )
    def test_branches_still_being_built_route_by_tag(
        self,
        *,
        tag: str,
        error_type: str,
    ) -> None:
        """A `oneOf` whose every `$ref` branch is still being built routes by its tag, natively when it is kept."""
        defs: dict[str, SchemaRaw] = {
            "B": {
                "type": "object",
                "properties": {tag: {"const": "b"}, "c": {"$ref": "#/$defs/C"}},
                "required": [tag, "c"],
            },
            "C": {
                "type": "object",
                "properties": {tag: {"const": "c"}, "x": {"$ref": "#/$defs/X"}},
                "required": [tag, "x"],
            },
            "X": {"oneOf": [{"$ref": "#/$defs/B"}, {"$ref": "#/$defs/C"}]},
        }

        schema = Schema.model_validate({"$defs": defs, "$ref": "#/$defs/B"})
        model = to_model(schema)

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({tag: "b", "c": {tag: "c", "x": {tag: "z"}}})

        assert [error["type"] for error in exc_info.value.errors()] == [error_type]

    @pytest.mark.parametrize(
        "second_branch",
        [
            pytest.param(
                {"_type": {"const": "b"}, "type_": {"type": "string"}},
                id="same-field-name",
            ),
            pytest.param({"_type": {"const": "b"}}, id="two-field-names"),
        ],
    )
    def test_branch_still_being_built_with_a_like_named_property(
        self,
        *,
        second_branch: dict[str, SchemaRaw],
    ) -> None:
        """A branch still being built that declares `type_` beside the tag `_type` names the tag `type__`."""
        defs: dict[str, SchemaRaw] = {
            "A": {
                "type": "object",
                "properties": {
                    "_type": {"const": "a"},
                    "type_": {"type": "string"},
                    "child": {"$ref": "#/$defs/U"},
                },
                "required": ["_type", "type_"],
            },
            "B": {"type": "object", "properties": second_branch, "required": ["_type"]},
            "U": {"oneOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}]},
        }

        schema = Schema.model_validate({"$defs": defs, "$ref": "#/$defs/U"})
        model = to_model(schema)

        document = {"_type": "a", "type_": "x", "child": {"_type": "b"}}
        assert model.model_validate(document).model_dump(exclude_unset=True) == document

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"_type": "z"})

        assert [error["type"] for error in exc_info.value.errors()] == ["value_error"]

    def test_branch_still_being_built_with_all_of_falls_back_to_one_of(self) -> None:
        """A branch still being built with `allOf` bases, whose field names are unknown, falls back to `OneOf`."""
        defs: dict[str, SchemaRaw] = {
            "Base": {"type": "object", "properties": {"_kind": {"type": "string"}}},
            "A": {
                "type": "object",
                "allOf": [{"$ref": "#/$defs/Base"}],
                "properties": {"kind": {"const": "a"}, "child": {"$ref": "#/$defs/U"}},
                "required": ["kind", "child"],
            },
            "B": {
                "type": "object",
                "properties": {"kind": {"const": "b"}},
                "required": ["kind"],
            },
            "U": {"oneOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}]},
        }

        schema = Schema.model_validate({"$defs": defs, "$ref": "#/$defs/U"})
        model = to_model(schema)

        document = {"kind": "a", "_kind": "b", "child": {"kind": "b"}}
        assert model.model_validate(document).model_dump(exclude_unset=True) == document

        with pytest.raises(ValidationError) as exc_info:
            model.model_validate({"kind": "z"})

        assert [error["type"] for error in exc_info.value.errors()] == ["value_error"]
