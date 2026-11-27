"""Booking rules: list, book and cancel classes."""

from datetime import date, time

from .client import WodBusterClient, WriteReply
from .errors import Unreachable
from .matching import find
from .models import WEEKDAYS, Action, Day, DayWods, GymClass, ListedBooking, Outcome, Result, Services

BOOKABLE = "Inscribible"
BOOKED = "Borrable"
WAITING = "Avisable"
FINISHED = "Finalizada"
EXPECTED = {Action.BOOK: {BOOKED}, Action.CANCEL: {BOOKABLE, WAITING}}
NOT_APPLIED = {Action.BOOK: {BOOKABLE, WAITING}, Action.CANCEL: {BOOKED}}
DONE_TEXT = {Action.BOOK: "Booked", Action.CANCEL: "Cancelled",
             Action.JOIN: "Joined the waiting list", Action.LEAVE: "Left the waiting list"}
CHECK = "Check the platform before trying again."


def _same_class(before: GymClass, after: GymClass) -> bool:
    return (before.id, before.date, before.time, before.activity) == (
        after.id, after.date, after.time, after.activity)


class BookingService:
    def __init__(self, client: WodBusterClient) -> None:
        self._client = client

    def list_classes(self, day: date) -> tuple[GymClass, ...]:
        return self._client.load_day(day)

    def list_day(self, day: date) -> Day:
        return self._client.load_day_opening(day)

    def list_wods(self, day: date) -> DayWods:
        return self._client.load_wods(day)

    def bookings(self) -> tuple[Services, tuple[ListedBooking, ...]]:
        """Read the bookings and waits of the window and join each one to its class."""
        services = self._client.read_services()
        days = {day: self._client.load_day(day) for day in sorted({b.date for b in services.bookings})}
        listed: list[ListedBooking] = []
        for booking in services.bookings:
            found = next((c for c in days[booking.date] if c.id == booking.id), None)
            if found is None:
                listed.append(ListedBooking(booking.date, booking.time, None, None, booking.waiting))
            else:
                listed.append(ListedBooking(booking.date, found.time, found.activity, found.state,
                                            booking.waiting))
        listed.sort(key=lambda item: (item.date, item.time, item.waiting))
        return services, tuple(listed)

    def credits(self) -> Services:
        return self._client.read_services()

    def book(self, day: date, weekday: str, at: time, activity: str) -> Result:
        return self._run(Action.BOOK, day, weekday, at, activity)

    def cancel(self, day: date, weekday: str, at: time, activity: str, *, late: bool = False) -> Result:
        return self._run(Action.CANCEL, day, weekday, at, activity, late=late)

    def join(self, day: date, weekday: str, at: time, activity: str) -> Result:
        return self._run(Action.JOIN, day, weekday, at, activity)

    def leave(self, day: date, weekday: str, at: time, activity: str) -> Result:
        return self._run(Action.LEAVE, day, weekday, at, activity)

    def _run(self, action: Action, day: date, weekday: str, at: time, activity: str, *,
             late: bool = False) -> Result:
        requested = f"{activity}, {weekday} {day.isoformat()} {at.hour:02d}:{at.minute:02d}"
        if not isinstance(weekday, str) or weekday.casefold() != WEEKDAYS[day.weekday()].casefold():
            return Result(Outcome.DATE_MISMATCH, action,
                          message=f"The date does not fall on the weekday: {requested}.")
        if not isinstance(activity, str):
            return Result(Outcome.NO_MATCH, action,
                          message=f"No class matches: the activity is not text, {weekday} {day.isoformat()}.")
        loaded = self._client.load_day_opening(day)
        if not loaded.classes and loaded.opens_in is not None:
            return Result(Outcome.NOT_PUBLISHED, action, opens_in=loaded.opens_in,
                          message=f"The schedule for this day is not published yet: {requested}.")
        match = find(loaded.classes, at, activity)
        if match.gym_class is None:
            text = "No class matches" if match.outcome is Outcome.NO_MATCH else "Several classes match"
            return Result(match.outcome, action, alternatives=match.alternatives,
                          message=f"{text}: {requested}.")
        gym_class = match.gym_class
        early = self._precheck(action, gym_class)
        if early is not None:
            return early
        return self._write(action, gym_class, late)

    @staticmethod
    def _precheck(action: Action, c: GymClass) -> Result | None:
        def result(outcome: Outcome, text: str) -> Result:
            return Result(outcome, action, c, message=f"{text}: {c.label}.")

        state = c.state
        if state == FINISHED:
            return result(Outcome.FINISHED, "The class is finished")
        if action is Action.JOIN:
            if c.waiting:
                return result(Outcome.ALREADY_WAITING, "You are already on the waiting list")
            if state == BOOKED:
                return result(Outcome.ALREADY_BOOKED, "You are already booked")
            if state == BOOKABLE:
                return result(Outcome.NOT_FULL, "The class has free spots: book it")
            return None if state == WAITING else result(Outcome.UNSUPPORTED_STATE, "The class state is not supported")
        if action is Action.LEAVE:
            if c.waiting:
                return None
            if state in (BOOKABLE, WAITING, BOOKED):
                return result(Outcome.NOT_WAITING, "You are not on the waiting list")
            return result(Outcome.UNSUPPORTED_STATE, "The class state is not supported")
        if c.waiting:
            if action is Action.BOOK:
                return result(Outcome.FULL, "The class is full and you are on its waiting list")
            return result(Outcome.NOT_BOOKED, "You are not booked, you are on the waiting list; use waitlist leave")
        if action is Action.BOOK:
            if state == BOOKED:
                return result(Outcome.ALREADY_BOOKED, "You are already booked")
            if state == WAITING:
                return result(Outcome.FULL, "The class is full and nobody was put on a waiting list")
            return None if state == BOOKABLE else result(Outcome.UNSUPPORTED_STATE, "The class state is not supported")
        if state in (BOOKABLE, WAITING):
            return result(Outcome.NOT_BOOKED, "You are not booked")
        if state != BOOKED:
            return result(Outcome.UNSUPPORTED_STATE, "The class state is not supported")
        return None

    def _write(self, action: Action, before: GymClass, late: bool = False) -> Result:
        reply: WriteReply | None = None
        try:
            reply = self._client.send(action, before)
        except Unreachable:
            pass
        except Exception:
            return self._unknown(action, before)
        if late and reply is not None and reply.needs_confirm:
            try:
                reply = self._client.send(action, before, confirm=True)
            except Unreachable:
                reply = None
            except Exception:
                return self._unknown(action, before)
        try:
            after = next((c for c in self._client.load_day(before.date) if c.id == before.id), None)
        except Exception:
            after = None
        if after is None:
            return self._unknown(action, before)
        outcome = self._judge(action, before, after, reply)
        if outcome is Outcome.UNKNOWN:
            return self._unknown(action, after)
        if outcome is Outcome.LATE_CANCEL:
            return Result(outcome, action, after, message=(
                "Cancelling now is late: the class counts as attended and uses a credit. "
                f"Run cancel again with --late to cancel anyway: {after.label}."))
        if outcome is Outcome.DONE:
            text = DONE_TEXT[action]
            if action is Action.JOIN and after.state == BOOKED:
                text = "The platform gave you the spot, you are booked"
        else:
            full_now = action is Action.BOOK and after.full
            text = "The platform rejected the request" + (" and the class is full now" if full_now else "")
        message = f"{text}: {after.label}."
        if outcome is Outcome.DONE and action is Action.CANCEL and before.full:
            message += " The class was full, so you may not get the spot back."
        return Result(outcome, action, after, message=message)

    @staticmethod
    def _judge(action: Action, before: GymClass, after: GymClass, reply: WriteReply | None) -> Outcome:
        if not _same_class(before, after):
            return Outcome.UNKNOWN
        if action is Action.CANCEL and reply is not None and reply.needs_confirm:
            late = not after.waiting and after.state == BOOKED
            return Outcome.LATE_CANCEL if late else Outcome.UNKNOWN
        if action is Action.JOIN:
            expected = after.waiting or after.state == BOOKED
        elif action is Action.LEAVE:
            expected = not after.waiting and after.state in (BOOKABLE, WAITING)
        else:
            expected = not after.waiting and after.state in EXPECTED[action]
        if reply is None or (reply.correct and not reply.needs_approval):
            return Outcome.DONE if expected else Outcome.UNKNOWN
        if not reply.correct and not reply.needs_approval and after.state in NOT_APPLIED[action]:
            return Outcome.REJECTED
        return Outcome.UNKNOWN

    @staticmethod
    def _unknown(action: Action, c: GymClass) -> Result:
        return Result(Outcome.UNKNOWN, action, c,
                      message=f"The result is unknown: {c.label}. {CHECK}")
