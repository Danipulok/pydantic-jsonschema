"""`Annotated` metadata helpers for array / object value annotations."""

import builtins
import datetime as dt
from array import array
from collections import deque
from collections.abc import Container, Hashable, Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from decimal import Decimal
from fractions import Fraction
from ipaddress import IPv6Address, IPv6Interface
from math import isfinite, isnan
from numbers import Integral
from operator import index
from typing import Annotated, Any, Final, Protocol, cast, get_args, get_origin, override
from uuid import UUID

from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    BeforeValidator,
    GetCoreSchemaHandler,
    RootModel,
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
type _ItemType = Any  # An array item as given, or as `items` validated it

_TOO_SHORT: Final = "too_short"
_TOO_LONG: Final = "too_long"

# Refuses a container, or a `RootModel`, met again inside itself. Only Python input holds one,
#  and Pydantic refuses it too: as `JsonValue` ("Recursion error - cyclic reference detected")
#  and in a dump ("Circular reference detected"), `pydantic_core` `2.50.5`, measured. Keying it
#  instead would make the verdict depend on where the walk entered the cycle, so on item order.
_CYCLE_REFUSED: Final[str] = "Array items hold themselves, a cycle no JSON value can have"

# How many containers deep an item may nest, and how many `RootModel`s a chain of them may
#  hold. A dataclass field or a `root` read through a descriptor can build a new child on every
#  read, so such an item never ends and never meets itself; the cap ends it. Pydantic refuses
#  far less: JSON text past about 200 levels in its parser, a dump past about 250 levels in its
#  serializer (`pydantic_core` `2.50.5`, measured), so nothing it can parse or dump is refused here.
_MAX_DEPTH: Final[int] = 100_000
_TOO_DEEP: Final[str] = f"Array items nest deeper than {_MAX_DEPTH} containers"
_TOO_LONG_CHAIN: Final[str] = f"Array items hold a chain of more than {_MAX_DEPTH} root models"

# The kinds Pydantic dumps as a JSON object. Python 3.15 adds a builtin `frozendict`, which is no
#  `dict` subclass and dumps as an object too:
#  https://docs.python.org/3.15/whatsnew/3.15.html#whatsnew315-frozendict
_OBJECT_KINDS: Final[tuple[type[Mapping[Any, Any]], ...]] = tuple(
    kind for kind in (dict, vars(builtins).get("frozendict")) if kind is not None
)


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


@dataclass(frozen=True, slots=True)
class _Close:
    """Closes a container on the key stack once all its names and values have keys.

    :param named: Whether the container is an object, whose names are keyed first on the stack
        and its values after them, in the same order.
    :param unordered: Whether the array is a set, whose order does not count.
    :param size: How many keys to take off the stack: an object's names and values together.
    :param identity: The `id` of the container, kept alive by `_json_key` while its item is keyed.
    """

    named: bool
    unordered: bool
    size: int
    identity: int


@dataclass(frozen=True, slots=True)
class _Done:
    """What walking one container gave, so a later item reaching it need not walk it again.

    :param number: The container's number, or `None` when it holds a leaf `_leaf_key` cannot
        key, at any depth, which leaves it without one.
    :param reach: How many containers deep it goes, itself included. A later item reaching it
        with `n` containers open would reach `n + reach` deep walking it afresh, so that sum is
        checked against `_MAX_DEPTH` exactly as a fresh walk would be.
    """

    number: int | None
    reach: int


@dataclass(frozen=True, slots=True)
class _Unwrapped:
    """What a `RootModel` unwraps to, so a later item or link meeting it need not unwrap it again.

    :param value: The first value down its chain that is no `RootModel`.
    :param models: How many models the chain holds from this one down, this one included,
        checked against `_MAX_DEPTH` together with the models passed before reaching it.
    """

    value: _ItemType
    models: int


