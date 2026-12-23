"""The trial-ending emails go out at 10:00 Hong Kong, not with the 05:00 full pass.

The user, 2026-12-22: "5:00 AM is too early for customers to receive the trial-ending emails.
Please send them at around 10:00 AM HK time instead (D-7, D-3 and D-1) ... keep the billing jobs
in that pass at their current time." ``notify-trial-ending`` leaves the full pass and runs at
``SUBSCRIPTION_TRIAL_REMINDER_HOUR`` (default 10), first in that hour's pass, before the trial-end
job - the order it always had. Every billing job keeps its hour.
"""

from __future__ import annotations

from datetime import UTC, datetime
from io import StringIO

import pytest
from django.core.management import call_command

from billing import scheduler
from billing.services import daily

NOW = datetime(2026, 12, 23, 2, 0, tzinfo=UTC)


def _record_steps(monkeypatch):
    ran: list[str] = []
    monkeypatch.setattr(
        daily, "_RUNNERS", {name: (lambda n: lambda now, **kw: ran.append(n) or {})(name) for name in daily._RUNNERS}
    )
    monkeypatch.setattr(daily, "_sweep_touched", lambda payers: ran.append(daily.SWEEP_TOUCHED) or {})
    return ran


def test_the_full_pass_keeps_every_billing_job_and_sends_no_trial_reminder(monkeypatch):
    ran = _record_steps(monkeypatch)
    daily.run_daily(NOW, issue=True, mode=daily.FULL)
    assert daily.NOTIFY_TRIAL_ENDING not in ran
    assert ran == [
        daily.NOTIFY_ONBOARDING,
        daily.CLOSE_TRIALS,
        daily.REPAIR_TRANSFERS,
        daily.COLLECT_TRANSFERS,
        daily.RUN_RENEWALS,
        daily.RETRY_DUNNING,
        daily.SWEEP_ACCESS,
    ]


def test_the_reminder_hours_pass_sends_them_first_then_its_usual_jobs(monkeypatch):
    ran = _record_steps(monkeypatch)
    daily.run_daily(NOW, issue=True, mode=daily.LIGHT, trial_reminders=True)
    assert ran == [daily.NOTIFY_TRIAL_ENDING, *daily.LIGHT_ORDER]


def test_a_reminders_only_pass_runs_nothing_else(monkeypatch):
    ran = _record_steps(monkeypatch)
    daily.run_daily(NOW, issue=True, mode=daily.REMINDERS, trial_reminders=True)
    assert ran == [daily.NOTIFY_TRIAL_ENDING]


def test_the_reminder_hour_defaults_to_ten():
    from django.conf import settings

    assert settings.SUBSCRIPTION_TRIAL_REMINDER_HOUR == 10


def _jobs(settings, *, full, reminder, light=True):
    settings.SUBSCRIPTION_SCHEDULER_ENABLED = True
    settings.SUBSCRIPTION_SCHEDULER_FULL_HOUR = full
    settings.SUBSCRIPTION_TRIAL_REMINDER_HOUR = reminder
    settings.SUBSCRIPTION_SCHEDULER_LIGHT = light
    timer = scheduler.start_scheduler()
    try:
        found = {}
        for job in timer.get_jobs():
            hours = next(str(f) for f in job.trigger.fields if f.name == "hour")
            found[job.id] = (hours, job.kwargs)
        return found
    finally:
        timer.shutdown(wait=False)


def test_the_timer_sends_the_reminders_at_ten_and_bills_at_five(settings):
    jobs = _jobs(settings, full=5, reminder=10)
    assert jobs[scheduler.FULL_JOB_ID] == ("5", {"mode": "full", "trial_reminders": False})
    assert jobs[scheduler.REMINDER_JOB_ID] == ("10", {"mode": "light", "trial_reminders": True})
    light_hours = {int(h) for h in jobs[scheduler.LIGHT_JOB_ID][0].split(",")}
    assert light_hours == set(range(24)) - {5, 10}
    assert jobs[scheduler.LIGHT_JOB_ID][1] == {"mode": "light", "trial_reminders": False}


def test_without_light_passes_the_reminder_hour_still_sends_them(settings):
    jobs = _jobs(settings, full=5, reminder=10, light=False)
    assert jobs[scheduler.REMINDER_JOB_ID] == ("10", {"mode": "reminders", "trial_reminders": True})
    assert scheduler.LIGHT_JOB_ID not in jobs


def test_a_reminder_hour_equal_to_the_full_hour_rides_the_full_pass(settings):
    jobs = _jobs(settings, full=10, reminder=10)
    assert jobs[scheduler.FULL_JOB_ID] == ("10", {"mode": "full", "trial_reminders": True})
    assert scheduler.REMINDER_JOB_ID not in jobs


@pytest.mark.parametrize(
    ("full_offset", "reminder_offset", "expected"),
    [(0, 5, ("full", False)), (5, 0, ("light", True)), (3, 7, ("light", False))],
)
def test_tick_picks_the_same_pass_as_the_timer(monkeypatch, settings, full_offset, reminder_offset, expected):
    from zoneinfo import ZoneInfo

    hour = datetime.now(ZoneInfo(settings.SUBSCRIPTION_SCHEDULER_TZ)).hour
    settings.SUBSCRIPTION_SCHEDULER_FULL_HOUR = (hour + full_offset) % 24
    settings.SUBSCRIPTION_TRIAL_REMINDER_HOUR = (hour + reminder_offset) % 24
    seen = {}

    def _run(*, mode, trial_reminders):
        seen["pass"] = (mode, trial_reminders)
        return None

    monkeypatch.setattr(scheduler, "run_pass_now", _run)
    call_command("subscriptions", "tick", stdout=StringIO())
    assert seen["pass"] == expected
