from __future__ import annotations

import asyncio
import hashlib
import json
from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, timezone
from typing import TypedDict

from app.cache import CacheClient
from app.snmp_client import SNMPClient
from app.vendors.zte.oid import (
    RTC_SUMMER_ADMIN_OID,
    RTC_SUMMER_END_OID,
    RTC_SUMMER_OFFSET_OID,
    RTC_SUMMER_START_OID,
    RTC_SUMMER_TYPE_OID,
    RTC_ZONE_HOURS_OID,
    RTC_ZONE_MINUTES_OID,
    RTC_ZONE_TYPE_OID,
)


CLOCK_CACHE_TTL = 300
CLOCK_LOOKUP_TIMEOUT = 1.5
CLOCK_OIDS = [
    RTC_ZONE_TYPE_OID, RTC_ZONE_HOURS_OID, RTC_ZONE_MINUTES_OID, RTC_SUMMER_ADMIN_OID,
    RTC_SUMMER_TYPE_OID, RTC_SUMMER_START_OID, RTC_SUMMER_END_OID, RTC_SUMMER_OFFSET_OID,
]


class SummerRule(TypedDict):
    kind: int
    start: str
    end: str
    offset: int


class ClockProfile(TypedDict):
    base_offset: int
    summer_rule: SummerRule | None


class ClockObservation(TypedDict):
    started: str
    fingerprint: str
    latest_offset: int
    valid_after: str | None


def decode_event_time(value: object) -> datetime | None:
    """Decode SNMP DateAndTime, leaving 8-octet times in local wall time."""
    if not isinstance(value, bytes) or len(value) not in (8, 11) or value[7] > 9:
        return None
    offset = None
    if len(value) == 11:
        sign, hours, minutes = value[8:]
        if sign not in b"+-" or hours > 13 or minutes > 59:
            return None
        offset = timezone(timedelta(minutes=(60 * hours + minutes) * (1 if sign == ord("+") else -1)))
    try:
        return datetime(
            int.from_bytes(value[:2], "big"),
            *value[2:7],
            microsecond=value[7] * 100_000,
            tzinfo=offset,
        )
    except ValueError:
        return None


@dataclass(frozen=True)
class RecurringTransition:
    week: int | None
    weekday: int
    month: int
    at: time

    @classmethod
    def parse(cls, raw: str) -> RecurringTransition:
        date_part, time_part = raw.split()
        week_text, day_text, month_text = date_part.split("-")
        week = None if week_text.lower() == "ff" else int(week_text)
        day, month = int(day_text), int(month_text)
        if (week is not None and not 1 <= week <= 5) or not 1 <= day <= 7 or not 1 <= month <= 12:
            raise ValueError("invalid ZTE summer-time transition")
        hour, minute, second = map(int, time_part.split(":"))
        return cls(week, (day - 2) % 7, month, time(hour, minute, second))

    def in_year(self, year: int) -> datetime:
        first_weekday, days = monthrange(year, self.month)
        if self.week is None:
            day = days - (first_weekday + days - 1 - self.weekday) % 7
        else:
            day = 1 + (self.weekday - first_weekday) % 7 + 7 * (self.week - 1)
        return datetime.combine(datetime(year, self.month, day).date(), self.at)


@dataclass(frozen=True)
class ClockSettings:
    offset: int
    summer_offset: int = 0
    start: RecurringTransition | None = None
    end: RecurringTransition | None = None

    def localize(self, local: datetime) -> datetime | None:
        standard = timedelta(minutes=self.offset)
        if self.start is None or self.end is None:
            return local.replace(tzinfo=timezone(standard))

        shift = timedelta(minutes=self.summer_offset)
        try:
            start = self.start.in_year(local.year)
            end = self.end.in_year(local.year)
            if abs(end - start) < 2 * shift:
                return None

            # The MIB gives local transition times without specifying which
            # offset applies at the boundary. Exclude both possible gap/fold windows.
            transitions = [start, end]
            for rule in (self.start, self.end):
                if (local.month, local.day, rule.month) == (12, 31, 1):
                    transitions.append(rule.in_year(local.year + 1))
                elif (local.month, local.day, rule.month) == (1, 1, 12):
                    transitions.append(rule.in_year(local.year - 1))
            if any(boundary - shift <= local < boundary + shift for boundary in transitions):
                return None
        except (ValueError, OverflowError):
            return None
        active = start <= local < end if start < end else local >= start or local < end
        return local.replace(tzinfo=timezone(standard + shift if active else standard))


