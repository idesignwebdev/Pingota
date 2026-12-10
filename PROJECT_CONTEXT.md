# Pingota — Project Context

Generated from code, config and git history at commit `0cd6be5` (10 Dec 2026), with the SMS provider list updated for the own-provider adapters. Statements that could not be verified from the repo are marked **unverified**. No secret values are included; environment variables are named only.

## 1. Overview

Pingota is a multi-tenant SaaS platform that lets small Kenyan ISPs sell Wi-Fi access through MikroTik routers. The platform operator sells hosting plans to ISPs; each ISP (tenant) creates packages and vouchers; guests on an ISP's captive portal pay by M-Pesa STK push or Paystack, or redeem a voucher, and Pingota provisions a time-limited hotspot or PPPoE grant on the tenant's router, then expires it automatically. Around that core sit an SMS add-on with a prepaid wallet, a support-ticket desk (including a public contact form), a portal chat widget, and an AI quick-help assistant for operators and public visitors.

| Actor | Who they are | Entry point |
|---|---|---|
| Platform admin | One platform-owned account (`bootstrap` command / `ADMIN_USERNAME`) | `/platform/` (partial), `/django-admin/` |
| ISP owner/staff | Tenant users via `Membership` | `/admin/` panel |
| Guests | No account; identified by MAC/phone | `/portal/<isp-slug>/`, router hotspot login page |

**Current state**
- Works: captive-portal purchase (M-Pesa/Paystack), vouchers, PPPoE grants, router onboarding script (tunnel + hotspot auto-created), router actions/config push, expiry/sync scheduler, SMS add-on and wallets, support tickets + portal chat + public enquiries, tenant and public AI assistant, platform SMS/support/AI/enquiries pages, unified toasts, floating help/assistant dock.
- Half-built: the `/platform/` console covers only SMS, support tickets, enquiries and AI controls; most model administration still happens in django-admin (a full console build was requested but not yet implemented). Celery support is optional code only — not installed or running.
- Known issues: see §10.

## 2. Stack and deployment

| Layer | Choice (from `requirements.txt` / config) |
|---|---|
| Runtime | Python 3.12 (Docker), Django 6.1.4, Gunicorn 23 (WhiteNoise serves static; no nginx sidecar) |
| Database | MongoDB via `django-mongodb-backend` (local `mongo:7` in Compose or Atlas via `MONGODB_URI`); optional `DATABASE_URL` Postgres path is **unverified** (driver not in requirements) |
| Cache/queue | Redis when `REDIS_URL` set (Compose default), else in-process LocMem. **No Celery/Channels in requirements**; background work is an in-process scheduler thread + database outbox (§4) |
| Front-end | Server-rendered Django templates, one `static/css/app.css`, vanilla JS (`ui.js`, `toast.js`); no build step, no JS framework |
| Crypto | `cryptography` Fernet for secrets at rest (`core/crypto.py`, keyed by `FIELD_ENCRYPTION_KEY`) |
| HTTP client | `httpx` for M-Pesa, Paystack, SMS and AI gateways |

Third-party services: M-Pesa Daraja STK push (per-ISP config in DB, separate platform till in env), Paystack (per-ISP subaccounts + platform account), SMS via Zettatel / Africa's Talking / TextSMS / Mobitech / custom webhook (platform env or per-tenant DB), AI via Anthropic Messages API **or** any OpenAI-compatible gateway (protocol/URL/key/model from env), SMTP email, Ntfy push alerts, Leaflet + OpenStreetMap tiles (router map), Google Fonts, TunGuard (host process managing WireGuard peers).

Deployment: single Docker image (`Dockerfile` + `entrypoint.sh`: migrate → collectstatic → `bootstrap` → optional `seed_demo` → Gunicorn, workers `WEB_CONCURRENCY` default 2, threads `WEB_THREADS` default 4, timeout 60). `docker-compose.yml` runs `web` + `mongo` + `redis` and is intended for Dokploy; TunGuard runs on the Docker host (`TUNGARD_API_URL`). Public tunnel endpoint/port from `ROUTER_TUNNEL_HOST`/`ROUTER_TUNNEL_PORT`. Exact production topology/domain: **unverified** from the repo.