@dataclass(slots=True)
class _Walked:
    """What `_json_key` has learned about one array, shared by all its items.

    Each value below is kept alive until the check ends, so no `id` here passes to a new
    object: a dataclass field or a `root` read through a descriptor can build a new object per
    read, which, once freed, a later object would reuse the `id` of.

    :param numbers: The number given to each key, so equal keys share one.
    :param done: What walking each container gave, by its `id`.
    :param kept: Every container and `RootModel` met, by its `id`.
    :param roots: What each `RootModel` met unwraps to, by its `id`.
    """

    numbers: dict[Hashable, int] = field(default_factory=dict)
    done: dict[int, _Done] = field(default_factory=dict)
    kept: dict[int, _ItemType] = field(default_factory=dict)
    roots: dict[int, _Unwrapped] = field(default_factory=dict)


def _ensure_unique_items(value: list[Any], /) -> list[Any]:
    """Reject arrays with duplicate items (`uniqueItems: true`, validation §6.4.3).

    Items are compared as they reach this check: as `items` validated them, or as given beside
    `prefixItems` (see `_array_annotation`). They are compared by JSON instance equality
    (core §4.2.2) through one number each (`_json_key`), so two equal items share a number and
    one `set` finds them.

    How fast: two passes over the items, plus one `set` insert per number. A `set` slows down only
    when many keys share one full hash. Python hashes numbers, and the date and time kinds with
    an offset, through integers the value picks, so an input can make many share one hash; each
    such kind is therefore keyed through text or `bytes`, whose hash is salted per process (see
    `_KEYED`). A container is keyed by the numbers of its parts, written as `bytes` too. So
    every JSON value, and every value a built-in format builds, is checked in linear time; so
    are `bytes`, `bytearray`, `Decimal`, `Fraction`, `complex`, integer kinds such as
    `numpy.int64`, tuples, sets, deques and dataclasses. Any other Python kind (a `range`, a
    `numpy.timedelta64` with a unit, an `IPv6Network`) keeps its own hash, so values picked to
    share it take quadratic time; such a value never meets a plain number, boolean, date or
    duration, so `numpy.float32(1.5)` and `1.5`, or `numpy.True_` and `True`, stay apart. An
    item holding a leaf that cannot hash, which only Python input holds, has no number, so it is
    compared with every other item by `==`, which is quadratic too. One object met twice counts
    as equal before `==` runs, as `in` on a list does, so `[x, x]` with `x = Decimal("sNaN")`,
    whose `==` raises, is a duplicate. A kind whose own hash disagrees with its `==` is told
    apart by the hash: a `pandas.Timestamp` outside years 1 to 9999 in seconds and the same
    instant in milliseconds are equal, hash apart, and count as two items.

    A format value counts by its parsed form, so two spellings of one `uuid` are equal.

    Reproduce:
        to_model(Schema(type="array", unique_items=True)).model_validate([1, 1])
        # -> ValidationError: Array items must be unique

    :param value: The already-parsed array.
    :returns: The array unchanged when all items are unique.
    :raises ValueError: When two items are equal, when an item holds itself, when it nests
        deeper than `_MAX_DEPTH` containers, or when it holds a chain of more than `_MAX_DEPTH`
        `RootModel`s.
    """
    walked = _Walked()
    # Every item is keyed before any two are compared, so a cycle or a depth past the cap is
    #  refused whichever item holds it.
    numbers = [_json_key(item, walked=walked) for item in value]
    keys: set[int] = set()
    others: list[_ItemType] = []

    for place, (key, item) in enumerate(zip(numbers, value, strict=True)):
        # An item with a key meets an earlier one with a key by it, so only a pair holding an
        #  item without one is compared, the earlier item asked first, as `in` does.
        if key in keys or item in (value[:place] if key is None else others):
            msg: str = "Array items must be unique"
            raise ValueError(msg)

        if key is None:
            others.append(item)

        else:
            keys.add(key)

    return value


