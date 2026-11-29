"""Small formatting helpers shared by the API and the admission engine."""

from __future__ import annotations

from typing import Optional, Union

Number = Union[int, float]


def display_number(value: Optional[float]) -> Optional[Number]:
    """Return a JSON-friendly number.

    Integral values are rendered as ``int`` so that a 100 Mbps circuit is
    serialised as ``100`` instead of ``100.0``.  All arithmetic is still done
    with floats (capacities and bandwidths may be fractional).
    """

    if value is None:
        return None
    number = float(value)
    if number.is_integer():
        return int(number)
    return number
