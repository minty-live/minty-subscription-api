"""replay_scenarios seeds companies the way the app makes them (owner, 2026-11-13).

Since 2026-11-13 a company's subscriber (``entities.subscriber_user_id``) is its creator from
creation, and a trial converts only for a company whose billing was ACTIVATED (the payer stamped
on its rows by ``checkout.activate_entity_billing``). The harness predated both: its companies
had no subscriber, so the hub showed every trial-only one view-only, and its ``consent`` event
recorded consent without a payer, so every confirmed trial (the N-frames, C1's conversions)
EXPIRED at term end instead of converting - and the run read as one that worked.
"""

from __future__ import annotations

import pytest

from billing.management.commands import replay_scenarios as rs

from .conftest import make_entity, make_user, seed_country, seed_currency, seed_module, seed_plan

pytestmark = pytest.mark.django_db

MODULE = "PETTY_CASH"


def _run(user, names=("M11 Harbour & Vine Limited",)):
    return {
        "user_id": str(user.id), "email": "payer@test.com", "name": ("Pat", "Payer"),
        "tag": "T", "retag_from": "", "scenarios": [(name, []) for name in names],
    }


def _entity_row(entity_id):
    from minty_db.models import Entity

    return Entity.objects.get(id=str(entity_id))


def test_setup_makes_the_payer_each_new_companys_subscriber():
    from minty_db.models import Entity, UserEntity

    currency = seed_currency("HKD")
    seed_country(currency)
    payer = make_user("payer@test.com")
    run = _run(payer)

    made, joined = rs._make_companies(run, currency.id)

    assert (made, joined) == (1, 1)
    entity = Entity.objects.get(name=rs._clone_name(run, "M11 Harbour & Vine Limited"))
    assert str(entity.subscriber_user_id) == str(payer.id)
    assert UserEntity.objects.filter(user_id=payer.id, entity_id=entity.id, role="admin").exists()


def test_setup_gives_an_earlier_runs_subscriberless_company_its_payer_and_moves_no_one_else():
    from minty_db.models import Entity

    currency = seed_currency("HKD")
    seed_country(currency)
    payer = make_user("payer@test.com")
    someone = make_user("someone@test.com")
    run = _run(payer, names=("M11 Harbour & Vine Limited", "M12 Kestrel Foods Limited"))
    bare = make_entity(payer, name=rs._clone_name(run, "M11 Harbour & Vine Limited"),
                       currency=currency)
    held = make_entity(payer, name=rs._clone_name(run, "M12 Kestrel Foods Limited"),
                       currency=currency)
    Entity.objects.filter(id=str(held.id)).update(subscriber_user_id=someone.id)

    made, _joined = rs._make_companies(run, currency.id)

    assert made == 0
    assert str(_entity_row(bare.id).subscriber_user_id) == str(payer.id)
    assert str(_entity_row(held.id).subscriber_user_id) == str(someone.id)


def test_setup_gives_each_company_its_countrys_timezone_as_onboarding_does():
    # entities.timezone follows the country (owner, 2026-11-04); the hub's dates and the
    # billing mail read it. The harness left it empty, so seeded companies had no zone.
    from minty_db.models import Entity

    currency = seed_currency("HKD")
    seed_country(currency)
    payer = make_user("payer@test.com")
    run = _run(payer, names=("M11 Harbour & Vine Limited", "M12 Kestrel Foods Limited"))
    old = make_entity(payer, name=rs._clone_name(run, "M11 Harbour & Vine Limited"),
                      currency=currency)
    assert _entity_row(old.id).timezone is None

    rs._make_companies(run, currency.id)

    new = Entity.objects.get(name=rs._clone_name(run, "M12 Kestrel Foods Limited"))
    assert new.timezone == "Asia/Hong_Kong"
    assert _entity_row(old.id).timezone == "Asia/Hong_Kong"


def test_consent_activates_billing_so_the_trial_has_a_payer(monkeypatch):
    from minty_db.models import EntityBillingConsent, User

    from billing.services import store

    currency = seed_currency("HKD")
    country = seed_country(currency)
    payer = make_user("payer@test.com")
    entity = make_entity(payer, currency=currency, country=country, modules=(MODULE,))
    seed_module(MODULE, "Petty Cash")
    seed_plan(MODULE, 28000, display_name="Petty Cash")
    from datetime import timedelta

    from billing.services import clock

    end = clock.now() + timedelta(days=14)
    store.upsert_module_row(entity.id, MODULE, phase="trial", trial_end=end, app_access_until=end)
    run = _run(payer)
    # The picker's move without Stripe: the account is the payer's card group.
    monkeypatch.setattr(
        rs, "_pick_account",
        lambda e, r: store.nominate_card_for_entity(e.id, r["user_id"], "pm_test", "chosen"),
    )

    rs._consent(_entity_row(entity.id), User.objects.get(id=str(payer.id)), run)

    assert str(store.payer_for_entity(entity.id)) == str(payer.id)
    assert str(_entity_row(entity.id).subscriber_user_id) == str(payer.id)
    assert EntityBillingConsent.objects.filter(entity_id=str(entity.id)).exists()
    # Per module (2026-12-11): the running trial is TICKED, so it continues after its trial.
    row = store.module_row(entity.id, MODULE)
    assert store.trial_confirmed(row) is True
    assert EntityBillingConsent.objects.filter(
        entity_id=str(entity.id), function_code=MODULE, action="activate"
    ).count() == 1


def test_a_buy_records_the_bought_modules_own_consent():
    """``_buy`` reaches the charge directly, so the replay writes what ``confirm_modules_checkout``
    writes in the app: the bought module's 'activate' row - and only that module's."""
    from minty_db.models import EntityBillingConsent

    from billing.services import store

    currency = seed_currency("HKD")
    country = seed_country(currency)
    payer = make_user("payer@test.com")
    entity = make_entity(payer, currency=currency, country=country, modules=(MODULE,))
    seed_plan(MODULE, 28000, display_name="Petty Cash")
    from billing.services import clock

    store.upsert_module_row(entity.id, MODULE, payer.id, phase="active", first_billed_at=clock.now())

    rs._consent_to_bought(_entity_row(entity.id), _run(payer), MODULE)

    [row] = EntityBillingConsent.objects.filter(entity_id=str(entity.id), function_code__isnull=False)
    assert (row.function_code, row.action, row.amount) == (MODULE, "activate", 28000)
