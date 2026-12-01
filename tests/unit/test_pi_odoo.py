"""Unit tests of `pi_odoo.py` (shared Odoo XML-RPC session) with a fake server proxy.

No test reaches Odoo: `connect()` receives a fake `server_proxy` factory and `OdooSession`
receives a fake `models` object that records each `execute_kw` call.
"""
from __future__ import annotations

import pytest

import pi_odoo as po
from pi_secrets import OdooCredentials

pytestmark = pytest.mark.unit

CREDS = OdooCredentials(url="https://odoo.example.invalid", db="FAKE-db", username="FAKE-user",
                        api_token="FAKE-token-0123456789")


class FakeModels:
    def __init__(self, results=None):
        self.calls = []
        self.results = results or {}

    def execute_kw(self, db, uid, token, model, method, args, kwargs=None):
        self.calls.append((db, uid, token, model, method, args, kwargs))
        return self.results.get((model, method))


class FakeCommon:
    def __init__(self, uid):
        self.uid = uid
        self.calls = []

    def authenticate(self, db, user, token, extra):
        self.calls.append((db, user, token, extra))
        return self.uid


def _proxy_factory(uid, models=None):
    built = []
    common = FakeCommon(uid)
    models = models or FakeModels()

    def factory(url):
        built.append(url)
        return common if url.endswith("/common") else models

    return factory, built, common, models


def test_connect_authenticates_and_returns_a_session():
    factory, built, common, models = _proxy_factory(uid=7)
    session = po.connect(CREDS, server_proxy=factory)
    assert built == ["https://odoo.example.invalid/xmlrpc/2/common",
                     "https://odoo.example.invalid/xmlrpc/2/object"]
    assert common.calls == [("FAKE-db", "FAKE-user", "FAKE-token-0123456789", {})]
    assert (session.models, session.db, session.uid) == (models, "FAKE-db", 7)
    assert "FAKE-token-0123456789" not in repr(session)


@pytest.mark.parametrize("uid", [False, None, 0])
def test_connect_without_uid_raises(uid):
    factory, built, _, _ = _proxy_factory(uid=uid)
    with pytest.raises(po.OdooError, match="authentication failed") as exc:
        po.connect(CREDS, server_proxy=factory)
    assert "FAKE-token" not in str(exc.value)
    assert built == ["https://odoo.example.invalid/xmlrpc/2/common"], "no models proxy without a uid"


def test_execute_forwards_to_execute_kw():
    models = FakeModels({("product.master", "search_read"): [{"id": 1}]})
    session = po.OdooSession(models=models, db="FAKE-db", uid=3, api_token="FAKE-token")
    out = session.execute("product.master", "search_read", [["a", "=", 1]], fields=["name"])
    assert out == [{"id": 1}]
    assert models.calls == [("FAKE-db", 3, "FAKE-token", "product.master", "search_read",
                             [[["a", "=", 1]]], {"fields": ["name"]})]


KSA = {"id": 1, "name": "Fake KSA Co", "currency_id": [153, "SAR"]}


def test_ksa_company_is_picked_by_country_and_returned():
    models = FakeModels({("res.company", "search_read"): [KSA]})
    session = po.OdooSession(models=models, db="FAKE-db", uid=3, api_token="FAKE-token")
    assert po.get_ksa_company(session) == (1, "Fake KSA Co")
    assert models.calls == [("FAKE-db", 3, "FAKE-token", "res.company", "search_read",
                             [[["partner_id.country_id.code", "=", "SA"]]], {"fields": ["name", "currency_id"]})]


@pytest.mark.parametrize("companies, match", [
    ([], "found 0"),
    ([KSA, {**KSA, "id": 9, "name": "Fake KSA Co 2"}], "found 2"),
    ([{**KSA, "currency_id": [2, "USD"]}], "currency 'USD'"),
    ([{**KSA, "currency_id": False}], "currency None"),
], ids=["none", "two", "not-sar", "no-currency"])
def test_no_single_sar_saudi_company_refuses_to_guess(companies, match):
    models = FakeModels({("res.company", "search_read"): companies})
    session = po.OdooSession(models=models, db="FAKE-db", uid=3, api_token="FAKE-token")
    with pytest.raises(po.OdooError, match=match) as exc:
        po.get_ksa_company(session)
    assert "Not guessing the company" in str(exc.value)


# --- Review P2 (d9013ee): XML-RPC calls have a timeout -------------------------------------------
def test_default_timeout_and_transport_per_scheme():
    import inspect
    import xmlrpc.client

    assert po.XMLRPC_TIMEOUT_S == 300
    assert inspect.signature(po.connect).parameters["server_proxy"].default is po.server_proxy_with_timeout
    https = po.server_proxy_with_timeout("https://odoo.example.invalid/xmlrpc/2/common")
    http = po.server_proxy_with_timeout("http://127.0.0.1:9/xmlrpc/2/common")
    assert isinstance(https._ServerProxy__transport, xmlrpc.client.SafeTransport)
    assert not isinstance(http._ServerProxy__transport, xmlrpc.client.SafeTransport)


def test_a_server_that_never_answers_times_out():
    """Local socket only (loopback): it accepts the connection and never replies."""
    import socket
    import time

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        proxy = po.server_proxy_with_timeout(f"http://127.0.0.1:{port}/xmlrpc/2/common", timeout=0.5)
        t0 = time.monotonic()
        with pytest.raises((TimeoutError, socket.timeout)):
            proxy.version()
        assert time.monotonic() - t0 < 10, "the timeout did not apply"
