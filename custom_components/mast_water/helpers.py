"""Pure helpers (no Home Assistant imports) so they can be tested standalone."""

from __future__ import annotations

import base64
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any


@dataclass(frozen=True)
class Reading:
    """One cumulative meter reading (m3) for a calendar day."""

    day: date
    value: float


@dataclass(frozen=True)
class Card:
    """A water card (meter) on the account."""

    number: str
    address: str
    source: str = "watermeter"


@dataclass(frozen=True)
class BillingPeriod:
    """One billed period from GetWaterCardConsumptions.

    ``end`` is the date of the closing meter reading (``lastReading``). Billing
    periods follow the water corporation's own calendar, not calendar months.
    ``shared_usage`` is the building's shared consumption allocated to this home.
    """

    end: date
    year: int | None
    period: int | None
    days: int | None
    private_usage: float | None
    shared_usage: float | None
    total_usage: float | None
    water_price: float | None
    sewage_price: float | None
    total_price: float | None


@dataclass(frozen=True)
class StatRow:
    """One hourly statistics row to import."""

    start: datetime  # timezone-aware, on the hour
    state: float
    sum: float


def clean_token(raw: str) -> str:
    """Return the bare JWT, tolerating a pasted 'Bearer ' prefix or quotes."""
    token = raw.strip().strip("'\"").strip()
    if token.lower().startswith("bearer "):
        token = token[7:].strip()
    return token


