from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models
from django.db.models import Q
from django.utils import timezone

# Read-only retention window for surveys auto-closed on downgrade/lapse
# (e.g. an expired Project pass). Matches the published terms: closed
# surveys stay read-only and exportable for 90 days, then the standard
# retention service soft/hard-deletes them. Upgrade within the window
# reopens and cancels the deletion.
DEFAULT_LAPSED_SURVEY_RETENTION_DAYS = 90

User = get_user_model()


class SiteBranding(models.Model):
    """Singleton-ish model storing project-level branding and theme overrides.

    Use get_or_create(pk=1) to manage a single row.
    """

    DEFAULT_THEME_CHOICES = [
        ("checktick-light", "CheckTick Light"),
        ("checktick-dark", "CheckTick Dark"),
    ]

    default_theme = models.CharField(
        max_length=64, choices=DEFAULT_THEME_CHOICES, default="checktick-light"
    )
    icon_url = models.URLField(blank=True, default="")
    icon_file = models.FileField(upload_to="branding/", blank=True, null=True)
    # Optional dark icon variants
    icon_url_dark = models.URLField(blank=True, default="")
    icon_file_dark = models.FileField(upload_to="branding/", blank=True, null=True)
    font_heading = models.CharField(max_length=512, blank=True, default="")
    font_body = models.CharField(max_length=512, blank=True, default="")
    font_css_url = models.URLField(blank=True, default="")

    # DaisyUI preset theme selections (generates CSS from these)
    theme_preset_light = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="DaisyUI preset theme for light mode (e.g., 'nord', 'cupcake', 'light'). Defaults to BRAND_THEME_PRESET_LIGHT setting.",
    )
    theme_preset_dark = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="DaisyUI preset theme for dark mode (e.g., 'business', 'dark', 'synthwave'). Defaults to BRAND_THEME_PRESET_DARK setting.",
    )

    # Raw CSS variable declarations for themes, after normalization to DaisyUI runtime vars
    # These are generated from theme_preset_* or can be custom CSS from daisyUI theme builder
    theme_light_css = models.TextField(blank=True, default="")
    theme_dark_css = models.TextField(blank=True, default="")

    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # pragma: no cover
        return f"Site Branding (theme={self.default_theme})"


