# Logging

Every line this service writes, like every other Minty backend's (Flask included), has one format,
defined once in [`minty-shared-py`](https://github.com/minty-live/minty-shared-py)
(`minty_shared.logctx`, pinned in `requirements.txt`; since 2026-10-22):

```
2026-10-22T08:42:15.123Z INFO [trace=a1b2c3d4] [user=<uuid>|entity=<uuid>|step=subscriptions.run-renewals] message
```

`-` stands for anything not known. `config/settings.py` builds the `LOGGING` dict with
`logging_config`:

| Logger | Writes | File |
|---|---|---|
| `billing-api` | everything the service logs | `logs/core.log` |
| `billing-api.http` | one access line per request, `METHOD path status ms` (does not propagate) | `logs/api.log` |

Both also go to stderr, which is what Render keeps.

- **trace**: `core.middleware.RequestLoggingMiddleware` opens one per request. An incoming
  `X-Request-ID` of 8-32 lowercase hex digits is kept; anything else (missing, uppercase, a
  newline, a forged `[user=...]`) is replaced with 8 fresh digits. The id is echoed on the
  response as `X-Request-ID` and kept on `request.request_id`.
- **user / entity**: bound only once they are verified. `core.auth.BearerAuth` binds the user and the company once the caller's role on it is settled; a person-level route reached with a company they hold no role on binds the user only (`_attach_unscoped`).
- **step**: the route's URL name (ninja names every operation) unless code names one with
  `with logctx.log_step("area.action"):` or `@logctx.log_step(...)`. Each job of the daily pass is `subscriptions.<job>` (`billing/services/daily.py`); a timer pass runs under its own trace and `scheduler.<mode>` (`billing/scheduler.py`), and `manage.py subscriptions <job>` under `command.subscriptions.<job>`.
- **Calls to Flask** send the trace (`logctx.outgoing_headers()`), so Flask's lines for the same
  request share it: `core/flask_client.py::forward`. Calls to Xero and Stripe never do.
- **Refused module actions** (`billing/api/modules.py::_run`, 2026-12-03): any 4xx from one of the
  eleven `/api/entities/{id}/modules/{action}` handlers writes one INFO line, no traceback -
  `module action restart-billing refused 409: There is nothing to restart for this entity.` -
  the sentence the person read. The gate's own 403/404 are not included (they raise into
  `core.exceptions`).
- **A bank decline is a WARNING, not an ERROR** (2026-12-03): `billing_gateway.issue_invoice`
  writes one line, `billing: card declined (expired_card) for customer … on invoice …`, with the
  code from `stripe_client.decline_of` (`code/decline_code` when Stripe names both) and no
  traceback; `checkout._bill_module_change_in_house` no longer logs the same decline again. Any
  other failure (processor, our own) keeps its ERROR traceback.
- **Context is cleared** at the end of each request (`logctx.reset()`), so a reused worker never
  prints the previous caller.

Tests: `billing/tests/test_logging.py`. When you add a log call, keep ids the line already carries out of the message;
a row id (`bill=…`, `link=…`) still belongs in it.

## Error rows in `ui_event` (2026-12-22)

Besides the log line, a failed request or job is a row in `pettycashv3.ui_event`, so errors can be
read from the database alone (minty-accounts-api `docs/features/ui-events.md` is the whole design).
`ApiErrorEventMiddleware` (`minty_shared.django.ui_events`, `MINTY_UI_EVENT_SERVICE = "subscription-api"`)
writes an `api_error` for every 5xx and every 4xx except 401 and 404, with the route template,
the request id (`X-Request-ID`, read or made, echoed back; CORS allows it and `X-Minty-Session`),
the scrubbed first line of the error and who asked. `job_error` rows: `email_<event>` (`billing/services/notify.py`, a billing email that could not be sent; `email_billing` for an unknown event) and `scheduler_<step>` (`billing/services/daily.py`, each failed daily step). A row that cannot be
written is one ERROR line and never changes the answer; more than 20 a minute for one failure are
folded into the next minute's `props.repeat_count`. Tests: `billing/tests/test_ui_events.py`, `billing/tests/engine/test_daily_backlog.py`, `billing/tests/test_subscription_notifications.py`.
