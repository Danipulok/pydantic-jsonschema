"""Tests for converter `Annotated` metadata helpers."""

import builtins
import datetime as dt
import sys
import weakref
from collections import UserList, deque
from collections.abc import Hashable, Iterator, Mapping
from dataclasses import InitVar, dataclass, field
from decimal import Decimal, DecimalTuple
from fractions import Fraction
from ipaddress import IPv6Address, IPv6Interface
from numbers import Integral, Rational
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Annotated,
    ClassVar,
    Final,
    Literal,
    Protocol,
    Self,
    SupportsIndex,
    cast,
    get_args,
    get_origin,
    overload,
    override,
)
from unittest.mock import ANY, Mock
from uuid import UUID

import annotated_types
import pytest
from pydantic import (
    MISSING,
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    RootModel,
    SecretStr,
    create_model,
    field_serializer,
)

from pydantic_jsonschema.converters._metadata import (
    _MAX_DEPTH,
    KeywordAfter,
    KeywordBefore,
    KeywordLength,
    _Close,
    _container_key,
    _content,
    _ensure_unique_items,
    _fraction_key,
    _json_key,
    _leaf_key,
    _root_value,
    _Walked,
    annotate,
    array_metadata,
    object_dict_metadata,
)
from pydantic_jsonschema.schema import Schema

if TYPE_CHECKING:
    from _collections_abc import dict_items

__all__: list[str] = []

# What `_nested` builds: lists inside lists around a leaf that may not hash.
type _NestedType = JsonValue | SimpleNamespace | list[_NestedType]

_PLUS_TWO: Final[dt.timezone] = dt.timezone(dt.timedelta(hours=2))
_PLUS_HALF_HOUR: Final[dt.timezone] = dt.timezone(dt.timedelta(minutes=30))
_PLUS_HALF_MINUTE: Final[dt.timezone] = dt.timezone(dt.timedelta(seconds=30))
# Every container `_KeptDeque` hands out, so each read can tell whether the check freed one.
_HANDED: Final[list[weakref.ref[deque[int]]]] = []


class _LoudUUID(UUID):
    """A `UUID` written in capitals."""

    __slots__ = ()

    @override
    def __str__(self) -> str:
        return super().__str__().upper()


class _LoudInterface(IPv6Interface):
    """An `IPv6Interface` written in capitals."""

    @override
    def __str__(self) -> str:
        return super().__str__().upper()


class _SignedDuration(dt.timedelta):
    """A `timedelta` whose parts read other than it stores, like `pendulum.Duration`."""

    @property
    @override
    def days(self) -> int:
        return -super().days

    @property
    @override
    def seconds(self) -> int:
        return -super().seconds

    @property
    @override
    def microseconds(self) -> int:
        return -super().microseconds


class _NoOffsetDatetime(dt.datetime):
    """A `datetime` whose `utcoffset` and `toordinal` raise, as `pandas.NaT`'s do."""

    @override
    def utcoffset(self) -> dt.timedelta | None:
        raise ValueError

    @override
    def toordinal(self) -> int:
        raise ValueError


class _FarDatetime(dt.datetime):
    """A `datetime` whose `toordinal` raises, as a `pandas.Timestamp` past year 9999 does."""

    @override
    def toordinal(self) -> int:
        raise NotImplementedError

    @override
    def __hash__(self) -> int:
        return dt.datetime.__hash__(self.replace(tzinfo=None))


class _YearApart(dt.datetime):
    """A `datetime` past year 9999 as `pandas.Timestamp` holds it: fixed base fields, own year."""

    _year: int

    def __new__(cls, year: int) -> Self:
        instance = super().__new__(cls, 1970, 1, 1, tzinfo=dt.UTC)
        instance._year = year
        return instance

    @override
    def toordinal(self) -> int:
        raise NotImplementedError

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, _YearApart) and self._year == other._year

    @override
    def __hash__(self) -> int:
        return hash(self._year)


class _FloatTwin(float):
    """A `float` whose `__float__` answers another number than the value it stores."""

    @override
    def __float__(self) -> float:
        return 2.5


class _IntegralLie(float):
    """A `float` whose integer reads lie: `is_integer` answers the opposite, `int` answers 2."""

    @override
    def is_integer(self) -> bool:
        return not float.is_integer(self)

    @override
    def __int__(self) -> int:
        return 2


class _BytesLie(int):
    """An `int` whose size answers 100 and whose bytes answer zero, while it stores another."""

    @override
    def bit_length(self) -> int:
        return 100

    @override
    def to_bytes(
        self,
        length: SupportsIndex = 1,
        byteorder: Literal["little", "big"] = "big",
        *,
        signed: bool = False,
    ) -> bytes:
        return b"\x00"


class _DigitsLie(Decimal):
    """A finite `Decimal` that answers it is not finite and whose digits answer zero."""

    @override
    def is_finite(self) -> bool:
        return False

    @override
    def as_tuple(self) -> DecimalTuple:
        return Decimal(0).as_tuple()


class _FractionPartsLie(Fraction):
    """A `Fraction` whose parts answer 1 and 3, while it stores others."""

    @property
    @override
    def numerator(self) -> int:
        return 1

    @property
    @override
    def denominator(self) -> int:
        return 3


class _ComplexPartsLie(complex):
    """A `complex` whose parts answer zero, while it stores others."""

    @property
    @override
    def real(self) -> float:
        return 0.0

    @property
    @override
    def imag(self) -> float:
        return 0.0


class _OrdinalZone(dt.tzinfo):
    """A UTC zone that reads the value's `toordinal` to find the offset, as `ZoneInfo` does."""

    @override
    def utcoffset(self, value: dt.datetime | None) -> dt.timedelta:
        if value is not None:
            value.toordinal()

        return dt.timedelta(0)

    @override
    def dst(self, value: dt.datetime | None) -> None:
        return None

    @override
    def tzname(self, value: dt.datetime | None) -> str:
        return "UTC"


class _HiddenDuration(dt.timedelta):
    """A `timedelta` holding its value apart from zero base parts, as a far `pandas.Timedelta`."""

    @override
    def __eq__(self, other: object) -> bool:
        return other is self

    @override
    def __hash__(self) -> int:
        return id(self)


class _NoOffsetTime(dt.time):
    """A `time` whose `utcoffset` raises."""

    @override
    def utcoffset(self) -> dt.timedelta | None:
        raise ValueError


class _LoudIPv6(IPv6Address):
    """An `IPv6Address` written in capitals."""

    @override
    def __str__(self) -> str:
        return super().__str__().upper()


class _OneHex(float):
    """A `float` whose `hex` gives one text for every value."""

    @override
    def hex(self) -> str:
        return "0x1p+0"


class _Whole(float):
    """A plain `float` subclass, keyed as the number it holds."""


class _OwnCopy(list[int]):
    """A `list` item whose own `copy` gives another list."""

    @override
    def copy(self) -> list[int]:
        return [9]


class _Item(BaseModel):
    """An array item as a typed object schema validates it, extras kept."""

    model_config = ConfigDict(extra="allow")

    value: JsonValue = 1


class _OtherItem(BaseModel):
    """A second item class with the same field, as an `anyOf` of object schemas builds."""

    value: JsonValue


class _AliasedItem(BaseModel):
    """An item class holding the same JSON key under another field name."""

    renamed: JsonValue = Field(alias="value")


class _AliasedLoose(BaseModel):
    """An item class with an aliased field that keeps extras, so an extra can take the alias."""

    model_config = ConfigDict(extra="allow")

    renamed: int = Field(alias="value")


class _Loose(BaseModel):
    """An item class with no fields, every key an extra, as `additionalProperties` alone builds."""

    model_config = ConfigDict(extra="allow")


class _Wrapped(RootModel[JsonValue]):
    """An item a `RootModel` holds, as a `$ref` to a non-object schema builds."""


class _WrappedTwice(RootModel[_Wrapped]):
    """A `RootModel` holding another, as a `$ref` to a `$ref` builds."""


class _SelfHeld(RootModel["_SelfHeld | None"]):
    """A `RootModel` that can be made to hold itself, a cycle no container closes."""


class _Loop(RootModel["list[_Loop]"]):
    """A `RootModel` holding a list, which can be made to hold the model: a cycle through both."""


class _Link(RootModel[int]):
    """A `RootModel` whose `root`, set to `n`, reads as a new `_Link(n - 1)`, and as `1` at 0.

    Every read builds a new model, so the chain from `_Link(3)` dumps as `1`, and one from a
    negative `n` never ends.
    """


class _NextLink:
    """The `root` of `_Link`: builds the next link from the number stored on the instance."""

    def __get__(
        self,
        instance: _Link | None,
        owner: type,
    ) -> "_Link | int":
        if instance is None:
            return 0

        stored: int = instance.__dict__["root"]
        return _Link(stored - 1) if stored else 1

    def __set__(
        self,
        instance: _Link,
        value: int,
    ) -> None:
        instance.__dict__["root"] = value


# A `root` in the class body cannot work: Pydantic drops a property there without a word and
#  refuses a descriptor as an attribute with no annotation, so the descriptor is set once the
#  class is built. Mypy types `root` as the `int` the field declares, which a descriptor is not.
_Link.root = _NextLink()  # type: ignore[assignment]


class _Rewrapped(RootModel[int]):
    """A `RootModel` whose `root` reads as a new `_Wrapped` around the stored number every time.

    Each read's model is freed once read, so its `id` can pass to the next one built.
    """


class _NewWrapped:
    """The `root` of `_Rewrapped`: builds a `_Wrapped` around the number stored on the instance."""

    def __get__(
        self,
        instance: _Rewrapped | None,
        owner: type,
    ) -> _Wrapped | int:
        if instance is None:
            return 0

        return _Wrapped(instance.__dict__["root"])

    def __set__(
        self,
        instance: _Rewrapped,
        value: int,
    ) -> None:
        instance.__dict__["root"] = value


# Set after the class is built, as `_Link.root` is, for the same reasons.
_Rewrapped.root = _NewWrapped()  # type: ignore[assignment]


def _nested(
    value: _NestedType,
    /,
    *,
    times: int,
) -> _NestedType:
    """Wrap a value in `times` lists, one inside the other."""
    for _ in range(times):
        value = [value]

    return value


def _chain(*, models: int) -> _SelfHeld:
    """Build a chain of `models` `RootModel`s, each holding the next, the last holding `None`."""
    head = _SelfHeld(None)
    for _ in range(models - 1):
        link = _SelfHeld(None)
        link.root = head
        head = link

    return head


def _holding_itself() -> list[JsonValue]:
    """Build a list holding itself."""
    cyclic: list[JsonValue] = []
    cyclic.append(cyclic)

    return cyclic


def _unkeyable_cycle() -> list[_NestedType]:
    """Build a list holding a leaf that cannot hash, then itself."""
    cyclic: list[_NestedType] = [SimpleNamespace(a=1)]
    cyclic.append(cyclic)

    return cyclic


def _proxied_cycle() -> list[_NestedType]:
    """Build a list holding a proxy, the value it points at, then itself."""
    value = _Whole(1.5)
    cyclic: list[_NestedType] = [weakref.proxy(value), value]
    cyclic.append(cyclic)

    return cyclic


