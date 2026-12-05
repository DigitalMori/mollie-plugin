# Mollie

Local European payment methods (iDEAL, Bancontact, Klarna, SEPA, cards, ...) through Mollie, as a ZenShop plugin. The core is untouched.

## Setup
1. Install the plugin and open its settings.
2. Paste your Mollie API key (`test_...` or `live_...`). It is stored encrypted.
3. Optional: restrict the methods offered (`ideal,bancontact,klarna`). Empty offers every method enabled in your Mollie profile.

## How it works
- The customer is redirected to Mollie's hosted page; the order is created only after Mollie confirms the payment.
- Webhook: `POST /api/v1/plugins/mollie/webhook`. The notification carries no signature, so the plugin never trusts it: it fetches the payment from the API and checks id, status, reference, currency and exact amount.
- Exactly one order per payment, even if the webhook and the customer's return arrive together.
- Without a key and with `DEBUG` on, a simulation mode lets you test the checkout locally.

## Refunds, chargebacks and delayed payments
- **Returns**: recording a return as refunded in ZenShop refunds the customer on the original Mollie payment (the amount is converted to the currency charged; one idempotency key per return, so a retry never refunds twice). "Already refunded by hand" only records it.
- **Refunds and chargebacks made in Mollie** reach ZenShop through the webhook (Mollie is always asked for the current payment): a fully refunded payment cancels its unshipped order, a chargeback puts it back to pending, and a payment refunded or charged back before its order exists never becomes one.
- **Bank transfer**: the customer is told the payment is awaiting confirmation; the order is created by the webhook when the money arrives (the webhook URL must be reachable from the internet).

## Tests
`pytest app/plugins/mollie/tests` (66 tests).

## Destination

The payment request carries the shipping and billing country and postal code, so the amount Mollie charges is quoted with the same VAT country and carrier shipping rate as the order placed after payment. A selected carrier pickup point travels with it.

## Capture on shipment (optional)
Turn on **Capture the payment when the order ships** and Mollie only holds the money (`captureMode=manual`, status `authorized`): the order is created with the payment held, **shipping the order captures it**, and cancelling it releases the hold (the customer is never charged). Capturing happens in the core when the order moves to *shipped* or *completed*; if Mollie refuses it (typically the hold lapsed) the order is **not** shipped and staff see why: cancel it and ask the customer to pay again.

- Only methods that support manual capture work (cards, Klarna, Billie, Vipps, MobilePay): restrict **Allowed payment methods** to them, because Mollie refuses a payment for any other.
- The plugin cannot be disabled or uninstalled while held payments wait for their shipment.
- Payments taken before the setting was turned on are unaffected.
