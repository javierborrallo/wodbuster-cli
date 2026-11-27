"""Pure matching of a requested class against a day's classes."""

import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import time

from .models import GymClass, Outcome


def _is_mark(c: str) -> bool:
    return unicodedata.category(c).startswith("M")


def _spaced(text: str) -> str:
    """Remove marks. Replace each symbol with a space."""
    return "".join(c if c.isalnum() else " " for c in text if not _is_mark(c))


def normalise(name: str) -> str:
    """Remove accents, case and symbols. A run of symbols or spaces becomes one space."""
    decomposed = unicodedata.normalize("NFKD", _spaced(name))
    return " ".join(_spaced(decomposed).casefold().split())


@dataclass(frozen=True)
class Match:
    gym_class: GymClass | None
    outcome: Outcome | None
    alternatives: tuple[GymClass, ...]


def _minute(at: time) -> tuple[int, int]:
    return (at.hour, at.minute)


def find(classes: Sequence[GymClass], at: time, activity: str) -> Match:
    """Find the one class at the time with the same text, or else with the same normalised name."""
    wanted = normalise(activity)
    same_time = [c for c in classes if _minute(c.time) == _minute(at)]
    if not wanted:
        return Match(None, Outcome.NO_MATCH, tuple(same_time))
    found = [c for c in same_time if c.activity == activity]
    if not found:
        found = [c for c in same_time if normalise(c.activity) == wanted]
    if len(found) == 1:
        return Match(found[0], None, ())
    if found:
        return Match(None, Outcome.AMBIGUOUS, tuple(found))
    near = [c for c in classes if c in same_time or normalise(c.activity) == wanted]
    return Match(None, Outcome.NO_MATCH, tuple(near))


def select(names: Sequence[Sequence[str]], activity: str) -> tuple[int, ...]:
    """Return the indexes whose names hold the text. If none, the indexes whose names hold the normalised name."""
    wanted = normalise(activity)
    if not wanted:
        return ()
    exact = tuple(i for i, group in enumerate(names) if activity in group)
    if exact:
        return exact
    return tuple(i for i, group in enumerate(names) if any(normalise(n) == wanted for n in group))
