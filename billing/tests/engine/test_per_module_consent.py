"""PER-MODULE TRIAL ACTIVATION AND CONSENT HISTORY (the owner, 2026-12-11/12).

* Activate confirms ONLY the ticked trials (``entity_module_subscription.confirmed_at``); the
  unticked ones end with their trial. Un-tick / re-tick change that one module.
* ``entity_billing_consent`` is append-only and per module: every activate / cancel /
  re-activate is a new row, and a module's consent is its LATEST row, counting only when it is
  'activate' for the current payer. Company rows (no module) authorise nothing.
* The trial-end job converts only confirmed trials; conversions and expiries are audited.
* A cancelled paid module asks again before it is re-activated; a module that is not live
  always asks before it is bought.
* Onboarding confirms the step-2 modules once a card is saved AND billing authorised.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from .conftest import make_entity, make_user, seed_country, seed_currency, seed_module, seed_plan

pytestmark = pytest.mark.django_db

PC, PR = "PETTY_CASH", "PAYMENT_REQUEST"


@pytest.fixture
def shop():
    """An admin, a company with both modules, their plans and the bundle."""
    currency = seed_currency("HKD")
    country = seed_country(currency)
    owner = make_user("owner@test.com")
    entity = make_entity(owner, currency=currency, country=country, modules=(PC, PR))
    seed_module(PC, "Petty Cash")
    seed_module(PR, "Payment Request")
    seed_plan(PC, 28000, display_name="Petty Cash")
    seed_plan(PR, 28000, display_name="Payment Request")
    _seed_bundle()
    return owner, entity


def _seed_bundle():
    """The two-module plan, when the catalogue seeder offers one."""
    from . import conftest

    if hasattr(conftest, "seed_bundle"):
        conftest.seed_bundle()


def _user(user_id):
    from minty_db.models import User

    return User.objects.get(id=str(user_id))


def _trials(entity, codes=(PC, PR), days=20):
    from billing.services import clock, store

    end = clock.now() + timedelta(days=days)
    for code in codes:
        store.upsert_module_row(entity.id, code, phase="trial", trial_end=end, app_access_until=end)


def _on_account(owner, entity):
    from billing.services import store

    store.upsert_customer_mapping(owner.id, "cus_test")
    store.nominate_card_for_entity(entity.id, owner.id, "pm_card", source="chosen")


def _row(entity, code):
    from minty_db.models import EntityModuleSubscription

    return EntityModuleSubscription.objects.get(entity_id=str(entity.id), function_code=code)


def _consents(entity, code=None):
    from minty_db.models import EntityBillingConsent

    q = EntityBillingConsent.objects.filter(entity_id=str(entity.id), function_code__isnull=False)
    if code:
        q = q.filter(function_code=code)
    return list(q.order_by("created_at", "id"))


def _audit(entity, code, action):
    from minty_db.models import SubscriptionAuditLog

    return list(
        SubscriptionAuditLog.objects.filter(
            entity_id=str(entity.id), function_code=code, action=action
        ).order_by("created_at")
    )


def _activate(owner, entity, codes):
    from billing.services import checkout

    _on_account(owner, entity)
    return checkout.activate_entity_billing(entity, _user(owner.id), codes=codes)


# --- activation ----------------------------------------------------------------------------


def test_activate_confirms_only_the_ticked_trial(shop):
    """M11's case: Petty Cash ticked, Payment Request not. Both get the payer; only Petty
    Cash is confirmed, has an 'activate' row and a trial_confirm audit row."""
    owner, entity = shop
    _trials(entity)

    from billing.services import store

    _activate(owner, entity, [PC])

    assert _row(entity, PC).confirmed_at is not None
    assert _row(entity, PR).confirmed_at is None
    assert str(_row(entity, PR).payer_user_id) == str(owner.id)
    assert store.trial_confirmed(_row(entity, PC)) is True
    assert store.trial_confirmed(_row(entity, PR)) is False
    [pc] = _consents(entity, PC)
    assert (pc.action, pc.source, str(pc.actor_user_id)) == ("activate", "confirmed", str(owner.id))
    assert pc.amount == 28000 and pc.currency == "HKD", "the plan shown: Petty Cash alone"
    assert _consents(entity, PR) == []
    [audit] = _audit(entity, PC, "trial_confirm")
    assert (audit.phase_before, audit.phase_after) == ("trial", "trial")
    assert str(audit.actor_user_id) == str(owner.id)
    # The company row still says who agreed to pay; it authorises no module.
    assert store.has_billing_consent(entity.id, owner.id) is True


def test_activate_without_codes_confirms_nothing(shop):
    owner, entity = shop
    _trials(entity)

    _activate(owner, entity, [])

    assert _row(entity, PC).confirmed_at is None and _row(entity, PR).confirmed_at is None
    assert _consents(entity) == []


def test_activating_a_code_with_no_running_trial_is_refused_and_writes_nothing(shop):
    owner, entity = shop
    _trials(entity, codes=(PC,))

    from billing.services import checkout, store

    with pytest.raises(checkout.CheckoutError) as exc:
        _activate(owner, entity, [PC, PR])

    assert exc.value.status == 422
    assert store.payer_for_entity(entity.id) is None, "the whole act rolled back"
    assert _consents(entity) == []


def test_untick_then_retick_appends_rows_and_the_latest_decides(shop):
    owner, entity = shop
    _trials(entity)
    _activate(owner, entity, [PC, PR])

    from billing.services import checkout, store

    checkout.cancel_module(entity, _user(owner.id), PR)
    assert _row(entity, PR).confirmed_at is None
    assert store.trial_confirmed(_row(entity, PR)) is False
    assert store.trial_confirmed(_row(entity, PC)) is True, "the other module is untouched"

    checkout.reactivate_module(entity, _user(owner.id), PR)
    assert store.trial_confirmed(_row(entity, PR)) is True
    assert [c.action for c in _consents(entity, PR)] == ["activate", "cancel", "activate"]
    assert [c.action for c in _consents(entity, PC)] == ["activate"]


def test_a_module_can_be_confirmed_later_on_an_activated_company(shop):
    owner, entity = shop
    _trials(entity)
    _activate(owner, entity, [PC])

    from billing.services import checkout, store

    checkout.authorize_entity_billing(entity, _user(owner.id), codes=[PR])

    assert store.trial_confirmed(_row(entity, PR)) is True
    [pr] = _consents(entity, PR)
    assert pr.action == "activate" and pr.source == "confirmed"


def test_consent_rows_are_never_rewritten_and_repeats_add_nothing(shop):
    owner, entity = shop
    _trials(entity)
    _activate(owner, entity, [PC])

    from billing.services import checkout

    checkout.authorize_entity_billing(entity, _user(owner.id), codes=[PC])  # a double click
    assert [c.action for c in _consents(entity, PC)] == ["activate"]
    assert len(_audit(entity, PC, "trial_confirm")) == 1


def test_an_old_payers_activate_row_does_not_authorise_a_new_payer(shop):
    owner, entity = shop
    other = make_user("other@test.com")
    _trials(entity, codes=(PC,))
    _activate(owner, entity, [PC])

    from minty_db.models import EntityModuleSubscription

    from billing.services import store

    EntityModuleSubscription.objects.filter(entity_id=str(entity.id)).update(payer_user_id=other.id)
    assert store.module_consent_active(entity.id, PC, other.id) is False
    assert store.trial_confirmed(_row(entity, PC)) is False


# --- the trial-end job ---------------------------------------------------------------------


def _due(entity):
    """Move every trial's end into the past."""
    from minty_db.models import EntityModuleSubscription

    from billing.services import clock

    past = clock.now() - timedelta(minutes=1)
    EntityModuleSubscription.objects.filter(entity_id=str(entity.id)).update(
        trial_end=past, app_access_until=past
    )


