"""Convert a JSON Schema `Schema` into a Pydantic model (`to_model` / `SchemaConverter`)."""

from collections.abc import Generator, Iterable, Iterator, Sequence
from contextlib import contextmanager
from decimal import Decimal
from itertools import count
from types import NoneType
from typing import (
    Annotated,
    Any,
    Final,
    ForwardRef,
    Literal,
    TypeAliasType,
    cast,
    get_args,
    get_origin,
)

from pydantic import (
    MISSING,
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    RootModel,
    TypeAdapter,
    create_model,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema

from pydantic_jsonschema._utils import sanitize_identifier, unwrap_type_alias
from pydantic_jsonschema.applicators import (
    AdditionalProperties,
    AllOf,
    Applicator,
    Contains,
    DependentSchemas,
    IfObject,
    IfThenElse,
    IfType,
    Not,
    ObjectApplicator,
    OneOf,
    PatternProperties,
    PrefixItems,
    PropertyNames,
)
from pydantic_jsonschema.exceptions import SchemaConversionError, SchemaReferenceError
from pydantic_jsonschema.rules import AnnotationAction, MatchContext, ModelAction, Rule
from pydantic_jsonschema.schema import DataType, Reference, Schema

from ._discriminator import discriminator_property
from ._field_kwargs import FieldKind, build_field_kwargs, get_field_default
from ._metadata import (
    KeywordBefore,
    annotate,
    array_metadata,
    object_dict_metadata,
    strip_converter_metadata,
)
from ._object_keywords import (
    DictKeywords,
    ObjectKeywords,
    PatternKeys,
    build_dependent_required,
    build_property_count_bounds,
    build_undeclared_required,
    merge_keyword,
)
from ._refs import (
    ANNOTATION_KEYWORDS,
    DEFS_KEY,
    ResolvedDef,
    escape_pointer_token,
    get_inline_defs,
    normalize_ref_siblings,
)
from ._type_keywords import unpinned_keywords
from ._utils import make_union, produces_all_of_model, unwrap

__all__ = [
    "FormatName",
    "FormatType",
    "SchemaConverter",
    "to_model",
]

# Type aliases
type Ref = str  # Reference path like "#/$defs/User"
type _SchemaHashType = str  # Schema cache key (JSON hash)
type FormatName = str  # Format name like "date-time", "uuid"
type AnnotationType = Any  # `type`, `Annotated`, `Union`, `Literal`, `ForwardRef`, etc.
type PythonType = Any  # Anything that Pydantic supports
type FormatType = type | TypeAliasType  # A type, `Annotated` type, or PEP 695 `type` alias


# Default model name
_DEFAULT_MODEL_NAME: Final[str] = "Model"
# Class attribute where `_wrap_object_applicators` records every applicator a model carries.
_APPLICATORS_ATTRIBUTE: Final[str] = "__pydantic_jsonschema_applicators__"
# A discriminated union needs at least two members for Pydantic to tag-dispatch.
_MIN_DISCRIMINATED_MEMBERS: Final[int] = 2
# Pydantic keeps one validator per name across bases, and a model from another conversion can
#  reach this one through `refs`, so a validator name is unique per process.
_VALIDATOR_NUMBERS: Final[Iterator[int]] = count()
# The keywords `_schema_to_annotation` checks beside the host type, which a format type
#  replacing that host still has to check.
_FORMAT_KEPT_METADATA: Final[tuple[type[Applicator], ...]] = (IfType, Not, IfThenElse)
# The `Schema` field holding the `required` keyword.
_REQUIRED_FIELD: Final = "required"
# Object keywords (`Schema` field names). Beside no `type`, a `type` list, `anyOf`, `oneOf`,
#  `enum` or `const`, they still apply to object instances.
_OBJECT_KEYWORDS: Final[tuple[str, ...]] = (
    "properties",
    "additional_properties",
    "pattern_properties",
    "property_names",
    _REQUIRED_FIELD,
    "min_properties",
    "max_properties",
    "dependent_required",
    "dependent_schemas",
)
# Validating `Schema` fields that `_own_keywords_annotation` checks beside `allOf`. `not` and
#  `if` / `then` / `else` are attached as their own applicators, and anything else (metadata,
#  `$defs`, extension keywords) validates nothing. An object producing the value keeps only the
#  keywords that apply to an object: a string, number or array keyword ignores it.
#  https://json-schema.org/draft/2020-12/json-schema-validation#section-6
_ALL_OF_OBJECT_HOST_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "enum",
        "const",
        *_OBJECT_KEYWORDS,
        "any_of",
        "one_of",
    }
)

_ALL_OF_OWN_FIELDS: Final[frozenset[str]] = _ALL_OF_OBJECT_HOST_FIELDS | {
    "type",
    "items",
    "prefix_items",
    "contains",
    "multiple_of",
    "maximum",
    "exclusive_maximum",
    "minimum",
    "exclusive_minimum",
    "min_length",
    "max_length",
    "pattern",
    "min_items",
    "max_items",
    "unique_items",
    "max_contains",
    "min_contains",
    "format",
}
# The one field a `RootModel` holds its value in.
_ROOT_FIELD: Final = "root"

# `ARRAY` / `OBJECT` entries are only reachable from multi-type unions
#  (`{"type": ["object", "string"]}`): single `array` / `object` schemas are handled
#  by `_type_annotation` before the mapping is consulted.
#  `OBJECT` must not map to `Any`: `Union[Any, str]` collapses to `Any`,
#  and the union stops rejecting anything.
_DATA_TYPE_ANNOTATION_MAPPING: Final[dict[DataType, type]] = {
    DataType.NULL: NoneType,
    DataType.STRING: str,
    DataType.NUMBER: float,
    DataType.INTEGER: int,
    DataType.BOOLEAN: bool,
    DataType.ARRAY: list[Any],
    DataType.OBJECT: dict[str, Any],
}


