"""`Annotated` metadata helpers for array / object value annotations."""

from collections.abc import Container, Mapping
from dataclasses import dataclass
from typing import Annotated, Any, Final, cast, get_args, get_origin, override

from pydantic import (
    MISSING,
    AfterValidator,
    BeforeValidator,
    GetCoreSchemaHandler,
)
from pydantic_core import CoreSchema, PydanticKnownError, core_schema

from pydantic_jsonschema.applicators import Applicator
from pydantic_jsonschema.schema import Schema

from ._object_keywords import DictKeywords, PatternKeys
from ._utils import PythonType, unwrap

__all__ = [
    "KeywordAfter",
    "KeywordBefore",
    "KeywordLength",
    "annotate",
    "array_metadata",
    "object_dict_metadata",
    "strip_converter_metadata",
]

type AnnotationType = Any

_TOO_SHORT: Final = "too_short"
_TOO_LONG: Final = "too_long"


# Equal only to itself. `typing` caches `Annotated` by value, so an equal check would hand one
#  node the annotation built for another, whose checks a `formats` entry may own, and
#  `strip_converter_metadata` tells the two apart by identity:
#  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Lib/typing.py#L2061-L2062
class _ByIdentity:
    """Compare equal to the same instance only."""

    __slots__ = ()

    @override
    def __eq__(self, other: object) -> bool:
        return self is other

    @override
    def __hash__(self) -> int:
        return id(self)


class KeywordBefore(_ByIdentity, BeforeValidator):
    """A `BeforeValidator` the converter adds for a keyword, told apart from a rule's."""

    __slots__ = ()


class KeywordAfter(_ByIdentity, AfterValidator):
    """An `AfterValidator` the converter adds for a keyword, told apart from a rule's."""

    __slots__ = ()


# Equal only to itself; see `_ByIdentity`.
@dataclass(frozen=True, slots=True, eq=False)
class KeywordLength:
    """The `minProperties` / `maxProperties` bounds the converter adds, told apart from a rule's.

    Checked here rather than through `annotated_types.MinLen`, since over a function schema, such
    as the `PatternKeys` wrapper, Pydantic words that bound for any value and dumps it as
    `minLength`:
    https://github.com/pydantic/pydantic/blob/1642a816171707dd8c58da6fff8061a59348402c/pydantic/_internal/_known_annotated_metadata.py#L260-L270
    """

    min_length: int | None
    max_length: int | None

    # Pydantic calls the hook positionally.
    def __get_pydantic_core_schema__(  # noqa: PLR0917
        self,
        source_type: PythonType,
        handler: GetCoreSchemaHandler,
    ) -> CoreSchema:
        """Bound the key count on a plain `dict` itself, and around the validator of a wrapper."""
        schema = handler(source_type)
        if schema["type"] == "dict":
            # The `dict` validator stops once the map holds more valid keys than `maxProperties`
            #  allows, rather than validating every value. mypy reads `schema` as a `Mapping`.
            bounded: dict[str, Any] = {**schema}
            if self.min_length is not None:
                bounded["min_length"] = self.min_length
            if self.max_length is not None:
                bounded["max_length"] = self.max_length
            return cast("CoreSchema", bounded)

        # A `__get_pydantic_json_schema__` hook would also run on every subschema an outer hook
        #  generates through its handler, such as a `patternProperties` branch. The update stays
        #  on this schema only while this entry precedes that hook, as `_object_dict_annotation`
        #  places it; listed after it, the bounds reach the branch too.
        bounds = {"minProperties": self.min_length, "maxProperties": self.max_length}
        return core_schema.no_info_wrap_validator_function(
            self._validate,
            schema,
            metadata={
                "pydantic_js_updates": {
                    keyword: bound for keyword, bound in bounds.items() if bound is not None
                },
            },
        )

    # Pydantic calls the wrap validator positionally.
    def _validate(  # noqa: PLR0917
        self,
        data: PythonType,
        handler: core_schema.ValidatorFunctionWrapHandler,
        /,
    ) -> dict[Any, Any]:
        # Refused before the wrapper checks any value. A `bytes` key and the `str` key it decodes
        #  to count as two here: the wrapper merges them, or refuses the `bytes` key when a
        #  pattern matches it once decoded. Only Python input has `bytes` keys.
        if (
            self.max_length is not None
            and isinstance(data, Mapping)
            and len(data) > self.max_length
        ):
            raise PydanticKnownError(
                _TOO_LONG,
                {"field_type": "Dictionary", "max_length": self.max_length, "actual_length": None},
            )

        value: dict[Any, Any] = handler(data)
        count = len(value)
        if self.min_length is not None and count < self.min_length:
            raise PydanticKnownError(
                _TOO_SHORT,
                {"field_type": "Dictionary", "min_length": self.min_length, "actual_length": count},
            )
        return value


