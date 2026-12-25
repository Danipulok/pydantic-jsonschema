"""Stateless object-keyword checks, and the applicator and metadata that run them.

Each builder turns one object-level keyword into a check of the raw input mapping (`None` when the
keyword is absent). These keywords need no subschema conversion, so they are plain functions; the
converter-aware ones (`dependentSchemas` / `patternProperties` / `propertyNames` /
`additionalProperties`) stay on the `SchemaConverter`. A model runs the checks through
`ObjectKeywords`, an object mapped to `dict[str, ...]` runs them, and its object applicators,
through `DictKeywords`; `PatternKeys` keeps the keys a pattern matches out of its value type.
"""

import re
from collections.abc import Collection, Mapping, Sequence
from types import MappingProxyType
from typing import Any, ClassVar, Final, Protocol, get_args, override

from pydantic import (
    MISSING,
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    SerializerFunctionWrapHandler,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, SchemaSerializer, core_schema

from pydantic_jsonschema.applicators import ObjectApplicator
from pydantic_jsonschema.schema import Schema

from ._utils import unwrap

__all__ = [
    "DictKeywords",
    "ObjectCheck",
    "ObjectKeywords",
    "PatternKeys",
    "build_dependent_required",
    "build_property_count_bounds",
    "build_undeclared_required",
    "merge_keyword",
]

type PythonType = Any

_ADDITIONAL_PROPERTIES: Final[str] = "additionalProperties"
_ALL_OF: Final[str] = "allOf"
_TYPED: Final[str] = "typed"
_AS_GIVEN: Final[str] = "as given"


class ObjectCheck(Protocol):
    """A check of the raw input mapping, returning it unchanged or raising `ValueError`."""

    def __call__(self, data: PythonType, /) -> PythonType: ...


def build_property_count_bounds(schema: Schema, /) -> ObjectCheck | None:
    """`minProperties` / `maxProperties`: bound the number of properties of an object model.

    Counts the raw input mapping's keys before field parsing. That key count is exactly the
    JSON Schema "number of properties" (declared fields plus `extra` keys) and is unambiguous
    regardless of which keys map to declared fields (validation §6.5.1 / §6.5.2).

    :param schema: Object schema.
    :returns: The check, or `None` when neither bound is set.
    """
    min_properties = unwrap(schema.min_properties, default=None)
    max_properties = unwrap(schema.max_properties, default=None)
    if min_properties is None and max_properties is None:
        return None

    def _check(data: PythonType) -> PythonType:
        # Non-mapping input is left for the normal type validation to reject.
        if not isinstance(data, Mapping):
            return data

        count: int = len(data)
        if min_properties is not None and count < min_properties:
            msg = f"Object must have at least `{min_properties}` properties"
            raise ValueError(msg)
        if max_properties is not None and count > max_properties:
            msg = f"Object must have at most `{max_properties}` properties"
            raise ValueError(msg)

        return data

    return _check


def build_dependent_required(schema: Schema, /) -> ObjectCheck | None:
    """`dependentRequired`: when a property is present, the listed properties are required too.

    Checks the raw input mapping keys before field parsing, so it sees every present property
    (declared fields plus `extra` keys) (validation §6.5.4).

    :param schema: Object schema.
    :returns: The check, or `None` when the keyword is absent.
    """
    if schema.dependent_required is MISSING:
        return None

    dependent_required: dict[str, list[str]] = schema.dependent_required

    def _check(data: PythonType) -> PythonType:
        # Non-mapping input is left for the normal type validation to reject.
        if not isinstance(data, Mapping):
            return data

        for trigger, required in dependent_required.items():
            if trigger not in data:
                continue
            missing = [name for name in required if name not in data]
            if missing:
                missing_list = "`, `".join(missing)
                msg = f"Property `{trigger}` requires `{missing_list}`"
                raise ValueError(msg)

        return data

    return _check


def build_undeclared_required(schema: Schema, /) -> ObjectCheck | None:
    """Require the keys that `required` names but `properties` does not declare.

    A declared property is required through its field; an undeclared one has no field, so the raw
    input mapping is checked for the key (validation §6.5.3).

    :param schema: Object schema.
    :returns: The check, or `None` when every required property is declared.
    """
    declared: dict[str, Any] = unwrap(schema.properties, default={})
    undeclared = [name for name in unwrap(schema.required, default=[]) if name not in declared]
    if not undeclared:
        return None

    def _check(data: PythonType) -> PythonType:
        # Non-mapping input is left for the normal type validation to reject.
        if not isinstance(data, Mapping):
            return data

        missing = [name for name in undeclared if name not in data]
        if missing:
            missing_list = "`, `".join(missing)
            msg = f"Object must have the properties `{missing_list}`"
            raise ValueError(msg)

        return data

    return _check


class ObjectKeywords(ObjectApplicator):
    """Run the object keyword checks of a model and emit those keywords into its JSON Schema.

    A model's JSON Schema carries only the `required` of its fields, so `minProperties`,
    `maxProperties`, `dependentRequired` and a `required` property with no field are emitted here.
    """

    def __init__(
        self,
        *,
        checks: Sequence[ObjectCheck],
        keywords: JsonSchemaValue,
    ) -> None:
        """Store what to run and emit.

        :param checks: Checks of the raw mapping.
        :param keywords: The keywords the checks enforce.
        """
        super().__init__()
        self._checks: tuple[ObjectCheck, ...] = tuple(checks)
        self._keywords: JsonSchemaValue = keywords

    @override
    def validate(self, data: PythonType, /) -> PythonType:
        """Run every check on the raw mapping."""
        for check in self._checks:
            data = check(data)

        return data

    @override
    def json_schema_keyword(
        self,
        handler: GetJsonSchemaHandler,
        /,
    ) -> JsonSchemaValue:
        """Return the keywords the checks enforce."""
        return self._keywords


class DictKeywords:
    """`Annotated` metadata running object keyword checks and applicators on a `dict` mapping.

    A `dict[str, ...]` annotation carries no `required`, `dependentRequired`, `dependentSchemas`,
    `propertyNames` or `patternProperties`, so this metadata checks the raw mapping before the
    `dict` validation and adds those keywords to the dumped JSON Schema.
    """

    def __init__(
        self,
        *,
        checks: Sequence[ObjectCheck],
        applicators: Sequence[ObjectApplicator],
        keywords: JsonSchemaValue,
    ) -> None:
        """Store what to run and emit.

        :param checks: Checks of the raw mapping.
        :param applicators: Object applicators run on the raw mapping.
        :param keywords: Keywords without an applicator, emitted into the dump as they are.
        """
        self._checks: tuple[ObjectCheck, ...] = tuple(checks)
        self._applicators: tuple[ObjectApplicator, ...] = tuple(applicators)
        self._keywords: JsonSchemaValue = keywords

    # Pydantic calls both hooks positionally.
    def __get_pydantic_core_schema__(  # noqa: PLR0917
        self,
        source_type: PythonType,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        """Run the checks before the `dict` validation."""
        return core_schema.no_info_before_validator_function(self._validate, handler(source_type))

    def __get_pydantic_json_schema__(  # noqa: PLR0917
        self,
        schema: CoreSchema,
        handler: GetJsonSchemaHandler,
    ) -> JsonSchemaValue:
        """Add the checked keywords to the `dict` JSON Schema."""
        json_schema = merge_keyword(handler(schema), keyword=self._keywords)
        for applicator in self._applicators:
            json_schema = merge_keyword(
                json_schema,
                keyword=applicator.json_schema_keyword(handler),
            )

        return json_schema

    def _validate(self, data: PythonType, /) -> PythonType:
        for check in self._checks:
            data = check(data)

        for applicator in self._applicators:
            data = applicator.validate(data)

        return data


class _Typed:
    """A map value no pattern matches, marked for the `T` serializer during a dump."""

    __slots__ = ("value",)
    # A value `T` does not expect makes the union dump the marker itself by inference.
    __pydantic_serializer__: ClassVar[SchemaSerializer]

    def __init__(self, value: PythonType, /) -> None:
        self.value: PythonType = value

    @staticmethod
    def tag(value: PythonType, /) -> str:
        """Name the union branch that dumps `value`."""
        return _TYPED if isinstance(value, _Typed) else _AS_GIVEN

    # Pydantic calls the wrap serializer positionally.
    @staticmethod
    def unwrap(  # noqa: PLR0917
        value: "_Typed",
        handler: SerializerFunctionWrapHandler,
        /,
    ) -> PythonType:
        """Dump the marked value with the serializer the handler holds."""
        return handler(value.value)


_Typed.__pydantic_serializer__ = SchemaSerializer(
    core_schema.any_schema(
        serialization=core_schema.wrap_serializer_function_ser_schema(
            _Typed.unwrap,
            schema=core_schema.any_schema(),
        ),
    ),
)


class PatternKeys:
    """`Annotated` metadata keeping the keys a `patternProperties` regex matches off `dict[str, T]`.

    `additionalProperties` covers only the keys no pattern matches, while `dict[str, T]` types
    every value by `T`. This hands the `dict[str, T]` validator and the `T` serializer the other
    keys alone, so strict mode and a rule on `T` still apply to them, and keeps the matched values
    as given, for `patternProperties` to check. It goes first after the host, so a length bound
    still counts every key.
    """

    def __init__(
        self,
        *,
        patterns: Collection[str],
        others: PythonType,
    ) -> None:
        """Store the patterns and the `dict[str, T]` the other keys validate as.

        :param patterns: The `patternProperties` regexes.
        :param others: The `dict[str, T]` annotation of the keys no pattern matches.
        """
        self._patterns: tuple[re.Pattern[str], ...] = tuple(re.compile(item) for item in patterns)
        self._others_type: PythonType = others

    # Pydantic calls the hook positionally.
    def __get_pydantic_core_schema__(  # noqa: PLR0917
        self,
        source_type: PythonType,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        """Wrap the `dict[str, T]` validator and serializer around the `dict[str, Any]` host."""
        _, value_type = get_args(self._others_type)
        typed = core_schema.any_schema(
            serialization=core_schema.wrap_serializer_function_ser_schema(
                _Typed.unwrap,
                schema=handler.generate_schema(value_type),
            ),
        )
        # A union keeps the caller's filters inside every value, which a value returned as given
        #  from a serializer function would skip.
        values = core_schema.tagged_union_schema(
            {_TYPED: typed, _AS_GIVEN: core_schema.any_schema()},
            discriminator=_Typed.tag,
        )

        return core_schema.no_info_wrap_validator_function(
            self._validate,
            handler.generate_schema(self._others_type),
            serialization=core_schema.wrap_serializer_function_ser_schema(
                self._serialize,
                schema=core_schema.dict_schema(
                    keys_schema=core_schema.str_schema(),
                    values_schema=values,
                ),
            ),
        )

    # Pydantic calls the wrap validator positionally.
    def _validate(  # noqa: PLR0917
        self,
        data: PythonType,
        handler: core_schema.ValidatorFunctionWrapHandler,
        /,
    ) -> PythonType:
        if isinstance(data, dict):
            others = self._others(data)
            validated = handler(others)
        elif isinstance(data, Mapping):
            others = self._others(data)
            # A mapping that is not a `dict` reaches the handler as one, so strict mode refuses it.
            validated = handler(MappingProxyType(others))
        else:
            return handler(data)

        matched: dict[PythonType, PythonType] = {
            name: value for name, value in data.items() if name not in others
        }
        # A key the handler converted, such as `bytes` made `str`, that a pattern matches only once
        #  converted was checked by `additionalProperties`, yet a dump would treat it as matched
        #  and skip its serializer; beside the same key given as a `str`, one value goes unchecked.
        switched: list[PythonType] = [
            name for name in validated if name not in others and self._matches(name)
        ]

        if switched:
            msg: str = (
                f"Property `{switched[0]}` is given under a key of another type, which"
                " `patternProperties` matches only once converted"
            )

            raise ValueError(msg)

        merged = {**matched, **validated}
        # Keys as plain `str`, as the handler makes a `str` enum member, in input order; a key the
        #  handler converted, such as `bytes` made `str`, goes last.
        order = (str.__str__(name) for name in data if isinstance(name, str))
        return {name: merged[name] for name in order if name in merged} | merged

    # Pydantic calls the wrap serializer positionally.
    def _serialize(  # noqa: PLR0917
        self,
        value: PythonType,
        handler: SerializerFunctionWrapHandler,
        /,
    ) -> PythonType:
        if not isinstance(value, Mapping):
            return handler(value)

        others = self._others(value)
        # One dump of the whole map keeps the caller's filters, `fallback` and `warnings` on
        #  every value; `_Typed` routes a value no pattern matches to the `T` serializer.
        return handler(
            {name: _Typed(item) if name in others else item for name, item in value.items()}
        )

    def _others(self, data: Mapping[PythonType, PythonType], /) -> dict[PythonType, PythonType]:
        """Return the entries whose key no pattern matches."""
        return {name: value for name, value in data.items() if not self._matches(name)}

    def _matches(self, name: PythonType, /) -> bool:
        # ECMA-262 `patternProperties` is unanchored; `re.search` matches anywhere.
        return isinstance(name, str) and any(item.search(name) for item in self._patterns)


def merge_keyword(
    json_schema: JsonSchemaValue,
    /,
    *,
    keyword: JsonSchemaValue,
) -> JsonSchemaValue:
    """Add a keyword fragment to a JSON Schema without overwriting.

    A model wrapped twice can emit the same keyword twice (an inner and an outer `not`); the later
    fragment then goes under `allOf`, which keeps both in force.

    :param json_schema: The JSON Schema.
    :param keyword: The fragment to add.
    :returns: The JSON Schema carrying the fragment.
    """
    if _ADDITIONAL_PROPERTIES in keyword:
        return _merge_additional_properties(json_schema, keyword=keyword)

    overlap: set[str] = keyword.keys() & json_schema.keys()
    if not overlap:
        return {**json_schema, **keyword}

    if overlap == {"required"}:
        added = [name for name in keyword["required"] if name not in json_schema["required"]]
        return {**json_schema, **keyword, "required": [*json_schema["required"], *added]}

    if keyword.keys() == {_ALL_OF} and _ALL_OF in json_schema:
        return {**json_schema, _ALL_OF: [*json_schema[_ALL_OF], *keyword[_ALL_OF]]}

    return {_ALL_OF: [json_schema, keyword]}


def _merge_additional_properties(
    json_schema: JsonSchemaValue,
    /,
    *,
    keyword: JsonSchemaValue,
) -> JsonSchemaValue:
    """Add an `additionalProperties` fragment, which carries the names it leaves out.

    `additionalProperties` covers the keys no `properties` or `patternProperties` beside it names.
    Where the host names exactly the fragment's keys and allows every other key, the keyword
    replaces the host's; otherwise (a model inheriting the check holds more `properties`) the
    fragment goes under `allOf` with its own names, so it covers what it was built for.

    :param json_schema: The JSON Schema.
    :param keyword: The `additionalProperties` fragment, with `properties` and
        `patternProperties` naming what it leaves out.
    :returns: The JSON Schema carrying the fragment.
    """
    same_names = all(
        json_schema.get(name, {}).keys() == keyword.get(name, {}).keys()
        for name in ("properties", "patternProperties")
    )

    if same_names and json_schema.get(_ADDITIONAL_PROPERTIES, True) is True:
        return {**json_schema, _ADDITIONAL_PROPERTIES: keyword[_ADDITIONAL_PROPERTIES]}

    return merge_keyword(json_schema, keyword={_ALL_OF: [keyword]})
