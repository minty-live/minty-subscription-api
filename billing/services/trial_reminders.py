"""The trial-ending reminder: which companies are reminded, at which checkpoint, and who sees it.

The owner's rule (2026-12-21, for every free trial from then on): a company whose running trial
will NOT continue after its end - not activated (a module not confirmed with its consent standing,
or no card on this company) - is reminded at three checkpoints counted in calendar days on the
company's own calendar from its trial end: D-7, D-3 and D-1. Each checkpoint is one email to the
subscriber (``checkout.notify_trials_ending``) and one pop-up on the hub's company list
(``GET /api/me/subscriptions/trial-reminder``), closed per person and checkpoint on the server
(``notice_dismissal``). As soon as the company activates it drops out of every remaining one.

One rule for both, here, so the email and the pop-up can never disagree about a company:

* **in scope** - a running trial (phase ``trial``: a cancelled trial is the customer's own
  choice and says nothing) of a company that is not archived, which will not convert
  (``needs_action``: the trial-end job's own test, ``checkout._convert_due_trials``);
* **checkpoint** - ``d7`` 4-7 days left, ``d3`` 2-3, ``d1`` 1 day or the end day itself; no
  shifting for weekends or holidays (decision 5);
* **who** - the subscriber always (they are the one who can act); otherwise accountant and up
  (``SUBSCRIPTION_VIEW``, decision 3). Nobody on Minty's own domains is reminded.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from minty_shared.staff import (  # noqa: F401 - re-exported: checkout asks ``is_staff`` here
    STAFF_DOMAINS,
    is_staff,
    is_staff_address,
    shown_person,
)

from billing.services import clock, store
from billing.services._log import logger

D7, D3, D1 = "d7", "d3", "d1"

#: How far ahead the reminder looks: the D-7 checkpoint's first day.
DAYS_AHEAD = 7

NOTICE_PREFIX = "trial_ending"


def checkpoint(days_left: int) -> str | None:
    """The checkpoint whose window ``days_left`` falls in, else None."""
    if 4 <= days_left <= 7:
        return D7
    if 2 <= days_left <= 3:
        return D3
    if 0 <= days_left <= 1:
        return D1
    return None


def end_day(rows, zone) -> date:
    """The company's trial end on its own calendar: the earliest of these running trials'."""
    from billing.services.notify import in_zone

    return in_zone(min(row.trial_end for row in rows), zone).date()


def days_left(ends: date, zone, now: datetime | None = None) -> int:
    """Calendar days from today to ``ends``, both on the company's calendar."""
    from billing.services.notify import in_zone

    return (ends - in_zone(now or clock.now(), zone).date()).days


def notice_key(entity_id, ends: date, point: str) -> str:
    """``trial_ending:{entity_id}:{YYYY-MM-DD}:{d7|d3|d1}`` - one checkpoint of one trial, so the
    next checkpoint, or a later trial, asks again."""
    return f"{NOTICE_PREFIX}:{entity_id}:{ends:%Y-%m-%d}:{point}"


def needs_action(entity_id, rows, payer=None) -> dict:
    """``{"needs_card", "needs_consent"}`` for a company's running trials: either one true means
    the trial ends instead of converting. The SAME conditions the trial-end job applies
    (``checkout._convert_due_trials``): every trial confirmed with its consent standing for the
    payer (``store.trial_confirmed``), and a card on THIS company (``checkout._trial_has_card``).
    A card alone does not count (the owner, 2026-12-21)."""
    from billing.services import checkout

    payer = payer or next((r.payer_user_id for r in rows if r.payer_user_id), None)
    if not payer:
        return {"needs_card": True, "needs_consent": True}
    return {
        "needs_card": not checkout._trial_has_card(payer, entity_id),
        "needs_consent": not all(store.trial_confirmed(r, payer) for r in rows),
    }


def _person_name(user) -> str:
    """First and last name, else the address, else the username."""
    if user is None:
        return ""
    name = " ".join(
        p for p in ((user.first_name or "").strip(), (user.last_name or "").strip()) if p
    )
    return name or (user.email or "").strip() or (user.username or "").strip()


def _subscriber_name(viewer, subscriber_id) -> str:
    """The subscriber's name. Always the real one: the entity's subscriber is never hidden from
    that entity, even when they are one of Minty's own (the owner, 2026-12-22)."""
    from minty_db.models import User

    person = store._by_pk(User, subscriber_id) if subscriber_id else None
    return shown_person(viewer, person, _person_name(person), subscriber=subscriber_id)[0]