def _json_key(
    value: _ItemType,
    /,
    *,
    walked: _Walked,
) -> int | None:
    """Give a value a number, the same for two values exactly when they are one JSON instance.

    Python equates `True == 1`, so a leaf is keyed by `_leaf_key`, where `1` and `1.0` meet. A
    list, tuple or `deque` is numbered by its value numbers in order, a `set` or `frozenset`
    by their sorted numbers, and a dict, a model or a dataclass by its sorted (name number, value
    number) pairs: a model by the keys in `model_fields_set`, under their JSON names, extras
    included, and a `RootModel` by its `root`. A name is numbered exactly as a value is, not as
    the text JSON writes it: Python input's `{1: 0}` and `{"1": 0}` stay apart, and a dataclass
    name counts by its fields, as its dump does, even with `eq=False`. Every key
    holds numbers, never keys, so it stays flat; values wait on a stack rather than in
    recursion, so no depth raises `RecursionError`.

    A container already walked for this array, by this item or an earlier one, gives its number
    from `walked` without being walked again, so a value Python input shares between many items
    costs one walk, not one per item. What it stored also says how deep it goes, so the depth
    cap refuses it exactly when walking it afresh would, whichever item reached it first.

    A leaf `_leaf_key` cannot key, or a proxy, whose `__class__` is not its type, leaves every
    container holding it without a number, and the walk goes on past it to the end, so a cycle
    or a depth past the cap behind it is still met.

    :param value: An array item, or a part of one.
    :param walked: What the array's earlier items taught, shared by every item of the array.
    :returns: The value's number, or `None` when it holds a leaf `_leaf_key` cannot key.
    :raises ValueError: When the value holds itself, or nests deeper than `_MAX_DEPTH`.
    """
    # The number of each name and value keyed so far, `None` for one holding a leaf that
    #  cannot be keyed.
    keys: list[int | None] = []
    # How many containers deep the value of each key goes, at the same place: `0` for a leaf.
    reaches: list[int] = []
    pending: list[_ItemType] = [value]
    # The containers open now, from the item down to the value being keyed: one met again here
    #  is inside itself, and their count is the nesting depth.
    path: set[int] = set()

    while pending:
        item = pending.pop()
        if isinstance(item, _Close):
            path.discard(item.identity)
            _closed(
                item,
                keys=keys,
                reaches=reaches,
                walked=walked,
            )

            continue

        if issubclass(type(item), RootModel):
            item = _root_value(item, walked=walked)

        # A proxy (`weakref.proxy`, `wrapt.ObjectProxy`) answers `__class__` with the class it
        #  wraps, and the reads below through that class's own methods refuse it, so it is met by
        #  `==`. `weakref.proxy` of a `list` subclass `Box` prints `<class 'Box'>` for `__class__`
        #  and `<class 'weakref.ProxyType'>` for `type()`.
        if item.__class__ is not type(item):
            keys.append(None)
            reaches.append(0)
            continue

        if not _is_container(item):
            keys.append(_leaf_number(item, walked=walked))
            reaches.append(0)
            continue

        if id(item) in path:
            raise ValueError(_CYCLE_REFUSED)

        done = walked.done.get(id(item))
        if done is None:
            pending.extend(
                _opened(
                    item,
                    path=path,
                    walked=walked,
                )
            )

            continue

        if len(path) + done.reach > _MAX_DEPTH:
            raise ValueError(_TOO_DEEP)

        keys.append(done.number)
        reaches.append(done.reach)

    return keys[0]


def _leaf_number(
    item: _ItemType,
    /,
    *,
    walked: _Walked,
) -> int | None:
    """Give a leaf the number of its `_leaf_key`, shared by every leaf with that key.

    :param item: The leaf, a value that is not a container.
    :param walked: What the array's items taught, whose `numbers` this leaf may join.
    :returns: The leaf's number, or `None` when `_leaf_key` cannot key it.
    """
    leaf = _leaf_key(item)
    if leaf is None:
        return None

    return walked.numbers.setdefault(leaf, len(walked.numbers))


