"""Suspended, and coming back (the owner, 2026-12-21; replaces 2026-12-12's unpaid days).

A paid module whose past-due window runs out is SUSPENDED - never cancelled, which is only the end
of the customer's own cancellation. Its failed renewal stays DUE (not voided) and nothing is
written to ``subscription_arrears``. Coming back:

* rule 3 - before the next billing date: the failed invoice is charged as it is; the billing date
  does not move;
* rule 4 - on or after it: ONE invoice, a) the failed month in full and b) a new full month from
  today; the payer's anchor moves to today - unless another of the payer's companies is still
  running, when b) runs to the current billing date and the anchor stays (owner, 2026-12-21).

The figures are the owner's example: billing on the 1st, Petty Cash HKD 280, the renewal of 1 Jan
(1 Jan - 1 Feb) fails, the 15-day window ends 16 Jan, the customer comes back on 20 Jan (rule 3)
or 5 Feb (rule 4).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.django_db

ANCHOR = datetime(2026, 12, 1, tzinfo=UTC)
FAILED = datetime(2027, 1, 1, tzinfo=UTC)          # the failed period: 1 Jan - 1 Feb
NEXT = datetime(2027, 2, 1, tzinfo=UTC)            # the next billing date
SUSPENDED_AT = datetime(2027, 1, 16, tzinfo=UTC)   # 1 Jan + the 15-day window
SWEEP = SUSPENDED_AT + timedelta(hours=1)
BEFORE_NEXT = datetime(2027, 1, 20, 9, tzinfo=UTC)
AFTER_NEXT = datetime(2027, 2, 5, 9, tzinfo=UTC)
CARD = "pm_card"


# --- the world ----------------------------------------------------------------------------------


class _Gateway:
    """The processor as the engine meets it: retrying an invoice, issuing one, voiding one."""

    def __init__(self, monkeypatch, *, decline=False):
        from billing.services import billing_gateway, changes, checkout

        self.decline = decline
        self.retried: list[tuple[str, str]] = []
        self.issued: list = []
        self.voided: list[str] = []
        self.access: list = []
        monkeypatch.setattr(billing_gateway, "retry_invoice", self._retry)
        monkeypatch.setattr(billing_gateway, "issue_invoice", self._issue)
        monkeypatch.setattr(billing_gateway, "void_invoice", self._void)
        monkeypatch.setattr(changes, "_next_attempt", lambda cid, payer, base: (f"{base}-1", None))
        monkeypatch.setattr(checkout, "_resolve_customer_id", lambda uid: "cus_payer")
        monkeypatch.setattr(checkout, "_preview_card_display", lambda uid, eid=None: "Visa 4242")
        monkeypatch.setattr(
            checkout, "_set_module_access", lambda eid, code, on: self.access.append((str(eid), code, on))
        )

    def _retry(self, external_id, payment_method=None):
        from billing.services import store

        self.retried.append((external_id, payment_method))
        if self.decline:
            return False, "card_declined"
        record = store.invoice_for_external_id(external_id)
        store.settle_invoice(record.id, status="paid")
        return True, None

    def _void(self, external_id):
        from billing.services import store

        self.voided.append(external_id)
        record = store.invoice_for_external_id(external_id)
        if record is not None:
            store.settle_invoice(record.id, status="void")
        return "voided"

    def _issue(self, customer_id, invoice, **kwargs):
        from minty_db.models import SubscriptionInvoice

        from billing.services.billing_gateway import BillingError

        external = f"in_new_{len(self.issued) + 1}"
        self.issued.append((invoice, kwargs))
        SubscriptionInvoice.objects.create(
            id=uuid.uuid4(), payer_user_id=kwargs["payer_user_id"],
            billing_group_id=kwargs["billing_group_id"], external_id=external,
            period_start=invoice.period.start, period_end=invoice.period.end,
            currency=invoice.currency.upper(), total=invoice.total,
            status="open" if self.decline else "paid", idempotency_key=kwargs["idempotency_key"],
        )
        if self.decline:
            raise BillingError("card_declined", invoice_id=external)
        return {"id": external, "status": "paid"}


def _clock(monkeypatch, when):
    from billing.services import clock

    monkeypatch.setattr(clock, "now", lambda: when)


def _payer(factories, email="payer@suspended.test"):
    from minty_db.models import UserStripeCustomer

    factories.seed_currency("HKD")
    factories.seed_plans()
    factories.seed_policy()
    factories.seed_modules()
    payer = factories.make_user(email)
    UserStripeCustomer.objects.create(
        id=uuid.uuid4(), user_id=payer.id, stripe_customer_id="cus_payer",
        anchor_at=ANCHOR, currency="HKD",
    )
    return payer


def _card(factories, payer, companies, *, phase="past_due", paid_through=FAILED, failed=True,
          card=CARD, external="in_failed"):
    """One card of ``payer`` with ``companies`` on it, and - with ``failed`` - its renewal of 1 Jan
    that failed, covering them all."""
    from minty_db.models import CurrencyInfo, SubscriptionInvoice, SubscriptionInvoiceLine

    from billing.services import store

    hkd = CurrencyInfo.objects.get(currency_code="HKD")
    group = store.create_billing_account(payer.id, card)
    store.set_group_paid_through(group.id, paid_through)
    entities, lines = [], []
    for name, codes in companies:
        entity = factories.make_entity(payer, name=name, currency=hkd, modules=codes)
        store.nominate_group_for_entity(entity.id, payer.id, group.id, source="chosen")
        for code in codes:
            store.upsert_module_row(entity.id, code, payer.id, phase=phase, first_billed_at=ANCHOR)
        lines.append((entity, store.billing_plan_for_codes(codes)))
        entities.append(entity)
    invoice = None
    if failed:
        invoice = SubscriptionInvoice.objects.create(
            id=uuid.uuid4(), payer_user_id=payer.id, billing_group_id=group.id,
            external_id=external, period_start=FAILED, period_end=NEXT, currency="HKD",
            total=sum(int(p.amount) for _e, p in lines), status="open",
            idempotency_key=f"renewal-{payer.id}-{FAILED:%Y%m%d}-{group.id}",
        )
        for entity, plan in lines:
            SubscriptionInvoiceLine.objects.create(
                id=uuid.uuid4(), invoice_id=invoice.id, entity_id=entity.id,
                entity_name=entity.name, product_name=plan.display_name, amount=plan.amount,
                kind="full", period_start=FAILED, period_end=NEXT, unit_amount=plan.amount,
            )
    return group, entities, invoice


def _world(factories, companies=(("Acme", ("PETTY_CASH",)),)):
    payer = _payer(factories)
    group, entities, invoice = _card(factories, payer, companies)
    return payer, group, entities, invoice


def _suspend(monkeypatch):
    """The access sweep once the window has run out."""
    from billing.services.access_sweep import sweep_expired_module_access

    _clock(monkeypatch, SWEEP)
    return sweep_expired_module_access()


def _phase(entity_id, code="PETTY_CASH"):
    from billing.services import store

    return store.module_row(entity_id, code).phase


def _reactivate(entity, payer, codes=("PETTY_CASH",), *, confirmed=True):
    from billing.services import reactivation

    return reactivation.reactivate(entity, payer, list(codes), confirmed=confirmed)


# --- the phase ----------------------------------------------------------------------------------


def test_suspended_grants_nothing_is_held_and_bills_no_further():
    """No access whatever the dates say; still HELD (Subscribe is refused - Reactivate is the way
    back); not on the next renewal; not a paid module (nothing is billed while suspended)."""
    from billing.services import access

    assert not access.grants_access(
        SWEEP, phase="suspended", period_end=NEXT, app_access_until=NEXT + timedelta(days=9)
    )
    assert access.is_subscribed(phase="suspended")
    assert not access.is_billing_forward(phase="suspended")
    assert not access.is_paid_module(phase="suspended", has_been_billed=True)


def test_the_window_running_out_suspends_and_keeps_the_failed_renewal_due(factories, monkeypatch):
    """16 Jan: suspended (not cancelled), access off, the renewal still OPEN - nothing voided and
    nothing written to subscription_arrears; the audit says suspend."""
    from minty_db.models import SubscriptionArrears, SubscriptionAuditLog

    gateway = _Gateway(monkeypatch)
    _payer_, _group, (acme,), invoice = _world(factories)

    swept = _suspend(monkeypatch)

    assert _phase(acme.id) == "suspended"
    assert {"entity_id": str(acme.id), "code": "PETTY_CASH"} in swept["disabled"]
    invoice.refresh_from_db()
    assert invoice.status == "open" and gateway.voided == []
    assert not SubscriptionArrears.objects.exists()
    entry = SubscriptionAuditLog.objects.get(entity_id=acme.id, action="suspend")
    assert (entry.phase_before, entry.phase_after) == ("past_due", "suspended")
    assert entry.app_access_until == SUSPENDED_AT


def test_a_cancellation_that_ran_out_is_still_cancelled(factories, monkeypatch):
    """The customer's own cancellation ends in cancelled, as before."""
    from billing.services import store

    _Gateway(monkeypatch)
    payer = _payer(factories)
    _group, (acme,), _inv = _card(
        factories, payer, (("Acme", ("PETTY_CASH",)),), phase="scheduled_cancel",
        paid_through=FAILED, failed=False,
    )
    store.upsert_module_row(acme.id, "PETTY_CASH", payer.id, app_access_until=FAILED)

    _suspend(monkeypatch)

    assert _phase(acme.id) == "cancelled"


