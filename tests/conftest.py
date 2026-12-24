"""Test defaults: databases start with the seeded `admin` account, and changes need
no reason unless a test turns that on."""
import pytest

from app.config import settings


@pytest.fixture(autouse=True)
def _test_settings(monkeypatch):
    monkeypatch.setattr(settings, "FIRST_RUN_SETUP", False)
    monkeypatch.setattr(settings, "REQUIRE_CHANGE_REASONS", False)
