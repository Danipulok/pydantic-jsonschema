"""Tests for the `rules` parameter: per-node loading via matchers and actions."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, override

import annotated_types
import pytest
from inline_snapshot import snapshot
from pydantic import AfterValidator, BaseModel, JsonValue, ValidationError
from pydantic.functional_validators import ModelWrapValidatorHandler
from pydantic_core import PydanticSerializationError

from pydantic_jsonschema import SchemaConverter, formats, to_model
from pydantic_jsonschema.applicators import Not
from pydantic_jsonschema.rules import (
    Action,
    After,
    AnnotationAction,
    Before,
    ByFunc,
    ByPath,
    ByType,
    Dump,
    MatchContext,
    ModelAfter,
    ModelBefore,
    ModelWrap,
    Override,
    Rule,
)
from pydantic_jsonschema.schema import Schema
from tests.conftest import dump_errors

if TYPE_CHECKING:
    from tests.conftest import SchemaRaw

__all__: list[str] = []

# Mirrors `ByType.target`: any type or typing form a rule can be aimed at.
type ByTypeTargetType = Any

# The value of whatever field a rule happens to wrap, whichever format it carries.
type FieldValueType = Any

# User-declared aliases: `ByType` must resolve them to what they name, at any nesting depth.
type Tags = list[str]
type Timestamps = Tags

# Every type exported from `pydantic_jsonschema.formats`, with the JSON Schema `format` keyword
#  it serves and a value that satisfies it. `test_every_exported_format_type_is_covered` keeps
#  it whole.
_FORMAT_CASES: Final[tuple[tuple[str, ByTypeTargetType, str], ...]] = (
    ("date-time", formats.DateTime, "2024-01-15T10:30:00Z"),
    ("time", formats.Time, "10:30:00"),
    ("date", formats.Date, "2024-01-15"),
    ("duration", formats.Duration, "P1D"),
    ("email", formats.Email, "user@example.com"),
    ("idn-email", formats.IdnEmail, "user@example.com"),
    ("hostname", formats.Hostname, "example.com"),
    ("idn-hostname", formats.IdnHostname, "example.com"),
    ("uuid", formats.UUID, "00000000-0000-7000-8000-000000000000"),
    ("regex", formats.Regex, "^a+$"),
    ("ipv4", formats.IPv4, "192.0.2.1"),
    ("ipv6", formats.IPv6, "2001:db8::1"),
    ("uri", formats.Uri, "https://example.com"),
    ("uri-reference", formats.UriReference, "/path"),
    ("iri", formats.Iri, "https://example.com"),
    ("iri-reference", formats.IriReference, "/path"),
    ("uri-template", formats.UriTemplate, "https://example.com/{id}"),
    ("json-pointer", formats.JsonPointer, "/a/b"),
    ("relative-json-pointer", formats.RelativeJsonPointer, "1/a"),
)

_TAGS_SCHEMA: Final["SchemaRaw"] = {
    "type": "object",
    "properties": {
        "tags": {"type": "array", "items": {"type": "string"}},
        "created": {"type": "string"},
    },
    "required": ["tags", "created"],
}


_USER_SCHEMA: Final["SchemaRaw"] = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "address": {
            "type": "object",
            "properties": {
                "city": {"type": "string"},
                "zip": {"type": "string"},
            },
            "required": ["city", "zip"],
        },
    },
    "required": ["name", "address"],
}


# An external `$ref` resolved through `refs` to a model built by an earlier `to_model` call.
_BASE_REF: Final[str] = "https://example.com/base"


@dataclass(frozen=True, slots=True)
class _AddCheck(AnnotationAction):
    """A custom action adding one of the package's own checks, as a user may write it."""

    check: Not

    @override
    def metadata(self) -> Not:
        return self.check


def csv_to_list(value: str | list[str]) -> list[str]:
    """Split a comma-separated string into a list, passing lists through unchanged."""
    return value.split(",") if isinstance(value, str) else value


def strip_upper(value: str) -> str:
    """Normalize a string by stripping whitespace and upper-casing."""
    return value.strip().upper()


def reject_empty(value: list[str]) -> list[str]:
    """Reject an empty list, else return it unchanged."""
    if not value:
        msg: str = "must not be empty"
        raise ValueError(msg)
    return value


def exclaim(value: str) -> str:
    """Append an exclamation mark, marking that a rule ran after the format substitution."""
    return f"{value}!"


def reverse_items[ItemT](value: list[ItemT]) -> list[ItemT]:
    """Reverse a list, marking which arrays a `ByType` target reached."""
    return list(reversed(value))


def sorted_keys[ValueT](value: dict[str, ValueT]) -> dict[str, ValueT]:
    """Sort a map by key, marking that a `ByType` target reached the map itself."""
    return dict(sorted(value.items()))


def key_to_map(value: str | dict[str, str]) -> dict[str, str]:
    """Turn a bare key into a one-entry map, marking that a `ByType` target reached the map."""
    return {value: value} if isinstance(value, str) else value


def reject_value(value: str) -> str:
    """Reject every value, marking that a rule reached the node."""
    msg: str = f"rule rejected {value!r}"
    raise ValueError(msg)


def mark_seen[ValueT](value: dict[str, ValueT]) -> dict[str, ValueT | bool]:
    """Add a `seen` key, marking that a `ByType` target reached the map itself."""
    return {**value, "seen": True}


def annotation_is_str(context: MatchContext, /) -> bool:
    """Predicate: match when the resolved annotation is exactly `str`."""
    return context.annotation is str


def prepend_tag(data: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Model-before: prepend a fixed tag to the raw `tags` list before field parsing."""
    tags = data.get("tags")
    return {**data, "tags": ["all", *tags]} if isinstance(tags, list) else data


def drop_zz(data: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Model-before: drop the `zz` key of the input."""
    return {key: value for key, value in data.items() if key != "zz"}


def forbid_empty_tags(model: BaseModel) -> BaseModel:
    """Model-after: reject a built model whose `tags` list is empty."""
    if not getattr(model, "tags"):  # noqa: B009
        msg: str = "tags must not be empty"
        raise ValueError(msg)
    return model


def forbid_empty_city(model: BaseModel) -> BaseModel:
    """Model-after: reject a nested `address` model whose `city` is empty."""
    if not getattr(model, "city"):  # noqa: B009
        msg: str = "city must not be empty"
        raise ValueError(msg)
    return model


def wrap_drop_zz(
    data: dict[str, JsonValue],
    handler: ModelWrapValidatorHandler[BaseModel],
    /,
) -> BaseModel:
    """Model-wrap: drop the `zz` key of the input, then build the model."""
    return handler(drop_zz(data))


def wrap_default_created(
    data: dict[str, JsonValue],
    handler: ModelWrapValidatorHandler[BaseModel],
    /,
) -> BaseModel:
    """Model-wrap: default a missing `created` before construction, then build the model."""
    if not data.get("created"):
        data = {**data, "created": "n/a"}
    return handler(data)


class TestBefore:
    """`Before` -> `BeforeValidator`: coerce raw input before core parsing."""

    def test_csv_string_to_list(self) -> None:
        """A comma-separated string is split into a list before list parsing."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByType(list[str]), Before(csv_to_list)),
            ],
        )

        instance = model(
            tags="a,b,c",
            created="x",
        )

        assert instance.model_dump() == snapshot({"tags": ["a", "b", "c"], "created": "x"})

    def test_list_input_passes_through(self) -> None:
        """A list input is left unchanged (the coercion is idempotent)."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByType(list[str]), Before(csv_to_list)),
            ],
        )

        instance = model(
            tags=["a", "b"],
            created="x",
        )

        assert instance.model_dump() == snapshot({"tags": ["a", "b"], "created": "x"})


