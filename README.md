# Lyrpay

Hold, send and convert money in every currency, top up through Stripe, and follow the crypto markets.

Live: https://lyrpay.com

## What works today

- **Sign-in with your Lyr account**: the Cognito pool Lyrtrip uses (`us-east-1_elNSe2VTE`), so one account works on both. Email + password, mobile number + password (the code is texted through Lyrtrip's Twilio Verify, relayed by `/api/auth/phone/*`), or Google.
- **Wallet**: balances in any of ~165 currencies, valued in the person's home currency (picked from their country).
- **Add money**: Stripe Checkout in the chosen currency. Checkout offers every payment method switched on in the Stripe dashboard (cards, Apple/Google Pay, bank debits, local methods). The balance is credited once the session is paid, at most once per session.
- **Send**: instant transfers to anyone on Lyrpay by verified email or mobile number.
- **Request money** (`app/pay_requests.py`): ask a named person (by email or mobile number; they get an email and see it under Request), or make a QR code and link (`lyrpay.com/r/<id>`) that anyone on Lyrpay can pay once. Paying is one DynamoDB transaction (debit, credit, both statement lines, request open → paid), so a link can't be paid twice or after it's cancelled. The person asked can decline; the requester can cancel. At most 50 open requests each.
- **Scan to pay**: everyone has a "pay me" QR (`lyrpay.com/to/<code>`, a stable 8-letter code). The Scan button opens the camera (the browser's BarcodeDetector, or jsQR where there isn't one) or reads a photo of a code; a request QR opens it for one-tap payment, a pay-me QR opens Send with that person filled in. Opening either link with a phone's own camera works too, through sign-in.
- **Withdraw**: to the person's own bank account through Stripe Connect. They add bank and identity details on a Stripe-hosted page (an Express account, created in their country); Lyrpay then transfers from the platform balance and Stripe pays out to their bank. Withdrawals are in the platform's settlement currency, so other balances are converted first. The balance is debited before the transfer and restored if Stripe refuses it. If Stripe doesn't answer, the withdrawal stays pending until it's settled, either when the person next opens their wallet or by `lyrpay-withdrawal-sweep` every 15 minutes. Both first look for a Stripe transfer tagged with the withdrawal, so a retry never pays twice. Requires Connect to be enabled on the Stripe account, and enough available platform balance.
- **Convert**: between currencies at the mid-market rate minus `FX_FEE_BPS` (0.5% by default), rounded down to the target's smallest unit.
- **Live markets on the home page**: a scrolling ticker, the top 50 coins with 7-day sparklines (refreshed every minute) and every world currency (open.er-api.com, updated daily) with a quick converter, before anyone signs in.
- **Gift cards** (Rewards tab): bought from a balance in any currency, emailed to someone or shared as a code (`LYR-XXXX-XXXX-XXXX`), redeemed once into anyone's balance; the buyer can cancel an unused card for a refund.
- **Promo codes**: made by the admin. A code adds a bonus to a top-up (a percentage up to a cap, or a fixed amount), with a minimum top-up, a usage limit, once per person, an expiry, and for everyone, business accounts only (B2B) or personal accounts only. Checked when checkout starts and again when the payment is confirmed; the bonus goes in the same transaction as the top-up.
- **Referrals**: everyone has a link (`lyrpay.com/?ref=CODE`), remembered for 30 days like Lyrtrip's. When a referred friend's first top-up of at least the minimum is paid, the referrer gets a bonus (and the friend, if set), once. Defaults: $5 to the referrer, nothing to the friend, $20 minimum; the admin changes them under Rewards settings.
- **Affiliate commission and points** (as on Lyrtrip and Lyrshop): conversions earn points on the fee paid (10 points per $1 of fees by default), and the person who referred them earns a share of that fee as points (20% by default) on every conversion, for good. 100 points = $1, redeemed into the USD balance from 100 points. Tiers (Member, Bronze 100, Silver 500, Gold 2,000, Platinum 5,000 lifetime points) and badges show on the Rewards tab. Points come only out of fees, so they never cost more than Lyrpay earns; both rates are in Rewards settings.
- **Points as Bitcoin** (Rewards tab, `app/btc_rewards.py`): from 500 points, their worth in BTC at the market price (100 points = $1) is sent from Lyrpay's own Coinbase BTC account to the person's Coinbase email, off-chain and fee-free. Lyrpay never holds BTC for anyone. A refused send returns the points; a lost answer is asked again by the 15-minute sweep with the same `idem`, so it's never sent twice. Off until the `lyrpay/coinbase` secret holds a CDP API key (`{"key_name", "private_key", "account_id"?, "admins_only"?}`, View + Transfer permissions).
- **Business accounts (B2B)**: a business applies with its registration details; the admin approves or rejects it and the applicant is emailed. Approved businesses convert at the business fee (0.25% by default), show their company name on payments, and pay up to 30 people at once, all or nothing.
- **Lyrpay Visa cards** (Card tab, through Stripe Issuing): a virtual card that spends from the person's balance in the card's currency. Stripe asks Lyrpay to approve each payment (`/api/stripe/issuing`); it's approved only if the balance covers it, and held at once. Captures, tips, reversals, expiries and refunds are settled against the hold, each Stripe event applied once and in any order. Card numbers are shown by Stripe.js in Stripe's frames, never by Lyrpay. Until Issuing is on, the tab shows the card and a waitlist.
- **Sign-up codes**: the shared account pool sends them through SES from `no-reply@lyrcloud.com`, branded Lyrpay for Lyrpay's app client (the `lyr-auth-messages` function in Lyrtrip's `infra/cognito.yml`). The sign-up screen can send a new code.
- **Super admin** (`lyrpay.com/#admin`): accounts, money held, daily volume, volume by type and the latest activity across everyone, plus Promo codes, Businesses (review applications) and Rewards settings. Only verified emails in `ADMIN_EMAILS` (default `lyrclouds@gmail.com`) see it; the API checks this on every request.
- **Lyrbot** (every page): a floating help assistant (`backend/app/lyrbot.py`, `POST /api/lyrbot`) that answers from Lyrpay's features, with quick questions and Lyr Chat, WhatsApp and support@lyrpay.com for a person. Google Gemini answers first (key in the `lyrsoft/gemini` secret, shared with the other Lyr sites), Claude when Gemini is busy or fails (key in `lyrshop/anthropic`, shared with Lyrcloud, Lyrshop and Lyrsoft); capped at 20 messages per visitor per hour and 1,500 a day site-wide (`lyrpay-rate-limits` table).
- **Web3 wallet**: connects a browser wallet and shows its address, chain and native balance.
- **Only through CloudFront**: CloudFront sends a generated secret (`lyrpay/origin-verify`) in `X-Lyrpay-Origin` with every API request, and the API refuses requests without it, so the Lambda's public URL can't be called directly. `deploy.sh` turns it on in two steps the first time, header first.
- **Rate limits** (`app/limits.py`, in `lyrpay-rate-limits`): mobile sign-up texts at 5 per visitor per hour and 300 a day site-wide (code checks at 10 per visitor per hour), verification texts at 5 per person per hour, and 120 changing requests (sends, top-ups, withdrawals, ...) per person per hour; the admin isn't limited. A fault in the counter lets requests through.

