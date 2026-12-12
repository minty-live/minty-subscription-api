"""What a terminated paid module still owes: the days it used while past due (the owner, 2026-12-12).

A failed renewal keeps the module open for the past-due window (``billing_policy
.past_due_window_days``), and when the window runs out the access sweep terminates it
(``checkout.terminate_lapsed_module``). Until now the failed invoice was then left OPEN for good:
dunning had given up, nothing ever collected it, and the portal kept showing it as "Due
Immediately" - for a whole month the customer never got.

The rule now: charge only what was used, then start again.

* **At termination** the abandoned renewal is VOIDED (no longer due, no Retry), and each
  company's share of it - per module - is recorded in ``subscription_arrears`` as ``owed``: from
  the start of the failed period to the moment that module's access ended (its ``terminate``
  audit row; never past the window, never past now), priced like every proration (the
  company's line on that invoice x elapsed seconds / period seconds, rounded half away from zero,
  ``billing._round_money``). A bundle line is split by the marginal rule
  (``checkout._leaving_marginal``: sorted order, the first module its single price, each later
  one the step it adds), the last module taking the remainder, so restarting both charges exactly
  the line's own rounded figure.
* **At reactivation** (``reactivation.py``) the owed rows of the modules restarted are line a) of
  the one restart invoice, and are ``settled`` with it once it is paid.
* **Never deleted**: a company that never comes back keeps its owed rows - what it owes, per
  company and module, for a later decision about chasing it.

``write_off_abandoned`` is the one writer. The access sweep calls it after terminating (so a
failed void is tried again on the next sweep), the reactivation calls it before pricing (so an
invoice the sweep has not written off yet is never missed), and the one-off backfill script calls
it with ``apply=False`` for its dry run. It is idempotent: one row per failed invoice, company and
module (``uq_sa_invoice_entity_code``), and a voided invoice is no longer a candidate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from django.db import transaction
from django.db.models import Q
from minty_db.models import SubscriptionArrears, SubscriptionAuditLog, SubscriptionInvoice

from billing.services import store
from billing.services._log import logger
from billing.services.billing import Line, Period, _round_money
from billing.services.constants import (
    AUDIT_ARREARS_RECORDED,
    AUDIT_TERMINATE,
    OUTCOME_SUCCEEDED,
    PHASE_CANCELLED,
    PHASE_PAST_DUE,
    PHASE_SCHEDULED_CANCEL,
)

STATE_OWED = "owed"
STATE_SETTLED = "settled"

#: The invoice line kind of unpaid days on a reactivation invoice.
KIND_ARREARS = "arrears"

#: What a failed renewal reads as locally (``portal.FAILED_INVOICE_STATUSES``).
FAILED_STATUSES = ("open", "uncollectible")
RENEWAL_KEY_PREFIX = "renewal-"
_ENDING = (PHASE_CANCELLED, PHASE_SCHEDULED_CANCEL)


@dataclass
class Share:
    """One company's unpaid days for one module, as written to ``subscription_arrears``."""

    entity_id: str
    code: str
    amount: int
    unit_amount: int
    period_start: datetime
    period_end: datetime
    ended_at: datetime


@dataclass
class WriteOff:
    """One abandoned renewal: what it owes per company and module, and what became of it."""

    invoice_id: str
    external_id: str | None
    payer_user_id: str
    billing_group_id: str | None
    currency: str
    period: Period
    shares: list[Share] = field(default_factory=list)
    outcome: str = "planned"   # planned | voided | paid | void_failed


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def used_share(amount: int, period: Period, ended_at: datetime) -> int:
    """``amount`` x (``ended_at`` - period start) / period length, in whole minor units.

    The same fraction ``billing.prorate`` takes from the END of a period, taken from its start:
    elapsed seconds over the period's seconds, rounded half away from zero.
    """
    if period.seconds <= 0:
        return 0
    end = min(max(ended_at, period.start), period.end)
    used = int((end - period.start).total_seconds())
    return _round_money(amount * used / period.seconds)


def ended_at_for(period: Period, window_days: int) -> datetime:
    """When a past-due module on this failed period lost access: the period's start (the card's
    ``paid_through``) plus the window - the instant ``access.access_end`` and
    ``dunning.suspension_at`` use - never past the period's end."""
    return min(period.start + timedelta(days=int(window_days)), period.end)


