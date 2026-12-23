"""api_error rows in ui_event (minty_shared.django.ui_events, the user, 2026-12-22): every 5xx and
every 4xx but 401 and 404, with the endpoint's template, the request id and the tab; and the
preflight lets the front end send its call id and tab."""

from __future__ import annotations

import uuid

import pytest
from django.db import connection
from minty_db.models import UiEvent

from billing.tests.conftest import make_token

#: The rows are written with Postgres SQL into the schema: the SQLite run checks none of them.
pg_only = pytest.mark.skipif(connection.vendor != "postgresql", reason="ui_event rows are Postgres SQL")


@pytest.fixture(autouse=True)
def _no_storm():
    from minty_shared.django import ui_events

    ui_events.storm.reset()


def _rows():
    return list(UiEvent.objects.filter(event_type="api_error"))


@pg_only
def test_a_crash_is_a_row_with_its_class_template_request_id_and_tab(user, entity, monkeypatch):
    from django.test import Client

    def crash(*a, **k):
        raise KeyError("boom")

    monkeypatch.setattr("billing.api.modules._module_page", crash)
    call, tab = uuid.uuid4(), uuid.uuid4()
    res = Client(raise_request_exception=False).get(
        f"/api/entities/{entity.id}/modules",
        HTTP_AUTHORIZATION=f"Bearer {make_token(user.id, entity_id=entity.id)}",
        HTTP_X_REQUEST_ID=str(call), HTTP_X_MINTY_SESSION=str(tab),
    )
    assert res.status_code == 500 and res["X-Request-ID"] == call.hex
    (row,) = _rows()
    assert (row.app, row.service, row.http_status, row.error_class) == ("api", "subscription-api", 500, "KeyError")
    assert row.endpoint.endswith("/modules") and str(entity.id) not in row.endpoint
    assert (row.request_id, row.session_id) == (call, tab) and row.stack_hash


@pg_only
def test_signed_out_writes_nothing(client, user):
    res = client.get("/api/me/subscriptions", HTTP_AUTHORIZATION=f"Bearer {make_token(user.id, minutes=-1)}")
    assert res.status_code == 401
    assert _rows() == []


def test_the_preflight_lets_the_front_end_send_its_call_id_and_tab(client, settings):
    res = client.options(
        "/api/me/subscriptions",
        HTTP_ORIGIN=settings.MINTY_WEB_URL,
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization, x-request-id, x-minty-session",
    )
    allowed = res["Access-Control-Allow-Headers"].lower()
    assert "x-request-id" in allowed and "x-minty-session" in allowed
