# Pingota

Hotspot and PPPoE billing and network control for MikroTik ISPs. An operator signs up, pastes one onboarding script into their MikroTik router, and starts selling internet access — prepaid Wi-Fi hotspot passes, monthly home/office PPPoE plans, or printed vouchers paid by M-Pesa or Card.

The panel is multi-tenant: one deployment serves many ISPs, and every login sees only its own routers, customers, and revenue.

---

## What it does

### For the ISP operator
- **Self-service router onboarding:** Add a router to get a TunGuard WireGuard peer, a restricted API user, and a single RouterOS 7 script. Works behind CGNAT, Starlink, or 4G/5G without port forwarding. Once connected, the onboarding script and credentials are hidden from the UI (with a **Regenerate credentials** option if needed).
- **Hotspot & PPPoE in one panel:**
  - **Hotspot:** Time-limited MikroTik hotspot users (`/ip/hotspot/user`) with `limit-uptime` enforced directly on the router.
  - **PPPoE:** Manage home/office PPPoE subscribers (`/admin/pppoe/`) provisioned via `/ppp/secret` and disconnected/expired automatically.
- **Drag-and-drop package builder:** Create Hotspot or PPPoE packages (hourly, daily, weekly, or monthly), drag to set their portal order, and optionally configure speed limits and Fair Use Policy (FUP) caps.
- **Live access & staff audit trail:** View active sessions, add time, disconnect or revoke passes, and track all staff mutations (package edits, voucher batches, grant changes, team/settings updates) with the acting user.
- **Vouchers:** Generate 1–500 unambiguous 8-character voucher codes, print 4-up cut sheets, and void unused codes.
- **Resilience & monitoring:** Samples router CPU, uptime, latency, and online counts every minute. Paid passes queue when a router is offline, pending M-Pesa STK pushes are polled in the background, and active Hotspot/PPPoE grants are restored if a router reboots after a power cut.

### For customers
- **Mobile-first captive portal (`/portal/<isp-slug>/`):** Sleek card layout on Pingota's navy/amber theme with a 2-column package grid, voucher login, M-Pesa STK Push / Card checkout, and self-service session reconnect using an M-Pesa receipt, voucher, or `PG-` support code.
- **2-step PPPoE renewal (`/portal/<isp-slug>/pppoe/`):** Existing PPPoE subscribers sign in with their username first to view their plan and pay — preventing accidental payments from walk-in guests.

### Add-ons, support, and quick help
- **Paid SMS add-on:** Platform-credit mode deducts the price per message part from a prepaid wallet topped up by Paystack or M-Pesa on the platform account; own-provider mode uses the ISP's Africa's Talking credentials. Sends are queued in a durable outbox, retried with backoff, refunded on failure, capped daily, and protected by a per-recipient rate limit. Provider keys are encrypted at rest and masked after saving.
- **Support desk:** ISPs open tickets with an optional screenshot and an automatically attached context pack (plan, routers, recent errors, last payment, never keys or passwords). The platform inbox supports filters, canned replies, internal notes, assignment, and a 30-minute read-only "View as tenant" session that is audited. Phone visibility is per-ticket and opt-in.
- **Quick help assistant:** Server-side chat that answers from a versioned guide and read-only, tenant-scoped tools (network overview, account/plan, routers, errors and recent activity, live passes, customers, packages, vouchers, payment lookup, revenue with provider/settlement splits, SMS balance and history, support activity, announcements, notification budget). Data questions pre-run the matching tool, and every currency amount in a reply is audited against the checked figures — an invented total is replaced with the real ones. It masks phones and secrets, resists prompt injection, enforces per-user rate limits and a daily tenant token budget, and offers "Open a ticket with this conversation" when it cannot help. Global and per-tenant kill switches live under `/platform/ai/`.
- **Times:** everything is stored and compared in UTC; the panel, portal, tickets, SMS, and assistant show Africa/Nairobi (EAT) via `core/times.py`, daily windows reset at midnight EAT, and Daraja STK timestamps use Kenyan time. The container `TZ` follows `TIME_ZONE` so logs agree with the panel.

---

## How the money & pricing work

### Customer payments (`Payment`)
| Method | Settlement | Behavior |
| --- | --- | --- |
| **M-Pesa (Daraja STK)** | ISP's own Till/Paybill first, or platform till fallback | Uses per-payment unguessable callback tokens + server-side STK Query verification and unique DB constraints on `checkout_request_id` and `mpesa_receipt` |
| **Card / Mobile Money (Paystack)** | ISP's own key/subaccount first, or platform account fallback | Verifies HMAC webhook signatures and re-confirms amount/currency via `/transaction/verify/` |

