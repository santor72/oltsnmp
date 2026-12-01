from __future__ import annotations

from pathlib import Path

import httpx

from app.core.credentials import CLICredentials, CredentialError, EnvironmentCredentials
from app.inventory.netbox import NetBoxClient, NetBoxError

PREFIX = "secrets-"
DEFAULT_PROFILE = "secrets-default"


def select_device_profile(tags: list[dict]) -> dict | None:
    profiles = [
        tag for tag in tags
        if tag["slug"].startswith(PREFIX) and tag["slug"] != PREFIX
    ]
    if len(profiles) > 1:
        slugs = ", ".join(sorted(tag["slug"] for tag in profiles))
        raise CredentialError(f"multiple access profiles assigned to NetBox device: {slugs}")
    return profiles[0] if profiles else None


class NetBoxCredentials:
    """Select a profile and load its credentials for a single poll."""

    def __init__(self, netbox: NetBoxClient, fallback: EnvironmentCredentials, key_file: str) -> None:
        self.netbox = netbox
        self.fallback = fallback
        self.key_file = key_file
        self.profiles: dict[str, tuple[int, str] | None] = {}
        self.values: dict[tuple[int, tuple[str, ...]], dict[str, str]] = {}
        self.session_key: str | None = None

    async def get_snmp(self, host: str) -> str:
        profile = await self._profile(host)
        if profile is None:
            return await self.fallback.get_snmp(host)
        return (await self._secrets(profile, ("snmp_ro",)))["snmp_ro"]

    async def get_cli(self, host: str) -> CLICredentials:
        profile = await self._profile(host)
        if profile is None:
            return await self.fallback.get_cli(host)
        values = await self._secrets(profile, ("cli_login", "cli_password", "cli_enable"))
        return CLICredentials(values["cli_login"], values["cli_password"], values.get("cli_enable", ""))

    async def _profile(self, host: str) -> tuple[int, str] | None:
        if host not in self.profiles:
            try:
                self.profiles[host] = await self._select_profile(host)
            except NetBoxError as exc:
                raise CredentialError(str(exc)) from None
            except (KeyError, AttributeError, TypeError, ValueError):
                raise CredentialError("invalid NetBox access profile response") from None
        return self.profiles[host]

    async def _select_profile(self, host: str) -> tuple[int, str] | None:
        device = await self.netbox.lookup_device(host)
        if device is None:
            return None

        if not isinstance(device["tags"], list):
            raise CredentialError("invalid NetBox device tags")
        tag = select_device_profile(device["tags"])
        if tag is None:
            async with self.netbox.connect() as client:
                response = await client.get("extras/tags/", params={"slug": DEFAULT_PROFILE})
                page = response.raise_for_status().json()
                tags = page["results"]
                if not isinstance(tags, list) or page["next"] or len(tags) > 1:
                    raise CredentialError("invalid NetBox response for secrets-default")
                if tags and tags[0]["slug"] != DEFAULT_PROFILE:
                    raise CredentialError("invalid NetBox response for secrets-default")
                tag = tags[0] if tags else None

        if tag is None:
            return None
        if type(tag["id"]) is not int or tag["id"] < 1:
            raise CredentialError("invalid NetBox access profile tag ID")
        return tag["id"], tag["slug"]

    async def _secrets(self, profile: tuple[int, str], roles: tuple[str, ...]) -> dict[str, str]:
        tag_id, slug = profile
        key = (tag_id, roles)
        if key not in self.values:
            try:
                self.values[key] = await self._read_secrets(tag_id, slug, roles)
            except NetBoxError as exc:
                raise CredentialError(f"cannot read NetBox access profile {slug}: {exc}") from None
        return self.values[key]

    async def _read_secrets(self, tag_id: int, slug: str, roles: tuple[str, ...]) -> dict[str, str]:
        values: dict[str, str] = {}
        async with self.netbox.connect() as client:
            if self.session_key is None:
                self.session_key = await self._open_session(client)

            offset = 0
            while True:
                response = await self._get_secrets_page(
                    client,
                    params={
                        "assigned_object_type": "extras.tag",
                        "assigned_object_id": tag_id,
                        "role": roles,
                        "offset": offset,
                    },
                )
                page = response.raise_for_status().json()
                rows = page["results"]
                if not isinstance(rows, list):
                    raise CredentialError("invalid NetBox Secrets pagination response")
                for row in rows:
                    role = row["role"]["slug"]
                    if (
                        row["assigned_object_type"] != "extras.tag"
                        or row["assigned_object_id"] != tag_id
                        or role not in roles
                    ):
                        raise CredentialError(f"unexpected secret in NetBox access profile {slug}")
                    if role in values:
                        raise CredentialError(f"duplicate {role} in NetBox access profile {slug}")
                    value = row.get("plaintext")
                    if not isinstance(value, str) or not value:
                        raise CredentialError(f"cannot read {role} in NetBox access profile {slug}")
                    values[role] = value
                if not page["next"]:
                    break
                if not rows:
                    raise CredentialError("invalid NetBox Secrets pagination response")
                offset += len(rows)

        for role in roles:
            if role != "cli_enable" and role not in values:
                raise CredentialError(f"missing {role} in NetBox access profile {slug}")
        return values

    async def _open_session(self, client: httpx.AsyncClient) -> str:
        try:
            private_key = Path(self.key_file).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise CredentialError("cannot read NETBOX_SECRETS_PRIVATE_KEY_FILE") from None

        payload = {"private_key": private_key, "preserve_key": True}
        path = "plugins/secrets/session-key/"
        response = await client.post(path, json=payload)
        if response.status_code in {404, 405}:
            path = "plugins/secrets/get-session-key/"
            response = await client.post(path, json=payload)
        if response.status_code == 500:
            # Concurrent initial requests may race to create the account's session.
            response = await client.post(path, json=payload)

        session_key = response.raise_for_status().json()["session_key"]
        if not isinstance(session_key, str) or not session_key:
            raise CredentialError("NetBox Secrets returned an invalid session key")
        return session_key

    async def _get_secrets_page(self, client: httpx.AsyncClient, params: dict) -> httpx.Response:
        path = "plugins/secrets/secrets/"
        response = await client.get(path, params=params, headers={"X-Session-Key": self.session_key})
        if response.status_code == 400 and "Invalid session key." in response.text:
            self.session_key = await self._open_session(client)
            response = await client.get(path, params=params, headers={"X-Session-Key": self.session_key})
        return response
