"""Starting an ended paid module again (the owner, 2026-12-21; replaces 2026-12-12's unpaid days).

An ended paid module is one of two things:

* ``suspended`` - its renewal failed and the past-due window ran out. The failed renewal stays
  DUE (``checkout.terminate_lapsed_module``; nothing voided, nothing written to
  ``subscription_arrears``), and coming back pays it:

  - **rule 3**, back BEFORE the next billing date: the failed invoice itself is charged on the
    company's card. No new invoice; the billing date does not move.
  - **rule 4**, back ON OR AFTER it: ONE invoice with a) the failed month in full (the company's
    own lines of the failed renewal) and b) a new period from today. When nothing else of the
    payer is running, b) is a full month and the payer's anchor moves to today
    (``store.move_billing_anchor``); otherwise b) runs to the current billing date, prorated
    (``changes.build_change``), and the anchor stays (owner, 2026-12-21). The days between the
    failed period's end and today are not charged. Once paid, the failed renewal is voided as
    superseded, so the month is never owed twice.

  Every suspended module of the company comes back together: the failed line is the company's
  whole plan.
* ``cancelled`` with ``first_billed_at`` - the customer's own cancellation ran out. It owes
  nothing; Reactivate charges the new period only, to the current billing date.

OPEN QUESTIONS (owner, 2026-12-21), with the defaults here:

* a failed renewal SHARED with another company: what one company pays of it is undecided, so
  its Reactivate answers 409 "contact us" (logged) and charges nothing;
* coming back months later: still the one failed month (+ a new month);
* how long a suspended company keeps its data: no limit, nothing is deleted.

The quote (``quote``) is the same arithmetic as the charge and is shown before it; confirming
writes a per-module consent row. A decline changes nothing: the failed invoice stays due, a new
invoice is voided, and the customer can try again.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from django.db import transaction
from minty_db.models import SubscriptionInvoice, SubscriptionInvoiceLine

from billing.services import clock, money, store
from billing.services._log import logger
from billing.services.billing import Invoice, Line, Period, add_months, period_containing
from billing.services.constants import (
    AUDIT_REACTIVATE,
    CONSENT_SOURCE_CONFIRMED,
    OUTCOME_SUCCEEDED,
    PHASE_ACTIVE,
    PHASE_CANCELLED,
    PHASE_PAST_DUE,
    PHASE_SCHEDULED_CANCEL,
    PHASE_SUSPENDED,
)

KEY_KIND = "reactivate"
#: Line a) of a rule-4 invoice: the failed month, in full.
KIND_FAILED_PERIOD = "failed_period"
#: What a failed renewal reads as locally (``portal.FAILED_INVOICE_STATUSES``).
FAILED_STATUSES = ("open", "uncollectible")
RENEWAL_KEY_PREFIX = "renewal-"
#: No card nominated for the company: 402 in the words the hub reads as "pick a billing account"
#: (minty-web ``moduleChanges.noCardNominated``), as ``restart-billing`` answers.
NO_CARD = "Choose a card before reactivating this subscription."
CONTACT_US = "This subscription can't be reactivated yet. Please contact us."
DECLINED = (
    "We couldn't take the payment to reactivate this subscription. Please check your payment "
    "method and try again."
)
UNAVAILABLE = (
    "We couldn't reach the payment provider. Nothing was charged - please try again shortly."
)


@dataclass
class Plan:
    """What reactivating charges, and what follows - one object for the quote and the charge."""

    invoice: Invoice                     # the lines shown and charged
    next_billing: datetime               # the next billing date afterwards
    paid_through: datetime               # the card's paid-through afterwards
    failed: SubscriptionInvoice | None = None   # the failed renewal (suspended modules)
    charge_failed: bool = False          # rule 3: charge ``failed`` itself
    move_anchor: bool = False            # rule 4, nothing else running
    codes: set[str] = field(default_factory=set)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _is_uuid(value) -> bool:
    """Ids here are UUIDs; anything else (the engine tests' stand-ins) owns no invoice."""
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def suspended_codes(entity_id) -> set[str]:
    """The modules of this company suspended for non-payment."""
    return {
        str(row.function_code).upper()
        for row in store.module_rows_for_entity(entity_id)
        if row.phase == PHASE_SUSPENDED
    }


def ended_paid_codes(entity_id) -> set[str]:
    """The modules of this company that ended after being paid for: what Reactivate covers."""
    return suspended_codes(entity_id) | {
        str(row.function_code).upper()
        for row in store.module_rows_for_entity(entity_id)
        if row.phase == PHASE_CANCELLED and row.first_billed_at is not None
    }


def failed_renewal(entity_id) -> SubscriptionInvoice | None:
    """The renewal this company's suspension came from: its latest unpaid renewal holding a line
    for it. None when there is none (it was settled elsewhere, or voided by the 2026-12-12 rule
    before ``backfill_suspended``)."""
    if not _is_uuid(entity_id):
        return None
    invoice_ids = SubscriptionInvoiceLine.objects.filter(
        entity_id=str(entity_id), amount__gt=0
    ).values_list("invoice_id", flat=True)
    return (
        SubscriptionInvoice.objects.filter(
            id__in=list(invoice_ids),
            status__in=FAILED_STATUSES,
            idempotency_key__startswith=RENEWAL_KEY_PREFIX,
        )
        .order_by("-period_start", "-created_at")
        .first()
    )


def written_off_renewal(entity_id) -> SubscriptionInvoice | None:
    """The renewal of a company suspended by ``backfill_suspended``: terminated under the
    2026-12-12 rule, which VOIDED its failed renewal. Its lines still name the failed month, so
    coming back charges them on a fresh invoice. Only read for a suspended company."""
    if not _is_uuid(entity_id):
        return None
    invoice_ids = SubscriptionInvoiceLine.objects.filter(
        entity_id=str(entity_id), amount__gt=0
    ).values_list("invoice_id", flat=True)
    return (
        SubscriptionInvoice.objects.filter(
            id__in=list(invoice_ids), status="void", idempotency_key__startswith=RENEWAL_KEY_PREFIX,
        )
        .order_by("-period_start", "-created_at")
        .first()
    )


def source_renewal(entity_id) -> SubscriptionInvoice | None:
    """What a suspended company's failed month is read from: its unpaid renewal, else the one the
    2026-12-12 rule wrote off."""
    return failed_renewal(entity_id) or written_off_renewal(entity_id)


def _still_due(invoice) -> bool:
    """Whether ``invoice`` can be charged as it is: unpaid, and at the processor."""
    return invoice.status in FAILED_STATUSES and bool(invoice.external_id)


def _shared(invoice, entity_id) -> bool:
    """Whether ``invoice`` charges another company too."""
    return (
        SubscriptionInvoiceLine.objects.filter(invoice_id=invoice.id, amount__gt=0)
        .exclude(entity_id=str(entity_id))
        .exists()
    )


def _wanted(entity, codes) -> set[str]:
    """The modules to start again: those asked for, plus every other suspended module of the
    company (the failed line is the company's whole plan, so they come back together)."""
    from billing.services.checkout import CheckoutError

    wanted = {str(c).strip().upper() for c in (codes or []) if str(c).strip()}
    if not wanted:
        raise CheckoutError("Choose a module to reactivate.", status=422)
    not_ended = sorted(wanted - ended_paid_codes(entity.id))
    if not_ended:
        raise CheckoutError(
            f"Only an ended paid subscription can be reactivated ({', '.join(not_ended)}).",
            status=422,
        )
    suspended = suspended_codes(entity.id)
    return wanted | suspended if wanted & suspended else wanted


def _payer(entity_id, wanted) -> str | None:
    """The payer of ``wanted`` (any of the company's modules when None)."""
    for row in store.module_rows_for_entity(entity_id):
        if (wanted is None or str(row.function_code).upper() in wanted) and row.payer_user_id:
            return str(row.payer_user_id)
    return None


def _others_running(payer_user_id, entity_id, wanted) -> bool:
    """Whether any other paid module of the payer is live - which keeps the anchor where it is."""
    for row in store.module_rows_for_payer(payer_user_id):
        mine = str(row.entity_id) == str(entity_id) and str(row.function_code).upper() in wanted
        if mine or row.first_billed_at is None:
            continue
        if row.phase in (PHASE_ACTIVE, PHASE_PAST_DUE, PHASE_SCHEDULED_CANCEL):
            return True
    return False


def _failed_lines(invoice, entity_id) -> list[Line]:
    """Line a): the company's own lines of the failed renewal, in full."""
    out = []
    for ln in store.invoice_lines(invoice.id):
        if str(ln.entity_id) != str(entity_id) or int(ln.amount or 0) <= 0:
            continue
        out.append(Line(
            str(entity_id), ln.entity_name or "", ln.product_name or "", int(ln.amount),
            kind=KIND_FAILED_PERIOD,
            period_start=_aware(ln.period_start or invoice.period_start),
            period_end=_aware(ln.period_end or invoice.period_end),
            unit_amount=int(ln.unit_amount or ln.amount),
        ))
    return out


def _plan(entity, wanted: set[str], payer_user_id, now: datetime) -> Plan:
    """What reactivating ``wanted`` charges at ``now``. A read: nothing is written."""
    from billing.services import changes
    from billing.services.checkout import CheckoutError, _billed_codes_in_house

    anchor, cycle_currency = store.billing_cycle_for_user(payer_user_id)
    if anchor is None:
        logger.error("reactivate: payer {} of entity {} has no billing cycle", payer_user_id, entity.id)
        raise CheckoutError(CONTACT_US, status=409)
    name = getattr(entity, "name", None) or str(entity.id)
    suspended = wanted & suspended_codes(entity.id)

    failed = None
    lines: list[Line] = []
    if suspended:
        failed = source_renewal(entity.id)
        if failed is None:
            logger.error(
                "reactivate: entity {} is suspended ({}) but has no unpaid renewal to charge; "
                "run backfill_suspended or settle it by hand", entity.id, sorted(suspended),
            )
            raise CheckoutError(CONTACT_US, status=409)
        if _shared(failed, entity.id):
            # Open question (owner, 2026-12-21): what one company pays of a shared failed month.
            logger.error(
                "reactivate: entity {}'s failed renewal {} is shared with another company; "
                "refused until the owner decides the share", entity.id, failed.id,
            )
            raise CheckoutError(CONTACT_US, status=409)
        failed_period = Period(_aware(failed.period_start), _aware(failed.period_end))
        lines = _failed_lines(failed, entity.id)
        if now < failed_period.end:
            # Rule 3: the failed invoice, as it is; the billing date stays.
            return Plan(
                invoice=Invoice(currency=(failed.currency or cycle_currency or "").lower(),
                                period=failed_period, lines=tuple(lines)),
                next_billing=failed_period.end, paid_through=failed_period.end,
                # A written-off renewal (``backfill_suspended``) cannot be charged as it is: its
                # month goes on a fresh invoice instead.
                failed=failed, charge_failed=_still_due(failed), codes=wanted,
            )

    # Rule 4 (or a customer cancellation that ran out): a new period from now.
    move_anchor = bool(suspended) and not _others_running(payer_user_id, entity.id, wanted)
    period = Period(now, add_months(now, 1)) if move_anchor else period_containing(anchor, now)
    before = _billed_codes_in_house(entity.id)
    change = changes.build_change(entity.id, name, before, before | wanted, period, now)
    plan = store.billing_plan_for_codes(before | wanted)
    currency = (
        getattr(change, "currency", None)
        or (getattr(plan, "currency", None) or cycle_currency or "").lower()
    )
    lines += list(change.lines) if change else []
    return Plan(
        invoice=Invoice(currency=currency, period=period, lines=tuple(lines)),
        next_billing=period.end, paid_through=period.end,
        failed=failed, move_anchor=move_anchor, codes=wanted,
    )


def _view(plan: Plan, entity_id, payer_user_id) -> dict:
    from billing.services.checkout import _needs_confirmation, _preview_card_display

    invoice = plan.invoice
    currency = (invoice.currency or "").upper()

    def _line(line) -> dict:
        return {
            "kind": KIND_FAILED_PERIOD if line.kind == KIND_FAILED_PERIOD else (
                "credit" if line.amount < 0 else "new_period"
            ),
            "product": line.product_name,
            "period_start": line.period_start.isoformat() if line.period_start else None,
            "period_end": line.period_end.isoformat() if line.period_end else None,
            "amount": int(line.amount),
            "amount_formatted": money.format_minor(int(line.amount), currency),
        }

    shown = store.billing_plan_for_codes(sorted(plan.codes | _continuing(entity_id)))
    return {
        "codes": sorted(plan.codes),
        "currency": currency,
        "lines": [_line(line) for line in invoice.lines if line.amount],
        "total": int(invoice.total),
        "total_formatted": money.format_minor(int(invoice.total), currency),
        "next_billing_date": plan.next_billing.isoformat(),
        "monthly": int(shown.amount) if shown is not None else None,
        "monthly_formatted": (
            money.format_minor(int(shown.amount), currency) if shown is not None else None
        ),
        "label": shown.display_name if shown is not None else None,
        "needs_consent": _needs_confirmation(entity_id, payer_user_id, plan.codes),
        "card": _preview_card_display(payer_user_id, entity_id),
    }


def _continuing(entity_id) -> set[str]:
    from billing.services.checkout import _continuing_codes

    return _continuing_codes(entity_id)


def quote(entity, user, codes) -> dict:
    """What reactivating ``codes`` charges today - line by line - and what follows. A READ."""
    wanted = _wanted(entity, codes)
    payer = _payer(entity.id, wanted) or getattr(user, "id", None)
    return _view(_plan(entity, wanted, payer, clock.now()), entity.id, payer)


def _charge_failed(group, failed) -> None:
    """Rule 3: charge the failed renewal itself on the company's card (dunning's charge, which
    re-issues an invoice the processor will no longer collect). Raises ``CheckoutError`` unless
    it was paid."""
    from billing.services import dunning
    from billing.services.checkout import CheckoutError

    charged = dunning._charge(
        group, {"id": failed.external_id, "metadata": {"renewal_key": failed.idempotency_key}}
    )
    if charged.unavailable:
        raise CheckoutError(UNAVAILABLE, status=503)
    if not charged.paid:
        logger.warning(
            "reactivate: failed renewal {} not collected ({}); nothing changes",
            failed.external_id, "not collectable" if charged.stuck else charged.reason,
        )
        raise CheckoutError(DECLINED, status=402)


def _issue(entity, group, customer_id, payer, plan: Plan) -> dict | None:
    """Rule 4 / a cancellation's restart: charge the plan's invoice. Returns the paid result (None
    when it costs nothing); raises ``CheckoutError`` unless it was paid."""
    from billing.services import billing_gateway, changes
    from billing.services.checkout import CheckoutError, _void_unpaid_invoice

    invoice = plan.invoice
    if invoice.total <= 0:
        return None
    base = f"{KEY_KIND}-{entity.id}-{invoice.period.start:%Y%m%d}-{changes.codes_key(plan.codes)}"
    try:
        key, paid = changes._next_attempt(customer_id, payer, base)
        result = paid or billing_gateway.issue_invoice(
            customer_id,
            invoice,
            memo=_memo(entity, invoice),
            metadata={"change_key": key, "entity_id": str(entity.id), "billing_group": str(group.id)},
            idempotency_key=key,
            payment_method=group.stripe_payment_method_id,
            billing_group_id=group.id,
            payer_user_id=payer,
        )
    except Exception as exc:
        logger.exception("reactivate: could not charge entity {} for {}", entity.id, sorted(plan.codes))
        if getattr(exc, "claimed", False):
            raise CheckoutError(
                "This subscription is already being reactivated. Refresh the page in a moment.",
                status=409,
            ) from exc
        if _void_unpaid_invoice(getattr(exc, "invoice_id", None), entity.id, "reactivate") == "paid":
            return {"id": getattr(exc, "invoice_id", None), "status": "paid"}
        if billing_gateway.retryable(exc):
            raise CheckoutError(UNAVAILABLE, status=503) from exc
        raise CheckoutError(DECLINED, status=402) from exc
    if not result or result.get("status") != "paid":
        logger.warning(
            "reactivate: invoice {} for entity {} is {}; not reactivating",
            (result or {}).get("id"), entity.id, (result or {}).get("status"),
        )
        if _void_unpaid_invoice((result or {}).get("id"), entity.id, "reactivate") != "paid":
            raise CheckoutError(DECLINED, status=402)
    return result


def _supersede(failed) -> None:
    """Void the failed renewal whose month a paid rule-4 invoice now carries. A void that fails
    is logged loudly - the month is paid, but the old document still reads as due."""
    from billing.services import billing_gateway

    try:
        if failed.external_id:
            billing_gateway.void_invoice(failed.external_id)
        else:
            store.settle_invoice(failed.id, status="void")
    except Exception:
        logger.exception(
            "reactivate: failed renewal {} ({}) was paid on the reactivation invoice but could "
            "NOT be voided; it still shows as due - void it by hand", failed.id, failed.external_id,
        )


def reactivate(entity, user, codes, *, confirmed: bool = False) -> dict:
    """Charge what reactivating ``codes`` costs and start them again. Returns the quote it charged.

    Without ``confirmed`` it refuses with ``ConfirmationNeeded`` carrying the quote: the price is
    shown before anything is charged. Raises ``CheckoutError`` (402 declined or no card, 409 a
    press in flight or a case to settle by hand, 503 the processor failed) and grants nothing
    unless it was paid.
    """
    from billing.services.checkout import CheckoutError, ConfirmationNeeded, _resolve_customer_id

    wanted = _wanted(entity, codes)
    payer = _payer(entity.id, wanted)
    if not confirmed:
        raise ConfirmationNeeded(quote(entity, user, wanted))
    if payer is None:
        logger.error("reactivate: entity {} has no payer on {}", entity.id, sorted(wanted))
        raise CheckoutError(CONTACT_US, status=409)

    group = store.billing_group_for_entity(entity.id, payer)
    if group is None or not group.stripe_payment_method_id:
        logger.error(
            "reactivate: entity {} has no payment method nominated for payer {}; refusing to "
            "charge a card they did not choose for it", entity.id, payer,
        )
        raise CheckoutError(NO_CARD, status=402)
    customer_id = _resolve_customer_id(payer)
    if not customer_id:
        logger.error("reactivate: payer {} has no payment customer", payer)
        raise CheckoutError(NO_CARD, status=402)

    now = clock.now()
    plan = _plan(entity, wanted, payer, now)
    charged = _view(plan, entity.id, payer)

    result = None
    if plan.charge_failed:
        _charge_failed(group, plan.failed)
        result = {"id": plan.failed.external_id, "status": "paid"}
    else:
        result = _issue(entity, group, customer_id, payer, plan)
        if plan.failed is not None and plan.failed.status in FAILED_STATUSES:
            _supersede(plan.failed)

    _activate(entity, user, payer, group, plan, charged, (result or {}).get("id"), now)
    return charged


def _activate(entity, user, payer, group, plan: Plan, charged: dict, invoice_id, now) -> None:
    """After the payment: the modules active again, the card paid through, the anchor moved when
    the plan says so, a consent and an audit row per module, and access back on."""
    from billing.services.checkout import _set_module_access, _shown_plan

    wanted = plan.codes
    before = {
        str(row.function_code).upper(): row.phase
        for row in store.module_rows_for_entity(entity.id)
        if str(row.function_code).upper() in wanted
    }
    with transaction.atomic():
        if plan.move_anchor:
            store.move_billing_anchor(payer, now)
        for code in sorted(wanted):
            store.upsert_module_row(entity.id, code, payer, phase=PHASE_ACTIVE, app_access_until=None)
        current = store.billing_group(group.id).paid_through
        if current is None or _aware(current) < plan.paid_through:
            store.set_group_paid_through(group.id, plan.paid_through)
        if plan.failed is not None and store.billing_group(group.id).dunning_started_at is not None:
            store.end_group_dunning(group.id, status="active")
        shown = _shown_plan(entity.id)
        for code in sorted(wanted):
            store.record_module_consent(
                entity.id, code, payer,
                action=store.CONSENT_ACTIVATE, source=CONSENT_SOURCE_CONFIRMED,
                actor_user_id=getattr(user, "id", None), plan=shown,
            )
            store.record_action(
                entity_id=entity.id,
                function_code=code,
                payer_user_id=payer,
                actor_user_id=getattr(user, "id", None),
                action=AUDIT_REACTIVATE,
                outcome=OUTCOME_SUCCEEDED,
                phase_before=before.get(code, PHASE_CANCELLED),
                phase_after=PHASE_ACTIVE,
                note=(
                    f"reactivated; charged {charged['total_formatted']} {charged['currency']} "
                    f"(invoice {invoice_id or 'none'}), next billing date "
                    f"{plan.next_billing:%Y-%m-%d}"
                    + (f"; anchor moved to {now:%Y-%m-%d}" if plan.move_anchor else "")
                ),
            )
    for code in sorted(wanted):
        _set_module_access(entity.id, code, True)


# --- the account's card: a card changed while companies are suspended -----------------------------


def _suspended_on(group) -> list[str]:
    """The companies on this card with a suspended module of its payer, sorted."""
    ids = store.entity_ids_in_group(group.id)
    return sorted(
        {
            str(row.entity_id)
            for row in store.module_rows_for_payer(group.payer_user_id)
            if str(row.entity_id) in ids and row.phase == PHASE_SUSPENDED
        }
    )


def _entity(entity_id):
    from minty_db.models import Entity

    return store._by_pk(Entity, entity_id)


def _shared_plan(entity, failed) -> Plan:
    """Rule 3 for one company of a failed renewal the whole card is paying: its lines of it."""
    period = Period(_aware(failed.period_start), _aware(failed.period_end))
    return Plan(
        invoice=Invoice(currency=(failed.currency or "").lower(), period=period,
                        lines=tuple(_failed_lines(failed, entity.id))),
        next_billing=period.end, paid_through=period.end, failed=failed,
        codes=suspended_codes(entity.id),
    )


def suspended_extra_due(group) -> int:
    """What this card's suspended companies owe beyond the unpaid invoices the account already
    counts, in minor units: rule 4's new period once past the next billing date, and the whole
    failed month of a company whose renewal the 2026-12-12 rule wrote off (``backfill_suspended``).
    Added to the account's amount due, so the confirm shows what the charge will take. A company
    that cannot be priced adds nothing (logged by ``_plan``)."""
    from billing.services.checkout import CheckoutError

    now = clock.now()
    extra = 0
    for entity_id in _suspended_on(group):
        entity = _entity(entity_id)
        if entity is None:
            continue
        try:
            plan = _plan(entity, suspended_codes(entity_id), str(group.payer_user_id), now)
        except CheckoutError:
            continue
        counted = plan.failed is not None and plan.failed.status in FAILED_STATUSES
        extra += sum(
            int(ln.amount) for ln in plan.invoice.lines
            if not (counted and ln.kind == KIND_FAILED_PERIOD)
        )
    return extra


def settle_suspended(user_id, group) -> dict | None:
    """Charge every suspended company on this card to its (new) card, by the rules above - what a
    card change does once the payer confirmed the amount due (the owner, 2026-12-21). None when
    nothing on the card is suspended.

    A failed renewal shared by companies that are ALL suspended on this card is charged whole
    (rule 3), and all of them come back: the account's card pays the account's invoice. After its
    next billing date a shared one is not charged (the open question in the module docstring).
    Stops at the first refusal; what was paid stays paid (``settled``). Returns ``retry_now``'s
    shape: ``status`` paid | failed | unavailable | not_collectable.
    """
    from types import SimpleNamespace

    from billing.services.checkout import CheckoutError

    entity_ids = _suspended_on(group)
    if not entity_ids:
        return None
    user = SimpleNamespace(id=user_id)
    now = clock.now()
    settled: list[str] = []
    done: set[str] = set()
    for entity_id in entity_ids:
        if entity_id in done:
            continue
        entity = _entity(entity_id)
        failed = source_renewal(entity_id)
        try:
            if failed is not None and _still_due(failed) and _shared(failed, entity_id):
                on_it = {
                    str(ln.entity_id) for ln in store.invoice_lines(failed.id) if int(ln.amount or 0) > 0
                }
                if now >= _aware(failed.period_end) or not on_it <= set(entity_ids):
                    logger.error(
                        "reactivate: card {}'s shared failed renewal {} cannot be settled by the "
                        "card change (after its billing date, or a company on it is not "
                        "suspended here); settle it by hand", group.id, failed.id,
                    )
                    return {"status": "not_collectable", "invoice": failed.external_id,
                            "reason": None, "settled": settled}
                _charge_failed(store.billing_group(group.id), failed)
                for other in sorted(on_it):
                    company = _entity(other)
                    plan = _shared_plan(company, failed)
                    _activate(company, user, str(group.payer_user_id), group, plan,
                              _view(plan, other, str(group.payer_user_id)), failed.external_id, now)
                    done.add(other)
                settled.append(failed.external_id)
                continue
            reactivate(entity, user, sorted(suspended_codes(entity_id)), confirmed=True)
            done.add(entity_id)
            settled.append(entity_id)
        except CheckoutError as exc:
            status = {402: "failed", 503: "unavailable"}.get(exc.status, "not_collectable")
            logger.warning(
                "reactivate: card {} change could not bring entity {} back: {} ({})",
                group.id, entity_id, status, exc,
            )
            return {"status": status, "invoice": failed.external_id if failed else None,
                    "reason": str(exc), "settled": settled}
    return {"status": "paid", "invoice": None, "reason": None, "settled": settled}


def _memo(entity, invoice: Invoice) -> str:
    """The invoice memo: each line and the total, as the confirmation showed them."""
    name = getattr(entity, "name", None) or str(entity.id)
    parts = []
    for line in invoice.lines:
        if line.kind == KIND_FAILED_PERIOD:
            parts.append(
                f"Suspended period {line.period_start:%d %b %Y} - {line.period_end:%d %b %Y}: "
                f"{money.format_minor(line.amount, invoice.currency)}"
            )
        elif line.amount > 0:
            parts.append(
                f"New period {line.period_start:%d %b %Y} - {line.period_end:%d %b %Y}: "
                f"{money.format_minor(line.amount, invoice.currency)}"
            )
        elif line.amount < 0:
            parts.append(f"Unused time credited: {money.format_minor(line.amount, invoice.currency)}")
    return f"{name} reactivated. " + "; ".join(parts) + f". Total {money.format_minor(invoice.total, invoice.currency)}."