class TestAfter:
    """`After` -> `AfterValidator`: normalize / validate the parsed value."""

    def test_normalizes_value(self) -> None:
        """The parsed string is normalized after core parsing."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/properties/created"), After(strip_upper)),
            ],
        )

        instance = model(
            tags=[],
            created="  hi  ",
        )

        assert instance.model_dump() == snapshot({"tags": [], "created": "HI"})

    def test_rejects_invalid_value(self) -> None:
        """An `After` validator that raises surfaces as a `ValidationError`."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByType(list[str]), After(reject_empty)),
            ],
        )

        with pytest.raises(ValidationError) as exc_info:
            model(
                tags=[],
                created="x",
            )

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("tags",),
                    "msg": "Value error, must not be empty",
                    "input": [],
                }
            ]
        )


class TestOverride:
    """`Override` -> `PlainValidator`: replace core parsing entirely."""

    def test_replaces_parsing(self) -> None:
        """`Override` bypasses list parsing and produces the value directly."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByType(list[str]), Override(csv_to_list)),
            ],
        )

        instance = model(
            tags="a,b",
            created="x",
        )

        assert instance.model_dump() == snapshot({"tags": ["a", "b"], "created": "x"})


class TestDump:
    """`Dump` -> `PlainSerializer`: transform the value on serialization."""

    def test_serializes_value(self) -> None:
        """The list is joined into a string on `model_dump`."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByType(list[str]), Dump(",".join)),
            ],
        )

        instance = model(
            tags=["x", "y"],
            created="z",
        )

        assert instance.model_dump() == snapshot({"tags": "x,y", "created": "z"})

    def test_error_in_an_optional_field_raises(self) -> None:
        """A `Dump` rule raising inside an optional property fails the dump, never skipped."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"name": {"type": "string"}},
            },
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/properties/name"), Dump(reject_value)),
            ],
        )

        instance = model(name="secret")

        with pytest.raises(PydanticSerializationError, match="rule rejected 'secret'"):
            instance.model_dump_json()


class TestMatchers:
    """Matcher selection: `ByType`, `ByPath`, `ByFunc`."""

    def test_by_type_no_match_leaves_field_untouched(self) -> None:
        """A `ByType` mismatch does not wrap the field, so raw input fails validation."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByType(list[int]), Before(csv_to_list)),
            ],
        )

        with pytest.raises(ValidationError) as exc_info:
            model(
                tags="a,b,c",
                created="x",
            )

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "list_type",
                    "loc": ("tags",),
                    "msg": "Input should be a valid list",
                    "input": "a,b,c",
                }
            ]
        )

    def test_by_path_matches_pointer(self) -> None:
        """`ByPath` targets a single node by its JSON Pointer."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/properties/created"), After(strip_upper)),
            ],
        )

        instance = model(
            tags=[],
            created="hi",
        )

        assert instance.model_dump() == snapshot({"tags": [], "created": "HI"})

    def test_by_func_predicate(self) -> None:
        """`ByFunc` matches every node whose predicate returns `True`."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByFunc(annotation_is_str), After(strip_upper)),
            ],
        )

        instance = model(
            tags=[],
            created="  hi ",
        )

        assert instance.model_dump() == snapshot({"tags": [], "created": "HI"})