def _opened(
    item: _ItemType,
    /,
    *,
    path: set[int],
    walked: _Walked,
) -> list[_ItemType]:
    """Open a container: what `_json_key` pushes to key its names and values, then close it.

    :param item: The container, new to the walk.
    :param path: The containers open now, which this one joins.
    :param walked: What the array's items taught, which keeps this one alive.
    :returns: The `_Close` marker, then the names and values, the first one last.
    :raises ValueError: When the containers open now are more than `_MAX_DEPTH`.
    """
    walked.kept[id(item)] = item
    path.add(id(item))
    if len(path) > _MAX_DEPTH:
        raise ValueError(_TOO_DEEP)

    content = _content(item)
    # An object's names go on the same stack as its values, so a name holding containers
    #  (a tuple, a dataclass) is keyed by its parts with no recursion, however deep.
    children: list[_ItemType] = (
        content if isinstance(content, list) else [*content, *content.values()]
    )

    close = _Close(
        named=not isinstance(content, list),
        unordered=isinstance(item, (set, frozenset)),
        size=len(children),
        identity=id(item),
    )

    return [close, *reversed(children)]


def _closed(
    close: _Close,
    /,
    *,
    keys: list[int | None],
    reaches: list[int],
    walked: _Walked,
) -> None:
    """Replace the keys of a container's names and values on the stack by the container's own.

    :param close: The marker of the container, whose names and values all have keys now.
    :param keys: The key stack of `_json_key`.
    :param reaches: How deep the value of each key on the stack goes.
    :param walked: What the array's items taught, which learns this container.
    """
    start: int = len(keys) - close.size
    values = [key for key in keys[start:] if key is not None]
    number: int | None = (
        walked.numbers.setdefault(
            _container_key(close, values=values),
            len(walked.numbers),
        )
        if len(values) == close.size
        else None
    )

    reach: int = 1 + max(reaches[start:], default=0)

    del keys[start:]
    del reaches[start:]
    walked.done[close.identity] = _Done(
        number=number,
        reach=reach,
    )

    keys.append(number)
    reaches.append(reach)


def _root_value(
    item: RootModel[Any],
    /,
    *,
    walked: _Walked,
) -> _ItemType:
    """Give what a `RootModel` holds, through any `RootModel` it holds in turn.

    A chain whose `root` leads back to a model it already passed would never end, and the
    container cycle guard never sees it, since a model is no container, so it is refused. Every
    model passed is kept in `walked`, with what it unwraps to and how many models its chain
    holds, so a model met again by a later item or link is not unwrapped again, the chain cap
    counts it as a fresh read would, and its `id` cannot pass to a new model built by a `root`
    that makes one per read. A chain that never repeats, built per read, is ended by the cap.

    :param item: The model.
    :param walked: What the array's earlier items taught.
    :returns: The first value that is no `RootModel`.
    :raises ValueError: When the chain leads back to a model it passed, or holds more than
        `_MAX_DEPTH` models.
    """
    passed: list[RootModel[Any]] = []
    value: _ItemType = item
    while issubclass(type(value), RootModel) and id(value) not in walked.kept:
        walked.kept[id(value)] = value
        passed.append(value)
        if len(passed) > _MAX_DEPTH:
            raise ValueError(_TOO_LONG_CHAIN)

        value = value.root

    below: int = 0
    if issubclass(type(value), RootModel):
        known = walked.roots.get(id(value))
        if known is None:
            raise ValueError(_CYCLE_REFUSED)

        value = known.value
        below = known.models

    if len(passed) + below > _MAX_DEPTH:
        raise ValueError(_TOO_LONG_CHAIN)

    for place, model in enumerate(passed):
        walked.roots[id(model)] = _Unwrapped(
            value=value,
            models=len(passed) - place + below,
        )

    return value


def _container_key(
    close: _Close,
    /,
    *,
    values: list[int],
) -> Hashable:
    """Key a container by the numbers of its names and values.

    The numbers are written as `bytes`, whose hash is salted per process: a tuple of small
    integers hashes the same in every run, so an input could pick many arrays sharing one hash.
    A set and an object are sorted first, never a `frozenset`, whose hash XORs its members'
    hashes:
    https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Objects/setobject.c#L684-L728
    The `list`, `frozenset` and `dict` tags keep an empty array, set and object apart.

    :param close: The container's closing marker.
    :param values: The numbers off the stack: an array's values, or an object's names then its
        values.
    :returns: The key.
    """
    if not close.named:
        if close.unordered:
            return (frozenset, array("Q", sorted(values)).tobytes())

        return (list, array("Q", values).tobytes())

    half: int = len(values) // 2
    pairs = sorted(zip(values[:half], values[half:], strict=True))
    return (dict, array("Q", [number for pair in pairs for number in pair]).tobytes())


