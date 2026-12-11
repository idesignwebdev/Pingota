# Pingota quick-help guide

## What Pingota does

Pingota is hotspot billing and network control for Kenyan ISPs. Each ISP gets its own panel at its own web address. Customers see a captive portal, choose a package, pay with M-Pesa or a voucher, and the router opens access.

The panel is split into Overview, Live access, Network, Customers, PPPoE, Packages, Revenue, Vouchers, Customer chat, Notifications, Help, Team, and Settings. Owners see every section. Staff and technicians share most operational sections; only owners change billing keys, plans, team, and add-on or email settings. Resellers see only the routers assigned to them. Read-only members can look but not change anything.

## Times and time zones

Pingota stores every moment in UTC internally, and shows every panel, portal, ticket, and SMS time in Nairobi time (Africa/Nairobi, EAT, UTC+3). A server dashboard outside Pingota that shows UTC (for example 14:06 UTC) is showing the same instant as 17:06 EAT in Pingota; it is not a three-hour error. Never subtract three hours from a Pingota time. Daily things — "today's revenue", notification budgets, SMS daily caps — reset at midnight Nairobi time. Passes and grants end at the exact instant shown as "Ends" in Live access and on the portal pass page, in Nairobi time.

## Routers and onboarding

A router is added in Network. Pingota generates a tunnel identity, an API user, and one install command. Paste that command into the MikroTik terminal. The router dials out to Pingota, so a router behind CGNAT does not need port forwarding. A router shows Online only after it reports back that the generated configuration was applied, and the panel health combines the install state with the latest check: Waiting for install, Online, Last check failed, Disabled, Suspended, or Not checked.

Each router has a detail page (Network, then the router name) with its last-seen time, RouterOS version and board, uptime, active users, CPU and RAM snapshot, and WAN traffic since the last snapshot. Owners and technicians can run router actions there: test the connection, enable or disable the hotspot, kick all users, reboot, suspend with a maintenance notice, refetch the portal login page, update RouterOS firmware, push a config template (a backup of the current config is exported first and can be rolled back to), regenerate the install command, and set the router's site name and GPS location for the Network map. Actions run in the background and their result is shown on the same page.

If a router is offline, check its power, WAN link, and whether the install command was pasted in full — in that order, before changing settings. The last error from a router appears in Network and in the site event log, and Quick Help can list recent errors and recent router actions. Do not paste router passwords, API keys, or private keys into a ticket or into Quick Help; support can see router status without them.

## Live access and passes

Live access lists every pass that is active right now, soonest to expire first, with its package, router, support code, and time left. From there staff can extend a pass by minutes or revoke it, and disconnect a device. A pass bought on the portal carries a support code (PG-…) the customer can use on the reconcile page to move the pass to a new device, subject to the package device limit: extra devices are recorded against the same pass rather than buying again. Hotspot passes are enforced on the router with a limit-uptime, and the server sweeper removes them when they end; if a router is offline at expiry, the pass is removed when the router next answers.

## PPPoE subscribers

PPPoE is for named subscribers instead of walk-in hotspot guests. Create the subscriber in PPPoE with a username, (optional) password and phone, a PPPoE package, and a router. The customer signs in with that username on the portal before paying, so a guest cannot pay for someone else's line. A PPPoE package has a device limit of one. The PPPoE page shows each subscriber's live or latest pass and expiry.

## Packages

Packages live under Packages. A package is either hotspot or PPPoE, hourly or subscription, with a price in the network currency and a duration entered in minutes, hours, or days. Optional limits: download/upload speed caps in kbps, a data cap in MB with a fair-use action when it is reached (throttle to a slower profile or block until a new package is bought), and a device limit from 1 to 20 for hotspot packages. Inactive packages are hidden from the portal but kept for history; drag order decides the order customers see.

Create the package before printing vouchers or sharing the captive portal, because customers cannot buy a package that does not exist.

## Customers

