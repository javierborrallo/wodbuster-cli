"""Booking rules: list, book and cancel classes."""

from datetime import date, time

from .client import WodBusterClient, WriteReply
from .errors import Unreachable
from .matching import find
from .models import WEEKDAYS, Action, GymClass, Outcome, Result

BOOKABLE = "Inscribible"
BOOKED = "Borrable"
WAITING = "Avisable"
FINISHED = "Finalizada"
EXPECTED = {Action.BOOK: {BOOKED}, Action.CANCEL: {BOOKABLE, WAITING}}
NOT_APPLIED = {Action.BOOK: {BOOKABLE, WAITING}, Action.CANCEL: {BOOKED}}
CHECK = "Check the platform before trying again."


def _same_class(before: GymClass, after: GymClass) -> bool:
    return (before.id, before.date, before.time, before.activity) == (
        after.id, after.date, after.time, after.activity)


class BookingService:
    def __init__(self, client: WodBusterClient) -> None:
        self._client = client

    def list_classes(self, day: date) -> tuple[GymClass, ...]:
        return self._client.load_day(day)

    def book(self, day: date, weekday: str, at: time, activity: str) -> Result:
        return self._run(Action.BOOK, day, weekday, at, activity, False)

    def cancel(self, day: date, weekday: str, at: time, activity: str,
               accept_losing_spot: bool = False) -> Result:
        return self._run(Action.CANCEL, day, weekday, at, activity, accept_losing_spot is True)

    def _run(self, action: Action, day: date, weekday: str, at: time, activity: str,
             consent: bool) -> Result:
        requested = f"{activity}, {weekday} {day.isoformat()} {at.hour:02d}:{at.minute:02d}"
        if not isinstance(weekday, str) or weekday.casefold() != WEEKDAYS[day.weekday()].casefold():
            return Result(Outcome.DATE_MISMATCH, action,
                          message=f"The date does not fall on the weekday: {requested}.")
        if not isinstance(activity, str):
            return Result(Outcome.NO_MATCH, action,
                          message=f"No class matches: the activity is not text, {weekday} {day.isoformat()}.")
        match = find(self._client.load_day(day), at, activity)
        if match.gym_class is None:
            text = "No class matches" if match.outcome is Outcome.NO_MATCH else "Several classes match"
            return Result(match.outcome, action, alternatives=match.alternatives,
                          message=f"{text}: {requested}.")
        gym_class = match.gym_class
        early = self._precheck(action, gym_class, consent)
        if early is not None:
            return early
        return self._write(action, gym_class)

    @staticmethod
    def _precheck(action: Action, c: GymClass, consent: bool) -> Result | None:
        def result(outcome: Outcome, text: str) -> Result:
            return Result(outcome, action, c, message=f"{text}: {c.label}.")

        state = c.state
        if state == FINISHED:
            return result(Outcome.FINISHED, "The class is finished")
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
        if c.full and not consent:
            return result(Outcome.NEEDS_CONSENT,
                          "The class is full and the spot may be lost if you cancel")
        return None

    def _write(self, action: Action, before: GymClass) -> Result:
        reply: WriteReply | None = None
        try:
            reply = self._client.send(action, before)
        except Unreachable:
            pass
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
        if outcome is Outcome.DONE:
            text = "Booked" if action is Action.BOOK else "Cancelled"
        else:
            full_now = action is Action.BOOK and after.full
            text = "The platform rejected the request" + (" and the class is full now" if full_now else "")
        return Result(outcome, action, after, message=f"{text}: {after.label}.")

    @staticmethod
    def _judge(action: Action, before: GymClass, after: GymClass, reply: WriteReply | None) -> Outcome:
        if not _same_class(before, after):
            return Outcome.UNKNOWN
        expected = after.state in EXPECTED[action]
        if reply is None or (reply.correct and not reply.needs_approval):
            return Outcome.DONE if expected else Outcome.UNKNOWN
        if not reply.correct and not reply.needs_approval and after.state in NOT_APPLIED[action]:
            return Outcome.REJECTED
        return Outcome.UNKNOWN

    @staticmethod
    def _unknown(action: Action, c: GymClass) -> Result:
        return Result(Outcome.UNKNOWN, action, c,
                      message=f"The result is unknown: {c.label}. {CHECK}")