class TestByTypeParameterization:
    """`ByType` compares annotations exactly, except that a bare generic covers every parameter.

    The converter never produces an unparameterized annotation (an array is `list[str]` or
    `list[Any]`, a typed map is `dict[str, T]`), so a bare target that compared by equality would
    match nothing at all.
    """

    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            (list, {"names": ["B", "A"], "counts": [2, 1], "loose": [False, True]}),
            (list[str], {"names": ["B", "A"], "counts": [1, 2], "loose": [True, False]}),
            (list[int], {"names": ["A", "B"], "counts": [2, 1], "loose": [True, False]}),
            (list[Any], {"names": ["A", "B"], "counts": [1, 2], "loose": [False, True]}),
        ],
        ids=["bare", "of-str", "of-int", "of-any"],
    )
    def test_bare_generic_covers_every_parameterization(
        self,
        target: ByTypeTargetType,
        expected: dict[str, Any],
    ) -> None:
        """A bare `list` matches all three arrays; a parameterized target matches only its own."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "names": {"type": "array", "items": {"type": "string"}},
                    "counts": {"type": "array", "items": {"type": "integer"}},
                    "loose": {"type": "array"},
                },
                "required": ["names", "counts", "loose"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(target), After(reverse_items)),
            ],
        )

        instance = model(
            names=["A", "B"],
            counts=[1, 2],
            loose=[True, False],
        )

        assert instance.model_dump() == expected

    def test_bare_dict_matches_a_typed_map(self) -> None:
        """The same holds for a map: the converter emits `dict[str, T]`, never a bare `dict`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "meta": {"type": "object", "additionalProperties": {"type": "string"}}
                },
                "required": ["meta"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(dict), After(sorted_keys)),
            ],
        )

        instance = model(meta={"b": "2", "a": "1"})
        assert instance.model_dump() == snapshot({"meta": {"a": "1", "b": "2"}})

    @pytest.mark.parametrize(
        ("patterns", "target", "expected"),
        [
            pytest.param({"^p_": {}}, dict, ["a", "b", "p_c"], id="bare-dict"),
            pytest.param({"^p_": {}}, dict[str, Any], ["a", "b", "p_c"], id="dict-any"),
            pytest.param({"^p_": {}}, dict[str, str], ["b", "a", "p_c"], id="dict-value-type"),
            pytest.param({}, dict[str, str], ["a", "b", "p_c"], id="empty-patterns"),
        ],
    )
    def test_map_beside_pattern_properties_holds_any(
        self,
        *,
        patterns: dict[str, Any],
        target: type,
        expected: list[str],
    ) -> None:
        """Beside a nonempty `patternProperties` the map is `dict[str, Any]`, not `dict[str, T]`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "meta": {
                        "type": "object",
                        "patternProperties": patterns,
                        "additionalProperties": {"type": "string"},
                    }
                },
                "required": ["meta"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(target), After(sorted_keys)),
            ],
        )

        instance = model(meta={"b": "2", "a": "1", "p_c": "3"})
        assert list(instance.model_dump()["meta"]) == expected

    @pytest.mark.parametrize(
        "keyword",
        [
            pytest.param({"required": ["k"]}, id="required"),
            pytest.param({"dependentRequired": {"k": ["k"]}}, id="dependent-required"),
            pytest.param({"propertyNames": {"maxLength": 1}}, id="property-names"),
        ],
    )
    def test_bare_dict_matches_a_checked_map(self, keyword: dict[str, Any]) -> None:
        """An object keyword checked on the map leaves it matchable as a `dict`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"meta": {"type": "object", **keyword}},
                "required": ["meta"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(dict), Before(key_to_map)),
            ],
        )

        instance = model(meta="k")
        assert instance.model_dump() == snapshot({"meta": {"k": "k"}})

    @pytest.mark.parametrize(
        ("target", "meta_schema"),
        [
            pytest.param(dict, {"type": "object", "required": ["a"]}, id="typed"),
            pytest.param(Any, {"required": ["a"]}, id="untyped"),
        ],
    )
    def test_object_keywords_keep_the_host_matchable(
        self,
        *,
        target: ByTypeTargetType,
        meta_schema: "SchemaRaw",
    ) -> None:
        """Object keywords validated beside the host leave it matchable, and still validate."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"meta": meta_schema},
                "required": ["meta"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(target), After(mark_seen)),
            ],
        )

        instance = model(meta={"a": 1})
        assert instance.model_dump() == snapshot({"meta": {"a": 1, "seen": True}})

        with pytest.raises(ValidationError, match="must have the properties `a`"):
            model(meta={"b": 2})

    @pytest.mark.parametrize(
        ("target", "node", "value", "rejected"),
        [
            pytest.param(str, {"type": "string", "not": {"const": "x"}}, "a", "x", id="not"),
            pytest.param(
                str,
                {"type": "string", "if": {"const": "x"}, "then": {"minLength": 2}},
                "a",
                "x",
                id="if",
            ),
            pytest.param(
                list,
                {"type": "array", "uniqueItems": True},
                [1],
                [1, 1],
                id="unique-items",
            ),
            pytest.param(
                dict,
                {"type": "object", "minProperties": 1},
                {"a": 1},
                {},
                id="min-properties",
            ),
            pytest.param(
                dict,
                {"type": "object", "maxProperties": 1},
                {"a": 1},
                {"a": 1, "b": 2},
                id="max-properties",
            ),
            pytest.param(
                str | int,
                {"type": ["string", "integer"], "anyOf": [{"type": "string"}, {"type": "integer"}]},
                "a",
                None,
                id="type-beside-any-of",
            ),
            pytest.param(
                formats.Email,
                {"type": "string", "format": "email", "not": {"const": "a@b.co"}},
                "c@d.co",
                "a@b.co",
                id="format-beside-not",
            ),
        ],
    )
    def test_keyword_checks_keep_the_host_matchable(
        self,
        *,
        target: ByTypeTargetType,
        node: "SchemaRaw",
        value: FieldValueType,
        rejected: FieldValueType,
    ) -> None:
        """A keyword the converter checks beside the type leaves the node matchable by that type."""
        matched: list[FieldValueType] = []

        def mark(field_value: FieldValueType) -> FieldValueType:
            matched.append(field_value)
            return field_value

        schema = Schema.model_validate(
            {"type": "object", "properties": {"p": node}, "required": ["p"]}
        )

        model = to_model(
            schema,
            formats={"email": formats.Email},
            rules=[
                Rule(ByType(target), After(mark)),
            ],
        )

        model(p=value)
        assert matched == [value]

        with pytest.raises(ValidationError):
            model(p=rejected)

    def test_deferred_all_of_base_is_its_bare_reference(self) -> None:
        """A rule sees a self-referencing `allOf` base as the reference, without its added check."""
        seen: list[str] = []

        def collect(context: MatchContext) -> bool:
            if context.path == "/$defs/N/properties/next":
                seen.append(repr(context.annotation))
            return False

        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"head": {"$ref": "#/$defs/N"}},
                "$defs": {
                    "N": {
                        "type": "object",
                        "properties": {
                            "next": {"allOf": [{"$ref": "#/$defs/N"}, {"minProperties": 1}]},
                        },
                    }
                },
            }
        )

        to_model(
            schema,
            rules=[
                Rule(ByFunc(collect), After(strip_upper)),
            ],
        )

        assert seen == snapshot(["ForwardRef('defsN')"])

    def test_bare_type_misses_a_format_node_beside_not(self) -> None:
        """`ByType(str)` still skips a format-substituted node when a `not` sits beside it."""
        matched: list[FieldValueType] = []

        def mark(field_value: FieldValueType) -> FieldValueType:
            matched.append(field_value)
            return field_value

        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "p": {"type": "string", "format": "email", "not": {"const": "a@b.co"}}
                },
                "required": ["p"],
            }
        )

        model = to_model(
            schema,
            formats={"email": formats.Email},
            rules=[
                Rule(ByType(str), After(mark)),
            ],
        )

        model(p="c@d.co")
        assert matched == []

    @pytest.mark.parametrize(
        ("node", "value", "expected"),
        [
            pytest.param({"anyOf": [{"type": "string"}]}, "a", "a!", id="any-of"),
            pytest.param({"oneOf": [{"type": "string"}]}, "a", "a!", id="one-of"),
            pytest.param(
                {"anyOf": [{"anyOf": [{"type": "string"}]}]},
                "a",
                "a!",
                id="nested-any-of",
            ),
            pytest.param(
                {"anyOf": [{"type": "string", "format": "email"}]},
                "a@b.co",
                "a@b.co",
                id="format-branch",
            ),
        ],
    )
    def test_one_branch_composition_matches_once(
        self,
        *,
        node: "SchemaRaw",
        value: str,
        expected: str,
    ) -> None:
        """A composition of one branch keeps what the branch's rule or format added."""
        schema = Schema.model_validate(
            {"type": "object", "properties": {"p": node}, "required": ["p"]}
        )

        model = to_model(
            schema,
            formats={"email": formats.Email},
            rules=[
                Rule(ByType(str), After(lambda field_value: f"{field_value}!")),
            ],
        )

        assert model(p=value).model_dump() == {"p": expected}


