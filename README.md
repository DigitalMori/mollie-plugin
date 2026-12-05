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

## Tests
`pytest app/plugins/mollie/tests` (66 tests).

## Destination

The payment request carries the shipping and billing country and postal code, so the amount Mollie charges is quoted with the same VAT country and carrier shipping rate as the order placed after payment. A selected carrier pickup point travels with it.
