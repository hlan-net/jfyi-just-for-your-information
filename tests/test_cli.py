"""Tests for CLI start-up helpers."""

from jfyi.cli import _ephemeral_secret_warning
from jfyi.config import Settings


def test_warns_when_secret_is_generated_in_multi_user_mode(monkeypatch):
    monkeypatch.delenv("JFYI_JWT_SECRET", raising=False)
    message = _ephemeral_secret_warning(Settings(_env_file=None, single_user_mode=False))
    assert message is not None
    assert "JFYI_JWT_SECRET" in message


def test_no_warning_when_secret_is_configured(monkeypatch):
    monkeypatch.setenv("JFYI_JWT_SECRET", "a-configured-secret")
    assert _ephemeral_secret_warning(Settings(_env_file=None, single_user_mode=False)) is None


def test_no_warning_in_single_user_mode(monkeypatch):
    monkeypatch.delenv("JFYI_JWT_SECRET", raising=False)
    assert _ephemeral_secret_warning(Settings(_env_file=None, single_user_mode=True)) is None
