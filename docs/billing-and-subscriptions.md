---
title: Billing & Subscriptions
category: billing
priority: 1
---

# Billing & Subscriptions

This guide explains how billing works in CheckTick, including subscriptions, payments, upgrades, and cancellations.

## Overview

CheckTick uses a secure payment provider to handle all billing. We offer flexible subscription plans to suit individual users, small teams, and large organisations.

> **Provider note:** The hosted reference deployment ships with one payment-provider integration and related webhook handling. The billing domain model aims to stay as provider-agnostic as practical, but checkout steps, refund capabilities, event names, settlement timing, and customer notification flows may need adjustment if you use a different provider.

> **Note for Self-Hosters:** If you're running CheckTick with `SELF_HOSTED=true` in your environment configuration, billing features are automatically hidden and all users get Enterprise-level features without payment requirements.

## Pricing

All prices are **inclusive of UK VAT at the configured rate** (default 20%).
The base rate is **£10 per seat (ex VAT)**, which yields **£12 per seat (inc VAT)**
when `VAT_RATE=0.20`. Both the per-seat base price and the VAT rate are driven
by environment variables, so changing `VAT_RATE` (or `BASE_SEAT_PRICE_EX_VAT`)
flows through to checkout amounts, invoices, and the public pricing page
without a code deploy.

### Monthly and Annual Billing