def _parse_clock_settings(profile: ClockProfile) -> ClockSettings | None:
    rule = profile["summer_rule"]
    if rule is None:
        return ClockSettings(profile["base_offset"])
    # The MIB documents start and end values only for recurring rules.
    if rule["kind"] != 2 or not 1 <= rule["offset"] <= 300:
        return None
    return ClockSettings(
        profile["base_offset"], rule["offset"],
        RecurringTransition.parse(rule["start"]), RecurringTransition.parse(rule["end"]),
    )


def _latest_offset(profile: ClockProfile) -> int:
    rule = profile["summer_rule"]
    shift = min(300, max(0, rule["offset"])) if rule is not None else 0
    return profile["base_offset"] + shift


def _fingerprint(profile: ClockProfile) -> str:
    encoded = json.dumps(profile, sort_keys=True).encode()
    return hashlib.sha256(encoded).hexdigest()


def _snmp_text(value: object) -> str:
    return value.decode("ascii") if isinstance(value, bytes) else str(value)


class ZTEClock:
    def __init__(self, snmp_client: SNMPClient, cache: CacheClient | None = None) -> None:
        self.snmp_client = snmp_client
        self.cache = cache

    async def event_time(self, olt_ip: str, event: datetime | None) -> str | None:
        if event is None:
            return None
        if event.tzinfo is not None:
            return event.isoformat()
        try:
            async with asyncio.timeout(CLOCK_LOOKUP_TIMEOUT):
                profile, valid_after = await self._clock_snapshot(olt_ip)
        except Exception:
            # Clock lookup is optional, including Redis, SNMP errors and unsupported firmware.
            return None

        if profile is None or (valid_after is not None and event <= datetime.fromisoformat(valid_after)):
            return None
        try:
            settings = _parse_clock_settings(profile)
            localized = settings.localize(event) if settings is not None else None
        except ValueError:
            return None
        return localized.isoformat() if localized is not None else None

    async def _read_settings(self, olt_ip: str) -> ClockProfile:
        values = await self.snmp_client.get_many(olt_ip, CLOCK_OIDS)
        zone_type, hours, minutes, summer_status, rule_type, start, end, shift = values
        zone_type = int(zone_type)
        if zone_type == 3:
            offset = 0
        else:
            sign = {1: 1, 2: -1}.get(zone_type)
            hours, minutes = int(hours), int(minutes)
            if sign is None or not 0 <= hours <= 13 or not 0 <= minutes < 60:
                raise ValueError("invalid ZTE UTC offset")
            offset = sign * (hours * 60 + minutes)

        if int(summer_status) == 2:
            return {"base_offset": offset, "summer_rule": None}
        if int(summer_status) != 1:
            raise ValueError("unknown ZTE summer-time status")

        rule = SummerRule(kind=int(rule_type), start=_snmp_text(start), end=_snmp_text(end), offset=int(shift))
        return {"base_offset": offset, "summer_rule": rule}

    async def _clock_snapshot(self, olt_ip: str) -> tuple[ClockProfile | None, str | None]:
        cache = self.cache
        if cache is None or not cache.enabled():
            return await self._read_settings(olt_ip), None

        settings_key = cache.key("olt-clock", "zte", olt_ip)
        history_key = cache.key("olt-clock-change", "zte", olt_ip)
        cached = await cache.get_json(settings_key)
        if cached is not None:
            history = await cache.get_json(history_key)
            if history is not None and history["fingerprint"] == _fingerprint(cached):
                return cached, history["valid_after"]

        # Use the start time so a delayed sample cannot overwrite a refresh
        # that began after it. Use the end time as the upper bound for a change.
        started = datetime.now(UTC)
        settings = await self._read_settings(olt_ip)
        observed = datetime.now(UTC).replace(tzinfo=None)
        fingerprint = _fingerprint(settings)
        latest_offset = _latest_offset(settings)

        def record_observation(previous: ClockObservation | None) -> ClockObservation:
            valid_after = None
            if previous is not None:
                if datetime.fromisoformat(previous["started"]) > started:
                    return previous
                valid_after = previous["valid_after"]
                if previous["fingerprint"] != fingerprint:
                    # Use the latest possible local clock reading around the change.
                    boundary_offset = max(previous["latest_offset"], latest_offset)
                    boundary = (observed + timedelta(minutes=boundary_offset)).isoformat()
                    valid_after = max(valid_after, boundary) if valid_after is not None else boundary
            return {
                "started": started.isoformat(),
                "fingerprint": fingerprint,
                "latest_offset": latest_offset,
                "valid_after": valid_after,
            }

        history: ClockObservation = await cache.update_json(history_key, record_observation)
        if history["fingerprint"] != fingerprint:
            return None, None
        await cache.set_json(settings_key, settings, CLOCK_CACHE_TTL)
        return settings, history["valid_after"]
