"""JSON Schema `additionalProperties` validator, for the keys no other keyword covers.

See: https://json-schema.org/draft/2020-12/json-schema-core#section-10.3.2.3
"""

import re
from collections.abc import Collection, Mapping
from typing import Any, override

from pydantic import GetJsonSchemaHandler, TypeAdapter, ValidationError
from pydantic.json_schema import JsonSchemaValue

from ._base import AnnotationType, ObjectApplicator

__all__ = ["AdditionalProperties"]


class AdditionalProperties(ObjectApplicator):
    """Enforce JSON Schema `additionalProperties` on the keys no other keyword covers.

    Those are the keys no `properties` entry names and no `patternProperties` regex matches.
    A model's `extra` setting sees every key it has no field for, so it cannot skip a key a pattern
    matches, and a mapping with `false` beside patterns has no value type to refuse a key. The
    host then accepts any extra key and this checks those. Used from a `before` model validator on
    object models and from `DictKeywords` on a mapping; the subschema may be a `ForwardRef`
    (pointing at a `$ref`), resolved lazily via `bind_namespace`.
    """

    def __init__(
        self,
        *,
        declared: Collection[str],
        patterns: Collection[str],
        branch: AnnotationType = Any,
        forbidden: bool = False,
    ) -> None:
        """Initialize with the keys other keywords cover and the subschema for the rest.

        :param declared: The `properties` names.
        :param patterns: The `patternProperties` regexes.
        :param branch: The subschema every other value must validate against (may be a
            `ForwardRef`).
        :param forbidden: Whether `additionalProperties` is `false`, so no other key is allowed.
        """
        super().__init__()

        self._declared: frozenset[str] = frozenset(declared)
        self._patterns: tuple[re.Pattern[str], ...] = tuple(re.compile(item) for item in patterns)

        self._branch: AnnotationType = branch
        self._forbidden: bool = forbidden
        self._adapter: TypeAdapter[AnnotationType] | None = None

    def _get_adapter(self) -> TypeAdapter[AnnotationType]:
        """Build the subschema adapter on first use (caches across calls).

        :returns: A `TypeAdapter` for the `additionalProperties` subschema.
        """
        if self._adapter is None:
            self._adapter = self._build_adapter(self._branch)
        return self._adapter

    @override
    def json_schema_keyword(
        self,
        handler: GetJsonSchemaHandler,
        /,
    ) -> JsonSchemaValue:
        """Return `additionalProperties` beside the names it leaves out, for the dumped JSON Schema.

        The names come along because a model inheriting this check holds more `properties` than
        it was built from, and the keyword must not cover those.
        """
        fragment: JsonSchemaValue = {}
        if self._declared:
            fragment["properties"] = {name: {} for name in sorted(self._declared)}
        if self._patterns:
            fragment["patternProperties"] = {item.pattern: {} for item in self._patterns}

        fragment["additionalProperties"] = (
            False if self._forbidden else self._branch_schema(self._get_adapter(), handler=handler)
        )

        return fragment

    @override
    def validate(
        self,
        data: AnnotationType,
        /,
    ) -> AnnotationType:
        """Validate the value of every key no property names and no pattern matches.

        :param data: The raw input mapping (other input is left for type validation to reject).
        :returns: The input, unchanged.
        :raises ValidationError: With an `extra_forbidden` error at each key `false` refuses, as
            a model with `extra="forbid"` raises.
        :raises ValueError: When such a key's value does not validate.
        """
        if not isinstance(data, Mapping):
            return data

        additional = [
            (name, value) for name, value in data.items() if self._is_additional(str(name))
        ]

        if self._forbidden and additional:
            raise ValidationError.from_exception_data(
                type(self).__name__,
                [
                    {"type": "extra_forbidden", "loc": (name,), "input": value}
                    for name, value in additional
                ],
            )

        for name, value in additional:
            try:
                self._get_adapter().validate_python(value)
            except ValidationError as er:
                msg = f"Property `{name}` does not satisfy the `additionalProperties` schema"
                raise ValueError(msg) from er

        return data

    def _is_additional(self, name: str, /) -> bool:
        """Tell whether no property names the key and no pattern matches it."""
        # ECMA-262 `patternProperties` is unanchored; `re.search` matches anywhere.
        return name not in self._declared and not any(item.search(name) for item in self._patterns)
