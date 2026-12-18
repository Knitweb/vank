import pytest


@pytest.fixture(autouse=True)
def _no_ambient_trusted_authorities(monkeypatch):
    """Tests never inherit the host's VANK_TRUSTED_AUTHORITIES."""
    monkeypatch.delenv("VANK_TRUSTED_AUTHORITIES", raising=False)