def _access_ended(entity_id: str, code: str, row, period: Period) -> datetime | None:
    """When this module's access actually ended (or ends), as recorded - None when nothing says.

    A terminated module: its last ``terminate`` audit row since the failed period began - the
    access end it carries, else the moment the sweep terminated it (an upper bound: access had
    run out by then). A module still cancelling: its own ``app_access_until``.
    """
    phase = getattr(row, "phase", None)
    if phase == PHASE_SCHEDULED_CANCEL:
        until = getattr(row, "app_access_until", None)
        return _aware(until) if until else None
    entry = (
        SubscriptionAuditLog.objects.filter(
            entity_id=str(entity_id),
            function_code=code,
            action=AUDIT_TERMINATE,
        )
        # This period's termination: one whose access end, or failing that whose own time,
        # falls in it.
        .filter(
            Q(app_access_until__gte=period.start)
            | Q(app_access_until__isnull=True, created_at__gte=period.start)
        )
        .order_by("-created_at")
        .first()
    )
    if entry is None:
        return None
    return _aware(entry.app_access_until or entry.created_at)


def _used_until(*bounds: datetime | None, start: datetime) -> datetime:
    """The earliest of ``bounds`` that is set, never before ``start``."""
    return max(min(b for b in bounds if b is not None), start)


def _plan_name(product_name: str | None) -> str:
    """``"Petty Cash (access after cancellation)"`` -> ``"Petty Cash"``."""
    return re.sub(r"\s*\([^)]*\)\s*$", "", product_name or "").strip()


def _is_extension(line) -> bool:
    """A cancel-extension line (``renewals._pending_extension_lines``): access bought past a
    cancellation, named by its parenthetical (``portal._is_extension``)."""
    return "(access" in (getattr(line, "product_name", "") or "").lower()


def _codes_by_plan_name() -> dict[str, tuple[str, ...]]:
    """``{"Super Minty": ("PAYMENT_REQUEST", "PETTY_CASH"), "Petty Cash": ("PETTY_CASH",)}``."""
    out: dict[str, tuple[str, ...]] = {}
    for plan in store.active_billing_plans():
        codes = tuple(sorted(c for c in str(plan.code).upper().split("+") if c))
        out.setdefault((plan.display_name or "").strip(), codes)
    return out


def marginal_units(codes) -> dict[str, int]:
    """Each module's share of the plan for ``codes``, per period: sorted order, the first its own
    price, each later one what it adds to those before it (``checkout._leaving_marginal``). The
    shares sum to the plan. A step the catalogue cannot price is 0 (logged)."""
    out: dict[str, int] = {}
    prefix: list[str] = []
    for code in sorted(codes):
        plan_with = store.billing_plan_for_codes(prefix + [code])
        plan_before = store.billing_plan_for_codes(prefix) if prefix else None
        if plan_with is None or (prefix and plan_before is None):
            logger.error(
                "arrears: no plan prices the step {} -> {}; its share is 0",
                ",".join(prefix) or "(nothing)", ",".join(prefix + [code]),
            )
            out[code] = 0
        else:
            out[code] = max(0, int(plan_with.amount) - (int(plan_before.amount) if plan_before else 0))
        prefix.append(code)
    return out


def split(total: int, units: dict[str, int]) -> dict[str, int]:
    """``total`` shared out in proportion to ``units`` (sorted order), the last code taking the
    remainder so the parts always add up to ``total``."""
    codes = sorted(units)
    whole = sum(units.values())
    parts: dict[str, int] = {}
    for code in codes[:-1]:
        parts[code] = _round_money(total * units[code] / whole) if whole else 0
    if codes:
        parts[codes[-1]] = total - sum(parts.values())
    return parts


def _abandoned_renewals(payer_user_id=None, now: datetime | None = None, window_days: int = 0):
    """Failed renewals whose past-due window has run out: still open or uncollectible locally,
    and ``now`` past their period start + window."""
    rows = SubscriptionInvoice.objects.filter(
        status__in=FAILED_STATUSES, idempotency_key__startswith=RENEWAL_KEY_PREFIX
    )
    if payer_user_id:
        rows = rows.filter(payer_user_id=str(payer_user_id))
    for invoice in rows.order_by("created_at", "id"):
        period = Period(_aware(invoice.period_start), _aware(invoice.period_end))
        if now is not None and now < ended_at_for(period, window_days):
            continue
        yield invoice, period