def _is_container(item: _ItemType, /) -> bool:
    """Tell whether Pydantic dumps the value as a JSON array or object.

    :param item: The value.
    :returns: Whether `_content` gives its values.
    """
    return isinstance(item, (BaseModel, list, tuple, deque, *_OBJECT_KINDS, set, frozenset)) or (
        is_dataclass(item) and not isinstance(item, type)
    )


def _leaf_key(item: _ItemType, /) -> Hashable | None:
    """Key a leaf by a form that `1` and `1.0` share and `True` does not.

    A boolean is `(bool, value)`, so no number Python equates with it meets it; an integral
    `int` or `float` is `(int, its bytes)`; a kind of `_KEYED` is the key it gives; any other
    leaf that hashes is `(None, value)`. A finite `Decimal` or `Fraction` never meets a plain
    number, so `Decimal(1)` and `1` stay apart: Pydantic dumps either as a JSON string. A
    `Decimal` and a whole `Fraction` of one value meet, as two spellings of one `Decimal` do:
    each dumps as a string of that number.

    :param item: The leaf.
    :returns: The key, or `None` when the leaf cannot hash.
    """
    if isinstance(item, bool):
        return (bool, item)

    # The base methods, as in `_delta_text`, since a subclass may override them.
    if isinstance(item, float) and float.is_integer(item):
        item = float.__int__(item)

    if isinstance(item, int):
        return _integer_key(item)

    for kind, keyed in _KEYED.items():
        if isinstance(item, kind) and (key := keyed(item)) is not None:
            return key

    # A writable `memoryview` raises `ValueError`:
    #  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Objects/memoryobject.c#L3046-L3048
    try:
        hash(item)
    except (TypeError, ValueError):
        return None

    return (None, item)


def _integer_key(item: int, /) -> Hashable:
    """Key an integer by its bytes, whose hash is salted, unlike the integer's own.

    :param item: The integer.
    :returns: `(int, its signed bytes)`.
    """
    # An `int` hashes to its value modulo a fixed prime, so integers picked to share one hash
    #  would fill one `dict` bucket; a `bytes` hash is salted per process:
    #  https://docs.python.org/3/library/stdtypes.html#hashing-of-numeric-types
    #  https://docs.python.org/3/using/cmdline.html#envvar-PYTHONHASHSEED
    size: int = (int.bit_length(item) + 8) // 8

    return (int, int.to_bytes(item, size, signed=True))


def _decimal_key(item: Decimal, /) -> Hashable | None:
    """Key a finite `Decimal` by its text with trailing zeros dropped, so `1.50` meets `1.5`.

    The text is built from the digits as stored, never through `as_integer_ratio`, which for
    `Decimal("1e100000000")` builds an integer of a hundred million digits.

    :param item: The decimal.
    :returns: `(Decimal, "<digits>e<exponent>")`, or `None` for an infinity or a NaN, which keep
        their own hash.
    """
    if not Decimal.is_finite(item):
        return None

    sign, digits, exponent = Decimal.as_tuple(item)
    text = "".join(map(str, digits)).rstrip("0")
    if not text:
        return (Decimal, "0")

    return (Decimal, f"{'-' * sign}{text}e{int(exponent) + len(digits) - len(text)}")