class SchemaConverter:
    """Converter from JSON Schema to Pydantic models; its settings outlive each conversion."""

    def __init__(
        self,
        *,
        default_model_name: str = _DEFAULT_MODEL_NAME,
        refs: dict[Ref, type[BaseModel]] | None = None,
        formats: dict[FormatName, FormatType] | None = None,
        rules: Sequence[Rule] | None = None,
    ) -> None:
        """Initialize converter with optional pre-built refs, format types, and loading rules.

        :param default_model_name: Fallback name for models without `title` (default: `Model`).
        :param refs: Pre-built Pydantic models for `$ref` resolution.
        :param formats: Format types (a `type` or `Annotated` type) keyed by JSON Schema
            `format` value.
        :param rules: Loading rules matched by type, path or predicate: annotation actions wrap
            a field annotation, model actions attach a whole-object validator to an object model.
        """
        self._default_model_name: str = default_model_name
        self._refs: dict[Ref, type[BaseModel]] = refs or {}
        self._formats: dict[FormatName, FormatType] = formats or {}
        self._rules: Sequence[Rule] = rules or ()
        # Keys a rule's validator alike on every model this converter builds, across calls, so a
        #  model deriving from another that the rule also matched overrides it and runs it once.
        self._converter_number: int = next(_VALIDATOR_NUMBERS)
        self._reset_document_state()

    def _reset_document_state(self) -> None:
        """Drop what the last conversion filled: a `$ref` means another def in each document."""
        self._defs_cache: dict[Ref, Schema] = {}
        self._def_names: dict[Ref, str] = {}  # Ref -> `$defs` name declaring its schema
        # Ref -> its `ForwardRef` name, see `_forward_name`
        self._forward_names: dict[Ref, str] = {}
        # `id` -> metadata a `formats` entry or a rule action brought, held so no `id` is reused.
        #  A check a `formats` entry carries is the format's own, even one of a converter class;
        #  read per document, so an entry added to `formats` later counts too.
        self._kept_metadata: dict[int, Any] = {
            id(item): item
            for format_type in self._formats.values()
            for item in get_args(unwrap_type_alias(format_type))[1:]
        }

        self._models_cache: dict[_SchemaHashType, type[BaseModel]] = {}
        self._resolution_path: list[str] = []  # Track path for error reporting
        self._pointer_tokens: list[str] = []  # Raw JSON Pointer tokens for the same nodes
        self._applicators: list[Applicator] = []
        self._building: set[Ref] = set()  # Defs whose model is mid-construction
        self._inheriting: set[Ref] = set()  # Defs an `allOf` branch is mid-inheriting from

    @staticmethod
    def _hash_schema(
        schema: Schema,
        /,
    ) -> _SchemaHashType:
        """Get cache key for schema.

        :param schema: Schema to hash.
        :returns: hash string (using JSON representation).
        """
        return schema.model_dump_json(exclude_unset=True)

    def _model_cache_key(
        self,
        schema: Schema,
        /,
    ) -> _SchemaHashType:
        """Build the model cache key for a schema at the node currently being converted.

        Without rules a schema converts the same way wherever it is declared, so one entry per
        shape is correct and shares the model across every occurrence. With rules it no longer is:
        `ByPath` (and a `ByFunc` reading `context.path`) makes the same shape convert differently
        per declaration site, so the pointer joins the key.

        Reproduce with a shape-only key: two structurally equal inline objects, one rule aimed at
        the second one's property:

            schema = Schema.model_validate({
                "type": "object",
                "properties": {
                    "first": {"type": "object", "properties": {"code": {"type": "string"}}},
                    "second": {"type": "object", "properties": {"code": {"type": "string"}}},
                },
            })
            model = to_model(schema, rules=[
                Rule(ByPath("/properties/second/properties/code"), After(str.strip)),
            ])
            model(first={"code": " a "}, second={"code": " b "}).model_dump()
            # -> {'first': {'code': ' a '}, 'second': {'code': ' b '}}  (rule never ran: `second`
            #    reused the model cached while converting `first`)

        :param schema: Schema about to be converted.
        :returns: Cache key: the schema hash, prefixed with the node's pointer when rules run.
        """
        schema_hash: _SchemaHashType = self._hash_schema(schema)
        if not self._rules:
            return schema_hash

        return f"{self._current_pointer()}\n{schema_hash}"

    @contextmanager
    def _pinned_pointer(
        self,
        tokens: tuple[str, ...],
        /,
    ) -> Generator[None]:
        """Replace the pointer stack for the duration of the block.

        `_track_path` appends to the current node's pointer; this one substitutes it wholesale, so
        a subtree converts under a pointer of its own regardless of where the converter is
        standing. Used for `$defs`: a definition is addressed where it is declared, so every `$ref`
        to it must convert (and cache) under `/$defs/<name>`, not under the referring node.

        :param tokens: Raw JSON Pointer tokens the block converts under.
        """
        saved: list[str] = self._pointer_tokens
        self._pointer_tokens = list(tokens)

        try:
            yield
        finally:
            self._pointer_tokens = saved

    @contextmanager
    def _track_path(
        self,
        segment: str,
        /,
        *,
        pointer: tuple[str, ...] | None = None,
    ) -> Generator[None]:
        """Context manager for tracking resolution path.

        :param segment: Path segment to add, in diagnostic form (`properties.name`, `anyOf[0]`).
        :param pointer: Raw JSON Pointer tokens for the same step, one per pointer level. Required
            wherever the diagnostic segment packs two levels into one string: `properties.name`
            is two tokens, and a property literally named `a.b` is still one. Defaults to
            `(segment,)`, which is right for the single-keyword steps (`items`, `not`, `if`).
        """
        tokens: tuple[str, ...] = (segment,) if pointer is None else pointer

        self._resolution_path.append(segment)
        self._pointer_tokens.extend(tokens)

        try:
            yield
        finally:
            del self._pointer_tokens[len(self._pointer_tokens) - len(tokens) :]
            self._resolution_path.pop()

    def convert_schema(
        self,
        schema: Schema,
        /,
        *,
        model_name: str | None = None,
    ) -> type[BaseModel]:
        """Convert JSON Schema (root schema) to Pydantic model.

        :param schema: Schema to convert.
        :param model_name: Name for the generated model.
        :returns: Pydantic model class.
        :raises SchemaConversionError: If schema cannot be converted.
        """
        self._reset_document_state()
        schema = normalize_ref_siblings(schema)
        self._build_defs_cache(schema)

        model = self._build_model(schema, model_name=model_name)
        self._bind_forward_refs()

        return model

    def _value_assertions(
        self,
        schema: Schema,
        /,
    ) -> list[ObjectApplicator]:
        """Build the whole-value assertions of a schema: `not` and `if` / `then` / `else`.

        :param schema: The schema declaring them.
        :returns: The applicators, empty when the schema declares neither.
        """
        applicators: list[ObjectApplicator] = []
        if schema.not_ is not MISSING:
            applicators.append(self._build_not(schema.not_))

        conditional = self._build_conditional(schema)
        if conditional is not None:
            applicators.append(conditional)

        return applicators

    def _register[ApplicatorT: Applicator](
        self,
        applicator: ApplicatorT,
        /,
    ) -> ApplicatorT:
        """Register an applicator for post-conversion `ForwardRef` namespace binding.

        :param applicator: The freshly built applicator validator.
        :returns: The same applicator, for inline use at the call site.
        """
        self._applicators.append(applicator)
        return applicator

    def _bind_forward_refs(self) -> None:
        """Bind the forward-refs namespace into every applicator validator.

        Lets `OneOf` / `Contains` / `Not` / ... resolve `ForwardRef` branches lazily at
        validation time, once the whole schema (including `$defs`) has been converted.
        """
        namespace = self._get_forward_refs_namespace()
        for applicator in self._applicators:
            applicator.bind_namespace(namespace)

    def _build_model(
        self,
        schema: Schema,
        /,
        *,
        model_name: str | None = None,
    ) -> type[BaseModel]:
        """Build Pydantic model from schema (common logic for root and nested).

        Models are cached per `_model_cache_key`, so each schema is built at most once per key.

        :param schema: Schema to convert.
        :param model_name: Name for the generated model.
        :returns: Pydantic model class.
        """
        cache_key = self._model_cache_key(schema)
        if cache_key in self._models_cache:
            return self._models_cache[cache_key]

        title: str = unwrap(schema.title, default="")
        name: str = model_name or sanitize_identifier(title) or self._default_model_name

        model = self._attach_rule_validators(
            self._create_model(schema, model_name=name),
            schema=schema,
            model_name=name,
        )

        self._models_cache[cache_key] = model
        return model

    def _create_model(
        self,
        schema: Schema,
        /,
        *,
        model_name: str,
    ) -> type[BaseModel]:
        """Pick the model flavor for the schema and build it.

        :param schema: Schema to convert.
        :param model_name: Name for the generated model.
        :returns: Pydantic model class.
        """
        if schema.all_of is not MISSING:
            return self._create_all_of_model(schema, model_name=model_name)

        # Non-object types -> `RootModel`.
        if schema.type != DataType.OBJECT:
            return self._create_root_model(schema, model_name=model_name)

        # Root object without `properties` but with schema-valued `additionalProperties`
        #  -> `RootModel[dict[str, ...]]`, so values are validated the same way as in
        #  nested objects (a plain `BaseModel` with `extra="allow"` would not check them).
        if schema.properties is MISSING and isinstance(
            schema.additional_properties,
            (Schema, Reference),
        ):
            return self._create_root_model(schema, model_name=model_name)

        return self._create_object_model(
            schema,
            model_name=model_name,
            base_classes=(BaseModel,),
        )

    def _attach_rule_validators(
        self,
        model: type[BaseModel],
        /,
        *,
        schema: Schema,
        model_name: str,
    ) -> type[BaseModel]:
        """Subclass an object model so it also runs the model actions matching its node.

        Pydantic runs a subclass's `before` and `wrap` model validators ahead of its bases', so a
        `ModelBefore` output is what every object keyword checks. A scalar `RootModel` holds no
        object and takes no model action, while a map `RootModel` does.

        :param model: The model built for the node.
        :param schema: The node's schema.
        :param model_name: Name for the subclass.
        :returns: A subclass running the matching model actions, or the model unchanged.
        """
        if issubclass(model, RootModel) and (
            get_origin(model.model_fields[_ROOT_FIELD].annotation) is not dict
        ):
            return model

        validators = self._build_rule_validators(schema)
        if not validators:
            return model

        return create_model(
            model_name,
            __doc__=model.__doc__,
            __base__=model,
            __module__=__name__,
            __validators__=validators,
        )

    def _create_all_of_model(
        self,
        schema: Schema,
        /,
        *,
        model_name: str,
    ) -> type[BaseModel]:
        """Build the model for a schema declaring `allOf`.

        Object branches combine natively, as bases of one model. Every other branch, and the
        keywords beside `allOf`, are checked against the raw input by an `AllOf` applicator, while
        one model produces the value: the schema's own object model when it declares
        `properties`, the combined object branches when every branch is one, else the first
        branch. `not` and `if` / `then` / `else` are attached to that model too, so it carries
        every keyword of the schema wherever it is used.

        :param schema: Schema declaring `allOf`.
        :param model_name: Name for the generated model.
        :returns: Pydantic model class.
        """
        folded = self._fold_inline_branch(schema, model_name=model_name)
        if folded is not None:
            return folded

        branches = dict(enumerate(self._get_base_classes(schema, model_name=model_name)))
        assertions = self._value_assertions(schema)
        object_bases = {
            index: base for index, base in branches.items() if not issubclass(base, RootModel)
        }

        object_base_classes = _distinct_bases(object_bases.values())
        # The combined model keeps one `extra` setting, the last base's, so a branch closing its
        #  extra keys is also checked on its own: `allOf: [A, B]` with `A` closed accepted
        #  `{"a": 1, "c": 1}`.
        closed = {index for index, base in object_bases.items() if _is_closed(base)}
        shadowed = _shadowed_branches(object_bases, own=unwrap(schema.properties, default={}))
        only_objects: bool = len(object_bases) == len(branches) and (
            schema.type is MISSING or schema.type == DataType.OBJECT
        )

        if schema.properties is not MISSING and (schema.type == DataType.OBJECT or only_objects):
            model = self._create_object_model(
                schema,
                model_name=model_name,
                base_classes=object_base_classes or (BaseModel,),
            )

            checked = {
                index: base
                for index, base in branches.items()
                if index not in object_bases or index in closed or index in shadowed
            }

            return self._wrap_all_of(
                model,
                branches=checked,
                own=None,
                assertions=assertions,
            )

        if only_objects:
            model = self._combine_base_classes(object_base_classes, model_name=model_name)
            return self._wrap_all_of(
                model,
                branches={
                    index: branches[index]
                    for index in sorted(closed | shadowed)
                    if branches[index] is not model
                },
                own=self._own_keywords_annotation(schema, object_host=True),
                assertions=assertions,
            )

        first, *rest = branches
        return self._wrap_all_of(
            branches[first],
            branches={index: branches[index] for index in rest},
            own=self._own_keywords_annotation(schema, object_host=False),
            assertions=assertions,
        )

    def _fold_inline_branch(
        self,
        schema: Schema,
        /,
        *,
        model_name: str,
    ) -> type[BaseModel] | None:
        """Build `$ref` object branches and one inline object branch of `allOf` as one model.

        The inline branch's properties become fields of the model over the `$ref` bases, the way
        properties beside `allOf` do, so the branch is not built as a model of its own that a
        second class then combines. Only taken while no branch needs a check on its own: none
        closes its extra keys and no property name repeats across branches.

        :param schema: Schema declaring `allOf`.
        :param model_name: Name for the generated model.
        :returns: The model, or `None` when the schema takes the general path.
        """
        index = _inline_object_branch(schema)
        if index is None:
            return None

        all_of: list[Schema | Reference] = unwrap(schema.all_of, default=[])
        inline = cast("Schema", all_of[index])

        references = {
            other: branch for other, branch in enumerate(all_of) if isinstance(branch, Reference)
        }

        bases: dict[int, type[BaseModel]] = {}
        for other, reference in references.items():
            with self._track_path(f"allOf[{other}]", pointer=("allOf", str(other))):
                bases[other] = self._inherited_model(reference.ref)

        if any(
            issubclass(base, RootModel) or _is_closed(base) for base in bases.values()
        ) or _shadowed_branches(bases, own=unwrap(inline.properties, default={})):
            return None

        with self._track_path(f"allOf[{index}]", pointer=("allOf", str(index))):
            object_model = self._create_object_model(
                inline,
                model_name=model_name,
                base_classes=_distinct_bases(bases.values()) or (BaseModel,),
            )

            model = self._attach_rule_validators(
                object_model,
                schema=inline,
                model_name=model_name,
            )

        return self._wrap_all_of(
            model,
            branches={},
            own=self._own_keywords_annotation(schema, object_host=True),
            assertions=self._value_assertions(schema),
        )

    def _own_keywords_annotation(
        self,
        schema: Schema,
        /,
        *,
        object_host: bool,
    ) -> AnnotationType | None:
        """Build the annotation checking the validating keywords declared beside `allOf`.

        :param schema: Schema declaring `allOf`.
        :param object_host: Whether an object model produces the value, which makes the keywords
            object keywords whatever the schema's `type` says.
        :returns: The annotation, or `None` when no validating keyword sits beside `allOf`.
        """
        fields = _ALL_OF_OBJECT_HOST_FIELDS if object_host else _ALL_OF_OWN_FIELDS
        own = Schema().model_copy(update={name: getattr(schema, name) for name in fields})
        if own == Schema():
            return None

        if object_host:
            own = own.model_copy(update={"type": DataType.OBJECT})

        annotation = self._apply_format(self._schema_to_annotation(own), schema=own)
        return Annotated[annotation, Field(**build_field_kwargs(own, include_metadata=False))]

    def _wrap_all_of(
        self,
        model: type[BaseModel],
        /,
        *,
        branches: dict[int, type[BaseModel]],
        own: AnnotationType | None,
        assertions: list[ObjectApplicator],
    ) -> type[BaseModel]:
        """Attach an `AllOf` applicator checking the branches the model does not produce.

        :param model: The model producing the value.
        :param branches: `allOf` branch models keyed by their index.
        :param own: The annotation checking the keywords beside `allOf`, if any.
        :param assertions: The schema's `not` / `if` applicators.
        :returns: The model, wrapped when anything is left to check.
        """
        checked: dict[str, AnnotationType] = {
            f"`allOf[{index}]`": branch for index, branch in branches.items()
        }

        if own is not None:
            checked["the keywords beside `allOf`"] = own

        applicators: list[ObjectApplicator] = (
            [self._register(AllOf(branches=checked))] if checked else []
        )

        return self._wrap_object_applicators(model, applicators=[*applicators, *assertions])

    @staticmethod
    def _combine_base_classes(
        base_classes: tuple[type[BaseModel], ...],
        /,
        *,
        model_name: str,
    ) -> type[BaseModel]:
        """Combine `allOf` base classes into a single model.

        :param base_classes: Models generated from `allOf` sub-schemas.
        :param model_name: Name for the combined model.
        :returns: The single base as-is, or a new class inheriting all bases.
        """
        if len(base_classes) == 1:
            return base_classes[0]

        created_model = type(model_name, base_classes, {"__module__": __name__})
        return cast("type[BaseModel]", created_model)

    def _create_object_model(
        self,
        schema: Schema,
        /,
        *,
        model_name: str,
        base_classes: tuple[type[BaseModel], ...],
    ) -> type[BaseModel]:
        """Create a model with fields from an object schema.

        :param schema: Object schema to convert.
        :param model_name: Name for the generated model.
        :param base_classes: Base classes from `allOf` composition.
        :returns: Pydantic model class.
        """
        fields = self._build_fields(schema, base_classes=base_classes)
        model_config = self._build_model_config(schema)

        applicators = self._build_object_applicators(schema)
        object_keywords = _build_object_keywords(schema)

        if object_keywords is not None:
            applicators.append(object_keywords)

        # An `allOf` model attaches the schema's `not` / `if` itself, over the combined model.
        if schema.all_of is MISSING:
            applicators.extend(self._value_assertions(schema))

        # For some reason, `create_model` "accepts" `fields` values as `tuple[str, Any]`,
        #  when in reality it accepts `tuple[type, FieldInfo]`. Neither `mypy` nor `pyright` can
        #  match the `**fields` splat to a `create_model` overload.
        created_model = create_model(  # type: ignore[call-overload]  # pyright: ignore[reportCallIssue]
            model_name,
            __config__=model_config,
            __doc__=unwrap(schema.description, default=None),
            __base__=base_classes,
            __module__=__name__,
            **fields,  # pyright: ignore[reportArgumentType]
        )

        return self._wrap_object_applicators(
            cast("type[BaseModel]", created_model),
            applicators=applicators,
        )

    def _build_object_applicators(
        self,
        schema: Schema,
        /,
    ) -> list[ObjectApplicator]:
        """Collect the object-level applicators declared on an object schema.

        :param schema: Object schema to read keywords from.
        :returns: The `dependentSchemas` / `patternProperties` / `propertyNames` /
            `additionalProperties` applicators present on the schema (empty when none apply).
        """
        builders = (
            self._build_dependent_schemas(schema),
            self._build_pattern_properties(schema),
            self._build_property_names(schema),
            self._build_additional_properties(schema),
        )

        return [applicator for applicator in builders if applicator is not None]

    def _wrap_object_applicators(
        self,
        model: type[BaseModel],
        /,
        *,
        applicators: list[ObjectApplicator],
    ) -> type[BaseModel]:
        """Subclass an object model so its applicators validate and round-trip into JSON Schema.

        Each applicator runs as a `before` model validator on the raw mapping, and the subclass's
        `__get_pydantic_json_schema__` re-emits its keyword via `json_schema_keyword`. A
        `ForwardRef` subschema resolves lazily once `bind_namespace` runs, so both fire after
        binding.

        Why a *subclass* and not `Annotated[model, *applicators]`: object applicators apply to the
        whole object, so Pydantic must see them on the model itself. `to_model` returns this
        model as a class the caller instantiates (`User(...)` / `User.model_validate(...)`); an
        `Annotated[...]` is not a class and cannot be returned as the root model. A nested object
        (used as a field type) could instead carry the applicators as `Annotated` and skip the
        subclass, but subclassing covers root and nested through one path, and gives a rewrapped
        model's applicators a place to accumulate.

        :param model: The freshly built object model.
        :param applicators: Object applicators to attach (the model is returned as-is when empty).
        :returns: A subclass applying every applicator, or the model unchanged.
        """
        if not applicators:
            return model

        combined: tuple[ObjectApplicator, ...] = (*_model_applicators(model), *applicators)

        # A `__get_pydantic_core_schema__` override is reapplied where the model is a field type,
        #  so it ran three times there, also on a model instance, and a recursive `$ref` to the
        #  model resolved to the schema without it. A `before` model validator runs once per value.
        validators: dict[str, Any] = {
            f"_applicator_{next(_VALIDATOR_NUMBERS)}": _applicator_validator(applicator)
            for applicator in applicators
        }

        # Pydantic calls the hook positionally.
        def get_json_schema(  # noqa: PLR0917
            cls: type[BaseModel],
            schema: CoreSchema,
            handler: GetJsonSchemaHandler,
        ) -> JsonSchemaValue:
            json_schema = handler(schema)
            for applicator in _model_applicators(cls):
                json_schema = merge_keyword(
                    json_schema,
                    keyword=applicator.json_schema_keyword(handler),
                )
            return json_schema

        wrapped = type(
            model.__name__,
            (model,),
            {
                **validators,
                "__doc__": model.__doc__,
                "__get_pydantic_json_schema__": classmethod(get_json_schema),
                _APPLICATORS_ATTRIBUTE: combined,
                "__module__": __name__,
            },
        )

        return cast("type[BaseModel]", wrapped)

    def _build_dependent_schemas(
        self,
        schema: Schema,
        /,
    ) -> DependentSchemas | None:
        """Build the `dependentSchemas` applicator for an object model.

        Registers it so its `ForwardRef` subschemas (a dependent pointing at a `$ref`) are
        namespace-bound after the whole schema is converted.

        :param schema: Object schema.
        :returns: A `DependentSchemas` applicator, or `None` when `dependentSchemas` is absent.
        """
        if schema.dependent_schemas is MISSING:
            return None

        branches: dict[str, PythonType] = {}
        for trigger, sub_schema in schema.dependent_schemas.items():
            with self._track_path(
                f"dependentSchemas.{trigger}",
                pointer=("dependentSchemas", trigger),
            ):
                branches[trigger] = self._constrained_annotation(sub_schema)

        return self._register(DependentSchemas(branches=branches))

    def _build_pattern_properties(
        self,
        schema: Schema,
        /,
    ) -> PatternProperties | None:
        """Build the `patternProperties` applicator for an object model.

        Registers it so its `ForwardRef` subschemas (a pattern value pointing at a `$ref`) are
        namespace-bound after the whole schema is converted.

        :param schema: Object schema.
        :returns: A `PatternProperties` applicator, or `None` when `patternProperties` is absent.
        """
        if schema.pattern_properties is MISSING:
            return None

        branches: dict[str, PythonType] = {}
        for pattern, sub_schema in schema.pattern_properties.items():
            with self._track_path(
                f"patternProperties.{pattern}",
                pointer=("patternProperties", pattern),
            ):
                branches[pattern] = self._constrained_annotation(sub_schema)

        return self._register(PatternProperties(branches=branches))

    def _build_additional_properties(
        self,
        schema: Schema,
        /,
    ) -> AdditionalProperties | None:
        """Build the `additionalProperties` applicator where the host cannot express it.

        A model's `extra` setting sees every key, so it cannot leave out a key a pattern matches,
        and a model never checks its extra values; the host then allows extra keys and this checks
        the rest. A `dict[str, T]` host checks them itself, with `PatternKeys` beside patterns.

        :param schema: Object schema.
        :returns: An `AdditionalProperties` applicator, or `None` when the host expresses the
            keyword itself (a `dict[str, T]` host, or `false` with no `patternProperties`).
        """
        additional = schema.additional_properties
        if isinstance(additional, bool) or additional is MISSING:
            if additional is not False or schema.pattern_properties is MISSING:
                return None

            return self._register(
                AdditionalProperties(
                    declared=_declared_names(schema),
                    patterns=_pattern_names(schema),
                    forbidden=True,
                ),
            )

        if schema.properties is MISSING:
            return None

        with self._track_path("additionalProperties"):
            branch = self._constrained_annotation(additional)

        return self._register(
            AdditionalProperties(
                declared=_declared_names(schema),
                patterns=_pattern_names(schema),
                branch=branch,
            ),
        )

    def _build_property_names(
        self,
        schema: Schema,
        /,
    ) -> PropertyNames | None:
        """Build the `propertyNames` applicator for an object model.

        Registers it so its `ForwardRef` subschema (a `propertyNames` pointing at a `$ref`) is
        namespace-bound after the whole schema is converted.

        :param schema: Object schema.
        :returns: A `PropertyNames` applicator, or `None` when `propertyNames` is absent.
        """
        if schema.property_names is MISSING:
            return None

        with self._track_path("propertyNames"):
            branch = self._constrained_annotation(schema.property_names)

        return self._register(PropertyNames(branch=branch))

    def _build_defs_cache(
        self,
        schema: Schema,
        /,
    ) -> None:
        """Build defs cache from schema `$defs` field.

        :param schema: Schema to extract defs from.
        """
        defs = get_inline_defs(schema)

        # Every def is known before any is converted, so a `$ref` to a def declared later resolves.
        for ref, resolved in defs.items():
            self._defs_cache[ref] = resolved.schema
            self._def_names[ref] = resolved.name

        for ref, resolved in defs.items():
            with self._building_def(ref):
                self._convert_def(resolved)

        self._rebuild_def_models(defs)

    @contextmanager
    def _building_def(
        self,
        ref: Ref,
        /,
    ) -> Generator[None]:
        """Mark a def in progress for the duration of the block.

        A body that references a def still being built (a recursive / mutual `$ref`) defers to a
        `ForwardRef` instead of recursing forever. `_rebuild_def_models` binds those refs once
        every model exists.

        :param ref: The def being converted.
        """
        target = self._building_key(ref)
        self._building.add(target)

        try:
            yield
        finally:
            self._building.discard(target)

    def _building_key(self, ref: Ref, /) -> Ref:
        """Key a def by the definition holding its body, so an alias shares its target's mark."""
        name = self._def_names.get(ref)
        return ref if name is None else f"#/{DEFS_KEY}/{name}"

    def _is_building(self, ref: Ref, /) -> bool:
        """Tell whether the def a ref points at is still being built."""
        return self._building_key(ref) in self._building

    def _convert_def(self, resolved: ResolvedDef, /) -> None:
        """Convert a definition's body under its own `$defs/<name>` pointer.

        :param resolved: The definition to convert.
        """
        # A def is converted at the top of the document, so without its own pointer its nodes
        #  claim the root's pointers and a `ByPath` rule aimed at a root property also fires
        #  inside every same-named def property. An alias tracks under the name that declares
        #  the body, so a rule on the target covers the alias too.
        with self._track_path(
            f"{DEFS_KEY}.{resolved.name}",
            pointer=(DEFS_KEY, resolved.name),
        ):
            self._build_model(resolved.schema)

    def _rebuild_def_models(
        self,
        defs: dict[Ref, ResolvedDef],
        /,
    ) -> None:
        """Re-resolve `ForwardRef` annotations in def models.

        :param defs: Definitions whose models should be rebuilt.
        """
        forward_refs = self._get_forward_refs_namespace()
        for ref in defs:
            self._get_model(ref).model_rebuild(_types_namespace=forward_refs)

    def _get_forward_refs_namespace(self) -> dict[str, type[BaseModel]]:
        """Get namespace for forward reference resolution."""
        namespace: dict[str, type[BaseModel]] = {
            self._forward_name(ref): self._get_model(ref) for ref in self._defs_cache
        }

        # Pre-built ref models take precedence over generated ones.
        for ref, model in self._refs.items():
            namespace[self._forward_name(ref)] = model

        return namespace

    def _forward_name(self, ref: Ref, /) -> str:
        """Name the `ForwardRef` of a reference, unique within the document.

        `#/$defs/a-b` and `#/$defs/ab` sanitize alike, so the later one takes a numbered suffix
        and the namespace keeps both.

        :param ref: The reference.
        :returns: A Python identifier no other reference of the document has.
        """
        if ref not in self._forward_names:
            base: str = sanitize_identifier(ref)
            taken: set[str] = set(self._forward_names.values())

            name: str = base
            suffix: int = 2
            while name in taken:
                name = f"{base}_{suffix}"
                suffix += 1

            self._forward_names[ref] = name

        return self._forward_names[ref]

    def _get_model(
        self,
        ref: Ref,
        /,
    ) -> type[BaseModel]:
        """Get or generate Pydantic model for reference.

        :param ref: Reference path (e.g., "#/$defs/User").
        :returns: Pydantic model (from cache or generated).
        :raises SchemaReferenceError: If reference cannot be resolved.
        """
        if ref in self._refs:
            return self._refs[ref]

        if ref not in self._defs_cache:
            path_str = " -> ".join(self._resolution_path) if self._resolution_path else "root"
            msg = f"Cannot resolve reference `{ref}` at path: `{path_str}`"
            raise SchemaReferenceError(
                message=msg,
                path=self._resolution_path.copy(),
            )

        # `_build_model` handles model caching. A definition converts under its own
        #  `$defs/<name>` pointer whichever `$ref` asks for it, so a path-scoped cache still keeps
        #  one model per definition and every `$ref` resolves to that same class.
        schema = self._defs_cache[ref]
        with self._building_def(ref), self._pinned_pointer((DEFS_KEY, self._def_names[ref])):
            return self._build_model(schema)

    def _get_base_classes(
        self,
        schema: Schema,
        /,
        *,
        model_name: str,
    ) -> tuple[type[BaseModel], ...]:
        """Get base classes from `allOf` composition.

        :param schema: Schema to extract base classes from.
        :param model_name: Name of the `allOf` model, which an untitled branch is named after.
        :returns: Tuple of base classes.
        """
        all_of: list[Schema | Reference] = unwrap(schema.all_of, default=[])
        base_models: list[type[BaseModel]] = []
        for index, sub_schema in enumerate(all_of):
            # The first branch may produce the value, so it keeps the `allOf` model's name; the
            #  others would all dump as `Model` under mangled `$defs` keys.
            branch_name = f"{model_name}AllOf{index}" if index else model_name
            with self._track_path(f"allOf[{index}]", pointer=("allOf", str(index))):
                base_models.append(self._all_of_branch_model(sub_schema, model_name=branch_name))

        return tuple(base_models)

    def _all_of_branch_model(
        self,
        sub_schema: Schema | Reference,
        /,
        *,
        model_name: str,
    ) -> type[BaseModel]:
        """Convert one `allOf` branch to a model.

        :param sub_schema: The branch schema or reference.
        :param model_name: Name for an untitled inline branch.
        :returns: The branch model.
        :raises SchemaReferenceError: If the branch inherits from the definition it sits in.
        """
        if isinstance(sub_schema, Reference):
            return self._inherited_model(sub_schema.ref)

        return self._build_model(
            sub_schema,
            model_name=None if sub_schema.title is not MISSING else model_name,
        )

    def _inherited_model(
        self,
        ref: Ref,
        /,
    ) -> type[BaseModel]:
        """Get the model an `allOf` branch inherits from.

        :param ref: Reference the branch points at.
        :returns: The referenced model.
        :raises SchemaReferenceError: If the definition inherits from itself, directly or through
            other `allOf` branches.
        """
        key = self._building_key(ref)
        if key in self._inheriting:
            path_str = " -> ".join(self._resolution_path)
            msg = f"Cannot inherit from `{ref}` inside its own definition at path: `{path_str}`"
            raise SchemaReferenceError(
                message=msg,
                path=self._resolution_path.copy(),
            )

        self._inheriting.add(key)

        try:
            return self._get_model(ref)
        finally:
            self._inheriting.discard(key)

    def _create_root_model(
        self,
        schema: Schema,
        /,
        *,
        model_name: str,
    ) -> type[BaseModel]:
        """Create `RootModel` wrapping the schema's value annotation.

        :param schema: Schema describing the root value.
        :param model_name: Name for the generated model.
        :returns: `RootModel` subclass.
        """
        field = self._schema_to_field(schema, field_kind=FieldKind.ROOT)

        created_model = type(
            model_name,
            (RootModel,),
            {
                _ROOT_FIELD: field,
                "__annotations__": {_ROOT_FIELD: field.annotation},
                "__module__": __name__,
            },
        )

        return cast("type[BaseModel]", created_model)

    def _build_fields(
        self,
        schema: Schema,
        /,
        *,
        base_classes: tuple[type[BaseModel], ...],
    ) -> dict[str, tuple[Any, FieldInfo]]:
        """Build Pydantic fields from schema properties, keyed by field name.

        A property renamed by `_field_name` carries its name as `alias`, so it validates and dumps
        under it, and one an `allOf` base already declares keeps that base's field name, so it
        overrides it.
        """
        fields: dict[str, tuple[Any, FieldInfo]] = {}

        properties: dict[str, Reference | Schema] = unwrap(schema.properties, default={})
        required_names: list[str] = unwrap(schema.required, default=[])
        inherited: dict[str, str] = {
            field.alias or name: name
            for base in base_classes
            for name, field in base.model_fields.items()
        }

        taken: set[str] = {*properties, *inherited.values()}
        renamed: set[str] = {name for alias, name in inherited.items() if alias != name}

        for property_name, field_schema in properties.items():
            field_name: str = inherited.get(property_name) or _field_name(
                property_name,
                taken=taken,
                renamed=renamed,
            )

            field_kind = (
                FieldKind.REQUIRED if property_name in required_names else FieldKind.OPTIONAL
            )

            with self._track_path(
                f"properties.{property_name}",
                pointer=("properties", property_name),
            ):
                field = self._property_field(
                    field_schema,
                    field_kind=field_kind,
                    alias=None if field_name == property_name else property_name,
                )

            fields[field_name] = (field.annotation, field)

        return fields

    def _property_field(
        self,
        field_schema: Reference | Schema,
        /,
        *,
        field_kind: FieldKind,
        alias: str | None,
    ) -> FieldInfo:
        """Convert one `properties` entry to a field.

        A `$ref` field takes the metadata of its definition, under the annotations beside the
        `$ref`; a field whose first `allOf` branch is a `$ref` takes from that definition the
        metadata it does not set itself.
        """
        if not isinstance(field_schema, Reference):
            return self._schema_to_field(
                field_schema,
                field_kind=field_kind,
                metadata_fallback=self._first_branch_definition(field_schema),
                alias=alias,
            )

        annotations: dict[str, Any] = {
            key: value
            for key, value in (field_schema.model_extra or {}).items()
            if key in ANNOTATION_KEYWORDS
        }
        # A local `$ref` carries its own field metadata in `$defs`; an unknown ref (external /
        #  pre-built) contributes none, so fall back to an empty schema.
        return self._schema_to_field(
            self._defs_cache.get(field_schema.ref, Schema()).model_copy(update=annotations),
            field_kind=field_kind,
            annotation=self._reference_annotation(field_schema),
            alias=alias,
        )

    def _first_branch_definition(self, schema: Schema, /) -> Schema | None:
        branches: list[Schema | Reference] = unwrap(schema.all_of, default=[])
        if not branches or not isinstance(branches[0], Reference):
            return None

        return self._defs_cache.get(branches[0].ref)

    def _format_type(self, schema: Schema, /) -> AnnotationType | None:
        """Look up the `formats` entry for the schema's `format`.

        :param schema: Schema to check for `format`.
        :returns: The entry, unwrapped when it is a PEP 695 alias, or `None` without one.
        """
        if schema.format is MISSING or schema.format not in self._formats:
            return None

        # Built-in format types (`Email`, `UUID`, ...) are PEP 695 `type` aliases, i.e.
        #  `TypeAliasType`. Unwrap to the actual `Annotated` / class they alias so the field
        #  annotation stays clean (`str`, `uuid.UUID`) instead of the alias wrapper.
        return unwrap_type_alias(self._formats[schema.format])

    def _apply_format(
        self,
        annotation: AnnotationType,
        /,
        *,
        schema: Schema,
    ) -> AnnotationType:
        """Apply the registered format type for the schema's `format`, if any.

        A `formats` entry is a Pydantic type that defines how the format is validated; the
        caller keeps full control over *when* validation runs by choosing the wrapper inside
        the type (e.g. `AfterValidator` vs `BeforeValidator`):
        - PEP 695 `type` aliases (the built-in format types): unwrapped to the underlying
          `Annotated` / type they alias, then handled like the cases below.
        - `Annotated` types: used directly as the field annotation (replaces the original).
        - Type classes: used directly as the field annotation (replaces the original).

        The replaced annotation's `not`, `if` and type-gated keyword applicators stay on it.

        :param annotation: Original annotation.
        :param schema: Schema to check for `format`.
        :returns: The format type's annotation when a matching entry exists, else `annotation`.
        :raises SchemaConversionError: If the matching `formats` entry is not a type or
            `Annotated` type.
        """
        format_type = self._format_type(schema)
        if format_type is None:
            return annotation

        # mypy misreads `get_origin` of an `Any` alias; see `PythonType` in `converters/_utils.py`.
        if get_origin(format_type) is not Annotated and not isinstance(format_type, type):  # type: ignore[comparison-overlap]
            msg = (
                f"`formats[{schema.format!r}]` must be a type or `Annotated` type, "
                f"got `{format_type!r}`"
            )

            raise SchemaConversionError(msg)

        kept: list[Applicator] = []
        # mypy misreads `get_origin` of an `Any` alias; see `PythonType` in `converters/_utils.py`.
        if get_origin(annotation) is Annotated:  # type: ignore[comparison-overlap]
            kept = [
                item for item in get_args(annotation)[1:] if isinstance(item, _FORMAT_KEPT_METADATA)
            ]

        if not kept:
            return format_type

        return cast("AnnotationType", Annotated[format_type, *kept])

    def _current_pointer(self) -> str:
        """Build the current node's canonical JSON Pointer from the tracked tokens.

        Each token is one pointer level, escaped per RFC 6901 on the way out. The root schema
        (no tokens) is `/`.

        :returns: Canonical pointer like `/properties/created`, or `/` at the root.
        """
        if not self._pointer_tokens:
            return "/"

        return "/" + "/".join(escape_pointer_token(token) for token in self._pointer_tokens)

    def _apply_rules(
        self,
        annotation: AnnotationType,
        /,
        *,
        schema: Schema,
    ) -> AnnotationType:
        """Wrap the annotation with every matching annotation-action rule's Pydantic metadata.

        Each matcher is tested against the core `annotation` (the same value for all rules), and
        matching annotation actions are layered as nested `Annotated` metadata in rule order;
        Pydantic flattens `Annotated[Annotated[T, a], b]` to `Annotated[T, a, b]`. Model actions
        are skipped here; they attach to the object model's class (see `_build_rule_validators`).

        :param annotation: The node's core annotation (after format substitution).
        :param schema: The node's schema.
        :returns: The annotation, wrapped when any annotation-action rule matches, else unchanged.
        """
        if not self._rules:
            return annotation

        # A matcher sees the type the node holds, under the converter's own keyword checks, so a
        #  `not` or a `uniqueItems` beside the type does not hide the node from `ByType`.
        context = MatchContext(
            schema=schema,
            annotation=strip_converter_metadata(annotation, kept=self._kept_metadata),
            path=self._current_pointer(),
        )

        result: AnnotationType = annotation
        for rule in self._rules:
            if isinstance(rule.action, AnnotationAction) and rule.matcher.matches(context):
                metadata = rule.action.metadata()
                self._kept_metadata[id(metadata)] = metadata
                result = Annotated[result, metadata]
        return result

    def _child_annotation(
        self,
        schema: Schema | Reference,
        /,
    ) -> AnnotationType:
        """Convert an inline child schema, applying rules at the child's own path.

        For the two child nodes that never become a field or a validated branch of their own (a
        homogeneous `items` element and a schema-valued `additionalProperties` value), plain
        `_schema_to_annotation` is the whole conversion, so `format` substitution and rules have
        nowhere else to attach. Both run here in the same order as everywhere else (format first,
        so a rule matches the substituted annotation). A `Reference` child carries no schema of
        its own to match against, so it is returned as is (same rule as `_constrained_annotation`).

        :param schema: The child schema (or reference).
        :returns: The child's annotation, with its format substituted and every matching rule
            wrapped around it.
        """
        annotation = self._schema_to_annotation(schema)
        if isinstance(schema, Reference):
            return annotation

        annotation = self._apply_format(annotation, schema=schema)
        return self._apply_rules(annotation, schema=schema)

    def _build_rule_validators(
        self,
        schema: Schema,
        /,
    ) -> dict[str, PythonType]:
        """Collect the `model_validator`s from model-action rules matching this object node.

        Model actions attach a whole-object validator to the model's class, so they are applied
        here (at object-model construction), not at the annotation sites `_apply_rules` handles.
        The match context is a model node with no resolved annotation (the class does not exist
        yet), which `ByType` never matches, so model actions pair with `ByPath` / `ByFunc`.

        :param schema: The object schema being turned into a model.
        :returns: A `create_model(__validators__=...)` mapping (empty when no model rule matches).
        """
        if not self._rules:
            return {}

        context = MatchContext(
            schema=schema,
            annotation=None,
            path=self._current_pointer(),
            is_model=True,
        )

        validators: dict[str, PythonType] = {}
        for index, rule in enumerate(self._rules):
            if isinstance(rule.action, ModelAction) and rule.matcher.matches(context):
                key = f"_rule_validator_{self._converter_number}_{index}"
                validators[key] = rule.action.validator()
        return validators

    @staticmethod
    def _build_model_config(
        schema: Schema,
        /,
    ) -> ConfigDict:
        """Build model config from schema."""
        # A renamed field carries its property name as `alias`, which the dump and
        #  `model_json_schema` use. The renamed `model_validate_` would still warn under the
        #  default `protected_namespaces`, a prefix match against `model_validate`.
        #  https://github.com/pydantic/pydantic/blob/ea492e04654ab7f7a1f9287ea912419452ead4dd/pydantic/_internal/_config.py#L293
        config: ConfigDict = {"serialize_by_alias": True, "protected_namespaces": ()}

        # Beside `patternProperties`, `false` still lets matched keys through, which `extra` cannot
        #  say, so `AdditionalProperties` rejects the rest.
        if schema.additional_properties is False and schema.pattern_properties is MISSING:
            config["extra"] = "forbid"
        else:
            config["extra"] = "allow"

        return config

    def _schema_to_field(
        self,
        schema: Schema,
        /,
        *,
        field_kind: FieldKind,
        annotation: AnnotationType | None = None,
        metadata_fallback: Schema | None = None,
        alias: str | None = None,
    ) -> FieldInfo:
        """Convert schema to Pydantic FieldInfo.

        :param schema: Schema to convert.
        :param field_kind: `required` / `optional` object property, or `root` model value.
        :param annotation: Pre-computed annotation: the model a `$ref` resolves to, which checks
            the definition's constraints itself, so the field takes only its metadata.
        :param metadata_fallback: Schema whose field metadata applies where `schema` sets none.
        :param alias: Property name of a field named otherwise.
        :returns: Pydantic FieldInfo.
        """
        if annotation is None:
            valid_annotation: AnnotationType = self._schema_to_annotation(schema)
        else:
            valid_annotation = annotation

        valid_annotation = self._apply_format(valid_annotation, schema=schema)
        valid_annotation = self._apply_rules(valid_annotation, schema=schema)

        default = get_field_default(schema, field_kind=field_kind)
        if default is MISSING and metadata_fallback is not None:
            default = get_field_default(metadata_fallback, field_kind=field_kind)

        # `MISSING` must be part of the annotation for Pydantic to accept it as default.
        if default is MISSING:
            valid_annotation = valid_annotation | MISSING

        kwargs = build_field_kwargs(schema, include_constraints=annotation is None)
        if metadata_fallback is not None:
            kwargs = build_field_kwargs(metadata_fallback, include_constraints=False) | kwargs

        return FieldInfo(
            annotation=valid_annotation,
            default=default,
            # `FieldInfo` itself, unlike `Field()`, leaves both aliases unset for a bare `alias`.
            #  `FieldInfo(alias="_id").validation_alias` prints `None`, and `{"_id": "v"}` fails
            #  as `missing`.
            alias=alias,
            validation_alias=alias,
            serialization_alias=alias,
            **kwargs,
        )

    def _union_args(
        self,
        union_schemas: list[Schema | Reference],
        /,
        *,
        kind: Literal["anyOf", "oneOf"],
    ) -> list[type | ForwardRef]:
        """Convert union sub-schemas to annotations, baking in each branch's constraints.

        Branches go through `_constrained_annotation` (not plain `_schema_to_annotation`), so a
        branch's own field-level constraints (`minimum`, `maxLength`, `pattern`, ...) are enforced
        instead of being dropped; otherwise a constraint-only branch collapses to `Any`.

        :param union_schemas: Sub-schemas of an `anyOf` / `oneOf` composition.
        :param kind: Composition keyword for path tracking (`anyOf` or `oneOf`).
        :returns: Annotations for every sub-schema.
        """
        union_args: list[type | ForwardRef] = []
        for index, sub_schema in enumerate(union_schemas):
            with self._track_path(f"{kind}[{index}]", pointer=(kind, str(index))):
                union_args.append(self._constrained_annotation(sub_schema, union_branch=True))
        return union_args

    def _schema_to_annotation(
        self,
        schema: Schema | Reference,
        /,
    ) -> type | ForwardRef:
        """Convert schema to Python type annotation.

        :param schema: Schema to convert.
        :returns: Type annotation.
        """
        if isinstance(schema, Reference):
            return self._reference_annotation(schema)

        # `enum` / `const` -> `Literal`:
        if schema.enum is not MISSING or schema.const is not MISSING:
            annotation: type | ForwardRef = self._literal_annotation(schema)
            composition_annotation: type | None = None
            object_host: bool = False
        else:
            # `anyOf` / `oneOf` / `allOf` -> union or nested model; else `type` (or `Any`).
            composition_annotation = self._composition_annotation(schema)
            annotation = (
                composition_annotation
                if composition_annotation is not None
                else self._type_annotation(schema)
            )

            object_host = composition_annotation is None and schema.type == DataType.OBJECT

        # `not` and `if` / `then` / `else` are checked against the raw value before the host type,
        #  attached as `Annotated` wrap-validator metadata. An object model built for this schema
        #  carries them itself, behind its model actions. A one-branch `anyOf` collapses to the
        #  branch's model, which carries the branch's assertions only.
        own_model: bool = composition_annotation is None and _is_object_model(annotation)
        if produces_all_of_model(schema) or own_model:
            return annotation

        for assertion in self._value_assertions(schema):
            annotation = cast("type", Annotated[annotation, assertion])

        # Outside the assertions, or `not` / `if` dump the gated keywords into their subschema.
        for data_type, branch_schema in unpinned_keywords(schema).items():
            type_gate = self._build_type_gate(branch_schema, data_type=data_type)
            annotation = cast("type", Annotated[annotation, type_gate])

        # Only the object conversion carries the object keywords; any other host (no `type`, a
        #  `type` list, a composition, `enum`) checks object instances through `IfObject`.
        if not object_host and _declares_object_keyword(schema):
            annotation = cast("type", Annotated[annotation, self._build_object_gate(schema)])

        return annotation

    def _build_object_gate(
        self,
        schema: Schema,
        /,
    ) -> IfObject:
        """Build the gate checking the object keywords on object instances only.

        :param schema: Schema setting at least one object keyword.
        :returns: An `IfObject` validator over the object keywords, registered for namespace
            binding.
        """
        keywords: dict[str, Any] = {
            name: getattr(schema, name)
            for name in _OBJECT_KEYWORDS
            if getattr(schema, name) is not MISSING
        }

        # The gate is the node's object half, so a rule matching the node's title or custom keys
        #  still finds the model it builds.
        annotations: dict[str, Any] = {
            name: getattr(schema, name)
            for name in ANNOTATION_KEYWORDS
            if getattr(schema, name) is not MISSING
        }

        object_schema = Schema().model_copy(
            update={
                **(schema.model_extra or {}),
                **annotations,
                **keywords,
                "type": DataType.OBJECT,
            },
        )

        return self._register(IfObject(branch=self._object_annotation(object_schema)))

    def _build_type_gate(
        self,
        branch_schema: Schema,
        /,
        *,
        data_type: DataType,
    ) -> IfType:
        """Build the gate checking one keyword family on instances of its type only.

        :param branch_schema: The family's keywords, typed to the family.
        :param data_type: The family's type.
        :returns: An `IfType` validator for the family, registered for namespace binding.
        """
        field = Field(**build_field_kwargs(branch_schema, include_metadata=False))
        branch: AnnotationType = Annotated[self._schema_to_annotation(branch_schema), field]

        # A `float` rounds an `int` past 2**53 and rejects one past its range; a `Decimal` holds it
        #  exactly and takes a fractional bound, which an `int` bound refuses.
        integer_branch: AnnotationType | None = None
        integer_precision_margin: int = 0
        if data_type == DataType.NUMBER:
            integer_branch = Annotated[Decimal, field]
            integer_precision_margin = _quotient_margin(branch_schema)

        type_gate = IfType(
            data_type=data_type,
            branch=branch,
            integer_branch=integer_branch,
            integer_precision_margin=integer_precision_margin,
        )

        return self._register(type_gate)

    def _apply_sibling_type(
        self,
        annotation: type,
        /,
        *,
        schema: Schema,
    ) -> type:
        """Enforce a `type` declared alongside `anyOf` / `oneOf` / `allOf`.

        JSON Schema applies all keywords conjunctively, so a value must satisfy both the
        composition and the sibling `type`. Pydantic has no intersection type, so the sibling
        `type` runs as a `before`-validator over the composition union; without this the `type`
        is silently dropped and the union accepts values of any type.

        :param annotation: The composition annotation (union / nested model).
        :param schema: The schema carrying both a composition keyword and a possible `type`.
        :returns: The annotation, wrapped to also enforce the sibling `type` when one is present.
        """
        if schema.type is MISSING:
            return annotation

        adapter: TypeAdapter[PythonType] = TypeAdapter(self._host_type_guard(schema.type))

        def _check(value: PythonType) -> PythonType:
            adapter.validate_python(value)
            return value

        return cast("type", Annotated[annotation, KeywordBefore(_check)])

    @staticmethod
    def _host_type_guard(
        sibling_type: DataType | list[DataType],
        /,
    ) -> type:
        """Map a `type` to a plain JSON-type guard.

        This only checks the value's JSON type: it builds no nested model and attaches no array
        applicators, so it serves a sibling `type` guarding a value the composition already
        shaped, and a `type` that `_type_annotation` builds no model for.

        :param sibling_type: The schema's `type` (single `DataType` or a list).
        :returns: A type (or union of types) to validate the value's JSON type against.
        """
        if isinstance(sibling_type, DataType):
            return _DATA_TYPE_ANNOTATION_MAPPING[sibling_type]

        union_args = [_DATA_TYPE_ANNOTATION_MAPPING[data_type] for data_type in sibling_type]
        return make_union(union_args)

    def _constrained_annotation(
        self,
        schema: Schema | Reference,
        /,
        *,
        union_branch: bool = False,
    ) -> AnnotationType:
        """Build a subschema annotation with field-level constraints baked in.

        The applicators (`Not`, `Contains`, `PrefixItems`, `IfThenElse`, `DependentSchemas`)
        validate values against subschemas via a `TypeAdapter`. Plain `_schema_to_annotation` omits
        constraints that the converter normally applies through `FieldInfo` (`minimum`, `maxLength`,
        `pattern`, `multipleOf`, ...), so they are re-applied here as `Annotated` `Field` metadata.

        :param schema: The subschema (or reference) to convert.
        :param union_branch: `True` for `anyOf` / `oneOf` branches: drop non-validating metadata
            (`title` / `description` / `examples`, which would leak into the dumped union).
        :returns: The annotation, wrapped with `Field(...)` when it carries field-level constraints.
        """
        annotation = self._schema_to_annotation(schema)
        if isinstance(schema, Reference):
            return annotation

        annotation = self._apply_format(annotation, schema=schema)
        annotation = self._apply_rules(annotation, schema=schema)
        kwargs = build_field_kwargs(schema, include_metadata=not union_branch)

        if kwargs:
            annotation = cast("type", Annotated[annotation, Field(**kwargs)])
        return annotation

    def _build_not(
        self,
        not_schema: Schema | Reference,
        /,
    ) -> Not:
        """Build the `not` validator, registering it for namespace binding.

        :param not_schema: The schema's `not` subschema.
        :returns: A `Not` validator for the subschema.
        """
        with self._track_path("not"):
            branch = self._constrained_annotation(not_schema)

        return self._register(Not(branch=branch))

    def _build_conditional(
        self,
        schema: Schema,
        /,
    ) -> IfThenElse | None:
        """Build the `if` / `then` / `else` validator, registering it for namespace binding.

        :param schema: Schema to inspect.
        :returns: An `IfThenElse` validator for the subschemas, or `None` unless `if` is present
            together with `then` and/or `else`.
        """
        if schema.if_ is MISSING or (schema.then is MISSING and schema.else_ is MISSING):
            return None

        with self._track_path("if"):
            if_branch = self._constrained_annotation(schema.if_)

        then_branch: AnnotationType | None = None
        if schema.then is not MISSING:
            with self._track_path("then"):
                then_branch = self._constrained_annotation(schema.then)

        else_branch: AnnotationType | None = None
        if schema.else_ is not MISSING:
            with self._track_path("else"):
                else_branch = self._constrained_annotation(schema.else_)

        return self._register(
            IfThenElse(
                if_branch=if_branch,
                then_branch=then_branch,
                else_branch=else_branch,
            )
        )

    def _reference_annotation(
        self,
        reference: Reference,
        /,
    ) -> type | ForwardRef:
        """Resolve a reference to a model, or defer it via `ForwardRef`.

        :param reference: Reference to resolve.
        :returns: Resolved model or `ForwardRef` for later resolution.
        """
        # A ref to a def whose model is still being built (a recursive or mutual `$ref`)
        #  must defer: returning its half-built model would recurse forever. The `ForwardRef`
        #  is bound once every def model exists (`_rebuild_def_models` / `_bind_forward_refs`).
        if self._must_defer(reference.ref):
            return ForwardRef(self._forward_name(reference.ref))

        return self._get_model(reference.ref)

    def _must_defer(self, ref: Ref, /) -> bool:
        """Tell whether a def, or one it inherits from through `allOf`, is still being built.

        Building a def that inherits from a half-built one would build that base a second time,
        so the def and every other `$ref` to that base would hold two different classes. Deferred
        to a `ForwardRef`, it is built later by the defs loop, once its base exists.

        :param ref: The def a field `$ref` points at.
        :returns: Whether the def, or one of its `allOf` bases at any depth, is mid-build.
        """
        bases: set[Ref] = {ref}
        pending: list[Ref] = [ref]
        while pending:
            schema = self._defs_cache.get(pending.pop())
            found = set() if schema is None else _all_of_refs(schema) - bases
            bases |= found
            pending.extend(found)

        return any(self._is_building(base) for base in bases)

    @staticmethod
    def _literal_annotation(
        schema: Schema,
        /,
    ) -> type:
        """Convert `enum` / `const` to a `Literal` annotation.

        :param schema: Schema with `enum` or `const` set.
        :returns: `Literal` annotation.
        """
        values = schema.enum if schema.enum is not MISSING else (schema.const,)

        # An empty `enum` has no valid value; `Literal[()]` makes Pydantic raise a bare
        #  `AssertionError` deep in schema generation, so reject it with a library error instead.
        if not values:
            msg: str = "`enum` must contain at least one value"
            raise SchemaConversionError(msg)

        literal_type = Literal[tuple(values)]  # type: ignore[valid-type]
        return cast("type", literal_type)

    def _composition_annotation(
        self,
        schema: Schema,
        /,
    ) -> type | None:
        """Convert `anyOf` / `oneOf` / `allOf` composition to an annotation.

        A `type` declared alongside the composition is enforced too, since JSON Schema applies all
        keywords conjunctively (see `_apply_sibling_type`).

        :param schema: Schema to convert.
        :returns: Annotation, or `None` if the schema has no composition keyword.
        """
        # `anyOf` -> `Union`:
        if schema.any_of is not MISSING:
            annotation: type = make_union(self._union_args(schema.any_of, kind="anyOf"))
        # `oneOf` -> discriminated union or exactly-one-branch validation:
        elif schema.one_of is not MISSING:
            annotation = self._one_of_annotation(schema.one_of)
        # `allOf` -> nested model:
        elif schema.all_of is not MISSING:
            annotation = self._all_of_annotation(schema)
        else:
            return None

        return self._apply_sibling_type(annotation, schema=schema)

    def _all_of_annotation(
        self,
        schema: Schema,
        /,
    ) -> type:
        """Convert an `allOf` composition in a field to an annotation.

        A first branch referring to a def still being built has no model to inherit from yet, so
        its `ForwardRef` produces the value and the rest of the schema checks the raw input.

        :param schema: Schema declaring `allOf`.
        :returns: The nested model, or the `ForwardRef` checked by the rest of the schema.
        """
        producer, *rest = unwrap(schema.all_of, default=[])
        if not isinstance(producer, Reference) or not self._must_defer(producer.ref):
            return self._build_model(schema)

        remainder = schema.model_copy(update={"all_of": rest or MISSING})
        # A bound beside the `$ref` is a field constraint, not part of the annotation, so
        #  `{"$ref": "#/$defs/N", "minimum": 2}` inside `N` accepted `1`.
        remainder_annotation: AnnotationType = Annotated[
            self._schema_to_annotation(remainder),
            Field(**build_field_kwargs(remainder, include_metadata=False)),
        ]

        adapter: TypeAdapter[PythonType] = TypeAdapter(remainder_annotation)

        def _check(value: PythonType) -> PythonType:
            adapter.validate_python(value)
            return value

        annotation = ForwardRef(self._forward_name(producer.ref))
        return cast("type", Annotated[annotation, KeywordBefore(_check)])

    def _one_of_annotation(
        self,
        one_of_schemas: list[Schema | Reference],
        /,
    ) -> type:
        """Convert a `oneOf` composition to an annotation.

        When all branches are object schemas tagged by a shared discriminator
        property, the union maps to a native Pydantic discriminated (tagged) union
        via `Field(discriminator=...)`:
        Pydantic routes to a single branch by the tag value instead of probing
        every branch, which is faster and yields branch-specific errors.

        Otherwise it falls back to the `OneOf` wrap-validator,
        which enforces exactly-one-branch semantics by probing.

        :param one_of_schemas: Sub-schemas of the `oneOf` composition.
        :returns: Discriminated `Union` annotation or `OneOf`-wrapped union.
        """
        union_args = self._union_args(one_of_schemas, kind="oneOf")
        discriminator = discriminator_property(one_of_schemas, defs_cache=self._defs_cache)

        tag_field = (
            None
            if discriminator is None
            else _tag_field_name(
                zip(union_args, one_of_schemas, strict=True),
                tag=discriminator,
                defs_cache=self._defs_cache,
            )
        )

        if tag_field is not None and len(union_args) >= _MIN_DISCRIMINATED_MEMBERS:
            discriminated = Annotated[make_union(union_args), Field(discriminator=tag_field)]  # type: ignore[valid-type]
            return cast("type", discriminated)

        one_of_validator = self._register(OneOf(branches=union_args))
        return cast("type", one_of_validator.as_annotation())

    def _type_annotation(
        self,
        schema: Schema,
        /,
    ) -> type:
        """Convert the `type` keyword to a Python type annotation.

        :param schema: Schema to convert.
        :returns: Type annotation (`Any` when `type` is absent).
        """
        if schema.type == DataType.ARRAY:
            return self._array_annotation(schema)

        if schema.type == DataType.OBJECT:
            return self._object_annotation(schema)

        if schema.type is not MISSING:
            return self._host_type_guard(schema.type)

        # `Any` is a valid annotation but is not a `type`, so `pyright` rejects it under the
        #  `-> type` return; the same `Any`-as-annotation pattern recurs below for `item_type`.
        return Any  # pyright: ignore[reportReturnType]

    def _array_annotation(
        self,
        schema: Schema,
        /,
    ) -> type:
        """Convert an array schema to a `list` annotation, applying array constraints.

        :param schema: Array schema to convert.
        :returns: `list[...]` annotation, wrapped with array constraint metadata when set.
        """
        # With `prefixItems`, element types are positional, so the base stays `list[Any]` and
        #  `PrefixItems` validates each position (including the `items` tail). Without it, `items`
        #  is the homogeneous element type.
        prefix_items = self._build_prefix_items(schema)

        item_type: type | ForwardRef = Any  # pyright: ignore[reportAssignmentType]
        if prefix_items is None and schema.items is not MISSING:
            with self._track_path("items"):
                item_type = self._child_annotation(schema.items)
        list_annotation = list[item_type]  # type: ignore[valid-type]

        # `uniqueItems` runs before `PrefixItems`, so it compares the items as the input gave
        #  them. `PrefixItems` coerces each position by its own type: after it, a `date` string
        #  and the same string would differ, and two distinct integers past 2**53 at `number`
        #  positions would become one float.
        metadata: list[PythonType] = array_metadata(schema)
        if prefix_items is not None:
            metadata.append(prefix_items)
        contains = self._build_contains(schema)
        if contains is not None:
            metadata.append(contains)

        return annotate(list_annotation, metadata=metadata)

    def _build_prefix_items(
        self,
        schema: Schema,
        /,
    ) -> PrefixItems | None:
        """Build the `prefixItems` positional validator for an array.

        Registers the validator so its `ForwardRef` subschemas (a prefix / tail pointing at a
        `$ref`) are namespace-bound after the whole schema is converted.

        :param schema: Array schema.
        :returns: A `PrefixItems` validator, or `None` when `prefixItems` is absent.
        """
        if schema.prefix_items is MISSING:
            return None

        prefixes: list[PythonType] = []
        for index, sub_schema in enumerate(schema.prefix_items):
            with self._track_path(f"prefixItems[{index}]", pointer=("prefixItems", str(index))):
                prefixes.append(self._constrained_annotation(sub_schema))

        tail: PythonType | None = None
        if schema.items is not MISSING:
            with self._track_path("items"):
                tail = self._constrained_annotation(schema.items)

        return self._register(
            PrefixItems(
                prefixes=prefixes,
                tail=tail,
            )
        )

    def _build_contains(
        self,
        schema: Schema,
        /,
    ) -> Contains | None:
        """Build the `contains` / `minContains` / `maxContains` validator for an array.

        Registers the validator so its `ForwardRef` subschema (a `contains` pointing at a
        `$ref`) is namespace-bound after the whole schema is converted.

        :param schema: Array schema.
        :returns: A `Contains` validator, or `None` when `contains` is absent.
        """
        if schema.contains is MISSING:
            return None

        with self._track_path("contains"):
            branch = self._constrained_annotation(schema.contains)

        # `minContains` defaults to 1; `maxContains` is unbounded when absent.
        min_contains = unwrap(schema.min_contains, default=1)
        max_contains = unwrap(schema.max_contains, default=None)

        return self._register(
            Contains(
                branch=branch,
                min_contains=min_contains,
                max_contains=max_contains,
            )
        )

    def _object_annotation(
        self,
        schema: Schema,
        /,
    ) -> type:
        """Convert an object schema to a model or typed dict annotation.

        :param schema: Object schema to convert.
        :returns: Generated model or `dict[str, ...]` annotation.
        """
        if schema.properties is not MISSING:
            return self._build_model(schema)

        if isinstance(schema.additional_properties, (Schema, Reference)):
            with self._track_path("additionalProperties"):
                value_annotation = self._child_annotation(schema.additional_properties)

            dict_annotation = dict[str, value_annotation]  # type: ignore[valid-type]
            return self._object_dict_annotation(dict_annotation, schema=schema)

        # Beside `patternProperties`, `AdditionalProperties` refuses the keys no pattern matches, so
        #  `false` stays a `dict[str, Any]` host rather than a model forbidding every extra key.
        if schema.additional_properties is False and schema.pattern_properties is MISSING:
            return self._build_model(schema)

        return self._object_dict_annotation(dict[str, Any], schema=schema)

    def _object_dict_annotation(
        self,
        annotation: type,
        /,
        *,
        schema: Schema,
    ) -> type:
        """Annotate an object's `dict[str, ...]` mapping with the object keywords it carries.

        :param annotation: The `dict[str, ...]` annotation.
        :param schema: Object schema without `properties`.
        :returns: The annotation with its length bounds and a `DictKeywords` when any other
            object keyword is set.
        """
        metadata: list[Any] = object_dict_metadata(schema)
        if isinstance(schema.additional_properties, (Schema, Reference)) and (
            patterns := _pattern_names(schema)
        ):
            metadata.insert(
                0,
                PatternKeys(
                    patterns=patterns,
                    others=annotation,
                ),
            )
            # A value a pattern matches is kept as given, so the map does not hold `T` for it.
            annotation = dict[str, Any]

        checks = [
            check
            for check in (build_dependent_required(schema), build_undeclared_required(schema))
            if check is not None
        ]

        applicators = self._build_object_applicators(schema)
        keywords = schema.model_dump(
            include={_REQUIRED_FIELD, "dependent_required"},
            exclude_unset=True,
        )

        if checks or applicators:
            dict_keywords = DictKeywords(
                checks=checks,
                applicators=applicators,
                keywords=keywords,
            )

            metadata.append(dict_keywords)

        return annotate(annotation, metadata=metadata)


