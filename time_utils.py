"""Shared display-time formatting helpers."""

from datetime import datetime


def format_time_12h(value: str, *, pad_hour: bool = True) -> str:
    parsed = (
        datetime.fromisoformat(value)
        if "T" in value
        else datetime.strptime(value, "%H:%M")
    )
    formatted = parsed.strftime("%I:%M %p")
    return formatted if pad_hour else formatted.lstrip("0")
