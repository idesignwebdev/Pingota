# AGENTS.md — binding rules for Pingota

Read this before changing anything. It is the contract for this repository.

## What this is

Multi-tenant hotspot and PPPoE billing for MikroTik ISPs. An operator signs up,
pastes one onboarding script into a router, and sells prepaid Wi-Fi passes,
monthly PPPoE plans, or printed vouchers paid by M-Pesa or card.

One deployment serves many ISPs. Every login sees only its own routers,
customers, payments and revenue. There is a marketing site, an operator panel, a
platform console, a customer portal, and a support desk in the same project.

## Run it

```bash
python -m venv .venv && .venv\Scripts\activate      # Windows
pip install -r requirements.txt
cp .env.example .env                                 # fill the required keys
python manage.py migrate
python manage.py test                                # test suite
python manage.py runserver 8000
```

Docker path: `docker compose up -d --build`. Health check is `/healthz/`.
MongoDB, Postgres and SQLite are all supported (see `config/settings.py`).

## Where things live

| Path                        | Purpose                                                            |
| --------------------------- | ------------------------------------------------------------------ |
| `config/`                   | settings, URLs, middleware                                         |
| `core/`                     | plans, crypto, mailer, SMS, scheduler, `times.py`, security        |
| `apps/accounts/`            | operator logins, roles, signup                                     |
| `apps/tenants/`             | ISP records, plans, wallets, add-on entitlements                   |
| `apps/network/`             | routers, tunnels, MikroTik calls, health sampling                   |
| `apps/billing/`             | packages, grants, payments, vouchers, portal checkout              |
| `apps/helpdesk/`            | tickets, portal chat, public enquiries                             |
| `apps/assistant/`           | quick help: guide, tools, prompt                                   |
| `apps/web/`                 | every view: marketing, panel, portal, platform console             |
| `apps/addons/`              | SMS add-on and provider credentials                                |
| `templates/`                | `marketing/`, `admin/` (operator panel), `portal/`, `emails/`        |
| `static/css/app.css`        | the only stylesheet for panel, portal and marketing                |

## Architecture rules (non-negotiable)

1. **Tenant isolation.** Every query that returns ISP data is scoped to the
   signed-in ISP. A platform console view is the only place that crosses tenants,
   and it must be audited.
2. **Payment is verified server-side.** A callback, redirect or poll is a hint;
   the gateway is asked to confirm before a grant is provisioned. A duplicate
   callback must never open access twice.
3. **The router is the truth for live state.** Router-side limits are what cut a
   customer off; the panel reconciles towards the router, never the reverse.
4. **Secrets are encrypted at rest** (`core/crypto.py`) and shown masked. Never
   log a key, password, full phone number or receipt where a masked value will
   do. Never commit `.env`.
5. **Money is `Decimal`.** No floats in totals, fees or wallet balances.
6. **Times are stored in UTC** and displayed in Africa/Nairobi through
   `core/times.py`. Do not format timestamps ad hoc in templates.
7. **Every staff or platform action is audited** with the acting user. Adding a
   mutating view means adding an audit entry.
8. **Never swallow an error.** No empty `except`, no disabled tests. Log the
   technical detail; show the user one plain sentence and the next action.
9. **Background work is idempotent.** The scheduler retries; every retried job
   must be safe to run twice.

## UI rules

- One stylesheet (`static/css/app.css`). Use its variables; do not introduce new
  hex colours, gradients, glows or shadows outside the existing set.
- Navy and amber are the only accents. Status colour comes from the badge
  classes, not from hand-picked hues.
- Every interactive element needs hover, focus-visible, loading, disabled, empty
  and error states.
- Buttons name the action. A destructive action says what it removes.
- One lead element per screen. Do not stack two headings that say the same thing.

## Copy rules (the part that keeps getting broken)

Zero UI copy slop. This is a hard ban, not a preference.

- **No subtitles that restate a heading.** If the heading says "Pair a device",
  do not add "Choose where it will be used and what it will do."
- **No instructions for the control directly below them.** A "Record the code"
  button does not need a sentence above it explaining that the code will be
  recorded.
- **No post-fix or reassurance copy.** Never explain that a feature works, that
  it survived a change, that nothing was lost, or that state is kept. Examples
  that were removed and must not return: "works even when…", "stays recorded",
  "kept for attribution", "managed automatically", "no money moves", "nothing
  else is kept", "Your data is still here and nothing was deleted".
- **No internal mechanism exposition.** How state is versioned, retried,
  ordered or stored is not user-facing copy.
- **No generic "contact support" filler** in inline copy or error messages. One
  real contact link is fine on a page where the user is otherwise stuck.
- **No vague save confirmations.** "Saved" alone is not an answer. State the
  effect and, if there is a delay, the timing: "Announcement scheduled for 24
  Dec 09:00. It sends when that time arrives." or "Draft saved. Nothing sends
  until you publish or schedule it." That is effect, not reassurance.
- **Errors name the cause and the next action in plain words.** No HTTP status,
  no exception class, no "Something went wrong". For example: "This router
  could not be found. Reload the page and try again."
- **Labels carry no vendor or explanatory parenthetical** when the field is
  already clear: "Own provider", not "Own provider (your Africa's Talking
  account)".
- **Placeholders hint at the value, they do not teach the control.** `Your
  reply...`, not `Answer the ISP. Ctrl+Enter sends.`
- **No cross-reference to another part of the screen.** `Configure your own SMS
  provider.`, not `Only used when the mode above is Own provider.` If a field
  needs the sentence, it needs the words, not a pointer.
- **No "nothing is charged" / "we do not charge for this" reassurance.** A fee
  statement belongs where money actually moves, or on pricing.
- **No delivery-mechanism notes.** `Replies show on the ISP ticket and go by
  email. SMS only with the add-on and a contact number.` was deleted: the reply
  sends, and the panel shows what happened.
- **The footer is the shop name and the year.** No support hours, no licence
  line, no second contact address.
- **Empty states name the next action, not the mechanism.**

Keep only:

- The consequence of a destructive action: what is deleted, that it cannot be
  undone.
- Validation and error text: what failed and what to change.
- Legal, tax and money-direction statements that carry liability.
- Format or constraint help the label cannot carry.
- Real counts, totals, dates and prices.

Judgement rule: read the sentence together with the heading and the button. If it
repeats them, delete it. If it only reassures, delete it. If removing it would
let the user cause irreversible harm, keep one short sentence about that harm.

When copy is genuinely needed, write the shortest string that lets the user act
correctly. Do not add a sentence to justify a change you just made; that is the
same mistake in a new place.

Marketing pages are held to the same rule. A feature card is a title plus at
most one short line. No puffed claims ("instantly", "automatically"), no
repeated trial or "no card" mentions on the same page.

## Before you finish

Run `python manage.py check` and `python manage.py test`, and report the real
result. Then answer:

- Tenant scoping preserved on every changed query
- No secret, key or full phone number in a log, template or test fixture
- Times via `core/times.py`; money as `Decimal`
- Mutations audited
- Copy passes the judgement rule above; nothing added to explain the change
- Six states checked on any new interactive element: hover, focus-visible,
  loading, disabled, empty, error
- No new colour, font or gradient outside `static/css/app.css`
