"""Tests for the /healthz Vault check ordering.

Regression: on a transient failure (DNS blip, timeout, TLS error) VaultClient.
health_check() returns ``sealed=True`` alongside ``error`` (pessimistic
default), so a sealed-first check in healthz misreported an unreachable Vault
as "sealed" and swallowed the real error (found live 2026-12-09: the alert
said sealed while Vault was still unsealed — a cilium DNS blip, per
docs/civo-kubernetes-operations.md).
"""

from unittest.mock import patch

from django.db import connection
from django.test import Client
import pytest

pytestmark = pytest.mark.django_db


class _FakeVaultClient:
    def __init__(self, health):
        self._health = health

    def health_check(self):
        return self._health


@pytest.fixture
def client():
    return Client()


@pytest.fixture(autouse=True)
def _no_db_check():
    with patch.object(connection, "ensure_connection"):
        yield


class TestHealthzVaultErrorOrdering:
    def test_transient_error_reported_as_unreachable_not_sealed(self, client):
        """A Vault error must surface as 'unreachable', never 'sealed'."""
        health = {
            "initialized": False,
            "sealed": True,
            "error": "Connection aborted: timeout",
        }
        with patch(
            "checktick_app.surveys.vault_client.get_vault_client",
            return_value=_FakeVaultClient(health),
        ):
            response = client.get("/healthz")

        assert response.status_code == 503
        body = response.json()
        assert body["vault"] == "unreachable"
        assert body["status"] == "degraded"
        assert "error" not in body or body.get("vault") != "sealed"

    def test_genuinely_sealed_vault_reported_as_sealed(self, client):
        """A true seal (no error key) still reports 'sealed'."""
        health = {"initialized": True, "sealed": True, "standby": False}
        with patch(
            "checktick_app.surveys.vault_client.get_vault_client",
            return_value=_FakeVaultClient(health),
        ):
            response = client.get("/healthz")

        assert response.status_code == 503
        body = response.json()
        assert body["vault"] == "sealed"
        assert body["status"] == "degraded"

    def test_healthy_vault_reports_ok(self, client):
        health = {"initialized": True, "sealed": False, "standby": False}
        with patch(
            "checktick_app.surveys.vault_client.get_vault_client",
            return_value=_FakeVaultClient(health),
        ):
            response = client.get("/healthz")

        assert response.status_code == 200
        body = response.json()
        assert body["vault"] == "ok"