def _fraction_key(item: Fraction, /) -> Hashable | None:
    """Key a whole `Fraction` as the `Decimal` of its value, any other by its two integers.

    Pydantic dumps `Fraction(2)` and `Decimal(2)` both as `"2"`, so they must meet; a
    fractional one dumps as `"1/2"`, which no `Decimal` writes. The tag keeps `Fraction(1, 2)`
    apart from `complex(1, 2)`, whose parts key the same way.

    :param item: The fraction.
    :returns: Its key, or `None` when a part gives no `int`.
    """
    # A `Fraction` keeps the parts it was built from, so `Fraction(numpy.int64(1), numpy.int64(2))`
    #  holds two `numpy.int64`, which neither `Decimal` nor `to_bytes` takes:
    #  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Lib/fractions.py#L270-L287
    try:
        numerator = index(Fraction.numerator.__get__(item))
        denominator = index(Fraction.denominator.__get__(item))
    # A part with no `int`, such as a `numpy.timedelta64`, as in `_integral_key`.
    except TypeError:
        return None

    if denominator == 1:
        return _decimal_key(Decimal(numerator))

    return (Fraction, _integer_key(numerator), _integer_key(denominator))


def _integral_key(item: Integral, /) -> Hashable | None:
    """Key an integer kind outside `int`, such as `numpy.int64`, as the `int` it gives.

    `__index__` gives that `int` without loss, so `numpy.int64(1)` meets `1` as `==` says:
    https://docs.python.org/3/reference/datamodel.html#object.__index__

    :param item: The integer.
    :returns: Its `int` key, or `None` when it gives no `int`, which keeps its own hash.
    """
    try:
        number = index(item)
    # `numpy` registers every integer kind as `Integral`, `timedelta64` too, whose `__index__`
    #  raises `TypeError`:
    #  https://github.com/numpy/numpy/blob/afcbc6d21a88a7b59c5bfe115198e24ed51b3dae/numpy/_core/numerictypes.py#L570
    except TypeError:
        return None
    else:
        return _integer_key(number)


def _delta_text(item: dt.timedelta, /) -> str:
    """Write a `timedelta` as the three numbers it is stored and hashed by.

    :param item: The duration.
    :returns: `"<days> <seconds> <microseconds>"`.
    """
    # The base descriptors, since a subclass may answer with its own reading:
    #  `pendulum.Duration(hours=-1).seconds` is `-3600` while it stores, compares and dumps
    #  `82800`:
    #  https://github.com/python-pendulum/pendulum/blob/e06dacedc4cdea90fa1286b3965d180ab94cf251/src/pendulum/duration.py#L203-L217
    days: int = dt.timedelta.days.__get__(item)
    seconds: int = dt.timedelta.seconds.__get__(item)
    microseconds: int = dt.timedelta.microseconds.__get__(item)

    return f"{days} {seconds} {microseconds}"


def _timedelta_key(item: dt.timedelta, /) -> Hashable | None:
    """Key a `timedelta` by its three base parts, when they hold all of it.

    :param item: The duration.
    :returns: `(timedelta, its parts as text)`, or `None` when the parts rebuild another value.
    """
    text = _delta_text(item)
    days, seconds, microseconds = map(int, text.split())

    # A `pandas.Timedelta` keeps its value apart and may leave the base parts at zero, past
    #  999999999 days among others, so the parts alone would equal every such value:
    #  https://github.com/pandas-dev/pandas/blob/9c8bc3e55188c8aff37207a74f1dd144980b8874/pandas/_libs/tslibs/timedeltas.pyx#L964-L976
    rebuilt = dt.timedelta(
        days=days,
        seconds=seconds,
        microseconds=microseconds,
    )
    # `==`, since a subclass that overrides only `__eq__` keeps the base `__ne__`, and only
    #  `object.__ne__` defers to `__eq__`:
    #  https://docs.python.org/3/reference/datamodel.html#object.__ne__
    if rebuilt == item:
        return (dt.timedelta, text)

    return None