class TestByTypeFormatTypes:
    """The type passed to `formats` is also the type that targets the nodes it substituted."""

    @pytest.mark.parametrize(
        ("format_name", "format_type", "value"),
        _FORMAT_CASES,
        ids=[format_name for format_name, _, _ in _FORMAT_CASES],
    )
    def test_format_type_targets_its_own_nodes(
        self,
        format_name: str,
        format_type: ByTypeTargetType,
        value: str,
    ) -> None:
        """`ByType(<format type>)` reaches the field that same type was substituted into."""
        matched: list[FieldValueType] = []

        def mark(field_value: FieldValueType) -> FieldValueType:
            matched.append(field_value)
            return field_value

        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"value": {"type": "string", "format": format_name}},
                "required": ["value"],
            }
        )

        model = to_model(
            schema,
            formats={format_name: format_type},
            rules=[
                Rule(ByType(format_type), After(mark)),
            ],
        )

        model(value=value)
        assert len(matched) == 1

    def test_format_type_ending_in_a_constraint(self) -> None:
        """A `formats` type whose last metadata is a constraint is matched whole."""
        matched: list[str] = []
        short = Annotated[str, annotated_types.MaxLen(3)]

        def mark(name: str, /) -> After:
            def _mark(field_value: FieldValueType) -> FieldValueType:
                matched.append(name)
                return field_value

            return After(_mark)

        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"p": {"type": "string", "format": "short"}},
                "required": ["p"],
            }
        )

        model = to_model(
            schema,
            formats={"short": short},
            rules=[
                Rule(ByType(short), mark("short")),
                Rule(ByType(str), mark("str")),
            ],
        )

        model(p="ab")
        assert matched == ["short"]

    @pytest.mark.parametrize(
        "node",
        [
            {"type": "string", "format": "not-x"},
            {"anyOf": [{"type": "string", "format": "not-x"}]},
        ],
    )
    @pytest.mark.parametrize(
        "aliased",
        [
            pytest.param(False, id="annotated"),
            pytest.param(True, id="type-alias"),
        ],
    )
    def test_format_type_ending_in_a_package_check(
        self,
        node: "SchemaRaw",
        *,
        aliased: bool,
    ) -> None:
        """A `formats` type ending in one of the package's own checks is matched whole."""
        matched: list[str] = []
        not_x = Annotated[str, Not(branch=Literal["x"])]
        type NotX = not_x

        def mark(name: str, /) -> After:
            def _mark(field_value: FieldValueType) -> FieldValueType:
                matched.append(name)
                return field_value

            return After(_mark)

        schema = Schema.model_validate(
            {"type": "object", "properties": {"p": node}, "required": ["p"]}
        )

        model = to_model(
            schema,
            formats={"not-x": NotX if aliased else not_x},
            rules=[
                Rule(ByType(str), mark("str")),
                Rule(ByType(not_x), mark("not-x")),
            ],
        )

        model(p="ab")
        assert matched == ["not-x"]

    def test_format_added_after_the_converter_is_matched_whole(self) -> None:
        """A `formats` entry added after the converter is built keeps its own checks too."""
        matched: list[str] = []
        not_x = Annotated[str, Not(branch=Literal["x"])]

        def mark(name: str, /) -> After:
            def _mark(field_value: FieldValueType) -> FieldValueType:
                matched.append(name)
                return field_value

            return After(_mark)

        # `formats or {}` would swap an empty dict for a new one, so the entry added below would
        #  not reach the converter.
        entries: dict[str, Any] = {"unused": str}
        converter = SchemaConverter(
            formats=entries,
            rules=[
                Rule(ByType(str), mark("str")),
                Rule(ByType(not_x), mark("not-x")),
            ],
        )

        entries["not-x"] = not_x

        model = converter.convert_schema(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {"p": {"type": "string", "format": "not-x"}},
                    "required": ["p"],
                }
            )
        )

        model(p="ab")
        assert matched == ["not-x"]

    @pytest.mark.parametrize(
        "format_type",
        [
            pytest.param(Annotated[str, annotated_types.MaxLen(3)], id="constraint"),
            pytest.param(Annotated[str, Not(branch=Literal["x"])], id="package-check"),
        ],
    )
    @pytest.mark.parametrize(
        "node",
        [
            {"type": "string", "format": "short"},
            {"anyOf": [{"type": "string", "format": "short"}]},
            {"anyOf": [{"type": "string", "format": "short"}], "not": {"const": "zz"}},
        ],
    )
    def test_bare_type_misses_a_format_type_ending_in_metadata(
        self,
        node: "SchemaRaw",
        format_type: ByTypeTargetType,
    ) -> None:
        """`ByType(str)` skips a `formats` type ending in metadata of its own, wrapped or not."""
        matched: list[FieldValueType] = []

        def mark(field_value: FieldValueType) -> FieldValueType:
            matched.append(field_value)
            return field_value

        schema = Schema.model_validate(
            {"type": "object", "properties": {"p": node}, "required": ["p"]}
        )

        model = to_model(
            schema,
            formats={"short": format_type},
            rules=[
                Rule(ByType(str), After(mark)),
            ],
        )

        model(p="ab")
        assert matched == []

    @pytest.mark.parametrize(
        "node",
        [
            {"type": "array", "format": "unique"},
            {"anyOf": [{"type": "array", "format": "unique"}]},
        ],
    )
    def test_bare_type_misses_a_reused_format_annotation(self, node: "SchemaRaw") -> None:
        """A `formats` entry reusing a converted annotation keeps its `uniqueItems` check.

        An unformatted `uniqueItems` sibling still matches the rule.
        """
        first = to_model(
            Schema.model_validate(
                {
                    "type": "object",
                    "properties": {"p": {"type": "array", "uniqueItems": True}},
                    "required": ["p"],
                }
            )
        )

        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"p": node, "u": {"type": "array", "uniqueItems": True}},
                "required": ["p", "u"],
            }
        )

        model = to_model(
            schema,
            formats={"unique": first.model_fields["p"].rebuild_annotation()},
            rules=[
                Rule(ByType(list), After(lambda value: value[::-1])),
            ],
        )

        instance = model(
            p=[1, 2],
            u=[1, 2],
        )

        assert instance.model_dump() == {"p": [1, 2], "u": [2, 1]}

        with pytest.raises(ValidationError, match="must be unique"):
            model(
                p=[1, 1],
                u=[1, 2],
            )

    def test_check_from_a_rule_action_stays_on_the_type(self) -> None:
        """A check a rule action added stays part of the type a parent `ByType` sees."""
        not_x = Not(branch=Literal["x"])
        matched: list[FieldValueType] = []

        def mark(field_value: FieldValueType) -> FieldValueType:
            matched.append(field_value)
            return field_value

        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"p": {"anyOf": [{"type": "string"}]}},
                "required": ["p"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/properties/p/anyOf/0"), _AddCheck(not_x)),
                Rule(ByType(Annotated[str, not_x]), After(mark)),
            ],
        )

        model(p="ab")
        assert matched == ["ab"]

    def test_every_exported_format_type_is_covered(self) -> None:
        """The case table above spans the whole `formats` export list.

        Without this guard a newly exported format type would be absent from the table rather
        than failing it, and would silently keep the alias bug it was added with.
        """
        covered = {format_type for _, format_type, _ in _FORMAT_CASES}
        exported = {getattr(formats, name) for name in formats.__all__}

        assert covered == exported

    @pytest.mark.parametrize(
        ("target", "expected"),
        [
            (Tags, ["b", "a"]),
            (Timestamps, ["b", "a"]),
        ],
        ids=["alias", "alias-of-alias"],
    )
    def test_user_alias_resolves_to_what_it_names(
        self,
        target: ByTypeTargetType,
        expected: list[str],
    ) -> None:
        """A PEP 695 alias targets whatever it names, however many aliases deep."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                "required": ["tags"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(target), After(reverse_items)),
            ],
        )

        assert model(tags=["a", "b"]).model_dump() == {"tags": expected}


class TestByPathPointers:
    """`ByPath` addresses nodes by their true JSON Pointer.

    The pointer is built from one token per level, so a union branch index is its own token, a
    definition sits under `$defs`, and a property name keeps whatever characters it has (escaped
    per RFC 6901).
    """

    def test_root_value_is_the_root_pointer(self) -> None:
        """A root scalar has no tokens above it, so its pointer is `/`."""
        schema = Schema.model_validate({"type": "string"})
        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/"), After(strip_upper)),
            ],
        )

        assert model(" ab ").model_dump() == snapshot("AB")  # type: ignore[call-arg]

    def test_object_root_has_no_annotation_at_the_root_pointer(self) -> None:
        """An object root becomes the model class, so `/` has no annotation to wrap.

        Rules attach where a node turns into an annotation: a field, a validated branch, or an
        inline child. A `RootModel` value is a field (`FieldKind.ROOT`), but an object root is
        not: its properties are the fields. Target those instead.
        """
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/"), After(strip_upper)),
            ],
        )

        assert model(name=" ab ").model_dump() == snapshot({"name": " ab "})

    def test_union_branch_index_is_its_own_token(self) -> None:
        """A branch is `anyOf/0`, not `anyOf[0]`: only the string branch is normalized."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"value": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
                "required": ["value"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/properties/value/anyOf/0"), After(strip_upper)),
            ],
        )

        assert model(value=" ab ").model_dump() == snapshot({"value": "AB"})
        assert model(value=7).model_dump() == snapshot({"value": 7})

    def test_definition_node_does_not_claim_the_root_pointer(self) -> None:
        """A def's nodes live under `$defs/<name>`, so they never collide with root properties."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "$defs": {
                    "User": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    }
                },
                "properties": {"user": {"$ref": "#/$defs/User"}, "name": {"type": "string"}},
                "required": ["user", "name"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/$defs/User/properties/name"), After(strip_upper)),
            ],
        )

        instance = model(
            user={"name": " nested "},
            name=" root ",
        )
        # Only the def's `name` is normalized; the same-named root property is untouched.
        assert instance.model_dump() == snapshot({"user": {"name": "NESTED"}, "name": " root "})

    @pytest.mark.parametrize(
        ("property_name", "pointer"),
        [
            ("a.b", "/properties/a.b"),
            ("a/b", "/properties/a~1b"),
            ("a~b", "/properties/a~0b"),
        ],
        ids=["dotted", "slash-escaped", "tilde-escaped"],
    )
    def test_special_characters_in_property_name(
        self,
        property_name: str,
        pointer: str,
    ) -> None:
        """A dot stays part of the name; `/` and `~` are escaped as `~1` / `~0`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {property_name: {"type": "string"}},
                "required": [property_name],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath(pointer), After(strip_upper)),
            ],
        )

        instance = model(**{property_name: " ab "})
        assert instance.model_dump() == {property_name: "AB"}


