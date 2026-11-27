"""Data types of the booking core."""

from dataclasses import dataclass
from datetime import date, time
from enum import StrEnum

WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


class Action(StrEnum):
    BOOK = "book"
    CANCEL = "cancel"
    JOIN = "waitlist_join"
    LEAVE = "waitlist_leave"


class Outcome(StrEnum):
    DONE = "done"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    ALREADY_BOOKED = "already_booked"
    FULL = "full"
    FINISHED = "finished"
    NOT_BOOKED = "not_booked"
    ALREADY_WAITING = "already_waiting"
    NOT_FULL = "not_full"
    NOT_WAITING = "not_waiting"
    UNSUPPORTED_STATE = "unsupported_state"
    DATE_MISMATCH = "date_mismatch"
    NO_MATCH = "no_match"
    AMBIGUOUS = "ambiguous"
    LATE_CANCEL = "late_cancel"
    NOT_PUBLISHED = "not_published"


@dataclass(frozen=True)
class GymClass:
    id: str
    date: date
    time: time
    activity: str
    capacity: int
    booked: int
    state: str
    waiting: bool = False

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
class Day:
    classes: tuple[GymClass, ...]
    opens_in: float | None = None


@dataclass(frozen=True)
class Result:
    outcome: Outcome
    action: Action
    gym_class: GymClass | None = None
    alternatives: tuple[GymClass, ...] = ()
    message: str = ""
    opens_in: float | None = None


@dataclass(frozen=True)
class Booking:
    id: str
    date: date
    time: time
    waiting: bool


@dataclass(frozen=True)
class Services:
    start: date
    end: date
    credits: int
    credits_end: date
    bookings: tuple[Booking, ...]


@dataclass(frozen=True)
class ListedBooking:
    date: date
    time: time
    activity: str | None
    state: str | None
    waiting: bool


@dataclass(frozen=True)
class Wod:
    activities: tuple[str, ...]
    board: str | None
    text: str
    images: tuple[str, ...]
    links: tuple[str, ...]


@dataclass(frozen=True)
class DayWods:
    wods: tuple[Wod, ...]
    opens_in: float | None = None


class WodStatus(StrEnum):
    FOUND = "found"
    NO_BOARD = "no_board"
    NOT_PUBLISHED = "not_published"
    CLASS_NOT_FOUND = "class_not_found"


@dataclass(frozen=True)
class BoardClass:
    id: str
    time: time
    activity: str
    board_id: str | None


@dataclass(frozen=True)
class DayBoards:
    classes: tuple[BoardClass, ...]
    wods_by_board: tuple[tuple[str, tuple[Wod, ...]], ...]

    def wods_of(self, board_id: str) -> tuple[Wod, ...]:
        """Return the wods of one board, or an empty tuple when the board has none."""
        for bid, wods in self.wods_by_board:
            if bid == board_id:
                return wods
        return ()


@dataclass(frozen=True)
class BookedWod:
    date: date
    time: time
    activity: str | None
    waiting: bool
    status: WodStatus
    wods: tuple[Wod, ...]
