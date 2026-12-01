"""
AuthHorizon Clock Utilities

Provides UTC wall-clock helpers and dependency hooks so date-dependent checks
and historical benchmark fixtures can accept an explicit reference_date without
relying on uninjected date.today() calls.
"""

from datetime import date, datetime, timezone


def get_utc_now() -> datetime:
    """Return current timezone-aware UTC timestamp."""
    return datetime.now(timezone.utc)


def get_reference_date() -> date:
    """Return current UTC calendar date (FastAPI-overridable in tests)."""
    return get_utc_now().date()