class TestByPathPointerForm:
    """`ByPath` takes one pointer spelling: the one `MatchContext.path` reports."""

    @pytest.mark.parametrize(
        ("pointer", "suggestion"),
        [
            ("#/properties/code", "/properties/code"),
            ("#/$defs/User/properties/name", "/$defs/User/properties/name"),
            ("properties/code", "/properties/code"),
            ("", "/"),
        ],
        ids=["fragment", "ref-fragment", "bare", "empty"],
    )
    def test_rejects_other_spellings(
        self,
        pointer: str,
        suggestion: str,
    ) -> None:
        """A pointer that does not start with `/` raises, naming the one to use instead."""
        with pytest.raises(ValueError, match="takes a JSON Pointer starting with") as error_info:
            ByPath(pointer)

        assert repr(suggestion) in str(error_info.value)

    def test_reported_paths_are_accepted_verbatim(self) -> None:
        """Every path a matcher observes is a valid `ByPath` pointer, with no rewriting."""
        seen: list[str] = []

        def collect(context: MatchContext) -> bool:
            seen.append(context.path)
            return False

        schema = Schema.model_validate(
            {
                "type": "object",
                "$defs": {
                    "User": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    }
                },
                "properties": {
                    "user": {"$ref": "#/$defs/User"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["user", "tags"],
            }
        )

        to_model(
            schema,
            rules=[
                Rule(ByFunc(collect), After(strip_upper)),
            ],
        )

        assert seen == snapshot(
            [
                "/$defs/User/properties/name",
                "/properties/user",
                "/properties/tags/items",
                "/properties/tags",
            ]
        )

        assert [ByPath(path).pointer for path in seen] == seen


class TestModelCache:
    """Generated models are cached, and rules make that cache path-aware."""

    @pytest.mark.parametrize(
        ("pointer", "expected"),
        [
            (
                "/properties/first/properties/code",
                {"first": {"code": "A"}, "second": {"code": " b "}},
            ),
            (
                "/properties/second/properties/code",
                {"first": {"code": " a "}, "second": {"code": "B"}},
            ),
        ],
        ids=["first", "second"],
    )
    def test_equal_inline_objects_convert_per_path(
        self,
        pointer: str,
        expected: dict[str, Any],
    ) -> None:
        """Two structurally equal inline objects each get their own class, so `ByPath` hits one."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "first": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                        "required": ["code"],
                    },
                    "second": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                        "required": ["code"],
                    },
                },
                "required": ["first", "second"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath(pointer), After(strip_upper)),
            ],
        )

        instance = model(
            first={"code": " a "},
            second={"code": " b "},
        )

        assert instance.model_dump() == expected

    def test_equal_inline_objects_share_a_class_without_rules(self) -> None:
        """Without rules the pointer is irrelevant, so the cache still collapses equal schemas."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "first": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                        "required": ["code"],
                    },
                    "second": {
                        "type": "object",
                        "properties": {"code": {"type": "string"}},
                        "required": ["code"],
                    },
                },
                "required": ["first", "second"],
            }
        )

        model = to_model(schema)

        first = model.model_fields["first"].annotation
        assert first is model.model_fields["second"].annotation

    def test_shared_definition_stays_one_class(self) -> None:
        """A def converts once under its own pointer, however many `$ref`s reach it."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "$defs": {
                    "User": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    }
                },
                "properties": {
                    "author": {"$ref": "#/$defs/User"},
                    "reviewer": {"$ref": "#/$defs/User"},
                },
                "required": ["author", "reviewer"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/$defs/User/properties/name"), After(strip_upper)),
            ],
        )

        author = model.model_fields["author"].annotation
        assert author is model.model_fields["reviewer"].annotation

        instance = model(
            author={"name": " a "},
            reviewer={"name": " b "},
        )

        assert instance.model_dump() == snapshot(
            {"author": {"name": "A"}, "reviewer": {"name": "B"}}
        )

    def test_definition_alias_reuses_the_target_class(self) -> None:
        """An alias is another name for the target, so a rule on the target covers it too."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "$defs": {
                    "User": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    },
                    "Author": {"$ref": "#/$defs/User"},
                },
                "properties": {
                    "user": {"$ref": "#/$defs/User"},
                    "author": {"$ref": "#/$defs/Author"},
                },
                "required": ["user", "author"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/$defs/User/properties/name"), After(strip_upper)),
            ],
        )

        user = model.model_fields["user"].annotation
        assert user is model.model_fields["author"].annotation

        instance = model(
            user={"name": " a "},
            author={"name": " b "},
        )

        assert instance.model_dump() == snapshot({"user": {"name": "A"}, "author": {"name": "B"}})

    def test_alias_name_is_not_an_addressable_pointer(self) -> None:
        """An alias has no pointer of its own: only the name declaring the schema addresses it.

        The flip side of the test above. `Author` resolves to `User`'s schema, so the converter
        walks it once under `/$defs/User` and never emits `/$defs/Author`. Aiming a rule at the
        alias name is therefore a no-op, asserted here so the choice of pointer cannot change
        unnoticed.
        """
        schema = Schema.model_validate(
            {
                "type": "object",
                "$defs": {
                    "User": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                        "required": ["name"],
                    },
                    "Author": {"$ref": "#/$defs/User"},
                },
                "properties": {
                    "user": {"$ref": "#/$defs/User"},
                    "author": {"$ref": "#/$defs/Author"},
                },
                "required": ["user", "author"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/$defs/Author/properties/name"), After(strip_upper)),
            ],
        )

        instance = model(
            user={"name": " a "},
            author={"name": " b "},
        )

        assert instance.model_dump() == snapshot(
            {"user": {"name": " a "}, "author": {"name": " b "}}
        )


