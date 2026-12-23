"""Repo-root pytest hooks: minty-db's two plugins.

``minty_db.testing.pg``: with MINTY_TEST_PG_URI set, the test database is built from minty-db's
packaged ``01_schema_rebased.sql``, so the models run against the real schema; unset, the SQLite
path in ``config/settings_test.py`` applies.

``minty_db.testing.uuid_guard``: ids are ``uuid.UUID`` while paths, token claims and JSON carry
text; under test, this service's code comparing a UUID with uuid text raises instead of quietly
not matching.
"""

# minty_shared.testing.sessions (Phase 9): no test reaches accounts-api's session touch; every
# sign-in lives unless a test ends it (``hub_sessions.end(sid)``).
pytest_plugins = ["minty_db.testing.pg", "minty_db.testing.uuid_guard", "minty_shared.testing.sessions"]


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _live_entities_have_a_business_type():
    """minty-db v0.37: ``ck_entities_business_type_live`` - a company past onboarding must have a
    business type. This service never creates companies (onboarding does), so a test company that
    is live and names none is given "None of these" (``'other'``); a test that cares sets its own."""
    from django.db.models.signals import pre_save
    from minty_db.models import Entity

    def _default(sender, instance, **kwargs):
        if instance.business_type is None and (instance.status or "") != "onboarding":
            instance.business_type = "other"

    pre_save.connect(_default, sender=Entity, dispatch_uid="test-business-type")
    yield
    pre_save.disconnect(sender=Entity, dispatch_uid="test-business-type")