def _plan_write_off(
    invoice, period: Period, window_days: int, now: datetime
) -> WriteOff | None:
    """What one abandoned renewal owes, per company and module - or None while any company on it
    is still past due (the sweep has not terminated it yet; the next pass will)."""
    lines = [ln for ln in store.invoice_lines(invoice.id) if int(ln.amount or 0) > 0]
    entity_ids = {str(ln.entity_id) for ln in lines}
    rows = store.module_rows_for_entities(entity_ids)
    if any(r.phase == PHASE_PAST_DUE for r in rows):
        return None
    by_entity: dict[str, dict[str, object]] = {}
    for row in rows:
        by_entity.setdefault(str(row.entity_id), {})[str(row.function_code).upper()] = row

    plan = WriteOff(
        invoice_id=str(invoice.id),
        external_id=invoice.external_id or None,
        payer_user_id=str(invoice.payer_user_id),
        billing_group_id=str(invoice.billing_group_id) if invoice.billing_group_id else None,
        currency=(invoice.currency or "").upper(),
        period=period,
    )
    names = _codes_by_plan_name()
    # Days are owed only up to when access really ended - never past the window, and never
    # past ``now``: days not yet lived are not a debt (2026-12-12; a write-off once charged
    # terminated modules to the end of a window longer than the one they had, and cancelling
    # modules their whole extension up front).
    window_end = ended_at_for(period, window_days)
    for line in lines:
        entity_id = str(line.entity_id)
        codes = names.get(_plan_name(line.product_name))
        if not codes:
            logger.error(
                "arrears: invoice {} line for entity {} names no plan ({!r}); its unpaid days are "
                "NOT recorded", invoice.id, entity_id, line.product_name,
            )
            continue
        # Terminated, or cancelled by the customer during the window and riding out its last
        # days: either way this invoice will never be paid, so its share is owed now (a
        # cancelling module's extension line below is days it used or is using).
        ended = [
            c for c in codes
            if getattr(by_entity.get(entity_id, {}).get(c), "phase", None) in _ENDING
        ]
        if _is_extension(line):
            # Access a cancellation bought: owed for the part of it used so far, by the module
            # it was for.
            start = _aware(line.period_start) if line.period_start else period.start
            end = _aware(line.period_end) if line.period_end else period.end
            span = Period(start, end)
            for code in ended:
                row = by_entity[entity_id][code]
                used_to = _used_until(
                    end, _access_ended(entity_id, code, row, period), now, start=start
                )
                plan.shares.append(Share(entity_id, code,
                                         used_share(int(line.amount), span, used_to),
                                         int(line.unit_amount or 0), start, end, used_to))
            continue
        if not ended:
            # The company was not terminated with this card (moved, or still running): its line
            # is not a debt of a terminated module.
            logger.warning(
                "arrears: invoice {} line for entity {} has no terminated module; not recorded",
                invoice.id, entity_id,
            )
            continue
        units = marginal_units(codes)
        ends = {
            code: _used_until(
                window_end,
                _access_ended(entity_id, code, by_entity[entity_id][code], period),
                now,
                start=period.start,
            )
            for code in ended
        }
        if len(set(ends.values())) == 1:
            # One end for every module: the line's own rounded figure, split - so restarting
            # them all charges exactly it.
            ended_at = next(iter(ends.values()))
            parts = split(used_share(int(line.amount), period, ended_at), units)
        else:
            whole = split(int(line.amount), units)
            parts = {code: used_share(whole[code], period, ends[code]) for code in ended}
        for code in ended:
            plan.shares.append(Share(entity_id, code, parts[code], units[code],
                                     period.start, period.end, ends[code]))
    plan.shares = _merged(plan.shares, period)
    return plan


def _merged(shares: list[Share], period: Period) -> list[Share]:
    """One share per company and module (the table's key): a module with both a share of its
    company's line and an extension line owes their sum, over the span of both."""
    out: dict[tuple[str, str], Share] = {}
    for share in shares:
        key = (share.entity_id, share.code)
        held = out.get(key)
        if held is None:
            out[key] = share
            continue
        out[key] = Share(
            share.entity_id, share.code, held.amount + share.amount,
            max(held.unit_amount, share.unit_amount),
            min(held.period_start, share.period_start), period.end,
            min(max(held.ended_at, share.ended_at), period.end),
        )
    return list(out.values())


def _record(plan: WriteOff) -> int:
    """Write ``plan``'s shares (owed), skipping any already on record. Returns how many were new."""
    written = 0
    with transaction.atomic():
        for share in plan.shares:
            _row, created = SubscriptionArrears.objects.get_or_create(
                source_invoice_id=plan.invoice_id,
                entity_id=share.entity_id,
                function_code=share.code,
                defaults={
                    "payer_user_id": plan.payer_user_id,
                    "billing_group_id": plan.billing_group_id,
                    "period_start": share.period_start,
                    "period_end": share.period_end,
                    "ended_at": share.ended_at,
                    "amount": share.amount,
                    "unit_amount": share.unit_amount,
                    "currency": plan.currency,
                    "state": STATE_OWED,
                },
            )
            if created:
                written += 1
                store.record_action(
                    entity_id=share.entity_id,
                    function_code=share.code,
                    payer_user_id=plan.payer_user_id,
                    action=AUDIT_ARREARS_RECORDED,
                    outcome=OUTCOME_SUCCEEDED,
                    phase_before=PHASE_CANCELLED,
                    phase_after=PHASE_CANCELLED,
                    app_access_until=share.ended_at,
                    note=(
                        f"unpaid days {share.period_start:%Y-%m-%d} to {share.ended_at:%Y-%m-%d} "
                        f"owed: {share.amount} {plan.currency} minor units (invoice "
                        f"{plan.invoice_id} voided)"
                    ),
                )
    return written


