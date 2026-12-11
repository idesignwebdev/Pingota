# Notification inventory and budget

## Phase 1 discovery (before this change)

Every outbound email/SMS path found in the repo, verified by searching for
`send_mail`/`EmailMessage`/`mailer`/`send_raw`/`send_sms`/`send_alert`:

| # | Sender | Recipient | ISP attached before? | Channel |
|---|---|---|---|---|
| 1 | `core/mailer.py: welcome_operator` | Operator email passed by caller | No — no callers in app code (tests only) | Email (platform SMTP) |
| 2 | `core/mailer.py: confirm_operator` via `signup_views._confirm_mail` | Signup operator email | No — ISP known in `signup_views` but not passed | Email, critical |
| 3 | `core/alerts.py: notify_signup` → `mailer.notify_signup_email` | Platform inbox (`OPERATOR_ALERT_EMAIL`) | No — ISP param existed but was not threaded | Email + ntfy |
| 4 | `core/mailer.py: router_down_email` | ISP `alert_email` + owner logins (`alert_recipients`) | Yes (`router.isp`) | Email, critical |
| 5 | `core/mailer.py: router_up_email` | Same as above | Yes | Email |
| 6 | `core/mailer.py: password_reset_email` via `auth_views.password_reset` and `platform_console_views.send_password_reset` | Operator/platform user email | No — membership ISP known at both call sites, not passed | Email, critical |
| 7 | `core/mailer.py: plan_payment_email` via `alerts.notify_plan_payment` | ISP alert recipients | Yes (`payment.isp`) | Email (hosting receipt) |
| 8 | `apps/addons/services.py: _low_balance_notice` → `mailer.send_raw` | ISP `alert_email` or owner emails | No — `tenant` known, not passed | Email |
| 9 | `apps/helpdesk/services.py: notify_ticket` (tenant→platform) → `mailer.send_raw` | Platform inbox | No (`ticket.isp` not passed) | Email |
| 10 | `apps/helpdesk/services.py: notify_ticket` (platform→tenant) → `mailer.send_raw` | Ticket requester / owner emails | No | Email |
| 11 | `apps/web/public_support_views.py: enquiry_submit` → `mailer.send_raw` | Platform inbox | No ISP involved | Email |
| 12 | `apps/billing/service.py: settle_payment` → add-on `send_sms` (`payment_confirmation`) | Guest `payment.phone` | Yes (tenant arg) | SMS (customer receipt text) |
| 13 | `apps/web/support_views.py` chat offline fallback → `send_sms("chat_fallback")` | Conversation phone | Yes | SMS |
| 14 | `apps/web/support_views.py` resend voucher → `send_sms("voucher_resend")` | Customer phone from panel | Yes | SMS |
| 15 | `core/alerts.py: notify_router_down` → `_sms_safely("router_alert")` | ISP support phone | Yes | SMS, critical |
| 16 | `apps/helpdesk/services.py: notify_ticket` → `send_sms("support_reply")` | Ticket contact phone | Yes | SMS |
| 17 | `apps/addons/services.py: send_test_sms`, platform SMS-log retry | Operator support phone / original `SMSLog.to` | Yes | SMS |
| 18 | `core/sms.py: send_sms` legacy gateway | Phone passed by `PlatformSMSProvider` only | Optional `isp=` param, passed there | SMS (platform gateway) |
| 19 | `core/alerts.py: send_alert` (ntfy) and `notify_security_lockout` | Platform ntfy topic — no recipient, no ISP scope | No | Push, platform only |

Findings:

- All email funnels through `core/mailer.py` (`send_email`/`send_raw` → `_send`
  via Django's configured connection). There is no direct SMTP anywhere else.
- All SMS funnels through `apps/addons/services.py: send_sms` (queue +
  wallet + per-minute/per-day SMS caps), except `send_test_sms` (direct
  provider send, still logged) and the legacy helper (#18) which only the
  add-on platform provider calls.
- **No customer email receipts and no expiry email/SMS notices exist.** The
  portal collects an optional receipt email (`templates/portal/_packages.html`,
  session `pending_email`) but `Payment` stores no email and nothing sends to
  it. Expiry is handled silently by the scheduler (`expire_due_grants`).
- Sends without a tenant or recipient attached before this change: #1, #2, #3,
  #6, #8, #9, #10, #11, #18 (optional), #19 (ntfy, by design platform-wide).
  Rows #2, #3, #6, #8, #9, #10 now thread the ISP they already had at the call
  site. #1/#11/#19 are genuinely platform-wide and stay ISP-less (counted
  against recipient/global limits only).
- Existing per-address protections (signup/resend 5/hr, password reset 5/hr in
  the views) stay; the budget below is the shared backstop underneath them.

## The shared notification budget

`core/notifications.py` is called by `core/mailer.py` (every email) and by
`apps/addons/services.py: send_sms` (every queued SMS) before sending, so
`core/alerts.py` traffic is covered through those two paths. ntfy pushes (#19)
have no recipient and no per-message cost; they are not counted.

Limits (settings defaults; per-ISP overrides in `tenants.NotificationPolicy`):

| Limit | Setting | Default |
|---|---|---|
| Per ISP per day (email + SMS combined, platform provider) | `NOTIFICATION_ISP_DAILY_LIMIT` | 200 |
| Per recipient per day (per channel, whole platform) | `NOTIFICATION_RECIPIENT_DAILY_LIMIT` | 20 |
| Global platform email per hour (under the ~200/hr host cap) | `NOTIFICATION_GLOBAL_HOURLY_LIMIT` | 150 |
| Per ISP per day through the ISP's own email provider | `NOTIFICATION_OWN_PROVIDER_ISP_DAILY_LIMIT` | 0 = no cap (at the ISP's cost); set a positive value or a per-ISP override to cap it |
| Bulk holdback | `NOTIFICATION_BULK_HOLD_PERCENT` | 80% |

Classes: **critical** (confirmation codes, password resets, router-down to the
operator) skips the per-ISP daily cap but not recipient/global. **Normal**
(receipts, welcome, support mail) obeys all limits. **Bulk** (announcements —
no bulk sender exists yet) is held once usage reaches the holdback percent.

Platform-forced mail (`force_platform=True` in `core.mailer`: announcements,
support mail, signup/welcome, hosting receipts, router up/down notices and
low-balance warnings) is platform traffic. It counts against the per-recipient
and global hourly caps only — never the per-ISP daily cap — while its log rows
stay attributed to the ISP so the panel recent list still shows it. Platform
announcement SMS takes the same categorisation. The per-ISP daily cap covers
traffic the ISP itself triggers (customer payment confirmations, voucher
resends, portal-chat SMS fallback, the opt-in support-reply SMS notice).

Counters are atomic cache increments (`cache.add`/`incr`, in-process fallback
like `core/security.py`). Day keys use the Africa/Nairobi date and expire just
past midnight Nairobi time. Blocked sends are logged (`NotificationLog`:
scope, ISP, recipient hash, reason) and counted in both panels; successful
sends are logged the same way with no body text. The ISP operator is warned
once at 80% of the daily cap and once when it is hit (platform-provider email
to the alert recipients). End-user flows (signup, resend, password reset)
keep their existing generic responses — throttling is never revealed there.

## Per-ISP own email provider

`tenants.EmailProviderConfig` (one per ISP, owner-only in the panel at
`/admin/notifications/`): SMTP only (host, port, TLS mode, username,
password, from address) — any provider that offers SMTP works. Secrets are Fernet-encrypted
(`core/crypto.py`, key from `FIELD_ENCRYPTION_KEY`), shown only as
"Saved ····last4", and scrubbed from errors/logs. SMTP hosts are validated:
private/loopback/link-local/reserved addresses (literal or resolved) and
ports outside 25/465/587/2525 are refused. The provider cannot be switched on
until a test email succeeds and the operator opens a confirmation link sent
to the from address. Platform-level mail (operator signup/confirmation,
password resets, router alerts, hosting receipts, support mail) always uses
the platform provider; the ISP provider is only for mail sent with an ISP and
not marked platform-level today — in practice the test/confirmation mails,
since no customer email exists yet (see finding above).

Own-provider sends are at the ISP's cost, so by default they have no
per-ISP daily cap and do not count against the platform global hourly cap;
an ISP may set its own cap if it wants one. The per-recipient anti-flood cap
still applies. On failure the
provider is marked unhealthy, the operator is alerted once, and the message
is skipped and logged — there is no silent fallback unless the ISP opts in
(`fallback_to_platform`). Health (last success, sanitised last error) shows
in the panel next to a Send test button.