Pro and Team tiers support both **monthly** and **annual** billing. Annual
billing applies a configurable discount (default 16.6667% — "2 months
free" — set via `ANNUAL_DISCOUNT_PERCENT`) to the equivalent monthly price × 12. VAT is
computed on the discounted annual ex-VAT amount.

At the default `ANNUAL_DISCOUNT_PERCENT=16.6667` ("2 months free"), annual
subscribers save two months' worth of fees compared to monthly billing
(annual = 10 × monthly).

### Default Hosted Prices

Hosted pricing defaults are configured in application settings and used for checkout unless overridden by Platform Admin. The values below assume the default `VAT_RATE=0.20`, `BASE_SEAT_PRICE_EX_VAT=10`, and `ANNUAL_DISCOUNT_PERCENT=16.6667`:

**Monthly billing:**

- **Individual Pro:** £12/month (inc VAT), £10/month (ex VAT)
- **Team Small (5 seats):** £75/month (inc VAT), £62.50/month (ex VAT)
- **Team Medium (15 seats):** £180/month (inc VAT), £150/month (ex VAT)
- **Team Large (50 seats):** £450/month (inc VAT), £375/month (ex VAT)

**Annual billing ("2 months free", 16.6667% discount):**

- **Individual Pro:** £120/year (inc VAT), £100/year (ex VAT) — equivalent to £10/month
- **Team Small (5 seats):** £750/year (inc VAT), £625/year (ex VAT) — equivalent to £62.50/month
- **Team Medium (15 seats):** £1,800/year (inc VAT), £1,500/year (ex VAT) — equivalent to £150/month
- **Team Large (50 seats):** £4,500/year (inc VAT), £3,750/year (ex VAT) — equivalent to £375/month

Organisation and Enterprise pricing remain bespoke.

**One-off purchases:**

- **Project pass:** £49 one-off (inc VAT), £40.83 (ex VAT) — stored as `4083` pence in `settings.SUBSCRIPTION_TIERS["project"]` with `one_off: True` and no `billing_cycles`. Collected as a single Direct Debit payment against a mandate set up through the existing checkout redirect flow. Pass length is configurable via `PROJECT_PASS_DAYS` (default 183).

## Available Plans

### Individual Plans

**Individual (Free)**

- £0/month
- Up to 3 active surveys
- Unlimited responses
- Personal encryption
- Basic features

**Individual Pro**

- £12/month (inc VAT) - 1 seat
- Unlimited surveys
- Unlimited responses
- Collaboration features
- Email support

**Project (one-off pass)**

- £49 one-off payment (inc VAT), £40.83 (ex VAT)
- One designated "premium survey" with patient-data templates and all 8 layouts
- Plus the normal free allowance: 3 more surveys, linear layout only (4 active surveys total)
- Runs for 6 months (183 days) from payment confirmation — no auto-renewal
- One pass per account per rolling 12 months

### Team Plans

Teams provide shared billing and collaboration for groups of 5-50 users.

**Team Small**

- £75/month (inc VAT) - 5 seats
- 5 team members
- Unlimited active surveys
- Role-based access (Admin/Creator/Viewer)
- Team encryption management

**Team Medium**

- £180/month (inc VAT) - 15 seats
- 15 team members
- Unlimited active surveys
- All Team Small features

**Team Large**

- £450/month (inc VAT) - 50 seats
- 50 team members
- Unlimited active surveys
- All Team Medium features

### Organisation & Enterprise

**Organisation**

- Bespoke per-seat pricing (default £12/seat/month inc VAT)
- Custom number of seats
- Multiple teams within organisation
- Private datasets
- Advanced governance features
- Priority support

### Appraisal (Organisation tier)

The appraisal workflow (`/appraisal/`) is included with the Organisation tier. It supports structured appraisal cycles, with one survey per appraisee per cycle, appraiser caseloads, and Responsible Officer oversight.

**Seats** are clinicians only: the Responsible Officer, appraisers, and appraisees each use one seat. Patients and colleague raters are respondents, not users, so they consume no seats.

**Enterprise**

- Custom pricing (contact sales)
- Includes hosting and support costs
- Self-hosted option
- Custom branding
- SSO/OIDC integration
- Dedicated support
- SLA guarantee

## Project Pass

The Project tier is a **one-off purchase** rather than a subscription, aimed at single studies that need advanced layouts and patient-data templates without a recurring plan.

**What you get:**

- One designated **premium survey** (`Survey.is_project_premium`, one per account) which allows patient-data templates and all layouts (section menu, RCT, guided, staged, matrix, Delphi, diary).
- The normal free allowance alongside it: 3 more surveys, linear layout only, no patient data — 4 active surveys in total.

**Not included:** custom datasets, collaboration (editors/viewers), teams, and organisations. Basic API access is unchanged (the free tier already has it).

**Duration and renewal:**

- The pass runs for **6 months (183 days)** from payment confirmation (`PROJECT_PASS_DAYS`). There is no auto-renewal.
- **One pass per account per rolling 12 months**, enforced at checkout. If you try to buy a second project within the window, you are steered towards annual Pro.

**Payment and activation:**

- The £49 (inc VAT) price is collected as a single Direct Debit payment (`PaymentClient.create_payment`) against a mandate set up through the existing redirect flow.
- **Mandate policy:** the Direct Debit mandate is created solely to collect this one payment. It stays **dormant**: no further payments are taken unless the customer later chooses to upgrade (e.g. to annual Pro), and any customer can cancel a mandate with their bank at any time under the Direct Debit Guarantee. This is stated on the pricing card and in the checkout confirmation. Keeping the mandate live (rather than cancelling it after payment) makes the upgrade-at-expiry path a one-click affair. The GoCardless form describes the payment as a "one-off payment", not a subscription.
- Activation happens on the payment provider's `payments.confirmed` webhook, which calls `UserProfile.activate_project_pass()`. Direct Debit one-off payments can take several working days to confirm, so the UI sets expectations accordingly — premium features are not available the instant you return to CheckTick.

**Expiry and lapse:**

- The pass follows the standard lapse path: pre-expiry warning emails fire at 1 month/1 week/1 day (the pass end date is stored in `subscription_current_period_end`), then the daily `process_expired_subscriptions` cron downgrades the account to Free, closing the premium survey first (read-only; export is always available). Because a pass has no `payment_subscription_id`, the standard 7-day manual-upgrade grace period applies after the end date before the downgrade runs.
- Buying a new pass or upgrading within **90 days** restores access — auto-closed surveys reopen via the existing `reopen_surveys_on_upgrade` mechanism.
- After 90 days nothing further happens: the account stays on Free and the premium survey stays closed but readable and exportable — **data is not deleted, ever**.

> **Planned:** crediting the remaining pass value towards an annual Pro upgrade.

## VAT Information

All prices include UK VAT at the configured rate (default 20%). The VAT rate is
read from the `VAT_RATE` environment variable, and inc-VAT amounts are computed
from the ex-VAT base at runtime via `checktick_app/core/pricing.py`. VAT invoices
are automatically sent on subscription confirmation containing:

- Unique invoice number
- Invoice date
- Amount excluding VAT
- VAT amount
- Total including VAT
- VAT registration number

For VAT-exempt customers (e.g., charities, educational institutions), please contact sales.

> **Pending legal review (internal note):** self-serve checkouts display VAT-inclusive
> prices; organisation and appraisal quotes are made **ex VAT** on invoice, in line with
> B2B/NHS procurement practice. The wording above, the invoiced organisation flow, and
> the Appraisal add-on terms below have been drafted commercially but have not yet been
> reviewed by a solicitor — reconcile all of it (including the Refund Policy and the
> consumer right to cancel for B2B sales) before the next release that advertises them.

## Payment Methods

Available payment methods depend on the payment provider configured for your deployment.

For the hosted reference deployment, recurring billing currently uses the configured bank debit / direct debit provider flow.

For self-hosted or custom hosted deployments:

- available payment methods depend on the provider you integrate
- customer-facing checkout wording may need to be adapted to match that provider
- refund handling and webhook/state mapping may need provider-specific changes

CheckTick does not store complete payment credentials directly in application data.

## Starting a Subscription

### Signing Up with a Paid Plan

1. Go to the [pricing page](/pricing/) or [sign up page](/signup/)
2. Select your desired plan
3. Complete the registration form
4. Click "Create account"
5. You'll be redirected to the configured secure checkout or mandate setup flow
6. Complete the payment authorisation steps requested by that provider
7. Return to CheckTick when the provider confirms setup
8. Your account is activated immediately

### Upgrading from Free to Paid

1. Log in to your CheckTick account
2. Navigate to **Profile** > **Subscription**
3. Click **Upgrade Account**
4. Select your desired plan
5. Complete the checkout process
6. Your new features are available immediately

### Buying a Project Pass

The Project tier is a one-off purchase rather than a subscription:

1. Select the Project pass at checkout
2. Set up a Direct Debit mandate through the existing redirect flow
3. The one-off payment is collected against that mandate

Unlike subscriptions, activation happens on the payment provider's `payments.confirmed` webhook. Direct Debit one-off payments can take several working days to confirm, so the UI sets expectations accordingly — features are not available the instant you return to CheckTick. Only one pass can be bought per account per rolling 12 months — checkout checks confirmed project-pass payments from the last 365 days (`PROJECT_PASS_REPEAT_WINDOW_DAYS`), and a second purchase within the window is steered towards annual Pro.

## Managing Your Subscription

### Viewing Subscription Details

To view your current subscription status:

1. Log in to CheckTick
2. Go to **Profile** > **Subscription**

You'll see:

- Current plan tier
- Next billing date
- Payment provider and current subscription reference where available
- Subscription status (Active/Past Due/Cancelled)

### Updating Payment Method

1. Log in to CheckTick
2. Go to **Profile** > **Subscription**
3. Click **Update Payment Method**
4. You'll be redirected to the provider-managed billing or mandate flow if supported
5. Complete the update steps provided there
6. Changes take effect immediately

### Viewing Payment History

1. Log in to CheckTick
2. Go to **Profile** > **Payment History**

You can:

- View all past invoices
- Review payment dates, amounts, and statuses
- Check payment status

The exact level of customer self-service available here depends on the configured billing provider and what metadata CheckTick stores locally.

## Refunds and Billing Adjustments

For the hosted reference deployment, platform admins can initiate supported refunds from the Platform Admin billing timeline and from the tier account list.

Current behaviour:

- refunds are available only for supported provider-backed payments
- the hosted implementation currently performs full-payment refunds only
- partial refunds are policy-restricted (not automated in the hosted admin flow)
- reason codes are required for operator-initiated refunds for auditability
- refund lifecycle updates are reconciled from provider webhook events
- customers receive a confirmation email when the provider reports the refund as paid

Hosted policy baseline (platform admin):

- supported adjustment action is currently **full refund only**
- reason code should be selected (for example: promotion correction, billing error, duplicate charge, support goodwill, other)
- if **Other** is selected, a free-text explanation should be provided
- manual credits can be tracked and reported as adjustment records, but provider automation for credits is integration-dependent
- adjustment records are visible in the Platform Admin billing adjustment report for reconciliation

For self-hosted or alternative provider integrations, the refund workflow may need changes in:

- provider API calls
- webhook event names and status mapping
- settlement timing assumptions
- customer notification copy and compliance handling

## Platform Admin Pricing Overrides

For hosted deployments, superusers can override default public prices from the Platform Admin panel.

### Access

- Navigate to **Platform Admin** -> **Pricing**
- URL: `/platform-admin/pricing/`
- Access is restricted to superusers

### What It Does

- Overrides **Pro**, **Team Small**, **Team Medium**, and **Team Large** prices
- Stores both **inc VAT** and **ex VAT** amounts
- Uses settings defaults when an override is disabled or blank
- Updates the public pricing page and new checkout pricing without a code deploy

### Scope and Limitations

- Overrides affect new subscriptions and displayed prices
- Existing subscriptions are not retroactively repriced
- Organisation and Enterprise pricing are managed separately as bespoke plans
- Refunds and credits resulting from pricing or promotion changes are handled separately from price overrides

## Upgrading Your Plan

You can upgrade to a higher tier at any time:

1. Go to **Profile** > **Subscription**
2. Click **Upgrade Plan**
3. Select your new plan
4. Complete the checkout

**Prorated Billing:**

- You'll be charged the difference between your current plan and the new plan
- The proration is calculated based on remaining days in your billing cycle
- Your next billing date remains the same

**What Happens:**

- New features are available immediately
- All existing surveys are preserved
- No data loss or downtime
- Survey limits update automatically

## Downgrading Your Plan

To downgrade to a lower tier:

1. Go to **Profile** > **Subscription**
2. Click **Change Plan**
3. Select a lower tier
4. Confirm the change

**Important:**

- Downgrades take effect at the end of your current billing period
- You retain access to current features until the period ends
- If you have more surveys than the new limit allows, excess surveys will be automatically closed
- **Organisation members cannot downgrade** - only individual users can downgrade their accounts

**Survey Auto-Closure:**
If downgrading would exceed survey limits:

- Your oldest surveys are automatically closed (not deleted)
- You'll receive an email notification listing which surveys were closed
- Closed surveys and their responses remain accessible
- You can reopen surveys by upgrading again

## Cancelling Your Subscription

### How to Cancel

1. Log in to CheckTick
2. Go to **Profile** > **Subscription**
3. Click **Cancel Subscription**
4. Confirm your cancellation

**Rate Limiting:** For security, you can only cancel your subscription 5 times per hour.

### What Happens When You Cancel

**Immediate Effects:**

- Your subscription is marked for cancellation
- You receive a confirmation email
- Billing stops at the end of the current period

**Until Period End:**

- You retain full access to paid features
- You can continue using your account normally
- No refunds for partial months

**After Period End:**

- Your account downgrades to Individual (Free)
- If you have more than 3 surveys, excess surveys are automatically closed
- All data is preserved
- You can reactivate by subscribing again

### Reactivating After Cancellation

If you cancel and change your mind before the period ends:

1. Go to **Profile** > **Subscription**
2. Click **Reactivate Subscription**
3. Your subscription continues without interruption

After the period ends, simply sign up for a new subscription to restore paid features.

## Manual Tier Upgrades and Expiry

Platform admins can manually upgrade a free account to a paid tier (Pro, Team, Organisation, Enterprise) via the Platform Admin dashboard, with a configurable renewal date. This is useful for trial extensions, partner accounts, and internal users.

### How It Works

1. A platform admin navigates to **Platform Admin** > **Tier** > **Add Account**.
2. They select a tier from the dropdown and a renewal date (1 year, 2 years, 5 years, or a custom date up to 5 years out).
3. The profile's `subscription_current_period_end` is set to the chosen date.
4. The account is active until that date.

### Tier-Specific Rules

| Tier | Expiry |
|---|---|
| Free | No expiry (ignored) |
| Pro, Team Small/Medium/Large | Expiry required (1/2/5 years or custom date) |
| Organisation, Enterprise | Defaults to no expiry; optional renewal date |
| Project | Fixed 6-month (183-day) pass from payment confirmation; no renewal date choice |

### Pre-Expiry Warnings

The daily `process_expiring_subscriptions` cron sends warning emails at three windows before the expiry date:

- **1 month** before (30 days)
- **1 week** before (7 days)
- **1 day** before (1 day)

Each warning is sent at most once per expiry cycle (idempotent via `UserProfile.last_expiry_warning_stage`).

### At Expiry

When the expiry date passes, the daily `process_expired_subscriptions` cron:

1. **Grace period**: For manually upgraded accounts (no GoCardless subscription), a 7-day grace period is applied before downgrade, matching the GoCardless past-due grace period. GoCardless subscriptions are downgraded immediately (the provider has already notified the user).
2. Downgrades the account to Free.
3. Auto-closes excess surveys beyond the Free tier limit (3), oldest first. Closed surveys are read-only (not deleted). When downgrading from a Project pass, the premium survey is always closed first.
4. Sends a "Subscription Expired" email.

Project passes reuse the same machinery: the pass end date is stored in `subscription_current_period_end`, the warning emails above fire before it, and expiry is handled by `process_expired_subscriptions`. See [Project Pass](#project-pass) for the full expiry and grace-window behaviour.

### Audit and Notification

Manual tier changes are logged via `AuditLog` (recording the admin who made the change, the target user, old/new tier, and expiry date). A notification email is sent to the user via `send_manual_upgrade_email` when upgraded to a paid tier. The expiry date is shown on the profile page and in the subscription portal.

### After Expiry — Lapsed User Signposting

Users who have lapsed see:

- A **LAPSED** warning badge in the navbar and on the profile page (instead of the plain FREE badge).
- A one-time `messages.warning()` flash on their next login (within 14 days of the lapse).

After 14 days, the login signpost stops firing and the user is treated as a regular free user (the LAPSED badge remains).

### Re-Subscribing After Lapse

If a lapsed user re-subscribes (via the checkout flow or a manual upgrade):

- Surveys auto-closed by the previous downgrade (`closed_by_downgrade=True`) are re-opened, up to the new tier's survey limit, in newest-first order.
- Re-opened surveys return to DRAFT status (not auto-published — the author should re-confirm readiness).
- Surveys the user closed manually stay closed.

## Failed Payments & Past Due Accounts

### What Happens with Failed Payments

If a payment fails:

1. **Day 1**: Payment attempt fails
   - You receive an email notification
   - Account remains active
   - Payment retry is attempted automatically

2. **Day 3**: First retry
   - Payment attempt made again
   - Email reminder sent

3. **Day 7**: Second retry
   - Final automatic retry
   - Final warning email

4. **Day 10**: Subscription suspended
   - Account marked as "Past Due"
   - Access to paid features is limited
   - All data remains safe

### Resolving Past Due Status

To fix a past due account:

1. Log in to CheckTick
2. Go to **Profile** > **Subscription**
3. Click **Update Payment Method**
4. Enter valid payment details
5. Payment is processed immediately
6. Access is restored within minutes

## Refunds & Cancellation Policy

### Refund Policy

In accordance with UK Consumer Contracts Regulations:

- **14-day right to cancel** for consumers on initial subscriptions
- **No automatic refunds** on subscription renewals or unused subscription periods
- We may grant refunds at our discretion beyond the 14-day period - contact us to discuss
- **Pro-rated refunds** for annual plans are supported via the platform admin billing view. The refund amount is calculated as `amount × (days_remaining / total_days)`, rounded to the nearest penny. Monthly subscriptions always refund the full amount.

### Requesting a Refund

To request a refund within the 14-day cancellation period:

1. Email us at [support@checktick.uk](mailto:support@checktick.uk)
2. Include your account email and order number
3. Refunds are processed within 14 days of the cancellation request
4. Refunds go back to the original payment method

For more details, see our [Refund Policy](/docs/refund-policy/).

## Team & Organisation Billing

### How Team Billing Works

- **One billing owner**: The team creator owns the subscription
- **Shared features**: All team members get access to team features
- **Per-team pricing**: Each team is billed separately
- **Member changes**: Adding/removing members doesn't affect billing until next renewal

### Organisation Billing

Organisations are billed per user per month, with a choice of monthly or
annual billing cycle set by the platform admin:

- **Base rate**: £12/user/month (inc VAT) at the default `VAT_RATE=0.20`, derived from the `BASE_SEAT_PRICE_EX_VAT` setting (£10 ex VAT)
- **Annual billing**: When the org's billing cycle is set to annual, the annual discount (`ANNUAL_DISCOUNT_PERCENT`, default 16.6667%) is applied to the monthly rate × 12. The platform admin sets this per-organisation in the org form.
- **Minimum commitment**: Contact sales
- **Invoice billing**: Available for organisations. The invoiced workflow
  (no Direct Debit) is:
  1. **Quote**: the platform admin runs "Send checkout emails" — this is the
     quotation to the billing contact (status: Quote Sent).
  2. **Invoice**: run the "Complete setup — invoiced" action, enter the
     agreed annual amount, and choose **Send invoice** — this records a
     pending `Payment` (with the ex-VAT / VAT breakdown) and emails a
     branded VAT invoice with the invoice number as the BACS reference
     (30-day due date). The organisation is *not* activated yet.
  3. **Activate**: once the payment clears (BACS/cheque), run the same
     action again with **Payment received — confirm & activate** — the
     pending invoice is confirmed (no duplicate payment record) and the
     organisation setup is completed. The Payment row feeds the platform
     admin billing view and the HMRC VAT CSV export.
- **Appraisal seats**: Appraisal seats are clinicians only (Responsible Officer, appraisers, and appraisees). Patients and colleague raters are respondents and do not use a seat. See [Appraisal (Organisation tier)](#appraisal-organisation-tier).

### Switching Billing Cycle

Existing subscribers can switch between monthly and annual billing at any time
from the subscription portal. Because GoCardless doesn't support changing the
`interval_unit` on an existing subscription, switching cancels the current
subscription and creates a new one with the new billing cycle, reusing the
existing Direct Debit mandate (no re-authorisation needed).

- **Monthly → Annual**: The new annual subscription charges the discounted
  annual amount on the next billing date.
- **Annual → Monthly**: The new monthly subscription charges the standard
  monthly amount on the next billing date.
- The old subscription remains active until the end of its current billing
  period; the new subscription starts immediately.

### Managing Team Members

Team admins can:

- Add members (up to team limit)
- Remove members (immediate access revocation)
- Change member roles
- Transfer team ownership

**Billing impact:**

- Adding members: No immediate charge, reflected in next renewal
- Removing members: Access ends immediately, credit applied to next billing
- Over limit: Must upgrade team size or remove members

## Security & Privacy

### Payment Security

- All payments processed by a **PCI-compliant payment provider**
- CheckTick never stores complete payment card or bank details
- SSL/TLS encryption for all payment pages
- Strong Customer Authentication (SCA) for card payments

### Data Protection

- Your subscription data is encrypted
- Payment history is secure and private
- Billing emails use encrypted connections
- GDPR compliant data handling

### Rate Limiting

For security, billing operations are rate-limited:

- **Subscription cancellation**: 5 attempts per hour
- **Checkout start**: 10 attempts per hour per user
- **Webhook callbacks**: 100 per minute per IP
- **Platform-admin refund action**: 20 attempts per hour per superuser

Webhook callbacks are accepted only when the provider signature is valid and a webhook secret is configured. Each event is deduplicated by its provider event id (recorded in the `WebhookEvent` table) so a replayed webhook cannot re-run handlers or duplicate payment records (F14).

## Invoices & Receipts

### Accessing Invoices

1. Log in to CheckTick
2. Go to **Profile** > **Payment History**
3. Click **Download Invoice** next to any payment

### Invoice Details

Each invoice includes:

- Invoice number
- Billing date
- Payment amount
- VAT/Tax details (if applicable)
- Payment method
- Subscription period

### VAT for UK Customers

- UK VAT at the configured `VAT_RATE` (default 20%) applies to all customers
- VAT is automatically computed from the ex-VAT base at checkout
- VAT invoices are available for download

## Troubleshooting

### Common Issues

**"Payment failed" error:**

- Check payment details are correct
- Ensure sufficient funds available
- Try a different payment method
- Contact your bank to authorize the payment

**"Subscription not updating" issue:**

- Wait 5 minutes for webhook processing
- Refresh the page
- Clear browser cache
- Contact support if persists

**"Cannot cancel subscription" error:**

- You may have hit the rate limit (5 per hour)
- Wait an hour and try again
- Organisation members cannot self-cancel
- Contact support for assistance

**"Survey limit exceeded" after downgrade:**

- This is expected behavior
- Oldest surveys are auto-closed
- Check your email for the list of closed surveys
- Upgrade again to reopen surveys

### Getting Help

If you encounter billing issues:

**For FREE and PRO users:**

- Check the [FAQ section](/docs/getting-started/#frequently-asked-questions)
- Visit [Community Discussions](https://github.com/eatyourpeas-ltd/checktick/discussions)
- Email support: [support@checktick.uk](mailto:support@checktick.uk)

**For ORganisaTION and ENTERPRISE users:**

- Priority support email: [enterprise@checktick.uk](mailto:enterprise@checktick.uk)
- Phone support (if applicable to your plan)
- Dedicated account manager (Enterprise only)

## Self-Hosted Deployments

If you're running CheckTick in self-hosted mode:

### Configuration

Set in your `.env` file:
```bash
SELF_HOSTED=true
```

### What This Means

- **No billing integration**: Payment features are completely disabled
- **Enterprise features**: All users get Enterprise-tier features automatically
- **No subscription required**: Unlimited surveys, members, and features
- **No payment UI**: Billing pages and upgrade prompts are hidden
- **Full control**: You manage your own infrastructure and costs

### Self-Hosted Costs

- **Software**: Free and open source
- **Infrastructure**: Your responsibility (servers, databases, storage)
- **Support**: Community support via GitHub Discussions
- **Updates**: Manage your own version updates

For self-hosting setup instructions, see the [Self-Hosting Guide](/docs/self-hosting/).

## Legal & Terms

### Terms of Service

By subscribing to CheckTick, you agree to:

- Our [Terms of Service](/docs/terms-of-service/)
- Our [Privacy Notice](/docs/privacy-notice/)
- Our [Refund Policy](/docs/refund-policy/)

### Data Retention

- **Active subscriptions**: All data retained indefinitely
- **Cancelled subscriptions**: Data retained for 90 days on Free tier
- **Closed surveys**: Retained indefinitely unless manually deleted
- **Deleted accounts**: Data removed after 30-day grace period

For more details, see our [Data Governance](/docs/data-governance/) documentation.

## Contact Sales

For Organisation or Enterprise plans:

- **Email**: [sales@checktick.uk](mailto:sales@checktick.uk)
- **Custom quotes**: Volume discounts available
- **Annual contracts**: Significant savings on yearly billing
- **Invoice billing**: Available for large organisations

## Next Steps

- [Compare all plans and pricing](/pricing/)
- [Create a free account](/signup/)
- [Read the Getting Started Guide](/docs/getting-started/)
- [Learn about Account Types](/docs/getting-started-account-types/)
