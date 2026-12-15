"""Registerklok: echte tijd plus een offset die alleen in demostand vooruit kan.

The lifecycle, OpenFGA conditions and audit entries use the same test clock.
Agent assertions use wall time.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from lifecycle.duration import MAX_DURATION


def parse_timestamp(text: str) -> datetime:
    """Zet een SCIM/ISO 8601-dateTime om in een tijdzonebewuste `datetime` (UTC).

    Raises:
        ValueError: Bij een onleesbare of tijdzoneloze waarde, of een tijdstip dat in UTC buiten
            het bereik van `datetime` valt.
    """
    value = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError(f"tijdstip {text!r} heeft geen tijdzone; gebruik bijvoorbeeld ...Z")
    try:
        return value.astimezone(UTC)
    except OverflowError as error:
        raise ValueError(f"tijdstip {text!r} valt in UTC buiten het datumbereik") from error


def iso(timestamp: datetime) -> str:
    """Tijd als ISO 8601 in UTC met `Z`, op milliseconden."""
    return timestamp.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class Clock:
    """Klok met een vooruit te zetten offset.

    Args:
        demostand: Alleen dan mag de offset veranderen.
    """

    def __init__(self, demo_mode: bool = False) -> None:
        self.demo_mode = demo_mode
        self._offset = timedelta(0)

    @property
    def offset(self) -> timedelta:
        """Huidige offset ten opzichte van de echte tijd."""
        return self._offset

    def now(self) -> datetime:
        """Registertijd (UTC)."""
        return datetime.now(UTC) + self._offset

    def recovery(self, offset: timedelta) -> None:
        """Zet de offset terug na een herstart, zodat de registertijd niet terugspringt.

        Raises:
            PermissionError: Bij een offset buiten de demostand.
        """
        if offset and not self.demo_mode:
            raise PermissionError(
                "het logboek bevat demoklokstappen, maar DEMO_CLOCK staat uit; start met "
                "DEMO_CLOCK=1 of met een leeg register"
            )
        self._offset = offset

    def zet_forward(self, duration: timedelta) -> datetime:
        """Zet de klok vooruit; nooit terug.

        Raises:
            PermissionError: Buiten de demostand.
            ValueError: Bij een duur van nul of negatief, of een totale offset boven 100 jaar.
        """
        if not self.demo_mode:
            raise PermissionError("de registerklok kan alleen met DEMO_CLOCK=1 worden verzet")
        if duration <= timedelta(0):
            raise ValueError("de klok gaat alleen vooruit")
        if self._offset + duration > MAX_DURATION:
            raise ValueError(f"de demoklok staat maximaal {MAX_DURATION.days} dagen vooruit")
        self._offset += duration
        return self.now()
