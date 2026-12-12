"""The replay catalogue held to the design it reproduces — no database, no Stripe.

``manage.py replay_scenarios``'s catalogue is Figma 05·A: one company per module-status
combination the Subscription Summary draws, and a written reason for each frame it cannot
live. The command checks its own scripts at import (``_check_scripts``); these tests pin
that it does, and that every way a script can be wrong is REFUSED. Until 2026-09-28 a
mistyped event kind was skipped without a word and the scenario quietly rendered as
something else — nothing tested the harness at all.
"""

from __future__ import annotations

import pytest

from billing.management.commands import replay_scenarios as rs


def _without(frame: str) -> list:
    return [entry for entry in rs.CATALOGUE if not entry[0].startswith(f"{frame} ")]


def test_every_05a_frame_is_either_lived_or_explained():
    lived = [name.split(" ", 1)[0] for name, _script in rs.CATALOGUE]
    assert len(rs.FRAMES_05A) == 48
    assert len(lived) == len(set(lived)) == 38
    assert set(lived).isdisjoint(rs.UNREACHABLE_05A)
    assert set(lived) | set(rs.UNREACHABLE_05A) == set(rs.FRAMES_05A)


def test_the_real_catalogue_and_runs_pass_their_own_checks():
    rs._check_scripts()


@pytest.mark.parametrize(
    ("event", "refusal"),
    [
        (("trail", rs.PC, rs.RUNNING), "unknown event kind"),
        (("trial", "BILL", rs.RUNNING), "takes"),
        (("consent", rs.PC, rs.CONSENTED), "takes"),
        (("nominate", "a-card", rs.FAILING), "card spec"),
        (("buy", rs.PR, 3), "count back from 0"),
        (("rename", "  ", rs.FAILING), "1-255 characters"),
        (("rename", "x" * 256, rs.FAILING), "1-255 characters"),
    ],
)
def test_a_bad_event_is_refused(event, refusal):
    with pytest.raises(SystemExit, match=refusal):
        rs._check_script("t", [("M14 Lantern Bay Limited", [event])])


def test_a_frame_seeded_twice_is_refused():
    with pytest.raises(SystemExit, match="seeded twice"):
        rs._check_catalogue([*rs.CATALOGUE, rs.CATALOGUE[0]], rs.UNREACHABLE_05A)


def test_a_frame_dropped_without_a_reason_is_refused():
    with pytest.raises(SystemExit, match=r"neither \['M44'\]"):
        rs._check_catalogue(_without("M44"), rs.UNREACHABLE_05A)


def test_a_frame_both_lived_and_unreachable_is_refused():
    with pytest.raises(SystemExit, match=r"seeded AND unreachable \['M44'\]"):
        rs._check_catalogue(rs.CATALOGUE, {**rs.UNREACHABLE_05A, "M44": "no"})


def test_a_name_without_its_frame_code_is_refused():
    with pytest.raises(SystemExit, match="frame code"):
        rs._check_catalogue([("Scenario 8 - Both Active", [])], {})


def test_a_charge_before_the_anchor_is_refused():
    early = ("M14 Lantern Bay Limited", [("buy", rs.PR, rs.ANCHOR_BUY - 1)])
    with pytest.raises(SystemExit, match="before ANCHOR_BUY"):
        rs._check_catalogue([*_without("M14"), early], rs.UNREACHABLE_05A)


def test_a_card_change_before_any_purchase_is_refused():
    # Nothing carries onto the declining card, so it is never charged and never declines:
    # the company would render ACTIVE instead of SUSPENDED.
    bare = ("M61 Kingsmead Limited", [("nominate", rs.FAILING_CARD, rs.FAILING)])
    with pytest.raises(SystemExit, match="before buying"):
        rs._check_catalogue([*_without("M61"), bare], rs.UNREACHABLE_05A)


def test_both_billing_accounts_are_named_for_what_happens_to_them():
    # Unnamed, an account reads as its payer. One account per payer: the working half names
    # its account Success, the failing half Failed.
    def renames(half):
        return {
            name.split(" ", 1)[0]: code
            for name, script in half
            for kind, code, _when in script
            if kind == "rename"
        }

    assert renames(rs.CATALOGUE_WORKING) == {"M44": rs.WORKING_ACCOUNT}
    assert renames(rs.CATALOGUE_FAILING) == {"M66": rs.FAILING_ACCOUNT}
    assert (rs.WORKING_ACCOUNT, rs.FAILING_ACCOUNT) == ("Success", "Failed")