class UserEmailPreferences(models.Model):
    """User preferences for email notifications.

    Each user has one preferences object (created on demand).
    Controls granularity of email notifications for various system events.
    """

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="email_preferences"
    )

    # Account-related emails (always sent regardless of preferences for security)
    send_welcome_email = models.BooleanField(
        default=True,
        help_text="Send welcome email when account is created (recommended)",
    )
    send_password_change_email = models.BooleanField(
        default=True,
        help_text="Send notification when password is changed (security feature)",
    )

    # Survey-related emails (optional)
    send_survey_created_email = models.BooleanField(
        default=False,
        help_text="Send notification when you create a new survey",
    )
    send_survey_deleted_email = models.BooleanField(
        default=False,
        help_text="Send notification when you delete a survey",
    )
    send_survey_published_email = models.BooleanField(
        default=False,
        help_text="Send notification when a survey is published",
    )

    # Organization/team emails
    send_team_invitation_email = models.BooleanField(
        default=True,
        help_text="Send notification when you're invited to an organization",
    )
    send_survey_invitation_email = models.BooleanField(
        default=True,
        help_text="Send notification when you're added to a survey team",
    )

    # Future: logging-related notifications (for integration with logging system)
    # These will be used when logging/signals feature is implemented
    notify_on_error = models.BooleanField(
        default=True,
        help_text="Send email notifications for system errors affecting your surveys",
    )
    notify_on_critical = models.BooleanField(
        default=True,
        help_text="Send email notifications for critical issues",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "User Email Preference"
        verbose_name_plural = "User Email Preferences"

    def __str__(self) -> str:  # pragma: no cover
        return f"Email Preferences for {self.user.username}"

    @classmethod
    def get_or_create_for_user(cls, user):
        """Get or create email preferences for a user with defaults."""
        preferences, created = cls.objects.get_or_create(user=user)
        return preferences


class UserLanguagePreference(models.Model):
    """User language preference for interface localization.

    Stores the user's preferred language for the application UI.
    Used by custom middleware to set the active language.
    """

    user = models.OneToOneField(
        User, on_delete=models.CASCADE, related_name="language_preference"
    )
    language = models.CharField(
        max_length=10,
        choices=settings.LANGUAGES,
        default=settings.LANGUAGE_CODE,
        help_text="Preferred language for the application interface",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "User Language Preference"
        verbose_name_plural = "User Language Preferences"

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.user.username}: {self.get_language_display()}"

    @classmethod
    def get_or_create_for_user(cls, user):
        """Get or create language preference for a user with default."""
        preference, created = cls.objects.get_or_create(
            user=user, defaults={"language": settings.LANGUAGE_CODE}
        )
        return preference


class UserOIDC(models.Model):
    """OIDC authentication details for users who authenticate via SSO.

    This model stores OIDC-specific information for users who authenticate
    through OpenID Connect providers (Google, Azure AD, etc.).
    Only created for users who use OIDC authentication.
    """

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="oidc")
    provider = models.CharField(
        max_length=100, help_text="OIDC provider identifier (e.g., 'google', 'azure')"
    )
    subject = models.CharField(
        max_length=255,
        unique=True,
        help_text="Unique subject identifier from the OIDC provider",
    )
    email_verified = models.BooleanField(
        default=False,
        help_text="Whether the email address has been verified by the OIDC provider",
    )
    signup_completed = models.BooleanField(
        default=False,
        help_text="Whether the user has completed the signup process (account type selection, etc.)",
    )
    key_derivation_salt = models.BinaryField(
        help_text="Unique salt for deriving encryption keys from OIDC identity"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "User OIDC Authentication"
        verbose_name_plural = "User OIDC Authentications"
        indexes = [
            models.Index(fields=["provider", "subject"]),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.user.username} ({self.provider})"

    @classmethod
    def get_or_create_for_user(cls, user, provider, subject, email_verified=False):
        """Get or create OIDC record for a user with default salt generation."""
        import os

        oidc_record, created = cls.objects.get_or_create(
            user=user,
            defaults={
                "provider": provider,
                "subject": subject,
                "email_verified": email_verified,
                "key_derivation_salt": os.urandom(32),
            },
        )
        if not created and email_verified and not oidc_record.email_verified:
            # get_or_create applies ``defaults`` only on create. Without this
            # refresh a record created before the provider reported
            # email_verified keeps the stale False, so the
            # email_confirmed_required exemption (and the prune cron's
            # OIDC exclusion) never applies to the user.
            oidc_record.email_verified = email_verified
            oidc_record.save(update_fields=["email_verified"])
        return oidc_record, created


class UserProfile(models.Model):
    """User account tier and payment information.

    Manages account tiers, payment tracking, and enterprise branding features.
    Every user has one profile (created automatically on signup).
    """

    # Account tiers
    class AccountTier(models.TextChoices):
        FREE = "free", "Free"
        PROJECT = "project", "Project"
        PRO = "pro", "Professional"
        TEAM_SMALL = "team_small", "Team Small"
        TEAM_MEDIUM = "team_medium", "Team Medium"
        TEAM_LARGE = "team_large", "Team Large"
        ORGANIZATION = "organization", "Organization"
        ENTERPRISE = "enterprise", "Enterprise"

    # Payment subscription status
    class SubscriptionStatus(models.TextChoices):
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past Due"
        CANCELED = "canceled", "Canceled"
        TRIALING = "trialing", "Trialing"
        INCOMPLETE = "incomplete", "Incomplete"
        INCOMPLETE_EXPIRED = "incomplete_expired", "Incomplete Expired"
        UNPAID = "unpaid", "Unpaid"
        NONE = "none", "None"  # For FREE tier or self-hosted

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="profile")

    # Email confirmation
    email_confirmed = models.BooleanField(default=False)
    # Email confirmation token fields for storing tokens directly in profile
    email_confirmation_token = models.CharField(max_length=64, blank=True, null=True)
    email_confirmation_token_expires = models.DateTimeField(blank=True, null=True)

    # Account tier and limits
    account_tier = models.CharField(
        max_length=20,
        choices=AccountTier.choices,
        default=AccountTier.FREE,
        help_text="Current account tier determining feature access",
    )

    # Payment tracking (generic provider-agnostic)
    payment_provider = models.CharField(
        max_length=50,
        blank=True,
        default="",
        help_text="Payment provider name (e.g., 'ryft', 'stripe')",
    )
    payment_customer_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Customer ID from payment provider",
    )
    payment_subscription_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Subscription ID from payment provider",
    )
    payment_mandate_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Mandate ID from payment provider (GoCardless)",
    )
    subscription_status = models.CharField(
        max_length=30,
        choices=SubscriptionStatus.choices,
        default=SubscriptionStatus.NONE,
        help_text="Current subscription status",
    )
    subscription_current_period_end = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the current subscription period ends",
    )

    # Cached resolved pricing from the most recent checkout. Populated by
    # billing.create_subscription_for_user when the subscription is created, so
    # the webhook handler can record the actually-charged amount (including any
    # applied promotion) on the Payment record rather than the base tier price.
    # Stored in pence. Inc-VAT is recomputed from ex-VAT and VAT_RATE at read
    # time via checktick_app.core.pricing to stay consistent with the env.
    last_checkout_amount_ex_vat = models.IntegerField(
        default=0,
        help_text="Ex-VAT pence actually charged at the most recent checkout "
        "(includes any applied promotion). Used by the payment webhook to "
        "create an accurate Payment record.",
    )
    last_checkout_applied_promotion = models.ForeignKey(
        "core.Promotion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="applied_checkouts",
        help_text="Promotion applied at the most recent checkout, if any.",
    )
    last_checkout_effective_tier = models.CharField(
        max_length=30,
        blank=True,
        default="",
        help_text="Effective tier after any tier-override promotion at the most "
        "recent checkout. May differ from account_tier when a promotion "
        "upgrades the subscriber.",
    )
    last_checkout_billing_cycle = models.CharField(
        max_length=10,
        choices=[("monthly", "Monthly"), ("annual", "Annual")],
        default="monthly",
        help_text="Billing cycle selected at the most recent checkout (monthly or "
        "annual). Used by the payment webhook to create an accurate Payment "
        "record with the correct interval and amount.",
    )

    # Enterprise branding (UI-based, only for Enterprise tier or self-hosted)
    custom_branding_enabled = models.BooleanField(
        default=False,
        help_text="Whether user can customize platform branding (Enterprise only)",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    tier_changed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the account tier was last changed",
    )
    # Idempotency flag for pre-expiry warning emails. Each of the three
    # warning windows (1 month, 1 week, 1 day before expiry) records the
    # timestamp of the most recent warning sent, so the daily
    # process_expiring_subscriptions command does not re-send within a
    # window. Reset to NULL when the subscription is renewed or extended.
    last_expiry_warning_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the most recent pre-expiry warning email was sent. "
        "Used for idempotency by process_expiring_subscriptions.",
    )
    # Tracks which expiry-warning window has been sent ("1month", "1week",
    # "1day", or blank). Cleared on renewal/extension so warnings restart
    # for the new expiry date.
    last_expiry_warning_stage = models.CharField(
        max_length=10,
        blank=True,
        default="",
        help_text="Most recent pre-expiry warning stage sent "
        "(1month / 1week / 1day). Blank when none sent yet.",
    )
    # Idempotency tracking for unconfirmed-account removal warnings. The
    # daily ``prune_unconfirmed_users`` command sends a 1-week and 1-day
    # warning before deactivating/deleting an unconfirmed account. These
    # fields record the most recent stage sent so warnings are not re-sent.
    # Cleared when the user confirms their email.
    unconfirmed_warning_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the most recent unconfirmed-account removal warning "
        "was sent. Used for idempotency by prune_unconfirmed_users.",
    )
    unconfirmed_warning_stage = models.CharField(
        max_length=10,
        blank=True,
        default="",
        help_text="Most recent unconfirmed-account warning stage sent "
        "(1week / 1day). Blank when none sent yet.",
    )

    class Meta:
        verbose_name = "User Profile"
        verbose_name_plural = "User Profiles"

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.user.username} - {self.get_account_tier_display()}"

    @classmethod
    def get_or_create_for_user(cls, user):
        """Get or create profile for a user with defaults."""
        profile, created = cls.objects.get_or_create(user=user)
        return profile

    def get_effective_tier(self) -> str:
        """Get the effective account tier considering self-hosted mode.

        In self-hosted mode (SELF_HOSTED=true), all users get Enterprise features.
        Otherwise, returns the actual account tier.
        """
        if getattr(settings, "SELF_HOSTED", False):
            return self.AccountTier.ENTERPRISE
        return self.account_tier

    def is_tier_at_least(self, tier: str) -> bool:
        """Check if user's effective tier is at least the specified tier.

        Tier hierarchy: FREE < PRO < ORGANIZATION < ENTERPRISE
        """
        tier_order = {
            self.AccountTier.FREE: 0,
            self.AccountTier.PROJECT: 1,
            self.AccountTier.PRO: 2,
            self.AccountTier.ORGANIZATION: 3,
            self.AccountTier.ENTERPRISE: 4,
        }
        effective = self.get_effective_tier()
        return tier_order.get(effective, 0) >= tier_order.get(tier, 0)

    def can_create_survey(self) -> tuple[bool, str]:
        """Check if user can create a new survey.

        Returns:
            (can_create, reason) - tuple with boolean and error message
        """
        from .tier_limits import check_survey_creation_limit

        return check_survey_creation_limit(self.user)

    def can_add_collaborators(
        self, collaboration_type: str = "editor"
    ) -> tuple[bool, str]:
        """Check if user can add collaborators to surveys.

        Args:
            collaboration_type: 'editor' or 'viewer'

        Returns:
            (can_add, reason) - tuple with boolean and error message
        """
        from .tier_limits import check_collaboration_limit

        return check_collaboration_limit(self.user, collaboration_type)

    def can_customize_branding(self) -> tuple[bool, str]:
        """Check if user can customize platform branding.

        Returns:
            (can_customize, reason) - tuple with boolean and error message
        """
        from .tier_limits import check_branding_permission

        return check_branding_permission(self.user)

    def can_create_sub_organizations(self) -> tuple[bool, str]:
        """Check if user can create sub-organizations.

        Returns:
            (can_create, reason) - tuple with boolean and error message
        """
        from .tier_limits import check_sub_organization_permission

        return check_sub_organization_permission(self.user)

    def upgrade_tier(self, new_tier: str) -> None:
        """Upgrade user to a new tier.

        Args:
            new_tier: The new tier to upgrade to
        """
        if new_tier in self.AccountTier.values:
            self.account_tier = new_tier
            self.tier_changed_at = timezone.now()
            self.save(update_fields=["account_tier", "tier_changed_at", "updated_at"])

    def downgrade_tier(self, new_tier: str) -> tuple[bool, str]:
        """Downgrade user to a lower tier.

        Validates that user meets requirements for the target tier before downgrading.
        For example, FREE tier users cannot have more than 3 surveys.

        Args:
            new_tier: The new tier to downgrade to

        Returns:
            (success, message) - Boolean indicating success and message explaining result
        """
        if new_tier not in self.AccountTier.values:
            return False, f"Invalid tier: {new_tier}"

        # Check if downgrade is allowed based on current usage
        from checktick_app.core.tier_limits import get_tier_limits
        from checktick_app.surveys.models import Survey

        target_limits = get_tier_limits(new_tier)

        # Check survey count if target tier has a limit
        if target_limits.max_surveys is not None:
            survey_count = Survey.objects.filter(
                owner=self.user, is_original=True
            ).count()
            if survey_count > target_limits.max_surveys:
                return False, (
                    f"Cannot downgrade to {new_tier.title()} tier: You currently have "
                    f"{survey_count} surveys, but {new_tier.title()} tier allows a maximum of "
                    f"{target_limits.max_surveys}. Please delete or archive "
                    f"{survey_count - target_limits.max_surveys} survey(s) before downgrading."
                )

        # Downgrade is allowed
        self.account_tier = new_tier
        self.tier_changed_at = timezone.now()
        self.save(update_fields=["account_tier", "tier_changed_at", "updated_at"])
        return True, f"Successfully downgraded to {new_tier.title()} tier"

    def force_downgrade_tier(self, new_tier: str) -> tuple[bool, str]:
        """Force downgrade to a lower tier, auto-closing excess surveys.

        This is used when a subscription is canceled. If the user has more surveys
        than the target tier allows, the oldest surveys will be automatically closed
        (status set to 'closed'). Closed surveys remain read-only - users can view
        and export data but cannot edit or publish them.

        Args:
            new_tier: The new tier to downgrade to

        Returns:
            (success, message) - Boolean indicating success and message explaining result
        """
        if new_tier not in self.AccountTier.values:
            return False, f"Invalid tier: {new_tier}"

        from checktick_app.core.tier_limits import get_tier_limits
        from checktick_app.surveys.models import Survey

        target_limits = get_tier_limits(new_tier)

        # Auto-close excess surveys if target tier has a survey limit
        surveys_closed = 0
        if target_limits.max_surveys is not None:
            # A lapsing Project pass must always close its premium survey:
            # it holds patient data and non-linear layouts that the target
            # (free) tier does not allow, regardless of survey age.
            if self.account_tier == self.AccountTier.PROJECT:
                premium = Survey.objects.filter(
                    owner=self.user,
                    is_project_premium=True,
                ).exclude(status=Survey.Status.CLOSED)
                for survey in premium:
                    now = timezone.now()
                    survey.status = Survey.Status.CLOSED
                    survey.closed_at = now
                    # Start the retention clock: auto-closed surveys are
                    # read-only/exportable and deleted per the retention
                    # schedule if the account stays lapsed (Terms §4.5/§7.2).
                    survey.deletion_date = now + timedelta(
                        days=DEFAULT_LAPSED_SURVEY_RETENTION_DAYS
                    )
                    survey.closed_by_downgrade = True
                    survey.save(
                        update_fields=[
                            "status",
                            "closed_at",
                            "deletion_date",
                            "closed_by_downgrade",
                        ]
                    )
                    surveys_closed += 1

            # Get all active/draft surveys ordered by created_at (oldest first)
            active_surveys = (
                Survey.objects.filter(
                    owner=self.user,
                )
                .exclude(status=Survey.Status.CLOSED)
                .order_by("created_at")
            )

            survey_count = active_surveys.count()
            if survey_count > target_limits.max_surveys:
                # Close the oldest excess surveys
                excess_count = survey_count - target_limits.max_surveys
                surveys_to_close = active_surveys[:excess_count]

                for survey in surveys_to_close:
                    now = timezone.now()
                    survey.status = Survey.Status.CLOSED
                    survey.closed_at = now
                    # Start the retention clock (see the premium loop above).
                    survey.deletion_date = now + timedelta(
                        days=DEFAULT_LAPSED_SURVEY_RETENTION_DAYS
                    )
                    survey.closed_by_downgrade = True
                    survey.save(
                        update_fields=[
                            "status",
                            "closed_at",
                            "deletion_date",
                            "closed_by_downgrade",
                        ]
                    )
                    surveys_closed += 1

        # Perform the downgrade
        self.account_tier = new_tier
        self.tier_changed_at = timezone.now()
        self.save(update_fields=["account_tier", "tier_changed_at", "updated_at"])

        if surveys_closed > 0:
            return True, (
                f"Downgraded to {new_tier.title()} tier. {surveys_closed} survey(s) "
                f"automatically closed (oldest first). You can still view and export "
                f"data from closed surveys."
            )
        return True, f"Successfully downgraded to {new_tier.title()} tier"

    def reopen_surveys_on_upgrade(self, new_tier: str) -> int:
        """Re-open surveys auto-closed by a previous downgrade.

        Called when a user re-subscribes (via GoCardless webhook or manual
        upgrade). Only surveys with ``closed_by_downgrade=True`` are
        considered; surveys the user closed manually stay closed. Surveys
        are re-opened in newest-first order up to the new tier's
        ``max_surveys`` limit. If the new tier has no survey limit
        (``max_surveys is None``), all auto-closed surveys are re-opened.

        The survey is returned to its pre-closure state: DRAFT. We do not
        auto-publish because the author should re-confirm the survey is
        ready to receive responses.

        Args:
            new_tier: The tier the user has been upgraded to.

        Returns:
            The number of surveys re-opened.
        """
        if new_tier not in self.AccountTier.values:
            return 0

        from checktick_app.core.tier_limits import get_tier_limits
        from checktick_app.surveys.models import Survey

        target_limits = get_tier_limits(new_tier)

        # Auto-closed surveys, newest first (re-open the most recent first).
        closed_surveys = Survey.objects.filter(
            owner=self.user,
            status=Survey.Status.CLOSED,
            closed_by_downgrade=True,
            # Skip surveys that have already been soft/hard deleted by the
            # retention service (past the read-only window).
            deleted_at__isnull=True,
        ).order_by("-created_at")

        if not closed_surveys.exists():
            return 0

        # Count currently active (non-closed) surveys to respect the limit.
        active_count = (
            Survey.objects.filter(owner=self.user)
            .exclude(status=Survey.Status.CLOSED)
            .count()
        )

        reopened = 0
        for survey in closed_surveys:
            if (
                target_limits.max_surveys is not None
                and active_count >= target_limits.max_surveys
            ):
                break
            survey.status = Survey.Status.DRAFT
            survey.closed_by_downgrade = False
            # Clear closed_at/closed_by since the closure is being undone,
            # and cancel the scheduled retention deletion.
            survey.closed_at = None
            survey.closed_by = None
            survey.deletion_date = None
            survey.save(
                update_fields=[
                    "status",
                    "closed_by_downgrade",
                    "closed_at",
                    "closed_by",
                    "deletion_date",
                ]
            )
            reopened += 1
            active_count += 1

        return reopened

    def activate_project_pass(self, days: int | None = None) -> None:
        """Activate a Project pass after the one-off payment is confirmed.

        Sets the account to the Project tier with a fixed end date
        (``subscription_current_period_end``) so the existing expiry cron,
        pre-expiry warning emails, and downgrade machinery all treat the pass
        exactly like any other time-limited subscription.
        """
        from django.utils import timezone

        if days is None:
            days = int(getattr(settings, "PROJECT_PASS_DAYS", 183))
        self.account_tier = self.AccountTier.PROJECT
        self.subscription_status = self.SubscriptionStatus.ACTIVE
        self.subscription_current_period_end = timezone.now() + timedelta(days=days)
        self.tier_changed_at = timezone.now()
        # Reset warning tracking so pre-expiry emails restart for the pass.
        self.last_expiry_warning_stage = ""
        self.last_expiry_warning_sent_at = None
        self.save(
            update_fields=[
                "account_tier",
                "subscription_status",
                "subscription_current_period_end",
                "tier_changed_at",
                "last_expiry_warning_stage",
                "last_expiry_warning_sent_at",
                "updated_at",
            ]
        )
        # Re-open surveys auto-closed by a previous lapse (e.g. a prior pass
        # or subscription that expired). Respects the Project survey limit.
        self.reopen_surveys_on_upgrade(self.AccountTier.PROJECT)

    @property
    def project_premium_survey(self):
        """The account's designated Project premium survey, if any."""
        from checktick_app.surveys.models import Survey

        return Survey.objects.filter(owner=self.user, is_project_premium=True).first()

    @property
    def has_active_project_pass(self) -> bool:
        """True while the Project pass is paid for and within its 6 months."""
        from django.utils import timezone

        return (
            self.get_effective_tier() == self.AccountTier.PROJECT
            and self.subscription_current_period_end is not None
            and self.subscription_current_period_end > timezone.now()
        )

    def update_subscription(
        self,
        subscription_id: str,
        status: str,
        current_period_end: timezone.datetime = None,
    ) -> None:
        """Update subscription information from payment provider webhook.

        Args:
            subscription_id: Subscription ID from provider
            status: Subscription status
            current_period_end: When the current period ends
        """
        self.payment_subscription_id = subscription_id
        self.subscription_status = status
        if current_period_end:
            self.subscription_current_period_end = current_period_end
        self.save(
            update_fields=[
                "payment_subscription_id",
                "subscription_status",
                "subscription_current_period_end",
                "updated_at",
            ]
        )


