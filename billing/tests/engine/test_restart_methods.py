"""The restart panel's saved cards (``panel._restart_methods``): an expected refusal is not an error.

Production, 2026-11-26: the module page logged ERROR with a full traceback for "That company has no
subscription to bill yet." - the ordinary answer for a company nobody pays for yet - although the
page answered 200 and fetched the cards itself. That noise hides real errors.
"""

from __future__ import annotations

import logging

import pytest

from billing.services import panel, payment_methods

pytestmark = pytest.mark.django_db

EMPTY = {"has_account": False, "default_id": None, "nominated_id": None, "methods": [], "total": 0}


def test_a_company_with_no_payer_offers_no_cards_and_logs_no_error(user, entity, caplog):
    with caplog.at_level(logging.INFO, logger="billing-api"):
        assert panel._restart_methods(user.id, entity.id) == EMPTY
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING], [r.getMessage() for r in caplog.records]
    assert not [r for r in caplog.records if r.exc_info], "no traceback for an expected refusal"
    lines = [r.getMessage() for r in caplog.records if "no saved cards to offer" in r.getMessage()]
    assert lines == [f"modules: no saved cards to offer for company {entity.id} "
                     "(409 That company has no subscription to bill yet.)"]


def test_an_unexpected_failure_still_logs_an_error_with_its_traceback(user, entity, caplog, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("stripe unreachable")

    monkeypatch.setattr(payment_methods, "for_entity", broken)
    with caplog.at_level(logging.INFO, logger="billing-api"):
        assert panel._restart_methods(user.id, entity.id) == EMPTY
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1 and errors[0].exc_info is not None