def test_a_suspended_module_is_on_no_renewal(factories, monkeypatch):
    from billing.services import renewals

    _Gateway(monkeypatch)
    payer, _group, (acme,), _invoice = _world(factories)
    _suspend(monkeypatch)

    assert renewals.billable_codes_by_entity(payer.id).get(str(acme.id), set()) in (set(), frozenset())


# --- rule 3: back before the next billing date --------------------------------------------------


def test_rule_3_quote_is_the_failed_month_in_full(factories, monkeypatch):
    from billing.services import reactivation

    _Gateway(monkeypatch)
    payer, _group, (acme,), _invoice = _world(factories)
    _suspend(monkeypatch)
    _clock(monkeypatch, BEFORE_NEXT)

    quote = reactivation.quote(acme, payer, ["PETTY_CASH"])

    assert [(ln["kind"], ln["amount"]) for ln in quote["lines"]] == [("failed_period", 28000)]
    assert quote["lines"][0]["period_start"] == FAILED.isoformat()
    assert quote["lines"][0]["period_end"] == NEXT.isoformat()
    assert quote["total"] == 28000
    assert quote["next_billing_date"] == NEXT.isoformat()


def test_rule_3_charges_the_failed_invoice_itself_and_keeps_the_billing_date(factories, monkeypatch):
    """20 Jan: the failed invoice is charged on the card - no new invoice - and January is paid:
    active, paid to 1 Feb, the anchor unchanged, access back on."""
    from minty_db.models import EntityBillingConsent, SubscriptionAuditLog

    from billing.services import store

    gateway = _Gateway(monkeypatch)
    payer, group, (acme,), invoice = _world(factories)
    _suspend(monkeypatch)
    _clock(monkeypatch, BEFORE_NEXT)

    charged = _reactivate(acme, payer)

    assert gateway.retried == [("in_failed", CARD)] and gateway.issued == []
    invoice.refresh_from_db()
    assert invoice.status == "paid"
    assert charged["total"] == 28000
    assert _phase(acme.id) == "active"
    assert store.billing_group(group.id).paid_through == NEXT
    assert store.customer_mapping_for_user(payer.id).anchor_at == ANCHOR
    assert (str(acme.id), "PETTY_CASH", True) in gateway.access
    assert SubscriptionAuditLog.objects.filter(
        entity_id=acme.id, action="reactivate", phase_before="suspended", phase_after="active"
    ).count() == 1
    assert [c.action for c in EntityBillingConsent.objects.filter(entity_id=acme.id)] == ["activate"]


