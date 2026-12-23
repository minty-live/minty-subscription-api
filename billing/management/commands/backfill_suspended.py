"""``manage.py backfill_suspended [--apply] [--payer UUID]`` - the one-off for modules terminated for
non-payment BEFORE suspended existed (the owner, 2026-12-21).

Until then a paid module whose past-due window ran out became ``cancelled``; from 2026-12-12 its
failed renewal was also voided and its unpaid days recorded in ``subscription_arrears``. Under the
new rule it is ``suspended`` and owes the failed month in full. This finds every module that is
``cancelled`` now and whose last phase change was that termination (its audit row went from
``past_due`` to ``cancelled``), and:

* moves it to ``suspended`` (an audit row ``suspend`` says it was this backfill);
* marks its owed ``subscription_arrears`` rows ``settled`` with no invoice - superseded by the
  full month (the table's CHECK allows only owed/settled, so no new state).

The written-off renewal stays void; reactivating charges its month on a fresh invoice
(``reactivation.written_off_renewal``). A DRY RUN by default: it prints each module and writes
nothing. ``--apply`` writes. Needs minty-db v0.38's patch (``'suspended'`` in the enum) first. On
Supabase (production data) only with the owner's yes.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction
from minty_db.models import EntityModuleSubscription, SubscriptionArrears, SubscriptionAuditLog

from billing.services import clock, store
from billing.services.constants import (
    AUDIT_SUSPEND,
    AUDIT_TERMINATE,
    OUTCOME_SUCCEEDED,
    PHASE_CANCELLED,
    PHASE_PAST_DUE,
    PHASE_SUSPENDED,
)


def candidates(payer_user_id=None) -> list[tuple[EntityModuleSubscription, SubscriptionAuditLog]]:
    """``(row, its termination)`` for every cancelled paid module whose last phase change was a
    past-due termination."""
    rows = EntityModuleSubscription.objects.filter(phase=PHASE_CANCELLED, first_billed_at__isnull=False)
    if payer_user_id:
        rows = rows.filter(payer_user_id=str(payer_user_id))
    found = []
    for row in rows.order_by("entity_id", "function_code"):
        last = (
            SubscriptionAuditLog.objects.filter(
                entity_id=row.entity_id, function_code=row.function_code, phase_after__isnull=False
            )
            .order_by("-created_at")
            .first()
        )
        if (
            last is not None
            and last.action == AUDIT_TERMINATE
            and last.phase_before == PHASE_PAST_DUE
            and last.phase_after == PHASE_CANCELLED
        ):
            found.append((row, last))
    return found


def suspend(row, termination, now) -> int:
    """Move one module to suspended and settle its owed unpaid-days rows. Returns how many."""
    with transaction.atomic():
        store.upsert_module_row(row.entity_id, row.function_code, row.payer_user_id, phase=PHASE_SUSPENDED)
        settled = SubscriptionArrears.objects.filter(
            entity_id=row.entity_id, function_code=row.function_code, state="owed"
        ).update(state="settled", settled_at=now)
        store.record_action(
            entity_id=row.entity_id,
            function_code=row.function_code,
            payer_user_id=row.payer_user_id,
            action=AUDIT_SUSPEND,
            outcome=OUTCOME_SUCCEEDED,
            phase_before=PHASE_CANCELLED,
            phase_after=PHASE_SUSPENDED,
            app_access_until=termination.app_access_until,
            note=(
                "backfill_suspended: terminated for non-payment before 2026-12-21; suspended, the "
                f"failed month owed in full ({settled} unpaid-days row(s) superseded)"
            ),
        )
    return settled


class Command(BaseCommand):
    help = "Move modules terminated for non-payment to suspended (the 2026-12-21 rule)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="write (default: dry run)")
        parser.add_argument("--payer", help="only this payer's modules (user id)")

    def handle(self, *args, apply: bool, payer: str | None, **options):
        found = candidates(payer)
        if not found:
            self.stdout.write("no modules terminated for non-payment")
            return
        now = clock.now()
        superseded = 0
        for row, termination in found:
            owed = SubscriptionArrears.objects.filter(
                entity_id=row.entity_id, function_code=row.function_code, state="owed"
            ).count()
            if apply:
                superseded += suspend(row, termination, now)
            self.stdout.write(
                f"entity {row.entity_id} {row.function_code:<16} payer {row.payer_user_id} "
                f"terminated {termination.created_at:%Y-%m-%d}: "
                f"{'suspended' if apply else 'would be suspended'}, {owed} unpaid-days row(s)"
            )
        self.stdout.write(
            f"{len(found)} module(s) {'suspended' if apply else 'would be suspended'}"
            + (f", {superseded} unpaid-days row(s) superseded" if apply else "")
        )