class TestChildNodes:
    """Rules reach inline child schemas that never become a field of their own."""

    def test_array_items(self) -> None:
        """A rule matching the element type applies to every item of an inline `items`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                "required": ["tags"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(str), After(strip_upper)),
            ],
        )

        assert model(tags=[" a ", "b"]).model_dump() == snapshot({"tags": ["A", "B"]})

    def test_map_values(self) -> None:
        """A rule matching the value type applies to every value of a typed map."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "meta": {"type": "object", "additionalProperties": {"type": "string"}}
                },
                "required": ["meta"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(str), After(strip_upper)),
            ],
        )

        assert model(meta={"k": " v "}).model_dump() == snapshot({"meta": {"k": "V"}})

    @pytest.mark.parametrize(
        ("raw_schema", "pointer", "payload", "expected"),
        [
            (
                {
                    "type": "object",
                    "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                    "required": ["tags"],
                },
                "/properties/tags/items",
                {"tags": [" a "]},
                {"tags": ["A"]},
            ),
            (
                {
                    "type": "object",
                    "properties": {
                        "meta": {"type": "object", "additionalProperties": {"type": "string"}}
                    },
                    "required": ["meta"],
                },
                "/properties/meta/additionalProperties",
                {"meta": {"k": " v "}},
                {"meta": {"k": "V"}},
            ),
        ],
        ids=["items", "additionalProperties"],
    )
    def test_child_is_addressable_by_path(
        self,
        raw_schema: "SchemaRaw",
        pointer: str,
        payload: dict[str, Any],
        expected: dict[str, Any],
    ) -> None:
        """A child node carries its own pointer, so `ByPath` can target it directly."""
        schema = Schema.model_validate(raw_schema)
        model = to_model(
            schema,
            rules=[
                Rule(ByPath(pointer), After(strip_upper)),
            ],
        )

        assert model(**payload).model_dump() == expected

    @pytest.mark.parametrize(
        "additional_properties",
        [
            pytest.param(
                {},
                id="no-additional-properties",
            ),
            pytest.param(
                {"additionalProperties": {"type": "string"}},
                id="additional-properties-schema",
            ),
        ],
    )
    def test_pattern_properties_keep_their_path(
        self,
        additional_properties: dict[str, Any],
    ) -> None:
        """A map's `patternProperties` subschema keeps its pointer beside `additionalProperties`."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "meta": {
                        "type": "object",
                        "patternProperties": {"^x": {"type": "string"}},
                        **additional_properties,
                    }
                },
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/properties/meta/patternProperties/^x"), After(reject_value)),
            ],
        )

        with pytest.raises(ValidationError, match="patternProperties"):
            model(meta={"xa": "s"})

    def test_format_substitution_runs_before_rules(self) -> None:
        """A formatted child is matched on the substituted annotation, and rules wrap it after."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "tags": {"type": "array", "items": {"type": "string", "format": "custom"}}
                },
                "required": ["tags"],
            }
        )

        formats: dict[str, Any] = {"custom": Annotated[str, AfterValidator(str.upper)]}

        # `ByType(str)` sees the substituted `Annotated[...]`, so it no longer matches; only the
        #  format runs. Same rule as for a formatted field.
        by_type = to_model(
            schema,
            formats=formats,
            rules=[
                Rule(ByType(str), After(exclaim)),
            ],
        )

        assert by_type(tags=["ab"]).model_dump() == snapshot({"tags": ["AB"]})

        # `ByPath` is annotation-independent, so it still matches and layers on top of the format.
        by_path = to_model(
            schema,
            formats=formats,
            rules=[
                Rule(ByPath("/properties/tags/items"), After(exclaim)),
            ],
        )

        assert by_path(tags=["ab"]).model_dump() == snapshot({"tags": ["AB!"]})

    def test_dump_on_items(self) -> None:
        """`Dump` on the element type serializes each item."""
        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
                "required": ["tags"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByType(str), Dump(str.upper)),
            ],
        )

        assert model(tags=["a", "b"]).model_dump() == snapshot({"tags": ["A", "B"]})


class TestRoundTrip:
    """Two rules sharing a matcher express a load-and-dump round-trip."""

    def test_before_and_dump(self) -> None:
        """`Before` coerces on input and `Dump` serializes on output for one type."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByType(list[str]), Before(csv_to_list)),
                Rule(ByType(list[str]), Dump(",".join)),
            ],
        )

        instance = model(
            tags="x,y",
            created="z",
        )
        # `Before` coerced the CSV string into a list internally; `Dump` re-joins it on output.
        #  `getattr` sidesteps the dynamic model's untyped attribute access.
        assert getattr(instance, "tags") == snapshot(["x", "y"])  # noqa: B009
        assert instance.model_dump() == snapshot({"tags": "x,y", "created": "z"})


class TestNoRules:
    """Absence of rules is a no-op."""

    def test_empty_rules_unchanged(self) -> None:
        """Passing no rules leaves conversion unchanged."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(schema)

        instance = model(
            tags=["a"],
            created="c",
        )

        assert instance.model_dump() == snapshot({"tags": ["a"], "created": "c"})


class TestRuleObjects:
    """Rules are frozen data: they compare, hash, and `repr` predictably."""

    def test_equal_rules_compare_equal(self) -> None:
        """Two rules built from the same parts are equal and hash equal."""
        first = Rule(ByType(list[str]), Before(csv_to_list))
        second = Rule(ByType(list[str]), Before(csv_to_list))

        assert first == second
        assert hash(first) == hash(second)

    def test_repr_is_data(self) -> None:
        """A rule's `repr` shows its matcher and action as data (function address elided)."""
        rule = Rule(ByPath("/properties/created"), After(strip_upper))
        # A function's `repr` carries its non-deterministic memory address, so match only
        #  the stable prefix (`repr(rule) == "..."` would flap across runs).
        assert repr(rule).startswith(
            "Rule(matcher=ByPath(pointer='/properties/created'), action=After(func=<function "
        )

    def test_rejects_an_action_outside_both_families(self) -> None:
        """A direct `Action` subclass would never fire, so building the rule fails instead."""

        class BareAction(Action):
            """An action that is neither an annotation action nor a model action."""

        with pytest.raises(TypeError, match="must be an `AnnotationAction` or a `ModelAction`"):
            Rule(ByPath("/"), BareAction())