The **Revenue** page (`/admin/revenue/`) separates 30-day totals between **Your account** and **Platform account** so operators always see what settled directly vs. what was collected on the platform.

### Hosting plan (`PlanPayment`)
Pingota uses one **Standard** earnings-based plan with unlimited routers:
- **KES 200** monthly minimum
- **2%** of settled hotspot revenue
- **KES 20** per active PPPoE subscriber per month

---

## Stack

- **Python / Django** (`django-mongodb-backend`, Gunicorn, WhiteNoise, `httpx`, `cryptography`, `redis`)
- **Database:** MongoDB 7 by default (SQLite for local dev, PostgreSQL optional via `DATABASE_URL`)
- **Cache:** Redis 7 in Docker Compose (`LocMemCache` fallback locally)
- **MikroTik Control:** Purpose-built Python RouterOS API client (`apps/network/mikrotik.py`) over **TunGuard** WireGuard tunnels (`10.70.0.0/16`)
- **Frontend:** Server-rendered Django templates and static CSS/JS (no Node/SPA build step)

---

## Quick start (Docker Compose / Dokploy)

Configure TunGuard on the Docker host as described in [docs/INSTALLATION.md](docs/INSTALLATION.md):

```bash
cp .env.example .env          # set DJANGO_SECRET_KEY, FIELD_ENCRYPTION_KEY, and TunGuard settings
docker compose up -d --build
```

| Surface | URL |
| --- | --- |
| Marketing & Pricing | `/`, `/pricing/`, `/docs/`, `/signup/` |
| Platform Owner Admin | `/django-admin/` (accounts without an ISP `Membership`) |
| ISP Operator Panel | `/admin/` (Owner, Staff, Read-only roles) |
| Hotspot Captive Portal | `/portal/<isp-slug>/` |
| PPPoE Renewal Portal | `/portal/<isp-slug>/pppoe/` |

---

## Local development & demo

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate  |  Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_demo
python manage.py runserver
```

Demo operator login: `/admin/login/` (`operator` / `changeme123`), portal: `/portal/demo-hotspot/`.

---

## Tests

```bash
python manage.py test apps.billing apps.network apps.web audit.test_audit_scenarios audit.test_pppoe_and_pricing -v 2
```

Covers idempotent/concurrent payment callbacks, forged callback rejection, amount mismatch handling, offline router queuing, reboot user restoration, voucher concurrency, FUP enforcement, staff audit logging, PPPoE provisioning & 2-step renewal, and earnings-based billing calculations.

---

## Security highlights

- **Fernet field encryption** (`FIELD_ENCRYPTION_KEY`) for stored router API passwords, WireGuard private keys, M-Pesa keys, and Paystack secrets.
- **Rate limiting & brute-force lockouts** (`core/security.py`) scoped by client IP (proxy-aware for Traefik/Docker/Cloudflare via `get_client_ip`) plus IP-independent normalised phone throttling for M-Pesa STK prompts.
- **Strict tenant isolation** via `Membership.isp` on every panel query and `PlatformAdminGuardMiddleware`.
- **Production guards:** Fails startup if `DJANGO_SECRET_KEY` is left at its dev default with `DEBUG=false`; enforces `X-Frame-Options: DENY`, CSP, HSTS, and `no-store` on private/portal routes.

---

## Repository layout

```text
config/          Django settings, URLs, WSGI, security & tenant-guard middleware
core/            UUIDModel, Fernet crypto, earnings-based plans, background scheduler, rate-limit/lockout security
apps/accounts/   Operator memberships, auth backend, self-service ISP signup
apps/tenants/    Isp, Router + onboarding state, MpesaConfig, PaystackConfig, SubscriptionPlan
apps/network/    Package (Hotspot/PPPoE), Customer, AccessGrant, Voucher, FUP, RouterOS API client
apps/billing/    Payment, PlanPayment, WebhookEvent, Daraja STK, Paystack, settlement service
apps/web/        Marketing, captive & PPPoE portals, operator panel, team, vouchers, onboarding views
templates/       Server-rendered HTML (marketing, admin panel, portal)
static/          CSS (app.css) and JS (portal.js, ui.js, plan-status.js)
docs/            Installation and usage guides
audit/           System map, security/reliability audit report, and automated scenario test suites
```

---

## Licence

MIT.

## Inspiration

Pingota was inspired by Frost-bit-star's [M-Pesa Based WiFi Billing System](https://github.com/Frost-bit-star/mpesa-based-wifi-billing).
