from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from fastapi.testclient import TestClient
from pysnmp.proto.rfc1902 import OctetString
from pysnmp.proto.rfc1905 import noSuchInstance

from app.cache import CacheClient
from app.config import Settings
from app.main import app
from app.vendors.zte.clock import CLOCK_CACHE_TTL, CLOCK_OIDS
from test_service import FakeCLIClient, FakeSNMPDetailClient, FakeSNMPWalkClient


CONTROL_EVENT = bytes.fromhex("07 EA 0B 1E 17 04 33 00")
FIXED_MSK = (1, 3, 0, 2)
OLT_IP = "192.0.2.1"
QUERY = {"vendor": "zte", "olt_ip": OLT_IP, "port": "gpon-olt_1/2/9", "onu_id": 70}


def date_and_time(value: datetime) -> bytes:
    return value.year.to_bytes(2, "big") + bytes((value.month, value.day, value.hour, value.minute, value.second, 0))


class ClockSNMP(FakeSNMPDetailClient):
    def __init__(self) -> None:
        self.events = {}
        self.clocks = {OLT_IP: FIXED_MSK}
        self.clock_requests = []
        self.timeout_for_detail = False

    async def get(self, host, oid):
        if self.timeout_for_detail:
            raise RuntimeError("Request timeout")
        if ".500.10.2.3.8.1.6." in oid:
            return OctetString(self.events.get(host, CONTROL_EVENT))
        return await super().get(host, oid)

    async def get_many(self, host, oids):
        self.clock_requests.append((host, oids))
        clock = self.clocks[host]
        if isinstance(clock, Exception):
            raise clock
        if clock is None:
            await asyncio.sleep(10)
        values = (*clock, *(noSuchInstance,) * (8 - len(clock)))
        return [OctetString(value) if isinstance(value, bytes) else value for value in values]


class MemoryCache(CacheClient):
    def __init__(self) -> None:
        super().__init__("test-cache", 6379, "", 0, "test")
        self.elapsed = 0
        self.entries = {}

    async def get_json(self, key):
        expires, value = self.entries.get(key, (None, None))
        return value if expires is None or self.elapsed < expires else None

    async def set_json(self, key, value, ttl_seconds):
        self.entries[key] = (self.elapsed + ttl_seconds, value)

    async def update_json(self, key, update):
        value = update(await self.get_json(key))
        self.entries[key] = (None, value)
        return value


class OfflineCLI(FakeCLIClient):
    async def run_commands(self, host, commands, access):
        outputs = await super().run_commands(host, commands, access)
        outputs[commands[0]] = outputs[commands[0]].replace("0000-00-00 00:00:00", "2026-11-30 23:04:51")
        return outputs