def _declared_names(schema: Schema, /) -> list[str]:
    """Return the property names an object schema declares.

    :param schema: Object schema.
    :returns: The `properties` keys (empty when `properties` is absent).
    """
    return [] if schema.properties is MISSING else list(schema.properties)


def _pattern_names(schema: Schema, /) -> list[str]:
    """Return the patterns an object schema declares.

    :param schema: Object schema.
    :returns: The `patternProperties` keys (empty when `patternProperties` is absent).
    """
    return [] if schema.pattern_properties is MISSING else list(schema.pattern_properties)


def _build_object_keywords(schema: Schema, /) -> ObjectKeywords | None:
    """Build the check of an object model's keywords that no field or subschema carries.

    :param schema: Object schema with `properties`.
    :returns: The `minProperties` / `maxProperties` / `dependentRequired` / undeclared `required`
        check, or `None` when none is set.
    """
    builders = (
        build_property_count_bounds(schema),
        build_dependent_required(schema),
        build_undeclared_required(schema),
    )

    checks = [check for check in builders if check is not None]
    if not checks:
        return None

    declared: dict[str, Any] = unwrap(schema.properties, default={})
    keywords = schema.model_dump(
        include={"min_properties", "max_properties", "dependent_required"},
        exclude_unset=True,
    )

    undeclared = [name for name in unwrap(schema.required, default=[]) if name not in declared]
    if undeclared:
        keywords[_REQUIRED_FIELD] = undeclared

    return ObjectKeywords(
        checks=checks,
        keywords=keywords,
    )