def test_rule_3_declined_changes_nothing(factories, monkeypatch):
    from billing.services import store
    from billing.services.checkout import CheckoutError

    gateway = _Gateway(monkeypatch, decline=True)
    payer, group, (acme,), invoice = _world(factories)
    _suspend(monkeypatch)
    _clock(monkeypatch, BEFORE_NEXT)

    with pytest.raises(CheckoutError) as refused:
        _reactivate(acme, payer)

    assert refused.value.status == 402
    assert gateway.retried == [("in_failed", CARD)]
    invoice.refresh_from_db()
    assert invoice.status == "open"
    assert _phase(acme.id) == "suspended"
    assert store.billing_group(group.id).paid_through == FAILED


def test_reactivating_needs_the_confirmation_first(factories, monkeypatch):
    from billing.services.checkout import ConfirmationNeeded

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme,), _invoice = _world(factories)
    _suspend(monkeypatch)
    _clock(monkeypatch, BEFORE_NEXT)

    with pytest.raises(ConfirmationNeeded):
        _reactivate(acme, payer, confirmed=False)
    assert gateway.retried == [] and _phase(acme.id) == "suspended"


# --- rule 4: back on or after the next billing date ---------------------------------------------


def test_rule_4_charges_the_failed_month_and_a_new_month_and_moves_the_anchor(factories, monkeypatch):
    """5 Feb: one invoice - 1 Jan - 1 Feb HKD 280 + 5 Feb - 5 Mar HKD 280 = 560; 1 Feb - 4 Feb is
    not charged. The anchor moves to 5 Feb, paid to 5 Mar; the old invoice is void (superseded)."""
    from billing.services import reactivation, store

    gateway = _Gateway(monkeypatch)
    payer, group, (acme,), invoice = _world(factories)
    _suspend(monkeypatch)
    _clock(monkeypatch, AFTER_NEXT)

    quote = reactivation.quote(acme, payer, ["PETTY_CASH"])
    assert [(ln["kind"], ln["amount"]) for ln in quote["lines"]] == [
        ("failed_period", 28000), ("new_period", 28000),
    ]
    assert quote["next_billing_date"] == datetime(2027, 3, 5, 9, tzinfo=UTC).isoformat()

    charged = _reactivate(acme, payer)

    (issued, kwargs), = gateway.issued
    assert [(ln.amount, ln.period_start, ln.period_end) for ln in issued.lines] == [
        (28000, FAILED, NEXT),
        (28000, AFTER_NEXT, datetime(2027, 3, 5, 9, tzinfo=UTC)),
    ]
    assert issued.total == 56000 and charged["total"] == 56000
    assert kwargs["payment_method"] == CARD and kwargs["billing_group_id"] == group.id
    assert gateway.retried == []
    assert store.customer_mapping_for_user(payer.id).anchor_at == AFTER_NEXT
    assert store.billing_group(group.id).paid_through == datetime(2027, 3, 5, 9, tzinfo=UTC)
    invoice.refresh_from_db()
    assert invoice.status == "void" and gateway.voided == ["in_failed"]
    assert _phase(acme.id) == "active"