PayPal, Wise, Robinhood, Kalshi, Gemini, Coinbase and Kraken are listed under Connections as *coming soon*: each needs a partner account and API approval before money can move through it. Western Union and Ria need the same; until then their rows only open those companies' own websites.

## Layout

```
backend/    FastAPI on Lambda (Mangum): auth.py checks Cognito ID tokens, ledger.py keeps balances in DynamoDB
            with transactional debits/credits, stripe_client.py, rates.py
frontend/   React + Vite dashboard; lib/auth.ts is the Cognito helper (same flows as Lyrtrip)
template.yaml  DynamoDB ledger, API Lambda + Function URL, Lyrpay's app client in the Lyr account pool,
               S3 + CloudFront (serves /api/* from the Lambda, so the site and API share an origin)
deploy.sh   builds and deploys all of it
mobile/     Expo 50 app: sign in, sign up and reset passwords with a Lyr account (email or mobile number), balances,
            sending, top-ups (Stripe Checkout in the browser, confirmed by the app when it's back in front),
            converting, withdrawals, activity, crypto prices; Google sign-in opens the web dashboard
stripe-app/ the Lyrpay Stripe App: a Dashboard drawer with Lyrpay's totals and latest activity, and a panel on each
            payment showing the Lyrpay wallet it topped up and whether it was credited
```

