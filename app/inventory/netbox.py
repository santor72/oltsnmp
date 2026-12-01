from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from ipaddress import ip_address, ip_interface

import httpx

from app.core.registry import VendorRegistry
from app.inventory.provider import InventoryLookupResult

logger = logging.getLogger(__name__)


class NetBoxError(RuntimeError):
    pass


class NetBoxClient:
    """NetBox requests and device lookups scoped to one API request."""

    def __init__(self, url: str, token: str, timeout: float) -> None:
        self.api_url = f"{url.rstrip('/').removesuffix('/api')}/api/"
        scheme = "Bearer" if token.startswith("nbt_") else "Token"
        self.headers = {"Accept": "application/json", "Authorization": f"{scheme} {token}"}
        self.timeout = timeout
        self.devices: dict[str, dict | None | NetBoxError] = {}

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[httpx.AsyncClient]:
        try:
            async with asyncio.timeout(self.timeout):
                async with httpx.AsyncClient(base_url=self.api_url, headers=self.headers, timeout=None) as client:
                    yield client
        except (TimeoutError, httpx.TimeoutException):
            raise NetBoxError(f"NetBox request exceeded {self.timeout:g} seconds") from None
        except httpx.HTTPStatusError as exc:
            raise NetBoxError(f"NetBox returned HTTP {exc.response.status_code}") from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise NetBoxError("NetBox request failed") from None
        except (KeyError, AttributeError, TypeError, ValueError):
            raise NetBoxError("invalid IP address or NetBox response") from None

    async def lookup_device(self, olt_ip: str) -> dict | None:
        if olt_ip not in self.devices:
            try:
                async with self.connect() as client:
                    self.devices[olt_ip] = await self._lookup_device(client, olt_ip)
            except NetBoxError as exc:
                self.devices[olt_ip] = exc
        device = self.devices[olt_ip]
        if isinstance(device, NetBoxError):
            raise device
        return device

    async def _lookup_device(self, client: httpx.AsyncClient, olt_ip: str) -> dict | None:
        address = ip_address(olt_ip)
        device_ids: set[int] = set()
        offset = 0
        while True:
            response = await client.get(
                "ipam/ip-addresses/",
                params={"address": str(address), "assigned_object_type": "dcim.interface", "offset": offset},
            )
            page = response.raise_for_status().json()
            rows = page["results"]
            if not isinstance(rows, list):
                raise NetBoxError("invalid NetBox pagination response")
            for row in rows:
                if row["assigned_object_type"] != "dcim.interface" or ip_interface(row["address"]).ip != address:
                    continue
                device_id = row["assigned_object"]["device"]["id"]
                if type(device_id) is not int or device_id < 1:
                    raise NetBoxError("invalid NetBox device ID")
                device_ids.add(device_id)
                if len(device_ids) > 1:
                    raise NetBoxError("multiple NetBox devices share this IP")
            if not page["next"]:
                break
            if not rows:
                raise NetBoxError("invalid NetBox pagination response")
            offset += len(rows)

        if not device_ids:
            return None

        device_id = next(iter(device_ids))
        response = await client.get(f"dcim/devices/{device_id}/", params={"fields": "device_type,tags"})
        device = response.raise_for_status().json()
        if not isinstance(device, dict):
            raise NetBoxError("invalid NetBox device response")
        return device | {"id": device_id}


class NetBoxInventory:
    source = "netbox"

    def __init__(
        self,
        registry: VendorRegistry,
        netbox_url: str,
        netbox_token: str,
        timeout: float = 5.0,
        debug: bool = False,
        client: NetBoxClient | None = None,
    ) -> None:
        self.registry = registry
        self.client = client
        self.netbox_url = netbox_url
        self.netbox_token = netbox_token
        self.timeout = timeout
        self.debug = debug

    async def lookup_vendor(self, olt_ip: str) -> InventoryLookupResult:
        client = self.client or NetBoxClient(self.netbox_url, self.netbox_token, self.timeout)
        try:
            device = await client.lookup_device(olt_ip)
            if device is None:
                result = self._miss("no NetBox device interface found for this IP")
            else:
                result = self._match_device_type(device["device_type"])
        except NetBoxError as exc:
            result = self._miss(str(exc))
        except (KeyError, AttributeError, TypeError, ValueError):
            result = self._miss("invalid NetBox device type response")

        if self.debug:
            logger.warning(
                "netbox_inventory: olt_ip=%s vendor=%s model=%s note=%s",
                olt_ip, result.matched_vendor, result.olt_model, result.note,
            )
        return result

    def _match_device_type(self, device_type: dict) -> InventoryLookupResult:
        model = device_type["model"].strip() or None
        manufacturer = device_type["manufacturer"]
        for field in ("slug", "name"):
            value = (manufacturer.get(field) or "").strip()
            if not value:
                continue
            try:
                vendor = self.registry.get(value).vendor
            except ValueError:
                continue
            return InventoryLookupResult(
                matched_vendor=vendor,
                source=self.source,
                lookup_value=value,
                note="vendor matched by NetBox device type manufacturer",
                olt_model=model,
            )
        return self._miss("NetBox device manufacturer is unsupported")

    def _miss(self, note: str) -> InventoryLookupResult:
        return InventoryLookupResult(matched_vendor=None, source=self.source, note=note)