def test_the_catalogue_is_split_across_two_payers_by_the_declining_card():
    # One billing account per payer (the owner, 2026-12-12): a company moved onto the declining
    # card takes the payer's only account with it, so the Suspended frames are seeded for a
    # payer of their own (the user, 2026-12-12) and the Active ones stay Active.
    working = {name.split(" ", 1)[0] for name, _s in rs.CATALOGUE_WORKING}
    failing = {name.split(" ", 1)[0] for name, _s in rs.CATALOGUE_FAILING}
    assert failing == {"M16", "M36", "M56", "M61", "M63", "M65", "M66", "N26a", "N62b"}
    assert working.isdisjoint(failing)
    assert working | failing == {name.split(" ", 1)[0] for name, _s in rs.CATALOGUE}
    assert len(rs.CATALOGUE_WORKING) + len(rs.CATALOGUE_FAILING) == len(rs.CATALOGUE) == 38
    assert not any(rs._declines(code) for _n, s in rs.CATALOGUE_WORKING for k, code, _w in s
                   if k in ("recard", "nominate"))
    assert rs.SCRIPTS["catalogue"]["scenarios"] is rs.CATALOGUE_WORKING
    assert rs.SCRIPTS["catalogue-failed"]["scenarios"] is rs.CATALOGUE_FAILING


@pytest.mark.parametrize("half", ["CATALOGUE_WORKING", "CATALOGUE_FAILING"])
def test_each_half_of_the_catalogue_has_its_own_anchor(half):
    # Alone, a payer renews a month after ITS first charge: a half with no buy at ANCHOR_BUY
    # renews after the run, so its declining card is never charged and nothing is suspended.
    script = [event for _name, events in getattr(rs, half) for event in events]
    assert ("buy", rs.PC, rs.ANCHOR_BUY) in script or ("buy", rs.PR, rs.ANCHOR_BUY) in script


def test_a_failing_half_without_its_anchor_is_refused(monkeypatch):
    late = [(name, [(k, c, rs.BOUGHT if k == "buy" else w) for k, c, w in script])
            for name, script in rs.CATALOGUE_FAILING]
    monkeypatch.setattr(rs, "CATALOGUE_FAILING", late)
    with pytest.raises(SystemExit, match="catalogue-failed: no buy at ANCHOR_BUY"):
        rs._check_scripts()


def test_a_rename_before_the_company_moves_is_refused():
    # Renamed at its buy, M66 would name the WORKING account "Failed" and then leave it.
    early = ("M66 Halcyon Labs Limited", [
        ("buy", rs.PC, rs.BOUGHT), ("buy", rs.PR, rs.BOUGHT),
        ("rename", rs.FAILING_ACCOUNT, rs.BOUGHT),
        ("nominate", rs.FAILING_CARD, rs.FAILING),
    ])
    with pytest.raises(SystemExit, match="before its last move"):
        rs._check_catalogue([*_without("M66"), early], rs.UNREACHABLE_05A)


def test_offsets_that_put_the_renewal_before_the_card_change_are_refused(monkeypatch):
    # R lands 28-31 days after ANCHOR_BUY; a card change on or after it misses the decline.
    monkeypatch.setattr(rs, "FAILING", rs.ANCHOR_BUY + 28)
    with pytest.raises(SystemExit, match="R falls after FAILING"):
        rs._check_catalogue(rs.CATALOGUE, rs.UNREACHABLE_05A)


def test_a_consent_before_the_lapsed_trials_end_is_refused(monkeypatch):
    # Consent is per entity: given before -20 it would CONVERT the lapsed sibling.
    monkeypatch.setattr(rs, "AFTER_LAPSE", rs.LAPSED + 29)
    with pytest.raises(SystemExit, match="nothing consents before"):
        rs._check_catalogue(rs.CATALOGUE, rs.UNREACHABLE_05A)


def test_a_declining_account_default_is_refused():
    # The payer's DEFAULT card charges nobody since the per-entity cards: scripted this way
    # the lifecycle's and L1's failures silently never happened.
    with pytest.raises(SystemExit, match="declines nothing"):
        rs._check_script("t", [("L1 Doomed Co", [("card", rs.CARD_FAIL, -1)])])


@pytest.mark.parametrize(
    "shape",
    ["LIFECYCLE", "LIFECYCLE_SPLIT", "L1_GIVES_UP", "L2_REFRESHED", "CATALOGUE_FAILING"],
)
def test_every_shape_meant_to_fail_puts_a_declining_card_under_a_group(shape):
    script = [event for _name, events in getattr(rs, shape) for event in events]
    assert any(
        kind in ("recard", "nominate") and rs._declines(code) for kind, code, _when in script
    ), f"{shape} no longer puts a declining card under any company"


@pytest.mark.parametrize(
    ("spec", "declines"),
    [(rs.CARD_FAIL, True), (rs.FAILING_CARD, True), (rs.CARD_GOOD, False), (rs.CARD_B, False)],
)
def test_a_tagged_failing_card_is_still_a_failing_card(spec, declines):
    assert rs._declines(spec) is declines


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("L2_FIXED", 30 + 9),     # fixed before Stripe gave up: nothing to re-issue
        ("L2_FIXED", 30 + 14),    # fixed after the last retry: dunning gave up first
        ("L2_FAILS", 30),         # failed on the renewal day, not before it
    ],
)
def test_L2_is_a_card_fixed_after_stripe_gave_up_and_before_dunning_did(monkeypatch, name, value):
    """The whole point of L2 lives in its days: the renewal plus nine retries are the ten
    declines Stripe allows, so the fix has to land after day 40 and by day 43."""
    monkeypatch.setattr(rs, name, value)
    with pytest.raises(SystemExit, match="L2 offsets are broken"):
        rs._check_scripts()