class Payment(models.Model):
    """Record of payment transactions for VAT reporting and audit trail.

    Each successful payment creates a record here for quarterly VAT returns.
    """

    class PaymentStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        CONFIRMED = "confirmed", "Confirmed"
        FAILED = "failed", "Failed"
        REFUNDED = "refunded", "Refunded"

    # Link to user
    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="payments",
        help_text="User who made the payment",
    )

    # Invoice details
    invoice_number = models.CharField(
        max_length=50,
        unique=True,
        help_text="Unique invoice number for VAT purposes",
    )
    invoice_date = models.DateField(help_text="Date of invoice")

    # Payment details
    payment_provider = models.CharField(
        max_length=50,
        default="gocardless",
        help_text="Payment provider (gocardless, manual, etc.)",
    )
    payment_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Payment ID from provider",
    )
    subscription_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="Subscription ID from provider",
    )

    # Tier and billing period
    tier = models.CharField(
        max_length=20,
        help_text="Subscription tier at time of payment",
    )
    billing_period_start = models.DateField(
        null=True,
        blank=True,
        help_text="Start of billing period",
    )
    billing_period_end = models.DateField(
        null=True,
        blank=True,
        help_text="End of billing period",
    )
    billing_cycle = models.CharField(
        max_length=10,
        choices=[("monthly", "Monthly"), ("annual", "Annual")],
        default="monthly",
        help_text="Billing cycle for this payment (monthly or annual)",
    )

    # Amounts (stored in pence/minor currency units)
    amount_ex_vat = models.IntegerField(help_text="Amount excluding VAT in pence")
    vat_amount = models.IntegerField(help_text="VAT amount in pence")
    amount_inc_vat = models.IntegerField(
        help_text="Total amount including VAT in pence"
    )
    vat_rate = models.DecimalField(
        max_digits=5,
        decimal_places=4,
        default=0.20,
        help_text="VAT rate applied (e.g., 0.20 for 20%)",
    )
    currency = models.CharField(max_length=3, default="GBP")

    # Promotion applied at checkout, if any. Stored on the Payment record so the
    # platform admin billing view and VAT CSV export can attribute discounted
    # revenue to a specific promotion for audit and reconciliation.
    applied_promotion = models.ForeignKey(
        "core.Promotion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="payments",
        help_text="Promotion applied at checkout that reduced the charged amount, if any.",
    )
    effective_tier = models.CharField(
        max_length=30,
        blank=True,
        default="",
        help_text="Effective tier after any tier-override promotion at checkout. "
        "May differ from `tier` when a promotion upgraded the subscriber.",
    )

    # Customer details at time of payment (for invoice)
    customer_email = models.EmailField(help_text="Customer email at time of payment")
    customer_name = models.CharField(
        max_length=255,
        blank=True,
        help_text="Customer name/username",
    )

    # Status
    status = models.CharField(
        max_length=20,
        choices=PaymentStatus.choices,
        default=PaymentStatus.PENDING,
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    confirmed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When payment was confirmed",
    )

    class Meta:
        verbose_name = "Payment"
        verbose_name_plural = "Payments"
        ordering = ["-invoice_date", "-created_at"]
        indexes = [
            models.Index(fields=["invoice_date"]),
            models.Index(fields=["status"]),
            models.Index(fields=["user"]),
        ]
        constraints = [
            # F14 defence-in-depth: a provider payment id (e.g. GoCardless
            # ``PM...``) must map to at most one Payment row. The webhook
            # handler's ``WebhookEvent`` idempotency guard is the primary
            # defence against replays; this partial unique constraint is the
            # second layer, so even if the idempotency record is missing a
            # replayed ``payments.confirmed`` cannot create a duplicate
            # Payment row. The constraint is partial (``payment_id != ""``)
            # so manual/offline payments with a blank ``payment_id`` are still
            # allowed — the platform admin refund view and the refundable
            # payments query both anticipate blank ``payment_id`` records.
            models.UniqueConstraint(
                fields=["payment_id"],
                condition=~Q(payment_id=""),
                name="payment_provider_payment_id_unique",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{self.invoice_number} - £{self.amount_inc_vat / 100:.2f} ({self.status})"
        )

    @classmethod
    def generate_invoice_number(cls) -> str:
        """Generate a unique invoice number.

        Format: INV-YYYYMMDD-XXXXXXXX
        """
        from datetime import date
        import uuid

        today = date.today()
        unique_part = uuid.uuid4().hex[:8].upper()
        return f"INV-{today.strftime('%Y%m%d')}-{unique_part}"

    @classmethod
    def create_from_subscription(
        cls,
        user,
        tier: str,
        payment_id: str = "",
        subscription_id: str = "",
        billing_period_start=None,
        billing_period_end=None,
        *,
        billing_cycle: str = "monthly",
        resolved_amount_ex_vat: int | None = None,
        resolved_amount_inc_vat: int | None = None,
        applied_promotion=None,
        effective_tier: str = "",
    ):
        """Create a payment record from a subscription confirmation.

        Args:
            user: Django User instance
            tier: Subscription tier (the tier the user subscribed to)
            payment_id: Payment ID from provider
            subscription_id: Subscription ID from provider
            billing_period_start: Start of billing period
            billing_period_end: End of billing period
            billing_cycle: ``"monthly"`` (default) or ``"annual"``. Used to
                compute the correct amount when no ``resolved_amount_ex_vat``
                is provided (backwards-compat fallback).
            resolved_amount_ex_vat: Ex-VAT pence actually charged at checkout,
                including any applied promotion. When provided, this is used as
                the canonical ex-VAT amount and VAT is computed from it via
                ``settings.VAT_RATE``. When omitted, falls back to the base
                tier price (no promotion) for backwards compatibility.
            resolved_amount_inc_vat: Inc-VAT pence actually charged at checkout.
                When provided, used directly instead of recomputing from
                ``resolved_amount_ex_vat``. Useful for ``set_price`` promotions
                where the inc-VAT amount is the promotion value.
            applied_promotion: ``Promotion`` instance applied at checkout, if
                any. Stored on the Payment record for audit and reconciliation.
            effective_tier: Effective tier after any tier-override promotion.
                May differ from ``tier`` when a promotion upgraded the subscriber.

        Returns:
            Payment instance
        """
        from datetime import date

        from checktick_app.core.pricing import compute_inc_vat, get_tier_amounts

        # Get tier pricing (inc VAT computed from amount_ex_vat and VAT_RATE)
        tier_config = getattr(settings, "SUBSCRIPTION_TIERS", {}).get(tier, {})
        vat_rate = getattr(settings, "VAT_RATE", 0.20)

        if resolved_amount_ex_vat is not None:
            # Promotion-discounted checkout: use the resolved ex-VAT amount as
            # canonical and compute VAT from it via the configured VAT_RATE.
            amount_ex_vat = int(resolved_amount_ex_vat)
            if resolved_amount_inc_vat is not None:
                amount_inc_vat = int(resolved_amount_inc_vat)
            else:
                amount_inc_vat = compute_inc_vat(amount_ex_vat, vat_rate=vat_rate)
            vat_amount = amount_inc_vat - amount_ex_vat
        else:
            # No promotion context provided: fall back to base tier pricing,
            # adjusted for the billing cycle.
            amounts = get_tier_amounts(
                tier, billing_cycle=billing_cycle, vat_rate=vat_rate
            )
            amount_ex_vat = amounts["amount_ex_vat"]
            amount_inc_vat = amounts["amount"]
            vat_amount = amounts["vat_amount"]

        return cls.objects.create(
            user=user,
            invoice_number=cls.generate_invoice_number(),
            invoice_date=date.today(),
            payment_provider="gocardless",
            payment_id=payment_id,
            subscription_id=subscription_id,
            tier=tier,
            billing_period_start=billing_period_start,
            billing_period_end=billing_period_end,
            billing_cycle=billing_cycle,
            amount_ex_vat=amount_ex_vat,
            vat_amount=vat_amount,
            amount_inc_vat=amount_inc_vat,
            vat_rate=vat_rate,
            currency=tier_config.get("currency", "GBP"),
            customer_email=user.email,
            customer_name=user.get_full_name() or user.username,
            status=cls.PaymentStatus.CONFIRMED,
            confirmed_at=timezone.now(),
            applied_promotion=applied_promotion,
            effective_tier=effective_tier or tier,
        )

    def get_amount_ex_vat_display(self) -> str:
        """Return formatted amount excluding VAT."""
        return f"£{self.amount_ex_vat / 100:.2f}"

    def get_vat_amount_display(self) -> str:
        """Return formatted VAT amount."""
        return f"£{self.vat_amount / 100:.2f}"

    def get_amount_inc_vat_display(self) -> str:
        """Return formatted total amount."""
        return f"£{self.amount_inc_vat / 100:.2f}"

    def get_vat_rate_display(self) -> str:
        """Return formatted VAT rate."""
        return f"{float(self.vat_rate) * 100:.0f}%"


class WebhookEvent(models.Model):
    """Idempotency record for processed payment-provider webhook events.

    GoCardless (and similar providers) sign webhook bodies with an HMAC of the
    webhook secret, but the signature only proves authenticity — it does not
    prevent a captured body+signature from being replayed. Each GoCardless
    event carries a unique ``id`` (``EV...``). The webhook handler records
    every processed event id here, inside the same transaction as the event's
    side effects, so that a replayed webhook is skipped before any handler
    runs. This closes the replay-attack vector described in security finding
    F14 (see ``docs/compliance/security-review-august-2026.md``).
    """

    event_id = models.CharField(
        max_length=255,
        unique=True,
        help_text="Provider event id (e.g. GoCardless 'EV...' id).",
    )
    event_type = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="'{resource_type}.{action}' for GoCardless events.",
    )
    processed_at = models.DateTimeField(
        auto_now_add=True, help_text="When the event was first processed."
    )

    class Meta:
        verbose_name = "Processed webhook event"
        verbose_name_plural = "Processed webhook events"
        ordering = ["-processed_at"]
        indexes = [
            models.Index(fields=["event_id"]),
        ]

    def __str__(self) -> str:
        return f"{self.event_type or 'event'} {self.event_id}"


