from __future__ import annotations

from dataclasses import dataclass, field


class CredentialError(RuntimeError):
    pass


@dataclass(frozen=True)
class CLICredentials:
    username: str = field(repr=False)
    password: str = field(repr=False)
    secret: str = field(default="", repr=False)

    def validate(self) -> None:
        if not self.username:
            raise CredentialError("CLI_USERNAME environment variable is required for CLI endpoint")
        if not self.password:
            raise CredentialError("CLI_PASSWORD environment variable is required for CLI endpoint")


@dataclass(frozen=True)
class EnvironmentCredentials:
    community: str = field(repr=False)
    cli: CLICredentials

    async def get_snmp(self, host: str) -> str:
        if not self.community:
            raise CredentialError("SNMP_COMMUNITY environment variable is required for SNMP polling")
        return self.community

    async def get_cli(self, host: str) -> CLICredentials:
        self.cli.validate()
        return self.cli