def _claim_time(token: str, claim: str) -> datetime | None:
    """Read a timestamp claim from a JWT without verifying it."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        return datetime.fromtimestamp(int(claims[claim]), tz=UTC)
    except (IndexError, ValueError, KeyError, TypeError):
        return None


def token_expiry(token: str) -> datetime | None:
    """Read the `exp` claim from a JWT without verifying it."""
    return _claim_time(token, "exp")


def token_issued(token: str) -> datetime | None:
    """Read the `iat` claim from a JWT without verifying it."""
    return _claim_time(token, "iat")


def parse_cards(payload: Any, source: str = "watermeter") -> list[Card]:
    """Parse GetWaterMeterCards into cards, skipping malformed entries."""
    if not isinstance(payload, list):
        raise ValueError("expected a list of cards")  # noqa: TRY004
    cards: list[Card] = []
    for item in payload:
        try:
            number = str(item["waterCardNumber"]).strip()
        except (KeyError, TypeError):
            continue
        if number:
            cards.append(Card(number, str(item.get("address") or "").strip(), source))
    return cards


def parse_readings(payload: Any) -> list[Reading]:
    """Parse the API response into sorted, de-duplicated daily readings."""
    if not isinstance(payload, list):
        raise ValueError("expected a list of readings")  # noqa: TRY004
    by_day: dict[date, float] = {}
    for item in payload:
        try:
            day = datetime.fromisoformat(item["readingDate"]).date()
            by_day[day] = float(item["reading"])
        except (KeyError, TypeError, ValueError):
            continue  # skip malformed entries
    return [Reading(d, v) for d, v in sorted(by_day.items())]


def _number(value: Any) -> float | None:
    """A finite number, or None for anything else (including bools)."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _whole(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def _day(value: Any) -> date | None:
    """Parse an ISO timestamp or a dd/mm/yyyy date into a day."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    date_part = text.replace("T", " ").split(" ")[0]
    try:
        return datetime.strptime(date_part, "%d/%m/%Y").date()
    except ValueError:
        return None


def parse_billing_periods(payload: Any) -> list[BillingPeriod]:
    """Parse GetWaterCardConsumptions into billed periods, oldest first.

    Entries without a usable closing-reading date are skipped, because the date
    is what places a period on the timeline.
    """
    if not isinstance(payload, list):
        raise TypeError("expected a list of billing periods")
    periods: dict[date, BillingPeriod] = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        end = _day(item.get("lastReading"))
        if end is None:
            continue
        periods[end] = BillingPeriod(
            end=end,
            year=_whole(item.get("year")),
            period=_whole(item.get("period")),
            days=_whole(item.get("consumptionDays")),
            private_usage=_number(item.get("personalUsage")),
            shared_usage=_number(item.get("legacyUsage")),
            total_usage=_number(item.get("totalUsage")),
            water_price=_number(item.get("waterPrice")),
            sewage_price=_number(item.get("sewagPrice")),
            total_price=_number(item.get("totalPrice")),
        )
    return [periods[end] for end in sorted(periods)]


def billing_to_dict(period: BillingPeriod) -> dict[str, Any]:
    """Serialise a billed period for storage (JSON-safe)."""
    return {**asdict(period), "end": period.end.isoformat()}


def billing_from_dict(data: Any) -> BillingPeriod | None:
    """Rebuild a stored billed period; None if the stored entry is unusable."""
    if not isinstance(data, dict):
        return None
    end = _day(data.get("end"))
    if end is None:
        return None
    return BillingPeriod(
        end=end,
        year=_whole(data.get("year")),
        period=_whole(data.get("period")),
        days=_whole(data.get("days")),
        private_usage=_number(data.get("private_usage")),
        shared_usage=_number(data.get("shared_usage")),
        total_usage=_number(data.get("total_usage")),
        water_price=_number(data.get("water_price")),
        sewage_price=_number(data.get("sewage_price")),
        total_price=_number(data.get("total_price")),
    )


def build_rows(
    readings: list[Reading],
    tz: tzinfo,
    anchor_reading: float | None,
    anchor_sum: float,
    anchor_day: date | None,
) -> tuple[list[StatRow], float | None, float, date | None]:
    """Turn cumulative readings into statistics rows with a running sum.

    The anchor is the last reading already imported (or None on first run, in
    which case the first reading becomes the zero point). Only readings newer
    than ``anchor_day`` are emitted. A decrease (e.g. meter replacement) adds
    zero instead of a negative amount.

    Returns (rows, new_anchor_reading, new_anchor_sum, new_anchor_day).
    """
    rows: list[StatRow] = []
    prev = anchor_reading
    running = anchor_sum
    last_day = anchor_day
    for r in readings:
        if anchor_day is not None and r.day <= anchor_day:
            continue
        if prev is not None:
            delta = r.value - prev
            running += delta if delta > 0 else 0.0
        prev = r.value
        last_day = r.day
        start = datetime(r.day.year, r.day.month, r.day.day, tzinfo=tz)
        rows.append(StatRow(start=start, state=r.value, sum=round(running, 6)))
    return rows, prev, running, last_day


# ------------------------------------------------------------------ tiered cost

# Each resident gets 3.5 m3 a month at the low rate (7 m3 on a two-month bill).
MONTHLY_ALLOWANCE_PER_RESIDENT = 3.5
_DAYS_PER_MONTH = 30.44
_DEFAULT_PERIOD_DAYS = 61  # most corporations bill every two months


@dataclass(frozen=True)
class Tariff:
    """Two-tier household water tariff (ILS per m3, VAT and sewage included)."""

    residents: int
    low_rate: float
    high_rate: float

    def allowance(self, months: int) -> float:
        """Low-rate allowance (m3) for a billing period of ``months`` months."""
        return MONTHLY_ALLOWANCE_PER_RESIDENT * self.residents * months


@dataclass(frozen=True)
class CostPeriod:
    """The billing period a day falls in: days after ``start`` up to ``end``."""

    start: date  # exclusive: the previous period's closing reading
    end: date  # inclusive: this period's closing reading
    months: int


@dataclass(frozen=True)
class CostAnchor:
    """Where the cost statistic stopped: everything needed to continue it."""

    day: date
    reading: float
    sum: float
    period_end: date
    period_usage: float


def _months(days: int) -> int:
    return max(1, round(days / _DAYS_PER_MONTH))


def _calendar_month(day: date) -> CostPeriod:
    first = day.replace(day=1)
    following = (first + timedelta(days=32)).replace(day=1)
    return CostPeriod(first - timedelta(days=1), following - timedelta(days=1), 1)


def cost_period(day: date, periods: Sequence[BillingPeriod]) -> CostPeriod:
    """Find the billing period of a day from the billed periods (oldest first).

    A period runs from the day after the previous closing reading up to and including
    its own. Days after the last bill continue in periods of the last bill's length,
    since the next bill is not known yet. Without bills (or before the first one),
    calendar months are used.
    """
    previous_end: date | None = None
    for period in periods:
        length = period.days or (
            (period.end - previous_end).days if previous_end else None
        )
        if day <= period.end:
            if length is None or length <= 0:
                return _calendar_month(day)
            start = period.end - timedelta(days=length)
            return (
                CostPeriod(start, period.end, _months(length))
                if day > start
                else _calendar_month(day)
            )
        previous_end = period.end
    if not periods:
        return _calendar_month(day)
    last = periods[-1]
    length = last.days or (
        (last.end - periods[-2].end).days if len(periods) > 1 else _DEFAULT_PERIOD_DAYS
    )
    if length <= 0:
        length = _DEFAULT_PERIOD_DAYS
    count = -(-(day - last.end).days // length)  # ceiling division
    end = last.end + timedelta(days=count * length)
    return CostPeriod(end - timedelta(days=length), end, _months(length))


def build_cost_rows(
    readings: list[Reading],
    tz: tzinfo,
    tariff: Tariff,
    periods: Sequence[BillingPeriod],
    anchor: CostAnchor | None,
) -> tuple[list[StatRow], CostAnchor | None]:
    """Price each day's usage with the two-tier tariff, as a running cost total.

    Usage is added up from the start of each billing period. Usage up to the
    period's allowance costs the low rate and anything above it the high rate.
    Only readings after the anchor are emitted. Like ``build_rows`` the first
    reading without an anchor is the zero point, and a decrease adds nothing.
    """
    rows: list[StatRow] = []
    for r in readings:
        if anchor is not None and r.day <= anchor.day:
            continue
        period = cost_period(r.day, periods)
        if anchor is None:
            anchor = CostAnchor(r.day, r.value, 0.0, period.end, 0.0)
        else:
            delta = max(r.value - anchor.reading, 0.0)
            used = anchor.period_usage if anchor.period_end == period.end else 0.0
            low = min(delta, max(tariff.allowance(period.months) - used, 0.0))
            cost = low * tariff.low_rate + (delta - low) * tariff.high_rate
            anchor = CostAnchor(
                r.day, r.value, anchor.sum + cost, period.end, used + delta
            )
        start = datetime(r.day.year, r.day.month, r.day.day, tzinfo=tz)
        total = round(anchor.sum, 6)
        rows.append(StatRow(start=start, state=total, sum=total))
    return rows, anchor


def cost_anchor_to_dict(anchor: CostAnchor) -> dict[str, Any]:
    """Serialise a cost anchor for storage (JSON-safe)."""
    return {
        **asdict(anchor),
        "day": anchor.day.isoformat(),
        "period_end": anchor.period_end.isoformat(),
    }


def cost_anchor_from_dict(data: Any) -> CostAnchor | None:
    """Rebuild a stored cost anchor; None if the stored entry is unusable."""
    if not isinstance(data, dict):
        return None
    day = _day(data.get("day"))
    period_end = _day(data.get("period_end"))
    numbers = [_number(data.get(k)) for k in ("reading", "sum", "period_usage")]
    if day is None or period_end is None or None in numbers:
        return None
    reading, total, usage = numbers
    return CostAnchor(day, reading, total, period_end, usage)  # type: ignore[arg-type]
