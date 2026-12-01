from __future__ import annotations

import asyncio
import json
import os
import unittest
from collections import Counter
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from app.inventory.snmp_platform import SYS_OBJECT_ID_OID
from app.main import app
from app.models import ONUCLIDetails, ONUCLIInfo
from app.vendors.zte.clock import CLOCK_OIDS
from test_netbox_inventory import address_row

FIRST = "192.0.2.1"
SECOND = "192.0.2.2"


class NetBoxSecretsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = self.enterContext(TemporaryDirectory())
        key = Path(directory) / "key.pem"
        key.write_text("test private key", encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {
            "NETBOX_URL": "https://netbox.example",
            "NETBOX_TOKEN": "nbt_test.token",
            "NETBOX_SECRETS_ENABLED": "1",
            "NETBOX_SECRETS_PRIVATE_KEY_FILE": str(key),
        }, clear=True))

        self.api = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test",
        ))
        self.enterContext(patch(
            "app.inventory.netbox.httpx.AsyncClient",
            partial(httpx.AsyncClient, transport=httpx.MockTransport(self.netbox)),
        ))
        self.tags = {1: [{"id": 11, "slug": "secrets-a"}], 2: [{"id": 12, "slug": "secrets-b"}]}
        self.default_tags = []
        self.devices = {FIRST: [1], SECOND: [2]}
        self.manufacturer = "zte"
        self.ip_status = 200
        self.session_status = 200
        self.reject_session_once = False
        self.secret_page_size = None
        self.session_path = "/api/plugins/secrets/session-key/"
        self.timeout_for_detail = False
        self.credentials = {
            11: [("snmp_ro", "ro-a"), ("cli_login", "user-a"), ("cli_password", "pass-a"), ("cli_enable", "enable-a")],
            12: [("snmp_ro", "ro-b"), ("cli_login", "user-b"), ("cli_password", "pass-b")],
        }
        self.lookups = Counter()
        self.role_requests = []
        self.snmp_calls = []
        self.cli_calls = []
        self.enable = Mock()
        self.enterContext(patch("app.snmp_client.SNMPClient._hlapi", side_effect=self.snmp_api))
        self.enterContext(patch(
            "app.vendors.zte.cli_transport.ZTECLITransport._connect_handler", return_value=self.connect_cli,
        ))
        self.enterContext(patch(
            "app.vendors.zte.adapter.parse_onu_cli_outputs",
            return_value=ONUCLIInfo(
                board=1, pon=1, onu_id=1, last_offline="2026-11-30 23:04:51", cli_details=ONUCLIDetails(),
            ),
        ))

    @staticmethod
    def page(rows):
        return httpx.Response(200, json={"results": rows, "next": None})

    async def netbox(self, request):
        await asyncio.sleep(0)
        self.assertEqual(request.headers["Authorization"], "Bearer nbt_test.token")
        path = request.url.path
        self.lookups[path] += 1
        if path == "/api/ipam/ip-addresses/":
            if self.ip_status == 0:
                await asyncio.Event().wait()
            if self.ip_status != 200:
                return httpx.Response(self.ip_status)
            host = request.url.params["address"]
            return self.page([address_row(device) | {"address": f"{host}/24"} for device in self.devices[host]])
        if path.startswith("/api/dcim/devices/"):
            device = int(path.rstrip("/").rsplit("/", 1)[-1])
            return httpx.Response(200, json={
                "tags": self.tags[device],
                "device_type": {"model": "C300", "manufacturer": {"slug": self.manufacturer}},
            })
        if path == "/api/extras/tags/":
            self.assertEqual(request.url.params["slug"], "secrets-default")
            return self.page(self.default_tags)
        if path == self.session_path:
            self.assertEqual(request.method, "POST")
            self.assertEqual(json.loads(request.content), {"private_key": "test private key", "preserve_key": True})
            if self.session_status != 200:
                return httpx.Response(self.session_status, text="private key must not be echoed")
            return httpx.Response(200, json={"session_key": "test-session"})
        if path == "/api/plugins/secrets/session-key/":
            return httpx.Response(404)
        self.assertEqual(path, "/api/plugins/secrets/secrets/")
        self.assertEqual(request.headers["X-Session-Key"], "test-session")
        if self.reject_session_once:
            self.reject_session_once = False
            return httpx.Response(400, json=["Invalid session key."])
        self.assertEqual(request.url.params["assigned_object_type"], "extras.tag")
        tag_id = int(request.url.params["assigned_object_id"])
        roles = request.url.params.get_list("role")
        self.role_requests.append((tag_id, roles))
        rows = [
            {"role": {"slug": role}, "plaintext": value, "assigned_object_type": "extras.tag",
             "assigned_object_id": tag_id}
            for role, value in self.credentials[tag_id] if role in roles
        ]
        if self.secret_page_size is None:
            return self.page(rows)
        offset = int(request.url.params["offset"])
        end = offset + self.secret_page_size
        # The client must preserve its own route, authentication and filter scope between pages.
        next_page = "https://another.example/untrusted/" if end < len(rows) else None
        return httpx.Response(200, json={"results": rows[offset:end], "next": next_page})

    def snmp_api(self):
        async def target(address, **kwargs):
            return address[0]

        async def get(engine, community, host, context, *oids):
            await asyncio.sleep(0)
            self.snmp_calls.append((host, community, oids))
            if oids == (SYS_OBJECT_ID_OID.lstrip("."),):
                return None, None, None, [(oids[0], ".1.3.6.1.4.1.3902.1082.1001.320.2.1")]
            if oids == tuple(oid.lstrip(".") for oid in CLOCK_OIDS):
                return None, None, None, list(zip(oids, (1, 3, 0, 2, 0, "", "", 0)))
            if self.timeout_for_detail:
                return "No SNMP response received", None, None, []
            return None, None, None, [(oid, b"ONU") for oid in oids]

        async def bulk(engine, community, host, context, *args, **kwargs):
            await asyncio.sleep(0)
            self.snmp_calls.append((host, community, (args[-1],)))
            return None, None, None, []

        return {
            "UdpTransportTarget": SimpleNamespace(create=target),
            "CommunityData": lambda community, **kwargs: community,
            "SnmpEngine": object, "ContextData": object,
            "ObjectType": lambda oid: oid, "ObjectIdentity": lambda oid: oid,
            "get_cmd": get, "bulk_cmd": bulk,
        }

    def connect_cli(self, **kwargs):
        self.cli_calls.append(kwargs)
        return SimpleNamespace(enable=self.enable, send_command=lambda *a, **k: "", disconnect=lambda: None)

    async def poll(self, path="/onus-new", host=FIRST, **params):
        return await self.api.get(path, params={
            "olt_ip": host, "port": "1/1/1", "onu_id": 1, "board_id": 1, "pon_id": 1, "nocache": "true",
        } | params)

    async def test_parallel_profiles_explicit_vendor_and_rotation(self):
        first, second = await asyncio.gather(
            self.poll(vendor="zte"), self.poll(host=SECOND),
        )
        self.assertEqual([first.status_code, second.status_code], [200, 200])
        self.assertEqual({(host, value) for host, value, _ in self.snmp_calls},
                         {(FIRST, "ro-a"), (SECOND, "ro-b")})
        self.assertEqual(self.lookups["/api/ipam/ip-addresses/"], 2)
        self.assertCountEqual(self.role_requests, [(11, ["snmp_ro"]), (12, ["snmp_ro"])])
        self.credentials[11] = [("snmp_ro", "rotated")]
        self.assertEqual((await self.poll(vendor="zte")).status_code, 200)
        self.assertEqual(self.snmp_calls[-1][1], "rotated")

    async def test_sysobject_and_cli_fallback_share_profile(self):
        self.manufacturer = "unsupported"
        self.timeout_for_detail = True
        response = await self.poll("/onup")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["last_offline_at"], "2026-11-30T23:04:51+03:00")
        self.assertEqual(self.lookups["/api/ipam/ip-addresses/"], 1)
        self.assertEqual(self.lookups[self.session_path], 1)
        self.assertEqual(self.snmp_calls[0], (FIRST, "ro-a", (SYS_OBJECT_ID_OID.lstrip("."),)))
        self.assertEqual(self.snmp_calls[-1][2], tuple(oid.lstrip(".") for oid in CLOCK_OIDS))
        self.assertEqual([value for _, value, _ in self.snmp_calls], ["ro-a", "ro-a", "ro-a"])
        self.assertEqual(self.role_requests, [(11, ["snmp_ro"]), (11, ["cli_login", "cli_password", "cli_enable"])])
        self.assertEqual(self.cli_calls[0]["username"], "user-a")
        self.assertEqual(self.cli_calls[0]["password"], "pass-a")
        self.assertEqual(self.cli_calls[0]["secret"], "enable-a")
        self.enable.assert_called_once()

    async def test_default_and_environment_fallbacks(self):
        self.tags[1] = [{"id": 99, "slug": "other"}]
        self.default_tags = [{"id": 12, "slug": "secrets-default"}]
        with patch.dict(os.environ, {"SNMP_COMMUNITY": "env"}):
            self.assertEqual((await self.poll()).status_code, 200)
            self.assertEqual(self.snmp_calls[-1][1], "ro-b")
            self.devices[FIRST] = []
            self.assertEqual((await self.poll()).status_code, 200)
            self.assertEqual(self.lookups["/api/extras/tags/"], 1)
            self.assertEqual(self.snmp_calls[-1][1], "env")
            self.devices[FIRST] = [1]
            self.default_tags = []
            self.assertEqual((await self.poll()).status_code, 200)
            self.assertEqual(self.snmp_calls[-1][1], "env")
            with patch.dict(os.environ, {"NETBOX_TOKEN": ""}):
                self.assertEqual((await self.poll(vendor="zte")).status_code, 200)
            with patch.dict(os.environ, {"NETBOX_SECRETS_ENABLED": "0"}):
                self.assertEqual((await self.poll(vendor="zte")).status_code, 200)
        self.assertEqual(self.lookups["/api/ipam/ip-addresses/"], 3)
        self.assertEqual(self.role_requests, [(12, ["snmp_ro"])])

    async def test_cli_optional_enable_and_legacy_session_endpoint(self):
        self.session_path = "/api/plugins/secrets/get-session-key/"
        response = await self.poll("/onucli", host=SECOND, vendor="zte")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.cli_calls[0]["username"], "user-b")
        self.assertIsNone(self.cli_calls[0]["secret"])
        self.enable.assert_not_called()
        self.assertEqual(self.snmp_calls, [])

    async def test_conflicting_profiles_and_ambiguous_ip(self):
        self.tags[1].append({"id": 12, "slug": "secrets-default"})
        response = await self.poll(vendor="zte")
        self.assertEqual(response.status_code, 500)
        self.assertIn("multiple access profiles", response.text)
        self.devices[FIRST] = [1, 2]
        response = await self.poll(vendor="zte")
        self.assertEqual(response.status_code, 500)
        self.assertIn("multiple NetBox devices", response.text)
        self.assertEqual(self.role_requests, [])

    async def test_profile_errors_do_not_attempt_device_connections(self):
        self.credentials[11] = [("snmp_ro", "first"), ("snmp_ro", "second"), ("cli_login", "user")]
        with patch.dict(os.environ, {"SNMP_COMMUNITY": "env"}):
            response = await self.poll("/onu", vendor="zte")
            self.assertEqual(response.status_code, 500)
            self.assertIn("duplicate snmp_ro", response.text)
            response = await self.poll("/onucli", vendor="zte")
            self.assertEqual(response.status_code, 500)
            self.assertIn("missing cli_password", response.text)
            self.credentials[11] = []
            response = await self.poll("/onup", vendor="zte")
            self.assertEqual(response.status_code, 500)
            self.assertIn("missing snmp_ro", response.text)
            self.session_status = 403
            response = await self.poll(vendor="zte")
            self.assertEqual(response.status_code, 500)
            self.assertIn("HTTP 403", response.text)
            self.assertNotIn("private key must not be echoed", response.text)
            self.ip_status = 503
            response = await self.poll(vendor="zte")
            self.assertEqual(response.status_code, 500)
            self.assertIn("HTTP 503", response.text)
        self.assertEqual(self.snmp_calls, [])
        self.assertEqual(self.cli_calls, [])

    async def test_timeout_does_not_trigger_cli_or_environment_fallback(self):
        self.ip_status = 0
        with patch.dict(os.environ, {"NETBOX_TIMEOUT": "0.05", "SNMP_COMMUNITY": "env"}):
            response = await self.poll("/onu", vendor="zte")
        self.assertEqual(response.status_code, 500)
        self.assertIn("NetBox request exceeded", response.text)
        self.assertEqual(self.snmp_calls, [])
        self.assertEqual(self.cli_calls, [])

    async def test_duplicate_role_across_pages_stops_the_poll(self):
        self.secret_page_size = 1
        self.credentials[11] = [("snmp_ro", "first"), ("snmp_ro", "second")]
        response = await self.poll(vendor="zte")
        self.assertEqual(response.status_code, 500)
        self.assertIn("duplicate snmp_ro", response.text)
        self.assertEqual(self.role_requests, [(11, ["snmp_ro"])] * 2)
        self.assertEqual(self.snmp_calls, [])

    async def test_recovers_when_session_key_is_replaced(self):
        self.reject_session_once = True
        response = await self.poll(vendor="zte")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.lookups[self.session_path], 2)
        self.assertEqual({value for _, value, _ in self.snmp_calls}, {"ro-a"})
