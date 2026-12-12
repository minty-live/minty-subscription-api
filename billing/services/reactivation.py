"""Starting an ended paid module again: one invoice, its unpaid days and the new period (the owner,
2026-12-12).

An ended paid module is ``cancelled`` with ``first_billed_at`` set: terminated when its past-due
window ran out, or when the days its own cancellation bought ran out. ``reactivate_module`` only
un-cancels a ``scheduled_cancel`` row and the restart screen only lists lapsed TRIALS, so until
now there was no way back for it at all.

Reactivating charges ONE invoice on the company's card (its billing account), with two named
lines:

a) **Unpaid days** - what the module used while past due, from the failed period's start to its
   termination (``arrears.py``; absent after a plain cancellation, which owes nothing);
b) **New period** - from now to the next billing date, prorated and at the marginal price beside
   any module still running (``changes.build_change``, the figure every mid-period start uses).

A module still CANCELLING (``scheduled_cancel``, riding out the days its cancellation bought)
can owe unpaid days too: cancelled during a past-due window that then ran out, its renewal was
written off with its share. Keeping it is this same reactivation - ``renew`` would put it back
for free, so it refuses and points here (``checkout.reactivate_module``) - and its extension
goes, since the extension's days are among the unpaid ones.

The anchor never moves; from the next billing date the normal renewal applies. The quote
(``quote``) is the same arithmetic as the charge and is shown before it; confirming writes a
per-module consent row. A decline restores nothing, settles nothing and leaves the attempt's
invoice voided, so the debt is never recorded twice and the customer can try again.
"""

from __future__ import annotations

import uuid

from django.db import transaction

from billing.services import arrears, clock, money, store
from billing.services._log import logger
from billing.services.billing import Invoice, period_containing
from billing.services.constants import (
    AUDIT_REACTIVATE,
    CONSENT_SOURCE_CONFIRMED,
    OUTCOME_SUCCEEDED,
    PHASE_ACTIVE,
    PHASE_CANCELLED,
    PHASE_SCHEDULED_CANCEL,
)

KEY_KIND = "reactivate"
#: No card nominated for the company: 402 in the words the hub reads as "pick a billing account"
#: (minty-web ``moduleChanges.noCardNominated``), as ``restart-billing`` answers.
NO_CARD = "Choose a card before reactivating this subscription."


def ended_paid_codes(entity_id) -> set[str]:
    """The modules of this company that ended after being paid for: what Reactivate covers."""
    return {
        str(row.function_code).upper()
        for row in store.module_rows_for_entity(entity_id)
        if row.phase == PHASE_CANCELLED and row.first_billed_at is not None
    }


def owing_cancelling_codes(entity_id, planned=()) -> set[str]:
    """The paid modules of this company still cancelling that owe unpaid days - recorded, or
    ``planned`` on a renewal the sweep has not written off yet. Reactivate covers them; Resume
    refuses them."""
    if not _is_uuid(entity_id):
        return set()
    owing = {str(r.function_code).upper() for r in arrears.owed_rows(entity_id, None)}
    owing |= {
        s.code for plan in planned for s in plan.shares if str(s.entity_id) == str(entity_id)
    }
    return {
        str(row.function_code).upper()
        for row in store.module_rows_for_entity(entity_id)
        if row.phase == PHASE_SCHEDULED_CANCEL
        and row.first_billed_at is not None
        and str(row.function_code).upper() in owing
    }


def _is_uuid(value) -> bool:
    """Ids here are UUIDs; anything else (the engine tests' stand-ins, "e1" / "u1") owns no
    invoice and no unpaid days."""
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def planned_for(entity_id, now):
    """The write-offs the sweep has not made yet for this company's payer (a read). A payer id
    that is not a UUID owns no invoice, so there is nothing to plan."""
    payer = _payer(entity_id, None)
    if not _is_uuid(payer):
        return []
    return arrears.write_off_abandoned(now, payer_user_id=payer, apply=False)


def _wanted(entity, codes, planned=()) -> set[str]:
    from billing.services.checkout import CheckoutError

    wanted = {str(c).strip().upper() for c in (codes or []) if str(c).strip()}
    if not wanted:
        raise CheckoutError("Choose a module to reactivate.", status=422)
    allowed = ended_paid_codes(entity.id) | owing_cancelling_codes(entity.id, planned)
    not_ended = sorted(wanted - allowed)
    if not_ended:
        raise CheckoutError(
            f"Only an ended paid subscription can be reactivated ({', '.join(not_ended)}).",
            status=422,
        )
    return wanted


