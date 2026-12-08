# Pingota System Map

> **Audit Scope:** Phase 1 Discovery (`c:\Users\DevTech\Desktop\Projects\pingota`)
> **Date:** 2026-12-05

## 1. Stack, Hosting & Local Execution

- **Backend:** Python 3.12 + Django 5.2 (`requirements.txt`: `Django>=5.2,<6.0`, `django-mongodb-backend>=5.2,<6.0`, `gunicorn>=23.0`, `whitenoise>=6.9`, `httpx>=0.28`, `redis>=5.0`, `cryptography>=43.0`, `python-dotenv>=1.1`).
- **Database:**
  - Production/Docker default: MongoDB 7 (`mongo:7` in `docker-compose.yml`, `django_mongodb_backend` in `config/settings.py:100-107`).
  - Optional PostgreSQL (`DATABASE_URL=postgres...` in `config/settings.py:111-125`, requires `psycopg`).
  - Local fallback: SQLite (`data/pingota.sqlite3` in `config/settings.py:126-133`) when `MONGODB_URI` and `DATABASE_URL` are unset.
- **Cache / Rate Limiting:** Redis 7 (`redis:7-alpine` in `docker-compose.yml`) when `REDIS_URL` is set; `LocMemCache` fallback (`config/settings.py:139-156`) with in-process `_MEMORY` fallback in `core/security.py:151-174`.
- **Frontend:** Server-rendered Django templates (`templates/`) + WhiteNoise static files (`static/css/app.css`, `static/js/portal.js`, `static/js/ui.js`, `static/js/plan-status.js`). No React/Vue/Node build step.
- **Hosting & Deployment:** Single Docker image (`Dockerfile`, `entrypoint.sh`) running `gunicorn config.wsgi:application` (`WEB_CONCURRENCY=2`, `WEB_THREADS=4`), designed for Dokploy (`docker-compose.yml`) or standalone Docker Compose, plus **TunGuard** running as a systemd service on the Docker host (`TUNGARD_API_URL=http://host.docker.internal:9000`, UDP `13231`) for WireGuard router tunnels (`docs/INSTALLATION.md:76-137`). CI/CD via `.github/workflows/deploy.yml`.
- **Running Locally:**
  ```powershell
  $env:DJANGO_SECRET_KEY='dev-secret'
  $env:FIELD_ENCRYPTION_KEY='<44-char Fernet key>'
  .\.venv\Scripts\python.exe manage.py migrate
  .\.venv\Scripts\python.exe manage.py bootstrap
  .\.venv\Scripts\python.exe manage.py runserver
  ```

---

## 2. Access Model: Hotspot, PPPoE, or Both

- **Hotspot only.** (`apps/network/mikrotik.py`, `apps/network/onboarding.py`)
- **No PPPoE support** exists anywhere in models, RouterOS commands, or UI.
- Guest access is implemented via `/ip/hotspot/user/add` (username `pg-<mac_no_colons>`, password `<mac_no_colons>`, `limit-uptime=<minutes>m`) paired with `/ip/hotspot/ip-binding/add` (`type=regular`, `server=all`, `mac-address=<mac>`).

---

## 3. Router Control Method & RouterOS Versions

- **Control Method:**
  - **MikroTik RouterOS Binary API** over TCP port `8728` (plaintext API, **not** `api-ssl` 8729) (`apps/network/mikrotik.py:71-257`).
  - **Transport Security:** Routed over a **WireGuard** tunnel (`10.70.0.0/16`) managed by **TunGuard** (`apps/network/tunguard.py`, `apps/network/onboarding.py:136-148`).
  - **No RADIUS** and **no RouterOS REST API**.
  - **Onboarding Script:** Self-service RouterOS CLI paste script (`apps/network/onboarding.py:104-166`) that configures WireGuard, restricted API user (`API_POLICY = "read,write,api,test,!ftp,!reboot,!password,!policy,!sensitive,!romon"`), `/ip/service/set api address=10.70.0.1/32`, firewall accept on TCP `8728`, Hotspot server + profile (`login-by=mac,cookie,http-chap,http-pap`), walled garden (`panel_host`, `*.paystack.com`, `*.paystack.co`), and `/tool/fetch` to report installation and download `hotspot/login.html`.
- **RouterOS Versions Assumed:**
  - Onboarding script comment explicitly states `# RouterOS 7` (`apps/network/onboarding.py:129`) and uses RouterOS v7 WireGuard (`/interface/wireguard/...`) and `/ip/hotspot/...` syntax.
  - `RouterOSClient._login()` (`apps/network/mikrotik.py:154-175`) supports RouterOS 6.43+ plaintext login with fallback to pre-6.43 MD5 challenge.

---

## 4. Core Flows