def _datetime_key(item: dt.datetime, /) -> Hashable | None:
    """Key a `datetime` with an offset by its UTC instant, the moment its dump names.

    The offset is the one the value's own `fold` picks, so in the hour repeated when clocks go
    back the second `01:30` keys an hour after the first, as its dump `-05:00` against `-04:00`
    says. Python's `==` cannot be followed there: it ignores `fold` inside one zone and calls
    such a time unequal to every other zone, which no single key can mirror:
    https://peps.python.org/pep-0495/#aware-datetime-equality-comparison

    The instant is the day count, seconds and microseconds less the offset, a `timedelta`
    that cannot overflow where the `datetime` itself would.

    :param item: The datetime.
    :returns: `(datetime, its UTC instant as text)`, or `None` without an offset or a day
        count.
    """
    # The base method, as in `_delta_text`: `pandas.NaT.utcoffset()` raises, while NaT holds
    #  no offset:
    #  https://github.com/pandas-dev/pandas/blob/9c8bc3e55188c8aff37207a74f1dd144980b8874/pandas/_libs/tslibs/nattype.pyx#L578-L579
    #  A `ZoneInfo` zone calls `toordinal` on a subclass to find the offset, which a far
    #  `pandas.Timestamp` refuses, as below:
    #  https://github.com/python/cpython/blob/ebf955df7a89ed0c7968f79faec1de49f61ed7cb/Modules/_zoneinfo.c#L2250-L2261
    try:
        offset = dt.datetime.utcoffset(item)
    except NotImplementedError:
        return None

    # Before the day count, since `pandas.NaT.toordinal()` raises `ValueError`.
    if offset is None:
        return None

    # A `pandas.Timestamp` outside years 1 to 9999 refuses `toordinal`, while its base fields
    #  hold another date, so the subclass is asked only whether it refuses:
    #  https://github.com/pandas-dev/pandas/blob/9c8bc3e55188c8aff37207a74f1dd144980b8874/pandas/_libs/tslibs/timestamps.pyx#L1680-L1688
    try:
        item.toordinal()
    except NotImplementedError:
        return None

    days: int = dt.date.toordinal(item)

    # The base fields, as in `_delta_text`, since a subclass may override them.
    seconds: int = (
        dt.datetime.hour.__get__(item) * 3600
        + dt.datetime.minute.__get__(item) * 60
        + dt.datetime.second.__get__(item)
    )

    instant: dt.timedelta = (
        dt.timedelta(
            days=days,
            seconds=seconds,
            microseconds=dt.datetime.microsecond.__get__(item),
        )
        - offset
    )

    return (dt.datetime, _delta_text(instant))


def _time_key(item: dt.time, /) -> Hashable | None:
    """Key a `time` with an offset by its UTC time of day, as Python compares and hashes it.

    :param item: The time.
    :returns: `(time, its UTC time of day as text)`, or `None` without an offset.
    """
    offset = dt.time.utcoffset(item)
    if offset is None:
        return None

    # The base fields, as in `_delta_text`, since a subclass may override them.
    seconds: int = (
        dt.time.hour.__get__(item) * 3600
        + dt.time.minute.__get__(item) * 60
        + dt.time.second.__get__(item)
    )

    instant: dt.timedelta = (
        dt.timedelta(
            seconds=seconds,
            microseconds=dt.time.microsecond.__get__(item),
        )
        - offset
    )

    return (dt.time, _delta_text(instant))


def _complex_key(item: complex, /) -> Hashable | None:
    """Key a `complex` by the keys of its two stored parts.

    :param item: The complex number.
    :returns: The pair of part keys, or `None` when a part is NaN.
    """
    real: float = complex.real.__get__(item)
    imaginary: float = complex.imag.__get__(item)
    if isnan(real) or isnan(imaginary):
        return None

    return (_leaf_key(real), _leaf_key(imaginary))


class _KeyFunction(Protocol):
    """Key one leaf kind: a hashable form, or `None` to leave the value to its own hash."""

    def __call__(self, item: _ItemType, /) -> Hashable | None: ...