def test_rule_4_with_another_company_running_keeps_the_anchor(factories, monkeypatch):
    """Beta (another card of the payer) renewed on 1 Feb and runs on: the anchor stays, and b)
    runs 5 Feb 09:00 - 1 Mar, prorated by the second (280 x 23.625/28 = 236.25); paid to 1 Mar."""
    from billing.services import store

    gateway = _Gateway(monkeypatch)
    payer = _payer(factories)
    group, (acme,), _invoice = _card(factories, payer, (("Acme", ("PETTY_CASH",)),))
    _card(factories, payer, (("Beta", ("PETTY_CASH",)),), phase="active",
          paid_through=datetime(2027, 3, 1, tzinfo=UTC), failed=False, card="pm_beta")
    _suspend(monkeypatch)
    _clock(monkeypatch, AFTER_NEXT)

    _reactivate(acme, payer)

    (issued, _kw), = gateway.issued
    assert [ln.amount for ln in issued.lines] == [28000, 23625]
    assert issued.lines[1].period_end == datetime(2027, 3, 1, tzinfo=UTC)
    assert store.customer_mapping_for_user(payer.id).anchor_at == ANCHOR
    assert store.billing_group(group.id).paid_through == datetime(2027, 3, 1, tzinfo=UTC)


def test_rule_4_declined_changes_nothing(factories, monkeypatch):
    from billing.services import store
    from billing.services.checkout import CheckoutError

    gateway = _Gateway(monkeypatch, decline=True)
    payer, group, (acme,), invoice = _world(factories)
    _suspend(monkeypatch)
    _clock(monkeypatch, AFTER_NEXT)

    with pytest.raises(CheckoutError) as refused:
        _reactivate(acme, payer)

    assert refused.value.status == 402
    invoice.refresh_from_db()
    assert invoice.status == "open"
    assert "in_new_1" in gateway.voided and "in_failed" not in gateway.voided
    assert _phase(acme.id) == "suspended"
    assert store.customer_mapping_for_user(payer.id).anchor_at == ANCHOR
    assert store.billing_group(group.id).paid_through == FAILED


