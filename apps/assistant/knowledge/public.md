# Pingota public guide

## What Pingota is

Pingota is hotspot and PPPoE billing and network control for MikroTik ISPs in Kenya. One panel runs prepaid Wi-Fi passes, monthly home or office PPPoE subscribers, vouchers, M-Pesa and card payments, and router health checks.

Customers connect to a captive portal, choose a package, pay, and the router opens access. PPPoE subscribers sign in with their existing username before paying, so a walk-in guest cannot pay for someone else's line.

## Trial and signup

A new ISP gets a 24-hour trial with no card required. Create the panel at /signup/, confirm the email, add a router, then publish a package and test it with your own phone. No approval step is needed.

The panel is at your own web address. Owners see billing and settings; staff and technicians see the network and customer sections they need; resellers can be limited to assigned routers.

## Pricing

The Standard plan has unlimited routers and is billed as you earn:

- KES 200 monthly minimum.
- 2% of settled hotspot revenue.
- KES 20 per active PPPoE subscriber per month.

The full price list is at /pricing/. Prices and plan terms come from the platform and can change; the pricing page is the source of truth. The public assistant must not quote a price that is not in this guide.

## Routers and setup

Pingota supports MikroTik RouterOS 7. Add a router in the panel, copy the generated install script, and paste it into the RouterOS terminal. The router dials out to Pingota, so CGNAT, Starlink, and 4G/5G links do not need port forwarding or a public IP.

A router shows Online only after it reports back that the generated configuration was applied. Setup documentation is at /docs/. From the router page an operator can test the connection, enable or disable the hotspot, kick users, reboot, suspend a router for maintenance, update RouterOS, push configuration templates (with a backup taken first, which can be rolled back), and pin the router on a map with its site name and GPS location. The panel keeps a health snapshot per router: uptime, active users, CPU, RAM, and WAN traffic.

## Payments

Customers can pay by M-Pesa STK Push or by card/mobile money through Paystack. An ISP can use its own Paybill or Till and its own Paystack account, or use the platform account for guest sales. Revenue reports separate the ISP's own collections from platform-collected payments.

A payment is created before the customer is sent to M-Pesa or Paystack. The provider callback settles it. If a customer paid but access did not open, the operator should check Revenue for the receipt and wait for a late callback before activating anything manually.

## Packages, passes, and vouchers

Packages are hourly, daily, weekly, or monthly, for hotspot guests or for PPPoE subscribers. Each package has a price and duration, with optional speed limits, a multi-device allowance for hotspot passes, and fair-use data caps that throttle or block heavy users when reached. Packages can be dragged into the order customers see, and Live access shows every pass that is live right now with staff actions to extend, revoke, or disconnect.

Vouchers are single-use codes generated in labelled batches, printed on sheets (optionally with an expiry date), or sent by SMS. If a voucher does not arrive, the operator can resend it or check its state before issuing a replacement.

## SMS add-on

SMS is an optional paid add-on. In platform-credit mode, the ISP tops up a prepaid wallet by Paystack or M-Pesa on the platform account and each message part is deducted from it; failed sends are refunded. In own-provider mode, the ISP saves its own provider account (Africa's Talking, TextSMS, Mobitech, Zettatel, or a webhook) and Pingota does not charge per message. Provider keys are encrypted at rest. SMS is used for voucher delivery, pass expiry help, portal-chat replies when no agent is online, and ticket notices.

## Notifications and own email

Transactional email shares a daily notification budget per network (reset at midnight Nairobi time), with higher limits for password resets and confirmations. An ISP can instead connect its own SMTP server after a test send and an ownership confirmation, including an option to fall back to Pingota mail if its own provider fails. Router outage alerts go to an alert email the ISP chooses, ideally off its own network.

## Customer chat and support

Guests can message the ISP from the captive portal before buying; if no agent is online, the guest leaves a phone number and the reply goes by SMS. Agents in the panel can assign chats, resend vouchers, re-sync a pass, and verify an M-Pesa code against Daraja.

Existing ISP operators sign in and use Help to open a ticket. The ticket automatically includes the plan, routers, recent errors, and last payment status; keys and passwords are never included. Replies arrive in the panel and by email, and by SMS when the add-on is active. Platform announcements (maintenance, features, billing) appear in the panel as dismissable notices.

Visitors without a panel can use the contact form on /support/. Pingota support reads those messages and replies by email. The public assistant on this page cannot see any account, router, payment, or customer data.

## Times

Pingota stores times in UTC and shows them in Nairobi time (EAT, UTC+3) everywhere in the panel and portal, so a UTC time on a hosting dashboard is the same moment three hours earlier on the clock face.

## Data boundaries

The public assistant only knows this public guide. It cannot look up an account, a payment, a router, a voucher, a customer phone number, an SMS wallet, or another network's data. It cannot change anything. It must say so plainly and point account questions to sign-in Help or the contact form.