class UserAPIKey(models.Model):
    """Named, MFA-gated API key for read-only API access.

    Raw key format: ``ct_live_<secrets.token_urlsafe(40)>``
    Generated once, shown once, never stored. Only the SHA-256 hash is kept.
    """

    import uuid as _uuid

    id = models.UUIDField(primary_key=True, default=_uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_keys"
    )
    name = models.CharField(max_length=255, help_text='Human label, e.g. "CI pipeline"')
    key_hash = models.CharField(
        max_length=64, unique=True, db_index=True, help_text="SHA-256 of the raw key"
    )
    prefix = models.CharField(
        max_length=12,
        help_text="First 12 characters of the raw key (stored plaintext for display)",
    )
    scope_context = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        help_text='Reserved. Format: "pro_full" | "team:{id}:{role}" | "org:{id}:{role}"',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="None = no expiry"
    )
    revoked = models.BooleanField(default=False)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="revoked_api_keys",
    )

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "API Key"
        verbose_name_plural = "API Keys"

    def __str__(self) -> str:
        return f"{self.name} ({self.prefix}…) — {self.user}"

    @classmethod
    def generate(cls, user, name: str, expires_at=None) -> tuple["UserAPIKey", str]:
        """Create a new key. Returns ``(instance, raw_key)``. Show raw_key once."""
        import hashlib
        import secrets

        raw_key = f"ct_live_{secrets.token_urlsafe(40)}"
        key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
        prefix = raw_key[:12]
        instance = cls.objects.create(
            user=user,
            name=name,
            key_hash=key_hash,
            prefix=prefix,
            expires_at=expires_at,
        )
        return instance, raw_key