### Stripe App

`stripe-app/` calls `/api/stripe-app/*`, which only answers requests Stripe has signed for Lyrpay's own account.
To publish a new version: `cd stripe-app && npm install && stripe login && stripe apps upload --live`.
After the first upload, copy the app's signing secret (`absec_...`, Stripe Dashboard → Developers → Apps → Lyrpay)
into Secrets Manager as `lyrpay/stripe-app`; the API picks it up without a redeploy. Then install the app on the
account from the same page.

## Deploy

Needs AWS credentials, the SAM CLI and Node 20+.

```bash
./deploy.sh
```

The first run creates the stack, then redeploys once so sign-in callbacks and payment redirects use the new CloudFront domain.

### Mobile app

Built in Expo's cloud with EAS (`mobile/eas.json`), so it needs an Expo account but no Xcode or Android Studio. Deploy the API first: the app relies on it.

```bash
cd mobile
npx eas-cli login
npx eas-cli init           # once: links the app to an Expo project (adds its id to app.json)
npm run build:preview      # an Android APK to install on test phones
npm run build              # store builds for iOS and Android; build numbers go up by themselves
npm run submit             # sends the latest builds to App Store Connect and Google Play
```

### Emails

Sent through SES from `support@lyrpay.com` (`backend/app/mail.py`); each has a signed one-click unsubscribe link (`/api/unsubscribe`).

- **Welcome**: once per person, the first time their wallet opens with an email on it.
- **Updates**: announcements in `UPDATES`, sent by the `lyrpay-send-update` Lambda to every Lyr account that finished signing up (and every Lyrpay profile), minus anyone who unsubscribed. Each address gets a campaign at most once, so a rerun only reaches people added since. Preview the list first, then send:

```bash
aws lambda invoke --function-name lyrpay-send-update --cli-binary-format raw-in-base64-out \
  --payload '{"campaign": "lyrpay-live-2026-10", "dryRun": true}' /dev/stdout
# then "dryRun": false; add "only": ["you@example.com"] to try it on one address
```

To announce something new, add a campaign to `UPDATES`, deploy, and invoke it the same way.

### Switch on Lyrpay cards (Stripe Issuing)