def _payer(entity_id, wanted) -> str | None:
    """The payer of ``wanted`` (any of the company's modules when None)."""
    for row in store.module_rows_for_entity(entity_id):
        if (wanted is None or str(row.function_code).upper() in wanted) and row.payer_user_id:
            return str(row.payer_user_id)
    return None


def _price(entity, wanted: set[str], payer_user_id, now, items):
    """``(invoice, period)``: lines a) from ``items`` and b) from ``build_change``."""
    from billing.services import changes
    from billing.services.checkout import CheckoutError, _billed_codes_in_house

    anchor, cycle_currency = store.billing_cycle_for_user(payer_user_id)
    if anchor is None:
        logger.error("reactivate: payer {} of entity {} has no billing cycle", payer_user_id, entity.id)
        raise CheckoutError("This subscription can't be reactivated yet. Please contact us.", status=409)
    period = period_containing(anchor, now)
    name = getattr(entity, "name", None) or str(entity.id)
    before = _billed_codes_in_house(entity.id)
    change = changes.build_change(entity.id, name, before, before | wanted, period, now)
    plan = store.billing_plan_for_codes(before | wanted)
    currency = (
        getattr(change, "currency", None)
        or (getattr(plan, "currency", None) or cycle_currency or "").lower()
    )
    lines = tuple(arrears.lines_for(entity.id, name, items)) + (tuple(change.lines) if change else ())
    return Invoice(currency=currency, period=period, lines=lines), period


def _view(invoice: Invoice, period, entity_id, wanted, payer_user_id) -> dict:
    from billing.services.checkout import _needs_confirmation, _preview_card_display

    currency = (invoice.currency or "").upper()

    def _line(line) -> dict:
        return {
            "kind": "unpaid_days" if line.kind == arrears.KIND_ARREARS else (
                "credit" if line.amount < 0 else "new_period"
            ),
            "product": line.product_name,
            "period_start": line.period_start.isoformat() if line.period_start else None,
            "period_end": line.period_end.isoformat() if line.period_end else None,
            "amount": int(line.amount),
            "amount_formatted": money.format_minor(int(line.amount), currency),
        }

    plan = store.billing_plan_for_codes(sorted(wanted | _continuing(entity_id)))
    return {
        "codes": sorted(wanted),
        "currency": currency,
        "lines": [_line(line) for line in invoice.lines if line.amount],
        "total": int(invoice.total),
        "total_formatted": money.format_minor(int(invoice.total), currency),
        "next_billing_date": period.end.isoformat(),
        "monthly": int(plan.amount) if plan is not None else None,
        "monthly_formatted": (
            money.format_minor(int(plan.amount), currency) if plan is not None else None
        ),
        "label": plan.display_name if plan is not None else None,
        "needs_consent": _needs_confirmation(entity_id, payer_user_id, wanted),
        "card": _preview_card_display(payer_user_id, entity_id),
    }


def _continuing(entity_id) -> set[str]:
    from billing.services.checkout import _continuing_codes

    return _continuing_codes(entity_id)


def quote(entity, user, codes) -> dict:
    """What reactivating ``codes`` charges today - line by line - and what follows. A READ: an
    abandoned renewal the sweep has not written off yet is priced as it will be, not written."""
    now = clock.now()
    planned = planned_for(entity.id, now)
    wanted = _wanted(entity, codes, planned)
    payer = _payer(entity.id, wanted) or getattr(user, "id", None)
    if payer != _payer(entity.id, None):
        planned = arrears.write_off_abandoned(now, payer_user_id=payer, apply=False)
    items = arrears.owed_rows(entity.id, wanted) + arrears.planned_shares(entity.id, wanted, planned)
    invoice, period = _price(entity, wanted, payer, now, items)
    return _view(invoice, period, entity.id, wanted, payer)