def _all_of_refs(schema: Schema, /) -> set[Ref]:
    """Collect the `$ref`s of a schema's `allOf` branches, inline branches included.

    :param schema: The schema whose bases to collect.
    :returns: Every def it inherits from directly.
    """
    refs: set[Ref] = set()
    for branch in unwrap(schema.all_of, default=[]):
        refs |= {branch.ref} if isinstance(branch, Reference) else _all_of_refs(branch)

    return refs


def _declares_object_keyword(schema: Schema, /) -> bool:
    """Tell whether the schema sets any object keyword."""
    return any(getattr(schema, keyword) is not MISSING for keyword in _OBJECT_KEYWORDS)


def _field_name(
    property_name: str,
    /,
    *,
    taken: set[str],
    renamed: set[str],
) -> str:
    """Name the field of a property: the property name, unless Pydantic refuses or misreads it.

    Pydantic refuses a leading underscore and a `model_` member, and reads `model_config` as the
    config, so such a name loses its leading underscores and takes one trailing underscore, plus
    one more while the name is taken.
    So does a name a base already gives another property's field, or the two would share it.
    Another `BaseModel` member (`copy`, `schema`) stays, with Pydantic's shadowing warning.

    :param property_name: The property name, kept as the field's `alias` when it changes.
    :param taken: Every name the model already uses; the new name is added to it.
    :param renamed: The field names a base gives under another property name.
    :returns: The field name.
    """
    refused: bool = (
        property_name.startswith("_")
        or (property_name.startswith("model_") and hasattr(BaseModel, property_name))
        or property_name in renamed
    )

    if not refused:
        return property_name

    field_name = f"{property_name.lstrip('_') or 'field'}_"

    while field_name in taken:
        field_name += "_"

    taken.add(field_name)
    return field_name