@pytest.mark.parametrize("when", [BEFORE_NEXT, AFTER_NEXT])
def test_a_failed_invoice_shared_with_another_company_is_refused_for_now(factories, monkeypatch, when):
    """Open question (owner, 2026-12-21): what one company pays of a shared failed month. Until
    decided, its Reactivate answers 409 and charges nothing."""
    from billing.services.checkout import CheckoutError

    gateway = _Gateway(monkeypatch)
    payer, _group, (acme, _beta), invoice = _world(
        factories, (("Acme", ("PETTY_CASH",)), ("Beta", ("PETTY_CASH",)))
    )
    _suspend(monkeypatch)
    _clock(monkeypatch, when)

    with pytest.raises(CheckoutError) as refused:
        _reactivate(acme, payer)

    assert refused.value.status == 409
    assert gateway.retried == [] and gateway.issued == []
    invoice.refresh_from_db()
    assert invoice.status == "open" and _phase(acme.id) == "suspended"


# --- the anchor ---------------------------------------------------------------------------------


def test_the_anchor_moves_only_when_nothing_of_the_payer_is_running(factories, monkeypatch):
    from billing.services import store

    _Gateway(monkeypatch)
    payer = _payer(factories)
    _card(factories, payer, (("Beta", ("PETTY_CASH",)),), phase="active",
          paid_through=NEXT, failed=False)

    with pytest.raises(ValueError):
        store.move_billing_anchor(payer.id, AFTER_NEXT)
    assert store.customer_mapping_for_user(payer.id).anchor_at == ANCHOR


# --- the backfill: terminated for non-payment under the old rules -------------------------------


def _terminated_under_the_old_rule(factories, monkeypatch, *, write_off=True):
    """Acme as the 2026-12-12 rule left it: cancelled by a past-due termination, its renewal voided
    and its unpaid days owed (``write_off``), or left open (before that rule)."""
    from minty_db.models import SubscriptionArrears

    from billing.services import store

    payer, group, (acme,), invoice = _world(factories)
    store.upsert_module_row(acme.id, "PETTY_CASH", payer.id, phase="cancelled")
    store.record_action(
        entity_id=acme.id, function_code="PETTY_CASH", payer_user_id=payer.id,
        action="terminate", outcome="succeeded", phase_before="past_due",
        phase_after="cancelled", app_access_until=SUSPENDED_AT,
        note="past-due grace ran out; subscription terminated",
    )
    if write_off:
        invoice.status = "void"
        invoice.save(update_fields=["status"])
        SubscriptionArrears.objects.create(
            id=uuid.uuid4(), entity_id=acme.id, function_code="PETTY_CASH",
            payer_user_id=payer.id, billing_group_id=group.id, source_invoice_id=invoice.id,
            period_start=FAILED, period_end=NEXT, ended_at=SUSPENDED_AT, amount=13548,
            unit_amount=28000, currency="HKD", state="owed",
        )
    return payer, group, acme, invoice


