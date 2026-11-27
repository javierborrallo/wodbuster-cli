"""Typed errors of the booking core."""


class BookingError(Exception):
    code = "booking_error"


class SessionExpired(BookingError):
    code = "session_expired"


class Blocked(BookingError):
    code = "blocked"


class UnexpectedResponse(BookingError):
    code = "unexpected_response"


class Unreachable(BookingError):
    code = "unreachable"


class ConfigError(BookingError):
    code = "config_error"


class BoxNotFound(ConfigError):
    code = "box_not_found"


class UsageError(BookingError):
    code = "usage_error"


class LoginRejected(BookingError):
    code = "login_rejected"

    def __init__(self, message: str = "login rejected", *, attempts_left: int | None = None) -> None:
        super().__init__(message)
        self.attempts_left = attempts_left


class LoginTimeout(BookingError):
    code = "login_timeout"