def _distinct_bases(bases: Iterable[type[BaseModel]], /) -> tuple[type[BaseModel], ...]:
    """Drop the repeated `allOf` bases and those another base already extends.

    Two branches can be one model (a repeated `$ref`), or one can extend another (`allOf: [X, Y]`
    with `Y` an `allOf` over `X`); a class statement rejects both as bases.

    :param bases: Object branch models in branch order.
    :returns: The bases a combined model can inherit.
    :raises SchemaConversionError: If two bases give one field name to two properties.
    """
    unique = tuple(dict.fromkeys(bases))
    distinct = tuple(
        base
        for base in unique
        if not any(other is not base and issubclass(other, base) for other in unique)
    )

    _check_field_names(distinct)

    return distinct


def _check_field_names(bases: Iterable[type[BaseModel]], /) -> None:
    """Refuse `allOf` object branches that give one field name to two properties.

    The combined model keeps one field per name, so `_id` (field `id_`) in one branch and `id_` in
    another would share it: one property's value is read for the other, and a branch closing its
    extra keys rejects the other key.

    :param bases: The object branch models a combined model inherits.
    :raises SchemaConversionError: If two branches give one field name to two property names.
    """
    property_names: dict[str, str] = {}
    fields = (
        (field_name, field.alias or field_name)
        for base in bases
        for field_name, field in base.model_fields.items()
    )

    for field_name, property_name in fields:
        known = property_names.setdefault(field_name, property_name)
        if known == property_name:
            continue

        msg = (
            f"`allOf` branches give the field name `{field_name}` to two properties, "
            f"`{known}` and `{property_name}`"
        )

        raise SchemaConversionError(msg)