def _running_rows(entity_ids, now) -> dict[str, list]:
    """Running trials of these companies ending within the reminder's reach, by company."""
    from minty_db.models import EntityModuleSubscription

    rows = (
        EntityModuleSubscription.objects.filter(
            entity_id__in=[str(e) for e in entity_ids],
            phase=store.PHASE_TRIAL,
            trial_end__gt=now,
            trial_end__lt=now + timedelta(days=DAYS_AHEAD + 2),
        )
        .exclude(store._archived_entity())
        .order_by("trial_end")
    )
    found: dict[str, list] = {}
    for row in rows:
        found.setdefault(str(row.entity_id), []).append(row)
    return found


def companies_for(user_id, *, include_dismissed: bool = False) -> list[dict]:
    """The pop-up's companies for this person, earliest end first, then by name:
    ``[{id, name, trial_ends_on, checkpoint, is_subscriber, subscriber_name}]``.

    Only companies they are an approved member of; only where they are the subscriber or
    accountant and up; never for Minty's own people; minus the checkpoints they closed
    (unless ``include_dismissed``, which the close itself uses to check the ids it is sent).
    """
    from minty_db.models import Entity, NoticeDismissal, User, UserEntity

    from billing.services.notify import entity_zone
    from core.policy import Permission, has_permission

    user = store._by_pk(User, user_id)
    if user is None or is_staff(user):
        return []
    member_of = list(
        UserEntity.objects.filter(user_id=str(user_id), approved=True).values_list(
            "entity_id", flat=True
        )
    )
    if not member_of:
        return []
    now = clock.now()
    running = _running_rows(member_of, now)
    if not running:
        return []
    entities = {str(e.id): e for e in Entity.objects.filter(id__in=list(running))}

    found = []
    for entity_id, rows in running.items():
        zone = entity_zone(entity_id)
        ends = end_day(rows, zone)
        point = checkpoint(days_left(ends, zone, now))
        if point is None:
            continue
        subscriber = store.subscriber_for_entity(entity_id)
        mine = subscriber is not None and str(subscriber) == str(user_id)
        if not mine and not has_permission(user, Permission.SUBSCRIPTION_VIEW, entity_id):
            continue
        payer = next((r.payer_user_id for r in rows if r.payer_user_id), None)
        blocked = needs_action(entity_id, rows, payer)
        if not (blocked["needs_card"] or blocked["needs_consent"]):
            continue  # activated: it converts on its own
        entity = entities.get(entity_id)
        found.append({
            "id": entity_id,
            "name": ((entity.name if entity else "") or "").strip(),
            "trial_ends_on": ends.isoformat(),
            "checkpoint": point,
            "is_subscriber": mine,
            "subscriber_name": "" if mine else _subscriber_name(user, subscriber),
            "_key": notice_key(entity_id, ends, point),
        })

    if found and not include_dismissed:
        closed = set(
            NoticeDismissal.objects.filter(
                user_id=str(user_id), notice_key__in=[c["_key"] for c in found]
            ).values_list("notice_key", flat=True)
        )
        found = [c for c in found if c["_key"] not in closed]
    found.sort(key=lambda c: (c["trial_ends_on"], c["name"].lower()))
    return found


def public(companies: list[dict]) -> list[dict]:
    """``companies_for``'s rows as the API answers them (without the notice key)."""
    return [{k: v for k, v in c.items() if not k.startswith("_")} for c in companies]


def dismiss(user_id, entity_ids) -> list[str]:
    """Close the current checkpoint's pop-up for these companies, for this person. Ids that are
    not in their reminder right now are ignored - the key is worked out here, never taken from
    the client. Returns the companies closed; closing one already closed changes nothing."""
    from minty_db.models import NoticeDismissal

    wanted = {str(e).strip() for e in entity_ids if str(e).strip()}
    closed = []
    for company in companies_for(user_id, include_dismissed=True):
        if company["id"] not in wanted:
            continue
        NoticeDismissal.objects.get_or_create(user_id=str(user_id), notice_key=company["_key"])
        closed.append(company["id"])
    ignored = wanted - set(closed)
    if ignored:
        logger.info(
            "trial reminder: {} closed {} companies; {} not in their reminder, ignored",
            user_id, len(closed), len(ignored),
        )
    return closed