def test_the_job_converts_the_confirmed_trial_and_expires_the_other(shop, monkeypatch):
    owner, entity = shop
    _trials(entity)
    _activate(owner, entity, [PC])
    _due(entity)

    from billing.services import checkout

    billed = []

    def bill(entity_id, payer, customer, current, codes, **kw):
        billed.append(set(codes))
        return checkout.clock.now() + timedelta(days=30)

    monkeypatch.setattr(checkout, "_bill_module_change_in_house", bill)
    monkeypatch.setattr(checkout, "_resolve_customer_id", lambda uid: "cus_test")

    checkout.convert_or_expire_due_trials()

    assert billed == [{PC}], "only the ticked module is priced and billed"
    assert _row(entity, PC).phase == "active"
    assert _row(entity, PR).phase == "expired"
    [conv] = _audit(entity, PC, "trial_converted")
    assert (conv.phase_before, conv.phase_after, conv.actor_user_id) == ("trial", "active", None)
    [exp] = _audit(entity, PR, "trial_expired")
    assert (exp.phase_before, exp.phase_after, exp.actor_user_id) == ("trial", "expired", None)


def test_company_consent_alone_converts_nothing(shop, monkeypatch):
    owner, entity = shop
    _trials(entity)
    _activate(owner, entity, [])
    _due(entity)

    from billing.services import checkout

    monkeypatch.setattr(
        checkout, "_bill_module_change_in_house",
        lambda *a, **k: pytest.fail("nothing is confirmed, so nothing may be billed"),
    )
    monkeypatch.setattr(checkout, "_resolve_customer_id", lambda uid: "cus_test")

    checkout.convert_or_expire_due_trials()

    assert {_row(entity, PC).phase, _row(entity, PR).phase} == {"expired"}