# Each of these kinds hashes through integers its value picks, so many values can share one
#  hash and make the check quadratic; each is keyed instead by a form whose hash is salted (a
#  `str` or `bytes`), or by the keys of its parts.
#
# A kind's key returns `None` for a value it leaves to its own hash, among others: a NaN or
#  infinite `float` or `Decimal`, a `datetime` or `time` with no offset (hashed through its
#  salted bytes) or with an offset but no day count, a `timedelta` whose parts rebuild another
#  value, a `complex` with a NaN part, and a `Fraction` or integer kind whose part gives no `int`.
#
# Each read of a NaN part of a `complex` makes a new NaN that equals nothing, so keyed by its
#  parts one `complex` met twice would count as two values; keyed by itself, the tuple compare
#  sees the same object first, so it stays one.
#
# A `bytearray` cannot hash at all, so without its entry each one would be compared with every
#  item by `==`; it is keyed as the `bytes` it equals and dumps as.
#
# The kinds are tried in order, so a subclass holding more than its base comes first:
#  `IPv6Interface` keyed as its `IPv6Address` would lose its prefix, and `::1/64` would equal
#  `::1/128`.
#
# How the numbers hash, the integer a `UUID` and an `IPv6Address` hash through, and the
#  `(days, seconds, microseconds)` tuple a `timedelta`, and a `time` or `datetime` with an
#  offset, hash through:
#  https://docs.python.org/3/library/stdtypes.html#hashing-of-numeric-types
#  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Lib/uuid.py#L268-L269
#  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Lib/ipaddress.py#L1930-L1931
#  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Modules/_datetimemodule.c#L2248-L2258
#  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Modules/_datetimemodule.c#L4512-L4564
#  https://github.com/python/cpython/blob/0fb18b02c8ad56299d6a2910be0bab8ad601ef24/Modules/_datetimemodule.c#L5974-L6034
_KEYED: Final[dict[type, _KeyFunction]] = {
    UUID: lambda item: (UUID, UUID.__str__(item)),
    float: lambda item: (float, float.hex(item)) if isfinite(item) else None,
    dt.timedelta: _timedelta_key,
    dt.datetime: _datetime_key,
    dt.time: _time_key,
    IPv6Interface: lambda item: (IPv6Interface, IPv6Interface.__str__(item)),
    IPv6Address: lambda item: (IPv6Address, IPv6Address.__str__(item)),
    Decimal: _decimal_key,
    bytearray: lambda item: (None, bytes(bytearray.copy(item))),
    Fraction: _fraction_key,
    complex: _complex_key,
    Integral: _integral_key,
}


def _content(item: _ItemType, /) -> list[_ItemType] | dict[Hashable, _ItemType]:
    """Give a container's values: an array's as a list, an object's as a dict by JSON name.

    A model gives the fields in `model_fields_set`, under the alias the package sets to the JSON
    name, and its extras; both are read from the instance, never through `getattr`, so a key
    named like a `BaseModel` attribute stays a key. As the dump does, an empty alias `""` is
    still the name, and a field deleted from the instance (`del item.value`) is left out. A
    field marked `exclude=True` still counts, though the dump leaves it out, so two items apart
    only by it stay apart. A dataclass gives every field by name, as a dump without `by_alias`
    writes it. A field, extra or dataclass field set to `MISSING` is left out, as a dump typed
    with that class does; a dataclass field never set (`field(init=False)`) is left out too,
    where a dump would raise.

    :param item: The container `_is_container` accepted.
    :returns: The list, or the dict of names to values.
    """
    # A model that inherits a dataclass is a dataclass too, and dumps the model's fields; a
    #  dataclass over a `dict` or `list` dumps its fields, so both are read before the container
    #  kinds. A subclass of `list`, `tuple` or `dict` can override how it iterates or reads, so
    #  these are read through the base type's own methods, which give what the instance stores.
    if isinstance(item, BaseModel):
        pairs = {
            name if field.alias is None else field.alias: item.__dict__[name]
            for name, field in type(item).model_fields.items()
            if name in item.model_fields_set and name in item.__dict__
        }

        pairs.update(item.__pydantic_extra__ or {})

    elif is_dataclass(item):
        pairs = {field.name: getattr(item, field.name, MISSING) for field in fields(item)}

    elif isinstance(item, list):
        return list.copy(item)

    elif isinstance(item, tuple):
        return list(tuple.__iter__(item))

    elif isinstance(item, _OBJECT_KINDS):
        base = next(kind for kind in _OBJECT_KINDS if kind in type(item).__mro__)
        return dict(base.items(item))

    else:
        return list(item)

    return {name: value for name, value in pairs.items() if value is not MISSING}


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