def _void(plan: WriteOff) -> str:
    """Withdraw the abandoned invoice: void it at the processor and locally (``void_invoice``), or
    only locally when it never reached the processor. ``"paid"`` when it turns out paid."""
    from billing.services import billing_gateway

    if plan.external_id:
        return "paid" if billing_gateway.void_invoice(plan.external_id) == "paid" else "voided"
    store.settle_invoice(plan.invoice_id, status="void")
    return "voided"


def write_off_abandoned(now: datetime, *, payer_user_id=None, apply: bool = True) -> list[WriteOff]:
    """Record the unpaid days of every abandoned renewal and void it. See the module docstring.

    ``apply=False`` plans only (the backfill's dry run, and the reactivation quote, which is a
    read). Each invoice is handled on its own: one that cannot be voided is logged loudly and
    left for the next pass, the others go on.
    """
    from billing.services import policy

    window = policy.current().past_due_window_days
    out: list[WriteOff] = []
    for invoice, period in list(_abandoned_renewals(payer_user_id, now, window)):
        plan = _plan_write_off(invoice, period, window, now)
        if plan is None:
            continue
        out.append(plan)
        if not apply:
            continue
        try:
            plan.outcome = _void(plan)
        except Exception:
            plan.outcome = "void_failed"
            logger.exception(
                "arrears: could not void abandoned renewal {} ({}); it still shows as due - the "
                "next sweep tries again", plan.invoice_id, plan.external_id,
            )
            continue
        if plan.outcome == "paid":
            logger.warning(
                "arrears: abandoned renewal {} turned out PAID; no unpaid days recorded",
                plan.invoice_id,
            )
            continue
        written = _record(plan)
        logger.info(
            "arrears: voided abandoned renewal {} and recorded {} unpaid-days row(s)",
            plan.invoice_id, written,
        )
    return out


# --- reading and settling, for the reactivation -------------------------------------------------


def owed_rows(entity_id, codes) -> list[SubscriptionArrears]:
    """The owed unpaid-days rows of these modules of one company (every module when ``codes``
    is None), oldest first."""
    rows = SubscriptionArrears.objects.filter(entity_id=str(entity_id), state=STATE_OWED)
    if codes is not None:
        rows = rows.filter(function_code__in=[str(c).upper() for c in codes])
    return list(rows.order_by("period_start", "function_code"))


def planned_shares(entity_id, codes, plans: list[WriteOff]) -> list[Share]:
    """The shares of these modules in planned (not yet written) write-offs - so a quote made
    before the sweep has written an invoice off still shows its unpaid days."""
    wanted = {str(c).upper() for c in codes}
    return [
        share
        for plan in plans
        for share in plan.shares
        if share.entity_id == str(entity_id) and share.code in wanted
        and not SubscriptionArrears.objects.filter(
            source_invoice_id=plan.invoice_id, entity_id=share.entity_id, function_code=share.code
        ).exists()
    ]


def lines_for(entity_id, entity_name: str, items) -> list[Line]:
    """Line a): one invoice line per failed period, its modules together - "Unpaid days" from the
    period's start to the termination, named by the plan of those modules. ``items`` are owed rows
    or planned shares (anything with ``function_code``/``code``, ``amount``, ``unit_amount``,
    ``period_start``, ``ended_at``)."""
    groups: dict[tuple, list] = {}
    for item in items:
        key = (_aware(item.period_start), _aware(item.ended_at))
        groups.setdefault(key, []).append(item)
    lines = []
    for (start, ended), members in sorted(groups.items()):
        codes = sorted({str(getattr(m, "function_code", None) or m.code).upper() for m in members})
        plan = store.billing_plan_for_codes(codes)
        product = plan.display_name if plan is not None else ", ".join(codes)
        lines.append(Line(
            str(entity_id), entity_name, product,
            sum(int(m.amount) for m in members),
            kind=KIND_ARREARS,
            period_start=start, period_end=ended,
            unit_amount=sum(int(m.unit_amount) for m in members),
        ))
    return lines


def settle(rows, invoice_record_id, now: datetime) -> None:
    """Mark ``rows`` paid by the reactivation invoice ``invoice_record_id``."""
    ids = [r.id for r in rows]
    if not ids:
        return
    SubscriptionArrears.objects.filter(id__in=ids, state=STATE_OWED).update(
        state=STATE_SETTLED, settled_invoice_id=invoice_record_id, settled_at=now,
    )


def owed_minor(entity_id, code) -> int:
    """What one module of one company owes in unpaid days, in minor units (0 = nothing)."""
    return sum(int(r.amount) for r in owed_rows(entity_id, [code]))