class ONUPortEventTimeTest(unittest.TestCase):
    def setUp(self):
        self.snmp = ClockSNMP()
        self.cli = OfflineCLI()
        self.cache = MemoryCache()
        for name, value in {
            "SNMPClient": self.snmp,
            "ZTECLITransport": self.cli,
            "CacheClient": self.cache,
            "get_settings": Settings(snmp_community="test"),
        }.items():
            self.enterContext(patch(f"app.main.{name}", return_value=value))
        self.client = self.enterContext(TestClient(app))

    def get_onup(self, **params):
        response = self.client.get("/onup", params=QUERY | params)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_control_event_observation_time_on_poll_cache_hit_and_refresh(self):
        key = self.cache.key("onup", "zte320", OLT_IP, QUERY["port"], QUERY["onu_id"])
        with patch("app.main.datetime", wraps=datetime) as server_clock:
            server_clock.now.return_value = datetime(2026, 11, 30, 20, 5, 33, 456789, tzinfo=UTC)
            fresh = self.client.get("/onup", params=QUERY)
            self.assertEqual(fresh.status_code, 200, fresh.text)
            self.assertEqual(fresh.headers["X-Observed-At"], "2026-11-30T20:05:33Z")
            body = fresh.json()
            self.assertEqual(body["last_offline"], "2026-11-30 23:04:51")
            self.assertEqual(body["last_offline_at"], "2026-11-30T23:04:51+03:00")
            self.assertNotIn("observed_at", body)

            server_clock.now.return_value = datetime(2026, 11, 30, 20, 6, 0, tzinfo=UTC)
            self.cache.elapsed = 27
            self.snmp.timeout_for_detail = True
            cached = self.client.get("/onup", params=QUERY)
            self.assertEqual(cached.headers["X-Observed-At"], fresh.headers["X-Observed-At"])
            self.assertEqual(cached.json(), body)
            self.assertEqual(self.cli.calls, [])

            server_clock.now.return_value = datetime(2026, 11, 30, 20, 6, 10, tzinfo=UTC)
            self.cache.elapsed = 37
            self.snmp.timeout_for_detail = False
            refresh = self.client.get("/onup", params=QUERY | {"nocache": True})
            self.assertEqual(refresh.status_code, 200, refresh.text)
            self.assertEqual(refresh.headers["X-Observed-At"], "2026-11-30T20:06:10Z")
            self.assertEqual(refresh.json(), body)
            self.assertEqual(self.cache.entries[key], (97, {"observed_at": "2026-11-30T20:06:10Z", "data": body}))
            self.assertEqual(server_clock.now.call_count, 2)
            server_clock.now.assert_called_with(UTC)
        self.assertEqual(self.snmp.clock_requests, [(OLT_IP, CLOCK_OIDS)])

    def test_legacy_cache_entry_without_observed_at_forces_poll(self):
        key = self.cache.key("onup", "zte320", OLT_IP, QUERY["port"], QUERY["onu_id"])
        self.cache.entries[key] = (60, {
            "board": 2, "pon": 9, "onu_id": 70, "name": "onu", "last_offline": "2026-11-30 23:04:51",
        })
        got = self.client.get("/onup", params=QUERY)
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()["last_offline_at"], "2026-11-30T23:04:51+03:00")
        observed_at = got.headers["X-Observed-At"]
        self.assertEqual(self.cache.entries[key][1], {"observed_at": observed_at, "data": got.json()})
        self.assertEqual(self.snmp.clock_requests, [(OLT_IP, CLOCK_OIDS)])

    def test_failed_refresh_leaves_prior_result_and_observation(self):
        fresh = self.client.get("/onup", params=QUERY)
        key = self.cache.key("onup", "zte320", OLT_IP, QUERY["port"], QUERY["onu_id"])
        previous = self.cache.entries[key]
        self.snmp.timeout_for_detail = True
        with patch.object(self.cli, "run_commands", side_effect=RuntimeError("CLI failed")):
            failed = self.client.get("/onup", params=QUERY | {"nocache": True})
        self.assertEqual(failed.status_code, 500)
        self.assertNotIn("X-Observed-At", failed.headers)
        self.assertEqual(self.cache.entries[key], previous)
        cached = self.client.get("/onup", params=QUERY)
        self.assertEqual(cached.headers["X-Observed-At"], fresh.headers["X-Observed-At"])
        self.assertEqual(cached.json(), fresh.json())

    def test_clock_cache_is_per_olt_and_expires(self):
        other_olt = "192.0.2.2"
        self.snmp.clocks[other_olt] = (2, 3, 30, 2)
        self.assertTrue(self.get_onup()["last_offline_at"].endswith("+03:00"))
        self.cache.elapsed = CLOCK_CACHE_TTL - 1
        self.assertTrue(self.get_onup(onu_id=71)["last_offline_at"].endswith("+03:00"))
        self.assertTrue(self.get_onup(olt_ip=other_olt)["last_offline_at"].endswith("-03:30"))
        self.assertEqual([host for host, _ in self.snmp.clock_requests], [OLT_IP, other_olt])
        self.cache.elapsed = CLOCK_CACHE_TTL
        self.get_onup(onu_id=72)
        self.assertEqual([host for host, _ in self.snmp.clock_requests], [OLT_IP, other_olt, OLT_IP])

    def test_utc_and_fractional_positive_offset(self):
        for clock, suffix in [((3, noSuchInstance, noSuchInstance, 2), "+00:00"), ((1, 5, 45, 2), "+05:45")]:
            with self.subTest(clock=clock):
                self.snmp.clocks[OLT_IP] = clock
                self.cache.entries.clear()
                self.assertEqual(self.get_onup()["last_offline_at"], "2026-11-30T23:04:51" + suffix)

    def test_event_offset_has_priority_and_keeps_legacy_field(self):
        self.snmp.events[OLT_IP] = CONTROL_EVENT[:7] + bytes((6, ord("-"), 5, 45))
        result = self.get_onup()
        self.assertEqual(result["last_offline"], "")
        self.assertEqual(result["last_offline_at"], "2026-11-30T23:04:51.600000-05:45")
        self.assertEqual(self.snmp.clock_requests, [])

    def test_invalid_or_zero_date_does_not_read_clock(self):
        for raw in (bytes(8), bytes(11), CONTROL_EVENT + b"?\x03\x00"):
            with self.subTest(raw=raw):
                self.snmp.events[OLT_IP] = raw
                result = self.get_onup(nocache=True)
                self.assertEqual(result["last_offline"], "")
                self.assertIsNone(result["last_offline_at"])
        self.assertEqual(self.snmp.clock_requests, [])

    def test_optional_clock_failure_keeps_legacy_data(self):
        for clock in (RuntimeError("SNMP failed"), None, (1, 3, noSuchInstance, 2)):
            with self.subTest(clock=clock), patch("app.vendors.zte.clock.CLOCK_LOOKUP_TIMEOUT", 0.02):
                self.snmp.clocks[OLT_IP] = clock
                result = self.get_onup(nocache=True)
                self.assertEqual(result["last_offline"], "2026-11-30 23:04:51")
                self.assertIsNone(result["last_offline_at"])
        self.assertEqual(self.cli.calls, [])

    def test_recurring_summer_rules_handle_gap_fold_and_seasons(self):
        self.snmp.clocks[OLT_IP] = (1, 1, 0, 1, 2, b"ff-01-03 02:00:00", b"ff-01-10 03:00:00", 60)
        cases = [
            (datetime(2026, 3, 29, 0, 59, 59), "+01:00"),
            (datetime(2026, 3, 29, 1, 30), None),
            (datetime(2026, 3, 29, 2, 30), None),
            (datetime(2026, 3, 29, 3, 0), "+02:00"),
            (datetime(2026, 6, 1, 13, 30), "+02:00"),
            (datetime(2026, 10, 25, 2, 30), None),
            (datetime(2026, 10, 25, 3, 0), None),
            (datetime(2026, 10, 25, 4, 0), "+01:00"),
        ]
        for event, offset in cases:
            with self.subTest(event=event):
                self.snmp.events[OLT_IP] = date_and_time(event)
                result = self.get_onup(nocache=True)
                self.assertEqual(result["last_offline"], event.isoformat(sep=" "))
                self.assertEqual(result["last_offline_at"], event.isoformat() + offset if offset else None)
        self.assertEqual(len(self.snmp.clock_requests), 1)

    def test_recurring_summer_rule_across_new_year_and_unsupported_once(self):
        self.snmp.clocks[OLT_IP] = (1, 10, 0, 1, 2, b"01-01-10 02:00:00", b"01-01-04 03:00:00", 60)
        self.snmp.events[OLT_IP] = date_and_time(datetime(2026, 1, 1, 0, 1))
        self.assertEqual(self.get_onup()["last_offline_at"], "2026-01-01T00:01:00+11:00")

        self.cache.entries.clear()
        self.snmp.clocks[OLT_IP] = (1, 10, 0, 1, 1, b"01-01-10 02:00:00", b"01-01-04 03:00:00", 60)
        self.assertIsNone(self.get_onup()["last_offline_at"])

    def test_detected_clock_change_prevents_guessing_historical_offset(self):
        now = datetime.now(UTC)
        self.snmp.events[OLT_IP] = date_and_time((now - timedelta(days=1)).replace(tzinfo=None))
        self.assertTrue(self.get_onup()["last_offline_at"].endswith("+03:00"))
        self.cache.elapsed = CLOCK_CACHE_TTL
        self.snmp.clocks[OLT_IP] = (1, 1, 0, 2)
        self.assertIsNone(self.get_onup(nocache=True)["last_offline_at"])
        self.assertIsNone(self.get_onup(onu_id=71)["last_offline_at"])
        self.snmp.events[OLT_IP] = date_and_time((now + timedelta(hours=4)).replace(tzinfo=None))
        self.assertTrue(self.get_onup(nocache=True)["last_offline_at"].endswith("+01:00"))

    def test_cli_fallback_and_explicit_cli_scope(self):
        self.snmp.timeout_for_detail = True
        direct_cli = self.client.get("/onucli", params=QUERY)
        self.assertEqual(direct_cli.status_code, 200, direct_cli.text)
        self.assertNotIn("last_offline_at", direct_cli.json())
        self.assertEqual(self.snmp.clock_requests, [])

        def finish_time(zone):
            self.assertEqual(zone, UTC)
            self.assertEqual(len(self.cli.calls), 2)
            self.assertEqual(self.snmp.clock_requests, [(OLT_IP, CLOCK_OIDS)])
            return datetime(2026, 11, 30, 20, 5, 34, tzinfo=UTC)

        with patch("app.main.datetime", wraps=datetime) as server_clock:
            server_clock.now.side_effect = finish_time
            response = self.client.get("/onup", params=QUERY)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["X-Observed-At"], "2026-11-30T20:05:34Z")
        fallback = response.json()
        self.assertEqual(fallback["last_offline"], "2026-11-30 23:04:51")
        self.assertEqual(fallback["last_offline_at"], "2026-11-30T23:04:51+03:00")
        self.assertEqual(self.get_onup(), fallback)
        self.snmp.clocks[OLT_IP] = RuntimeError("SNMP unavailable")
        self.cache.entries.clear()
        self.assertIsNone(self.get_onup(nocache=True)["last_offline_at"])

    def test_cli_fallback_preserves_zero_date(self):
        self.snmp.timeout_for_detail = True
        with patch("app.main.ZTECLITransport", return_value=FakeCLIClient()):
            result = self.get_onup()
        self.assertEqual(result["last_offline"], "0000-00-00 00:00:00")
        self.assertIsNone(result["last_offline_at"])
        self.assertEqual(self.snmp.clock_requests, [])

    def test_openapi_and_legacy_onu_route(self):
        openapi = self.client.get("/openapi.json").json()
        headers = openapi["paths"]["/onup"]["get"]["responses"]["200"]["headers"]
        self.assertEqual(headers["X-Observed-At"]["schema"]["format"], "date-time")
        schemas = openapi["components"]["schemas"]
        field = schemas["ONUPortInfo"]["properties"]["last_offline_at"]
        self.assertEqual(field["anyOf"], [{"type": "string"}, {"type": "null"}])
        self.assertNotIn("last_offline_at", schemas["ONUCustomerInfo"]["properties"])
        self.assertNotIn("last_offline_at", schemas["ONUCLIInfo"]["properties"])
        response = self.client.get("/onu", params=QUERY | {"board_id": 2, "pon_id": 9})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn("X-Observed-At", response.headers)
        self.assertNotIn("last_offline_at", response.json())
        self.assertEqual(self.snmp.clock_requests, [])