def _tag_field_name(
    branches: Iterable[tuple[type | ForwardRef, Schema | Reference]],
    /,
    *,
    tag: str,
    defs_cache: dict[Ref, Schema],
) -> str | None:
    """Return the tag when every branch keeps it as a field of that name, for the discriminator.

    Pydantic reads a tag by field name before alias, so under a renamed tag an extra `type_` key
    beside `_type` overrides it, and such a union falls back to `OneOf`.
    https://github.com/pydantic/pydantic/blob/ea492e04654ab7f7a1f9287ea912419452ead4dd/pydantic/_internal/_discriminated_union.py#L234

    A branch still being built is a `ForwardRef`, so its tag field is named from its schema, and
    is unknown when it has `allOf` bases.

    :param branches: Each `oneOf` branch annotation with the sub-schema it was built from.
    :param tag: The tag property name.
    :param defs_cache: Resolved local `$defs`, which hold the schema of a branch still being built.
    :returns: The tag, or `None` when a branch renames it or its field names are unknown.
    """
    field_names: set[str] = set()
    for annotation, branch_schema in branches:
        model = get_args(annotation)[0] if get_origin(annotation) is Annotated else annotation
        if isinstance(model, type) and issubclass(model, BaseModel):
            field_names.update(
                name for name, field in model.model_fields.items() if (field.alias or name) == tag
            )

            continue

        schema = (
            defs_cache.get(branch_schema.ref)
            if isinstance(branch_schema, Reference)
            else branch_schema
        )

        if schema is None or schema.all_of is not MISSING:
            return None

        field_name = _field_name(
            tag,
            taken=set(),
            renamed=set(),
        )

        field_names.add(field_name)

    if field_names != {tag}:
        return None

    return tag