def test_the_suspended_shape_is_m66_anchored_on_its_own_buys():
    # M66 alone renews a month after ITS buys. Catalogue M66 buys at BOUGHT and leans on
    # M44's anchor; alone that renewal is ~10 days AFTER the run, so nothing declines and
    # the company comes out ACTIVE. Buying at ANCHOR_BUY puts the renewal inside the run,
    # after FAILING moved it onto the declining card.
    shape = rs.SCRIPTS["suspended"]
    assert shape["tag"] == ""
    (name, script), _cancelled = shape["scenarios"]
    assert name.startswith("M66 ")
    buys = [when for kind, _code, when in script if kind == "buy"]
    assert len(buys) == 2 and set(buys) == {rs.ANCHOR_BUY}
    assert ("nominate", rs.FAILING_CARD, rs.FAILING) in script
    assert rs.ANCHOR_BUY < rs.FAILING


def test_the_suspended_shape_has_a_company_cancelled_while_suspended():
    # The user, 2026-12-12: a company whose payment failed and whose subscriber then chose to
    # unsubscribe. Same buys and the same failing card as M66, so the renewal R declines both;
    # then both modules are cancelled AFTER R, so the row reads "Cancellation in progress"
    # with the declined amount still owed.
    (_m66, _), (name, script) = rs.SCRIPTS["suspended"]["scenarios"]
    assert name.startswith("S55 ")
    assert [(k, c, w) for k, c, w in script if k == "buy"] == [
        ("buy", rs.PC, rs.ANCHOR_BUY), ("buy", rs.PR, rs.ANCHOR_BUY),
    ]
    assert ("nominate", rs.FAILING_CARD, rs.FAILING) in script
    assert [(k, c, w) for k, c, w in script if k == "cancel"] == [
        ("cancel", rs.PC, rs.CANCELLED_SUSPENDED), ("cancel", rs.PR, rs.CANCELLED_SUSPENDED),
    ]
    longest_month = 31
    assert rs.ANCHOR_BUY + longest_month < rs.CANCELLED_SUSPENDED <= 0, "cancelled after R"


def test_the_daily_jobs_see_this_runs_trials_that_have_no_payer(monkeypatch):
    # A trial has no payer until billing is confirmed (2026-10-08), so scoping close-trials
    # by payer hid every unconfirmed trial: none ever expired, and a stale one CONVERTED the
    # day its company confirmed billing (N23a, 2026-12-11). Scoped by company instead.
    from types import SimpleNamespace

    from billing.services import store

    ours, theirs = "e-ours", "e-theirs"
    rows = [
        SimpleNamespace(entity_id=ours, payer_user_id=None),
        SimpleNamespace(entity_id=ours, payer_user_id="payer"),
        SimpleNamespace(entity_id=theirs, payer_user_id=None),
        SimpleNamespace(entity_id=theirs, payer_user_id="someone"),
    ]
    monkeypatch.setattr(store, "due_trials", lambda *a, **k: rows)
    monkeypatch.setattr(store, "trials_ending_between", lambda *a, **k: rows)
    groups = [SimpleNamespace(payer_user_id="payer"), SimpleNamespace(payer_user_id="someone")]
    monkeypatch.setattr(store, "groups_in_dunning", lambda *a, **k: groups)

    with rs._scoped_to_payer("payer", {ours}):
        assert [r.entity_id for r in store.due_trials(None)] == [ours, ours]
        assert [r.entity_id for r in store.trials_ending_between(None, None)] == [ours, ours]
        assert store.groups_in_dunning() == [groups[0]]
    assert store.due_trials(None) == rows


def test_each_company_is_named_for_the_state_it_seeds():
    # Named "<frame> PC <state> · PR <state>" (the user, 2026-12-11), from the frame code, so a
    # tester reads the state off the entity list; the frame code still leads, for Figma 05·A.
    names = {name.split(" ", 1)[0]: name for name, _script in rs.CATALOGUE}
    assert names["M11"] == "M11 PC Not started · PR Not started"
    assert names["M44"] == "M44 PC Active · PR Active"
    assert names["M16"] == "M16 PC Not started · PR Suspended"
    assert names["M35"] == "M35 PC Trial expired · PR Cancelling"
    assert names["N23a"] == "N23a PC Trial confirmed · PR Trial expired"
    assert names["N62b"] == "N62b PC Suspended · PR Trial confirmed"
    assert [name for name, _s in rs.SUSPENDED] == [
        "M66 PC Suspended · PR Suspended", "S55 PC + PR Suspended, then cancelled",
    ]
    assert all(len(name) <= 60 for name in names.values())