# --- paid modules ask again ----------------------------------------------------------------


def _paid(owner, entity, code=PC):
    from billing.services import clock, store

    store.upsert_module_row(
        entity.id, code, owner.id, phase="active", first_billed_at=clock.now() - timedelta(days=5)
    )


def test_reactivating_a_cancelled_paid_module_asks_for_confirmation_first(shop, monkeypatch):
    owner, entity = shop
    _on_account(owner, entity)
    _paid(owner, entity)

    from billing.services import checkout, store

    store.record_module_consent(
        entity.id, PC, owner.id, action="activate", source="confirmed", actor_user_id=owner.id
    )
    monkeypatch.setattr(checkout, "_reprice_pending_extensions", lambda *a, **k: None)
    monkeypatch.setattr(checkout, "_cancel_module_in_house", _fake_paid_cancel)
    checkout.cancel_module(entity, _user(owner.id), PC)
    assert [c.action for c in _consents(entity, PC)] == ["activate", "cancel"]

    monkeypatch.setattr(checkout, "preview_reinstate_modules", lambda e, u, codes: {"codes": codes})
    with pytest.raises(checkout.ConfirmationNeeded) as exc:
        checkout.reactivate_module(entity, _user(owner.id), PC)
    assert exc.value.quote == {"codes": [PC]}
    assert _row(entity, PC).phase == "scheduled_cancel", "nothing changed without confirm"

    monkeypatch.setattr(checkout, "_reactivate_module_in_house", _fake_paid_reactivate)
    checkout.reactivate_module(entity, _user(owner.id), PC, confirmed=True)
    assert [c.action for c in _consents(entity, PC)] == ["activate", "cancel", "activate"]


def _fake_paid_cancel(entity, user, code, row, reason=None):
    """The in-house cancel's row write and its consent withdrawal, without the extension maths."""
    from billing.services import checkout, store

    store.upsert_module_row(entity.id, code, row.payer_user_id, phase="scheduled_cancel")
    checkout._withdraw_module_consent(entity.id, code, row.payer_user_id, user.id)
    return {"access_end": None, "extension_state": None}


