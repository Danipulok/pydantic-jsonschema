"""Expected values that depend on the installed `pydantic`."""

import re
from typing import Final

from pydantic import VERSION

__all__ = [
    "TOO_LONG_DICT_MESSAGE",
]

_PYDANTIC_VERSION: Final[tuple[int, ...]] = tuple(map(int, re.findall(r"\d+", VERSION)[:3]))

# `pydantic 2.14.2` checks `max_length` while building the dict and no longer reports the
#  length: `not more` instead of `not 3`. Drop the branch once the floor reaches `2.14.2`.
#  https://github.com/pydantic/pydantic/blob/aa540acc29960fb394312cf97d888c99f9686814/pydantic-core/src/validators/list.rs#L96-L109
TOO_LONG_DICT_MESSAGE: Final[str] = (
    "Dictionary should have at most 2 items after validation, not more"
    if _PYDANTIC_VERSION >= (2, 14, 2)
    else "Dictionary should have at most 2 items after validation, not 3"
)