class TestModelBefore:
    """`ModelBefore` -> `model_validator(mode="before")`: transform the raw mapping."""

    def test_transforms_root_mapping(self) -> None:
        """The raw mapping is transformed before field parsing on the root model."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(schema, rules=[Rule(ByPath("/"), ModelBefore(prepend_tag))])

        instance = model(
            tags=["a"],
            created="x",
        )

        assert instance.model_dump() == snapshot({"tags": ["all", "a"], "created": "x"})

    @pytest.mark.parametrize(
        "keyword",
        [
            pytest.param({"propertyNames": {"maxLength": 1}}, id="property-names"),
            pytest.param(
                {"patternProperties": {"^z": {"type": "integer"}}},
                id="pattern-properties",
            ),
            pytest.param(
                {"dependentSchemas": {"zz": {"type": "object", "required": ["q"]}}},
                id="dependent-schemas",
            ),
            pytest.param({"maxProperties": 1}, id="max-properties"),
            pytest.param({"not": {"type": "object", "required": ["zz"]}}, id="not"),
            pytest.param(
                {
                    "if": {"type": "object", "required": ["zz"]},
                    "then": {"type": "object", "required": ["q"]},
                },
                id="if-then",
            ),
        ],
    )
    @pytest.mark.parametrize("shape", ["root", "root-all-of", "nested"])
    @pytest.mark.parametrize(
        "action",
        [
            pytest.param(ModelBefore(drop_zz), id="before"),
            pytest.param(ModelWrap(wrap_drop_zz), id="wrap"),
        ],
    )
    def test_object_keywords_check_the_output(
        self,
        *,
        keyword: "SchemaRaw",
        shape: str,
        action: ModelBefore | ModelWrap,
    ) -> None:
        """Every object keyword checks the mapping a model action returns, not the raw input."""
        node: SchemaRaw = {"type": "object", "properties": {"a": {}}, **keyword}
        shapes: dict[str, tuple[str, SchemaRaw, dict[str, JsonValue]]] = {
            "root": ("/", node, {"a": 1, "zz": "s"}),
            "root-all-of": (
                "/",
                {
                    "type": "object",
                    "allOf": [{"type": "object", "properties": {"a": {}}}],
                    **keyword,
                },
                {"a": 1, "zz": "s"},
            ),
            "nested": (
                "/properties/inner",
                {"type": "object", "properties": {"inner": node}, "required": ["inner"]},
                {"inner": {"a": 1, "zz": "s"}},
            ),
        }

        pointer, raw, data = shapes[shape]
        schema = Schema.model_validate(raw)

        with pytest.raises(ValidationError):
            to_model(schema).model_validate(data)

        model = to_model(schema, rules=[Rule(ByPath(pointer), action)])
        model.model_validate(data)

    def test_untyped_object_checks_not_on_the_raw_input(self) -> None:
        """An untyped object checks `not` once, on the raw input, not on the action's output."""

        def add_zz(data: dict[str, JsonValue]) -> dict[str, JsonValue]:
            return {**data, "zz": 1}

        schema = Schema.model_validate(
            {
                "type": "object",
                "properties": {
                    "o": {
                        "properties": {"a": {"type": "integer"}},
                        "not": {"type": "object", "required": ["zz"]},
                    },
                },
                "required": ["o"],
            },
        )

        model = to_model(schema, rules=[Rule(ByPath("/properties/o"), ModelBefore(add_zz))])

        assert model.model_validate({"o": {"a": 1}}).model_dump() == snapshot({"o": {"a": 1}})