def _fake_paid_reactivate(entity, user, code, row):
    from billing.services import store

    store.upsert_module_row(entity.id, code, row.payer_user_id, phase="active")


def test_buying_a_module_that_is_not_live_always_asks(shop, monkeypatch):
    """A trial that expired while its consent still read 'activate' (a declined card):
    buying it back shows the price and date again (the owner, 2026-12-12)."""
    owner, entity = shop
    _on_account(owner, entity)

    from billing.services import checkout, clock, store

    store.upsert_module_row(
        entity.id, PC, owner.id, phase="expired", trial_end=clock.now() - timedelta(days=1)
    )
    store.record_module_consent(
        entity.id, PC, owner.id, action="activate", source="confirmed", actor_user_id=owner.id
    )
    monkeypatch.setattr(checkout, "_resolve_customer_id", lambda uid: "cus_test")
    monkeypatch.setattr(
        checkout, "_create_paid_subscriptions",
        lambda *a, **k: pytest.fail("no charge before the payer confirms"),
    )

    answer = checkout.start_modules_checkout(entity, _user(owner.id), [PC])

    assert "needs_confirmation" in answer
    assert answer["needs_confirmation"]["billing_date"]


# --- onboarding ----------------------------------------------------------------------------


def test_onboarding_confirms_the_step2_modules_once_card_and_authorisation_exist(shop):
    owner, entity = shop
    _on_account(owner, entity)

    from billing.services import checkout, store

    # Step 2's sheet: card nominated, billing authorised - no trials yet.
    checkout.authorize_entity_billing(entity, _user(owner.id))
    # All Set: the trials start, the payer is stamped, the enabled modules are confirmed.
    checkout.start_trials_for_enabled_modules(entity, _user(owner.id))

    for code in (PC, PR):
        assert store.trial_confirmed(_row(entity, code)) is True
        [c] = _consents(entity, code)
        assert c.source == "onboarding"


def test_onboarding_without_authorising_confirms_nothing(shop):
    owner, entity = shop

    from billing.services import checkout, store

    checkout.start_trials_for_enabled_modules(entity, _user(owner.id))

    assert not store.trial_confirmed(_row(entity, PC))
    assert _consents(entity) == []


def test_removing_the_card_on_step2_undoes_the_confirmation_before_finalize(shop):
    """Step 2's Remove on the card (the user, 2026-12-21): the company comes off the card (the
    nomination goes; the card and the account stay), so finalize confirms nothing and the
    trials lapse at their end like a skipped sheet. Consent rows are history and stay."""
    owner, entity = shop
    _on_account(owner, entity)

    from minty_db.models import EntityBillingConsent

    from billing.services import checkout, store

    checkout.authorize_entity_billing(entity, _user(owner.id))
    checkout.withdraw_onboarding_billing(entity.id, owner.id)

    assert store.confirmed_payer_for_entity(entity.id) is None
    assert store.card_for_entity(str(entity.id), str(owner.id)) is None
    assert EntityBillingConsent.objects.filter(
        entity_id=str(entity.id), function_code__isnull=True
    ).count() == 1

    checkout.start_trials_for_enabled_modules(entity, _user(owner.id))
    for code in (PC, PR):
        assert not store.trial_confirmed(_row(entity, code))
    assert _consents(entity) == []

    _due(entity)
    checkout.convert_or_expire_due_trials()
    assert _row(entity, PC).phase == "expired"