def _holding_each_other() -> list[JsonValue]:
    """Build `first`, holding `second`, which holds `first`, and `[second]`, which Python equates.

    A walk entering the cycle at `first` or at `second` would key the two apart, so keying a
    cycle made the verdict depend on which item came first.
    """
    first: list[JsonValue] = []
    second: list[JsonValue] = [first]
    first.append(second)

    return [first, [second]]


def _sharing_a_list(leaves: list[JsonValue], /) -> list[JsonValue]:
    """Build one item per leaf, each holding the same list `[0]` beside its leaf.

    The second item meets that list already walked, so it reuses the number the first item gave
    it. Reused as "no number" instead, the items would fall back to `==`, where `True == 1`.
    """
    shared: list[JsonValue] = [0]

    return [[shared, leaf] for leaf in leaves]


def _same_twice(value: JsonValue | Decimal | complex, /) -> list[JsonValue | Decimal | complex]:
    """Build an array holding one object twice, the shape where `==` is never asked."""
    return [value, value]


def _field_deleted() -> "_Counted":
    """Build a model whose field is deleted from the instance, while `model_fields_set` keeps it."""
    item = _Counted(value=1)
    del item.value

    return item


def _frozen(items: Mapping[str, int]) -> Mapping[str, int]:
    """Build a builtin `frozendict`, which exists from Python 3.15."""
    assert hasattr(builtins, "frozendict")
    frozen: Mapping[str, int] = builtins.frozendict(items)

    return frozen


def _extra_on_alias() -> _AliasedLoose:
    """Build a model whose extra under its field's alias wins over the field in its dump."""
    item = _AliasedLoose(value=1)
    extra = cast("dict[str, int]", item.__pydantic_extra__)
    extra["value"] = 2

    return item


def _model_holding_itself() -> _SelfHeld:
    """Build a `RootModel` whose `root` is the model itself."""
    model = _SelfHeld(None)
    model.root = model
    return model


def _model_holding_a_cycle() -> _SelfHeld:
    """Build a `RootModel` holding one that holds itself, so the cycle starts one link down."""
    head = _SelfHeld(None)
    head.root = _model_holding_itself()
    return head


def _model_through_a_list() -> _Loop:
    """Build a `RootModel` holding a list that holds the model."""
    model = _Loop([])
    model.root.append(model)
    return model


def _dict_naming_itself() -> dict[str, JsonValue]:
    """Build a dict holding itself under the name `root`."""
    named: dict[str, JsonValue] = {}
    named["root"] = named
    return named


class _RepeatedHour(dt.tzinfo):
    """A zone whose clocks go back an hour, so a time in the repeated hour has two offsets.

    The first pass (`fold=0`) is at `-04:00`, the second (`fold=1`) at `-05:00`, as
    `America/New_York` on 2026-11-01 between 01:00 and 02:00.
    """

    @override
    def utcoffset(self, moment: dt.datetime | None, /) -> dt.timedelta:
        return dt.timedelta(hours=-5 if moment is not None and moment.fold else -4)

    @override
    def dst(self, moment: dt.datetime | None, /) -> None:
        return None

    @override
    def tzname(self, moment: dt.datetime | None, /) -> None:
        return None


@dataclass(frozen=True)
class _Frozen:
    """A frozen dataclass item, which claims a hash its list value cannot give."""

    value: list[int]


@dataclass
class _Box:
    """A dataclass item, which dumps as an object."""

    value: JsonValue


@dataclass(frozen=True, eq=False)
class _Twin:
    """A dataclass item equal only to itself, so a set holds two that dump alike."""

    value: int


class _ForeignNumber:
    """A number of another library, which Python equates with the `int` it holds."""

    __slots__ = ("_value",)

    def __init__(self, value: int) -> None:
        self._value: int = value

    @override
    def __eq__(self, other: object) -> bool:
        return other == self._value

    @override
    def __hash__(self) -> int:
        return hash(self._value)


@Integral.register
class _ForeignInteger(_ForeignNumber):
    """An integer of another library, as `numpy.int64` is: an `Integral` giving its `int`."""

    __slots__ = ()

    def __index__(self) -> int:
        return self._value


@Rational.register
class _ForeignRatio:
    """A ratio of another library, whose parts stay that library's integers in a `Fraction`."""

    __slots__ = ("_denominator", "_numerator")

    def __init__(
        self,
        numerator: _ForeignNumber,
        *,
        denominator: _ForeignNumber,
    ) -> None:
        self._numerator: _ForeignNumber = numerator
        self._denominator: _ForeignNumber = denominator

    @property
    def numerator(self) -> _ForeignNumber:
        """The numerator, kept as the library's integer."""
        return self._numerator

    @property
    def denominator(self) -> _ForeignNumber:
        """The denominator, kept as the library's integer."""
        return self._denominator


def _foreign_fraction(
    numerator: _ForeignNumber,
    *,
    denominator: _ForeignNumber,
) -> Fraction:
    """Build a `Fraction` whose parts stay a library's integers, as `numpy.int64` ones do."""
    # The checker sees no `Rational.register`, so it refuses the double without the cast.
    return Fraction(cast("Rational", _ForeignRatio(numerator, denominator=denominator)))


@Integral.register
class _UnindexedInteger(_ForeignNumber):
    """An `Integral` refusing `__index__` whose `int()` is its number, as `numpy.timedelta64`."""

    __slots__ = ()

    def __index__(self) -> int:
        raise TypeError(self._value)

    def __int__(self) -> int:
        return self._value


@Integral.register
class _BareInteger(_ForeignNumber):
    """An `Integral` defining no `__index__` at all."""

    __slots__ = ()


@dataclass(frozen=True, eq=False)
class _Holder:
    """A hashable object name holding a value that cannot hash."""

    value: SimpleNamespace


class _KeptDeque:
    """A dataclass field whose every read builds a new `deque`, as a descriptor field may.

    Each read first asserts that every `deque` handed out before is still alive: the check
    must hold each container it opened, or a later one can take a freed one's `id`.
    """

    def __get__(
        self,
        instance: "_Kept | None",
        owner: type,
    ) -> deque[int] | tuple[()]:
        if instance is None:
            return ()

        assert all(handed() is not None for handed in _HANDED)
        built: deque[int] = deque(instance.__dict__["_stored"])
        _HANDED.append(weakref.ref(built))
        return built

    def __set__(
        self,
        instance: "_Kept",
        value: deque[int],
    ) -> None:
        instance.__dict__["_stored"] = list(value)


@dataclass
class _Kept:
    """A dataclass item whose field hands out a new `deque` per read."""

    value: _KeptDeque = _KeptDeque()


class _NamesBackwards(dict[str, int]):
    """A `dict` whose iteration lists its names backwards, while its storage keeps them."""

    @override
    def __iter__(self) -> Iterator[str]:
        return reversed(list(super().__iter__()))


class _ListIterZeros(list[int]):
    """A `list` whose iteration, either way, yields zeros, while its storage keeps its items."""

    @override
    def __iter__(self) -> Iterator[int]:
        return iter([0] * len(self))

    @override
    def __reversed__(self) -> Iterator[int]:
        return iter([0] * len(self))


class _EmptyAlias(BaseModel):
    """A model whose field has the empty alias `""`, beside extras named like the field."""

    model_config = ConfigDict(extra="allow")
    value: JsonValue = Field(
        default=None,
        alias="",
    )


class _Counted(BaseModel):
    """A plain mutable model with one field."""

    value: int = 0


class _ItemsZero(dict[str, int]):
    """A `dict` whose `items()` gives zeros, while its storage keeps its values."""

    @override
    def items(self) -> "dict_items[str, int]":
        return dict.fromkeys(dict.keys(self), 0).items()


class _ReadsZero(dict[str, int]):
    """A `dict` whose `[name]` reads give zero, while its storage keeps its values."""

    @override
    def __getitem__(self, name: str, /) -> int:
        return 0


class _BytesOfZ(bytearray):
    """A `bytearray` whose `bytes`, `copy` and slices answer `b"z"`, not what it stores."""

    def __bytes__(self) -> bytes:
        return b"z"

    @override
    def copy(self) -> bytearray:
        return bytearray(b"z")

    @overload
    def __getitem__(self, key: SupportsIndex, /) -> int: ...

    @overload
    def __getitem__(self, key: slice, /) -> bytearray: ...

    @override
    def __getitem__(self, key: SupportsIndex | slice, /) -> int | bytearray:
        return bytearray(b"z") if isinstance(key, slice) else ord("z")


class _TimeAtFive(dt.time):
    """A `time` whose clock fields answer 05:00:00.5, while it stores another time."""

    @property
    @override
    def hour(self) -> int:
        return 5

    @property
    @override
    def minute(self) -> int:
        return 0

    @property
    @override
    def second(self) -> int:
        return 0

    @property
    @override
    def microsecond(self) -> int:
        return 500000


class _DatetimeAtFive(dt.datetime):
    """A `datetime` whose clock fields answer 05:00:00.5, while it stores another time."""

    @property
    @override
    def hour(self) -> int:
        return 5

    @property
    @override
    def minute(self) -> int:
        return 0

    @property
    @override
    def second(self) -> int:
        return 0

    @property
    @override
    def microsecond(self) -> int:
        return 500000


class _DayCountLie(dt.datetime):
    """A `datetime` whose day count answers 2026-01-01, while it stores another date."""

    @override
    def toordinal(self) -> int:
        return dt.date(2026, 1, 1).toordinal()


class _IteratesNothing(dict[str, int]):
    """A `dict` whose iteration yields no name, while its storage keeps its items."""

    @override
    def __iter__(self) -> Iterator[str]:
        return iter(())


class _IteratesAndReadsZero(_ReadsZero):
    """A `_ReadsZero` that also overrides iteration, which makes `dict.copy` read by `[name]`."""

    @override
    def __iter__(self) -> Iterator[str]:
        return dict.__iter__(self)


class _IterZeros(tuple[int, ...]):
    """A `tuple` whose iteration yields zeros, while its storage keeps its items."""

    __slots__ = ()

    @override
    def __iter__(self) -> Iterator[int]:
        return iter([0] * len(self))


class _Child:
    """A dataclass field whose every read builds a new, deeper `_Node`: an endless tree."""

    def __get__(
        self,
        instance: "_Node | None",
        owner: type,
    ) -> "_Node | None":
        if instance is None:
            return None

        return _Node(depth=instance.depth + 1)

    def __set__(
        self,
        instance: "_Node",
        value: "_Node | None",
    ) -> None:
        del instance, value


@dataclass
class _Node:
    """A dataclass item whose `child` field never ends."""

    depth: int
    child: _Child = _Child()


@dataclass(slots=True)
class _Slotted:
    """A dataclass item with no `__dict__`."""

    value: int


@dataclass
class _Unset:
    """A dataclass item whose `later` field `__init__` never sets, so it has no value."""

    value: int
    later: int = field(init=False)


@dataclass
class _NoneLater:
    """A dataclass item whose `later` field defaults to `None`, a value unlike no value."""

    value: int
    later: int | None = None


@dataclass
class _Absent:
    """A dataclass item whose `later` field defaults to `MISSING`, which a typed dump leaves out."""

    value: int
    later: int | MISSING = MISSING


