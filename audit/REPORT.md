# Pingota Security, Reliability & Market Audit Report

> **Audit Date:** 2026-12-05 | **Mode:** Audit Only (no application code modified)
> **System Map:** [SYSTEM_MAP.md](file:///c:/Users/DevTech/Desktop/Projects/pingota/audit/SYSTEM_MAP.md) | **Audit Tests:** [test_audit_scenarios.py](file:///c:/Users/DevTech/Desktop/Projects/pingota/audit/test_audit_scenarios.py)

---

## 1. Verdict

**NOT READY for real money or production customers.**

While the multi-tenant isolation, Fernet field encryption, Paystack HMAC verification, WireGuard router tunneling, and `limit-uptime` router enforcement are thoughtfully engineered, there are **4 Critical** and **6 High** blockers:

1. **Free Wi-Fi via forged M-Pesa callbacks:** `/payments/mpesa/callback/<isp_slug>/` has no URL secret token, no IP allowlist, and no server-side Daraja STK Query check — and `status.html` leaks `CheckoutRequestID` to the guest.
2. **Session hijacking & enumeration in `/reconcile/`:** `AccessGrant.objects.filter(id__icontains=clean_code)` and `Payment.objects.filter(raw_response__icontains=clean_code)` allow short substrings (e.g., `"254"`, `"a"`) to match arbitrary live grants and transfer them to the attacker's MAC.
3. **XSS / Open Redirect in captive portal:** `link-login-only` is not scheme-validated, allowing `javascript:` XSS or phishing redirects on `status.html` and `portal.js`.
4. **No router reboot recovery, no daily M-Pesa reconciliation, no staff audit trail, and MongoDB unique-index crash on blank `Router.install_token`.**

---

## 2. Findings Table

| ID | Severity | Area | Evidence | Impact | Fix | Effort |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **F-01** | **Critical** | M-Pesa Callback | `apps/billing/views.py:123-161`, `templates/portal/status.html:108` (`test_02` FAIL) | Anyone knowing `<isp_slug>` and `CheckoutRequestID` (which `status.html` prints publicly!) can POST a forged `ResultCode: 0` callback from any IP and activate free internet. | Add unguessable per-payment/per-ISP callback token in URL, remove `CheckoutRequestID` from `status.html`, and verify via `mpesa.query_stk_status()` before `settle_payment()`. | S |
| **F-02** | **Critical** | Portal Reconcile | `apps/web/portal_views.py:486-494, 580-602` | `raw_response__icontains=clean_code` and `id__icontains=clean_code` match common substrings (e.g. `"254"`, `"0"`, `"a"`), letting any guest hijack another user's live `AccessGrant` onto their MAC. | Require exact match on `reference`, `provider_reference` (receipt), or `support_code` (min 6 chars); remove `icontains` on `id` and `raw_response`; verify phone/ownership before MAC transfer. | S |
| **F-03** | **Critical** | Portal XSS / Redirect | `apps/web/portal_views.py:127-130, 679-715`, `static/js/portal.js:64`, `templates/portal/status.html:20` | Unvalidated `link-login-only` and `link-orig` query params allow `javascript:alert(...)` XSS or open redirects. | Validate `link-login-only` and `link-orig` to allow only `http://` or `https://` schemes (and private/router/portal hosts). | S |
| **F-04** | **Critical** | M-Pesa / DB | `apps/billing/models.py:32`, `apps/billing/service.py:36` | `Payment.provider_reference` has no `unique=True` constraint and is overwritten from `CheckoutRequestID` to `MpesaReceiptNumber`. No DB-level deduplication on `MpesaReceiptNumber` or `CheckoutRequestID`. | Store `checkout_request_id` and `mpesa_receipt` in dedicated `unique=True` (sparse/nullable) fields. | M |
| **F-05** | **High** | Data / MongoDB | `apps/tenants/models.py:146` (`test_14` initial ERROR) | `Router.install_token` is `unique=True, blank=True` (`null=False`). Creating 2+ routers without an `install_token` (e.g., via Django Admin) crashes MongoDB with `E11000 duplicate key: { install_token: "" }`. | Auto-generate `install_token` in `Router.save()` if blank, or use `null=True, default=None`. | S |
| **F-06** | **High** | Reliability | `core/scheduler.py:73-104`, `apps/network/provisioning.py` (`test_07` FAIL) | After a router reboot or power cut, if hotspot users are lost or out of sync, `tick()` does not restore active `AccessGrant`s with remaining time. | Add a periodic reconciliation pass comparing active DB grants against `/ip/hotspot/user/print` and re-adding missing users with `seconds_left`. | M |
| **F-07** | **High** | Staff Audit | `apps/web/admin_views.py:347-376, 513-551`, `apps/web/voucher_views.py:70-111` (`test_15` FAIL) | Staff voucher generation, package price edits, router edits, and team changes have no audit log; `extend_grant`/`revoke_grant` omit the acting `request.user`. | Add an `AuditLog` model (or record `actor` on `SessionEvent`) for all staff/owner mutations. | M |
| **F-08** | **High** | M-Pesa Rate Limit | `apps/web/portal_views.py:288-300`, `core/security.py:197` | STK rate limit (`3/300s`) keys on `ip + raw_phone`. Rotating IPs or formatting `0712...` vs `254712...` vs `+254712...` bypasses the per-phone STK spam limit. | Normalise phone to `2547XXXXXXXX` before hashing, and enforce a global per-phone limit independent of client IP. | S |
| **F-09** | **High** | Regulatory / Money | `apps/billing/mpesa.py:151-158`, `apps/billing/paystack.py:42` | Guest pass `stk_push()` and `paystack._secret_for()` fall back to platform credentials if ISP keys are missing/disabled, creating CBK PSP intermediary risk. | Remove platform-credential fallback from guest `Payment` flows; require ISP's own configured keys. | S |
| **F-10** | **High** | Billing / Renewal | `apps/network/provisioning.py:130-137` (`test_12` FAIL) | Early renewal on `subscription` packages creates a duplicate `AccessGrant` instead of extending `expires_at`, and upgrade/downgrade proration is not implemented. | Extend active subscription grants on renewal or implement explicit upgrade/downgrade credit calculation. | M |
| **F-11** | **Medium** | Router Security | `apps/network/onboarding.py:146-160` | Onboarding script does not restrict SSH/Winbox/WebFig/SNMP/BTest on WAN, does not enforce minimum RouterOS v7 version (`>=7.24.6` LT / `>=7.25.1` stable) in `router_report`, and uses `http-pap` + plaintext `8728`. | Add WAN input drop/service restrictions to onboarding script, reject/warn on vulnerable RouterOS versions in `router_report`, and prefer `api-ssl` (8729) or keep WireGuard mandatory. | M |
| **F-12** | **Medium** | App Security | `config/settings.py:31`, `apps/web/signup_views.py:65`, `apps/web/auth_views.py:57` | `DJANGO_SECRET_KEY` defaults to `"dev-only-change-me"` if unset; `signup_views.approve` and `PanelLogoutView` accept GET requests (CSRF/state change on GET). | Fail startup if `DJANGO_SECRET_KEY` is default when `DEBUG=False`; enforce `@require_POST` on `approve` and logout. | S |
| **F-13** | **Medium** | Operations | `core/scheduler.py`, `apps/billing/` | No automated background STK Query poller for stuck `pending` M-Pesa payments and no daily M-Pesa statement reconciliation job. | Add a background job to query Daraja for `pending` STK pushes >60s old and a daily reconciliation report/CSV import. | M |
| **F-14** | **Low** | App / Stability | `apps/web/admin_views.py:521-527` | `extend_grant` crashes with `AttributeError` if `grant.router` is `None`. | Guard `if not grant.router:` and return a user-friendly error message. | S |

*(Effort: S = <2 hours, M = 0.5–2 days)*

---

## 3. Scenario Results Table (Phase 3)

Existing suite: `157/157` tests PASS. Audit suite ([test_audit_scenarios.py](file:///c:/Users/DevTech/Desktop/Projects/pingota/audit/test_audit_scenarios.py)): **12 PASS, 4 FAIL** on MongoDB.

| # | Scenario | Status | Evidence & Notes |
| :- | :--- | :--- | :--- |
| 1 | Duplicate & concurrent callbacks | **PASS** | `test_01` passed (4 concurrent threads -> 1 `paid` payment, 1 `AccessGrant`, 1 `add_hotspot_user` call). |
| 2 | Forged callback rejected | **FAIL** | `test_02` failed: forged M-Pesa callback from `198.51.100.99` settled payment to `paid`. (Paystack webhook signature check PASSES in `apps/billing/tests.py`). |
| 3 | Paid, callback never arrives / late | **PASS** (Manual) / **NOT IMPLEMENTED** (Auto) | `test_03` passed via guest `/reconcile/` calling `query_stk_status()`. Automatic background STK Query polling is **NOT IMPLEMENTED**. |
| 4 | Cancelled / timeout / insufficient funds STK | **PASS** | `test_04` passed (`ResultCode` 1032, 1037, 1 -> `failed`, 0 grants). |
| 5 | Wrong amount / under / over / wrong account | **PASS** (Amount) / **NOT IMPLEMENTED** (C2B) | `test_05` passed (5 KES and 100 KES on 10 KES order held as `pending`). C2B Paybill account-number mismatch is **NOT IMPLEMENTED**. |
| 6 | Router offline during payment | **PASS** | `test_06` passed (`waiting for router` queued -> `retry_pending_grants()` activated). |
| 7 | Router reboot / power cut | **FAIL** | `test_07` failed: `tick()` does not restore missing active grants onto a rebooted router. |
| 8 | Billing server / internet down | **PASS** | `test_08` passed: `limit-uptime=<minutes>m` is set on RouterOS so router disconnects expired users autonomously. |
| 9 | Daraja down / token expired | **PASS** | `test_09` passed: returns HTTP 400 with clear user message and marks payment `failed`. |
| 10 | Crash between payment & activation | **PASS** | `test_10` passed: idempotent `settle_payment` + `retry_pending_grants` recovers with 1 grant and 60m duration. |
| 11 | Two people redeem one voucher | **PASS** | `test_11` passed: atomic `Voucher.objects.filter(state="unused").update(...)` allows only 1 winner. |
| 12 | Early renewal, upgrade, downgrade | **FAIL** | Hourly extension PASSES; `test_12` failed on subscription early renewal (creates duplicate grant). Upgrade/downgrade proration **NOT IMPLEMENTED**. |
| 13 | Timezone (`Africa/Nairobi`), midnight, month-end | **PASS** | `test_13` passed (`TIME_ZONE=Africa/Nairobi`, `USE_TZ=True`, rollover to Feb 1 00:45 EAT accurate). |
| 14 | Load: simultaneous payments, multi-router | **PASS** | `test_14` passed (20 simultaneous settlements across 2 routers; uncovered `install_token` blank unique bug F-05). |
| 15 | Staff abuse logged | **FAIL** | `test_15` failed: voucher generation and package price edits are not logged with acting user. |
| 16 | Backup & restore works | **PASS** (dumpdata) / **NOT VERIFIED** (prod mongodump) | `test_16` passed (`dumpdata` JSON export). Live Docker `mongodump`/`mongorestore` was not executed against a prod volume. |

---

## 4. Compliance & Kenyan Market Gaps (Phase 4)

### Regulatory (Verified 2026-12-05)
- **Communications Authority (CA):**
  - *External check:* CA requires MNSP (county-level) or ASP/NFP licensing, billing accuracy verification, and **at least 3 years** retention of billing records (calling/called number, timestamp, duration, amount, balance).
  - *Status:* **Partial.** Pingota stores `Payment` and `AccessGrant` indefinitely (no auto-purge), **but** has no CA-formatted CDR/billing export, no tariff-filing export, and no formal 3-year/5-year retention policy UI. Operator must obtain CA license outside the software.
- **Data Protection Act (ODPC):**
  - *External check:* Telecoms/ISPs are a **mandatory registration sector** regardless of turnover (< KES 5M exemption does not apply). Requires privacy notice, lawful basis/consent, data minimisation, deletion/anonymisation workflow, and **72-hour breach reporting** (48h for processors to controllers).
  - *Status:* **NOT IMPLEMENTED.** `Isp.terms_url` exists as an optional field, but there is no built-in privacy notice, no consent checkbox at checkout, no guest data deletion/anonymisation tool, and no breach-reporting workflow.
- **Tax (KRA — Excise Duty 15%, VAT 16%, eTIMS):**
  - *External check:* Internet data services attract **15% Excise Duty** + **16% VAT** (compounded), and KRA mandates **eTIMS** electronic invoicing.
  - *Status:* **NOT IMPLEMENTED.** Prices are tax-opaque (`Decimal`), with no tax breakdown, no VAT/PIN fields, and no eTIMS API integration.

### Kenyan Market Features
| Feature | Status | Notes |
| :--- | :--- | :--- |
| STK Push (Daraja) | **PASS** | Implemented per-ISP (`MpesaConfig`) and platform (`PlanPayment`). |
| Paybill C2B Auto-Reconciliation | **NOT IMPLEMENTED** | Only STK Push + manual `/reconcile/` lookup; no Daraja C2B Validation/Confirmation URLs. |
| Vouchers | **PASS** | Batch generation, 8-char unambiguous alphabet, printable 4-up sheet, voiding. |
| SMS Notifications | **NOT IMPLEMENTED** | Only `ntfy` push alerts for operator/platform events; no customer SMS receipts/expiry alerts. |
| Auto-Reconnect | **PASS** | `_hotspot_login_url` + `portal.js` auto-submits `link-login-only` after payment. |
| Self-Service Lost M-Pesa Code | **PASS** (with F-02 flaw) | `/portal/<slug>/reconcile/` supports receipt/reference lookup (needs F-02 fix). |
| Mobile-First Light Captive Portal | **PASS** | Server-rendered HTML, minimal JS, fast on low-end phones. |
| English & Swahili | **NOT IMPLEMENTED** | English (`en-ke`) only; no Swahili translation strings. |
| Reseller / Agent Support | **NOT IMPLEMENTED** | Only `owner`/`staff`/`readonly` per ISP; no commission/reseller wallet. |
| Offline Handling | **PASS** | `ProvisioningDeferred` queues paid grants and retries via scheduler; `limit-uptime` enforces expiry offline. |

---

## 5. Pricing Recommendation & Billing Maths (Phase 5)

### Model & Market Comparison (Verified 2026-12-05)
Pingota is built as a **multi-tenant SaaS** sold to ISP operators (`core/plans.py`):
- **Pingota Plans:** Starter **KES 500/mo** (1 router), Growth **KES 1,000/mo** (3 routers), Scale **KES 2,500/mo** (10 routers).
- **Kenyan Competitors:** Hotspot billing typically charges **3% of gross revenue** with **KES 500–1,000/mo minimum** (Bitwave, Jasiyo, Centranet, Centipid, VillageHub); VunaFlow charges **0% share + KES 500/router/mo**; PPPoE billing is **KES 15–25/active user/mo** (Pingota has no PPPoE).
- **Assessment:** Pingota's flat KES 500–2,500/mo is **highly competitive** for high-volume hotspot operators (saving them money above ~KES 17k–83k/mo revenue vs 3% share), **but** Scale at KES 2,500 for 10 routers (KES 250/router) leaves money on the table. Recommend **KES 500/router/mo** or keeping Starter (KES 500, 1 router), Growth (KES 1,200, 3 routers), Scale (KES 3,500, 10 routers) + optional PPPoE add-on (KES 15/user/mo).

### Unit Economics & Break-Even (Blended ARPU = KES 975/mo)
*Assumptions: 50% Starter (500) + 35% Growth (1,000) + 15% Scale (2,500) = KES 975 ARPU; VPS KES 2,500/mo (scales to KES 12,000/mo at 100 ops); Domain KES 125/mo; Gateway fee ~3% (KES 29/op); Support ~KES 250/op/mo at scale.*

| Operators | Monthly Revenue | Infra + Gateway + Domain | Support (est.) | Net Margin (Pre-Tax) |
| :--- | :--- | :--- | :--- | :--- |
| **5** | KES 4,875 | KES 2,770 | KES 1,250 | **+KES 855** (~18%) — *Infra break-even at ~3 operators* |
| **20** | KES 19,500 | KES 3,205 | KES 5,000 | **+KES 11,295** (~58%) |
| **100** | KES 97,500 | KES 15,025 | KES 25,000 | **+KES 57,475** (~59%) |

- **CBK Regulatory Flag:** Remove platform fallback in `mpesa.py:151` and `paystack.py:42`. If you ever collect end-user hotspot revenue into your own Paybill/Paystack and disburse to ISPs, consult a Kenyan fintech lawyer regarding **CBK PSP licensing** under the National Payment System Act.
- **End-User Packages & Maths:** Hourly, daily, weekly, and monthly plans are supported via `duration_minutes` (matching Safaricom Wi-Fi Zone benchmarks: KES 10/1h, KES 50/24h, KES 1,500/30d). `Payment.amount` snapshots `package.price` at checkout so price edits do not affect existing passes. M-Pesa enforces whole shillings (`to_integral_value()`).

---

## 6. Prioritized Fix Plan

1. **P0 (Immediate — Security Blockers):**
   - **F-01:** Add unguessable callback token to `/payments/mpesa/callback/<isp_slug>/<token>/`, remove `CheckoutRequestID` from `status.html`, and verify via `mpesa.query_stk_status()` before `settle_payment()`.
   - **F-02:** Remove `id__icontains` and `raw_response__icontains` from `portal_views.reconcile()`; require exact reference/receipt/support_code + ownership check.
   - **F-03:** Validate `link-login-only` and `link-orig` URL schemes (`http`/`https` only) in `portal_views.py`.
   - **F-09:** Remove platform credential fallback from guest `mpesa.stk_push()` and `paystack._secret_for()`.
2. **P1 (Before Paid Launch — Data & Reliability):**
   - **F-04 & F-05:** Add unique sparse/nullable fields for `checkout_request_id` and `mpesa_receipt` on `Payment`, and auto-generate `Router.install_token` in `save()`.
   - **F-06:** Add active-grant restore check in `core/scheduler.py` for rebooted routers.
   - **F-07:** Add `AuditLog` tracking `request.user` for all staff/owner actions (vouchers, packages, grants, settings).
   - **F-08:** Normalise phone numbers and enforce IP-independent per-phone STK rate limits.
   - **F-13:** Add background STK Query poller for stuck `pending` payments + daily M-Pesa reconciliation export.
3. **P2 (Hardening & Market Fit):**
   - **F-10, F-11, F-12, F-14:** Subscription renewal/upgrade handling, RouterOS WAN firewall hardening + version check in `router_report`, fail-fast `DJANGO_SECRET_KEY` check, `@require_POST` on `approve`/logout, Swahili i18n, and ODPC/KRA eTIMS compliance workflows.

---

## 7. What Could Not Be Verified & Needed From You

1. **Live/Exported RouterOS Config (`.rsc`):** No router `/export` was in the repo. RouterOS version (`>=7.25.1` / `>=7.24.6`), WAN service exposure (`ssh`, `winbox`, `www`, `snmp`), `ssh:-2` logs, `device-mode`, and unknown users/scripts are **NOT VERIFIED**. Please share a sanitized `/export` from a live or CHR test router.
2. **External Fact Updates (as of 2026-12-05):**
   - *RouterOS:* Latest v7 Long-Term is **7.24.7** (fixes CVE-2026-98432 from 7.24.6+); latest v7 Stable is **7.25.2** (fixes from 7.25.1+).
   - *Kenya Tax / CA / ODPC / Competitors:* Confirmed 15% Excise Duty, 16% VAT, eTIMS, 3-year CA billing retention, ODPC mandatory ISP registration + 72h breach reporting, Safaricom Wi-Fi Zone (KES 10/1h, 50/24h, 1,500/30d), and competitor rates (3% hotspot, KES 15–25/PPPoE user, KES 500–1,000 min).
3. **Production Deployment & Backups:** Live Dokploy, TunGuard, Daraja sandbox/prod credentials, and `mongodump`/`mongorestore` on the production volume were not tested.

**Waiting for your approval before making any code changes.**