1. In the Stripe dashboard, apply for **Issuing** (Stripe reviews the business; cards go to people in the platform's country).
2. Add a webhook endpoint `https://lyrpay.com/api/stripe/issuing` for `issuing_authorization.request`, `issuing_authorization.created`, `issuing_authorization.updated`, `issuing_transaction.created` and `issuing_card.updated`, and save its signing secret:
   `aws secretsmanager create-secret --name lyrpay/stripe-issuing-webhook --secret-string 'whsec_...'`
3. Under Issuing settings, set the authorization timeout default to **decline**, and add money to the **Issuing balance**: card spending is paid from it, while Lyrpay debits people's balances.
4. Deploy with the publishable key and your program's cardholder terms: `STRIPE_PUBLISHABLE_KEY=pk_live_... CARD_TERMS_URL=https://... ./deploy.sh` (kept for later deploys).

The Card tab switches from the waitlist to sign-up within 10 minutes. A schedule pings the API every 5 minutes so authorizations, which Stripe gives 2 seconds, rarely meet a cold start.

### Switch on card payments and withdrawals

The API reads the Stripe secret key from Secrets Manager:

```bash
aws secretsmanager create-secret --name lyrpay/stripe --secret-string 'sk_live_or_test_...'
```

Warm Lambdas cache the key, so update the function or wait a few minutes before checking that `/api/config` shows `"cardPayments": true`.

### Bank withdrawals through Plaid

With Plaid keys saved, withdrawals go to a US bank account the person links on Plaid's Hosted Link page, and Plaid Transfer
sends the money by ACH (USD only). Without them, withdrawals use Stripe Connect.

```bash
aws secretsmanager create-secret --name lyrpay/plaid \
  --secret-string '{"client_id":"...","secret":"...","env":"sandbox"}'
```

With `"env":"sandbox"` only admins (`ADMIN_EMAILS`) see Plaid, with Plaid's test banks (user_good / pass_good), and
everyone else keeps Stripe. Withdrawals stay pending until Plaid posts them, and a refused or returned transfer
puts the money back. Switch to production keys and `"env":"production"` once Plaid approves Transfer.

### Top-ups through PayPal

With PayPal keys saved, the top-up form offers "Pay with PayPal" next to Stripe Checkout. The person approves the
payment on PayPal, comes back to `/?topup=paypal&token=<order id>`, and Lyrpay captures the order (PayPal Orders v2)
and credits the wallet once, with the same promo codes and referral rewards as Stripe. Currencies PayPal can't charge
(and fractional HUF/JPY/TWD) are paid in US dollars and credited in the chosen currency. Payments PayPal holds
(eChecks, reviews) show as pending and the 15-minute sweep credits or fails them.

Keys come from a PayPal Business account: developer.paypal.com > Apps & Credentials > create a REST app.

```bash
aws secretsmanager create-secret --name lyrpay/paypal \
  --secret-string '{"client_id":"...","secret":"...","env":"sandbox"}'
```

With `"env":"sandbox"` only admins (`ADMIN_EMAILS`) see PayPal, paying with sandbox buyer accounts; switch to the live
app's keys and `"env":"live"` to offer it to everyone. Secret changes reach the backend within 5 minutes.

### Top-ups with local ways to pay through dLocal Go

dLocal Go adds "Pay with local methods" to the top-up form for people in the 18 countries it collects in for a US
company: Argentina, Bolivia, Brazil, Chile, Colombia, Costa Rica, the Dominican Republic, Ecuador, Guatemala, Mexico,
Panama, Paraguay, Peru, Uruguay, Indonesia, Malaysia, Kenya and Nigeria (Pix, OXXO, Boleto, PSE, bank transfers, cash
vouchers, local cards). The person pays on dLocal's checkout page; Lyrpay credits the amount it recorded once dLocal
reports the payment PAID, at most once. Cash and bank payments stay pending until dLocal's signed notification
(`/api/dlocal/notify`) or the 15-minute sweep sees them paid, and fail if they expire.

1. Sign up at dashboard-sbx.dlocalgo.com (sandbox) or dashboard.dlocalgo.com (live) and copy the keys from
   Integrations > API Keys.
2. Save them (sandbox: admins only, card 4111 1111 1111 1111):

   ```bash
   aws secretsmanager create-secret --region us-east-1 --name lyrpay/dlocal \
     --secret-string '{"api_key":"...","secret_key":"...","env":"sandbox"}'
   ```

   With live keys, add `"admins_only":true` to try them before customers see them. Changes reach the site within
   5 minutes, no redeploy.

### Pay with Lyrpay (Lyrtrip, Lyrshop, Lyrsoft, Lyrcloud)

The Lyr apps can take payments from Lyrpay balances (`backend/app/merchants.py`). The customer approves on
`lyrpay.com/pay/<id>`, signed in with the same Lyr account; the money moves to the app's own Lyrpay account in one
transaction, and refunds go straight back to the customer's balance.

1. In `lyrpay.com/#admin` > Lyr apps, add the app (id, name, the sites customers return to, its callback address).
   Copy the secret key and callback secret shown once into the app's settings (`LYRPAY_SECRET_KEY`,
   `LYRPAY_WEBHOOK_SECRET`).
2. From the app's server:

   ```bash
   curl https://lyrpay.com/api/v1/payments -H "Authorization: Bearer $LYRPAY_SECRET_KEY" \
     -H "Content-Type: application/json" -d '{"amount":"84.00","currency":"USD","reference":"BK-1001",
     "description":"Hotel in Lisbon, 2 nights","returnUrl":"https://www.lyrtrip.com/booking/success",
     "cancelUrl":"https://www.lyrtrip.com/booking/cancel"}'
   ```

   Send the customer to the returned `url`. One payment per `reference`: a retry returns the same payment. Optional:
   `customerEmail` (only that Lyr account may pay), `expiresInMinutes` (5 to 1440, default 30), `metadata`.
3. The customer comes back to `returnUrl?lyrpay_payment=<id>&lyrpay_status=paid` (or the cancel URL). Don't trust
   the query string: confirm with `GET /api/v1/payments/<id>` (`status` is `pending`, `paid`, `expired`, `cancelled`,
   `partially_refunded` or `refunded`), or wait for the callback.