| Flow | Implementation | Evidence |
| :--- | :--- | :--- |
| **Purchase & Payment** | Guest connects to hotspot -> MikroTik redirects to `hotspot/login.html` -> redirects to `/portal/<slug>/?mac=$(mac)&link-login-only=...`. Guest selects `Package`, chooses `mpesa` or `paystack`, submits POST to `/portal/<slug>/checkout/<pkg_id>/`. Creates `Payment(status="pending")` + `Customer` (by MAC). Calls `mpesa.stk_push()` (Daraja STK Push) or `paystack.initialize()` (redirects to Paystack). | `apps/web/portal_views.py:186-365`, `apps/billing/mpesa.py:94-159`, `apps/billing/paystack.py:83-128` |
| **Activation** | Webhook/callback (`paystack_webhook`, `mpesa_callback`, `checkout_return`, or `reconcile`) calls `settle_payment()` -> atomic `Payment.objects.filter(pk=..., status="pending").update(status="paid")` -> `open_grant()` -> `activate_grant()` -> `mikrotik.add_hotspot_user()`. If router is offline/unreachable, `ProvisioningDeferred` is raised and `grant.revoked_reason = "waiting for router"` for scheduler retry. Portal polls `/portal/<slug>/status/<ref>/state/` and redirects browser to `link-login-only` with `username` & `password`. | `apps/billing/service.py:26-69`, `apps/network/provisioning.py:38-148`, `apps/web/portal_views.py:649-715` |
| **Renewal** | **Hourly packages:** `open_grant()` finds an existing live `AccessGrant` for the customer and updates `existing.package`; `activate_grant(..., extend=True)` adds `duration_minutes` to `grant.expires_at` and updates `limit-uptime` on the router. **Subscription packages:** creates a new `AccessGrant` (does not extend existing grant). **Hosting plans (`PlanPayment`):** `settle_plan_payment()` extends `isp.plan_ends_at` from `max(now, isp.plan_ends_at)`. | `apps/network/provisioning.py:69-84, 124-148`, `apps/billing/service.py:102-112` |
| **Expiry** | Dual enforcement: (1) RouterOS `limit-uptime=<minutes>m` disconnects user on-router even if server is down; (2) Background sweeper (`core/scheduler.py`) runs `expire_due_grants()` every `EXPIRY_TICK_SECONDS` (30s), calling `revoke_grant()` -> `mikrotik.remove_access()` and setting `grant.state = "expired"`. | `apps/network/mikrotik.py:266-290`, `apps/network/provisioning.py:151-166, 201-211`, `core/scheduler.py:169` |
| **Disconnection** | Manual operator disconnect (`/admin/actions/device/disconnect/` -> `mikrotik.disconnect_only()`), manual revoke (`/admin/actions/grant/<id>/revoke/` -> `revoke_grant()`), FUP block (`apps/network/fup.py:92-99`), or ISP suspension (`revoke_suspended_grants()`). | `apps/web/admin_views.py:546-604`, `apps/network/fup.py:90-113`, `apps/network/provisioning.py:169-198` |
| **Vouchers** | Staff generates batches of 1–500 8-char codes (`ALPHABET` excluding `0/O/1/I/L`) with optional `expires_on` date. Guest redeems at `/portal/<slug>/voucher/` or `/portal/<slug>/reconcile/`. `vouchers.redeem()` uses conditional `Voucher.objects.filter(pk=..., state="unused").update(state="redeemed")` then `open_grant()` + `activate_grant()`. | `apps/network/vouchers.py:16-90`, `apps/web/voucher_views.py`, `apps/web/portal_views.py:370-429` |
| **Refunds** | **Not implemented.** No refund model, view, or Daraja/Paystack refund API integration exists. | — |
| **Self-Service Reconcile** | Guest enters M-Pesa receipt, payment reference, voucher, or `PG-XXXXXX` support code at `/portal/<slug>/reconcile/`. Searches `Payment`, recent `WebhookEvent`s, calls `mpesa.query_stk_status()` or `paystack.verify()`, or redeems voucher / transfers live `AccessGrant` to current MAC. | `apps/web/portal_views.py:434-625` |

---

## 5. Roles, Permissions, Public Endpoints & Background Jobs

- **Roles (`apps/accounts/models.py`, `apps/web/admin_views.py:35-108`):**
  - **Platform Owner:** `User.is_superuser=True` with **no** `Membership`. Accesses `/django-admin/` and `/signup/<id>/approve/`. Blocked from `/admin/` (redirects to `/django-admin/`).
  - **ISP `owner` (`ROLE_RANK=2`):** Full access to ISP panel (`/admin/*`), including `/admin/settings/` and `/admin/team/*`.
  - **ISP `staff` (`ROLE_RANK=1`):** Can view panel, manage packages, vouchers, routers (add/test/regenerate), extend/revoke grants, disconnect devices. Cannot access `settings` or `team`.
  - **ISP `readonly` (`ROLE_RANK=0`):** Read-only panel views (`overview`, `live`, `network`, `customers`, `packages`, `revenue`, `vouchers` list/sheet).
