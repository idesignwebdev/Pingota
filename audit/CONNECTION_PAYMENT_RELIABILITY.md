# Connection and payment reliability audit

**Date:** 9 December 2026  
**Scope:** Hotspot handoff, payment confirmation, router provisioning/retry, vouchers and related status polling.

## Findings addressed

1. **Router login could fail after a pass was active.** The previous handoff put credentials in the router login URL query string. The portal now renders a short-lived, no-cache bridge page that submits a form POST to the hotspot login endpoint, with a visible button as a fallback if automatic submission is unavailable.
2. **A single temporary mobile request failure stopped payment polling.** The status page now retries automatically for up to two minutes and only asks the guest to intervene after that retry window.
3. **An arbitrary portal query parameter could receive hotspot credentials.** The login endpoint is now accepted only when it uses a non-loopback local IP address (private, link-local or shared address space). Invalid targets fall back to the router's default login IP.
4. **Provider transport errors could produce HTTP 500s.** M-Pesa and Paystack network failures and malformed provider responses now become the existing provider-specific errors. A callback that cannot verify a payment stays pending; the guest checkout shows its normal recoverable error path.
5. **One offline router could block retries for other routers.** Pending grants now skip further attempts to a failed router for the current retry sweep while continuing with grants assigned to other routers.

## Verification

- Full Django suite before these audit changes: **218 tests passed**; Django system check clean.
- Focused handoff, M-Pesa, Paystack and provisioning tests after the changes: **18 passed**.
- Operational audit and PPPoE/pricing tests after the changes: **21 passed**.
- Additional checkout rail, Paystack initialize and reconciliation tests: **13 passed**.
- `manage.py check`, JavaScript syntax check, and `git diff --check` passed.

## Remaining operational checks

- The tests cannot exercise a live MikroTik RouterOS login or Android captive portal browser. Deploy to a test hotspot and verify M-Pesa, Paystack and voucher connections on at least one Android device before treating the handoff as confirmed in production.
- If an M-Pesa callback is lost, background STK reconciliation is the recovery path. Confirm `SCHEDULER_ENABLED=true` in deployment; the automatic scheduler is configured for a 60-second reconciliation interval.
- ISP-specific versus platform fallback payment credentials remain a business and settlement-policy decision; this audit did not change how funds are routed.
