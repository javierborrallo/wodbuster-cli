"""Data types of the booking core."""

from dataclasses import dataclass
from datetime import date, time
from enum import StrEnum

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class Action(StrEnum):
    BOOK = "book"
    CANCEL = "cancel"


class Outcome(StrEnum):
    DONE = "done"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    ALREADY_BOOKED = "already_booked"
    FULL = "full"
    FINISHED = "finished"
    NOT_BOOKED = "not_booked"
    NEEDS_CONSENT = "needs_consent"
    UNSUPPORTED_STATE = "unsupported_state"
    DATE_MISMATCH = "date_mismatch"
    NO_MATCH = "no_match"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class GymClass:
    id: str
    date: date
    time: time
    activity: str
    capacity: int
    booked: int
    state: str

    @property
    def full(self) -> bool:
        """True when booked reaches capacity."""
        return self.booked >= self.capacity

    @property
    def label(self) -> str:
        """Activity, weekday, date and time in a fixed English format."""
        day = WEEKDAYS[self.date.weekday()]
        return f"{self.activity}, {day} {self.date.isoformat()} {self.time.hour:02d}:{self.time.minute:02d}"


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    action: Action
    gym_class: GymClass | None = None
    alternatives: tuple[GymClass, ...] = ()
    message: str = ""
