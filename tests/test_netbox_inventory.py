from __future__ import annotations

import asyncio
import json
import os
import unittest
from functools import partial
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import Response

from app.inventory.provider import InventoryLookupResult
from app.main import _apply_vendor_debug_headers, _build_dependencies


def address_row(device_id: int) -> dict:
    return {
        "address": "192.0.2.1/24",
        "assigned_object_type": "dcim.interface",
        "assigned_object": {"device": {"id": device_id}},
    }


class NetBoxInventoryTest(unittest.IsolatedAsyncioTestCase):
    async def resolve(self, handler, *, token="nbt_key.secret", timeout="5", explicit_vendor=None):
        netbox_client = partial(httpx.AsyncClient, transport=httpx.MockTransport(handler))
        environment = {
            "SNMP_COMMUNITY": "test",
            "NETBOX_URL": "https://netbox.example/api/",
            "NETBOX_TOKEN": token,
            "NETBOX_TIMEOUT": timeout,
            "ZABBIX_URL": "https://zabbix.example",
            "ZABBIX_TOKEN": "test",
        }
        zabbix_result = InventoryLookupResult(matched_vendor="zte", source="zabbix")
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("app.inventory.netbox.httpx.AsyncClient", netbox_client),
            patch("app.main.ZabbixInventory.lookup_vendor", new=AsyncMock(return_value=zabbix_result)) as zabbix,
        ):
            _, _, _, resolver = _build_dependencies()
            details = await resolver.resolve_details("192.0.2.1", explicit_vendor)
            if details.source == "zabbix":
                zabbix.assert_awaited_once_with("192.0.2.1")
            else:
                zabbix.assert_not_awaited()
            return details

    async def test_netbox_wins_and_supplies_model(self):
        async def handler(request):
            self.assertEqual(request.headers["Authorization"], "Bearer nbt_key.secret")
            if request.url.path == "/api/ipam/ip-addresses/":
                self.assertEqual(request.url.params["address"], "192.0.2.1")
                self.assertEqual(request.url.params["assigned_object_type"], "dcim.interface")
                return httpx.Response(200, json={"results": [address_row(7), address_row(7)], "next": None})
            self.assertEqual(request.url.path, "/api/dcim/devices/7/")
            return httpx.Response(200, json={"device_type": {
                "model": "C300", "manufacturer": {"slug": "zte-corporation", "name": "ZTE"},
            }})

        details = await self.resolve(handler)
        response = Response()
        _apply_vendor_debug_headers(response, True, details)
        self.assertEqual(response.headers["X-Resolved-Vendor"], "zte320")
        self.assertEqual(response.headers["X-Vendor-Source"], "netbox")
        self.assertEqual(json.loads(response.headers["X-Vendor-Debug"])["olt_model"], "C300")

    async def test_missing_ip_falls_back_to_zabbix(self):
        async def handler(request):
            self.assertEqual(request.headers["Authorization"], "Token legacy-token")
            return httpx.Response(200, json={"results": [], "next": None})

        details = await self.resolve(handler, token="legacy-token")
        self.assertEqual(details.source, "zabbix")
        self.assertNotIn("olt_model", details.as_dict())

    async def test_ambiguous_ip_across_pages_falls_back_to_zabbix(self):
        async def handler(request):
            self.assertEqual(request.url.path, "/api/ipam/ip-addresses/")
            if request.url.params["offset"] == "0":
                return httpx.Response(200, json={"results": [address_row(7)], "next": "?offset=1"})
            self.assertEqual(request.url.params["offset"], "1")
            return httpx.Response(200, json={"results": [address_row(8)], "next": None})

        self.assertEqual((await self.resolve(handler)).source, "zabbix")

    async def test_http_error_falls_back_to_zabbix(self):
        async def handler(request):
            return httpx.Response(503)

        self.assertEqual((await self.resolve(handler)).source, "zabbix")

    async def test_unsupported_manufacturer_falls_back_to_zabbix(self):
        async def handler(request):
            if request.url.path == "/api/ipam/ip-addresses/":
                return httpx.Response(200, json={"results": [address_row(7)], "next": None})
            return httpx.Response(200, json={"device_type": {
                "model": "Unknown", "manufacturer": {"slug": "unsupported", "name": "Unsupported"},
            }})

        self.assertEqual((await self.resolve(handler)).source, "zabbix")

    async def test_timeout_falls_back_to_zabbix(self):
        async def handler(request):
            await asyncio.Event().wait()

        self.assertEqual((await self.resolve(handler, timeout="0.05")).source, "zabbix")

    async def test_explicit_vendor_skips_netbox(self):
        async def handler(request):
            self.fail("NetBox was queried despite the explicit vendor")

        self.assertEqual((await self.resolve(handler, explicit_vendor="zte")).source, "explicit")

    async def test_missing_token_skips_netbox(self):
        async def handler(request):
            self.fail("NetBox was queried without a configured token")

        self.assertEqual((await self.resolve(handler, token="")).source, "zabbix")