Env var names (values never committed; full annotated list in `.env.example`): `DJANGO_SECRET_KEY`, `FIELD_ENCRYPTION_KEY`, `DJANGO_DEBUG`, `DJANGO_ALLOWED_HOSTS`, `DJANGO_CSRF_TRUSTED_ORIGINS`, `PUBLIC_BASE_URL`, `TIME_ZONE`, `MONGODB_URI`, `MONGODB_NAME`, `DATABASE_URL`, `REDIS_URL`, `SECURITY_LIMITS_ENABLED`, `TRUSTED_PROXY_IPS`, `SECURE_HSTS_SECONDS`, `SESSION_COOKIE_AGE`, `PORTAL_SLUG`, `ROUTER_TUNNEL_HOST`, `ROUTER_TUNNEL_PORT`, `ROUTER_TUNNEL_SUBNET`, `TUNGARD_API_URL`, `TUNGARD_API_KEY`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `SCHEDULER_ENABLED`, `RUN_SCHEDULER`, `EXPIRY_TICK_SECONDS`, `SYNC_TICK_SECONDS`, `WEB_CONCURRENCY`, `WEB_THREADS`, `SEED_DEMO`, `LOG_LEVEL`, `PAYSTACK_SECRET_KEY`, `PAYSTACK_WEBHOOK_SECRET`, `PAYSTACK_BASE_URL`, `PAYMENT_DEFAULT_CURRENCY`, `MPESA_ENV`, `MPESA_PLATFORM_SHORTCODE`, `MPESA_PLATFORM_CONSUMER_KEY`, `MPESA_PLATFORM_CONSUMER_SECRET`, `MPESA_PLATFORM_PASSKEY`, `NTFY_SERVER`, `NTFY_TOPIC`, `NTFY_TOKEN`, `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `EMAIL_USE_SSL`, `EMAIL_TIMEOUT`, `DEFAULT_FROM_EMAIL`, `OPERATOR_ALERT_EMAIL`, `ZETTATEL_USERID`, `ZETTATEL_PASSWORD`, `ZETTATEL_API_KEY`, `ZETTATEL_SENDER_ID`, `AT_USERNAME`, `AT_API_KEY`, `AT_SENDER_ID`, `SMS_WEBHOOK_URL`, `SMS_DEFAULT_PRICE`, `SMS_DEFAULT_SENDER_ID`, `SMS_QUEUE_BACKEND`, `SMS_INLINE_DELIVERY`, `SMS_MAX_ATTEMPTS`, `SMS_RATE_PER_MINUTE`, `SMS_DAILY_CAP_DEFAULT`, `SMS_LOW_BALANCE_THRESHOLD`, `SMS_LIMITS_ENABLED`, `SUPPORT_VIEW_MINUTES`, `AI_PROTOCOL`, `AI_API_URL`/`ANTHROPIC_API_URL`, `AI_API_KEY`/`ANTHROPIC_API_KEY`, `AI_MODEL`/`ANTHROPIC_MODEL`, `AI_API_VERSION`, `AI_AUTH_HEADER`, `AI_AUTH_SCHEME`, `AI_EXTRA_HEADERS`, `AI_EMBEDDINGS_ENABLED`, `AI_EMBEDDINGS_URL`, `AI_EMBEDDINGS_MODEL`, `AI_EMBEDDINGS_TIMEOUT`, `AI_ENABLED`, `AI_PER_USER_PER_MINUTE`, `AI_DAILY_TOKEN_BUDGET`, `AI_RETENTION_DAYS`, `AI_MAX_MESSAGE_CHARS`, `AI_MAX_CONVERSATION_MESSAGES`, `AI_MAX_OUTPUT_TOKENS`, `AI_TOOL_ROUNDS`, `AI_KNOWLEDGE_RESULTS`, `AI_REQUEST_TIMEOUT`, `AI_PUBLIC_PER_MINUTE`, `AI_PUBLIC_MAX_MESSAGE_CHARS`, `AI_PUBLIC_DAILY_BUDGET`.

## 3. Structure

| App | Purpose | Key models | Main URLs/views |
|---|---|---|---|
| `accounts` | Signup approval, email confirmation tokens, panel membership | `Membership`, `SignupRequest`, `EmailConfirmed`, `EmailVerification` | `apps/web/signup_views.py`, `auth_views.py` |
| `tenants` | ISPs, routers, plans, payment-gateway configs, audit logs, router actions/backups | `Isp`, `Router`, `SubscriptionPlan`, `MpesaConfig`, `PaystackConfig`, `AuditLog`, `PlatformAuditLog`, `RouterAction`, `RouterConfigBackup` | Onboarding in `apps/web/onboarding_views.py`; plans in `plan_views.py` |
| `network` | Packages, customers, grants, vouchers, metrics, portal-chat conversations | `Package`, `Customer`, `AccessGrant`, `GrantDevice`, `Voucher`, `SessionEvent`, `RouterMetric`, `Conversation`, `Message`, `QuickReply` | Provisioning in `provisioning.py`; RouterOS client in `mikrotik.py` |
| `billing` | Guest payments, plan payments, provider webhooks | `Payment`, `PlanPayment`, `WebhookEvent` | `apps/billing/urls.py` (Paystack/M-Pesa callbacks), `service.py`, `mpesa.py`, `paystack.py` |
| `addons` | SMS add-on: catalogue, wallets, top-ups, outbox logs, provider configs | `Addon`, `TenantAddon`, `Wallet`, `WalletTransaction`, `SMSLog`, `SMSTopup`, `SMSProviderConfig` | `apps/web/sms_views.py`, `platform_views.py` |
| `helpdesk` | Support tickets, canned replies, public enquiries, view-as sessions | `Ticket`, `TicketMessage`, `CannedReply`, `Enquiry`, `SupportSession` | `apps/web/help_views.py`, `platform_support_views.py`, `platform_enquiry_views.py` |
| `assistant` | AI quick help (tenant + public), tools, policies | `AISetting`, `AIPolicy`, `AIConversation`, `AIMessage`, `AIToolCall`, `AIFeedback` | `apps/web/assistant_views.py`, `public_support_views.py` |
| `web` | All presentation: panel, portal, marketing, platform pages, onboarding, chat | — (no models) | `admin_urls.py`, `portal_urls.py`, `platform_urls.py`, `*_views.py` |
| `core` (package) | Scheduler, legacy SMS helper, security/rate limits, mailer, alerts, crypto, commands | — | `core/scheduler.py`, `core/sms.py`, `core/security.py` |

```
config/            settings.py, urls.py, wsgi.py (sets PINGOTA_WEB_PROCESS)
apps/              accounts tenants network billing addons helpdesk assistant web
core/              scheduler.py sms.py security.py mailer.py alerts.py crypto.py management/commands
templates/         base.html | admin/ (panel+platform) | portal/ | marketing/ | partials/ | emails/
static/css/app.css static/js/ui.js static/js/toast.js
docs/INSTALLATION.md   docker-compose.yml   Dockerfile   entrypoint.sh   .env.example
```

## 4. Key flows

**Guest purchase → activation → expiry**
1. Router hotspot `login.html` (fetched from Pingota, refetchable via RouterOS `/tool/fetch`) sends the guest to `/portal/<slug>/…` (`apps/web/portal_views.py`, `portal_urls.py`).
2. Guest picks a package → checkout creates a `Payment` (`pending`). Paystack: `initialize()` redirect. M-Pesa: `stk_push()` to a phone normalised to `254…`.
3. Provider callback/webhook (`apps/billing/urls.py`) verifies signature/token, records `WebhookEvent`, then `settle_payment()` checks amount and marks `paid`.
4. `provisioning.activate_grant()/open_grant()` creates/reuses `Customer` by MAC, creates `AccessGrant`, and calls `mikrotik.add_hotspot_user()` (MAC-derived hotspot user + IP binding) or `add_pppoe_secret()` for PPPoE packages. Portal status page polls `status_state`.
5. Scheduler `tick()` expires due grants (`expire_due_grants` → `revoke_grant`: remove user/binding, disconnect), retries paid-but-unprovisioned grants, restores active grants missing on a router, enforces FUP caps, and samples router health.

**Vouchers:** panel generates batches (`Voucher`); guest redeems at `/voucher/` (states `unused→redeeming→redeemed→grant`); abandoned claims are recovered by the scheduler (`recover_abandoned_claims`).

**Router onboarding/sync:** panel *Add router* → `onboarding.install_script(router)` pasted in WinBox terminal creates WireGuard tunnel, restricted API user and the `pingota-hs` hotspot (§6), then calls back `/routers/<token>/report/` (`report_as_connected`, sets `hotspot_ok`). Scheduler samples health every sync tick (`record_health` → `RouterMetric` + snapshot fields on `Router`, with 30s→15min backoff per router).

**SMS add-on:** single entry `addons.services.send_sms(tenant, to, text, purpose)` — addon gate, `254…` normalisation, GSM part counting, sender ID, per-minute rate limit + daily cap, wallet debit (platform mode) or tenant's own provider — Africa's Talking, TextSMS, Mobitech, Zettatel, or custom webhook, keys encrypted in DB. Sends are durable `SMSLog` outbox rows drained inline or by the scheduler (`drain_sms_queue(20)`); failures retry to `SMS_MAX_ATTEMPTS` then refund. Platform gateway = legacy `core/sms.py` with priority Zettatel → Africa's Talking → webhook → log-only. Wallet top-up is M-Pesa STK (`create_topup` → callback `settle_topup`, idempotent by receipt → `credit_wallet`).

**Support:** ISP opens ticket at `/admin/help/` (`helpdesk.services.create_ticket` snapshots context, guarded attachments); platform replies at `/platform/support/` (`add_platform_reply`, internal notes flagged `is_internal`); `notify_ticket` emails the other side and SMSes the tenant when the add-on is active. Portal chat widget (`base_portal.html`) talks to `/chat/init|send|poll/` with a sessionStorage token; panel inbox at `/admin/support/` replies/polls, records `QuickReply` canned responses, and offline fallback sends SMS via the add-on. Public `/support/` accepts enquiries (`Enquiry`, honeypot form) into `/platform/enquiries/`.

**AI quick help:** panel `ask()` builds a versioned system prompt + local guide search (optional `/embeddings` with keyword fallback), runs a tool loop (`AI_TOOL_ROUNDS` default 3) over five read-only tenant-scoped tools — `get_router_status`, `get_recent_payment_status`, `get_revenue_summary`, `get_sms_balance`, `get_recent_errors` (all audited as `AIToolCall`, output redacted) — under per-user/minute, daily-token and retention limits (settings defaults: 12/min, 60,000 tokens/day, 30 days). Public assistant at `/support/quick-help/` is stateless: no tools, no DB rows, public guide only, per-IP rate limit + daily budget.

**Platform admin:** `/platform/` requires superuser with no `Membership` (else 404): SMS overview/price/wallet, support inbox, enquiries, AI controls. Everything else is still managed at `/django-admin/`.

**Multi-tenancy:** the tenant FK is named `isp` on every tenant model. Panel views derive the tenant solely from `current_isp(request)` (the user's `Membership`) and filter every query by it; portal routes scope by slug; platform views are the only cross-tenant surface and are superuser-only.

## 5. Roles and permissions

| Role | Rank | Access |
|---|---|---|
| Platform owner | — (superuser, no `Membership`) | `/platform/*`, `/django-admin/`; panel redirects away |
| `owner` | 3 | Full ISP panel incl. settings, team, router management |
| `technician` | 2 | Panel incl. router actions (`router_manager_required`: owner+technician) |
| `staff` | 2 | Panel operations; settings/team are owner-gated (`owner_required`) |
| `reseller` | 1 | Panel; router visibility limited to own routers (`visible_routers` filters `reseller=request.user`) |
| `readonly` | 0 | Read-only panel access |

Enforcement: `panel_required` (membership + service-suspended check; superusers without membership are redirected to django-admin), `role_required(minimum)` rank check, `router_manager_required`, `platform_required` (404 otherwise). Platform support "view-as" uses a read-only synthetic membership: `SupportViewMiddleware` blocks non-GET `/admin/` requests, sessions expire after `SUPPORT_VIEW_MINUTES` (30), actions are audited (`SupportSession`, `PlatformAuditLog`), and customer phone numbers stay masked unless `ticket_grants_phone` was granted on that ticket.

## 6. MikroTik integration

- Hand-rolled RouterOS API client (`apps/network/mikrotik.py`): raw socket sentences over TCP `Router.port` (default 8728), plain login with pre-6.43 challenge fallback, 6s socket timeout (20–30s for login-refetch/OS-update actions). No third-party RouterOS library.
- Reachability: routers dial **out** over WireGuard to the host (`ROUTER_TUNNEL_HOST:PORT`); `Router.host` is the tunnel address (`10.70.0.0/16` default subnet). TunGuard on the Docker host manages peers (`TUNGARD_API_*`); peer keys are provisioned by `onboarding.register/remove_tunnel_peer`.
- Install script (`onboarding.install_script`, paste in WinBox terminal): WireGuard interface `pingota-wg`, API user in group `pingota` with policy `read,write,api,test,!ftp,!reboot,!password,!policy,!sensitive,!romon`, firewall rule for the API, hotspot profile `pingota` (`login-by=mac,cookie,http-chap,http-pap`, `html-directory=hotspot` — HTTP login only, no certificates; the router's `login.html` redirects to the HTTPS portal), hotspot server `pingota-hs` on the router's guest bridge, and walled-garden allows for the panel host and `*.paystack.com`/`*.paystack.co`. Requires RouterOS 7.24+ per `docs/INSTALLATION.md` (**unverified** against the live fleet). The guest Wi-Fi SSID/bridge/DHCP/NAT are **not** created by Pingota.
- Runtime commands: `/ip hotspot/*` (users, active sessions, IP bindings), `/ppp secret` + profiles (rate limits via `ensure_pppoe_profile`), `/system identity|resource|package update`, `/ip address|pool|dhcp-server` reads for usage, `/tool/fetch` for login-page refetch, `/system reboot`, whitelisted config templates (`hotspot_timeouts`, `hotspot_shared_users`, `dns_servers`, `walled_garden_portal`) with exported backup snapshots and rollback (`RouterConfigBackup`).

## 7. Data model summary

Framework models (`auth.User/Group/Permission`, `contenttypes`, `sessions`, `admin.LogEntry`) omitted except where noted. Custom models use UUID primary keys; `auth.User` uses an ObjectId (**verified** in `config/urls.py` comment).

| Model | Purpose | Key fields / relations | Status values |
|---|---|---|---|
| `accounts.Membership` | User↔ISP link (one per user) | `user` 1:1, `isp` FK, `role` | role: owner, technician, staff, reseller, readonly |
| `accounts.SignupRequest` | Public signup awaiting approval | `email`, `phone`, `business_name`, `county` | pending, approved, rejected |
| `accounts.EmailConfirmed` / `EmailVerification` | Email confirmation markers/tokens | `user` FK/1:1, `token_hash`, `expires_at` | — |
| `tenants.Isp` | The tenant | `name`, `slug` (unique), `plan`, `trial_ends_at`, `plan_ends_at`, `brand_color`, `support_phone`, `alert_email` | plan: trial, standard, starter, growth, scale; status: active, suspended |
| `tenants.Router` | One MikroTik per row | `isp` FK, `host`/`port`, encrypted `api_password`, `hotspot_profile/interface`, `hotspot_ok`, tunnel keys/address, health snapshot fields, `reseller` FK | status: pending, connected, error, disabled |
| `tenants.PaystackConfig` / `MpesaConfig` | Per-ISP gateway credentials (encrypted) | `isp` 1:1, keys/passkey, `enabled` | — |
| `tenants.SubscriptionPlan` | Hosting-plan catalogue | `code`, `monthly_price`, `interval`, `max_routers`, `max_active_users`, `features` JSON | interval: monthly, yearly |
| `tenants.AuditLog` | Tenant-scoped audit trail | `isp`, `actor`, `router` FKs, `action`, `target`, `detail`, `ip_address` | — |
| `tenants.PlatformAuditLog` | Cross-tenant platform audit | `actor`, `action`, `target`, `detail`, `ip_address` | — |
| `tenants.RouterAction` | Async router job | `isp`/`router`/`actor` FKs, `action`, `payload` JSON, `attempts`, `result_message` | action: enable/disable_hotspot, kick_all, reboot, suspend, unsuspend, refetch_login, firmware_update, config_push, config_rollback; status: pending, running, success, failed |
| `tenants.RouterConfigBackup` | Pre-push config snapshots | `router` FK, `template_key`, `snapshot_json`, `restored_at` | — |
| `network.Package` | Sellable offer | `isp` FK, `service_type`, `kind`, `price`, `duration_minutes`, `data_cap_mb`, speeds, `device_limit`, FUP fields | service_type: hotspot, pppoe; kind: hourly, subscription; fup_action: throttle, block |
| `network.Customer` | Guest/recognised device owner | `isp` FK, `mac_address`, PPPoE creds (encrypted), `phone` | — |
| `network.AccessGrant` | One paid access window | `customer`/`package`/`router` FKs, `hotspot_username`, `support_code`, `device_count`, `expires_at`, `data_used_mb` | state: active, expired, revoked; fup_state: ok, throttled, blocked |
| `network.GrantDevice` | MACs attached to a grant | `grant` FK, `customer` FK, `mac_address` | — |
| `network.Voucher` | Prepaid codes | `isp` FK, `code`, `package` FK, `batch`, `redeemed_by`, `grant` | unused, redeeming, redeemed, void |
| `network.SessionEvent` | Per-router event/audit feed | `isp`/`router`/`grant` FKs, `event`, `level`, `detail` | level: info, warn, error |
| `network.RouterMetric` | Health time series | `router` FK, `online_users`, `cpu_percent`, `reachable`, `latency_ms` | — |
| `network.Conversation` / `Message` | Portal support chat | `isp`/`router`/`customer` FKs, MAC/IP/phone, unread counters; messages `sender_type` | conv: open, assigned, closed; sender: customer, agent, system |
| `network.QuickReply` | Agent canned replies | `isp` FK, `title`, `body` | — |
| `billing.Payment` | Guest pass payment | `isp`/`package`/`customer`/`grant` FKs, `reference`, `provider_reference`, `checkout_request_id`, `mpesa_receipt`, `amount`, `phone` | provider: paystack, mpesa; rail: isp, platform; status: pending, paid, failed, abandoned |
| `billing.PlanPayment` | Hosting-plan payment | `isp`/`plan` FKs, `reference`, `amount`, period fields | status: pending, paid, failed, abandoned |
| `billing.WebhookEvent` | Raw provider callbacks | `provider`, `event_id`, `payload`, `processed` | — |
| `addons.Addon` | Add-on catalogue (seeded `sms`) | `code`, `name`, `price`, `active` | — |
| `addons.TenantAddon` | Per-ISP add-on state | `isp`/`addon` FKs, `sender_id`, `daily_cap`, `comped` | status: active, disabled, expired; mode: platform, own_provider |
| `addons.Wallet` / `WalletTransaction` | Prepaid SMS balance + ledger | `isp` 1:1 `balance`; txns `type`, `amount`, `balance_after`, `reference`, `actor` | type: topup, debit, refund, adjustment |
| `addons.SMSLog` | Outbox + send history | `isp` FK, `to`, `purpose`, `body`, `parts`, `cost`, `mode`, `provider`, `attempts`, `next_attempt_at` | queued, sending, sent, failed, refunded |
| `addons.SMSTopup` | Wallet top-up payment | `isp` FK, `reference`, `amount`, `phone`, `mpesa_receipt` | pending, paid, failed, abandoned |
| `addons.SMSProviderConfig` | Tenant's own SMS keys (encrypted) | `isp` 1:1, `username`, `api_key`, `sender_id`, `webhook_url` | provider: africastalking, textsms, mobitech, zetatel, webhook (custom) |
| `helpdesk.Ticket` / `TicketMessage` | Platform↔ISP support | `isp`/`requester` FKs, `subject`, `category`, `context` JSON snapshot, `transcript`; messages `is_internal`, attachment path | category: routers, packages, payments, sms, account, other; status: open, pending, closed; author: tenant, platform, system |
| `helpdesk.CannedReply` / `Enquiry` / `SupportSession` | Canned replies; public enquiries; view-as grants | `Enquiry`: name/email/company/phone/message; `SupportSession`: `reason`, `ticket_grants_phone`, `expires_at` | enquiry: new, handled, closed |
| `assistant.AISetting` | Global assistant switch | `enabled` (singleton row) | — |
| `assistant.AIPolicy` | Per-ISP AI switch/budget | `isp` 1:1, `enabled`, `daily_token_budget`, `retention_days` | — |
| `assistant.AIConversation` / `AIMessage` | Chat history | `isp`/`user` FKs, `tokens_used`; messages `role`, `tokens`, `model`, `prompt_version` | role: user, assistant |
| `assistant.AIToolCall` / `AIFeedback` | Tool audit; thumbs feedback | `conversation`/`isp`/`user` FKs, `tool`, `args`, `result_summary`; feedback `rating` | rating: up, down |

## 8. Design and UX

- Palette (`static/css/app.css` `:root`): navy `#14213D`, cream `#FBF6EC`, orange `#F28C28`, line `#E5DCC8`; portal/chat surfaces use warm charcoal `#1C1917`. Fonts: Poppins (display) + IBM Plex Sans (text) via Google Fonts (`templates/base.html`); mono stack for codes/addresses. Flat fills, hairline borders, pill badges/labels; gradients and left-border accents are avoided per repo design rules.
- Everything is server-rendered templates; JS is vanilla (`static/js/ui.js` — busy states, confirm dialog, cooldowns; `static/js/toast.js` — toasts). No frontend build.
- Flash/toast handling: `partials/messages.html` + behaviour in `toast.js` — durations 2.5s success/info, 4s warning, 6s error; hover/focus pause; × close; max 3 stacked top-right (full-width top on ≤600px); same-second dedupe; bfcache `pageshow` clear; `window.showToast(msg, level)` for client notices. Payment/activation outcomes also render persistent inline status in the portal (not toast-only).
- Panel vs portal: panel = light cream workspace, navy header bar, left nav in top bar, floating help/assistant dock bottom-right. Portal = dark backdrop, centred phone-like white card, package tiles, inline-styled dark chat widget (310px, fixed bottom-right).

## 9. Internal decisions and conventions

- **Tenancy:** FK is always named `isp` (never `tenant` in models); `current_isp(request)` from `Membership` is the only tenant source in panel code; portal scopes by slug; platform views are superuser-only and 404 otherwise.
- **Secrets:** Fernet-encrypted at rest via `core/crypto.py` (`FIELD_ENCRYPTION_KEY`): router API passwords, tunnel private keys, M-Pesa/Paystack credentials, SMS provider keys, PPPoE passwords. Keys are masked after save and never rendered or logged. The AI key exists only in env.
- **No Celery in production path:** durable DB outbox (`SMSLog`) drained by the in-process scheduler (`core/scheduler.py`, one thread, singleton lock file on the data volume; `python manage.py tick` runs the same pass from cron). `apps/addons/tasks.py` exposes an optional Celery task only if Celery is installed (`SMS_QUEUE_BACKEND=celery`). Redis is cache/broker-ready but only used as cache.
- **Audit:** tenant actions → `AuditLog` + `SessionEvent` (`log_staff_action`); platform actions → `PlatformAuditLog`. Router actions are tracked rows (`RouterAction`) executed on daemon threads with one retry on timeout.
- **SMS compatibility:** legacy `core/sms.py:send_sms(phone, message)` kept unchanged behind the provider abstraction; add-on `send_sms` returns an iterable `SMSResult` so old `(ok, message)` call sites still work.
- **Errors:** user-facing text is plain and actionable; technical detail goes to logs or collapsed `<details>`; rate limits/lockouts in `core/security.py` (shared cache with in-process fallback).
- **Tests:** Django `TestCase` suites per app (13 test files; last full run this session: 341 tests, ~9 minutes). Heavy mocking of MikroTik/HTTP. No JS test setup and no lint/format config found in repo.
- **Git hygiene:** history was rewritten once with git-filter-repo to remove a real AI gateway hostname — repo examples use generic provider hosts only.

## 10. Known issues and TODO

| Severity | Issue |
|---|---|
| High | **Unverified:** a production router-action start returned HTTP 404 (10 Dec 2026 screenshot) although the same paths pass locally; root cause not yet identified (candidates: stale deployment, proxy/cache, visibility edge). Mitigated: endpoint now returns plain-language JSON errors; check server logs for the exact failing path. |
| Medium | Scheduler is a single in-process thread with a lock file — if the web process stops, expiry/SMS/health sweeps stop; horizontal scaling beyond one container sharing the data volume is **unverified**. |
| Medium | If `REDIS_URL` is unset in production, rate limits/sign-in lockouts fall back to per-process memory and split across Gunicorn workers. |
| Medium | MongoDB backend quirks: pattern lookups (`icontains` etc.) on UUID fields raise `NotSupportedError` (one instance fixed in customer search; other `id__icontains` usages **unverified**). |
| Medium | Assistant depends on a configured external gateway key; without it both tenant and public assistants are disabled (by design). Residual prompt-injection risk despite read-only, tenant-scoped, redacted tools: **unverified**. |
| Medium | Router actions run on daemon threads inside Gunicorn workers; `--max-requests` recycling could interrupt an in-flight action (**unverified**). |
| Low | Leaflet marker icons blocked by CSP in production (console errors in screenshot); map tiles load. |
| Low | Portal chat widget is inline-styled in `base_portal.html` (drift risk vs design system); the 1.5s poll loop is unconditional while open. |
| Low | No lint/format tooling; test suite is slow (~9 min full run). |
| Todo | Full `/platform/` console (inventory requested, not yet built); Celery adoption decision if router/SMS volume outgrows the scheduler tick. |

## 11. Recent changes (git log)

- `4542a95` Unify flash messages into one auto-dismissing toast system
- `f5659a1` Make router action errors distinct and plainly worded
- `cc54b89` Make panel chat surfaces compact
- `e934245` Keep support chat text readable on its dark surface
- `4183a6a` Remove redundant help text from assistant input and simplify SMS provider option label
- `f68f738` Add floating help and assistant dock to panel pages
- `101289c` Fix router action feedback and false failures on reboot
- `224560d` Use generic provider examples instead of a real gateway endpoint (history rewrite)
- `9944b84` Document SMS gateway env vars and pass AI/SMS vars through compose
- `7815a09` Add SMS add-on, support desk and AI assistant; automate RouterOS hotspot
- `1b64d3f` Increase max_length of tunnel_private_key to 255 for Fernet keys
- `3f213ce` Fix formatting of aria-current attributes in navigation links
- `0667443` Add whitelisted RouterOS firmware update action
- `52509c1` Automate PPPoE rate limits, add login.html refetch, Zettatel SMS
- `6da0432` Add router management, location map, and portal support chat

## 12. How to work on this project

```bash
python manage.py migrate                 # apply migrations (MongoDB default)
python manage.py runserver 127.0.0.1:8000
python manage.py test                    # full suite (~9 min); target e.g. apps.web.tests.ToastMessageTests
python manage.py tick                    # one scheduler pass (same code as the background loop)
python manage.py seed_demo               # demo ISP/users/data (SEED_DEMO=true in Docker)
python manage.py bootstrap               # first platform operator from ADMIN_USERNAME/ADMIN_PASSWORD
python manage.py createsuperuser         # standard Django alternative
docker compose up -d                     # web + mongo + redis (Dokploy-style)
```

No lint/format command is configured in the repo (**unverified** — no config files found).

Files to paste when asking for help:
- **Payments:** `apps/billing/models.py`, `apps/billing/service.py`, `apps/billing/mpesa.py`, `apps/billing/paystack.py`, `apps/billing/views.py`, `apps/web/portal_views.py` (checkout/status parts)
- **MikroTik sync:** `apps/network/mikrotik.py`, `apps/network/onboarding.py`, `apps/network/provisioning.py`, `core/scheduler.py`, `apps/tenants/models.py` (`Router`)
- **Support/AI:** `apps/helpdesk/`, `apps/assistant/`, `apps/web/support_views.py`, `apps/web/help_views.py`, `apps/web/assistant_views.py`, `apps/web/platform_support_views.py`
- **Add-ons/SMS:** `apps/addons/`, `core/sms.py`, `apps/web/sms_views.py`, `apps/web/platform_views.py`
- **Portal/panel UI:** `templates/portal/`, `templates/admin/base_panel.html`, `templates/admin/router_detail.html`, `templates/admin/assistant.html`, `templates/admin/support.html`, `static/css/app.css`, `static/js/ui.js`, `static/js/toast.js`

## Questions for the owner

- Production topology: exact Dokploy app/domain setup, how TunGuard is hosted/supervised, Redis persistence expectations, and Mongo/data-volume backup + restore procedure? (Not in repo.)
- Business rules: source of truth for plan prices/limits (`SubscriptionPlan` rows — seeded where?), SMS per-part price and wallet-comp policy, and who may approve comps?
- Payments: Daraja production approval status for platform till vs per-ISP configs; Paystack subaccount onboarding process for new ISPs?
- AI gateway: which provider/model is used in production, who owns its cost budget, and what retention/privacy promises apply to stored conversations?
- Platform console: is the full `/platform/` build (owner/support/finance roles, wallet adjustments, view-as) approved to proceed, and how should the three roles map to existing accounts?
- Scale triggers: expected router/ISP/SMS volumes that would justify adopting Celery + a separate worker?
- Email deliverability: sending domain/SPF/DKIM status for `DEFAULT_FROM_EMAIL`, and target first-response SLAs for the support dashboard?
- Is the optional Postgres path (`DATABASE_URL`) still intended, or legacy?
