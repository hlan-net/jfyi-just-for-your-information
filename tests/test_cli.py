"""Tests for CLI start-up helpers."""

import pytest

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


@pytest.mark.parametrize("blank", ["", "   ", "\t\n"])
def test_blank_secret_is_treated_as_unset(monkeypatch, blank):
    monkeypatch.setenv("JFYI_JWT_SECRET", blank)
    configured = Settings(_env_file=None, single_user_mode=False)
    assert "jwt_secret" not in configured.model_fields_set
    assert (
        configured.jwt_secret.get_secret_value()
        == Settings.model_fields["jwt_secret"].default.get_secret_value()
    )
    assert len(configured.jwt_secret.get_secret_value()) == 64
    message = _ephemeral_secret_warning(configured)
    assert message is not None
    assert "JFYI_JWT_SECRET" in message


def test_configured_secret_is_kept_verbatim(monkeypatch):
    monkeypatch.setenv("JFYI_JWT_SECRET", " a-configured-secret ")
    configured = Settings(_env_file=None, single_user_mode=False)
    assert configured.jwt_secret.get_secret_value() == " a-configured-secret "
    assert "jwt_secret" in configured.model_fields_set
