from __future__ import annotations

import re

from app.models import OLTPortsResult
from app.vendors.zte.adapter import ZTE320Adapter
from app.vendors.zte.oid import IF_NAME_OID


class ZTE300Adapter(ZTE320Adapter):
    @property
    def vendor_tags(self) -> tuple[str, ...]:
        return ("zte300",)

    @staticmethod
    def _normalize_port_name(name: str) -> str:
        match = re.fullmatch(r"gpon_([0-9]+)/([0-9]+)/([0-9]+)", name.strip())
        if match is None:
            return ""
        return "gpon-olt_" + "/".join(str(int(part)) for part in match.groups())

    async def get_ports(self, olt_ip: str) -> OLTPortsResult:
        return await self._discover_ports(olt_ip, (IF_NAME_OID, self._normalize_port_name))
