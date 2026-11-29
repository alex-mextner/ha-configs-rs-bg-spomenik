"""Local-only network access for real bridge regression tests."""

import pytest


@pytest.fixture(autouse=True)
def local_transport_sockets(request: pytest.FixtureRequest) -> None:
    """Allow only loopback and Unix sockets when HA's pytest plugin is active."""
    if request.config.pluginmanager.hasplugin("homeassistant"):
        request.getfixturevalue("socket_enabled")
        import pytest_socket  # noqa: PLC0415 - plugin is only present under HA's test harness

        pytest_socket.socket_allow_hosts(["127.0.0.1"], allow_unix_socket=True)