_CONVERTER_METADATA: Final[tuple[type, ...]] = (
    Applicator,
    DictKeywords,
    KeywordAfter,
    KeywordBefore,
    KeywordLength,
    PatternKeys,
)


def _ensure_unique_items(value: list[Any], /) -> list[Any]:
    """Reject arrays with duplicate items (`uniqueItems: true`, validation §6.4.3).

    Items are compared by Python equality, which matches JSON structural equality for the
    common scalar / object / array cases. The check is O(n^2) pairwise rather than `set`-based
    because JSON values can be unhashable (`dict` / `list`).

    Python equates `True == 1` and `1 == 1.0`, so e.g. `[true, 1]` is treated as a
    duplicate even though JSON Schema considers the two values distinct. Acceptable edge.

    Reproduce:
        to_model(Schema(type="array", unique_items=True)).model_validate([1, 1])
        # -> ValidationError: Array items must be unique

    :param value: The already-parsed array.
    :returns: The array unchanged when all items are unique.
    :raises ValueError: When two items are equal.
    """
    seen: list[Any] = []
    for item in value:
        if item in seen:
            msg: str = "Array items must be unique"
            raise ValueError(msg)
        seen.append(item)
    return value


def annotate(
    annotation: AnnotationType,
    /,
    *,
    metadata: list[Any],
) -> type:
    """Wrap an annotation with `Annotated` metadata (validators / constraints).

    :param annotation: Base annotation (e.g. `list[int]`, `dict[str, int]`).
    :param metadata: `Annotated` metadata to attach (empty -> annotation returned as-is).
    :returns: The annotation, wrapped only when there is metadata to attach.
    """
    if not metadata:
        return cast("type", annotation)
    return cast("type", Annotated[(annotation, *metadata)])


def array_metadata(schema: Schema, /) -> list[Any]:
    """`Annotated` metadata for array constraint keywords.

    :param schema: Array schema.
    :returns: Metadata for the array's `list[...]` annotation (add a keyword's check here).
    """
    metadata: list[Any] = []
    # `uniqueItems: false` (and absent) imposes no constraint; only `true` enforces.
    if schema.unique_items is True:
        metadata.append(KeywordAfter(_ensure_unique_items))
    return metadata


def object_dict_metadata(schema: Schema, /) -> list[Any]:
    """`Annotated` metadata for object keywords on a `dict` mapping (no declared properties).

    :param schema: Object schema mapped to `dict[str, ...]`.
    :returns: Length metadata for `minProperties` / `maxProperties` (add a keyword's check here).
    """
    if schema.min_properties is MISSING and schema.max_properties is MISSING:
        return []

    return [
        KeywordLength(
            min_length=unwrap(schema.min_properties, default=None),
            max_length=unwrap(schema.max_properties, default=None),
        ),
    ]


def strip_converter_metadata(
    annotation: AnnotationType,
    /,
    *,
    kept: Container[int],
) -> AnnotationType:
    """Return the node's type under the keyword checks the converter added last, for `ByType`.

    Only the trailing run of converter checks (`not`, `if`, `uniqueItems`, `minProperties`, a
    sibling `type`, ...) goes: they never change what type the node holds. The first rule action,
    `Field` or `formats` metadata stops it, so a one-branch `anyOf` that collapsed to its branch
    keeps what the branch's own rules and format added, and is not matched a second time.

    :param annotation: A node's annotation, its `formats` entry substituted when it has one.
    :param kept: The `id` of every metadata item a `formats` entry or a rule action brought, so
        it stays and stops the strip, even one of a class the converter also adds.
    :returns: The annotation without its trailing converter checks.
    """
    # mypy misreads `get_origin` of an `Any` alias; see `PythonType` in `converters/_utils.py`.
    if get_origin(annotation) is not Annotated:  # type: ignore[comparison-overlap]
        return annotation

    host, *metadata = get_args(annotation)
    while metadata and (
        isinstance(metadata[-1], _CONVERTER_METADATA) and id(metadata[-1]) not in kept
    ):
        metadata.pop()

    return annotate(host, metadata=metadata)