def reactivate(entity, user, codes, *, confirmed: bool = False) -> dict:
    """Charge the reactivation invoice and start ``codes`` again. Returns the quote it charged.

    Without ``confirmed`` it refuses with ``ConfirmationNeeded`` carrying the quote: the price is
    shown before anything is charged. Raises ``CheckoutError`` (402 declined or no card, 409 a
    press already in flight, 503 the processor failed) and grants nothing unless it was paid.
    """
    from billing.services import billing_gateway, changes
    from billing.services.checkout import (
        CheckoutError,
        ConfirmationNeeded,
        _reprice_pending_extensions,
        _resolve_customer_id,
        _set_module_access,
        _shown_plan,
        _void_unpaid_invoice,
    )

    wanted = _wanted(entity, codes, planned_for(entity.id, clock.now()))
    payer = _payer(entity.id, wanted)
    if not confirmed:
        raise ConfirmationNeeded(quote(entity, user, wanted))
    if payer is None:
        logger.error("reactivate: entity {} has no payer on {}", entity.id, sorted(wanted))
        raise CheckoutError("This subscription can't be reactivated yet. Please contact us.", status=409)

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
    # An abandoned renewal the sweep has not written off yet is written off now, so its unpaid
    # days are on this invoice and the old document stops reading as due.
    arrears.write_off_abandoned(now, payer_user_id=payer)
    owed = arrears.owed_rows(entity.id, wanted)
    invoice, period = _price(entity, wanted, payer, now, owed)
    charged = _view(invoice, period, entity.id, wanted, payer)

    result = None
    if invoice.total > 0:
        base = f"{KEY_KIND}-{entity.id}-{period.start:%Y%m%d}-{changes.codes_key(wanted)}"
        try:
            key, paid = changes._next_attempt(customer_id, payer, base)
            result = paid or billing_gateway.issue_invoice(
                customer_id,
                invoice,
                memo=_memo(entity, invoice),
                metadata={"change_key": key, "entity_id": str(entity.id),
                          "billing_group": str(group.id)},
                idempotency_key=key,
                payment_method=group.stripe_payment_method_id,
                billing_group_id=group.id,
                payer_user_id=payer,
            )
        except Exception as exc:
            logger.exception("reactivate: could not charge entity {} for {}", entity.id, sorted(wanted))
            if getattr(exc, "claimed", False):
                raise CheckoutError(
                    "This subscription is already being reactivated. Refresh the page in a moment.",
                    status=409,
                ) from exc
            if _void_unpaid_invoice(getattr(exc, "invoice_id", None), entity.id, "reactivate") == "paid":
                result = {"id": getattr(exc, "invoice_id", None), "status": "paid"}
            elif billing_gateway.retryable(exc):
                raise CheckoutError(
                    "We couldn't reach the payment provider. Nothing was charged - please try "
                    "again shortly.",
                    status=503,
                ) from exc
            else:
                raise CheckoutError(
                    "We couldn't take the payment to reactivate this subscription. Please check "
                    "your payment method and try again.",
                    status=402,
                ) from exc
        if not result or result.get("status") != "paid":
            logger.warning(
                "reactivate: invoice {} for entity {} is {}; not reactivating",
                (result or {}).get("id"), entity.id, (result or {}).get("status"),
            )
            if _void_unpaid_invoice((result or {}).get("id"), entity.id, "reactivate") != "paid":
                raise CheckoutError(
                    "We couldn't take the payment to reactivate this subscription. Please check "
                    "your payment method and try again.",
                    status=402,
                )

    record = (
        store.invoice_for_external_id(result.get("id")) if result and result.get("id") else None
    )
    before = {
        str(row.function_code).upper(): row.phase
        for row in store.module_rows_for_entity(entity.id)
        if str(row.function_code).upper() in wanted
    }
    with transaction.atomic():
        arrears.settle(owed, record.id if record is not None else None, now)
        for code in sorted(wanted):
            fields = {"phase": PHASE_ACTIVE, "app_access_until": None}
            if before.get(code) == PHASE_SCHEDULED_CANCEL:
                # Its extension's days are among the unpaid ones just charged.
                fields.update(extension_amount=None, extension_state=None)
            store.upsert_module_row(entity.id, code, payer, **fields)
        store.set_group_paid_through(group.id, period.end)
        plan = _shown_plan(entity.id)
        for code in sorted(wanted):
            store.record_module_consent(
                entity.id, code, payer,
                action=store.CONSENT_ACTIVATE, source=CONSENT_SOURCE_CONFIRMED,
                actor_user_id=getattr(user, "id", None), plan=plan,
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
                    f"(invoice {(result or {}).get('id') or 'none'}), next billing date "
                    f"{period.end:%Y-%m-%d}"
                ),
            )
    for code in sorted(wanted):
        _set_module_access(entity.id, code, True)
    staying = {c for c, phase in before.items() if phase == PHASE_SCHEDULED_CANCEL}
    if staying:
        # A module no longer leaving changes what the others still leaving are worth.
        _reprice_pending_extensions(entity, payer, no_longer_leaving=staying)
    return charged


def _memo(entity, invoice: Invoice) -> str:
    """The invoice memo: both halves and the total, as the confirmation showed them."""
    name = getattr(entity, "name", None) or str(entity.id)
    parts = []
    for line in invoice.lines:
        if line.kind == arrears.KIND_ARREARS:
            parts.append(
                f"Unpaid days {line.period_start:%d %b %Y} - {line.period_end:%d %b %Y}: "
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
