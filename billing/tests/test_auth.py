"""Verifying Flask's token - and only verifying it.

This service mints nothing (cross-cutting rule 1). A token is accepted when it is signed
with the shared ``SECRET_KEY``, unexpired and names a real user; the portal (``/api/me/*``)
takes it with or without a company, the module page (``/api/entities/*``) only when the
caller holds a role on the company named by the token or the ``X-Entity-Id`` header.

"Accepted" here means the request reaches the handler rather than being stopped at the door
with 401: the portal answers its empty table (step 3 slice A), the module page its page model
(slice B) - 200 both.
"""

from __future__ import annotations

import uuid

import pytest

from billing.tests.conftest import make_token

pytestmark = pytest.mark.django_db

PORTAL_ACCEPTED = 200  # /api/me/subscriptions, the empty table for a payer with nothing
MODULE_PAGE_ACCEPTED = 200  # /api/entities/{id}/modules, the page model of a company with nothing


def _bearer(token):
    return {"HTTP_AUTHORIZATION": f"Bearer {token}"}


# ---- the portal: person-scoped ----------------------------------------------------------


def test_unscoped_flask_token_reaches_the_portal(client, user):
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id)))
    assert res.status_code == PORTAL_ACCEPTED


def test_scoped_flask_token_reaches_the_portal_too(client, user, entity):
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, entity_id=entity.id)))
    assert res.status_code == PORTAL_ACCEPTED


def test_portal_tolerates_a_company_the_caller_has_no_role_on(client, other_user, entity):
    # SelfBearerAuth: identity is not in doubt, the company is irrelevant to /api/me.
    res = client.get(
        "/api/me/subscriptions", **_bearer(make_token(other_user.id, entity_id=entity.id))
    )
    assert res.status_code == PORTAL_ACCEPTED


def test_forged_token_is_refused(client, user):
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, key="not-the-shared-key-not-the-shared-key")))
    assert res.status_code == 401
    assert res.json() == {"error": "Unauthorized"}


def test_expired_token_is_refused(client, user):
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, minutes=-1)))
    assert res.status_code == 401


def test_unknown_user_is_refused(client, db):
    res = client.get("/api/me/subscriptions", **_bearer(make_token(uuid.uuid4())))
    assert res.status_code == 401


def test_a_token_whose_sign_in_has_ended_is_refused(client, user, entity, hub_sessions):
    # Signed out of Minty, or 60 minutes without activity (Phase 9): both doors end with it.
    hub_sessions.end("gone")
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, sid="gone")))
    # The reason (owner, 2026-11-19): the app says "Your session has expired", never renews.
    assert res.status_code == 401 and res.json() == {"error": "Unauthorized", "reason": "session_expired"}
    res = client.get(f"/api/entities/{entity.id}/modules", **_bearer(make_token(user.id, entity_id=entity.id, sid="gone")))
    assert res.status_code == 401 and res.json()["reason"] == "session_expired"


def test_accounts_api_unreachable_refuses_a_sign_in_not_confirmed_lately_with_a_503(client, user, entity,
                                                                                   hub_sessions):
    # minty-shared v0.9 (owner, 2026-11-19): a short grace, then refuse - never a sign-out. Both doors.
    hub_sessions.unreachable()
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, sid="s1")))
    assert res.status_code == 503 and res.json() == {"error": "Minty can't check your sign-in just now. Try again in a minute."}
    res = client.get(f"/api/entities/{entity.id}/modules", **_bearer(make_token(user.id, entity_id=entity.id, sid="s1")))
    assert res.status_code == 503 and res.json() == {"error": "Minty can't check your sign-in just now. Try again in a minute."}


def test_someone_who_owes_the_terms_is_refused_with_a_403_until_they_accept(client, user, entity, hub_sessions):
    # The T&C rework (2026-12-02, fail closed): accounts-api's touch says the Terms are owed. Both doors.
    refused = {"error": "Accept Minty's terms to continue.", "code": "terms_acceptance_required"}
    hub_sessions.owe_terms("s1")
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, sid="s1")))
    assert res.status_code == 403 and res.json() == refused
    res = client.get(f"/api/entities/{entity.id}/modules", **_bearer(make_token(user.id, entity_id=entity.id, sid="s1")))
    assert res.status_code == 403 and res.json() == refused
    hub_sessions.accept_terms("s1")
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, sid="s1")))
    assert res.status_code == 200


def test_an_expired_token_whose_sign_in_has_ended_says_so(client, user, hub_sessions):
    # The usual case after 60 idle minutes: the token ran out AND the sign-in ended.
    hub_sessions.end("gone")
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, minutes=-60, sid="gone")))
    assert res.status_code == 401 and res.json() == {"error": "Unauthorized", "reason": "session_expired"}


def test_an_expired_token_whose_sign_in_lives_is_renewed_quietly(client, user, hub_sessions):
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, minutes=-60, sid="s1")))
    assert res.status_code == 401 and res.json() == {"error": "Unauthorized"}
    assert hub_sessions.calls == ["s1"]


def test_a_live_sign_in_is_kept_alive_at_most_once_a_minute(client, user, hub_sessions):
    for _ in range(2):
        assert client.get("/api/me/subscriptions", **_bearer(make_token(user.id, sid="s1"))).status_code == 200
    assert hub_sessions.calls == ["s1"]


