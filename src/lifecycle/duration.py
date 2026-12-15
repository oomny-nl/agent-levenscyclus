"""ISO 8601-duren voor termijnen in het SCIM-record (`P90D`, `P14D`, `PT2S`).

Ondersteund: weken, dagen, uren, minuten en seconden; jaren en maanden niet (hun lengte hangt
van de kalender af). Dat is genoeg voor herbeoordelings- en bevestigingstermijnen.
"""

from __future__ import annotations

import re
from datetime import timedelta

_DURATION = re.compile(
    r"^P(?!$)(?:(?P<w>\d+)W)?(?:(?P<d>\d+)D)?"
    r"(?:T(?!$)(?:(?P<h>\d+)H)?(?:(?P<m>\d+)M)?(?:(?P<s>\d+(?:\.\d+)?)S)?)?$"
)
# Ruim boven elke zinnige termijn en ver binnen het bereik van `datetime`.
MAX_DURATION = timedelta(days=36525)


def parse_duration(text: str) -> timedelta:
    """Zet een ISO 8601-duur om in een `timedelta`.

    Args:
        tekst: Bijvoorbeeld `P90D`, `P2W`, `PT36H`, `PT2S` of `P1DT12H`.

    Returns:
        De duur.

    Raises:
        ValueError: Bij een lege, negatieve, kalenderafhankelijke (jaren, maanden), misvormde
            of te lange duur (meer dan 100 jaar).
    """
    found = _DURATION.match(text.strip())
    if found is None:
        raise ValueError(
            f"ongeldige ISO 8601-duur {text!r}; gebruik bijvoorbeeld P90D, P2W of PT2S "
            "(jaren en maanden worden niet ondersteund)"
        )
    parts = {k: float(v) for k, v in found.groupdict().items() if v is not None}
    try:
        duration = timedelta(
            weeks=parts.get("w", 0),
            days=parts.get("d", 0),
            hours=parts.get("h", 0),
            minutes=parts.get("m", 0),
            seconds=parts.get("s", 0),
        )
    except OverflowError:
        duration = MAX_DURATION + timedelta(days=1)
    if duration <= timedelta(0):
        raise ValueError(f"duur {text!r} moet groter dan nul zijn")
    if duration > MAX_DURATION:
        raise ValueError(f"duur {text!r} is langer dan het maximum van {MAX_DURATION.days} dagen")
    return duration
