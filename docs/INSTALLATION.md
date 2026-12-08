# Installation

Three things get a network selling access: this server running, a router that dials in, and a payment
account. Each is independent, so you can test the first two before touching payments.

---

## 1. Deploy the server

### Option A — Dokploy (recommended)

1. Create a project, choose **Compose**, and point it at this repository. Compose path:
   `docker-compose.yml`.
2. Add the environment variables from `.env.example`. Generate the two required secrets:

   ```bash
   python -c "import secrets; print(secrets.token_urlsafe(50))"                                  # DJANGO_SECRET_KEY
   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"     # FIELD_ENCRYPTION_KEY
   ```

3. Set `PUBLIC_BASE_URL` to your domain, and `ROUTER_TUNNEL_HOST` to the hostname routers will dial
   (must resolve publicly — see step 3).
4. Attach a domain to the `web` service on port **8000**, enable HTTPS.
5. Deploy. The entrypoint runs migrations, collects static files, creates the platform owner from
   `ADMIN_USERNAME`/`ADMIN_PASSWORD`, then starts Gunicorn.

Health check: `GET /healthz/` returns `ok`.

> **Changing `FIELD_ENCRYPTION_KEY` later** makes every stored router password and payment secret
> undecryptable. Rotate it only by re-entering those secrets in the panel.

### Option B — Docker on one box

```bash
cp .env.example .env      # fill in the two secrets and PUBLIC_BASE_URL
docker compose up -d --build
```

Put Caddy or nginx in front for TLS, or set `COOKIE_SECURE=false` only for local testing.

### Option C — no Docker (laptop or a single VPS)

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env                              # set the two secrets
python manage.py migrate
python manage.py bootstrap                        # creates the platform owner
python manage.py runserver
```

For production without Docker, run `python manage.py collectstatic` once, then Gunicorn:

```bash
gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 --threads 4
```

The sweeper (expiry, FUP, health sampling) starts inside the web process. To run it separately
instead, set `RUN_SCHEDULER=false` on the web service and run `python manage.py tick` from cron
every 30 seconds.

---

## 2. Route requests

`web` listens on 8000 and serves everything: marketing, capture page, panel, webhooks. Your reverse
proxy must:

- pass `X-Forwarded-Proto` so Django knows the request is HTTPS;
- **not** cache `/portal/`, `/admin/` or `/payments/`;
- allow public access to `/portal/`, `/payments/`, `/routers/<token>/report/` and `/signup/`. The
  router report endpoint is token-authenticated, not session-authenticated.

---

## 3. Install TunGuard on the Docker host

Pingota calls TunGuard's API to register each router and sends the router's WireGuard traffic to
TunGuard. Run TunGuard as a Linux service on the same VPS that runs Dokploy; keep Pingota in the
Dokploy Compose deployment. TunGuard's supported setup is its Linux binary, not another Compose
service. Install it using the [official TunGuard guide](https://tunguard.github.io/docs/) and
[installer](https://github.com/TunGuard/tanguard-binary).

Set these environment variables on the TunGuard `tanguard` systemd service (for example, with
`sudo systemctl edit tanguard`), then restart it:

```ini
[Service]
Environment="WG_ADDRESS=10.70.0.1/16"
Environment="WG_SUBNET=10.70.0.0/16"
Environment="WG_LISTEN_PORT=13231"
Environment="API_LISTEN=:9000"
```

```bash
sudo systemctl daemon-reload
sudo systemctl restart tanguard
sudo systemctl status tanguard
```

Change the default TunGuard dashboard login on first sign-in. In **Settings → API Key**, create an
API key. Pingota uses this key for the peer add/remove API calls.

### Network and subnet

Keep the defaults below unless you have a reason to change them. The subnet is an ordinary private
IPv4 CIDR, but it must be the **same pool in TunGuard and Pingota**, and it must not overlap the
VPS's LAN, the Docker networks, or networks behind the customer routers. `/16` provides roughly
65,000 usable addresses; `.1` is reserved for TunGuard and Pingota assigns the remaining addresses
to routers. The prefix can be changed (for example to `/24` for about 250 routers), but change all
three subnet values together and leave `.1` for the server. The routers' own hotspot/LAN subnet is
separate and may be different for each site; it should not overlap this tunnel pool.

Open **UDP 13231** on the VPS firewall/security group for router connections. Do not expose TunGuard's
**TCP 9000** API/dashboard to the public internet. Pingota's container reaches it through the Docker
host gateway configured in Compose.

Set these variables in Pingota's Dokploy environment:

```dotenv
ROUTER_TUNNEL_HOST=vpn.yourdomain.example
ROUTER_TUNNEL_PORT=13231
ROUTER_TUNNEL_SUBNET=10.70.0.0/16
TUNGARD_API_URL=http://host.docker.internal:9000
TUNGARD_API_KEY=<key from TunGuard Settings → API Key>
```

Also set `PUBLIC_BASE_URL` to Pingota's HTTPS URL, and set `MONGODB_URI` to a MongoDB address
reachable **from the Pingota container**. `localhost` inside that container means the container
itself; use the Compose service name for bundled Mongo (`mongodb://mongo:27017`) or a host-reachable
address for Mongo running elsewhere.