Customers lists every device (by MAC) and PPPoE subscriber (by username) on the network with first and last seen dates, the live or latest pass, the latest payment, and total paid. Search matches a MAC, phone, PPPoE username, support code, voucher code, or payment reference. Phone numbers are visible to staff in the panel but stay masked in Quick Help and in tickets unless the owner grants phone access for that ticket.

## Vouchers

Vouchers are generated under Vouchers in batches with a batch label such as a site and month. A batch can be printed as a sheet (with an optional expiry date after which unused codes stop working) or codes can be sent to a customer by SMS from Customer chat. A voucher is single-use: it is claimed atomically when redeemed, voiding a code stops it working, and a claim interrupted mid-way is recovered by the sweeper. If a customer says a voucher did not arrive, resend it from Customer chat or check the voucher state before generating a replacement; never tell a customer a code someone else holds.

## Payments and M-Pesa

Revenue shows settled payments and failed attempts, with a 30-day chart, totals split by settlement (money that landed in the ISP's own till or Paystack subaccount versus money collected by the platform account), search by receipt, reference, phone, or MAC, and the current hosting-plan bill. A payment is created before the customer is sent to M-Pesa STK Push or Paystack; the provider callback is the only thing that settles a payment, and callbacks arrive in UTC on the server but are shown in Nairobi time. A callback can arrive late; waiting two minutes and checking Revenue again is safer than re-activating a pass manually. Customer chat has a "Check M-Pesa" action that asks Daraja for the STK status and can settle from a confirmed result.

Each ISP can use its own M-Pesa till (Settings > M-Pesa: shortcode, consumer key/secret, passkey) or its own Paystack account/subaccount (Settings > Paystack), or have guest sales collected on the platform account. Owner account keys are saved in Settings, encrypted at rest, and masked after saving. Never share consumer secrets, passkeys, or API keys in a ticket or with the assistant. M-Pesa STK passwords are generated against Kenyan time; if prompts are rejected while card payments work, suspect the credentials first, then open a ticket.

If a customer paid but access did not open, search Revenue by the M-Pesa receipt or customer phone, or check the payment in Customer chat. Only re-activate after confirming the payment is settled.

## Revenue figures and the hosting plan bill

Revenue totals quoted by Quick Help come from the revenue tool: today means since midnight Nairobi time; last 24 hours, 7 days, and 30 days are rolling windows; all time is every settled payment. Totals are grouped by currency (normally KES) and, for the last 30 days, split by provider, by settlement (ISP account vs platform account), and by hotspot vs PPPoE — those splits are real fields, not guesses. The amount Pingota charges the ISP each month is shown on Revenue: a KES 200 minimum, or the metered fee if higher (2% of settled hotspot revenue plus KES 20 per active PPPoE subscriber), whichever is larger. A pending payment is not yet revenue and not yet a failure.

## Trial and hosting plan

A new network starts on a 24-hour trial. When the trial or a paid plan ends, the panel, portal, and router access pause (routers are no longer checked and passes are not provisioned) until a plan is bought; the plan checkout pages stay reachable so the network can pay its way back in. A monthly plan adds 30 days and a yearly plan 365 days from the current end date, paid by Paystack or by M-Pesa STK Push to the platform till. The plan status page polls until the callback settles. Quick Help can read the trial/plan end dates, days left, and last plan payment for the signed-in network.

## SMS add-on

SMS is a paid add-on enabled by the owner under Notifications (it lives on the same page as the notification budget). There are two modes:

- Platform credits: Pingota sends the message and deducts the price per message part from the prepaid wallet. Top up the wallet by M-Pesa from the same page. A failed send is refunded to the wallet.
- Own provider: the ISP saves its own provider account — Africa's Talking, TextSMS, Mobitech, Zettatel, or a custom webhook — with its username/API key and approved sender ID. Pingota does not charge per message in this mode.

The API key is encrypted and masked after saving. "Send test SMS" uses the network support phone and does not charge the wallet. A message is split into parts by length and encoding; a long message costs more than one part. Each network has a sender ID and a daily cap. If SMS is locked, enable the add-on or top up the wallet; if the wallet balance is below the cost of one message, the send is refused before it is queued. Every send, failure, refund, and wallet transaction is listed under Notifications, and Quick Help can summarise recent sends and failures without ever showing the provider key or full numbers.

## Notifications, budget, and own email

Mail and SMS traffic each network triggers (payment confirmations, voucher resends, chat fallbacks) shares one daily budget per network: a per-network daily cap, a per-recipient daily cap, and a platform hourly cap for email, all reset at midnight Nairobi time. Notices Pingota sends in its own right — announcements, support replies, signup and hosting receipts, router alerts — do not use that per-network budget; they only count toward the per-recipient and platform hourly caps. Confirmation codes and password resets still go through when the budget is exhausted; bulk mail is held back first. An owner can instead connect their own SMTP provider under Notifications: save host, port, TLS mode, and credentials, send a test, confirm ownership from the from-address, and only then enable it. Changing any credential resets the test and confirmation. If the own provider turns unhealthy, mail stops or falls back to the platform only if that option is on. The network alert email in Settings > brand is where router outage and payment notices go; set it to an address off your own network so an outage does not silence the alert.

## Customer chat (portal support inbox)

Guests can open a support chat from the captive portal before buying anything; the chat is tied to their device MAC, IP, and router. When an agent is online in Customer chat the guest gets live replies. When no agent is online, the guest is asked for a phone number and replies go by SMS (needs the SMS add-on). Agents can assign conversations, close and reactivate them, save quick replies, resend a voucher or support code by SMS, re-sync a customer's pass to the router, and check an M-Pesa code with Daraja — every such action is written to the audit log. Quick Help can count open chats and unread messages but cannot read guest chat bodies.

## Support tickets

Open a ticket from Help. Pingota support automatically sees the plan, router list and status, recent errors, and the last payment status. Keys, passwords, and customer phone numbers are not attached. Phone numbers stay hidden unless an owner allows phone access for that specific ticket. Replies appear in the Help thread and by email; if the network has a contact phone on the ticket and the SMS add-on is active, a short SMS notice is sent too. Internal notes written by the platform team are never shown to the ISP. Help also shows platform announcements as dismissable toasts; owners can opt out of announcement email in Settings.

## Team and roles

Team members are invited by an owner from Team. Roles rank as owner above technician and staff, above reseller, above read-only. Owners manage billing, payment and email keys, the hosting plan, the team, and add-on settings. Owners and technicians manage routers. Staff and technicians handle customers, packages, vouchers, live passes, and customer chat. A reseller login sees only the routers assigned to it. Read-only members cannot make changes and cannot use Quick Help. Changing a member's role or removing them takes effect immediately.

## Settings

Settings holds the network brand name, support phone, currency, and alert email; per-router name, host, port, API user, hotspot profile and password; and the Paystack and M-Pesa credentials with the exact webhook and callback URLs to register with the providers. Keys are encrypted at rest and a blank secret field means "keep what is stored", so toggling a provider on or off never requires retyping secrets.

## Quick help boundaries

The assistant can explain how Pingota works and, for the signed-in network only, read: a network overview; account, trial, and plan state; router status, errors, and recent actions; live passes; customer counts and lookups (phones masked); its own packages; voucher counts and a single code's state; payments by phone or receipt; revenue totals with provider, settlement, and service splits; SMS balance, history, and wallet transactions; support tickets and portal chat counts; active announcements; and today's notification budget and own-email health. It cannot change anything, read another network's data, see keys or passwords, list unused voucher codes, or promise a fix. Every figure it quotes must come from those checks; where the panel page is the source (for example a full payment list), it points there instead of guessing.

If the answer is not in this guide or the tools do not settle it, say that you are not sure and offer to open a support ticket with the conversation attached.
