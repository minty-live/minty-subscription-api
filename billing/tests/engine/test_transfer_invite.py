# ruff: noqa: F811 - db_session is the imported fixture, named by each test
"""Invite + transfer in one step, and a member below admin raised on accept (the owner, 2026-12-12).

* "Invite someone new" on Transfer Subscription offers the transfer: to a member of the entity
  (any role) as if picked; to anybody else WITH an admin invitation and ONE email - the
  transfer's, whose button is the invitation's link. Accepting the transfer accepts the
  invitation: the recipient joins as an admin and becomes the subscriber.
* A member below admin may be picked; they become admin when they accept, and keep their role
  if they decline.
* A declined, withdrawn or lapsed offer closes its invitation.

Built on ``test_subscription_transfer``'s wiring: real rows, only the charge mocked.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from billing.tests.engine.test_subscription_transfer import (  # noqa: F401 - db_session is a fixture
    ENTITY,
    NEW,
    NOW,
    OLD,
    _user,
    _wire,
    db_session,
)

INVITEE = "fresh.admin@example.com"
STRANGER = uuid.UUID("0a7d0e6e-0000-4000-8000-00000000003f")


@pytest.fixture
def invite(monkeypatch):
    """``portal.invite_and_transfer`` with the subscriber and permission as a payer has them,
    and an accounts-api ``send`` that creates the invitation row the way accounts-api does."""
    from minty_db.models import Invitation

    from billing.services import portal
    from billing.services import store as sub_store

    monkeypatch.setattr(sub_store, "subscriber_for_entity", lambda _e: OLD)
    monkeypatch.setattr("core.policy.has_permission", lambda *_a, **_k: True)
    sent = []

    def _send(body):
        sent.append(body)
        row = Invitation.objects.create(
            entity_id=body["entity_id"], email=body["email"], role=body["role"],
            token=f"tok-{len(sent)}", status="pending", invited_by=OLD,
            expires_at=NOW + timedelta(days=7),
        )
        return {"status": "success", "invitation": {
            "id": str(row.id), "expires_at": row.expires_at.isoformat()}}, 201

    def _call(email):
        return portal.invite_and_transfer(OLD, ENTITY, email, send=_send)

    _call.sent = sent
    return _call


def _role(user_id):
    from minty_db.models import UserEntity

    return (
        UserEntity.objects.filter(entity_id=ENTITY, user_id=user_id, approved=True)
        .values_list("role", flat=True)
        .first()
    )


def _set_role(user_id, role):
    from minty_db.models import UserEntity

    UserEntity.objects.filter(entity_id=ENTITY, user_id=user_id).update(role=role)


# --- a member below admin ---------------------------------------------------------------


def test_a_cashier_may_be_offered_and_becomes_admin_on_accept(db_session, monkeypatch):
    transfers, calls = _wire(monkeypatch, db_session)
    _set_role(NEW, "cashier")

    ok, _msg, offer = transfers.offer_transfer(OLD, ENTITY, NEW)
    assert ok is True
    assert _role(NEW) == "cashier", "nothing changes until they accept"

    ok, _msg, _ = transfers.respond_to_transfer(NEW, offer["id"], accept=True)

    assert ok is True
    assert _role(NEW) == "admin"
    assert calls["flips"] and str(calls["flips"][0][1]) == str(NEW)


def test_a_cashier_who_declines_keeps_their_role(db_session, monkeypatch):
    transfers, _ = _wire(monkeypatch, db_session)
    _set_role(NEW, "cashier")
    _ok, _msg, offer = transfers.offer_transfer(OLD, ENTITY, NEW)

    ok, _msg, _ = transfers.respond_to_transfer(NEW, offer["id"], accept=False)

    assert ok is True
    assert _role(NEW) == "cashier"


def test_a_super_admin_is_never_lowered_by_accepting(db_session, monkeypatch):
    transfers, _ = _wire(monkeypatch, db_session)
    _set_role(NEW, "super_admin")
    _ok, _msg, offer = transfers.offer_transfer(OLD, ENTITY, NEW)

    assert transfers.respond_to_transfer(NEW, offer["id"], accept=True)[0] is True
    assert _role(NEW) == "super_admin"


def test_the_incoming_request_says_accepting_makes_them_admin(db_session, monkeypatch):
    transfers, _ = _wire(monkeypatch, db_session)
    _set_role(NEW, "accountant")
    transfers.offer_transfer(OLD, ENTITY, NEW)

    [item] = transfers.incoming_transfers_payload(NEW)

    assert item["joins_as_admin"] is True


# --- the invite box -----------------------------------------------------------------------


def test_a_members_address_in_the_box_offers_them_the_transfer_with_no_invitation(
    db_session, monkeypatch, invite
):
    _wire(monkeypatch, db_session)
    _set_role(NEW, "cashier")

    ok, _msg, offer = invite("NEW@test.com")  # their address, any case

    assert ok is True
    assert str(offer["to_user_id"]) == str(NEW) and offer["invitation_id"] is None
    assert invite.sent == [], "no invitation for someone already in the team"


def test_a_new_address_gets_one_invitation_and_one_offer(db_session, monkeypatch, invite):
    from minty_db.models import SubscriptionTransfer

    transfers, _ = _wire(monkeypatch, db_session)

    ok, _msg, offer = invite(INVITEE)

    assert ok is True
    assert invite.sent == [
        {"entity_id": str(ENTITY), "email": INVITEE, "role": "admin", "send_email": False}
    ]
    row = SubscriptionTransfer.objects.get(id=offer["id"])
    assert row.to_user_id is None and row.invitation_id is not None
    assert row.status == "pending"
    assert offer["to_name"] == INVITEE, "the payer's pending panel can name them"


def test_the_one_email_goes_to_the_invited_address_with_the_invitations_link(
    db_session, monkeypatch, invite
):
    from billing.services import notify

    _wire(monkeypatch, db_session)
    sent = []
    monkeypatch.setattr(notify, "notify", lambda uid, event, **kw: sent.append((uid, event, kw)))
    monkeypatch.setattr(notify, "base_url", lambda: "https://accounts.example")

    invite(INVITEE)

    [(uid, event, kw)] = sent
    assert event == notify.SUBSCRIBER_TRANSFER_REQUESTED
    assert str(uid) == str(OLD), "logged under the payer who asked: the invitee has no user row"
    assert kw["context"]["to_email"] == INVITEE
    assert kw["context"]["portal_url"] == "https://accounts.example/invitation/accept/tok-1"
    assert notify.address_for(uid, event, kw["context"]) == (INVITEE, "")


def test_an_offer_that_cannot_be_made_creates_no_invitation(db_session, monkeypatch, invite):
    transfers, _ = _wire(monkeypatch, db_session)
    assert transfers.offer_transfer(OLD, ENTITY, NEW)[0] is True  # one already waiting

    ok, msg, _ = invite(INVITEE)

    assert ok is False and "already a handover waiting" in msg
    assert invite.sent == []


def test_the_invitee_signs_in_accepts_and_joins_as_admin_and_subscriber(
    db_session, monkeypatch, invite
):
    from minty_db.models import Invitation, User

    transfers, calls = _wire(monkeypatch, db_session, admin=False, card=False)
    _ok, _msg, offer = invite(INVITEE)
    # They sign up with the invited address (accounts-api creates and approves the account).
    invitee = uuid.uuid4()
    _user(User, invitee, INVITEE, True).save(force_insert=True)
    from billing.services import store

    group = store.create_billing_account(invitee, "pm_1")
    store.nominate_group_for_entity(ENTITY, invitee, group.id, "chosen")

    [item] = transfers.incoming_transfers_payload(invitee)
    assert str(item["id"]) == str(offer["id"]) and item["joins_as_admin"] is True
    assert item["blockers"] == []

    ok, _msg, _ = transfers.respond_to_transfer(invitee, offer["id"], accept=True)

    assert ok is True
    assert _role(invitee) == "admin"
    assert Invitation.objects.get(id=offer["invitation_id"]).status == "accepted"
    assert str(calls["flips"][0][1]) == str(invitee)


def test_someone_else_cannot_take_an_invitees_offer(db_session, monkeypatch, invite):
    from minty_db.models import User

    transfers, _ = _wire(monkeypatch, db_session)
    _ok, _msg, offer = invite(INVITEE)
    _user(User, STRANGER, "someone.else@example.com", True).save(force_insert=True)

    assert transfers.incoming_transfers_payload(STRANGER) == []
    ok, msg, _ = transfers.respond_to_transfer(STRANGER, offer["id"], accept=True)

    assert ok is False and "sent to someone else" in msg


@pytest.mark.parametrize("how, invitation_status", [
    ("decline", "revoked"), ("cancel", "revoked"), ("expire", "expired"),
])
def test_an_offer_that_ends_unaccepted_closes_its_invitation(
    db_session, monkeypatch, invite, how, invitation_status
):
    from minty_db.models import Invitation, User

    transfers, _ = _wire(monkeypatch, db_session)
    _ok, _msg, offer = invite(INVITEE)
    if how == "decline":
        invitee = uuid.uuid4()
        _user(User, invitee, INVITEE, True).save(force_insert=True)
        assert transfers.respond_to_transfer(invitee, offer["id"], accept=False)[0] is True
    elif how == "cancel":
        assert transfers.cancel_transfer(OLD, offer["id"])[0] is True
    else:
        assert str(offer["id"]) in map(str, transfers._expire_lapsed(NOW + timedelta(days=8)))

    assert Invitation.objects.get(id=offer["invitation_id"]).status == invitation_status


def test_an_invitation_withdrawn_from_the_users_tab_ends_the_offer(
    db_session, monkeypatch, invite
):
    from minty_db.models import Invitation, SubscriptionTransfer, User

    transfers, _ = _wire(monkeypatch, db_session)
    _ok, _msg, offer = invite(INVITEE)
    Invitation.objects.filter(id=offer["invitation_id"]).update(status="revoked")
    invitee = uuid.uuid4()
    _user(User, invitee, INVITEE, True).save(force_insert=True)

    ok, msg, _ = transfers.respond_to_transfer(invitee, offer["id"], accept=True)

    assert ok is False and msg.startswith("That invitation was withdrawn")
    assert SubscriptionTransfer.objects.get(id=offer["id"]).status == "cancelled"
