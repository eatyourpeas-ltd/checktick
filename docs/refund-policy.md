---
title: Refund Policy
category: None
priority: 3
---

# Refund Policy

**Last Updated: 31 May 2026**

This Refund Policy explains our policies regarding refunds, cancellations, and billing for CheckTick paid subscriptions.

## 1. Overview

CheckTick subscriptions are processed through our secure payment provider. All payments are handled securely, and refunds are subject to this policy.

For self-hosted deployments with `SELF_HOSTED=true`, billing is disabled by default and this refund policy applies only if you enable and operate your own external billing integration.

### 1.1 Key Points

* **14-day right to cancel** for consumers on their initial subscription (see section 4.2)
* We may grant refunds at our discretion beyond the 14-day period
* Subscriptions can be cancelled at any time
* You retain access until the end of your paid period after cancellation

## 2. Subscription Plans

### 2.1 Available Plans

CheckTick offers paid subscriptions for:

* **PRO Tier** (monthly or annual billing)
  * Unlimited surveys
  * Up to 10 editors per survey
  * Community Support

* **ORganisaTION Tier** (monthly or annual billing)
  * All PRO features
  * Unlimited collaborators
  * Viewer roles
  * Priority support

* **ENTERPRISE Tier** (custom pricing and contract)
  * All ORganisaTION features
  * Custom branding
  * SSO/OIDC authentication
  * Dedicated support

### 2.2 Billing Cycle

* **Monthly subscriptions** are billed every month on your subscription date
* **Annual subscriptions** are billed once per year, offering a discount over monthly billing
* All prices are in GBP (£) unless otherwise stated
* Prices exclude applicable taxes (VAT, etc.) which are added at checkout

## 3. Cancellation Policy

### 3.1 How to Cancel

You can cancel your subscription at any time through:

* Your **Account Settings** in CheckTick
* The **provider-managed billing/mandate flow** (where available)
* Contacting our support team

### 3.2 Effect of Cancellation

When you cancel:

* Your subscription will **not** automatically renew
* You **retain full access** to paid features until the end of your current billing period
* After your paid period ends, your account will be **downgraded to FREE tier**
* Your surveys and data are **not deleted**, but will be subject to FREE tier limits

### 3.3 Downgrading

When downgrading from a paid tier to FREE:

* You **must have 3 or fewer surveys** before downgrading is allowed
* If you have more than 3 surveys, you must delete the excess surveys first
* After downgrading, you are limited to 3 surveys maximum
* Collaboration features are disabled
* You cannot create new surveys until you are below the 3-survey limit

## 4. Refund Policy

### 4.1 General Refund Policy

We want you to be happy with CheckTick. If you're not satisfied, we may grant refunds at our discretion beyond the statutory 14-day period. Contact us at [support@checktick.uk](mailto:support@checktick.uk) to discuss your situation.

Refunds are processed through our payment provider. This does not affect your statutory rights as a consumer in relation to products which are not as described, faulty, or not fit for purpose.

### 4.1A Operational Refund Policy (Hosted Reference Deployment)

For platform-admin initiated refunds in the hosted reference deployment:

* Refund automation supports **full-payment refunds** for all billing cycles
* **Partial (pro-rata) refunds** are supported for **annual subscriptions** only, calculated as `amount × (days_remaining / total_days)`. Monthly subscriptions always refund the full amount.
* Operators must provide a **reason code** for each refund request
* If the reason code is **Other**, a free-text explanation is required
* Refund status is reconciled from provider webhook events and recorded in audit metadata

Alternative hosted providers or custom self-hosted integrations may support different workflows; adapt policy enforcement and webhook mappings to match your provider and legal obligations.

### 4.2 Consumer Right to Cancel (14-Day Cooling Off Period)

If you are a consumer, you have the right to cancel your subscription within **14 days** of your initial purchase without giving any reason. This is in accordance with UK Consumer Contracts Regulations.

**How to exercise your right to cancel:**

* Contact us at [support@checktick.uk](mailto:support@checktick.uk) before the 14-day period expires
* To meet the cancellation deadline, you must send your cancellation request before the 14-day period expires

**Effect of cancellation:**

* We will reimburse all payments received from you
* Reimbursement will be made within 14 days of being informed of your cancellation
* The same payment method used for the original transaction will be used for the refund
* No fees will be charged for the reimbursement

**Important:**

* The right to cancel applies only to your **initial subscription**, not to automatic renewals
* There are **no refunds on unused subscription periods** for renewals

### 4.3 Additional Refund Circumstances

Beyond the 14-day consumer right to cancel, we may provide refunds in these circumstances (at our discretion):

**1. Service Unavailability**

* If the Service is unavailable for more than 72 consecutive hours due to our fault
* Refund: Pro-rated amount for downtime exceeding 72 hours

**2. Duplicate Charges**

* If you were charged multiple times for the same subscription period
* Refund: Full refund of duplicate charges

**3. Billing Errors**

* If you were charged incorrectly due to a system error
* Refund: Amount of the incorrect charge

**4. Technical Issues**

* If a critical bug prevents you from using core features for more than 7 days
* Refund: Pro-rated amount for the affected period
* Condition: Must be reported promptly and confirmed by our support team

### 4.4 Not Eligible for Refund

The following situations are **not** eligible for refunds:

* Requests made after the 14-day cancellation period (for first-time subscribers)
* Renewal charges (subscriptions that auto-renew) - see section 4.2
* Unused portions of subscription periods
* Account termination due to Terms of Service violations
* Features not meeting your expectations (unless they are genuinely broken)
* Your encryption keys being lost (this is your responsibility)
* Third-party payment processor fees
* Wire transfer payments (see section 4.6)

### 4.5 Annual Subscriptions

For annual subscriptions:

* 14-day consumer right to cancel applies to first-time subscribers only (full refund)
* After 14 days or once the service has been used, refunds are only available for service unavailability or technical issues
* Pro-rated refunds are supported via the platform admin billing view. The refund amount is calculated as `amount × (days_remaining / 365)`, rounded to the nearest penny. For example, cancelling after 6 months of a 12-month annual subscription refunds approximately 50% of the annual charge.
* Pro-rated refunds may be considered for exceptional circumstances at our discretion

### 4.6 Wire Transfer Payments

Orders where payments are made via wire transfer are not protected under the Consumer Credit Act and are therefore not eligible for a refund through standard processes. However, for transactions above £100 (or equivalent), you may be entitled to a refund at our discretion.

## 5. How to Request a Refund

### 5.1 Request Process

To request a refund:

1. **Contact Support**
   * Email: [support@checktick.uk](mailto:support@checktick.uk)
   * Include your account email and subscription details
   * Explain the reason for your refund request

2. **Provide Information**
   * Transaction ID or receipt
   * Date of charge
   * Description of the issue (if applicable)

3. **Review**
   * We will review your request within 5 business days
   * We may request additional information to verify your claim

4. **Decision**
   * You will receive a decision via email
   * Approved refunds are processed through our payment provider

### 5.2 Processing Time

* Approved refunds are typically processed within 5-10 business days
* The refund will be returned to your original payment method
* Bank processing times may vary (typically 3-10 business days after our payment provider processes the refund)

## 6. Upgrades and Downgrades

### 6.1 Upgrading

When you upgrade from one tier to another:

* The upgrade takes effect immediately
* You are charged the difference for the remainder of the current billing period
* Your next billing date remains the same
* Example: Upgrading from PRO (£12/month) to Team Small (£75/month) on day 15 of 30 costs approximately £31.50

### 6.2 Downgrading

When you downgrade:

* The downgrade takes effect at the end of your current billing period
* You retain access to the higher tier until the period ends
* You are **not** refunded for the unused portion of the higher tier
* Your next charge will be at the lower tier rate

## 7. Failed Payments

### 7.1 Payment Retry

If a payment fails:

* Our payment provider will automatically retry the payment several times
* We will notify you via email
* Your access to paid features may be suspended during this time

### 7.2 Access During Failed Payment

* We provide a grace period (typically 7 days) after payment failure
* After the grace period, your account may be downgraded to FREE tier
* Once payment is resolved, your access is restored

### 7.3 Resolving Payment Issues

To resolve payment issues:

* Update your payment method in your account settings
* Contact us if you need assistance at [support@checktick.uk](mailto:support@checktick.uk)

## 8. Taxes and Fees

### 8.1 VAT and Sales Tax

* Prices displayed at checkout include any applicable taxes (VAT)
* UK VAT (20%) applies to all customers
* All tax calculations and remittance are handled automatically

### 8.2 Transaction Fees

* Payment processing fees are included in the displayed price
* Transaction fees are **not refundable** even if a refund is granted

## 9. Enterprise Contracts

### 9.1 Custom Terms

ENTERPRISE tier subscriptions may have custom refund terms specified in your contract. These custom terms take precedence over this general Refund Policy.

### 9.2 Contact for Enterprise

For enterprise refund inquiries, please contact your account manager or our enterprise support team.

## 10. Chargebacks

### 10.1 Dispute Process

You agree to contact us prior to raising a request for a chargeback or any dispute with your bank.

If you dispute a charge with your bank (chargeback):

* Your account will be immediately suspended
* We will provide evidence of the transaction to refute invalid chargeback requests
* If you dispute a legitimate charge without merit or legitimate reason, we reserve the right to prohibit you from using our services
* If the chargeback is upheld, your account may be permanently closed
* Chargeback fees may be charged to your account

### 10.2 Avoiding Chargebacks

Please contact us **before** initiating a chargeback. Most issues can be resolved through our support team and refund process.

## 11. Free Tier

The FREE tier is provided at no cost and does not involve any payments or refunds.

## 12. Changes to This Policy

We may update this Refund Policy from time to time. We will:

* Update the "Last Updated" date at the top
* Notify you of material changes via email
* Give you reasonable time to review changes

Changes do not apply retroactively to refund requests made before the change.

## 13. Contact Us

For refund requests or questions about this policy:

* **Email:** [support@checktick.uk](mailto:support@checktick.uk)
* **GitHub Issues:** [https://github.com/eatyourpeas-ltd/checktick/issues](https://github.com/eatyourpeas-ltd/checktick/issues)
* **Documentation:** [https://checktick.uk/docs/](https://checktick.uk/docs/)

## 14. Dispute Resolution

If you are not satisfied with our response to a refund request:

1. **Internal Review:** Request an escalation to a senior team member
2. **Legal Options:** See the Dispute Resolution section in our Terms of Service

## 15. Fair Usage

We reserve the right to deny refund requests that appear to be:

* Abuse of the refund policy (repeated refund requests)
* Fraudulent activity
* Violations of our Terms of Service

---

**Last Updated: 31 May 2026**

We strive to be fair and transparent with our refund policy. If you have any questions or concerns, please don't hesitate to contact us. We're here to help!