4. Callbacks: `POST` to the app's callback address, `{"type": "payment.paid" | "payment.refunded", "payment": {...}}`,
   signed `Lyrpay-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>" with the callback secret>`. Answer 2xx;
   anything else is retried every 15 minutes for about half a day.
5. Refunds: `POST /api/v1/payments/<id>/refund`, all of it or `{"amount": "20.00"}`, from the app's Lyrpay balance.

### Withdrawals in any currency through Wise

With a Wise token saved, the withdraw form offers "Any currency · Wise" next to Stripe/Plaid. The person picks a
balance, fills in Wise's bank details form for that currency (it differs per country; Wise keeps the details, Lyrpay a
label), and Wise pays it from Lyrpay's Wise Business balance (`source`, default USD). Wise's fee comes out of what
arrives, shown before confirming. Lines stay pending until Wise has sent the money; a refused, unfunded, cancelled or
returned transfer puts it back on the balance. The 15-minute sweep finishes the rest.

Token: Wise > Settings > API tokens (2-step verification on, full access so it can pay transfers).

```bash
aws secretsmanager create-secret --name lyrpay/wise \
  --secret-string '{"token":"...","env":"sandbox","source":"USD"}'
```

`"env":"sandbox"` (a token from the Wise sandbox) shows Wise to admins only; a live token with `"env":"live"`
shows it to everyone; add `"admins_only": true` to try a live token as an admin first. Keep the Wise balance in `source` funded. If Wise asks for payouts to be signed (strong customer
authentication), add `"private_key"` (PEM) to the secret and upload the matching public key next to the token in Wise.

### Point lyrpay.com here

lyrpay.com's DNS is on Cloudflare. Request an ACM certificate in us-east-1 for `lyrpay.com` and `www.lyrpay.com`, add its validation CNAMEs in Cloudflare, add the domains as CloudFront aliases, CNAME them to the distribution, then:

```bash
PRIMARY_ORIGIN=https://lyrpay.com ./deploy.sh
```

## Run locally

```bash
cd backend && python -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp .env.example .env   # fill COGNITO_CLIENT_ID from the stack output UserPoolClientId
.venv/bin/uvicorn app.main:app --reload --port 8000 --env-file .env
.venv/bin/python -m pytest

cd frontend && npm install && cp .env.example .env.local && npm run dev   # proxies /api to :8000
```

## In a new AWS account

`template.yaml` holds everything Lyrpay runs on: the API and jobs, the ledger, the sign-in client, the site
and CloudFront. `./deploy.sh` reads the shared values from the other stacks in whichever account it deploys to:
the Lyr pool and its Hosted UI from `lyrtrip-cognito` (Lyrtrip repo), and the Lyrcloud pool from
`lyrcloud-account-api` (Lyrcloud repo). So deploy those first. Then:

- **Lyrtrip's API** (mobile sign-in codes): pass `LYRTRIP_API_URL=https://...` once, and the stack keeps it.
- **Custom domain:** a new ACM certificate for lyrpay.com, then `CERTIFICATE_ARN=... ./deploy.sh`.
- **Data and secrets** (`lyrpay-ledger`, `lyrpay/*`) are copied by the Lyrcloud repo's `scripts/migrate/`.
  **Freeze payments during the copy:** the ledger must not change while it moves.
- **Merchant callbacks are stored in the ledger:** each Lyr app's `webhookUrl` points at its old API. After the
  cut-over, rerun `backend/scripts/connect_lyr_apps.sh`. It reads each app's API from its stack, and it also
  issues new keys.
- **Payment providers:** point the Stripe, Stripe Issuing, PayPal, Wise, Plaid and dLocal webhooks at the new
  API, and update the copied signing secrets.
- **Android app:** it loads https://lyrpay.com, so it needs no change, as long as the Lyr pool keeps the Hosted
  UI domain `lyrtrip-auth` (it's in `mobile/capacitor.config.json` → `allowNavigation`). If the domain changes,
  release a new app version first.
- **Not needed in a new account:** `lyrpay-backend` and its two HTTP APIs (made by hand in mid-2026, unchanged
  since June, and used only by old builds), and the `lyrpay-storage`, `lyrpay-website`, `lyrpay-website-2024`
  and `www.lyrpay.com` buckets.
