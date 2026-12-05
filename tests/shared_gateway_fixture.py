"""Application-owned gateway wiring for account-service unit fixtures."""
from unittest.mock import AsyncMock, Mock


def fake_gateway(app):
    app.job_gateway = Mock(port=app.settings.background_gateway_port)
    app.job_gateway.client.aclose = AsyncMock()
    app.gateway_router = Mock()