def _is_object_model(annotation: type | ForwardRef, /) -> bool:
    """Tell whether an annotation is an object model, which carries its own `not` / `if`.

    :param annotation: The annotation built for a schema.
    :returns: `True` for a model class that is not a `RootModel`.
    """
    return (
        isinstance(annotation, type)
        and issubclass(annotation, BaseModel)
        and not issubclass(annotation, RootModel)
    )


def _is_closed(model: type[BaseModel], /) -> bool:
    """Tell whether a model rejects the keys none of its fields declares.

    :param model: The model to check.
    :returns: `True` when the model forbids extra keys.
    """
    return model.model_config.get("extra") == "forbid"


def _inline_object_branch(schema: Schema, /) -> int | None:
    """Find the one inline `allOf` branch that can share a model with the `$ref` branches.

    :param schema: Schema declaring `allOf`.
    :returns: The branch index when the schema declares no `properties` of its own, every other
        branch is a `$ref`, and the inline branch is a plain open object: typed `object`, with
        `properties`, without `allOf` or `description`, and `additionalProperties` not `false`.
    """
    if schema.properties is not MISSING or not (
        schema.type is MISSING or schema.type == DataType.OBJECT
    ):
        return None

    inline = [
        (index, branch)
        for index, branch in enumerate(unwrap(schema.all_of, default=[]))
        if isinstance(branch, Schema)
    ]

    if len(inline) != 1:
        return None

    [(index, branch)] = inline
    plain: bool = (
        branch.type == DataType.OBJECT
        and branch.properties is not MISSING
        and branch.all_of is MISSING
        and branch.description is MISSING
        and branch.additional_properties is not False
    )

    return index if plain else None


