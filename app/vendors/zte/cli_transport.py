from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any


from app.core.credentials import CLICredentials


class ZTECLITransport:
    default_fallback_access = "telnet"
    ssh_device_type = "zte_zxros"
    telnet_device_type = "zte_zxros_telnet"

    def __init__(
        self,
        username: str,
        password: str,
        secret: str,
        ssh_port: int,
        telnet_port: int,
        timeout: float,
        credentials_provider: Callable[[str], Awaitable[CLICredentials]] | None = None,
    ) -> None:
        self.credentials = CLICredentials(username, password, secret)
        self.credentials_provider = credentials_provider
        self.ssh_port = ssh_port
        self.telnet_port = telnet_port
        self.timeout = timeout

    def _connect_handler(self) -> Any:
        try:
            from netmiko import ConnectHandler  # type: ignore
        except ImportError as exc:
            raise RuntimeError("netmiko is required. Install dependencies from python_fastapi/requirements.txt") from exc
        return ConnectHandler

    async def run_commands(self, host: str, commands: list[str], access: str) -> dict[str, str]:
        credentials = await self.credentials_provider(host) if self.credentials_provider else self.credentials
        credentials.validate()
        return await asyncio.to_thread(self._run_commands_sync, host, commands, access, credentials)

    def _run_commands_sync(
        self, host: str, commands: list[str], access: str, credentials: CLICredentials,
    ) -> dict[str, str]:
        connect_handler = self._connect_handler()
        if access == "telnet":
            device_type = self.telnet_device_type
            port = self.telnet_port
        else:
            device_type = self.ssh_device_type
            port = self.ssh_port
        connection = connect_handler(
            device_type=device_type,
            host=host,
            username=credentials.username,
            password=credentials.password,
            secret=credentials.secret or None,
            port=port,
            timeout=self.timeout,
            conn_timeout=self.timeout,
            banner_timeout=self.timeout,
            auth_timeout=self.timeout,
            fast_cli=False,
        )
        try:
            if credentials.secret:
                connection.enable()
            return {
                command: connection.send_command(command, expect_string=r"#", read_timeout=self.timeout * 4)
                for command in commands
            }
        finally:
            connection.disconnect()
