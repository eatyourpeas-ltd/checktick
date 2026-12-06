---
title: "Data Protection Impact Assessment (DPIA) — Appraisal Workflow"
category: dspt-1-confidential-data
---

# Data Protection Impact Assessment (DPIA) — Appraisal Workflow

**Project:** {{ platform_name }} Appraisal Workflow (GMC-style multisource / 360° feedback)
**Date:** 06/12/2026
**Supersedes:** the appraisal addendum in `dpia-survey-platform.md` (retained there as a summary)
**Lead:** {{ siro_name }}
**Status:** Assessment complete; SIRO/DPO sign-off required before live appraisals

## 1. Description of Processing

Designated bodies (hospital appraisal departments, Responsible Officers) run structured multisource feedback for named clinicians. For each appraisee, one survey per appraisal cycle collects:

- **Patient feedback** — anonymous, via unlisted QR code or link; no login, no token.
- **Colleague feedback** — pseudonymous, via single-use invitation tokens approved by the appraiser; the token carries rater-role category values (e.g. peer, supervisor).
- **Self-assessment** — the appraisee, on the same items, via a single-holder token.

Responses are encrypted at rest with the survey's encryption key wrapped by the **organisation master key** — deliberately not by any individual's credentials, so the appraisee cannot read or alter results. Reports are generated as versioned snapshots at release. The platform processes this data as **processor**; the organisation is the **controller** (see the platform DPIA §5 addendum on role confirmation).

## 2. Necessity and Proportionality

- Collection is limited to the organisation's adopted instrument; item-level minimum thresholds suppress small-population results.
- Patients are anonymous by design and are not asked for identifiers.
- Colleague raters are pseudonymous; identity is never shown in reporting by default, and — since the December 2026 opt-in change — **cannot be disclosed at all unless the organisation's Responsible Officer has opted in** to rater identification, and then only via a co-signed exception review.
- The alternative (manual paper 360s) offers weaker confidentiality, no audit trail, and poorer proportionality of retention; the platform's fixed retention windows are shorter than common manual practice.

## 3. The Rater Identification Opt-In (December 2026 change)

The exception-review workflow is gated by an organisation-level setting (`Organization.allow_rater_unmasking`, default **disabled**):

| State | Effect |
| :--- | :--- |
| **Not opted in** (default) | No workflow exists that can link a response to a rater. Exception reviews cannot be raised, decided, or have linkage viewed. |
| **Opted in** | The appraiser may raise an exception review; disclosure additionally requires the Responsible Officer's co-signature (two-party control; the raiser cannot self-approve). All steps audit-logged. |

- The opt-in decision belongs to the organisation, under its own appraisal policy and its DPO's advice. CheckTick provides and audits the mechanism and exercises no judgment.
- Opting out freezes the workflow: pending reviews cannot be decided, approved linkages cannot be viewed.
- The organisation's opt-in status is displayed to raters on the survey's tokens page, with a link to the privacy notice.
- Every setting change is audit-logged at Warning severity.

## 4. Risk Assessment & Mitigation

| Risk Identified | Level | Mitigation |
| :--- | :--- | :--- |
| **Special category data** — feedback about a named clinician may contain health information | High | Organisation-key-wrapped encryption at rest; role-scoped access (RO, appraiser, distributor-appraisee); released reports visible only to appraisee/appraiser/RO; Article 9 condition confirmed per organisation by the controller with DPO support. |
| **Unjustified disclosure of a rater's identity** | High | Default-off opt-in (no disclosure path at all unless the RO opts in); two-party co-signature by a different user; every step audit-logged; released report records only that a review occurred, never its content. |
| **Organisation enables opt-in without informing raters** | Med | Opt-in status shown on the tokens page for every appraisal survey; Terms §5.4 and Privacy Notice §11.5 state the mechanism; the organisation is reminded in-product that its privacy information must cover it. Controller responsibility — platform provides the surface, not the briefing. |
| **Re-identification from small populations** | Low | Results below the minimum-response threshold (default 5) suppressed; released reports are aggregate counts/percentages per rater population. |
| **Appraisee reads or alters feedback** | Low | Survey key wrapped with the organisation master key; the appraisee holds no key path; distributor role excludes results access entirely. |
| **Appraiser turnover / key loss** | Low | RO recovers surveys with the organisation master key and re-wraps for the incoming appraiser; recovery logged at Critical severity. |
| **Excessive retention** | Low | Auto-deletion pipeline applies (soft deletion at retention end, hard deletion after a 30-day grace, cryptographic key erasure). Nominations are cycle-scoped. Retention extension requires justification and is audit-logged. |

## 5. Retention

- Responses: encrypted at rest until the survey's retention period ends, then soft-deleted and hard-deleted (including cryptographic key erasure) by the daily governance job.
- Nominations: cycle-scoped, discarded at cycle close.
- Report snapshots: versioned and immutable at release; retained with the appraisal record for the period the controller sets — to be confirmed by the DPO per organisation contract; the platform default retention applies until agreed otherwise.
- Rater identification opt-in setting and its audit trail: retained for the life of the organisation record, as part of the accountability record.

## 6. Consultation & Controllership

- The organisation is the controller for appraisal survey content; the RO owns the decision to opt in to rater identification. The platform's Terms (§5.4) and Privacy Notice (§11.5) document this allocation.
- Ratification: this assessment requires SIRO and DPO sign-off before the workflow is used for live appraisals. If the opt-in mechanism changes shape (e.g. per-appraisal rather than per-organisation scoping), this DPIA must be revisited.

## 7. Outcome

Residual risk is assessed as **Medium** for identified-rater disclosure — reduced from High by the default-off opt-in, the two-party control, and the audit trail — and **Low** for the remaining risks. Sign-off required before live use.