@dataclass
class _Unequal:
    """A dataclass item whose `later` field `==` and `repr` skip, which a dump still writes."""

    value: int
    later: int = field(compare=False)
    hidden: int = field(
        default=0,
        repr=False,
    )


def _unset(*, later: int) -> _Unset:
    """Build an `_Unset` whose `later` field is set after `__init__`."""
    item = _Unset(1)
    item.later = later
    return item


class _Listed(list[int]):
    """A `list` a weak reference can point at, which a plain `list` is not."""


class _Mapped(dict[str, int]):
    """A `dict` a weak reference can point at, which a plain `dict` is not."""


class _Held(RootModel[dict[str, int] | list[int]]):
    """A model holding a `dict` or `list` a weak reference can point at."""


class _QuietExtra(BaseModel):
    """A model whose `model_extra` hides the extra fields its dump still writes."""

    model_config = ConfigDict(extra="allow")

    @property
    @override
    def model_extra(self) -> dict[str, JsonValue]:
        return {}


@dataclass
class _Marked:
    """A dataclass item whose fields carry options a field reader could wrongly skip."""

    value: int
    kinds: ClassVar[int] = 5
    seed: InitVar[int] = 3
    keyword: int = field(
        default=0,
        kw_only=True,
    )

    unhashed: int = field(
        default=0,
        hash=False,
    )

    _private: int = 0
    measured: int = field(
        default=0,
        metadata={"unit": "m"},
    )


class _Secret(BaseModel):
    """A model whose fields the dump leaves out or `repr` skips, which the check still counts."""

    name: str
    internal: str = Field(
        default="",
        exclude=True,
    )

    note: str = Field(
        default="",
        repr=False,
    )


class _OutputAlias(BaseModel):
    """A model whose field has only a serialization alias, so its JSON name is the field name."""

    value: int = Field(serialization_alias="out")


class _InputAlias(BaseModel):
    """A model whose field has only a validation alias, so its JSON name is the field name."""

    value: int = Field(validation_alias="given")


class _SetIterNine(set[int]):
    """A `set` whose iteration yields `9`, while its storage keeps its items."""

    @override
    def __iter__(self) -> Iterator[int]:
        return iter([9])


class _FrozenIterNine(frozenset[int]):
    """A `frozenset` whose iteration yields `9`, while its storage keeps its items."""

    @override
    def __iter__(self) -> Iterator[int]:
        return iter([9])


class _DequeIterNine(deque[int]):
    """A `deque` whose iteration yields `9`, while its storage keeps its items."""

    @override
    def __iter__(self) -> Iterator[int]:
        return iter([9])


@dataclass
class _Row(dict[str, str]):
    """A dataclass item over a `dict`, which dumps its fields, not the empty `dict` it is."""

    name: str


@dataclass
class _Pile(list[str]):
    """A dataclass item over a `list`, which dumps its fields, not the empty `list` it is."""

    name: str


# Its dataclass field is stored in the instance `__dict__`, which `__slots__` would remove.
@dataclass
class _Tied(tuple[str, ...]):  # noqa: SLOT001
    """A dataclass item over a `tuple`, which dumps its fields, not the empty `tuple` it is."""

    name: str

    @override
    def __new__(cls, name: str) -> Self:
        return super().__new__(cls)


@dataclass
class _Bag(set[str]):
    """A dataclass item over a `set`, which dumps its fields, not the empty `set` it is."""

    name: str


@dataclass
class _Queue(deque[str]):
    """A dataclass item over a `deque`, which dumps its fields, not the empty `deque` it is."""

    name: str


@dataclass
class _Kind:
    """A plain dataclass a model inherits."""

    kind: str = "plain"


class _Labelled(BaseModel, _Kind):
    """A model over a dataclass, which dumps the model's fields, not only the dataclass's."""

    name: str


class _Fixed:
    """An item that cannot hash and answers every `==` with the same verdict."""

    def __init__(self, *, equal: bool) -> None:
        self._equal: bool = equal

    @override
    def __eq__(self, other: object) -> bool:
        return self._equal

    @override
    def __hash__(self) -> int:
        msg: str = "unhashable"
        raise TypeError(msg)


class _Eager(str):
    """A text item, so it has a key, that calls itself equal to everything."""

    __slots__ = ()

    @override
    def __eq__(self, other: object) -> bool:
        return True

    @override
    def __hash__(self) -> int:
        return str.__hash__(self)


class _Optional(BaseModel):
    """A model item whose `later` field defaults to `MISSING`, as a generated optional one does."""

    value: int
    later: int | MISSING = MISSING


class _Shouting(BaseModel):
    """An item whose field serializer prints every value the same, as a format type may."""

    value: JsonValue

    @field_serializer("value")
    def _same(self, value: JsonValue) -> str:
        """Print one string whatever the value."""
        del value
        return "same"


class _MakeLeaf(Protocol):
    """Build one leaf of a parametrized case."""

    def __call__(self) -> Hashable: ...


class _BuildItems(Protocol):
    """Build the items of an array when the test runs, not when it is collected."""

    def __call__(self) -> list[_NestedType | BaseModel]: ...


class _BuildStep(Protocol):
    """Build the item at one step of a growing array."""

    def __call__(self, step: int, /) -> Hashable | bytearray: ...


class _BuildNested(Protocol):
    """Build one nested item."""

    def __call__(self) -> _NestedType: ...


class TestAnnotate:
    """Tests for `annotate`: wrap an annotation with `Annotated` metadata."""

    def test_no_metadata_returns_annotation_unchanged(self) -> None:
        """With no metadata the base annotation is returned as-is."""
        base = list[int]
        assert annotate(base, metadata=[]) is base

    def test_metadata_wraps_in_annotated(self) -> None:
        """With metadata the base becomes `Annotated[base, *metadata]`."""
        marker = annotated_types.MinLen(1)
        result = annotate(list[int], metadata=[marker])

        assert get_origin(result) is Annotated
        assert get_args(result) == (list[int], marker)


class TestArrayMetadata:
    """Tests for `array_metadata`: `Annotated` metadata for array constraint keywords."""

    def test_unique_items_true_adds_validator(self) -> None:
        """`uniqueItems: true` contributes an `AfterValidator`."""
        metadata = array_metadata(Schema.model_validate({"type": "array", "uniqueItems": True}))

        assert len(metadata) == 1
        assert isinstance(metadata[0], AfterValidator)

    @pytest.mark.parametrize(
        "schema_raw",
        [
            pytest.param({"type": "array"}, id="absent"),
            pytest.param({"type": "array", "uniqueItems": False}, id="false"),
        ],
    )
    def test_no_unique_items_no_metadata(self, schema_raw: dict[str, JsonValue]) -> None:
        """Absent or `false` `uniqueItems` imposes no constraint."""
        assert array_metadata(Schema.model_validate(schema_raw)) == []


class TestKeywordIdentity:
    """Tests for the identity equality of the checks the converter adds."""

    @pytest.mark.parametrize(
        "make",
        [
            pytest.param(lambda: KeywordAfter(len), id="after"),
            pytest.param(lambda: KeywordBefore(len), id="before"),
            pytest.param(
                lambda: KeywordLength(
                    min_length=1,
                    max_length=None,
                ),
                id="length",
            ),
        ],
    )
    def test_equal_checks_stay_apart(self, make: _MakeLeaf) -> None:
        """Two checks built alike are unequal, so `Annotated` never shares one between nodes."""
        first, second = make(), make()

        assert first != second
        assert Annotated[list[int], first] is not Annotated[list[int], second]


class TestObjectDictMetadata:
    """Tests for `object_dict_metadata`: length metadata for `min` / `maxProperties`."""

    def test_bounds_produce_len_metadata(self) -> None:
        """`minProperties` / `maxProperties` map to one `KeywordLength`."""
        metadata = object_dict_metadata(
            Schema.model_validate({"type": "object", "minProperties": 1, "maxProperties": 3})
        )

        assert [type(item) for item in metadata] == [KeywordLength]
        assert (metadata[0].min_length, metadata[0].max_length) == (1, 3)

    def test_zero_lower_bound_is_kept(self) -> None:
        """`minProperties: 0` is still kept, so the dump keeps it."""
        metadata = object_dict_metadata(
            Schema.model_validate({"type": "object", "minProperties": 0})
        )

        assert (metadata[0].min_length, metadata[0].max_length) == (0, None)

    def test_no_bounds_no_metadata(self) -> None:
        """Without property bounds there is no metadata."""
        assert object_dict_metadata(Schema.model_validate({"type": "object"})) == []