- **Public Endpoints (`config/urls.py`, `apps/web/portal_urls.py`, `apps/billing/urls.py`):**
  - Marketing: `/`, `/pricing/`, `/docs/`, `/signup/` (`/signup/done/` redirects to the form)
  - Health: `/healthz/`, `/health`, `/health/`
  - Router onboarding: `/routers/<token>/report/` (token-auth, `@csrf_exempt`)
  - Captive portal: `/portal/*` (`index`, `packages`, `checkout`, `status`, `status_state`, `my_pass`, `hotspot/login.html`, `voucher`, `reconcile`)
  - Payment webhooks/callbacks: `/payments/webhook/paystack/`, `/payments/webhook/paystack/<isp_slug>/`, `/payments/mpesa/callback/<isp_slug>/`, `/payments/callback/`, `/payments/plan/webhook/paystack/`, `/payments/plan/mpesa/callback/<reference>/`, `/payments/plan/callback/`
- **Background Jobs (`core/scheduler.py`, `core/management/commands/tick.py`):**
  - In-process daemon thread (`pingota-sweeper`) started from `CoreConfig.ready()`, guarded by `fcntl.flock` on `data/scheduler.lock` (note: `fcntl` is unavailable on Windows, so `_claim_singleton()` returns `True` on Windows).
  - Runs every `EXPIRY_TICK_SECONDS` (default 30s): `expire_due_grants()`, `revoke_suspended_grants()`, `retry_pending_grants(limit=5)`, `_enforce_fup()`.
  - Runs every `SYNC_TICK_SECONDS` (default 60s): `_sample_routers()` (`mikrotik.record_health`).

---

## 6. Tenancy & Money Flow

- **Multi-tenant SaaS:** One deployment serves multiple ISPs (`Isp` model), isolated by `Membership.isp` in the admin panel and `<isp_slug>` in the portal.
- **Where Money Goes:**
  - **Guest Wi-Fi Passes (`Payment`):** Intended to go to **each ISP's own M-Pesa Paybill/Till** (`MpesaConfig` per ISP) or **ISP's own Paystack account / subaccount** (`PaystackConfig` per ISP). **HOWEVER**, both `mpesa.stk_push()` (`apps/billing/mpesa.py:151-158`) and `paystack._secret_for()` (`apps/billing/paystack.py:42`) **fall back to the platform's own credentials** (`MPESA_PLATFORM_*` / `PAYSTACK_SECRET_KEY`) if the ISP has not configured their own or if `MpesaConfig` is disabled! (Note: `mpesa.configured_for(isp)` says guest sales always use the ISP's own till, so `_rails()` hides `mpesa` if unconfigured, but `stk_push()` still has the platform fallback.)
  - **ISP Hosting Plans (`PlanPayment`):** Settled strictly to the **platform's** Paystack or M-Pesa account (`MPESA_PLATFORM_*`, `PAYSTACK_SECRET_KEY`). Plans: Starter (KES 500/mo, 1 router), Growth (KES 1,000/mo, 3 routers), Scale (KES 2,500/mo, 10 routers).

---

## 7. Existing Tests & Coverage Gaps

- Existing test files: `apps/billing/tests.py`, `apps/network/tests.py`, `apps/web/tests.py`, `apps/web/test_security.py`.
- **Missing:** Automated tests for concurrent/duplicate M-Pesa callbacks, forged M-Pesa callbacks, Daraja STK Query fallback/reconciliation, wrong/under/overpayment handling, router offline/reboot recovery, Daraja outage/token expiry, crash-between-payment-and-activation, timezone/midnight/month-end boundaries, high-load concurrency, staff action audit logging, and backup/restore verification.

---

## 8. Open Questions for the Operator

1. **Production Environment & RouterOS:** Are you running Docker Compose on a Linux VPS with Dokploy + TunGuard + MongoDB 7? What RouterOS version(s) are your live MikroTik routers running, and can you share a sanitized `/export` (`.rsc`) from a live or test router?
2. **Business Model Confirmation:** `core/plans.py` and `apps/tenants/models.py` show Pingota is built as a **multi-tenant SaaS** sold to ISPs at KES 500–2,500/month. Do you also operate your own WISP/hotspot network on it, or only sell software to operators?
3. **Platform Fallback on Guest Payments:** In `apps/billing/mpesa.py:151-158` and `apps/billing/paystack.py:42`, guest pass payments can fall back to platform credentials if an ISP's keys are missing. Is that intentional (collecting on behalf of operators), or should guest sales strictly require the ISP's own credentials?