def _shadowed_branches(
    object_bases: dict[int, type[BaseModel]],
    /,
    *,
    own: dict[str, Any],
) -> set[int]:
    """Find the object `allOf` branches with a field that another declaration replaces.

    The combined model keeps one field per name, the own property's or the first base's, so the
    `type` and `required` of a branch's replaced field are checked by checking that branch on its
    own.

    :param object_bases: Object branch models keyed by their index.
    :param own: The properties declared beside `allOf`.
    :returns: The indexes of the branches to check on their own.
    """
    names = {
        index: {field.alias or name for name, field in base.model_fields.items()}
        for index, base in object_bases.items()
    }

    return {
        index
        for index, base in object_bases.items()
        if names[index] & own.keys()
        or any(
            names[index] & names[other]
            for other, other_base in object_bases.items()
            if not issubclass(base, other_base) and not issubclass(other_base, base)
        )
    }


def _model_applicators(model: type[BaseModel], /) -> tuple[ObjectApplicator, ...]:
    """Collect the object applicators of a model and of every base, in MRO order."""
    applicators: dict[int, ObjectApplicator] = {
        id(applicator): applicator
        for klass in model.__mro__
        for applicator in vars(klass).get(_APPLICATORS_ATTRIBUTE, ())
    }

    return tuple(applicators.values())


# `model_validator` returns a `PydanticDescriptorProxy`, which only `pydantic._internal` exports.
#  https://github.com/pydantic/pydantic/blob/b2212c787fb5c73386dc770681ec49cd09da8e73/pydantic/functional_validators.py#L659-L665
def _applicator_validator(applicator: ObjectApplicator, /) -> Any:  # noqa: ANN401
    """Run an object applicator as a `before` model validator on the raw input.

    :param applicator: The applicator to run.
    :returns: The `model_validator` descriptor for the model's namespace.
    """

    def _check(data: AnnotationType) -> AnnotationType:
        return applicator.validate(data)

    return model_validator(mode="before")(_check)


def to_model(
    schema: Schema,
    /,
    *,
    model_name: str | None = None,
    refs: dict[Ref, type[BaseModel]] | None = None,
    formats: dict[FormatName, FormatType] | None = None,
    rules: Sequence[Rule] | None = None,
) -> type[BaseModel]:
    """Convert schema to Pydantic model.

    :param schema: Schema to convert.
    :param refs: Pre-built reference models.
    :param formats: Format types (a `type` or `Annotated` type) keyed by JSON Schema
        `format` value.
    :param rules: Loading rules matched by type, path or predicate: annotation actions wrap a
        field annotation, model actions attach a whole-object validator to an object model.
    :param model_name: Name for the generated model.
    :returns: Pydantic model class.
    """
    converter = SchemaConverter(
        refs=refs,
        formats=formats,
        rules=rules,
    )

    return converter.convert_schema(schema, model_name=model_name)


def _quotient_margin(schema: Schema, /) -> int:
    """Count the digits an `int`'s `multipleOf` quotient needs beyond the `int`'s own.

    Dividing a `D`-digit `int` by `M * 10**e` leaves at most `D - e - len(M) + 1` integer digits
    and a nonzero remainder of at least `1 / (M * 10**max(e, 0))`, which `D + max(0, -e) + 1`
    digits hold together.
    """
    if schema.multiple_of is MISSING:
        return 0

    exponent = int(Decimal(str(schema.multiple_of)).as_tuple().exponent)
    return max(0, -exponent) + 1