class PricingOverride(models.Model):
    """Per-tier price overrides that take precedence over settings.SUBSCRIPTION_TIERS.

    Only tiers with fixed amounts (pro, team_*) are overridable here.
    Organisation and Enterprise use bespoke per-contract pricing.

    ``amount_ex_vat`` is the canonical field. The inc-VAT ``amount`` is derived
    from it at save time using ``settings.VAT_RATE`` so that stored overrides
    stay consistent with the configured VAT rate. The runtime inc-VAT value is
    recomputed by :func:`checktick_app.core.pricing.get_effective_tiers`.

    When ``is_active`` is False the entry is ignored and settings.py values apply.
    """

    OVERRIDABLE_TIERS = [
        ("pro", "Individual Pro"),
        ("team_small", "Team (Small)"),
        ("team_medium", "Team (Medium)"),
        ("team_large", "Team (Large)"),
    ]

    tier = models.CharField(
        max_length=20,
        unique=True,
        choices=OVERRIDABLE_TIERS,
        help_text="Subscription tier this override applies to",
    )
    amount = models.IntegerField(
        help_text="Price inclusive of VAT in pence. Auto-computed from amount_ex_vat "
        "and VAT_RATE on save (e.g. 2400 = £24.00 at 20% VAT)."
    )
    amount_ex_vat = models.IntegerField(
        help_text="Price exclusive of VAT in pence (e.g. 2000 = £20.00). This is "
        "the canonical field; the inc-VAT amount is derived from it."
    )
    is_active = models.BooleanField(
        default=True,
        help_text="When inactive, falls back to the value configured in settings.py",
    )
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )

    class Meta:
        ordering = ["tier"]
        verbose_name = "Pricing Override"
        verbose_name_plural = "Pricing Overrides"

    def __str__(self) -> str:
        return f"{self.get_tier_display()} override: £{self.amount_ex_vat / 100:.2f} ex VAT"

    def save(self, *args, **kwargs):
        """Derive ``amount`` (inc VAT) from ``amount_ex_vat`` using ``VAT_RATE``."""
        from checktick_app.core.pricing import compute_inc_vat

        self.amount = compute_inc_vat(int(self.amount_ex_vat))
        super().save(*args, **kwargs)

    @classmethod
    def get_effective_tiers(cls) -> dict:
        """Return SUBSCRIPTION_TIERS merged with any active database overrides.

        The returned dict has the same structure as settings.SUBSCRIPTION_TIERS.
        Active overrides replace ``amount_ex_vat`` for their tier, and the
        inc-VAT ``amount`` is computed from ``settings.VAT_RATE`` via
        :func:`checktick_app.core.pricing.get_effective_tiers`.
        """
        from checktick_app.core.pricing import get_effective_tiers as _get

        return _get()