class TestModelAfter:
    """`ModelAfter` -> `model_validator(mode="after")`: validate the built model."""

    def test_keeps_the_description(self) -> None:
        """The model a model action subclasses keeps the schema's `description`."""
        schema = Schema.model_validate({**_TAGS_SCHEMA, "description": "Tagged."})
        model = to_model(schema, rules=[Rule(ByPath("/"), ModelAfter(forbid_empty_tags))])

        assert model.model_json_schema()["description"] == "Tagged."

    def test_validates_root_model(self) -> None:
        """A root model action reaches the root model, which no annotation rule can wrap."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(schema, rules=[Rule(ByPath("/"), ModelAfter(forbid_empty_tags))])

        with pytest.raises(ValidationError) as exc_info:
            model(
                tags=[],
                created="x",
            )

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": (),
                    "msg": "Value error, tags must not be empty",
                    "input": {"tags": [], "created": "x"},
                }
            ]
        )

    def test_validates_nested_model(self) -> None:
        """A nested object node is matched by its pointer and validated as a whole model."""
        schema = Schema.model_validate(_USER_SCHEMA)
        model = to_model(
            schema,
            rules=[Rule(ByPath("/properties/address"), ModelAfter(forbid_empty_city))],
        )

        with pytest.raises(ValidationError) as exc_info:
            model(
                name="x",
                address={"city": "", "zip": "1"},
            )

        assert dump_errors(exc_info.value) == snapshot(
            [
                {
                    "type": "value_error",
                    "loc": ("address",),
                    "msg": "Value error, city must not be empty",
                    "input": {"city": "", "zip": "1"},
                }
            ]
        )

    @pytest.mark.parametrize(
        "schema_raw",
        [
            pytest.param(
                {"type": "object", "additionalProperties": {"type": "integer"}},
                id="map-root",
            ),
            pytest.param(
                {"type": "object", "allOf": [{"type": "object", "properties": {"x": {}}}]},
                id="single-all-of-root",
            ),
            pytest.param(
                {
                    "type": "object",
                    "allOf": [
                        {"type": "object", "properties": {"x": {}}},
                        {"type": "object", "properties": {"y": {}}},
                    ],
                },
                id="combined-all-of-root",
            ),
            pytest.param(
                {"allOf": [{"type": "object", "properties": {"x": {}}}]},
                id="untyped-all-of-root",
            ),
            pytest.param(
                {"allOf": [{"type": "object", "additionalProperties": {"type": "integer"}}]},
                id="untyped-all-of-map-root",
            ),
        ],
    )
    def test_validates_every_object_root_shape(self, schema_raw: "SchemaRaw") -> None:
        """An object root built as a map `RootModel` or an `allOf` model is reached too."""
        fired: list[str] = []

        def record[ModelT](model: ModelT) -> ModelT:
            fired.append(type(model).__name__)
            return model

        schema = Schema.model_validate(schema_raw)
        model = to_model(schema, rules=[Rule(ByPath("/"), ModelAfter(record))])
        model.model_validate({"x": 1})

        assert fired == [model.__name__]

    def test_validates_an_inline_all_of_branch_beside_a_ref(self) -> None:
        """An inline `allOf` branch built into one model with its `$ref` bases keeps its rule."""
        fired: list[str] = []

        def record[ModelT](model: ModelT) -> ModelT:
            fired.append("branch")
            return model

        schema = Schema.model_validate(
            {
                "$defs": {"Base": {"type": "object", "properties": {"a": {"type": "integer"}}}},
                "type": "object",
                "allOf": [
                    {"$ref": "#/$defs/Base"},
                    {"type": "object", "properties": {"b": {"type": "integer"}}},
                ],
            },
        )

        model = to_model(schema, rules=[Rule(ByPath("/allOf/1"), ModelAfter(record))])
        model.model_validate({"a": 1, "b": 2})

        assert fired == ["branch"]

    def test_runs_every_matching_rule_in_order(self) -> None:
        """Two model rules on one model both run in rule order; neither replaces the other."""
        fired: list[str] = []

        def first[ModelT](model: ModelT) -> ModelT:
            fired.append("first")
            return model

        def second[ModelT](model: ModelT) -> ModelT:
            fired.append("second")
            return model

        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(
            schema,
            rules=[
                Rule(ByPath("/"), ModelAfter(first)),
                Rule(ByPath("/"), ModelAfter(second)),
            ],
        )

        model(
            tags=["a"],
            created="x",
        )

        assert fired == snapshot(["first", "second"])

    def test_runs_once_on_a_model_deriving_from_a_matched_base(self) -> None:
        """A rule matching an `allOf` base, its branch and the root runs once per instance."""
        fired: list[str] = []

        def record[ModelT](model: ModelT) -> ModelT:
            fired.append("rule")
            return model

        schema = Schema.model_validate(
            {
                "type": "object",
                "allOf": [
                    {"$ref": "#/$defs/Base"},
                    {"type": "object", "properties": {"c": {"type": "integer"}}},
                ],
                "$defs": {"Base": {"type": "object", "properties": {"a": {"type": "integer"}}}},
            },
        )

        model = to_model(
            schema,
            rules=[Rule(ByFunc(lambda context: context.is_model), ModelAfter(record))],
        )

        model.model_validate({"a": 1, "c": 2})

        assert fired == ["rule"]

    def test_runs_once_on_a_model_deriving_from_an_earlier_call(self) -> None:
        """A rule matching a base built by an earlier call of one converter runs once."""
        fired: list[str] = []

        def record[ModelT](model: ModelT) -> ModelT:
            fired.append("rule")
            return model

        # `refs or {}` would swap an empty dict for a new one, so `Base` added below would not reach
        #  the converter.
        refs: dict[str, type[BaseModel]] = {"#/$defs/Unused": BaseModel}
        converter = SchemaConverter(
            refs=refs,
            rules=[Rule(ByFunc(lambda context: context.is_model), ModelAfter(record))],
        )

        refs["#/$defs/Base"] = converter.convert_schema(
            Schema.model_validate({"type": "object", "properties": {"a": {"type": "integer"}}}),
        )

        derived = converter.convert_schema(
            Schema.model_validate(
                {
                    "type": "object",
                    "allOf": [{"$ref": "#/$defs/Base"}],
                    "properties": {"b": {"type": "integer"}},
                },
            ),
        )

        derived.model_validate({"a": 1, "b": 2})

        assert fired == ["rule"]

    def test_keeps_a_rule_inherited_from_another_conversion(self) -> None:
        """A `refs` base keeps its own model rule when a derived model adds one of its own."""
        fired: list[str] = []

        def base_rule[ModelT](model: ModelT) -> ModelT:
            fired.append("base")
            return model

        def derived_rule[ModelT](model: ModelT) -> ModelT:
            fired.append("derived")
            return model

        base_schema = Schema.model_validate(
            {"type": "object", "properties": {"x": {"type": "integer"}}},
        )

        base = to_model(base_schema, rules=[Rule(ByPath("/"), ModelAfter(base_rule))])

        derived_schema = Schema.model_validate(
            {
                "type": "object",
                "allOf": [{"$ref": _BASE_REF}],
                "properties": {"y": {"type": "integer"}},
            },
        )

        derived = to_model(
            derived_schema,
            refs={_BASE_REF: base},
            rules=[Rule(ByPath("/"), ModelAfter(derived_rule))],
        )

        derived(
            x=1,
            y=2,
        )

        assert fired == snapshot(["base", "derived"])

    def test_without_model_rules_reuses_the_all_of_base(self) -> None:
        """With no model rule to attach, a single-base `allOf` root is the base model itself."""
        base_schema = Schema.model_validate(
            {"type": "object", "properties": {"x": {"type": "integer"}}},
        )

        base = to_model(base_schema)
        schema = Schema.model_validate({"type": "object", "allOf": [{"$ref": _BASE_REF}]})

        assert to_model(schema, refs={_BASE_REF: base}) is base


class TestModelWrap:
    """`ModelWrap` -> `model_validator(mode="wrap")`: wrap construction end to end."""

    def test_defaults_before_construction(self) -> None:
        """A wrap action injects a missing required field before the model is built."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        model = to_model(schema, rules=[Rule(ByPath("/"), ModelWrap(wrap_default_created))])

        instance = model(tags=["a"])
        assert instance.model_dump() == snapshot({"tags": ["a"], "created": "n/a"})


class TestModelMatching:
    """Model actions pair with `ByPath` / `ByFunc`; `ByType` cannot match a model node."""

    def test_scalar_all_of_root_takes_no_model_action(self) -> None:
        """An `allOf` over a scalar base stays that base's `RootModel`, with no model rule on it."""
        schema = Schema.model_validate({"allOf": [{"type": "string"}]})
        # A fired rule would reject every value, so an accepted one proves it never ran.
        model = to_model(schema, rules=[Rule(ByPath("/"), ModelAfter(forbid_empty_tags))])

        assert model.model_validate("x").model_dump() == snapshot("x")

    @pytest.mark.parametrize(
        "target",
        [
            dict,
            # The model node's placeholder annotation is `None`.
            None,
        ],
    )
    def test_by_type_never_matches_model_node(self, target: ByTypeTargetType) -> None:
        """A model node carries no resolved annotation, so a `ByType` model rule never fires."""
        schema = Schema.model_validate(_TAGS_SCHEMA)
        # A fired rule would reject the empty list, so an accepted one proves it never ran.
        model = to_model(schema, rules=[Rule(ByType(target), ModelAfter(forbid_empty_tags))])

        instance = model(
            tags=[],
            created="x",
        )

        assert instance.model_dump() == snapshot({"tags": [], "created": "x"})

    def test_object_models_report_their_pointers(self) -> None:
        """Each object model is matched at its own pointer, so `ByPath("/")` hits the root alone."""
        seen: list[str] = []
        fired: list[str] = []

        def collect(context: MatchContext) -> bool:
            seen.append(context.path)
            return False

        def record[ModelT](model: ModelT) -> ModelT:
            fired.append(type(model).__name__)
            return model

        schema = Schema.model_validate(
            {
                "type": "object",
                "$defs": {
                    "User": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}},
                    }
                },
                "properties": {"user": {"$ref": "#/$defs/User"}},
                "required": ["user"],
            }
        )

        model = to_model(
            schema,
            rules=[
                Rule(ByFunc(collect), ModelAfter(record)),
                Rule(ByPath("/"), ModelAfter(record)),
            ],
        )

        model(user={"name": "x"})

        assert seen == snapshot(["/$defs/User", "/"])
        assert fired == snapshot([model.__name__])
