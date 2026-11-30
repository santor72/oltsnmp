from __future__ import annotations

import asyncio
import logging
from ipaddress import ip_address, ip_interface

import httpx

from app.core.registry import VendorRegistry
from app.inventory.provider import InventoryLookupResult

logger = logging.getLogger(__name__)


class NetBoxInventory:
    source = "netbox"

    def __init__(
        self,
        registry: VendorRegistry,
        netbox_url: str,
        netbox_token: str,
        timeout: float = 5.0,
        debug: bool = False,
    ) -> None:
        self.registry = registry
        self.api_url = f"{netbox_url.rstrip('/').removesuffix('/api')}/api/"
        scheme = "Bearer" if netbox_token.startswith("nbt_") else "Token"
        self.headers = {"Accept": "application/json", "Authorization": f"{scheme} {netbox_token}"}
        self.timeout = timeout
        self.debug = debug

    async def lookup_vendor(self, olt_ip: str) -> InventoryLookupResult:
        try:
            async with asyncio.timeout(self.timeout):
                async with httpx.AsyncClient(base_url=self.api_url, headers=self.headers, timeout=None) as client:
                    result = await self._lookup_device(client, olt_ip)
        except (TimeoutError, httpx.TimeoutException):
            result = self._miss(f"netbox lookup timed out after {self.timeout:g} seconds")
        except httpx.HTTPStatusError as exc:
            result = self._miss(f"netbox returned HTTP {exc.response.status_code}")
        except (httpx.RequestError, httpx.InvalidURL):
            result = self._miss("netbox request failed")
        except (KeyError, AttributeError, TypeError, ValueError):
            result = self._miss("invalid IP address or NetBox response")

        if self.debug:
            logger.warning(
                "netbox_inventory: olt_ip=%s vendor=%s model=%s note=%s",
                olt_ip, result.matched_vendor, result.olt_model, result.note,
            )
        return result

    async def _lookup_device(self, client: httpx.AsyncClient, olt_ip: str) -> InventoryLookupResult:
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
            for row in rows:
                if row["assigned_object_type"] != "dcim.interface" or ip_interface(row["address"]).ip != address:
                    continue
                device_id = row["assigned_object"]["device"]["id"]
                if type(device_id) is not int or device_id < 1:
                    return self._miss("invalid NetBox device ID")
                device_ids.add(device_id)
                if len(device_ids) > 1:
                    return self._miss("multiple NetBox devices share this IP")
            if not page["next"]:
                break
            if not rows:
                return self._miss("invalid NetBox pagination response")
            offset += len(rows)

        if not device_ids:
            return self._miss("no NetBox device interface found for this IP")

        device_id = next(iter(device_ids))
        response = await client.get(f"dcim/devices/{device_id}/", params={"fields": "device_type"})
        device_type = response.raise_for_status().json()["device_type"]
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
