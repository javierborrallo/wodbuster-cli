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


class UsageError(BookingError):
    code = "usage_error"