def test_a_token_from_before_the_sid_is_accepted_until_it_expires(client, user, hub_sessions):
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, sid="")))
    assert res.status_code == PORTAL_ACCEPTED and hub_sessions.calls == []


def test_missing_bearer_is_refused(client, db):
    assert client.get("/api/me/subscriptions").status_code == 401
    assert client.get("/api/me/subscriptions", HTTP_AUTHORIZATION="Basic abc").status_code == 401


# ---- the module page: company-scoped ---------------------------------------------------


def test_member_reaches_the_module_page(client, user, entity):
    res = client.get(f"/api/entities/{entity.id}/modules", **_bearer(make_token(user.id, entity_id=entity.id)))
    assert res.status_code == MODULE_PAGE_ACCEPTED


def test_unscoped_token_plus_header_reaches_the_module_page(client, user, entity):
    # The page reached FROM the portal: unscoped token, company in X-Entity-Id.
    res = client.get(
        f"/api/entities/{entity.id}/modules",
        HTTP_X_ENTITY_ID=str(entity.id),
        **_bearer(make_token(user.id)),
    )
    assert res.status_code == MODULE_PAGE_ACCEPTED


def test_non_member_is_refused_on_the_module_page(client, other_user, entity):
    res = client.get(
        f"/api/entities/{entity.id}/modules",
        **_bearer(make_token(other_user.id, entity_id=entity.id)),
    )
    assert res.status_code == 401


def test_unscoped_token_without_header_is_refused_on_the_module_page(client, user, entity):
    # BearerAuth: an unscoped token opens a company route only with X-Entity-Id.
    res = client.get(f"/api/entities/{entity.id}/modules", **_bearer(make_token(user.id)))
    assert res.status_code == 401


def test_system_superadmin_reads_any_company(client, other_user, entity):
    other_user.system_role = "superadmin"
    other_user.save(update_fields=["system_role"])
    res = client.get(
        f"/api/entities/{entity.id}/modules",
        **_bearer(make_token(other_user.id, entity_id=entity.id, system_role="superadmin")),
    )
    assert res.status_code == MODULE_PAGE_ACCEPTED


# ---- an archived company: closed to everyone ----------------------------------------------
# Needs minty-db's ``entities.archived_at`` (the pin after v0.4).


def _archive(entity):
    from django.utils import timezone

    entity.archived_at = timezone.now()
    entity.save(update_fields=["archived_at"])


def test_a_member_is_refused_an_archived_companys_module_page(client, user, entity):
    _archive(entity)
    res = client.get(f"/api/entities/{entity.id}/modules", **_bearer(make_token(user.id, entity_id=entity.id)))
    assert res.status_code == 401  # the same door as a company they hold no role on


def test_the_header_route_is_refused_for_an_archived_company(client, user, entity):
    _archive(entity)
    res = client.get(f"/api/entities/{entity.id}/modules", HTTP_X_ENTITY_ID=str(entity.id),
                     **_bearer(make_token(user.id)))
    assert res.status_code == 401


def test_a_superadmin_gets_no_virtual_role_on_an_archived_company(client, other_user, entity):
    other_user.system_role = "superadmin"
    other_user.save(update_fields=["system_role"])
    _archive(entity)
    res = client.get(f"/api/entities/{entity.id}/modules",
                     **_bearer(make_token(other_user.id, entity_id=entity.id, system_role="superadmin")))
    assert res.status_code == 401


def test_the_portal_still_answers_with_a_token_scoped_to_an_archived_company(client, user, entity):
    # SelfBearerAuth: the person is not in doubt; the archived company is simply not their context.
    _archive(entity)
    res = client.get("/api/me/subscriptions", **_bearer(make_token(user.id, entity_id=entity.id)))
    assert res.status_code == PORTAL_ACCEPTED


# ---- the payer portal names its rows' companies over a scoped token (production, 2026-11-26) -----


def test_a_header_naming_another_company_is_checked_and_logged_as_info(client, user, entity, caplog):
    """The payer portal, opened from company A, asks about company B's row: header B over A's
    token. Header B is the company checked (the caller administers it); the pair is expected, so
    it is no warning."""
    from minty_db.models import Entity, UserEntity

    other = Entity.objects.create(id=uuid.uuid4(), name="Second Shop", country_code="HK", status="connected")
    UserEntity.objects.create(user_id=user.id, entity_id=other.id, role="admin", approved=True)
    with caplog.at_level("INFO", logger="billing-api"):
        res = client.get(f"/api/entities/{other.id}/modules", HTTP_X_ENTITY_ID=str(other.id),
                         **_bearer(make_token(user.id, entity_id=entity.id)))
    assert res.status_code == MODULE_PAGE_ACCEPTED, res.content
    pair = [r for r in caplog.records if str(other.id) in r.getMessage() and str(entity.id) in r.getMessage()]
    assert [(r.levelname, r.getMessage()) for r in pair] == [(
        "INFO",
        f"X-Entity-Id names another company than the token (the payer portal's rows): "
        f"header={other.id}, token={entity.id}, user={user.id}",
    )]