class Promotion(models.Model):
    """Promotion rules with platform, tier, or account scope.

    Scope precedence is intended to be resolved as:
    account > tier > platform
    """

    class ScopeType(models.TextChoices):
        PLATFORM = "platform", "Platform"
        TIER = "tier", "Tier"
        ACCOUNT = "account", "Account"

    class EffectType(models.TextChoices):
        PERCENT_DISCOUNT = "percent_discount", "Percent Discount"
        FIXED_DISCOUNT = "fixed_discount", "Fixed Discount"
        SET_PRICE = "set_price", "Set Price"
        TIER_OVERRIDE = "tier_override", "Tier Override"

    name = models.CharField(max_length=255)
    code = models.CharField(
        max_length=64,
        blank=True,
        default="",
        db_index=True,
        help_text="Optional internal code for support/finance reference",
    )
    description = models.TextField(blank=True, default="")

    scope_type = models.CharField(max_length=20, choices=ScopeType.choices)

    # Target fields by scope
    target_tier = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=UserProfile.AccountTier.choices,
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="promotions",
    )
    target_team = models.ForeignKey(
        "surveys.Team",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="promotions",
    )
    target_organization = models.ForeignKey(
        "surveys.Organization",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="promotions",
    )

    effect_type = models.CharField(max_length=30, choices=EffectType.choices)
    effect_value = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text="Percent or currency value depending on effect type",
    )
    effect_tier = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=UserProfile.AccountTier.choices,
        help_text="Required for tier override effects",
    )

    priority = models.IntegerField(
        default=100,
        help_text="Lower values are applied first within a scope",
    )
    is_active = models.BooleanField(default=True)
    starts_at = models.DateTimeField(null=True, blank=True)
    ends_at = models.DateTimeField(null=True, blank=True)

    reason = models.TextField(blank=True, default="")
    internal_notes = models.TextField(blank=True, default="")

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_promotions",
    )
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="updated_promotions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["scope_type", "priority", "-created_at"]
        indexes = [
            models.Index(fields=["scope_type", "is_active"]),
            models.Index(fields=["target_tier", "is_active"]),
            models.Index(fields=["starts_at", "ends_at"]),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.name} ({self.get_scope_type_display()})"

    def clean(self):
        from django.core.exceptions import ValidationError

        now = timezone.now()

        if self.pk:
            existing = (
                Promotion.objects.filter(pk=self.pk)
                .values(
                    "scope_type",
                    "target_tier",
                    "target_user_id",
                    "target_team_id",
                    "target_organization_id",
                    "effect_type",
                    "effect_value",
                    "effect_tier",
                    "priority",
                    "starts_at",
                    "ends_at",
                )
                .first()
            )

            if existing:
                starts_at = existing["starts_at"]
                has_started = starts_at is None or starts_at <= now

                # Once a promotion has reached its effective window, lock billing-impacting
                # terms and require deactivation + replacement instead of in-place edits.
                if has_started:
                    locked_field_names = [
                        "scope_type",
                        "target_tier",
                        "target_user_id",
                        "target_team_id",
                        "target_organization_id",
                        "effect_type",
                        "effect_value",
                        "effect_tier",
                        "priority",
                        "starts_at",
                        "ends_at",
                    ]
                    changed = [
                        field
                        for field in locked_field_names
                        if existing[field] != getattr(self, field)
                    ]
                    if changed:
                        raise ValidationError(
                            "This promotion has already started and billing-impacting fields "
                            "cannot be edited in place. Deactivate it and create a new "
                            "promotion instead."
                        )

        has_account_target = any(
            [self.target_user_id, self.target_team_id, self.target_organization_id]
        )

        if self.scope_type == self.ScopeType.PLATFORM:
            if self.target_tier or has_account_target:
                raise ValidationError(
                    "Platform-scope promotions cannot set target tier or account targets."
                )

        elif self.scope_type == self.ScopeType.TIER:
            if not self.target_tier:
                raise ValidationError("Tier-scope promotions must set a target tier.")
            if has_account_target:
                raise ValidationError(
                    "Tier-scope promotions cannot set user/team/organisation targets."
                )

        elif self.scope_type == self.ScopeType.ACCOUNT:
            target_count = sum(
                bool(v)
                for v in [
                    self.target_user_id,
                    self.target_team_id,
                    self.target_organization_id,
                ]
            )
            if target_count != 1:
                raise ValidationError(
                    "Account-scope promotions must target exactly one of user, team, or organisation."
                )
            if self.target_tier:
                raise ValidationError(
                    "Account-scope promotions should not set target tier."
                )

        if self.starts_at and self.ends_at and self.starts_at >= self.ends_at:
            raise ValidationError("Promotion start time must be before end time.")

        if self.effect_type == self.EffectType.TIER_OVERRIDE and not self.effect_tier:
            raise ValidationError("Tier override effects must set an effect tier.")

        if self.effect_type != self.EffectType.TIER_OVERRIDE and self.effect_tier:
            raise ValidationError(
                "Effect tier is only valid when effect type is Tier Override."
            )

    def is_currently_active(self, at_time=None) -> bool:
        """Return True if the promotion is active for the supplied time."""
        at = at_time or timezone.now()
        if not self.is_active:
            return False
        if self.starts_at and at < self.starts_at:
            return False
        if self.ends_at and at > self.ends_at:
            return False
        return True
