"""``manage.py backfill_arrears [--apply] [--payer UUID]`` - the one-off for modules terminated
BEFORE unpaid days were recorded (the owner, 2026-12-12).

Until then a past-due termination left its failed renewal OPEN for good ("Due Immediately" in
the portal) and recorded nothing. This finds every such renewal - failed, its window run out, no
company on it still past due - and runs the same write-off the access sweep now runs at
termination (``arrears.write_off_abandoned``): each company's unpaid days per module recorded as
owed, the invoice voided at the processor and locally.

A DRY RUN by default: it prints each invoice, company, module and amount and writes nothing.
``--apply`` writes and voids. On Supabase (production data) only with the owner's yes.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from billing.services import arrears, clock, money


class Command(BaseCommand):
    help = "Record the unpaid days of renewals abandoned before arrears existed, and void them."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="write and void (default: dry run)")
        parser.add_argument("--payer", help="only this payer's invoices (user id)")

    def handle(self, *args, apply: bool, payer: str | None, **options):
        plans = arrears.write_off_abandoned(clock.now(), payer_user_id=payer, apply=apply)
        if not plans:
            self.stdout.write("no abandoned renewals")
            return
        for plan in plans:
            self.stdout.write(
                f"invoice {plan.invoice_id} ({plan.external_id or 'never sent'}) payer "
                f"{plan.payer_user_id} {plan.period.start:%Y-%m-%d} - {plan.period.end:%Y-%m-%d}: "
                f"{plan.outcome if apply else 'would void'}"
            )
            for share in plan.shares:
                self.stdout.write(
                    f"    entity {share.entity_id} {share.code:<16} "
                    f"{share.period_start:%Y-%m-%d} - {share.ended_at:%Y-%m-%d}  "
                    f"{plan.currency} {money.format_minor(share.amount, plan.currency)}"
                )
        total = sum(s.amount for p in plans for s in p.shares)
        self.stdout.write(
            f"{len(plans)} invoice(s), {sum(len(p.shares) for p in plans)} row(s), "
            f"{money.format_minor(total, plans[0].currency)} {'recorded' if apply else 'would be recorded'}"
        )