For router management to work end to end, the host and Docker network must pass traffic to the
tunnel subnet, and Pingota must be able to reach connected routers over TCP **8728**. The router
onboarding script configures the corresponding tunnel address and allows the API only from
TunGuard's `.1` address.

### Email (SMTP)

Pingota sends transactional mail for:

| Event | To |
| --- | --- |
| ISP self-service signup | confirmation link to the operator (click to activate) |
| New ISP signup | notice to `OPERATOR_ALERT_EMAIL` (platform inbox) |
| Router goes offline | the ISP's alert email plus its owner logins |
| Hosting plan paid | payment receipt to the ISP |
| Security lockout | ntfy only (push) |

Signup is fully self-service: there is **no moderator step**. The tenant, its
portal and its 24-hour trial are created when the form is submitted, and the
login starts working when the operator opens the emailed confirmation link
(valid 48 hours). Unconfirmed logins cannot sign in; they can request a fresh
link from the sign-in page. **Email is therefore required** for self-service
signup — with `EMAIL_HOST` unset, confirmation links only print to the log.

Set these variables in the Dokploy environment (or `.env`):

```dotenv
EMAIL_HOST=smtp.yourprovider.example
EMAIL_PORT=587
EMAIL_HOST_USER=no-reply@yourdomain.example
EMAIL_HOST_PASSWORD=<smtp password or app password>
EMAIL_USE_TLS=true
DEFAULT_FROM_EMAIL=Pingota <no-reply@pingota.co.ke>
OPERATOR_ALERT_EMAIL=you@yourdomain.example
```

Tips:

- **Verify the sender domain** (SPF and DKIM) with your mail provider, or Gmail and Outlook will
  bin the mail. The `DEFAULT_FROM_EMAIL` domain must be the one you verified.
- **Use an off-network alert address.** Each ISP can set an *Alert email* in **Settings → Network
  details** (for example a Gmail address). If the alert email lives in the ISP's own mail server on
  the router that went down, the outage silences its own alert. When the field is blank Pingota
  emails the *owner* logins of the ISP instead.
- **Startup notice is one per outage.** A router is only reported after two consecutive failed
  health checks, and only when it *was* online, so a single blip never sends mail. Recovery is
  reflected in the panel, not emailed.
- **Leave `EMAIL_HOST` blank** to print messages to the container log (development only). Mail runs
  in a small background thread pool and can never block a request or the scheduler; failures are
  logged, never raised.

---

## 4. Add a router

1. In the panel go to **Network → Add router**, name it after the place it serves.
2. Open the router page and press **Copy** on the script.
3. On the router: WinBox → **New Terminal** (or SSH), paste the whole block, press Enter.
4. Within about ten seconds the page changes from *Waiting for install* to **Connected**, showing the
   RouterOS version and board name.

Before showing the script, Pingota registers the router's public key and tunnel address with TunGuard.
The script then installs the matching private key and:

| Line | Purpose |
| --- | --- |
| `/interface/wireguard/add` | Creates the tunnel interface with its registered private key |
| `/ip/address/add` | Assigns the router's unique tunnel address |
| `/interface/wireguard/peers/add` | Points at the TunGuard server key and public endpoint |
| `/user/group/add` + `/user/add` | API user limited to `read,write,api,test`; no reboot, no policy, no sensitive |
| `/ip/service/set api address=…/32` | API port reachable only from Pingota's tunnel address |
| `/ip/firewall/filter/add …` | Explicit accept for port 8728 from Pingota's tunnel address |
| `/ip hotspot/…` | Captive portal on the guest bridge (see below) |
| `/tool/fetch …report/` | Tells the panel the install worked |

Safe to paste twice: the tunnel, user and portal are replaced, not duplicated. Guests online at that
moment are dropped and must sign in again.

### Captive portal

The install script builds the portal, so there is nothing to create by hand. It runs on the guest
bridge you type into **Add router** (default `bridge` — the bridge that carries your Wi-Fi, not the
uplink) and adds:

| Line | Purpose |
| --- | --- |
| `/ip hotspot/profile/add` | Hotspot profile `pingota`, `login-by=mac,cookie,http-chap,http-pap` |
| `/ip hotspot/add` | Hotspot server `pingota-hs` on the guest bridge |
| `/ip hotspot/walled-garden/add` | Panel host and Paystack, so guests can reach the page and pay while still offline |
| `/tool/fetch … /hotspot/login.html` | Replaces MikroTik's login page with one that redirects to the portal |

That login page comes from `/portal/<isp-slug>/hotspot/login.html` and forwards the guest to
`/portal/<isp-slug>/?mac=$(mac)&link-login-only=$(link-login-only)`. Without `?mac=` the portal shows
prices but leaves the buy buttons disabled, which is how a page opened outside the hotspot is
treated.

If the bridge name is wrong, the hotspot line answers `input does not match any value of interface`
and the rest of the block still applies. Fix the name (regenerate credentials in the panel, then
paste again) and check:

```
/ip hotspot print
/file print where name~"hotspot"
```

Once a pass is paid, the status page sends the device to the router's `link-login-only` URL with the
hotspot user the panel created, so the guest lands online without retyping anything.

Bandwidth profiles

Passes name a hotspot profile. Create them once on the router:

```
/ip hotspot user profile add name=hsprof1 rate-limit=2M/2M shared-users=1
/ip hotspot user profile add name=fup-slow rate-limit=256k/128k
```

If a package's FUP names `fup-slow`, capped devices are moved to it. Otherwise Pingota falls back to
the router's default profile.

---

## 5. Create the first ISP account

The `ADMIN_*` account is the **platform owner**: it has no network attached, so `/admin/` returns 404
by design and `/django-admin/` shows signup requests.

**Self-service** — an ISP fills `/signup/` with a network name, email, phone, and password. The
account is created immediately: the ISP, its owner login, the portal at `/portal/<slug>/`, and a
confirmation email. The 24-hour trial clock starts when the operator opens the confirmation link.
The platform owner gets an alert and sees the new tenant in `/django-admin/tenants/isp/` — nothing
needs approving.

**Pending request** — a request that was left unapproved (for example, created before self-service
signup was enabled) can still be approved from `/django-admin/accounts/signuprequest/`. That creates
the ISP and a temporary password, shown once.

**Direct** — in `/django-admin/tenants/isp/`, add an ISP, then add a `Membership` pointing at any
existing user.

Passwords are changed by the operator at `/admin/password-change/`.

---

## 6. Payments

Nothing is charged until an ISP adds their own keys. Open **Settings** in the panel:

- **Paystack** — secret key, public key, optional subaccount code. Paste the webhook URL shown into
  the Paystack dashboard (Settings → API Keys & Webhooks).
- **M-Pesa** — shortcode, consumer key/secret, Lipa na M-Pesa passkey, plus the callback URL shown.

Both are stored encrypted and never rendered back. Full flow and testing instructions:
[docs/USAGE.md](USAGE.md#payments).

---

## 7. Backups and upgrades

```bash
# Mongo
docker compose exec mongo mongodump --db pingota --archive > pingota-$(date +%F).archive

# Restore
docker compose exec -T mongo mongorestore --archive < pingota-2026-11-08.archive
```

Upgrade: pull the new image, `docker compose up -d`. The entrypoint migrates automatically. Take a
dump first — migrations are forward-only.