def test_removing_the_card_after_the_trials_started_unconfirms_them(shop):
    """All Set's sheet confirms the running trials at once; removing the card afterwards
    takes each confirmation back - ``confirmed_at`` cleared, a 'cancel' consent row appended,
    an audit row - and the trial keeps running to its end."""
    owner, entity = shop
    _on_account(owner, entity)

    from billing.services import checkout, store

    checkout.start_trials_for_enabled_modules(entity, _user(owner.id))
    checkout.authorize_entity_billing(entity, _user(owner.id))
    store.establish_entity_payer(entity.id, owner.id)
    checkout.confirm_onboarding_modules(str(entity.id), str(owner.id), str(owner.id))
    assert store.trial_confirmed(_row(entity, PC))

    changed = checkout.withdraw_onboarding_billing(entity.id, owner.id)

    assert sorted(changed) == sorted([PC, PR])
    for code in (PC, PR):
        row = _row(entity, code)
        assert row.confirmed_at is None and row.phase == "trial"
        assert not store.trial_confirmed(row)
        assert [c.action for c in _consents(entity, code)] == ["activate", "cancel"]
        [audit] = _audit(entity, code, "cancel")
        assert audit.phase_before == "trial" and audit.phase_after == "trial"
    assert store.card_for_entity(str(entity.id), str(owner.id)) is None


def test_removing_the_card_touches_only_that_entity(shop):
    """The user, 2026-12-21: Remove unticks ONE entity. Another entity of the same payer, on the
    same card, keeps its nomination, its confirmed trials and its consent."""
    owner, entity = shop

    from billing.services import checkout, store

    currency = seed_currency("HKD")
    other = make_entity(
        owner, name="Second Shop", modules=(PC, PR),
        currency=currency, country=seed_country(currency),
    )
    for company in (entity, other):
        _on_account(owner, company)
        checkout.start_trials_for_enabled_modules(company, _user(owner.id))
        checkout.authorize_entity_billing(company, _user(owner.id))
        store.establish_entity_payer(company.id, owner.id)
        checkout.confirm_onboarding_modules(str(company.id), str(owner.id), str(owner.id))

    checkout.withdraw_onboarding_billing(entity.id, owner.id)

    assert store.card_for_entity(str(entity.id), str(owner.id)) is None
    assert store.card_for_entity(str(other.id), str(owner.id)) == "pm_card"
    assert store.confirmed_payer_for_entity(other.id) == str(owner.id)
    for code in (PC, PR):
        assert not store.trial_confirmed(_row(entity, code))
        assert store.trial_confirmed(_row(other, code)) is True
        assert [c.action for c in _consents(other, code)] == ["activate"]
        assert _audit(other, code, "cancel") == []


def test_removing_the_card_twice_changes_nothing_the_second_time(shop):
    owner, entity = shop
    _on_account(owner, entity)

    from billing.services import checkout

    checkout.authorize_entity_billing(entity, _user(owner.id))
    checkout.withdraw_onboarding_billing(entity.id, owner.id)

    assert checkout.withdraw_onboarding_billing(entity.id, owner.id) == []


def test_adding_the_card_again_after_removing_it_confirms_again(shop):
    owner, entity = shop
    _on_account(owner, entity)

    from billing.services import checkout, store

    checkout.authorize_entity_billing(entity, _user(owner.id))
    checkout.withdraw_onboarding_billing(entity.id, owner.id)
    _on_account(owner, entity)  # the sheet nominates the card again on its way to authorize
    checkout.authorize_entity_billing(entity, _user(owner.id))
    checkout.start_trials_for_enabled_modules(entity, _user(owner.id))

    for code in (PC, PR):
        assert store.trial_confirmed(_row(entity, code)) is True


def test_a_trial_nobody_activated_is_audited_when_it_expires(shop):
    """No payer, so nothing to charge - and the expiry still leaves an audit row (minty-db v0.29:
    the audit's payer may be NULL)."""
    owner, entity = shop
    _trials(entity, codes=(PC,))
    _due(entity)

    from billing.services import checkout

    checkout.convert_or_expire_due_trials()

    assert _row(entity, PC).phase == "expired"
    [exp] = _audit(entity, PC, "trial_expired")
    assert exp.payer_user_id is None and exp.actor_user_id is None
    assert "no subscriber" in exp.note
