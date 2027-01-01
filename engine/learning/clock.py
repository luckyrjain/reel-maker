"""The one clock of the learning module. A "day" is always the household's (SES-1), never the
server's: a container runs in UTC, where an Indian morning is still yesterday."""
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from api.config import settings


def now() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)  # SQLite drops the zone


def learning_day(at: datetime) -> date:
    return aware(at).astimezone(ZoneInfo(settings.household_timezone)).date()


def today() -> date:
    return learning_day(now())