def test_the_backfill_dry_run_changes_nothing(factories, monkeypatch):
    from io import StringIO

    from django.core.management import call_command
    from minty_db.models import SubscriptionArrears

    _Gateway(monkeypatch)
    _payer_, _group, acme, _invoice = _terminated_under_the_old_rule(factories, monkeypatch)
    out = StringIO()

    call_command("backfill_suspended", stdout=out)

    assert "would be suspended" in out.getvalue()
    assert _phase(acme.id) == "cancelled"
    assert SubscriptionArrears.objects.get(entity_id=acme.id).state == "owed"


def test_the_backfill_suspends_and_supersedes_the_unpaid_days(factories, monkeypatch):
    from io import StringIO

    from django.core.management import call_command
    from minty_db.models import SubscriptionArrears, SubscriptionAuditLog

    _Gateway(monkeypatch)
    _payer_, _group, acme, _invoice = _terminated_under_the_old_rule(factories, monkeypatch)

    call_command("backfill_suspended", "--apply", stdout=StringIO())

    assert _phase(acme.id) == "suspended"
    owed = SubscriptionArrears.objects.get(entity_id=acme.id)
    assert owed.state == "settled" and owed.settled_at is not None and owed.settled_invoice_id is None
    assert SubscriptionAuditLog.objects.filter(entity_id=acme.id, action="suspend").count() == 1
    # A second run finds nothing: the last phase change is now the backfill's.
    again = StringIO()
    call_command("backfill_suspended", "--apply", stdout=again)
    assert "no modules terminated for non-payment" in again.getvalue()


def test_a_customer_cancellation_is_not_backfilled(factories, monkeypatch):
    from io import StringIO

    from django.core.management import call_command

    from billing.services import store

    _Gateway(monkeypatch)
    payer = _payer(factories)
    _group, (acme,), _inv = _card(factories, payer, (("Acme", ("PETTY_CASH",)),),
                                  phase="cancelled", failed=False)
    store.record_action(
        entity_id=acme.id, function_code="PETTY_CASH", payer_user_id=payer.id,
        action="terminate", outcome="succeeded", phase_before="scheduled_cancel",
        phase_after="cancelled", note="access ran out after cancellation; subscription terminated",
    )

    call_command("backfill_suspended", "--apply", stdout=StringIO())

    assert _phase(acme.id) == "cancelled"


def test_a_backfilled_company_coming_back_pays_its_written_off_month_on_a_fresh_invoice(
    factories, monkeypatch
):
    """Rule 3 with the renewal voided by the old rule: a fresh invoice of the month, in full; the
    void one stays void."""
    from io import StringIO

    from django.core.management import call_command

    from billing.services import store

    gateway = _Gateway(monkeypatch)
    payer, group, acme, invoice = _terminated_under_the_old_rule(factories, monkeypatch)
    call_command("backfill_suspended", "--apply", stdout=StringIO())
    _clock(monkeypatch, BEFORE_NEXT)

    charged = _reactivate(acme, payer)

    (issued, _kw), = gateway.issued
    assert [(ln.kind, ln.amount, ln.period_start, ln.period_end) for ln in issued.lines] == [
        ("failed_period", 28000, FAILED, NEXT)
    ]
    assert charged["total"] == 28000 and gateway.retried == [] and gateway.voided == []
    invoice.refresh_from_db()
    assert invoice.status == "void"
    assert _phase(acme.id) == "active"
    assert store.billing_group(group.id).paid_through == NEXT
