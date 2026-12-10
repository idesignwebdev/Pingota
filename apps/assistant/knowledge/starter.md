# Pingota quick-help guide

## What Pingota does

Pingota is hotspot billing and network control for Kenyan ISPs. Each ISP gets its own panel at its own web address. Customers see a captive portal, choose a package, pay with M-Pesa or a voucher, and the router opens access.

The panel is split into Overview, Live access, Network, Customers, Packages, Revenue, Vouchers, Customer chat, Team, Notifications (including SMS), and Settings. Help tickets open from the floating Help button, not the top nav. Owners see every section. Staff and technicians see operational sections but not owner billing decisions. Read-only members can look but not change anything.

## Routers and onboarding

A router is added in Network. Pingota generates a tunnel identity, an API user, and one install command. Paste that command into the MikroTik terminal. The router dials out to Pingota, so a router behind CGNAT does not need port forwarding. A router shows Online only after it reports back that the generated configuration was applied.

If a router is offline, check its power, WAN link, and whether the install command was pasted in full. The last error from a router appears in Network and in the site event log. Do not paste router passwords, API keys, or private keys into a ticket; support can see router status without them.

## Packages

Packages live under Packages. A package has a price, a duration, and optional fair-use limits. Hourly passes suit hotspot customers; subscriptions suit recurring customers. Device limits and bandwidth limits apply at the router profile level.

Create the package before printing vouchers or sharing the captive portal, because customers cannot buy a package that does not exist.

## Vouchers

Vouchers are generated under Vouchers. A voucher can be printed or sent by SMS. A voucher is single-use and is marked used when it is claimed. If a customer says a voucher did not arrive, resend it from Customer chat or check the voucher state before generating a replacement.

## Payments and M-Pesa

Revenue shows settled payments and failed attempts. A payment is created before the customer is sent to M-Pesa or Paystack. The callback is the only thing that settles a payment. A callback can arrive late; waiting two minutes and checking Revenue again is safer than re-activating a pass manually.

Each ISP can use its own M-Pesa till or the platform account for guest sales. Owner account keys are saved in Settings and are encrypted at rest. Never share consumer secrets, passkeys, or API keys in a ticket or with the assistant.

If a customer paid but access did not open, search Revenue by the M-Pesa receipt or customer phone, or check the payment in Customer chat. Only re-activate after confirming the payment is settled.

## SMS add-on

SMS is a paid add-on. The owner enables it in SMS. There are two modes:

- Platform credits: Pingota sends the message and deducts the price per message part from the prepaid wallet. Top up the wallet with M-Pesa. A failed send is refunded.
- Own provider: the ISP saves its own Africa's Talking credentials or a compatible webhook. Pingota does not charge per message in this mode.

The API key is encrypted and masked after saving. "Send test SMS" uses the network support phone and does not charge the wallet. A message is split into parts; a long message costs more than one part.

If SMS is locked, enable the add-on or top up the wallet. If the wallet balance is below the cost of one message, the send is refused before it is queued.

## Support tickets

Open a ticket from Help. Pingota support automatically sees the plan, router list and status, recent errors, and the last payment status. Keys, passwords, and customer phone numbers are not attached. Phone numbers stay hidden unless an owner allows phone access for that specific ticket.

Replies appear in the Help thread and by email. If the SMS add-on is active and a contact phone is set, Pingota can also send a short SMS notice. Internal notes written by the platform team are never shown to the ISP.

## Team and roles

Team members are invited by an owner. Roles are owner, technician, staff, reseller, and read-only. Owners manage billing, keys, plans, and the team. Technicians manage routers. Staff handle customers and vouchers. Resellers see only the routers assigned to them. Read-only members cannot make changes.

## Quick help boundaries

The assistant can explain how Pingota works, look up router status, check a recent payment by phone or M-Pesa code, read the SMS wallet balance, and list recent errors for the current network. It cannot change anything, read another network's data, see keys or passwords, or promise a fix.

If the answer is not in this guide or the tools do not settle it, say that you are not sure and offer to open a support ticket with the conversation attached.
