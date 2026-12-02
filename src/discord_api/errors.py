"""Discord errors without remote bodies, URLs or credentials in diagnostics."""


class DiscordAPIError(Exception):
    def __init__(self, status: int, code: int | None, route: str):
        self.status, self.code, self.route = status, code, route
        super().__init__(f"Discord {route}: HTTP {status}, code {code}")


class GatewayError(Exception):
    pass


class GatewayClosed(GatewayError):
    def __init__(self, code: int):
        self.code = code
        super().__init__(f"Discord gateway closed ({code})")