class ONUListObservationTest(unittest.TestCase):
    def test_onus_new_observation_survives_cache_and_failed_refresh(self):
        snmp = FakeSNMPWalkClient()
        cache = MemoryCache()
        params = {key: QUERY[key] for key in ("vendor", "olt_ip", "port")}
        key = cache.key("onus-new", "zte320", params["olt_ip"], params["port"])
        cache.entries[key] = (300, [])
        first_observation = datetime(2026, 11, 30, 20, 5, 33, 456789, tzinfo=UTC)
        next_observation = datetime(2026, 11, 30, 20, 6, 10, tzinfo=UTC)
        with (
            patch("app.main.SNMPClient", return_value=snmp),
            patch("app.main.CacheClient", return_value=cache),
            patch("app.main.get_settings", return_value=Settings(snmp_community="test")),
            patch("app.main.datetime", wraps=datetime) as server_clock,
            TestClient(app) as client,
        ):
            server_clock.now.return_value = first_observation
            fresh = client.get("/onus-new", params=params)
            self.assertEqual(fresh.status_code, 200, fresh.text)
            self.assertEqual(fresh.headers["X-Observed-At"], "2026-11-30T20:05:33Z")
            self.assertEqual([row["onu_id"] for row in fresh.json()], [1, 2])
            self.assertEqual(cache.entries[key], (300, {"observed_at": fresh.headers["X-Observed-At"], "data": fresh.json()}))

            cache.elapsed = 37
            server_clock.now.return_value = next_observation
            with patch.object(snmp, "walk", side_effect=RuntimeError("SNMP failed")):
                cached = client.get("/onus-new", params=params)
                self.assertEqual(cached.status_code, 200, cached.text)
                self.assertEqual(cached.json(), fresh.json())
                self.assertEqual(cached.headers["X-Observed-At"], fresh.headers["X-Observed-At"])

                previous = cache.entries[key]
                failed = client.get("/onus-new", params=params | {"nocache": True})
                self.assertEqual(failed.status_code, 500)
                self.assertNotIn("X-Observed-At", failed.headers)
                self.assertEqual(cache.entries[key], previous)

            with patch.object(snmp, "walk", return_value=[]):
                refreshed = client.get("/onus-new", params=params | {"nocache": True})
            self.assertEqual(refreshed.status_code, 200, refreshed.text)
            self.assertEqual(refreshed.json(), [])
            self.assertEqual(refreshed.headers["X-Observed-At"], "2026-11-30T20:06:10Z")
            self.assertEqual(cache.entries[key], (337, {"observed_at": refreshed.headers["X-Observed-At"], "data": []}))
            self.assertEqual(server_clock.now.call_count, 2)

            headers = client.get("/openapi.json").json()["paths"]["/onus-new"]["get"]["responses"]["200"]["headers"]
            self.assertEqual(headers["X-Observed-At"]["schema"]["format"], "date-time")
