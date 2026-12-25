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
from typing import TYPE_CHECKING, Any, Final, Protocol, cast, override

from pydantic import (
    GetCoreSchemaHandler,
    GetJsonSchemaHandler,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    TypeAdapter,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, PydanticSerializationError, core_schema

from pydantic_jsonschema._compat import MISSING
from pydantic_jsonschema.applicators import ObjectApplicator
from pydantic_jsonschema.schema import Schema

from ._utils import unwrap

if TYPE_CHECKING:
    from pydantic.main import IncEx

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
# Dumps the values a pattern matches, which `patternProperties` keeps as given.
_MATCHED_ADAPTER: Final[TypeAdapter[dict[str, Any]]] = TypeAdapter(dict[str, Any])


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


class PatternKeys:
    """`Annotated` metadata keeping the keys a `patternProperties` regex matches off `dict[str, T]`.

    `additionalProperties` covers only the keys no pattern matches, while `dict[str, T]` types
    every value by `T`. This hands the `dict[str, T]` validator and serializer the other keys
    alone, so strict mode and a rule on `T` still apply to them, and keeps the matched values as
    given, for `patternProperties` to check. It goes first after the host, so a length bound still
    counts every key.
    """

    def __init__(self, *, patterns: Collection[str]) -> None:
        """Store the patterns.

        :param patterns: The `patternProperties` regexes.
        """
        self._patterns: tuple[re.Pattern[str], ...] = tuple(re.compile(item) for item in patterns)

    # Pydantic calls the hook positionally.
    def __get_pydantic_core_schema__(  # noqa: PLR0917
        self,
        source_type: PythonType,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        """Wrap the `dict[str, T]` validator and serializer."""
        schema = handler(source_type)
        return core_schema.no_info_wrap_validator_function(
            self._validate,
            schema,
            serialization=core_schema.wrap_serializer_function_ser_schema(
                self._serialize,
                schema=schema,
                info_arg=True,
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
        # A converted key, such as `bytes` made `str`, that a pattern also matched as given would
        #  keep one value checked by one schema only, so the input is ambiguous.
        clash: list[PythonType] = [name for name in validated if name in matched]
        if clash:
            msg: str = f"Property {clash[0]!r} is given twice, once under a key of another type"
            raise ValueError(msg)

        merged = {**matched, **validated}
        # Input order first; a key the handler converted, such as `bytes` made `str`, goes last.
        return {name: merged[name] for name in data if name in merged} | merged

    # Pydantic calls the wrap serializer positionally.
    def _serialize(  # noqa: PLR0917
        self,
        value: PythonType,
        handler: SerializerFunctionWrapHandler,
        info: SerializationInfo,
        /,
    ) -> PythonType:
        if not isinstance(value, Mapping):
            return handler(value)

        others = self._others(value)
        dumped = handler(others)

        # The handler applies the dump options to the other keys; the matched ones get them here.
        matched: dict[PythonType, PythonType] = {}
        for name, item in value.items():
            if name in others:
                continue

            try:
                matched |= self._dump_matched({name: item}, info=info)
            except PydanticSerializationError as er:
                matched[name] = self._hand_back(
                    name,
                    item=item,
                    info=info,
                    er=er,
                )

        merged = {**matched, **dumped}
        return {name: merged[name] for name in value if name in merged}

    @staticmethod
    def _hand_back(
        name: PythonType,
        /,
        *,
        item: PythonType,
        info: SerializationInfo,
        er: PydanticSerializationError,
    ) -> PythonType:
        """Return a matched value whose dump failed, unless the caller filters inside it."""
        filtered_inside = any(
            isinstance(filters, Mapping)
            and any(isinstance(filters.get(key), Collection) for key in (name, "__all__"))
            for filters in (info.include, info.exclude)
        )

        if not filtered_inside:
            # `SerializationInfo` carries no `fallback`, but Pydantic dumps the returned map once
            #  more with the caller's options: the caller's `fallback` takes the value, or its own
            #  serializer raises again.
            return item

        # That second dump runs without the caller's filters, so a field excluded inside the
        #  value would come back.
        msg = f"Cannot filter inside {name!r}, whose own dump failed: {er}"
        raise PydanticSerializationError(msg) from er

    @staticmethod
    def _dump_matched(
        values: dict[PythonType, PythonType],
        /,
        *,
        info: SerializationInfo,
    ) -> PythonType:
        """Dump the matched values with every option of the caller's dump."""
        # The serializer, unlike `TypeAdapter.dump_python`, takes a mode of the caller's own.
        return _MATCHED_ADAPTER.serializer.to_python(
            values,
            mode=info.mode,
            # `pydantic_core` types the filters of `SerializationInfo` wider than it takes them.
            include=cast("IncEx | None", info.include),
            exclude=cast("IncEx | None", info.exclude),
            by_alias=info.by_alias,
            exclude_unset=info.exclude_unset,
            exclude_defaults=info.exclude_defaults,
            exclude_none=info.exclude_none,
            round_trip=info.round_trip,
            serialize_as_any=info.serialize_as_any,
            exclude_computed_fields=info.exclude_computed_fields,
            polymorphic_serialization=info.polymorphic_serialization,
            context=info.context,
            # `SerializationInfo` carries no `warnings` either, so a value that would warn fails
            #  here, and the caller's own dump of it warns, raises or stays quiet as asked.
            warnings="error",
        )

    def _others(self, data: Mapping[PythonType, PythonType], /) -> dict[PythonType, PythonType]:
        """Return the entries whose key no pattern matches."""
        # ECMA-262 `patternProperties` is unanchored; `re.search` matches anywhere.
        return {
            name: value
            for name, value in data.items()
            if not isinstance(name, str) or not any(item.search(name) for item in self._patterns)
        }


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

    if keyword.keys() == {"allOf"} and "allOf" in json_schema:
        return {**json_schema, "allOf": [*json_schema["allOf"], *keyword["allOf"]]}

    return {"allOf": [json_schema, keyword]}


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

    return merge_keyword(json_schema, keyword={"allOf": [keyword]})