class TestEnsureUniqueItems:
    """Tests for `_ensure_unique_items`: `uniqueItems` enforcement by JSON instance equality."""

    @pytest.mark.parametrize(
        "items",
        [
            pytest.param([1, 2, {"a": 1}, [3]], id="mixed"),
            pytest.param([[1, []], [1, [1]]], id="nested-lists-of-other-length"),
            pytest.param([[1, []], [2, []]], id="nested-empty-after-other"),
            pytest.param([[], {}], id="empty-list-beside-empty-object"),
            pytest.param([Decimal("1.5"), Fraction(3, 2)], id="decimal-beside-fraction"),
            pytest.param([Decimal("1.5"), Decimal(15)], id="decimal-other-exponent"),
            pytest.param([Decimal(1), Decimal(-1)], id="decimal-other-sign"),
            pytest.param([Decimal("NaN"), Decimal("NaN")], id="decimal-nans"),
            pytest.param([Decimal("sNaN")], id="signaling-decimal-nan"),
            pytest.param([Decimal("sNaN1")], id="signaling-decimal-nan-with-digits"),
            pytest.param([Fraction(1, 2), Fraction(1, 3)], id="fractions"),
            pytest.param([complex(1, 0), 1], id="complex-beside-integer"),
            pytest.param([0.5, 2.0**-62], id="floats-sharing-a-hash"),
            pytest.param([float("nan"), float("nan")], id="float-nans"),
            pytest.param(
                [
                    dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 1, tzinfo=dt.UTC).replace(tzinfo=None),
                ],
                id="aware-beside-naive",
            ),
            pytest.param([dt.time(12, tzinfo=dt.UTC), dt.time(12)], id="aware-time-beside-naive"),
            pytest.param(
                [_NamesBackwards({"a": 1, "b": 2}), {"a": 2, "b": 1}],
                id="dict-iterating-backwards",
            ),
            pytest.param([_ListIterZeros([1, 2]), [0, 0]], id="list-iterating-zeros"),
            pytest.param([_ReadsZero({"a": 1}), {"a": 0}], id="dict-reading-zeros"),
            pytest.param([_IntegralLie(1.0), 2], id="float-apart-by-stored-integer"),
            pytest.param([_BytesLie(1), 0], id="integer-apart-by-stored-bytes"),
            pytest.param([_DigitsLie(1), Decimal(0)], id="decimal-apart-by-stored-digits"),
            pytest.param(
                [_FractionPartsLie(3, 2), Fraction(1, 3)],
                id="fraction-apart-by-stored-parts",
            ),
            pytest.param(
                [_ComplexPartsLie(1, 2), complex(0, 2)],
                id="complex-apart-by-stored-parts",
            ),
            pytest.param(
                [_BytesOfZ(b"a"), bytearray(b"z")],
                id="bytearray-apart-by-stored-contents",
            ),
            pytest.param(
                [_TimeAtFive(1, 2, 3, 4, tzinfo=dt.UTC), dt.time(5, 0, 0, 500000, tzinfo=dt.UTC)],
                id="time-apart-by-stored-clock",
            ),
            pytest.param(
                [
                    _DatetimeAtFive(2026, 1, 1, 1, 2, 3, 4, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 1, 5, 0, 0, 500000, tzinfo=dt.UTC),
                ],
                id="datetime-apart-by-stored-clock",
            ),
            pytest.param(
                [
                    _DayCountLie(2026, 1, 2, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                ],
                id="datetime-apart-by-stored-date",
            ),
            pytest.param([_ItemsZero({"a": 1}), {"a": 0}], id="dict-items-zeros"),
            pytest.param(
                [_IteratesAndReadsZero({"a": 1}), {"a": 0}],
                id="dict-iterating-and-reading-zeros",
            ),
            pytest.param(
                [complex(float("nan"), 0), complex(float("nan"), 0)],
                id="complex-nans",
            ),
            pytest.param(_sharing_a_list([True, 1]), id="shared-list-beside-bool-and-number"),
            pytest.param(
                [_EmptyAlias.model_validate({"": 1}), _EmptyAlias.model_validate({"value": 1})],
                id="empty-alias-beside-extra-named-like-the-field",
            ),
            pytest.param([_field_deleted()], id="field-deleted-from-the-instance"),
            pytest.param(
                [
                    dt.datetime(2026, 11, 1, 1, 30, tzinfo=_RepeatedHour()),
                    dt.datetime(
                        2026,
                        11,
                        1,
                        1,
                        30,
                        tzinfo=_RepeatedHour(),
                        fold=1,
                    ),
                ],
                id="repeated-hour-both-passes",
            ),
            pytest.param(
                [
                    dt.datetime(
                        2026,
                        11,
                        1,
                        1,
                        30,
                        tzinfo=_RepeatedHour(),
                        fold=1,
                    ),
                    dt.datetime(2026, 11, 1, 5, 30, tzinfo=dt.UTC),
                ],
                id="repeated-hour-beside-first-pass",
            ),
            pytest.param(
                [dt.datetime(2026, 1, 1, tzinfo=dt.UTC), dt.datetime(2026, 1, 2, tzinfo=dt.UTC)],
                id="datetimes-one-day-apart",
            ),
            pytest.param(
                [
                    dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 1, 0, 1, tzinfo=dt.UTC),
                ],
                id="datetimes-one-minute-apart",
            ),
            pytest.param(
                [
                    dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 1, 0, 0, 1, tzinfo=dt.UTC),
                ],
                id="datetimes-one-second-apart",
            ),
            pytest.param(
                [
                    dt.datetime(2026, 1, 1, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 1, 0, 0, 0, 1, tzinfo=dt.UTC),
                ],
                id="datetimes-one-microsecond-apart",
            ),
            pytest.param(
                [dt.time(0, tzinfo=dt.UTC), dt.time(0, 1, tzinfo=dt.UTC)],
                id="times-one-minute-apart",
            ),
            pytest.param(
                [dt.time(0, tzinfo=dt.UTC), dt.time(0, 0, 1, tzinfo=dt.UTC)],
                id="times-one-second-apart",
            ),
            pytest.param(
                [dt.time(0, tzinfo=dt.UTC), dt.time(0, 0, 0, 1, tzinfo=dt.UTC)],
                id="times-one-microsecond-apart",
            ),
            pytest.param([_IterZeros((1, 2)), [0, 0]], id="tuple-iterating-zeros"),
            pytest.param([complex(1, 2), Fraction(1, 2)], id="complex-beside-fraction"),
            pytest.param([Fraction(2), 2], id="whole-fraction-beside-integer"),
            pytest.param([0, b"\x00"], id="integer-beside-its-bytes"),
            pytest.param([Decimal("1.5"), "15e-1"], id="decimal-beside-its-text"),
            pytest.param([Decimal(0), "0"], id="decimal-zero-beside-its-text"),
            pytest.param([IPv6Address(1), "::1"], id="ipv6-address-beside-its-text"),
            pytest.param(
                [IPv6Interface("::1/64"), "::1/64"],
                id="ipv6-interface-beside-its-text",
            ),
            pytest.param(
                [IPv6Interface("::1/64"), IPv6Interface("::1/128")],
                id="ipv6-interfaces-other-prefix",
            ),
            pytest.param(
                [IPv6Interface("::1/128"), IPv6Address("::1")],
                id="ipv6-interface-beside-its-address",
            ),
            pytest.param(
                [dt.time(1, tzinfo=dt.UTC), dt.timedelta(hours=1)],
                id="time-beside-its-duration",
            ),
            pytest.param(
                [dt.datetime(1, 1, 2, tzinfo=dt.UTC), dt.timedelta(days=2)],
                id="datetime-beside-its-duration",
            ),
            pytest.param([0.5, (0.5).hex()], id="float-beside-its-hex"),
            pytest.param([_OneHex(0.5), _OneHex(1.5)], id="float-subclass-sharing-hex"),
            pytest.param(
                [dt.datetime(2020, 1, 1, tzinfo=dt.UTC), "737425 0 0"],
                id="datetime-beside-its-instant",
            ),
            pytest.param([dt.time(1, tzinfo=dt.UTC), "0 3600 0"], id="time-beside-its-instant"),
            pytest.param([dt.timedelta(hours=1), "0 3600 0"], id="duration-beside-its-parts"),
            pytest.param(
                [dt.timedelta(days=1, seconds=11), dt.timedelta(days=11, seconds=1)],
                id="durations-parts-run-together",
            ),
            pytest.param(
                [
                    dt.timedelta(seconds=1, microseconds=11),
                    dt.timedelta(seconds=11, microseconds=1),
                ],
                id="durations-small-parts-run-together",
            ),
            pytest.param(
                [_NoOffsetDatetime(2020, 1, 1), _NoOffsetDatetime(2020, 1, 2)],
                id="datetimes-whose-offset-raises",
            ),
            pytest.param([_NoOffsetTime(1), _NoOffsetTime(2)], id="times-whose-offset-raises"),
            pytest.param([_ForeignInteger(1), _ForeignInteger(2)], id="foreign-integers"),
            pytest.param([True, _ForeignInteger(1)], id="true-beside-foreign-integer"),
            pytest.param([_UnindexedInteger(1), _UnindexedInteger(2)], id="unindexed-integers"),
            pytest.param([_UnindexedInteger(1), 1], id="unindexed-integer-beside-int"),
            pytest.param([_BareInteger(1), 1], id="integer-without-index-beside-int"),
            pytest.param(
                [
                    _foreign_fraction(_ForeignInteger(1), denominator=_ForeignInteger(2)),
                    Fraction(1, 3),
                ],
                id="fractions-of-foreign-parts",
            ),
            pytest.param(
                [
                    _foreign_fraction(_UnindexedInteger(1), denominator=_UnindexedInteger(2)),
                    _foreign_fraction(_UnindexedInteger(1), denominator=_UnindexedInteger(3)),
                ],
                id="fractions-of-unindexed-parts",
            ),
            pytest.param(
                [
                    _FarDatetime(2020, 1, 1, tzinfo=_OrdinalZone()),
                    _FarDatetime(2020, 1, 2, tzinfo=dt.UTC),
                ],
                id="aware-datetimes-without-day-count",
            ),
            pytest.param([_HiddenDuration(), _HiddenDuration()], id="hidden-durations"),
            pytest.param([_HiddenDuration(), dt.timedelta(0)], id="hidden-duration-beside-zero"),
            pytest.param([Fraction(1, 2), Fraction(3, 2)], id="fractions-other-numerator"),
            pytest.param([complex(1, 2), complex(2, 1)], id="complex-parts-swapped"),
            pytest.param([complex(1, 2), complex(1, 3)], id="complex-other-imaginary"),
            pytest.param([complex(1, 2), complex(3, 2)], id="complex-other-real"),
            pytest.param([True, _ForeignNumber(1)], id="true-beside-foreign-one"),
            pytest.param(
                [{_Holder(value=SimpleNamespace()): 1}, {_Holder(value=SimpleNamespace()): 1}],
                id="names-holding-unhashables",
            ),
            pytest.param([{(1, 2): 0}, {(2, 1): 0}], id="tuple-names"),
            pytest.param([{"a": 1, "b": []}, {"a": 2, "b": []}], id="object-empty-after-other"),
            pytest.param([{1: "a"}, {True: "a"}], id="integer-name-beside-boolean-name"),
            pytest.param([_Slotted(value=1), _Slotted(value=2)], id="slotted-dataclass"),
            pytest.param([_Unset(value=1)], id="dataclass-field-never-set"),
            pytest.param([_Unset(value=1), _NoneLater(1)], id="dataclass-field-unset-beside-none"),
            pytest.param([_Absent(1), _Absent(1, 2)], id="dataclass-field-missing"),
            pytest.param([_Row("alpha"), _Row("beta")], id="dataclass-over-dict"),
            pytest.param([_Pile("alpha"), _Pile("beta")], id="dataclass-over-list"),
            pytest.param(
                [_Labelled(name="alpha"), _Labelled(name="beta")],
                id="model-over-dataclass",
            ),
            pytest.param([_Fixed(equal=False), _Fixed(equal=True)], id="earlier-item-asked-first"),
            pytest.param([_Fixed(equal=False), _Eager("a")], id="unkeyed-before-keyed"),
            pytest.param([{_Twin(value=1), _Twin(value=1)}, {_Twin(value=1)}], id="set-of-twins"),
            pytest.param([True, 1], id="true-one"),
            pytest.param([False, 0], id="false-zero"),
            pytest.param([1, True], id="one-true"),
            pytest.param([[True], [1]], id="nested-list"),
            pytest.param([{"a": False}, {"a": 0}], id="nested-dict"),
            pytest.param([{"a": 1}, {"b": 1}], id="other-key"),
            pytest.param([[1], [1, 2]], id="other-length"),
            pytest.param([[1, 2], [2, 1]], id="list-order"),
            pytest.param([[1, 1], [1]], id="list-repeat"),
            pytest.param([(1, [2]), 3], id="tuple-holding-list"),
            pytest.param([(True,), (1,)], id="tuple-true-one"),
            pytest.param([_Frozen(value=[1]), _Frozen(value=[2])], id="frozen-holding-list"),
            pytest.param([{1}, {2}], id="sets"),
            pytest.param([{True}, {1}], id="set-true-one"),
            pytest.param([{1}, [1]], id="set-beside-list"),
            pytest.param([-1, 1, 255, 256, -256], id="signed-integers"),
            pytest.param([1, 1.5], id="integral-beside-fraction"),
            pytest.param([True, Decimal(1)], id="true-beside-decimal-one"),
            pytest.param([1.5, Decimal("1.5")], id="float-beside-decimal"),
            pytest.param(["1.5", Decimal("1.5")], id="string-beside-decimal"),
            pytest.param([SecretStr("a"), SecretStr("b")], id="secrets"),
            pytest.param([UUID(int=1), str(UUID(int=1))], id="uuid-beside-its-text"),
            pytest.param([b"\xff", b"\xfe"], id="undecodable-bytes"),
            pytest.param([set(), {}], id="empty-set-beside-empty-dict"),
            pytest.param([frozenset({True}), frozenset({1})], id="frozenset-true-one"),
            pytest.param([_Box(value=True), _Box(value=1)], id="dataclass-true-one"),
            pytest.param([_Box(value=1), {"other": 1}], id="dataclass-beside-other-key"),
            pytest.param([SimpleNamespace(a=1), SimpleNamespace(a=2)], id="other-unhashables"),
            pytest.param([memoryview(bytearray(b"a"))], id="writable-memoryview"),
            pytest.param([_Box, _Frozen], id="dataclass-classes"),
            pytest.param([deque([True]), deque([1])], id="deque-true-one"),
            pytest.param([_Item(value=True), _Item(value=1)], id="model-field"),
            pytest.param([_Item(value=1, b=False), _Item(value=1, b=0)], id="model-extra"),
            pytest.param([_Item(), _Item(value=1)], id="model-default"),
            pytest.param([[2, 1], [True], [1]], id="other-length-after-filter"),
            pytest.param([{"b": 1}, {"a": True}, {"a": 1}], id="other-key-after-filter"),
            pytest.param([{"a": 1, "b": True}, {"b": 1, "a": True}], id="dict-key-order"),
            pytest.param([_Wrapped(root=True), _Wrapped(root=1)], id="root-model"),
            pytest.param([_Shouting(value=1), _Shouting(value=2)], id="serializer-skipped"),
            pytest.param([_Item(value=True), _OtherItem(value=1)], id="model-class-bool"),
            pytest.param(
                [dt.time(22, tzinfo=dt.UTC), dt.datetime(1, 1, 1, tzinfo=_PLUS_TWO)],
                id="time-beside-datetime-of-its-instant",
            ),
            pytest.param([Decimal(10**30 + 1), Decimal(10**30 + 2)], id="long-decimals"),
            pytest.param([Decimal("1e10"), Decimal(11)], id="decimal-exponent-beside-its-digits"),
            pytest.param(
                [
                    dt.datetime(203, 1, 2, 0, 0, 10, tzinfo=dt.UTC),
                    dt.datetime(2021, 1, 11, tzinfo=dt.UTC),
                ],
                id="datetime-days-beside-seconds",
            ),
            pytest.param(
                [
                    dt.datetime(2020, 1, 1, 0, 0, 1, 10, tzinfo=dt.UTC),
                    dt.datetime(2020, 1, 1, 0, 0, 11, tzinfo=dt.UTC),
                ],
                id="datetime-seconds-beside-microseconds",
            ),
            pytest.param(
                [dt.time(0, 0, 1, 10, tzinfo=dt.UTC), dt.time(0, 0, 11, tzinfo=dt.UTC)],
                id="time-seconds-beside-microseconds",
            ),
            pytest.param(["a", "b", ["b"], 2**56], id="integer-beside-list-of-its-bytes"),
            pytest.param(["a", "b", {"b"}, 2**56], id="integer-beside-set-of-its-bytes"),
            pytest.param(
                ["a", "b", {"b": "a"}, 2**120],
                id="integer-beside-object-of-its-bytes",
            ),
            pytest.param([{number} for number in range(300)], id="sets-past-one-byte"),
            pytest.param([set(range(70_000)), 7], id="set-past-two-bytes"),
            pytest.param(
                [{str(number): number for number in range(40_000)}, 7],
                id="object-past-two-bytes",
            ),
            pytest.param([10**30, 10**30 + 1], id="integers-past-eight-bytes"),
            pytest.param([10**30, 10**30 + 2**64], id="integers-eight-bytes-apart"),
            pytest.param([10**5000, 10**5000 + 1], id="integers-past-the-text-limit"),
            pytest.param([[number] for number in range(300)], id="lists-past-one-byte"),
            pytest.param([[number] for number in range(40_000)], id="lists-past-two-bytes"),
            pytest.param([{number} for number in range(40_000)], id="sets-past-two-bytes"),
            pytest.param(
                [{"a": number} for number in range(40_000)],
                id="objects-past-two-bytes",
            ),
            pytest.param([1, 1 + 2**128], id="integers-sixteen-bytes-apart"),
            pytest.param([-1, -2], id="integers-of-one-hash"),
            pytest.param([0.1, 0.1000001], id="floats-apart-past-six-digits"),
            pytest.param(
                [
                    _Optional.model_construct(
                        value=1,
                        later=ANY,
                    ),
                    {"value": 1},
                ],
                id="field-equal-to-everything-kept",
            ),
            pytest.param([_YearApart(10_000), _YearApart(20_000)], id="years-past-9999"),
            pytest.param([range(1), [0]], id="range-beside-its-list"),
            pytest.param([[1, UserList([1])], [1, UserList([2])]], id="lists-holding-unhashable"),
            pytest.param([UUID(int=1), UUID(int=2)], id="uuids-apart-at-the-end"),
            pytest.param(
                [IPv6Address("fe80::1%a"), IPv6Address("fe80::1%b")],
                id="ipv6-addresses-apart-by-zone",
            ),
            pytest.param(
                [IPv6Interface("fe80::1%a/64"), IPv6Interface("fe80::1%b/64")],
                id="ipv6-interfaces-apart-by-zone",
            ),
            pytest.param([0.1 + 0.2, 0.3], id="floats-apart-past-fifteen-digits"),
            pytest.param([_unset(later=1), _unset(later=2)], id="dataclass-apart-by-init-only"),
            pytest.param(
                [_Unequal(1, later=1), _Unequal(1, later=2)],
                id="dataclass-apart-by-uncompared",
            ),
            pytest.param(
                [
                    _Unequal(
                        1,
                        later=1,
                        hidden=1,
                    ),
                    _Unequal(
                        1,
                        later=1,
                        hidden=2,
                    ),
                ],
                id="dataclass-apart-by-unprinted",
            ),
            pytest.param([2**256 + 1, 2**512 + 1], id="integers-apart-past-32-bytes"),
            pytest.param(
                [Fraction(10**30), Fraction(10**30 + 1)],
                id="fractions-apart-past-28-digits",
            ),
            pytest.param(
                [
                    dt.time(23, tzinfo=dt.timezone(dt.timedelta(hours=-2))),
                    dt.time(1, tzinfo=dt.UTC),
                ],
                id="times-a-day-apart-in-utc",
            ),
            pytest.param([list(range(1001)), [*range(1000), -1]], id="lists-apart-past-1000"),
            pytest.param(
                [
                    {number: number for number in range(1001)},
                    {**{number: number for number in range(1000)}, 1000: -1},
                ],
                id="objects-apart-past-1000",
            ),
            pytest.param([set(range(1001)), {*range(1000), -1}], id="sets-apart-past-1000"),
            pytest.param([_QuietExtra(x=1), _QuietExtra(x=2)], id="extras-hidden-from-model-extra"),
            pytest.param([{"a": MISSING}, {}], id="object-holding-missing"),
            pytest.param(
                [_Marked(1, keyword=1), _Marked(1, keyword=2)],
                id="dataclass-apart-by-keyword-only",
            ),
            pytest.param(
                [_Marked(1, unhashed=1), _Marked(1, unhashed=2)],
                id="dataclass-apart-by-unhashed",
            ),
            pytest.param(
                [_Marked(1, _private=1), _Marked(1, _private=2)],
                id="dataclass-apart-by-private",
            ),
            pytest.param(
                [_Marked(1, measured=1), _Marked(1, measured=2)],
                id="dataclass-apart-by-metadata",
            ),
            pytest.param(
                [
                    _Secret(
                        name="a",
                        internal="p",
                    ),
                    _Secret(
                        name="a",
                        internal="q",
                    ),
                ],
                id="models-apart-by-excluded",
            ),
            pytest.param(
                [
                    _Secret(
                        name="a",
                        note="p",
                    ),
                    _Secret(
                        name="a",
                        note="q",
                    ),
                ],
                id="models-apart-by-unprinted",
            ),
            pytest.param(
                [[1, *range(10, 1011)], [2, *range(10, 1011)]],
                id="lists-apart-only-before-the-last-1000",
            ),
            pytest.param(
                [1, 2, {1, *range(10, 1011)}, {2, *range(10, 1011)}],
                id="sets-apart-only-before-the-last-1000",
            ),
            pytest.param(
                [
                    "a",
                    "b",
                    {"a": 0, **{f"name{number}": number for number in range(600)}},
                    {"b": 0, **{f"name{number}": number for number in range(600)}},
                ],
                id="objects-apart-only-before-the-last-600",
            ),
            pytest.param([_Tied("alpha"), _Tied("beta")], id="dataclass-over-tuple"),
            pytest.param([_Bag("alpha"), _Bag("beta")], id="dataclass-over-set"),
            pytest.param([_Queue("alpha"), _Queue("beta")], id="dataclass-over-deque"),
        ],
    )
    def test_unique_returned_unchanged(self, items: list[JsonValue | BaseModel]) -> None:
        """Distinct items, a boolean beside the number Python equates it to included, pass."""
        assert _ensure_unique_items(items) is items

    @pytest.mark.parametrize(
        "items",
        [
            pytest.param([1, 1], id="scalars"),
            pytest.param([1, 1.0], id="int-float"),
            pytest.param(_same_twice(Decimal("sNaN")), id="same-signaling-nan-twice"),
            pytest.param(_same_twice(complex(float("nan"), 0)), id="same-complex-nan-twice"),
            pytest.param(
                _same_twice(complex(0, float("nan"))),
                id="same-complex-imaginary-nan-twice",
            ),
            pytest.param(
                [complex(float("inf"), 1), complex(float("inf"), 1)],
                id="complex-infinities",
            ),
            pytest.param(
                [UUID(int=0xABC), _LoudUUID(int=0xABC)],
                id="uuid-beside-own-text-subclass",
            ),
            pytest.param(
                [IPv6Address("fe80::a"), _LoudIPv6("fe80::a")],
                id="ipv6-beside-own-text-subclass",
            ),
            pytest.param(
                [IPv6Interface("::1/64"), IPv6Interface("0::1/64")],
                id="ipv6-interface-twice",
            ),
            pytest.param(
                [IPv6Interface("fe80::a/64"), _LoudInterface("fe80::a/64")],
                id="ipv6-interface-beside-own-text-subclass",
            ),
            pytest.param(
                [
                    dt.timedelta(
                        days=-2,
                        seconds=5,
                        microseconds=7,
                    ),
                    _SignedDuration(
                        days=-2,
                        seconds=5,
                        microseconds=7,
                    ),
                ],
                id="duration-beside-own-reading-subclass",
            ),
            pytest.param([_ForeignInteger(1), 1], id="foreign-integer-beside-int"),
            pytest.param([_UnindexedInteger(1), _UnindexedInteger(1)], id="unindexed-twice"),
            pytest.param(
                [
                    _foreign_fraction(_UnindexedInteger(1), denominator=_UnindexedInteger(2)),
                    _foreign_fraction(_UnindexedInteger(1), denominator=_UnindexedInteger(2)),
                ],
                id="fraction-of-unindexed-parts-twice",
            ),
            pytest.param(
                [
                    _foreign_fraction(_ForeignInteger(1), denominator=_ForeignInteger(2)),
                    Fraction(1, 2),
                ],
                id="fraction-of-foreign-parts-beside-plain",
            ),
            pytest.param(
                [_foreign_fraction(_ForeignInteger(2), denominator=_ForeignInteger(1)), Decimal(2)],
                id="whole-fraction-of-foreign-parts-beside-decimal",
            ),
            pytest.param(
                [_NoOffsetDatetime(2020, 1, 1), _NoOffsetDatetime(2020, 1, 1)],
                id="datetime-whose-offset-raises-twice",
            ),
            pytest.param(
                [
                    dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
                    dt.datetime(2020, 1, 1, 2, tzinfo=_PLUS_TWO),
                ],
                id="one-instant-two-offsets",
            ),
            pytest.param(
                [
                    dt.datetime(
                        2026,
                        11,
                        1,
                        1,
                        30,
                        tzinfo=_RepeatedHour(),
                        fold=1,
                    ),
                    dt.datetime(2026, 11, 1, 6, 30, tzinfo=dt.UTC),
                ],
                id="repeated-hour-beside-its-instant",
            ),
            pytest.param([2**70, 2.0**70], id="big-int-float"),
            pytest.param([True, True], id="booleans"),
            pytest.param([{"a": 1}, {"a": 1}], id="unhashable-dicts"),
            pytest.param([{"a": 1}, {"a": 1.0}], id="nested-int-float"),
            pytest.param([[1, [2]], [1.0, [2]]], id="deep-list"),
            pytest.param([_Item(value=1), _Item(value=1.0)], id="model-field"),
            pytest.param([_Item(value=1, b=[True]), _Item(value=1, b=[True])], id="model-extra"),
            pytest.param([_Item(), _Item()], id="model-default"),
            pytest.param([_Item(value=1), _OtherItem(value=1.0)], id="model-class"),
            pytest.param([_Item(value=1), _AliasedItem(value=1)], id="model-alias"),
            pytest.param([{"a": 1, "b": 2}, {"b": 2, "a": 1}], id="dict-key-order"),
            pytest.param([_Wrapped(root=1), _Wrapped(root=1.0)], id="root-model"),
            pytest.param([_Wrapped(root=1), 1], id="root-model-beside-plain"),
            pytest.param([_WrappedTwice(root=_Wrapped(root=1)), 1], id="root-model-nested"),
            pytest.param([bytearray(b"a"), bytearray(b"a")], id="unhashable-leaf"),
            pytest.param([{1}, frozenset({1})], id="set-beside-frozenset"),
            pytest.param([bytearray(b"a"), b"a"], id="bytearray-beside-bytes"),
            pytest.param([SimpleNamespace(a=[1]), SimpleNamespace(a=[1])], id="other-unhashable"),
            pytest.param([(1, [2]), [1, [2]]], id="tuple-beside-list"),
            pytest.param([deque([1]), [1]], id="deque-beside-list"),
            pytest.param([_Frozen(value=[1]), _Frozen(value=[1])], id="frozen-holding-list"),
            pytest.param([_Slotted(value=1), _Slotted(value=1)], id="slotted-dataclass"),
            pytest.param([_Unset(value=1), _Unset(value=1)], id="dataclass-field-never-set"),
            pytest.param([_Absent(1), {"value": 1}], id="dataclass-field-missing"),
            pytest.param(
                [
                    _Optional(
                        value=1,
                        later=MISSING,
                    ),
                    _Optional(value=1),
                ],
                id="model-field-missing",
            ),
            pytest.param(
                [
                    _Item(
                        value=1,
                        b=MISSING,
                    ),
                    _Item(value=1),
                ],
                id="model-extra-missing",
            ),
            pytest.param([Decimal("1.50"), Decimal("1.5")], id="decimal-trailing-zero"),
            pytest.param([Decimal(100), Decimal("1E+2")], id="decimal-exponent-spelling"),
            pytest.param([Decimal(0), Decimal("-0.00")], id="decimal-zeros"),
            pytest.param([Fraction(1, 2), Fraction(2, 4)], id="fractions"),
            pytest.param([Fraction(2), Decimal("2.0")], id="whole-fraction-beside-decimal"),
            pytest.param([{_Twin(value=1): 0}, {_Twin(value=1): 0}], id="dataclass-names"),
            pytest.param([dt.timedelta(days=1), dt.timedelta(hours=24)], id="durations"),
            pytest.param(
                [dt.time(12, tzinfo=dt.UTC), dt.time(14, tzinfo=_PLUS_TWO)],
                id="one-time-two-offsets",
            ),
            pytest.param([complex(1, 2), complex(1.0, 2)], id="complex-float-part"),
            pytest.param([{(1, 2): 0}, {(1.0, 2): 0}], id="tuple-names"),
            pytest.param([_Box(value=1), {"value": 1.0}], id="dataclass-beside-dict"),
            pytest.param([_Row("alpha"), {"name": "alpha"}], id="dataclass-over-dict-beside-dict"),
            pytest.param([{1, 9}, {9, 1}], id="sets-in-another-order"),
            pytest.param([[1], UserList([1])], id="other-unhashable-beside-list"),
            pytest.param([UserList([1]), [1]], id="list-beside-other-unhashable"),
            pytest.param(
                [{"a": 1, "b": 2, "c": 3}, {"b": 2, "a": 1, "c": 3}],
                id="dict-three-key-order",
            ),
            pytest.param([_Loose(value=1), _OtherItem(value=1)], id="extra-beside-field"),
            pytest.param(
                [
                    dt.datetime(2020, 1, 1, 12, 1, tzinfo=dt.UTC),
                    dt.datetime(2020, 1, 1, 12, 31, tzinfo=_PLUS_HALF_HOUR),
                ],
                id="datetime-offset-with-minutes",
            ),
            pytest.param(
                [dt.time(12, 1, tzinfo=dt.UTC), dt.time(12, 31, tzinfo=_PLUS_HALF_HOUR)],
                id="time-offset-with-minutes",
            ),
            pytest.param(
                [
                    dt.datetime(2020, 1, 1, 0, 0, 30, tzinfo=_PLUS_HALF_MINUTE),
                    dt.datetime(2020, 1, 1, tzinfo=dt.UTC),
                ],
                id="datetime-offset-with-seconds",
            ),
            pytest.param(
                [dt.time(1, 0, 30, tzinfo=_PLUS_HALF_MINUTE), dt.time(1, tzinfo=dt.UTC)],
                id="time-offset-with-seconds",
            ),
            pytest.param([1, _Whole(1.0)], id="float-subclass-beside-integer"),
            pytest.param([[1], _OwnCopy([1])], id="list-with-own-copy"),
            pytest.param([_extra_on_alias(), {"value": 2}], id="extra-named-like-an-alias"),
            pytest.param(
                [SimpleNamespace(a=1), 7, SimpleNamespace(a=1)],
                id="unkeyed-twins-apart",
            ),
            pytest.param([UserList([1]), UserList([2]), [1]], id="unkeyed-twin-before-another"),
            pytest.param([UserList([2]), UserList([1]), [1]], id="unkeyed-twin-after-another"),
            pytest.param([1.5, _FloatTwin(1.5)], id="float-subclass-by-stored-value"),
            pytest.param([_IntegralLie(1.0), 1], id="float-subclass-by-stored-integer"),
            pytest.param([_BytesLie(1), 1], id="integer-subclass-by-stored-bytes"),
            pytest.param([_DigitsLie(1), Decimal(1)], id="decimal-subclass-by-stored-digits"),
            pytest.param(
                [_FractionPartsLie(3, 2), Fraction(3, 2)],
                id="fraction-subclass-by-stored-parts",
            ),
            pytest.param(
                [_ComplexPartsLie(1, 2), complex(1, 2)],
                id="complex-subclass-by-stored-parts",
            ),
            pytest.param(
                [_IteratesNothing({"a": 1}), {"a": 1}],
                id="dict-subclass-by-stored-items",
            ),
            pytest.param(
                [_BytesOfZ(b"a"), bytearray(b"a")],
                id="bytearray-subclass-by-stored-contents",
            ),
            pytest.param(
                [_TimeAtFive(1, 2, 3, 4, tzinfo=dt.UTC), dt.time(1, 2, 3, 4, tzinfo=dt.UTC)],
                id="time-subclass-by-stored-clock",
            ),
            pytest.param(
                [
                    _DatetimeAtFive(2026, 1, 1, 1, 2, 3, 4, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 1, 1, 2, 3, 4, tzinfo=dt.UTC),
                ],
                id="datetime-subclass-by-stored-clock",
            ),
            pytest.param(
                [
                    _DayCountLie(2026, 1, 2, tzinfo=dt.UTC),
                    dt.datetime(2026, 1, 2, tzinfo=dt.UTC),
                ],
                id="datetime-subclass-by-stored-date",
            ),
            pytest.param(
                [
                    _Marked(1),
                    {"value": 1, "keyword": 0, "unhashed": 0, "_private": 0, "measured": 0},
                ],
                id="dataclass-without-class-and-init-only-fields",
            ),
            pytest.param(
                [
                    _Secret(
                        name="a",
                        internal="p",
                    ),
                    {"name": "a", "internal": "p"},
                ],
                id="model-counts-its-excluded-field",
            ),
            pytest.param(
                [_OutputAlias(value=1), {"value": 1}],
                id="model-named-despite-output-alias",
            ),
            pytest.param(
                [_InputAlias.model_construct(value=1), {"value": 1}],
                id="model-named-despite-input-alias",
            ),
            pytest.param([_SetIterNine({1}), {9}], id="set-subclass-by-its-iteration"),
            pytest.param(
                [_FrozenIterNine({1}), frozenset({9})],
                id="frozenset-subclass-by-its-iteration",
            ),
            pytest.param([_DequeIterNine([1]), [9]], id="deque-subclass-by-its-iteration"),
            pytest.param(
                [
                    memoryview(bytearray(b"x")),
                    *[memoryview(bytearray(str(number).encode())) for number in range(1000)],
                    b"x",
                ],
                id="unhashable-met-past-1000-unhashable",
            ),
            pytest.param(
                [memoryview(bytearray(b"x")), *range(1000), memoryview(bytearray(b"x"))],
                id="unhashable-met-past-1000-items",
            ),
        ],
    )
    def test_duplicates_rejected(self, items: list[JsonValue | BaseModel]) -> None:
        """Equal JSON instances, `1` and `1.0` included, raise `ValueError`."""
        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items(items)

    @pytest.mark.skipif(
        not hasattr(builtins, "frozendict"),
        reason="`frozendict` is builtin from Python 3.15",
    )
    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(lambda: [_frozen({"a": 1}), {"a": 1}], id="before-dict"),
            pytest.param(lambda: [{"a": 1}, _frozen({"a": 1})], id="after-dict"),
            pytest.param(lambda: [[_frozen({"a": 1})], [{"a": 1.0}]], id="nested"),
        ],
    )
    def test_frozen_dict_beside_dict_rejected(self, build: _BuildItems) -> None:
        """A builtin `frozendict` dumps as an object, so it meets the `dict` of its content."""
        items = build()

        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items(items)

    @pytest.mark.skipif(
        not hasattr(builtins, "frozendict"),
        reason="`frozendict` is builtin from Python 3.15",
    )
    def test_frozen_dict_boolean_kept_apart(self) -> None:
        """A builtin `frozendict` holding `true` stays apart from one holding `1`."""
        items = [_frozen({"a": 1}), _frozen({"a": True})]

        assert _ensure_unique_items(items) is items

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(_Item(), id="model"),
            pytest.param(_Mapped(a=1), id="dict"),
            pytest.param(_Listed([1]), id="list"),
            pytest.param(_Whole(1.5), id="float"),
        ],
    )
    def test_proxy_compared_by_equality(self, value: _Item | _Mapped | _Listed | _Whole) -> None:
        """A proxy, whose `__class__` is not its type, meets what it wraps by `==`."""
        proxy = weakref.proxy(value)
        beside = [proxy, 7]

        assert _ensure_unique_items(beside) is beside
        for items in ([proxy, value], [value, proxy]):
            with pytest.raises(ValueError, match="Array items must be unique"):
                _ensure_unique_items(items)

    @pytest.mark.parametrize(
        "value",
        [
            pytest.param(_Mapped(a=1), id="dict"),
            pytest.param(_Listed([1]), id="list"),
        ],
    )
    def test_proxy_root_compared_by_equality(self, value: _Mapped | _Listed) -> None:
        """A `RootModel` holding a proxy meets one holding what it wraps by `==`."""
        proxied = _Held.model_construct(weakref.proxy(value))
        plain = _Held.model_construct(value)
        beside = [proxied, 7]

        assert _ensure_unique_items(beside) is beside
        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items([proxied, plain])

    def test_model_stand_in_compared_by_equality(self) -> None:
        """A spec mock or a proxy of a `RootModel`, whose type is no model, is met by `==`."""
        model = _Held([1])
        arrays: list[list[_Held | Mock | int | list[int]]] = [
            [Mock(spec=_Held), 7],
            [_Held.model_construct(Mock(spec=_Held)), 7],
            [weakref.proxy(model), [1]],
            [[1], weakref.proxy(model)],
        ]

        for items in arrays:
            assert _ensure_unique_items(items) is items

    def test_deep_nesting_compared(self) -> None:
        """Two separate arrays nested past the recursion limit are compared without error."""
        first: JsonValue = 1
        second: JsonValue = 1.0
        for _ in range(5000):
            first = [first]
            second = [second]

        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items([first, second])

    def test_deep_names_compared(self) -> None:
        """Two object names nested past the recursion limit are compared without error."""
        first: Hashable = 1
        second: Hashable = 1.0
        for _ in range(5000):
            first = (first,)
            second = (second,)

        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items([{first: 0}, {second: 0}])

    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(lambda: [_holding_itself()], id="list-holding-itself"),
            pytest.param(lambda: [_holding_itself()] * 2, id="list-holding-itself-twice"),
            pytest.param(lambda: [_holding_itself(), []], id="list-holding-itself-beside-empty"),
            pytest.param(_holding_each_other, id="lists-holding-each-other"),
            pytest.param(
                lambda: _holding_each_other()[::-1],
                id="lists-holding-each-other-reversed",
            ),
            pytest.param(lambda: [_dict_naming_itself()], id="dict-holding-itself"),
            pytest.param(lambda: [_model_holding_itself()], id="model-holding-itself"),
            pytest.param(lambda: [_model_holding_a_cycle()], id="cycle-past-the-first-model"),
            pytest.param(lambda: [_model_through_a_list()], id="model-through-a-list"),
            pytest.param(lambda: [[_model_through_a_list()]], id="model-through-a-list-inside"),
            pytest.param(
                lambda: [_unkeyable_cycle()],
                id="list-holding-itself-behind-an-unkeyable-leaf",
            ),
            pytest.param(
                lambda: [_proxied_cycle()],
                id="list-holding-itself-behind-a-proxy",
            ),
        ],
    )
    def test_cycle_refused(self, build: _BuildItems) -> None:
        """A value holding itself is refused whatever the item order, as Pydantic refuses it."""
        items = build()

        with pytest.raises(ValueError, match="Array items hold themselves"):
            _ensure_unique_items(items)

    def test_root_chain_built_per_read(self) -> None:
        """A chain of models built per read is followed to its end, as its dump is."""
        items: list[_Link | int] = [_Link(3), 1]

        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items(items)

    def test_root_chain_cap(self) -> None:
        """A chain of exactly `_MAX_DEPTH` models is followed; one model more is refused."""
        longest: list[_Link] = [_Link(99_999)]

        longer: list[_Link] = [_Link(100_000)]

        assert _ensure_unique_items(longest) is longest
        with pytest.raises(ValueError, match="chain of more than 100000 root models"):
            _ensure_unique_items(longer)

    @pytest.mark.parametrize(
        "order",
        [
            pytest.param(slice(None), id="shorter-first"),
            pytest.param(slice(None, None, -1), id="longer-first"),
        ],
    )
    def test_chain_cap_on_shared_model(self, order: slice) -> None:
        """A chain unwrapped by an earlier item counts in full when a later one holds it longer."""
        chain = _chain(models=100_000)
        longer = _SelfHeld(None)
        longer.root = chain
        items: list[_SelfHeld | list[_SelfHeld]] = [chain, [longer]]
        same_length = _SelfHeld(None)
        same_length.root = chain.root
        accepted: list[_SelfHeld | list[_SelfHeld]] = [chain, [same_length]]

        assert _ensure_unique_items(accepted) is accepted
        with pytest.raises(ValueError, match="chain of more than 100000 root models"):
            _ensure_unique_items(items[order])

    def test_chain_count_carried_through_a_shared_model(self) -> None:
        """A model met again counts every model of its chain, those behind its first reuse too."""
        chain = _chain(models=99_998)
        middle = _SelfHeld(None)
        middle.root = chain
        outer = _SelfHeld(None)
        outer.root = middle
        longest = _SelfHeld(None)
        longest.root = outer
        items: list[_SelfHeld | list[_SelfHeld] | list[list[_SelfHeld]]] = [
            chain,
            [middle],
            [[longest]],
        ]

        with pytest.raises(ValueError, match="chain of more than 100000 root models"):
            _ensure_unique_items(items)

    def test_models_built_per_read_kept_apart(self) -> None:
        """Models a `root` builds per read stay alive, so a later one never takes a freed `id`."""
        items: list[_Rewrapped] = [_Rewrapped(1), _Rewrapped(2)]

        assert _ensure_unique_items(items) is items

    def test_endless_root_chain_refused(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A chain of models built per read that never ends is refused once it passes the cap."""
        reads: list[int] = []
        read = _NextLink.__get__

        def counted(
            descriptor: _NextLink,
            instance: _Link | None,
            owner: type,
        ) -> _Link | int:
            reads.append(id(instance))
            return read(descriptor, instance, owner)

        monkeypatch.setattr(_NextLink, "__get__", counted)

        endless: list[_Link] = [_Link(-1)]

        with pytest.raises(ValueError, match="chain of more than 100000 root models"):
            _ensure_unique_items(endless)

        assert len(reads) == _MAX_DEPTH

    def test_model_cycle_refused_where_unwrapped(self) -> None:
        """A chain leading back to a model it passed is refused by the unwrapping itself."""
        model = _model_holding_a_cycle()
        walked = _Walked()

        with pytest.raises(ValueError, match="Array items hold themselves"):
            _root_value(model, walked=walked)

    def test_shared_value_beside_copies(self) -> None:
        """A list reached twice in one item equals an item holding two copies of it."""
        inner: list[JsonValue] = [1]

        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items([[inner, inner], [[1], [1]]])

    def test_field_named_like_a_model_property(self) -> None:
        """A field shadowing a `BaseModel` property is read as the value sent, not the property."""
        with pytest.warns(UserWarning, match="shadows an attribute"):
            shadowing = create_model("Shadowing", model_extra=(int, ...))

        items: list[BaseModel] = [shadowing(model_extra=1), shadowing(model_extra=2)]

        assert _ensure_unique_items(items) is items

    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(lambda step: step * sys.hash_info.modulus, id="integers"),
            pytest.param(lambda step: -step * sys.hash_info.modulus, id="negative-integers"),
            pytest.param(lambda step: UUID(int=step * sys.hash_info.modulus), id="uuids"),
            pytest.param(
                lambda step: IPv6Address(step * sys.hash_info.modulus),
                id="ipv6-addresses",
            ),
            pytest.param(
                lambda step: IPv6Interface((step * sys.hash_info.modulus, 64)),
                id="ipv6-interfaces",
            ),
            pytest.param(lambda step: Decimal(step * sys.hash_info.modulus), id="decimals"),
            pytest.param(lambda step: Fraction(step * sys.hash_info.modulus, 7), id="fractions"),
            pytest.param(
                lambda step: Fraction(step * sys.hash_info.modulus),
                id="whole-fractions",
            ),
            pytest.param(lambda step: bytearray(step.to_bytes(3)), id="bytearrays"),
            pytest.param(lambda step: complex(step * sys.hash_info.modulus, 0.5), id="complexes"),
            pytest.param(lambda step: 0.75 * 2.0 ** (-61 * step), id="floats"),
            pytest.param(
                lambda step: dt.timedelta(
                    days=step,
                    seconds=step,
                    microseconds=step,
                ),
                id="durations",
            ),
            pytest.param(
                lambda step: dt.datetime(2026, 1, step, tzinfo=dt.UTC),
                id="aware-datetimes",
            ),
            pytest.param(lambda step: dt.time(step, tzinfo=dt.UTC), id="aware-times"),
        ],
    )
    def test_leaf_keys_hash_through_salted_text(
        self,
        build: _BuildStep,
    ) -> None:
        """A leaf whose own hash an input can pick is keyed only through `str` and `bytes`.

        Their hash is salted per process, so no input makes many keys share one hash and the
        `set` of numbers stays linear. Checked by the key's shape, not by a clock, which a busy
        machine slows.
        """

        def salted(key: Hashable) -> bool:
            if isinstance(key, tuple):
                return all(salted(part) for part in key)

            return key is None or isinstance(key, (str, bytes, bool, type))

        keys = [_leaf_key(build(step)) for step in range(1, 4)]

        assert all(key is not None and salted(key) for key in keys), keys
        assert len(set(keys)) == len(keys), keys

    @pytest.mark.parametrize(
        ("named", "unordered"),
        [
            pytest.param(False, False, id="array"),
            pytest.param(False, True, id="set"),
            pytest.param(True, False, id="object"),
        ],
    )
    def test_container_keys_hash_through_salted_bytes(
        self,
        *,
        named: bool,
        unordered: bool,
    ) -> None:
        """A container is keyed by its part numbers written as `bytes`, never as a tuple of them.

        A tuple of small integers hashes the same in every run, so an input can pick many arrays
        sharing one hash; `bytes` is salted per process. Checked by the key's shape, as above.
        """
        close = _Close(
            named=named,
            unordered=unordered,
            size=2,
            identity=0,
        )

        key = _container_key(close, values=[3, 5])

        assert isinstance(key, tuple)
        assert [type(part) for part in key] == [type, bytes]

    @pytest.mark.parametrize(
        "leaf",
        [
            pytest.param(float("nan"), id="float-nan"),
            pytest.param(float("inf"), id="float-infinity"),
            pytest.param(Decimal("NaN"), id="decimal-nan"),
            pytest.param(Decimal("Infinity"), id="decimal-infinity"),
            pytest.param(
                dt.datetime(2026, 1, 1, tzinfo=dt.UTC).replace(tzinfo=None),
                id="naive-datetime",
            ),
            pytest.param(dt.time(12), id="naive-time"),
            pytest.param(
                _FarDatetime(2020, 1, 1, tzinfo=_OrdinalZone()),
                id="aware-datetime-without-day-count",
            ),
            pytest.param(_HiddenDuration(), id="hidden-duration"),
        ],
    )
    def test_own_hash_leaves_keyed(self, leaf: Hashable) -> None:
        """A leaf a kind's key leaves to its own hash still gets a key, so no `==` scan runs."""
        assert _leaf_key(leaf) == (None, leaf)

    @pytest.mark.parametrize(
        "zero",
        [
            pytest.param(Decimal(0), id="zero"),
            pytest.param(Decimal("-0"), id="negative-zero"),
            pytest.param(Decimal("0E+5"), id="zero-with-exponent"),
        ],
    )
    def test_decimal_zero_keyed(self, zero: Decimal) -> None:
        """Every `Decimal` zero is keyed by the same digits, as every other finite one is."""
        assert _leaf_key(zero) == (Decimal, "0")

    @pytest.mark.parametrize(
        ("numerator", "denominator"),
        [
            pytest.param(_UnindexedInteger(1), _ForeignInteger(2), id="numerator"),
            pytest.param(_ForeignInteger(1), _UnindexedInteger(2), id="denominator"),
        ],
    )
    def test_fraction_of_unindexed_part_unkeyed(
        self,
        numerator: _ForeignNumber,
        denominator: _ForeignNumber,
    ) -> None:
        """A `Fraction` with a part refusing `__index__` gets no key, as such an integer alone."""
        fraction = _foreign_fraction(numerator, denominator=denominator)

        assert _fraction_key(fraction) is None

    def test_endless_item_refused(self) -> None:
        """An item built anew on every read, which would never end, is refused at the depth cap."""
        items: list[_Node] = [_Node(depth=0)]

        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items(items)

    def test_depth_cap(self) -> None:
        """An item nesting 100000 containers is checked, and one nesting a container more is not.

        The leaf at the bottom adds no depth, so the same value twice is refused as a duplicate.
        """
        nested = _nested(1, times=100_000)

        assert _ensure_unique_items([nested]) == [nested]
        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items([nested, nested])
        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items([[nested]])

    @pytest.mark.parametrize(
        "build",
        [
            pytest.param(lambda: _nested(1, times=100_000), id="keyable"),
            pytest.param(lambda: _nested(SimpleNamespace(a=1), times=100_000), id="unkeyable"),
            pytest.param(
                lambda: [_nested(1, times=99_999), SimpleNamespace(a=1)],
                id="unkeyable-after-a-deep-value",
            ),
        ],
    )
    @pytest.mark.parametrize(
        "order",
        [
            pytest.param(slice(None), id="shallow-first"),
            pytest.param(slice(None, None, -1), id="deeper-first"),
        ],
    )
    def test_depth_cap_on_shared_value(
        self,
        build: _BuildNested,
        order: slice,
    ) -> None:
        """A value walked by an earlier item counts at its full depth when a later one nests it."""
        nested = build()
        items: list[_NestedType] = [nested, [nested]]

        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items(items[order])

    def test_proxy_adds_no_depth(self) -> None:
        """A proxy counts as a leaf toward the depth cap, so its list nests one level."""
        value = _Listed([1])
        core: list[_NestedType] = [weakref.proxy(value)]
        deepest: list[_NestedType] = [core, _nested(core, times=_MAX_DEPTH - 1)]
        deeper: list[_NestedType] = [core, _nested(core, times=_MAX_DEPTH)]

        assert _ensure_unique_items(deepest) is deepest
        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items(deeper)

    def test_closed_container_depth(self) -> None:
        """A closed container counts only its own depth, and leaves the path it was opened on."""
        shared: list[_NestedType] = [1]
        beside: list[_NestedType] = [
            [_nested(1, times=50_000), shared],
            _nested(shared, times=60_000),
        ]

        inner: list[_NestedType] = [1]
        closed: list[_NestedType] = [inner, _nested(1, times=60_000)]
        after: list[_NestedType] = [_nested(closed, times=60_000)]

        assert _ensure_unique_items(beside) is beside
        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items(after)

    def test_shared_value_met_again_keeps_its_depth(self) -> None:
        """A value met a second time adds its own depth once, so the limit itself passes."""
        shared: list[_NestedType] = []
        outer: list[_NestedType] = [shared]
        items: list[_NestedType] = [shared, outer, _nested(outer, times=_MAX_DEPTH - 2)]

        assert _ensure_unique_items(items) is items

    def test_shared_value_beside_deep_one_keeps_its_depth(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A value closed after a deep sibling counts only its own depth when met again."""
        monkeypatch.setattr("pydantic_jsonschema.converters._metadata._MAX_DEPTH", 100)
        shared: list[_NestedType] = [1]
        items: list[_NestedType] = [[_nested(1, times=60), shared], _nested(shared, times=60)]

        assert _ensure_unique_items(items) is items

    def test_first_numbered_list_keeps_its_number(self) -> None:
        """The list numbered first, met again, keeps its number, so `True` and `1` stay apart."""
        shared: list[_NestedType] = []
        with_boolean: list[_NestedType] = [shared, True]
        with_integer: list[_NestedType] = [shared, 1]
        items: list[_NestedType] = [with_boolean, with_integer]

        assert _ensure_unique_items(items) is items

    def test_proxy_beside_shared_value_keeps_its_depth(self) -> None:
        """A value walked beside a proxy counts at its full depth when a later item nests it."""
        value = _Listed([1])
        shared = _nested(1, times=100)
        holder: list[_NestedType] = [shared]
        items: list[_NestedType] = [
            shared,
            [weakref.proxy(value), holder],
            _nested(holder, times=_MAX_DEPTH - 100),
        ]

        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items(items)

    @pytest.mark.parametrize(
        ("core", "depth"),
        [
            pytest.param([], 1, id="empty-list"),
            pytest.param([1, [1, [1]]], 3, id="nested-lists"),
        ],
    )
    def test_depth_cap_on_shared_core(
        self,
        core: list[_NestedType],
        depth: int,
    ) -> None:
        """A value an earlier item holds counts its own depth when a later item nests it."""
        deepest: list[_NestedType] = [core, _nested(core, times=_MAX_DEPTH - depth)]
        deeper: list[_NestedType] = [core, _nested(core, times=_MAX_DEPTH - depth + 1)]

        assert _ensure_unique_items(deepest) is deepest
        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items(deeper)

    def test_depth_cap_through_two_shared_values(self) -> None:
        """Depths add up through two shared values that each hold a leaf that cannot hash."""
        inner = _nested(SimpleNamespace(a=1), times=99_999)
        outer: list[_NestedType] = [inner]

        with pytest.raises(ValueError, match="nest deeper than 100000 containers"):
            _ensure_unique_items([inner, outer, [outer]])

    def test_wide_item_not_refused(self) -> None:
        """The depth cap counts containers open at once, not every container an item holds."""
        items: list[list[list[int]]] = [[[step] for step in range(100_001)]]

        assert _ensure_unique_items(items) is items

    def test_opened_containers_kept_alive(self) -> None:
        """Every container one item opens stays alive while it is keyed, so no `id` is reused."""
        _HANDED.clear()
        items: list[list[_Kept]] = [[_Kept(value=deque([step])) for step in range(50)]]

        assert _ensure_unique_items(items) is items
        assert len(_HANDED) == len(items[0])

    def test_shared_container_walked_once_per_array(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A container every item shares is read once for the whole array, not once per item."""
        reads: list[int] = []
        read = _content

        def counted(item: JsonValue, /) -> list[JsonValue] | dict[Hashable, JsonValue]:
            reads.append(id(item))
            return read(item)

        monkeypatch.setattr("pydantic_jsonschema.converters._metadata._content", counted)
        shared: list[JsonValue] = [[1, 2]]
        items: list[JsonValue] = [[shared, step] for step in range(3)]

        assert _ensure_unique_items(items) is items
        assert reads.count(id(shared)) == 1

    def test_unkeyable_container_walked_once_per_array(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A shared container holding a leaf that cannot hash is read once, then known as such."""
        reads: list[int] = []
        read = _content

        def counted(item: JsonValue, /) -> list[JsonValue] | dict[Hashable, JsonValue]:
            reads.append(id(item))
            return read(item)

        monkeypatch.setattr("pydantic_jsonschema.converters._metadata._content", counted)
        inner: list[SimpleNamespace] = [SimpleNamespace(a=1)]
        outer: list[list[SimpleNamespace]] = [inner]
        items: list[list[list[SimpleNamespace] | list[list[SimpleNamespace]] | int]] = [
            [inner, 0],
            [outer, 1],
            [outer, 2],
        ]

        assert _ensure_unique_items(items) is items
        assert (reads.count(id(inner)), reads.count(id(outer))) == (1, 1)

    def test_root_model_unwrapped_once_per_array(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A `RootModel` every item shares has its chain read once for the whole array."""
        reads: list[int] = []
        read = _NextLink.__get__

        def counted(
            descriptor: _NextLink,
            instance: _Link | None,
            owner: type,
        ) -> _Link | int:
            reads.append(id(instance))
            return read(descriptor, instance, owner)

        monkeypatch.setattr(_NextLink, "__get__", counted)
        _ensure_unique_items([_Link(3)])
        alone = len(reads)

        reads.clear()
        head = _Link(3)
        items: list[list[_Link | int]] = [[head, step] for step in range(3)]

        assert _ensure_unique_items(items) is items
        assert len(reads) == alone

    def test_shared_root_model_keyed_by_its_value(self) -> None:
        """A `RootModel` met again by a later item counts as what it holds, not as a cycle."""
        head = _Link(3)

        with pytest.raises(ValueError, match="Array items must be unique"):
            _ensure_unique_items([[head, 0], [head, 1], [1, 1]])

    def test_keys_hold_no_frozenset(self) -> None:
        """No key is a `frozenset`, whose hash an input picks once object names are numbered."""
        walked = _Walked()
        _json_key([{"a": 1, "b": {"c": [2]}}, {3, 4}], walked=walked)

        assert not [
            key
            for key in walked.numbers
            if isinstance(key, frozenset)
            or (isinstance(key, tuple) and any(isinstance(part, frozenset) for part in key))
        ]

    def test_shared_values_walked_once(self) -> None:
        """A value reached twice through one item is keyed once, so shared nesting ends fast."""
        shared: JsonValue = 1
        for _ in range(64):
            shared = [shared, shared]

        items: list[JsonValue] = [shared, 1]

        assert _ensure_unique_items(items) is items
