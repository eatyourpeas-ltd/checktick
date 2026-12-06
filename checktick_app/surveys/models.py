from __future__ import annotations

import decimal
import json
import secrets
import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.utils import timezone

from .utils import (
    decrypt_sensitive,
    decrypt_submission,
    encrypt_for_submission,
    encrypt_sensitive,
    is_submission_blob,
    make_key_hash,
)

User = get_user_model()


def get_default_retention_months():
    """Get default retention months from settings."""
    return getattr(settings, "CHECKTICK_DEFAULT_RETENTION_MONTHS", 6)


# Supported languages for survey translation
# Based on available locale directories
SUPPORTED_SURVEY_LANGUAGES = [
    ("en", "English"),
    ("ar", "العربية (Arabic)"),
    ("cy", "Cymraeg (Welsh)"),
    ("de", "Deutsch (German)"),
    ("es", "Español (Spanish)"),
    ("fr", "Français (French)"),
    ("hi", "हिन्दी (Hindi)"),
    ("it", "Italiano (Italian)"),
    ("pl", "Polski (Polish)"),
    ("pt", "Português (Portuguese)"),
    ("ur", "اردو (Urdu)"),
    ("zh_Hans", "简体中文 (Simplified Chinese)"),
]

# Map language codes to their native names
LANGUAGE_NAMES = {code: name for code, name in SUPPORTED_SURVEY_LANGUAGES}

# Map language codes to emoji flags
LANGUAGE_FLAGS = {
    "en": "🇬🇧",
    "ar": "🇸🇦",
    "cy": "🏴󠁧󠁢󠁷󠁬󠁳󠁿",
    "de": "🇩🇪",
    "es": "🇪🇸",
    "fr": "🇫🇷",
    "hi": "🇮🇳",
    "it": "🇮🇹",
    "pl": "🇵🇱",
    "pt": "🇵🇹",
    "ur": "🇵🇰",
    "zh_Hans": "🇨🇳",
}


class Organization(models.Model):
    """
    An organization account with multiple members and custom billing.

    Organizations are typically created by platform admins (superusers) for
    enterprise customers with negotiated billing terms. They support:
    - Custom per-seat or flat-rate billing
    - Multiple teams within the organisation
    - Advanced governance features
    - Invoice-based payment collection
    """

    DEFAULT_THEME_CHOICES = [
        ("checktick-light", "CheckTick Light"),
        ("checktick-dark", "CheckTick Dark"),
    ]

    class BillingType(models.TextChoices):
        PER_SEAT = "per_seat", "Per Seat"
        FLAT_RATE = "flat_rate", "Flat Rate"
        INVOICE = "invoice", "Invoice (Manual)"
        FREE = "free", "Free (Internal/Trial)"

    class SubscriptionStatus(models.TextChoices):
        QUOTE_SENT = "quote_sent", "Quote Sent"
        PENDING = "pending", "Pending Setup"
        ACTIVE = "active", "Active"
        PAST_DUE = "past_due", "Past Due"
        CANCELED = "canceled", "Canceled"
        TRIALING = "trialing", "Trialing"

    name = models.CharField(max_length=255)
    owner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        related_name="organizations",
        null=True,
        blank=True,
        help_text="Owner of the organisation (set during checkout completion)",
    )

    # Billing configuration (set by platform admin)
    billing_type = models.CharField(
        max_length=20,
        choices=BillingType.choices,
        default=BillingType.PER_SEAT,
        help_text="How this organisation is billed",
    )
    price_per_seat = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Price per seat per month (for per-seat billing)",
    )
    flat_rate_price = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Fixed monthly price (for flat-rate billing)",
    )
    max_seats = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Maximum number of seats (null = unlimited)",
    )
    billing_contact_email = models.EmailField(
        blank=True,
        default="",
        help_text="Email for billing communications",
    )
    billing_notes = models.TextField(
        blank=True,
        default="",
        help_text="Internal notes about billing arrangements",
    )
    billing_cycle = models.CharField(
        max_length=10,
        choices=[("monthly", "Monthly"), ("annual", "Annual")],
        default="monthly",
        help_text="Billing cycle for this organisation (monthly or annual). "
        "Annual applies the configured ANNUAL_DISCOUNT_PERCENT.",
    )
    allow_rater_unmasking = models.BooleanField(
        default=False,
        help_text="Appraisal: Responsible Officer opt-in allowing a colleague "
        "rater's identity to be disclosed via a co-signed exception review. "
        "If disabled (default), rater linkage can never be disclosed. The "
        "opt-in choice and its consequences belong to the organisation.",
    )

    # Payment provider integration (provider-agnostic)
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
    payment_price_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="Custom price ID from payment provider (for per-seat billing)",
    )
    subscription_status = models.CharField(
        max_length=20,
        choices=SubscriptionStatus.choices,
        default=SubscriptionStatus.PENDING,
        help_text="Current subscription status",
    )

    # Setup and onboarding
    setup_token = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="Token for owner invite/setup link",
    )
    setup_completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the organisation owner completed setup",
    )
    # Quote workflow fields (for sales-initiated onboarding)
    setup_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the setup token expires (30 days default)",
    )
    setup_email_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the checkout invitation email was sent",
    )
    redirect_flow_id = models.CharField(
        max_length=255,
        blank=True,
        default="",
        help_text="GoCardless redirect flow ID during checkout",
    )
    is_active = models.BooleanField(
        default=True,
        help_text="Whether this organisation is active",
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_organizations",
        help_text="Platform admin who created this organisation",
    )
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    # Organization master key for encrypting member surveys (Option 1: Key Escrow)
    # In production, this should be encrypted with AWS KMS or Azure Key Vault
    # For now, storing as plaintext for development/testing
    encrypted_master_key = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Organization master key for administrative recovery of member surveys",
    )

    # Organization-level theme settings (overrides platform defaults)
    default_theme = models.CharField(
        max_length=64,
        choices=DEFAULT_THEME_CHOICES,
        blank=True,
        default="",
        help_text="Default theme for organisation (empty = use platform default)",
    )
    theme_preset_light = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="DaisyUI preset for light mode (empty = use platform default)",
    )
    theme_preset_dark = models.CharField(
        max_length=64,
        blank=True,
        default="",
        help_text="DaisyUI preset for dark mode (empty = use platform default)",
    )
    theme_light_css = models.TextField(
        blank=True,
        default="",
        help_text="Custom CSS for light theme (overrides preset if provided)",
    )
    theme_dark_css = models.TextField(
        blank=True,
        default="",
        help_text="Custom CSS for dark theme (overrides preset if provided)",
    )

    class Meta:
        ordering = ["-created_at"]

    def __str__(self) -> str:  # pragma: no cover
        return self.name

    @property
    def current_seats(self) -> int:
        """Number of current members in the organization."""
        return self.memberships.count()

    @property
    def seats_remaining(self) -> int | None:
        """Number of seats remaining, or None if unlimited."""
        if self.max_seats is None:
            return None
        return max(0, self.max_seats - self.current_seats)

    @property
    def is_over_seat_limit(self) -> bool:
        """Whether the organization has exceeded its seat limit."""
        if self.max_seats is None:
            return False
        return self.current_seats > self.max_seats

    @property
    def monthly_cost(self) -> decimal.Decimal | None:
        """Calculate the current monthly cost based on billing type."""
        if self.billing_type == self.BillingType.FREE:
            return decimal.Decimal("0.00")
        elif self.billing_type == self.BillingType.FLAT_RATE:
            return self.flat_rate_price
        elif self.billing_type == self.BillingType.PER_SEAT and self.price_per_seat:
            return self.price_per_seat * self.current_seats
        return None

    @property
    def monthly_cost_inc_vat(self) -> decimal.Decimal | None:
        """Calculate monthly cost including VAT."""
        cost = self.monthly_cost
        if cost is None:
            return None
        vat_rate = decimal.Decimal(str(getattr(settings, "VAT_RATE", 0.20)))
        return cost * (1 + vat_rate)

    @property
    def is_setup_expired(self) -> bool:
        """Check if the setup token has expired."""
        if not self.setup_expires_at:
            return False
        return timezone.now() > self.setup_expires_at

    @property
    def checkout_url(self) -> str:
        """Get the checkout URL for this organisation."""
        from django.urls import reverse

        if not self.setup_token:
            return ""
        return reverse(
            "surveys:organisation_checkout", kwargs={"token": self.setup_token}
        )

    def generate_setup_token(self, expires_days: int = 30) -> str:
        """Generate a new setup token for the owner invite link.

        Args:
            expires_days: Number of days until token expires (default 30)

        Returns:
            The generated setup token
        """
        from datetime import timedelta
        import secrets

        self.setup_token = secrets.token_urlsafe(32)
        self.setup_expires_at = timezone.now() + timedelta(days=expires_days)
        self.save(update_fields=["setup_token", "setup_expires_at", "updated_at"])
        return self.setup_token

    def complete_setup(self) -> None:
        """Mark organization setup as complete."""
        self.setup_completed_at = timezone.now()
        self.setup_token = ""  # Clear token after use
        self.setup_expires_at = None
        self.redirect_flow_id = ""
        if self.subscription_status in [
            self.SubscriptionStatus.PENDING,
            self.SubscriptionStatus.QUOTE_SENT,
        ]:
            self.subscription_status = self.SubscriptionStatus.ACTIVE
        self.save(
            update_fields=[
                "setup_completed_at",
                "setup_token",
                "setup_expires_at",
                "redirect_flow_id",
                "subscription_status",
                "updated_at",
            ]
        )


class OrganizationMembership(models.Model):
    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        CREATOR = "creator", "Creator"
        VIEWER = "viewer", "Viewer"
        DATA_CUSTODIAN = "data_custodian", "Data Custodian"

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="memberships"
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="org_memberships"
    )
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.CREATOR)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("organization", "user")


class Team(models.Model):
    """
    A collaboration team for groups of users with shared billing.

    Teams can be standalone (own billing) or hosted within an Organisation
    (organisation manages billing). Teams provide collaboration features
    without the full governance capabilities of Organisations.
    """

    class Size(models.TextChoices):
        SMALL = "small", "Small (5 users)"
        MEDIUM = "medium", "Medium (15 users)"
        LARGE = "large", "Large (50 users)"
        CUSTOM = "custom", "Custom (>50 users)"

    name = models.CharField(max_length=255)
    owner = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="owned_teams"
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="teams",
        help_text="Optional parent organisation (for org-hosted teams)",
    )

    size = models.CharField(
        max_length=20,
        choices=Size.choices,
        default=Size.SMALL,
        help_text="Team size tier determining member limit and pricing",
    )
    custom_max_members = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Maximum members for custom-sized teams (>50 users)",
    )
    max_surveys = models.PositiveIntegerField(
        default=50, help_text="Maximum number of surveys this team can create"
    )

    # Generic billing reference (not tied to specific payment provider)
    subscription_id = models.CharField(
        max_length=255,
        blank=True,
        help_text="External subscription reference (payment provider agnostic)",
    )

    # Encryption (placeholder for Phase 2 - Vault integration)
    encrypted_master_key = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Team master key for administrative recovery (will be encrypted with Vault in Phase 2)",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # pragma: no cover
        return self.name

    @property
    def max_members(self) -> int:
        """Get maximum member count based on size tier."""
        if self.size == self.Size.CUSTOM:
            return self.custom_max_members or 50
        return {
            self.Size.SMALL: 5,
            self.Size.MEDIUM: 15,
            self.Size.LARGE: 50,
        }.get(self.size, 5)

    def current_member_count(self) -> int:
        """Get current number of team members."""
        return self.memberships.count()

    def can_add_members(self) -> bool:
        """Check if team has capacity for more members."""
        return self.current_member_count() < self.max_members

    def current_survey_count(self) -> int:
        """Get current number of surveys owned by this team."""
        return self.surveys.count()

    def can_create_surveys(self) -> bool:
        """Check if team has capacity for more surveys."""
        return self.current_survey_count() < self.max_surveys


class TeamMembership(models.Model):
    """
    Membership linking users to teams with specific roles.

    Roles are team-level and persist if the team migrates to an Organisation.
    """

    class Role(models.TextChoices):
        ADMIN = "admin", "Admin"
        CREATOR = "creator", "Creator"
        VIEWER = "viewer", "Viewer"

    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="team_memberships"
    )
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.CREATOR,
        help_text="Role persists if team migrates to organisation",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("team", "user")

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.user.username} - {self.team.name} ({self.role})"


class TeamInvitation(models.Model):
    """
    Pending invitation for a user to join a team.

    When a user is invited but doesn't have an account yet, we store
    the invitation here and process it when they sign up.
    """

    team = models.ForeignKey(
        Team, on_delete=models.CASCADE, related_name="pending_invitations"
    )
    email = models.EmailField(help_text="Email address of invited user")
    role = models.CharField(
        max_length=20,
        choices=TeamMembership.Role.choices,
        default=TeamMembership.Role.CREATOR,
    )
    token = models.CharField(
        max_length=64, unique=True, help_text="Unique token for invitation link"
    )
    invited_by = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="sent_team_invitations"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="Optional expiry date"
    )
    accepted_at = models.DateTimeField(
        null=True, blank=True, help_text="When invitation was accepted"
    )

    class Meta:
        unique_together = ("team", "email")
        indexes = [
            models.Index(fields=["email"]),
            models.Index(fields=["token"]),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"Invitation for {self.email} to {self.team.name}"

    def is_valid(self) -> bool:
        """Check if invitation is still valid (not accepted, not expired)."""
        if self.accepted_at:
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return True

    def accept(self, user: User) -> TeamMembership:
        """Accept invitation and create membership."""
        from django.utils import timezone

        membership, created = TeamMembership.objects.update_or_create(
            team=self.team,
            user=user,
            defaults={"role": self.role},
        )
        self.accepted_at = timezone.now()
        self.save(update_fields=["accepted_at"])
        return membership

    @classmethod
    def generate_token(cls) -> str:
        """Generate a unique invitation token."""
        import secrets

        return secrets.token_urlsafe(32)


class OrgInvitation(models.Model):
    """
    Pending invitation for a user to join an organization.

    When a user is invited but doesn't have an account yet, we store
    the invitation here and process it when they sign up.
    """

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="pending_invitations"
    )
    email = models.EmailField(help_text="Email address of invited user")
    role = models.CharField(
        max_length=20,
        choices=OrganizationMembership.Role.choices,
        default=OrganizationMembership.Role.VIEWER,
    )
    token = models.CharField(
        max_length=64, unique=True, help_text="Unique token for invitation link"
    )
    invited_by = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="sent_org_invitations"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(
        null=True, blank=True, help_text="Optional expiry date"
    )
    accepted_at = models.DateTimeField(
        null=True, blank=True, help_text="When invitation was accepted"
    )

    class Meta:
        unique_together = ("organization", "email")
        indexes = [
            models.Index(fields=["email"]),
            models.Index(fields=["token"]),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"Invitation for {self.email} to {self.organization.name}"

    def is_valid(self) -> bool:
        """Check if invitation is still valid (not accepted, not expired)."""
        if self.accepted_at:
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return True

    def accept(self, user: User) -> OrganizationMembership:
        """Accept invitation and create membership."""
        from django.utils import timezone

        membership, created = OrganizationMembership.objects.update_or_create(
            organization=self.organization,
            user=user,
            defaults={"role": self.role},
        )
        self.accepted_at = timezone.now()
        self.save(update_fields=["accepted_at"])
        return membership

    @classmethod
    def generate_token(cls) -> str:
        """Generate a unique invitation token."""
        import secrets

        return secrets.token_urlsafe(32)


class QuestionGroup(models.Model):
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    owner = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="question_groups"
    )
    shared = models.BooleanField(default=False)
    schema = models.JSONField(
        default=dict, help_text="Definition of questions in this group"
    )
    imported_from = models.ForeignKey(
        "PublishedQuestionGroup",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="imported_copies",
        help_text="Source published template if this was imported",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # [Respondent categories] Category rules gating this section
    # (dimension -> [allowed values]), e.g.
    # {"rater_role": ["peer", "supervisor"]} = show this section only to
    # peer and supervisor raters. Empty/absent = visible to all. Enforced
    # by the runtime hook as a static pre-step filter on
    # _resolved_group_order_ids (see docs/respondent-categories-
    # implementation-plan.md). A linear survey with no RespondentCategory
    # rows has empty required_categories everywhere and the filter is a
    # no-op.
    required_categories = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Category rules gating this section (dimension -> [allowed "
            "values]). Empty/absent = visible to all."
        ),
    )

    def __str__(self) -> str:  # pragma: no cover
        return self.name

    def to_markdown(self, survey=None) -> str:
        """Export this group to markdown format."""
        # Import here to avoid circular dependency

        # Create a temporary survey-like structure for export
        # Implementation will be completed in views module
        raise NotImplementedError("Will be implemented with export functionality")

    def can_publish(self, user: User, level: str) -> bool:
        """Check if user can publish this group at given level."""
        from .permissions import can_publish_question_group

        return can_publish_question_group(user, self, level)


class PublishedQuestionGroup(models.Model):
    """A published, reusable QuestionGroup template."""

    class PublicationLevel(models.TextChoices):
        ORGANIZATION = "organization", "Organization"
        GLOBAL = "global", "Global"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        DELETED = "deleted", "Deleted (Soft Delete)"

    # Source
    source_group = models.ForeignKey(
        QuestionGroup,
        on_delete=models.SET_NULL,
        null=True,
        related_name="published_versions",
        help_text="Original QuestionGroup this was published from",
    )

    # Ownership & Permissions
    publisher = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="published_templates"
    )
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        help_text="Organization for org-level publications",
    )
    publication_level = models.CharField(
        max_length=20, choices=PublicationLevel.choices
    )

    # Content (snapshot at publication time)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    markdown = models.TextField(help_text="Markdown representation")

    # Attribution
    attribution = models.JSONField(
        default=dict,
        blank=True,
        help_text="Attribution metadata (authors, citation, PMID, DOI, license)",
    )
    show_publisher_credit = models.BooleanField(
        default=True,
        help_text="Whether to show publisher name/organization in public listings",
    )

    # Metadata
    tags = models.JSONField(
        default=list, blank=True, help_text="Tags for categorization and search"
    )
    language = models.CharField(max_length=10, default="en")
    version = models.CharField(max_length=50, blank=True)

    # Status
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.ACTIVE
    )

    # Usage tracking
    import_count = models.PositiveIntegerField(default=0)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["publication_level", "status"]),
            models.Index(fields=["organization", "status"]),
            models.Index(fields=["-created_at"]),
            models.Index(fields=["-import_count"]),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(publication_level="organization", organization__isnull=False)
                    | Q(publication_level="global")
                ),
                name="org_required_for_org_level",
            )
        ]

    def __str__(self) -> str:  # pragma: no cover
        level = (
            "Global"
            if self.publication_level == "global"
            else f"Org: {self.organization}"
        )
        return f"{self.name} ({level})"

    def increment_import_count(self) -> None:
        """Increment the import counter when template is used."""
        self.import_count += 1
        self.save(update_fields=["import_count"])


class Survey(models.Model):
    owner = models.ForeignKey(User, on_delete=models.CASCADE, related_name="surveys")
    organization = models.ForeignKey(
        Organization, on_delete=models.SET_NULL, null=True, blank=True
    )
    team = models.ForeignKey(
        Team,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="surveys",
        help_text="Team this survey belongs to (if any)",
    )
    name = models.CharField(max_length=255)
    slug = models.SlugField(unique=True)
    description = models.TextField(blank=True)
    question_groups = models.ManyToManyField(
        QuestionGroup, blank=True, related_name="surveys"
    )
    # Per-survey style overrides (title, theme_name, icon_url, font_heading, font_body, primary_color)
    style = models.JSONField(default=dict, blank=True)
    start_at = models.DateTimeField(null=True, blank=True)
    end_at = models.DateTimeField(null=True, blank=True)

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        CLOSED = "closed", "Closed"
        SUSPENDED = "suspended", "Suspended (Data Subject Request)"

    class Visibility(models.TextChoices):
        AUTHENTICATED = "authenticated", "Authenticated users only"
        PUBLIC = "public", "Public"
        UNLISTED = "unlisted", "Unlisted (secret link)"
        TOKEN = "token", "By invite token"

    class RespondentAudience(models.TextChoices):
        """Who fills this survey in, as declared by the creator.

        Drives the whole-response encryption decision (see
        requires_whole_response_encryption): every survey encrypts
        responses at rest; historical opt-out declarations (staff-audience
        rows recorded before the mechanism's removal) remain honoured for
        legacy data access only.
        """

        STAFF = "staff", "Staff / colleagues"
        PATIENT = "patient", "Patients"
        PUBLIC = "public", "Public / respondents"

    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.DRAFT
    )
    visibility = models.CharField(
        max_length=20, choices=Visibility.choices, default=Visibility.AUTHENTICATED
    )
    published_at = models.DateTimeField(null=True, blank=True)
    unlisted_key = models.CharField(max_length=64, null=True, blank=True, unique=True)
    max_responses = models.PositiveIntegerField(null=True, blank=True)
    captcha_required = models.BooleanField(default=False)
    no_patient_data_ack = models.BooleanField(
        default=False,
        help_text="Publisher confirms no patient data is collected when using non-authenticated visibility",
    )
    # Declared respondent audience (drives whole-response encryption).
    # audience_confirmed is False until the creator explicitly picks an
    # audience; the publish flow prompts when it is still unset so existing
    # surveys are not silently defaulted to staff.
    respondent_audience = models.CharField(
        max_length=20,
        choices=RespondentAudience.choices,
        default=RespondentAudience.STAFF,
        help_text="Declared audience for this survey (drives at-rest encryption of responses)",
    )
    audience_confirmed = models.BooleanField(
        default=False,
        help_text="True once the creator has explicitly confirmed the respondent audience",
    )
    # Historical encryption opt-out declarations (retained as audit
    # evidence). The creator-facing opt-out mechanism was removed — every
    # survey now encrypts responses at rest — but pre-removal rows remain
    # honoured by requires_whole_response_encryption() so owners keep
    # access to data stored plaintext under the old policy. New rows
    # cannot be created.
    encryption_opt_out_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="HISTORICAL: when the creator declared the encryption opt-out (mechanism removed; honoured only for legacy data access)",
    )
    encryption_opt_out_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="encryption_opt_out_surveys",
        help_text="HISTORICAL: user who made the encryption opt-out declaration",
    )
    encryption_opt_out_declaration_version = models.CharField(
        max_length=20,
        blank=True,
        help_text="HISTORICAL: version of the opt-out declaration text acknowledged by the creator",
    )
    allow_any_authenticated = models.BooleanField(
        default=False,
        help_text="Allow any authenticated user to access this survey (not just invited users)",
    )

    # Survey layout — high-level shape of the survey (see
    # docs/survey-layouts.md). "linear" is the default and matches the
    # current behaviour: sections flow in the order the author arranges
    # them. "section_menu" opens on a picker page where the participant
    # chooses which sections to complete. "rct" system-assigns the
    # participant to an arm at first access; the arm's group set becomes
    # their selected_group_ids (see docs/survey-layouts-technical.md
    # §Randomised (RCT) layout). "guided" renders one question per
    # screen with Next/Back navigation — a rendering change layered on
    # top of the existing ordering pipeline (see docs/survey-layouts-
    # technical.md §Guided layout). The guided JS is layout-agnostic so
    # the Delphi round allocator reuses it unchanged. "staged"
    # unlocks sections over time in defined phase windows (baseline now,
    # follow-up in 2 weeks, 6-month review later) — see docs/survey-layouts-
    # technical.md §Staged (longitudinal) layout. Staged recomputes the
    # open phases on each access and resolves selected_group_ids from the
    # currently-open phases, reusing the same runtime hook as section_menu
    # and rct. StagedPhase is the precedent for the DelphiRound model.
    # "matrix" shows all sections as cards on a landing page; the participant
    # jumps in and out of any section in any order with completion indicators
    # (see docs/survey-layouts-technical.md §Matrix (free navigation) layout).
    # Unlike the other layouts (which filter selected_group_ids and render a
    # single take page), matrix has a landing page + per-section take pages +
    # a final submit. SurveyProgress.completed_group_ids tracks which sections
    # the participant has marked complete — the reusable ingredient for
    # DelphiRound's within-round completion tracking.
    # "delphi" runs multi-round consensus workflows where participants
    # complete rounds, see aggregate feedback between rounds, and revise
    # their answers (see docs/survey-layouts-technical.md §Delphi (consensus
    # rounds) layout). "diary" runs high-frequency repeated-measures
    # surveys (diaries / ecological momentary assessment) on a fixed
    # schedule or event-triggered, with compliance tracking — see
    # docs/diary-ema-implementation-plan.md. A diary entry is just a
    # short survey with the same group set each time; the difference
    # from other layouts is the *trigger*, not the *selection*.
    class Layout(models.TextChoices):
        LINEAR = "linear", "Linear"
        SECTION_MENU = "section_menu", "Section menu"
        RCT = "rct", "Randomised (RCT)"
        GUIDED = "guided", "Guided"
        STAGED = "staged", "Staged (longitudinal)"
        MATRIX = "matrix", "Matrix (free navigation)"
        DELPHI = "delphi", "Delphi (consensus rounds)"
        DIARY = "diary", "Diary / EMA"

    layout = models.CharField(
        max_length=20,
        choices=Layout.choices,
        default=Layout.LINEAR,
        help_text=(
            'High-level shape of the survey. "linear" flows sections in '
            'authored order; "section_menu" lets the participant pick which '
            'sections to complete; "rct" system-assigns the participant to '
            'an arm whose group set they complete; "guided" shows one '
            'question per screen with Next/Back navigation; "staged" unlocks '
            "sections over time in defined phase windows; "
            '"matrix" shows all sections as cards with free navigation '
            'and completion indicators; "delphi" runs multi-round '
            "consensus workflows where participants complete rounds, see "
            "aggregate feedback between rounds, and revise their answers; "
            '"diary" runs high-frequency repeated-measures surveys on a '
            "schedule with compliance tracking."
        ),
    )
    # Resume + redaction toggles (see docs/survey-progress-tracking.md and
    # docs/survey-layouts.md). Both default to True; creators can disable
    # in the publication workflow.
    allow_resume = models.BooleanField(
        default=True,
        help_text=(
            "Allow participants to save progress and resume later. "
            "Disable for surveys with a fresh-state requirement."
        ),
    )
    allow_response_redaction = models.BooleanField(
        default=True,
        help_text=(
            "Show every participant a one-time redaction token on the "
            "thank-you page after submission so they can request deletion "
            "of their response later (issue #376). When disabled, anonymous "
            "public/unlisted responses get no token and cannot be linked "
            "for redaction; pseudonymous responses still receive theirs."
        ),
    )
    # One-time survey key: store only hash + salt for verification
    key_salt = models.BinaryField(blank=True, null=True, editable=False)
    key_hash = models.BinaryField(blank=True, null=True, editable=False)
    # Submission keypair (public-key encryption at submission time).
    # When set, responses are encrypted with this public key by the server;
    # the matching private key is stored wrapped in the encrypted_kek_*
    # fields (they hold the wrapped private key instead of a symmetric KEK
    # for surveys with a keypair). The server can encrypt but never decrypt
    # without the owner's unlock.
    submission_public_key = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Raw X25519 public key used to encrypt responses at submission time",
    )
    # For surveys MIGRATED from the legacy symmetric-KEK scheme: the X25519
    # private key encrypted with the survey's KEK (encrypt_sensitive format).
    # The encrypted_kek_* fields still hold the wrapped KEK, so every
    # existing unlock path (password / recovery / OIDC / org) keeps working:
    # unlock unwraps the KEK, then the private key. New (non-migrated)
    # surveys leave this null and hold the wrapped private key directly in
    # encrypted_kek_*.
    enc_submission_private_key = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Submission private key encrypted with the survey KEK (migrated surveys only)",
    )
    # Option 2: Dual-path encryption for individual users
    encrypted_kek_password = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Survey encryption key encrypted with password-derived key",
    )
    encrypted_kek_recovery = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Survey encryption key encrypted with recovery-phrase-derived key",
    )
    recovery_code_hint = models.CharField(
        max_length=255,
        blank=True,
        help_text="First and last word of recovery phrase (e.g., 'apple...zebra')",
    )
    # Option 3: OIDC-derived encryption for SSO users
    encrypted_kek_oidc = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Survey encryption key encrypted with OIDC-derived key for automatic unlock",
    )
    # Option 1: Organization-level key escrow
    encrypted_kek_org = models.BinaryField(
        blank=True,
        null=True,
        editable=False,
        help_text="Survey encryption key encrypted with organization master key for administrative recovery",
    )
    recovery_threshold = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Number of recovery admins required for Shamir's Secret Sharing (optional)",
    )
    recovery_shares_count = models.PositiveSmallIntegerField(
        null=True,
        blank=True,
        help_text="Total number of recovery shares distributed (optional, for Shamir's Secret Sharing)",
    )
    # Whether SSO users must set a passphrase for patient data surveys
    # When True + survey has patient data: SSO users cannot use auto-unlock alone
    require_passphrase_for_patient_data = models.BooleanField(
        default=True,
        help_text="Require SSO users to set a passphrase when survey collects patient data (recommended)",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # Language and Translation fields
    language = models.CharField(
        max_length=10,
        default="en",
        help_text="Primary language code (ISO 639-1, e.g., 'en', 'fr', 'es')",
    )
    translation_group = models.CharField(
        max_length=100,
        null=True,
        blank=True,
        db_index=True,
        help_text="UUID linking translated versions of the same survey",
    )
    is_original = models.BooleanField(
        default=True,
        help_text="True if this is the original survey, False if it's a translation",
    )
    translated_from = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="translations",
        help_text="Reference to the survey this was translated from",
    )

    # Data Governance fields
    # Survey closure
    closed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the survey was closed (starts retention period)",
    )
    closed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="closed_surveys",
        help_text="User who closed the survey",
    )
    # True when the survey was auto-closed by a tier downgrade (via
    # UserProfile.force_downgrade_tier). Used by reopen_surveys_on_upgrade
    # to re-open only auto-closed surveys on re-subscription, leaving
    # user-initiated closures untouched.
    closed_by_downgrade = models.BooleanField(
        default=False,
        help_text="True if this survey was auto-closed by a tier downgrade "
        "(not by a user action). Re-opened on re-subscription.",
    )

    # Project pass: the account's single designated premium survey. While the
    # pass is active this survey may use patient-data templates and any
    # layout; the owner's other surveys follow free-tier rules. See
    # docs/account-tiers-implementation.md (Project tier).
    is_project_premium = models.BooleanField(
        default=False,
        help_text="True if this is the account's designated Project pass "
        "premium survey (one per owner).",
    )

    # Retention
    retention_months = models.IntegerField(
        default=get_default_retention_months,
        help_text="Retention period in months (configurable via CHECKTICK_DEFAULT_RETENTION_MONTHS)",
    )
    deletion_date = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Date when survey data will be automatically deleted",
    )

    # Soft deletion (30-day grace period)
    deleted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When survey was soft deleted (30-day grace period)",
    )
    hard_deletion_date = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When survey will be permanently deleted",
    )

    # Ownership transfer
    transferred_from = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transferred_surveys",
        help_text="Previous owner if ownership was transferred",
    )
    transferred_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When ownership was transferred",
    )

    # Data Subject Request (DSR) warning fields
    # Used to alert controller of pending DSRs without blocking the survey
    has_pending_dsr = models.BooleanField(
        default=False,
        help_text="Survey has one or more pending data subject requests",
    )
    dsr_warning_message = models.TextField(
        blank=True,
        help_text="Warning message shown to controller about pending DSRs",
    )
    suspended_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When survey was suspended (if status=SUSPENDED)",
    )
    suspended_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="suspended_surveys",
        help_text="Platform admin who suspended this survey",
    )
    suspended_reason = models.TextField(
        blank=True,
        help_text="Reason for suspension (e.g., 'Non-compliance with DSR')",
    )

    def is_live(self) -> bool:
        now = timezone.now()
        time_ok = (self.start_at is None or self.start_at <= now) and (
            self.end_at is None or now <= self.end_at
        )
        status_ok = self.status == self.Status.PUBLISHED
        # Suspended surveys are not live (no new responses allowed)
        if self.status == self.Status.SUSPENDED:
            return False
        # Respect max responses if set
        if self.max_responses is not None and hasattr(self, "responses"):
            try:
                count = self.responses.count()
            except Exception:
                count = 0
            if count >= self.max_responses:
                return False
        return status_ok and time_ok

    @property
    def is_suspended(self) -> bool:
        """Check if survey is suspended."""
        return self.status == self.Status.SUSPENDED

    def suspend(self, reason: str, suspended_by: User) -> None:
        """
        Suspend survey due to DSR non-compliance or other serious issue.

        Suspended surveys:
        - Cannot accept new responses
        - Cannot export data
        - Show prominent warning to controller
        - Require platform admin to unsuspend
        """
        self.status = self.Status.SUSPENDED
        self.suspended_at = timezone.now()
        self.suspended_by = suspended_by
        self.suspended_reason = reason
        self.save(
            update_fields=[
                "status",
                "suspended_at",
                "suspended_by",
                "suspended_reason",
            ]
        )

    def unsuspend(self, unsuspend_reason: str = "") -> None:
        """
        Unsuspend a suspended survey.

        Returns survey to PUBLISHED status if it was published before.
        """
        if unsuspend_reason:
            self.suspended_reason = (
                f"RESOLVED: {unsuspend_reason} (was: {self.suspended_reason})"
            )
        self.status = self.Status.PUBLISHED
        self.suspended_at = None
        self.suspended_by = None
        self.save(
            update_fields=[
                "status",
                "suspended_at",
                "suspended_by",
                "suspended_reason",
            ]
        )

    def set_dsr_warning(self, message: str) -> None:
        """Set a DSR warning message that appears to the controller."""
        self.has_pending_dsr = True
        self.dsr_warning_message = message
        self.save(update_fields=["has_pending_dsr", "dsr_warning_message"])

    def clear_dsr_warning(self) -> None:
        """Clear the DSR warning."""
        self.has_pending_dsr = False
        self.dsr_warning_message = ""
        self.save(update_fields=["has_pending_dsr", "dsr_warning_message"])

    def days_remaining(self) -> int | None:
        """
        Calculate days remaining until survey end date.

        Returns:
            Number of days remaining (can be negative if expired),
            or None if no end date is set.
        """
        if self.end_at is None:
            return None
        now = timezone.now()
        delta = self.end_at - now
        return delta.days

    def __str__(self) -> str:  # pragma: no cover
        return self.name

    def set_key(self, key_bytes: bytes) -> None:
        digest, salt = make_key_hash(key_bytes)
        self.key_hash = digest
        self.key_salt = salt
        self.save(update_fields=["key_hash", "key_salt"])

    def set_dual_encryption(
        self, kek: bytes, password: str, recovery_phrase_words: list[str]
    ) -> None:
        """
        Set up Option 2 dual-path encryption for individual users.

        Args:
            kek: 32-byte survey encryption key (generated once)
            password: User's chosen password for unlocking
            recovery_phrase_words: List of BIP39 words for recovery

        This encrypts the KEK twice:
        1. With password-derived key -> encrypted_kek_password
        2. With recovery-phrase-derived key -> encrypted_kek_recovery

        Also stores a recovery hint (first...last word).
        """
        from .utils import create_recovery_hint, encrypt_kek_with_passphrase

        # Encrypt KEK with password
        self.encrypted_kek_password = encrypt_kek_with_passphrase(kek, password)

        # Encrypt KEK with recovery phrase
        recovery_phrase = " ".join(recovery_phrase_words)
        self.encrypted_kek_recovery = encrypt_kek_with_passphrase(kek, recovery_phrase)

        # Store recovery hint
        self.recovery_code_hint = create_recovery_hint(recovery_phrase_words)

        # Also set the old-style key hash for compatibility
        digest, salt = make_key_hash(kek)
        self.key_hash = digest
        self.key_salt = salt

        # Save all fields
        self.save(
            update_fields=[
                "encrypted_kek_password",
                "encrypted_kek_recovery",
                "recovery_code_hint",
                "key_hash",
                "key_salt",
            ]
        )

    def unlock_with_password(self, password: str) -> bytes | None:
        """
        Unlock survey using password (Option 2).

        Args:
            password: User's password

        Returns:
            32-byte KEK if successful, None if decryption fails

        This attempts to decrypt encrypted_kek_password with the provided password.
        """
        from cryptography.exceptions import InvalidTag

        from .utils import decrypt_kek_with_passphrase

        if not self.encrypted_kek_password:
            return None

        try:
            kek = decrypt_kek_with_passphrase(self.encrypted_kek_password, password)
            return kek
        except (InvalidTag, Exception):
            return None

    def unlock_with_recovery(self, recovery_phrase: str) -> bytes | None:
        """
        Unlock survey using recovery phrase (Option 2).

        Args:
            recovery_phrase: Space-separated BIP39 recovery phrase

        Returns:
            32-byte KEK if successful, None if decryption fails

        This attempts to decrypt encrypted_kek_recovery with the provided phrase.
        """
        from cryptography.exceptions import InvalidTag

        from .utils import decrypt_kek_with_passphrase

        if not self.encrypted_kek_recovery:
            return None

        try:
            kek = decrypt_kek_with_passphrase(
                self.encrypted_kek_recovery, recovery_phrase
            )
            return kek
        except (InvalidTag, Exception):
            return None

    def has_dual_encryption(self) -> bool:
        """Check if survey uses Option 2 dual-path encryption."""
        return bool(self.encrypted_kek_password and self.encrypted_kek_recovery)

    def has_any_encryption(self) -> bool:
        """
        Check if survey has any form of encryption enabled.

        Returns:
            True if the survey has at least one encryption method configured
            (password, recovery phrase, OIDC, or organization)

        This is used to determine if encryption setup is needed when publishing.
        A survey with any encryption method is considered "encrypted" and won't
        require the encryption setup flow.
        """
        return bool(
            self.encrypted_kek_password
            or self.encrypted_kek_recovery
            or self.encrypted_kek_oidc
            or self.encrypted_kek_org
        )

    def setup_submission_keypair(self) -> bytes:
        """Generate and attach a submission keypair for this survey.

        Returns:
            The raw 32-byte X25519 private key. The caller must wrap it with
            the owner's credentials (password / recovery phrase / OIDC / org
            key) via the existing encrypted_kek_* setters — those helpers
            wrap arbitrary 32-byte keys, so no other changes are needed.

        The public key is stored on the survey and used to encrypt responses
        at submission time; the server never needs the private key to
        encrypt.
        """
        from .utils import generate_submission_keypair

        private_key, public_key = generate_submission_keypair()
        self.submission_public_key = public_key
        if self.pk:
            # Persist immediately: the set_*_encryption helpers save with
            # narrow update_fields lists that would drop this column.
            Survey.objects.filter(pk=self.pk).update(submission_public_key=public_key)
        return private_key

    def has_submission_keypair(self) -> bool:
        """Check if this survey encrypts submissions with its public key.

        When True, decryption material is available after unlock:
        - New (setup-flow) surveys: encrypted_kek_* hold the wrapped private
          key, so unlock returns it directly.
        - Migrated surveys: encrypted_kek_* still hold the wrapped KEK and
          enc_submission_private_key holds the private key encrypted under
          the KEK; unlock returns the KEK, then get_submission_private_key()
          unwraps the private key.
        """
        return bool(self.submission_public_key)

    def get_submission_private_key(self, kek: bytes) -> bytes | None:
        """Unwrap the submission private key using the survey's KEK.

        Only applies to migrated surveys (enc_submission_private_key set).
        Returns None when this survey stores the private key directly in
        encrypted_kek_* (setup-flow surveys) or when decryption fails.
        """
        from .utils import decrypt_sensitive

        if not self.enc_submission_private_key:
            return None
        try:
            payload = decrypt_sensitive(kek, bytes(self.enc_submission_private_key))
            return bytes.fromhex(payload["private_key"])
        except Exception:
            return None

    def needs_encryption_migration(self) -> bool:
        """Check if this survey still needs the interactive security upgrade.

        True for surveys that require whole-response encryption (Option C
        predicate), predate the submission-keypair scheme, and still hold
        response data in the legacy format (plaintext answers and/or legacy
        KEK-encrypted blobs).
        """
        if self.has_submission_keypair():
            return False
        if not self.requires_whole_response_encryption():
            return False
        return (
            self.responses.filter(enc_answers__isnull=True, answers__isnull=False)
            .exclude(answers={})
            .exists()
            or self.responses.filter(enc_answers__isnull=False).exists()
            or self.responses.filter(enc_demographics__isnull=False).exists()
        )

    def collects_patient_data(self) -> bool:
        """
        Check if this survey collects patient data.

        Returns:
            True if survey has a patient_details_encrypted question group

        A survey collects patient data if it includes a question group with
        schema.template == "patient_details_encrypted". Such surveys require
        whole-response encryption (not just demographics).
        """
        return self.question_groups.filter(
            schema__template="patient_details_encrypted"
        ).exists()

    def owner_is_sso(self) -> bool:
        """Check if the survey owner authenticates via SSO / OIDC."""
        from checktick_app.core.models import UserOIDC

        return UserOIDC.objects.filter(user_id=self.owner_id).exists()

    def has_encryption_opt_out(self) -> bool:
        """Check if a historical encryption opt-out declaration is recorded.

        The creator-facing opt-out mechanism was removed: every survey now
        encrypts responses at rest and new declarations cannot be created.
        Rows recorded before the removal (explicit "1.0" declarations and
        pre-upgrade "legacy-1.0" grandfathering) are honoured solely so
        their owners keep access to data that was stored plaintext under
        the old policy — see requires_whole_response_encryption().
        """
        return bool(
            self.encryption_opt_out_at
            and self.encryption_opt_out_declaration_version
            and self.respondent_audience == self.RespondentAudience.STAFF
        )

    def requires_whole_response_encryption(self) -> bool:
        """
        Check if responses to this survey should be fully encrypted (Option C).

        Returns:
            True if all response data (not just demographics) should be
            encrypted with store_complete_response()

        The predicate returns True for every survey, with one legacy
        exception: surveys holding a historical opt-out declaration
        (password owner, staff audience, no patient identifiers) store
        plaintext so their owners retain access to data collected under
        the pre-removal policy. New declarations cannot be created — the
        publish-flow opt-out was removed once encryption became the
        universal default.

        Draft surveys may still store plaintext answers regardless of this
        predicate (enforced at the submission layer, not here).
        """
        if self.collects_patient_data():
            return True
        if self.has_submission_keypair():
            # A submission keypair means encryption is set up; a declaration
            # cannot disable it.
            return True
        if self.respondent_audience in (
            self.RespondentAudience.PATIENT,
            self.RespondentAudience.PUBLIC,
        ):
            return True
        if self.owner_is_sso():
            return True
        # Legacy path: historical declaration rows keep their plaintext
        # storage so owners never lose access to pre-removal data.
        return not self.has_encryption_opt_out()

    def sso_user_needs_passphrase(self) -> bool:
        """
        Check if SSO users need to set a passphrase for this survey.

        Returns:
            True if SSO users must set passphrase (not just use auto-unlock)

        When survey collects patient data AND require_passphrase_for_patient_data
        is True, SSO users must set up password-based encryption in addition to
        (or instead of) OIDC auto-unlock.
        """
        return self.collects_patient_data() and self.require_passphrase_for_patient_data

    def is_patient_data_readonly(self) -> bool:
        """
        Check if this survey's patient data is in readonly mode due to tier downgrade.

        Returns:
            True if survey collects patient data but owner no longer has permission.

        This happens when a user:
        1. Had a paid tier (Pro, Team, Organization)
        2. Created a survey with patient data
        3. Downgraded to FREE tier

        In this state:
        - Survey data remains encrypted and accessible
        - Survey cannot be edited (questions/groups are readonly)
        - Survey responses can still be viewed (with unlock)
        - User must upgrade to edit the survey again
        """
        if not self.collects_patient_data():
            return False

        from checktick_app.core.tier_limits import check_patient_data_permission

        can_collect, _ = check_patient_data_permission(self.owner)
        return not can_collect

    def set_oidc_encryption(self, kek: bytes, user) -> None:
        """
        Set up OIDC encryption for automatic survey unlocking.

        Args:
            kek: 32-byte survey encryption key (same as dual encryption)
            user: User with associated UserOIDC record

        This encrypts the KEK with the user's OIDC-derived key,
        enabling automatic unlock when they're authenticated via SSO.
        """
        from .utils import encrypt_kek_with_oidc

        # Get user's OIDC record
        if not hasattr(user, "oidc"):
            raise ValueError(
                f"User {user.username} does not have OIDC authentication configured"
            )

        oidc_record = user.oidc

        # Encrypt KEK with OIDC-derived key
        salt = oidc_record.key_derivation_salt
        if isinstance(salt, memoryview):
            salt = salt.tobytes()
        elif not isinstance(salt, bytes):
            salt = bytes(salt)

        self.encrypted_kek_oidc = encrypt_kek_with_oidc(
            kek, oidc_record.provider, oidc_record.subject, salt
        )

        self.save(update_fields=["encrypted_kek_oidc"])

    def has_oidc_encryption(self) -> bool:
        """Check if survey has OIDC encryption enabled."""
        return bool(self.encrypted_kek_oidc)

    def unlock_with_oidc(self, user) -> bytes | None:
        """
        Unlock survey using OIDC authentication (automatic unlock).

        Args:
            user: User with OIDC authentication

        Returns:
            32-byte KEK if successful, None if decryption fails

        This attempts to decrypt encrypted_kek_oidc using the user's OIDC identity.
        """
        from cryptography.exceptions import InvalidTag

        from .utils import decrypt_kek_with_oidc

        if not self.encrypted_kek_oidc:
            return None

        # Check if user has OIDC authentication
        if not hasattr(user, "oidc"):
            return None

        oidc_record = user.oidc

        try:
            salt = oidc_record.key_derivation_salt
            if isinstance(salt, memoryview):
                salt = salt.tobytes()
            elif not isinstance(salt, bytes):
                salt = bytes(salt)

            kek = decrypt_kek_with_oidc(
                self.encrypted_kek_oidc, oidc_record.provider, oidc_record.subject, salt
            )
            return kek
        except (InvalidTag, Exception):
            return None

    def can_user_unlock_automatically(self, user) -> bool:
        """
        Check if user can automatically unlock this survey via OIDC.

        Args:
            user: User to check

        Returns:
            True if automatic unlock is possible, False otherwise
        """
        return (
            self.has_oidc_encryption()
            and hasattr(user, "oidc")
            and user.is_authenticated
        )

    def set_org_encryption(self, kek: bytes, organization: Organization) -> None:
        """
        Set up Option 1 organization-level key escrow.

        Args:
            kek: 32-byte survey encryption key (same KEK used for password/OIDC encryption)
            organization: Organization whose master key will encrypt the KEK

        This encrypts the KEK with the organization's master key,
        enabling organization owners/admins to recover surveys from their members.

        In production, organization.encrypted_master_key should be encrypted with
        AWS KMS or Azure Key Vault. For development/testing, it can be plaintext.
        """
        from .utils import encrypt_kek_with_org_key

        if not organization.encrypted_master_key:
            raise ValueError(
                f"Organization {organization.name} does not have a master key configured"
            )

        # Encrypt KEK with organization master key
        self.encrypted_kek_org = encrypt_kek_with_org_key(
            kek, organization.encrypted_master_key
        )

        self.save(update_fields=["encrypted_kek_org"])

    def has_org_encryption(self) -> bool:
        """Check if survey has organization-level encryption enabled."""
        return bool(self.encrypted_kek_org)

    def unlock_with_org_key(self, organization: Organization) -> bytes | None:
        """
        Unlock survey using organization master key (administrative recovery).

        Args:
            organization: Organization attempting to unlock the survey

        Returns:
            32-byte KEK if successful, None if decryption fails

        This should only be used by organization owners/admins for legitimate
        recovery scenarios. All calls should be logged for audit compliance.
        """
        from cryptography.exceptions import InvalidTag

        from .utils import decrypt_kek_with_org_key

        if not self.encrypted_kek_org:
            return None

        if not organization.encrypted_master_key:
            return None

        # Verify survey belongs to this organization
        if self.organization != organization:
            return None

        try:
            kek = decrypt_kek_with_org_key(
                self.encrypted_kek_org, organization.encrypted_master_key
            )
            return kek
        except (InvalidTag, Exception):
            return None

    # Translation and Cloning Methods

    def get_available_translations(self):
        """
        Get all translations of this survey.

        Returns:
            QuerySet of Survey objects that are translations of this survey,
            excluding this survey itself.
        """
        if not self.translation_group:
            return Survey.objects.none()
        return Survey.objects.filter(translation_group=self.translation_group).exclude(
            id=self.id
        )

    def get_translation(self, language_code: str):
        """
        Get a specific translation by language code.

        Args:
            language_code: Language code (e.g., 'fr', 'es', 'de')

        Returns:
            Survey object if translation exists, None otherwise
        """
        if not self.translation_group:
            return None
        return (
            Survey.objects.filter(
                translation_group=self.translation_group, language=language_code
            )
            .exclude(id=self.id)
            .first()
        )

    def create_clone(
        self, new_name: str | None = None, new_slug: str | None = None
    ) -> "Survey":
        """
        Create a complete clone of this survey.

        This creates a new survey with:
        - All question groups (as copies, not references)
        - All questions with their conditions
        - Same settings and configuration
        - New name and slug

        Args:
            new_name: Name for the cloned survey (defaults to "Copy of [original]")
            new_slug: Slug for the cloned survey (auto-generated if not provided)

        Returns:
            New Survey object (unsaved, in DRAFT status)
        """
        from django.utils.text import slugify as django_slugify

        # Generate name and slug
        if new_name is None:
            new_name = f"Copy of {self.name}"
        if new_slug is None:
            base_slug = django_slugify(new_name)
            new_slug = base_slug
            counter = 1
            while Survey.objects.filter(slug=new_slug).exists():
                new_slug = f"{base_slug}-{counter}"
                counter += 1

        # Create new survey with same settings
        cloned_survey = Survey(
            owner=self.owner,
            organization=self.organization,
            name=new_name,
            slug=new_slug,
            description=self.description,
            style=self.style.copy() if self.style else {},
            # Reset dates and publishing status
            status=Survey.Status.DRAFT,
            visibility=self.visibility,
            start_at=None,
            end_at=None,
            published_at=None,
            unlisted_key=None,
            max_responses=self.max_responses,
            captcha_required=self.captcha_required,
            no_patient_data_ack=self.no_patient_data_ack,
            allow_any_authenticated=self.allow_any_authenticated,
            # Copy encryption settings (but not the actual keys - those are survey-specific)
            recovery_threshold=self.recovery_threshold,
            recovery_shares_count=self.recovery_shares_count,
            # Copy retention settings
            retention_months=self.retention_months,
            # Language settings - same language as original
            language=self.language,
            is_original=True,
            # No translation linking for plain clones
            translation_group=None,
            translated_from=None,
        )
        cloned_survey.save()

        # Clone question groups and questions
        for qg in self.question_groups.all():
            # Create a copy of the question group
            cloned_qg = QuestionGroup.objects.create(
                owner=qg.owner,
                name=qg.name,
                description=qg.description,
            )

            # Copy all questions from this group
            questions_map = {}  # Maps old question ID to new question
            for question in self.questions.filter(group=qg):
                cloned_question = SurveyQuestion.objects.create(
                    survey=cloned_survey,
                    group=cloned_qg,
                    text=question.text,
                    type=question.type,
                    required=question.required,
                    order=question.order,
                    options=question.options.copy() if question.options else {},
                    dataset=question.dataset,
                )
                questions_map[question.id] = cloned_question

            # Copy question conditions (after all questions are created)
            for question in self.questions.filter(group=qg):
                for condition in question.conditions.all():
                    # Map old question IDs to new ones for target_question
                    target = None
                    if (
                        condition.target_question_id
                        and condition.target_question_id in questions_map
                    ):
                        target = questions_map[condition.target_question_id]

                    SurveyQuestionCondition.objects.create(
                        question=questions_map[question.id],
                        operator=condition.operator,
                        value=condition.value,
                        target_question=target,
                        action=condition.action,
                        order=condition.order,
                        description=condition.description,
                    )

            # Add question group to survey
            cloned_survey.question_groups.add(cloned_qg)

        return cloned_survey

    def create_translation(
        self, target_language: str, translator_name: str | None = None
    ) -> "Survey":
        """
        Create a translation clone of this survey.

        This creates a clone and sets up translation linking:
        - Creates or reuses a translation_group UUID
        - Sets the target language
        - Marks as translated (is_original=False)
        - Links back to source survey

        Note: This only creates the structure. The actual translation
        of question text is done separately (typically via LLM).

        Args:
            target_language: Target language code (e.g., 'fr', 'es', 'de')
            translator_name: Optional name/identifier for translator

        Returns:
            New Survey object (saved, in DRAFT status, ready for translation)

        Raises:
            ValueError: If translation already exists for this language
        """
        import uuid

        # Check if translation already exists
        if self.translation_group:
            existing = self.get_translation(target_language)
            if existing:
                raise ValueError(
                    f"Translation to {target_language} already exists (ID: {existing.id})"
                )

        # Ensure original has a translation group
        if not self.translation_group:
            self.translation_group = str(uuid.uuid4())
            self.save(update_fields=["translation_group"])

        # Create the clone
        translated_name = f"{self.name} ({target_language.upper()})"
        cloned_survey = self.create_clone(
            new_name=translated_name, new_slug=f"{self.slug}-{target_language}"
        )

        # Update translation-specific fields
        cloned_survey.language = target_language
        cloned_survey.translation_group = self.translation_group
        cloned_survey.is_original = False
        cloned_survey.translated_from = self
        cloned_survey.save(
            update_fields=[
                "language",
                "translation_group",
                "is_original",
                "translated_from",
            ]
        )

        return cloned_survey

    def translate_survey_content(
        self, target_survey: "Survey", use_llm: bool = True
    ) -> dict[str, any]:
        """
        Translate the text content of this survey into the target survey.

        This method translates:
        - Survey name and description
        - Question text and options
        - Question group names and descriptions

        Args:
            target_survey: The survey to populate with translated content
            use_llm: Whether to use LLM for translation (default: True)

        Returns:
            Dictionary with translation results:
            {
                'success': bool,
                'translated_fields': int,
                'errors': list,
                'warnings': list
            }

        Note: Target survey must already exist (created via create_translation).
        This method updates the target survey in place.
        """
        from .llm_client import (
            ConversationalSurveyLLM,
            load_translation_prompt_from_docs,
        )

        results = {
            "success": False,
            "translated_fields": 0,
            "errors": [],
            "warnings": [],
        }

        # Verify target is a translation
        if target_survey.translated_from_id != self.id:
            results["errors"].append(
                "Target survey is not a translation of this survey"
            )
            return results

        target_lang = target_survey.language
        target_lang_name = LANGUAGE_NAMES.get(target_lang, target_lang)

        if not use_llm:
            results["warnings"].append(
                "LLM translation disabled - content must be translated manually"
            )
            return results

        try:
            llm = ConversationalSurveyLLM()
        except Exception as e:
            results["errors"].append(f"Failed to initialize LLM: {str(e)}")
            return results

        # Build complete survey structure for context-aware translation
        try:
            # Collect all content to translate
            survey_structure = {
                "metadata": {
                    "name": self.name or "",
                    "description": self.description or "",
                },
                "question_groups": [],
            }

            # Gather all question groups and questions
            for source_qg in self.question_groups.all():
                group_data = {
                    "name": source_qg.name or "",
                    "description": source_qg.description or "",
                    "questions": [],
                }

                source_questions = self.questions.filter(group=source_qg).order_by(
                    "order"
                )
                for source_q in source_questions:
                    question_data = {"text": source_q.text or ""}

                    # Include choices if present
                    if source_q.options and isinstance(source_q.options, dict):
                        if "choices" in source_q.options:
                            question_data["choices"] = source_q.options["choices"]

                    # Include likert scale labels
                    if source_q.type == "likert" and source_q.options:
                        if isinstance(source_q.options, list) and source_q.options:
                            # Check if it's categories (list of labels) or number scale (dict)
                            first_option = source_q.options[0]
                            if isinstance(first_option, dict):
                                # Number scale format with min/max/left/right labels
                                if first_option.get("type") in [
                                    "number-scale",
                                    "number",
                                ]:
                                    scale_data = {}
                                    if "left" in first_option and first_option["left"]:
                                        scale_data["left_label"] = first_option["left"]
                                    if (
                                        "right" in first_option
                                        and first_option["right"]
                                    ):
                                        scale_data["right_label"] = first_option[
                                            "right"
                                        ]
                                    if scale_data:
                                        question_data["likert_scale"] = scale_data
                                # Categories format with labels list
                                elif "labels" in first_option:
                                    question_data["likert_categories"] = first_option[
                                        "labels"
                                    ]
                            elif isinstance(first_option, str):
                                # Simple list of category strings
                                question_data["likert_categories"] = source_q.options
                        elif isinstance(source_q.options, list):
                            # List of strings (categories)
                            question_data["likert_categories"] = source_q.options

                    group_data["questions"].append(question_data)

                survey_structure["question_groups"].append(group_data)

            # Load system prompt from documentation for transparency
            # Template variables are substituted automatically
            system_msg = load_translation_prompt_from_docs(
                target_language_name=target_lang_name, target_language_code=target_lang
            )

            # Send entire survey for translation
            conversation = [
                {
                    "role": "user",
                    "content": f"""Translate this complete medical survey to {target_lang_name}.

SURVEY TO TRANSLATE:
{json.dumps(survey_structure, ensure_ascii=False, indent=2)}

Return the translation as JSON following the exact structure specified in the system message.""",
                }
            ]

            response = llm.chat_with_custom_system_prompt(
                system_prompt=system_msg,
                conversation_history=conversation,
                temperature=0.2,  # Lower temperature for more consistent medical translations
                max_tokens=8000,  # Higher limit for complete survey translations
            )

            if not response:
                results["errors"].append("No response from translation service")
                return results

            # Log the raw response for debugging
            import logging
            import re

            logger = logging.getLogger(__name__)
            logger.info(
                f"LLM response length: {len(response) if response else 0} chars"
            )
            logger.debug(
                f"LLM response (first 500 chars): {response[:500] if response else 'None'}"
            )

            # Extract JSON from response (LLM may wrap it in markdown or add explanatory text)
            json_text = response

            # Try to extract JSON from markdown code blocks
            json_match = re.search(r"```json\s*\n(.*?)\n```", response, re.DOTALL)
            if json_match:
                json_text = json_match.group(1)
                logger.info("Extracted JSON from markdown code block")
            else:
                # Try to find JSON object boundaries
                json_match = re.search(r"\{.*\}", response, re.DOTALL)
                if json_match:
                    json_text = json_match.group(0)
                    logger.info("Extracted JSON by finding object boundaries")

            # Parse the complete translation
            try:
                translation = json.loads(json_text)
            except json.JSONDecodeError as e:
                # Log the problematic JSON for debugging
                logger.error(f"JSON decode error at position {e.pos}: {str(e)}")
                logger.error(
                    f"Context around error (chars {max(0, e.pos - 100)}:{e.pos + 100}): {json_text[max(0, e.pos - 100) : e.pos + 100]}"
                )

                # Try to salvage the JSON by fixing common issues
                try:
                    import re

                    fixed_json = json_text

                    # Remove trailing commas before closing braces/brackets (multiple passes)
                    prev_json = None
                    while prev_json != fixed_json:
                        prev_json = fixed_json
                        fixed_json = re.sub(r",(\s*[}\]])", r"\1", fixed_json)

                    # Remove any comments (// or /* */)
                    fixed_json = re.sub(r"//.*?$", "", fixed_json, flags=re.MULTILINE)
                    fixed_json = re.sub(r"/\*.*?\*/", "", fixed_json, flags=re.DOTALL)

                    translation = json.loads(fixed_json)
                    logger.info("Successfully parsed JSON after automatic fixes")
                except Exception as fix_error:
                    logger.error(f"Failed to fix JSON: {str(fix_error)}")
                    logger.error(f"Full response for debugging:\n{response}")
                    results["errors"].append(
                        f"Failed to parse translation response: {str(e)}"
                    )
                    return results

            # Check confidence level
            confidence = translation.get("confidence", "low")
            if confidence == "low":
                results["warnings"].append(
                    f"⚠️ LOW CONFIDENCE: {translation.get('confidence_notes', 'Professional medical translator review recommended')}"
                )
            elif confidence == "medium":
                results["warnings"].append(
                    f"MEDIUM CONFIDENCE: {translation.get('confidence_notes', 'Some terms may need review')}"
                )

            # Apply translations to target survey
            # Translate metadata
            metadata = translation.get("metadata", {})
            if metadata.get("name"):
                target_survey.name = metadata["name"]
                results["translated_fields"] += 1
            if metadata.get("description"):
                target_survey.description = metadata["description"]
                results["translated_fields"] += 1

            target_survey.save(update_fields=["name", "description"])

            # Translate question groups and questions
            translated_groups = translation.get("question_groups", [])
            source_groups = list(self.question_groups.all())

            for source_qg, trans_group in zip(source_groups, translated_groups):
                # Find corresponding group in target survey
                target_qg = target_survey.question_groups.filter(
                    name=source_qg.name
                ).first()
                if not target_qg:
                    continue

                # Apply group translations
                if trans_group.get("name"):
                    target_qg.name = trans_group["name"]
                    results["translated_fields"] += 1
                if trans_group.get("description"):
                    target_qg.description = trans_group["description"]
                    results["translated_fields"] += 1

                target_qg.save(update_fields=["name", "description"])

                # Translate questions
                source_questions = list(
                    self.questions.filter(group=source_qg).order_by("order")
                )
                target_questions = list(
                    target_survey.questions.filter(group=target_qg).order_by("order")
                )
                trans_questions = trans_group.get("questions", [])

                for source_q, target_q, trans_q in zip(
                    source_questions, target_questions, trans_questions
                ):
                    if trans_q.get("text"):
                        target_q.text = trans_q["text"]
                        results["translated_fields"] += 1

                    # Apply translated choices if present
                    if trans_q.get("choices"):
                        if target_q.options and isinstance(target_q.options, dict):
                            target_q.options = {
                                **target_q.options,
                                "choices": trans_q["choices"],
                            }
                            results["translated_fields"] += 1

                    # Apply translated likert categories if present
                    if trans_q.get("likert_categories"):
                        if isinstance(target_q.options, list):
                            # Simple list format
                            target_q.options = trans_q["likert_categories"]
                            results["translated_fields"] += 1
                        elif isinstance(target_q.options, list) and target_q.options:
                            first_opt = target_q.options[0]
                            if isinstance(first_opt, dict) and "labels" in first_opt:
                                # Categories format with labels dict
                                first_opt["labels"] = trans_q["likert_categories"]
                                results["translated_fields"] += 1

                    # Apply translated likert number scale labels if present
                    if trans_q.get("likert_scale"):
                        scale_data = trans_q["likert_scale"]
                        if isinstance(target_q.options, list) and target_q.options:
                            first_opt = target_q.options[0]
                            if isinstance(first_opt, dict):
                                if "left_label" in scale_data:
                                    first_opt["left"] = scale_data["left_label"]
                                    results["translated_fields"] += 1
                                if "right_label" in scale_data:
                                    first_opt["right"] = scale_data["right_label"]
                                    results["translated_fields"] += 1

                    target_q.save(update_fields=["text", "options"])

        except Exception as e:
            results["errors"].append(f"Error during translation: {str(e)}")

        # Set success flag
        results["success"] = (
            len(results["errors"]) == 0 and results["translated_fields"] > 0
        )

        if results["success"]:
            results["warnings"].append(
                "Please review translations for accuracy before publishing"
            )

        return results

    # Data Governance Methods

    def close_survey(self, user: User) -> None:
        """Close survey and start retention period."""
        from datetime import timedelta

        self.status = self.Status.CLOSED
        self.closed_at = timezone.now()
        self.closed_by = user
        self.deletion_date = self.closed_at + timedelta(days=self.retention_months * 30)
        self.save()

        # Schedule deletion warnings (will be implemented in tasks)
        # from .tasks import schedule_deletion_warnings
        # schedule_deletion_warnings.delay(self.id)

    def extend_retention(self, months: int, user: User, reason: str) -> None:
        """Extend retention period (max 24 months total)."""
        from datetime import timedelta

        if not self.closed_at:
            raise ValueError("Cannot extend retention on unclosed survey")

        # Check total retention doesn't exceed 24 months
        new_total_months = self.retention_months + months
        if new_total_months > 24:
            raise ValueError(
                f"Cannot exceed 24 months total retention "
                f"(currently at {self.retention_months} months, "
                f"trying to add {months} months)"
            )

        # Store old values for email notification
        old_retention_months = self.retention_months
        old_deletion_date = self.deletion_date

        # Update retention period and deletion date
        self.retention_months = new_total_months
        self.deletion_date = self.closed_at + timedelta(days=self.retention_months * 30)
        self.save()

        # Send email notification
        self._send_retention_extension_notification(
            user=user,
            old_months=old_retention_months,
            new_months=new_total_months,
            months_added=months,
            old_deletion_date=old_deletion_date,
            new_deletion_date=self.deletion_date,
            reason=reason,
        )

        # Log extension (will create DataRetentionExtension model later)
        # DataRetentionExtension.objects.create(...)

        # Reschedule warnings
        # from .tasks import schedule_deletion_warnings
        # schedule_deletion_warnings.delay(self.id)

    def soft_delete(self) -> None:
        """Soft delete survey (30-day grace period)."""
        from datetime import timedelta

        self.deleted_at = timezone.now()
        self.hard_deletion_date = self.deleted_at + timedelta(days=30)
        self.save()

        # Schedule hard deletion
        # from .tasks import schedule_hard_deletion
        # schedule_hard_deletion.apply_async(
        #     args=[self.id],
        #     eta=self.hard_deletion_date
        # )

    def hard_delete(self) -> None:
        """
        Permanently delete survey data with cryptographic key erasure.

        This implements secure deletion by:
        1. Overwriting encryption keys with random data
        2. Deleting all response data
        3. Deleting export records
        4. Purging Vault backups (if applicable)
        5. Creating audit trail
        6. Final database deletion

        The key overwriting ensures that even if encrypted data somehow survives
        in backups or disk remnants, it cannot be decrypted.
        """
        import logging
        import secrets

        logger = logging.getLogger(__name__)

        logger.info(f"Starting hard deletion for survey {self.slug} (ID: {self.id})")

        # Step 1: Overwrite encryption keys with random data before deletion
        # This is defense-in-depth: makes key recovery impossible even from backups
        keys_overwritten = []
        if self.encrypted_kek_password:
            self.encrypted_kek_password = secrets.token_bytes(64)
            keys_overwritten.append("password")
        if self.encrypted_kek_recovery:
            self.encrypted_kek_recovery = secrets.token_bytes(64)
            keys_overwritten.append("recovery")
        if self.encrypted_kek_oidc:
            self.encrypted_kek_oidc = secrets.token_bytes(64)
            keys_overwritten.append("oidc")
        if self.encrypted_kek_org:
            self.encrypted_kek_org = secrets.token_bytes(64)
            keys_overwritten.append("org")
        if self.enc_submission_private_key:
            self.enc_submission_private_key = secrets.token_bytes(64)
            keys_overwritten.append("submission_private_key")
        if self.submission_public_key:
            self.submission_public_key = secrets.token_bytes(64)
            keys_overwritten.append("submission_public_key")

        if keys_overwritten:
            self.save(
                update_fields=[
                    "encrypted_kek_password",
                    "encrypted_kek_recovery",
                    "encrypted_kek_oidc",
                    "encrypted_kek_org",
                    "enc_submission_private_key",
                    "submission_public_key",
                ]
            )
            logger.info(
                f"Cryptographic keys overwritten for survey {self.slug}: "
                f"{', '.join(keys_overwritten)}"
            )

        # Step 2: Count and delete all responses (encrypted data)
        response_count = 0
        if hasattr(self, "responses"):
            response_count = self.responses.count()
            self.responses.all().delete()
            logger.info(f"Deleted {response_count} responses for survey {self.slug}")

        # Step 3: Delete data exports
        try:
            from .models import DataExport

            export_count = DataExport.objects.filter(survey=self).count()
            DataExport.objects.filter(survey=self).delete()
            logger.info(f"Deleted {export_count} export records for survey {self.slug}")
        except Exception as e:
            logger.warning(f"Failed to delete exports for survey {self.slug}: {e}")

        # Step 4: Purge escrowed keys from Vault (if using platform key escrow)
        try:
            from .vault_client import get_vault_client

            vault_client = get_vault_client()
            vault_path = f"surveys/{self.id}/kek"
            vault_client.purge_survey_kek(vault_path)
            logger.info(
                f"Purged Vault escrow keys for survey {self.slug} at {vault_path}"
            )
        except ImportError:
            # VaultClient not available in this environment
            logger.debug("VaultClient not available - skipping Vault key purge")
        except AttributeError:
            # purge_survey_kek method doesn't exist yet
            logger.debug("VaultClient.purge_survey_kek not implemented - skipping")
        except Exception as e:
            # Log but don't fail deletion
            logger.warning(
                f"Failed to purge Vault keys for survey {self.slug}: {e}",
                exc_info=True,
            )

        # Step 5: Create audit record BEFORE final deletion
        try:
            audit_data = {
                "survey_id": self.id,
                "survey_slug": self.slug,
                "survey_name": self.name,
                "owner": self.owner.username if self.owner else None,
                "response_count": response_count,
                "deleted_at": timezone.now().isoformat(),
                "encryption_keys_erased": keys_overwritten,
            }
            # Store in audit log (implementation depends on your AuditLog model)
            logger.info(f"Audit trail created for hard deletion: {audit_data}")
        except Exception as e:
            logger.error(
                f"Failed to create audit record for survey {self.slug}: {e}",
                exc_info=True,
            )

        # Step 6: Final database deletion
        survey_id = self.id
        survey_slug = self.slug
        self.delete()
        logger.info(f"Survey hard deleted: {survey_slug} (ID: {survey_id})")

    @property
    def days_until_deletion(self) -> int | None:
        """Days remaining until automatic deletion."""
        if not self.deletion_date or self.deleted_at:
            return None
        delta = self.deletion_date - timezone.now()
        return max(0, delta.days)

    @property
    def can_extend_retention(self) -> bool:
        """Check if retention can be extended."""
        if not self.closed_at:
            return False
        return self.retention_months < 24

    def _send_retention_extension_notification(
        self,
        user: User,
        old_months: int,
        new_months: int,
        months_added: int,
        old_deletion_date,
        new_deletion_date,
        reason: str,
    ) -> None:
        """Send email notification when retention period is extended."""
        from django.conf import settings
        from django.template.loader import render_to_string

        from checktick_app.core.email_utils import (
            get_platform_branding,
            send_branded_email,
        )

        subject = f"Retention Period Extended: {self.name}"

        branding = get_platform_branding()

        # Send to survey owner
        markdown_content = render_to_string(
            "emails/data_governance/retention_extended.md",
            {
                "survey": self,
                "extended_by": user,
                "old_months": old_months,
                "new_months": new_months,
                "months_added": months_added,
                "old_deletion_date": old_deletion_date.strftime("%B %d, %Y"),
                "new_deletion_date": new_deletion_date.strftime("%B %d, %Y"),
                "reason": reason,
                "brand_title": branding["title"],
                "site_url": getattr(settings, "SITE_URL", "http://localhost:8000"),
            },
        )

        send_branded_email(
            to_email=self.owner.email,
            subject=subject,
            markdown_content=markdown_content,
            branding=branding,
        )

        # Also notify organization administrators
        if self.organization:
            org_admin_emails = [self.organization.owner.email]
            # Filter out survey owner if they're also org owner
            if self.owner.email not in org_admin_emails:
                for admin_email in org_admin_emails:
                    send_branded_email(
                        to_email=admin_email,
                        subject=subject,
                        markdown_content=markdown_content,
                        branding=branding,
                    )

    @property
    def is_closed(self) -> bool:
        """Check if survey is closed."""
        return self.status == self.Status.CLOSED or self.closed_at is not None

    @property
    def style_icon_url(self) -> str:
        """Sanitised per-survey icon URL for <link rel="icon"> favicons.

        Read-time defence in depth (same policy as _sanitise_brand_overrides):
        style values written via admin, import, or legacy data can bypass the
        write-time validator, so schemes are re-checked before the URL reaches
        a template attribute. Returns "" when unset or unsafe.
        """
        from checktick_app.core.theme_utils import is_safe_url

        icon_url = (self.style or {}).get("icon_url", "")
        return icon_url if is_safe_url(icon_url) else ""

    @property
    def is_closed_early(self) -> bool:
        """Check if survey is closed before its end date."""
        return (
            self.is_closed
            and self.end_at
            and self.closed_at
            and self.closed_at < self.end_at
        )


class SurveyQuestion(models.Model):
    class Types(models.TextChoices):
        TEXT = "text", "Free text"
        MULTIPLE_CHOICE_SINGLE = "mc_single", "Multiple choice (single)"
        MULTIPLE_CHOICE_MULTI = "mc_multi", "Multiple choice (multi)"
        LIKERT = "likert", "Likert scale"
        ORDERABLE = "orderable", "Orderable list"
        YESNO = "yesno", "Yes/No"
        DROPDOWN = "dropdown", "Dropdown"
        IMAGE_CHOICE = "image", "Image choice"
        LONG_TEXT = "long_text", "Long text (textarea)"
        CONTENT_BLOCK = "content_block", "Content block"
        TEMPLATE_PATIENT = "template_patient", "Patient details template"
        TEMPLATE_PROFESSIONAL = "template_professional", "Professional details template"
        GRID = "grid", "Grid of sub-questions"

    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="questions"
    )
    group = models.ForeignKey(
        QuestionGroup, on_delete=models.SET_NULL, null=True, blank=True
    )
    # [Grid subquestions] Parent grid question. Rows of a grid are real
    # SurveyQuestion rows (type per-row, usually likert) with parent set;
    # answers stay flat (keyed by row id) so submissions, progress,
    # analytics, and exports need no nested shape. NULL = top-level
    # question.
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="subquestions",
        help_text="Grid this row belongs to (NULL for top-level questions)",
    )
    text = models.TextField()
    type = models.CharField(max_length=50, choices=Types.choices)
    options = models.JSONField(default=list, blank=True)
    required = models.BooleanField(default=False)
    order = models.PositiveIntegerField(default=0)
    hidden_by_default = models.BooleanField(
        default=False,
        help_text=(
            "When True, the question is hidden unless a SHOW condition reveals it. "
            "When False (default), it is shown unless a HIDE condition hides it."
        ),
    )
    dataset = models.ForeignKey(
        "DataSet",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="questions",
        help_text="Optional link to a shared dataset for dropdown options",
    )
    # [Respondent categories] Category rules gating this question
    # (dimension -> [allowed values]). Empty/absent = visible to all. The
    # field exists on the model but is not enforced by the runtime hook in
    # this release; group-level filtering ships first (see
    # docs/respondent-categories-implementation-plan.md Resolved decisions 4).
    required_categories = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Category rules gating this question (dimension -> [allowed "
            "values]). Empty/absent = visible to all."
        ),
    )

    class Meta:
        ordering = ["order", "id"]

    # Question types allowed as grid rows. Likert covers the 360° case
    # (shared scale per row); the others keep the grid honest for mixed
    # instruments. Rows with their own type are rendered inline by the
    # parent grid, not as standalone questions.
    GRID_ROW_TYPES = {
        Types.LIKERT,
        Types.YESNO,
        Types.MULTIPLE_CHOICE_SINGLE,
        Types.MULTIPLE_CHOICE_MULTI,
        Types.DROPDOWN,
        Types.TEXT,
        Types.LONG_TEXT,
    }

    def clean(self):
        """Validate question-level constraints.

        Content blocks have no answer input, so ``required`` is meaningless
        and must always be ``False``. Enforced here as the last line of
        defence (the parser and builder form also force it).

        Grid parents are the same: the stem has no answer of its own (each
        row is answered separately), so ``required`` must be ``False`` —
        the builder applies the stem's required flag to every row instead.
        Grid rows must point at a grid parent, may not be grids themselves,
        and must use a row-compatible type.
        """
        from django.core.exceptions import ValidationError

        super().clean()
        if self.type == self.Types.CONTENT_BLOCK and self.required:
            raise ValidationError(
                {"required": "Content blocks cannot be required (they have no answer)."}
            )
        if self.type == self.Types.GRID:
            if self.required:
                raise ValidationError(
                    {
                        "required": (
                            "Grid stems cannot be required (each row is "
                            "answered separately). Mark the grid required to "
                            "apply it to every row."
                        )
                    }
                )
            if self.parent_id is not None:
                raise ValidationError(
                    {
                        "parent": (
                            "Grid rows cannot be grids themselves (no nested " "grids)."
                        )
                    }
                )
        if self.parent_id is not None:
            if self.type == self.Types.GRID:
                # Covered above; kept explicit for clarity.
                raise ValidationError({"type": "Grid rows cannot be grids themselves."})
            if self.type not in self.GRID_ROW_TYPES:
                raise ValidationError(
                    {
                        "type": (
                            f"{self.type} questions cannot be grid rows. "
                            "Allowed row types: likert, yesno, mc_single, "
                            "mc_multi, dropdown, text, long_text."
                        )
                    }
                )


def question_image_upload_path(instance, filename):
    """
    Generate upload path for question images.
    Images are stored in: question_images/{survey_slug}/{question_id}/{filename}
    """
    import os

    ext = os.path.splitext(filename)[1].lower()
    # Use a UUID for the filename to avoid conflicts
    import uuid

    new_filename = f"{uuid.uuid4().hex}{ext}"
    return f"question_images/{instance.question.survey.slug}/{instance.question.id}/{new_filename}"


class QuestionImage(models.Model):
    """
    Stores images for image choice questions.

    WARNING: Images are NOT encrypted and should only be used for
    non-medical, non-patient-identifying content.
    """

    question = models.ForeignKey(
        SurveyQuestion, on_delete=models.CASCADE, related_name="images"
    )
    image = models.ImageField(upload_to=question_image_upload_path)
    label = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional label/alt text for the image",
    )
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return f"Image {self.order} for question {self.question_id}"

    @property
    def url(self):
        """Return the URL for the image."""
        if self.image:
            return self.image.url
        return None


class SurveyQuestionCondition(models.Model):
    class Operator(models.TextChoices):
        EQUALS = "eq", "Equals"
        NOT_EQUALS = "neq", "Does not equal"
        CONTAINS = "contains", "Contains"
        NOT_CONTAINS = "not_contains", "Does not contain"
        GREATER_THAN = "gt", "Greater than"
        GREATER_EQUAL = "gte", "Greater or equal"
        LESS_THAN = "lt", "Less than"
        LESS_EQUAL = "lte", "Less or equal"
        EXISTS = "exists", "Answer provided"
        NOT_EXISTS = "not_exists", "Answer missing"

    class Action(models.TextChoices):
        SHOW = "show", "Show when condition met (hidden by default)"
        JUMP_TO = "jump_to", "Skip ahead to question"
        HIDE = "hide", "Hide when condition met"
        END_SURVEY = "end_survey", "End survey"

    question = models.ForeignKey(
        SurveyQuestion, on_delete=models.CASCADE, related_name="conditions"
    )
    operator = models.CharField(
        max_length=16, choices=Operator.choices, default=Operator.EQUALS
    )
    value = models.CharField(
        max_length=255,
        blank=True,
        help_text="Value to compare against the response when required by the operator.",
    )
    target_question = models.ForeignKey(
        "SurveyQuestion",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="incoming_conditions",
    )
    target_group = models.ForeignKey(
        "QuestionGroup",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="incoming_conditions",
        help_text=(
            "Section target for jump_to. Resolved to the first question in the "
            "section at config-build time. Only used when action is jump_to."
        ),
    )
    action = models.CharField(
        max_length=32, choices=Action.choices, default=Action.JUMP_TO
    )
    order = models.PositiveIntegerField(default=0)
    description = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["question", "order", "id"]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(target_question__isnull=False)
                    | Q(target_group__isnull=False)
                    | Q(
                        action="end_survey",
                        target_question__isnull=True,
                        target_group__isnull=True,
                    )
                ),
                name="surveyquestioncondition_single_target",
            )
        ]

    def clean(self):  # pragma: no cover - validated via tests
        super().clean()

        # END_SURVEY doesn't require a target
        if self.action == self.Action.END_SURVEY:
            return

        # A target is required: either a question or a group (section).
        if not self.target_question and not self.target_group:
            raise ValidationError(
                {
                    "target_question": "Target question or section is required (unless action is END_SURVEY).",
                }
            )

        # SHOW/HIDE only target questions, not sections.
        if self.action in {self.Action.SHOW, self.Action.HIDE} and self.target_group:
            action_label = (
                self.Action(self.action).label
                if self.action in self.Action.values
                else self.action
            )
            raise ValidationError(
                {
                    "target_group": f"{action_label} conditions can only target questions, not sections.",
                }
            )

        # target_group is only valid for jump_to.
        if self.target_group and self.action != self.Action.JUMP_TO:
            raise ValidationError(
                {
                    "target_group": "Section targets are only valid for jump_to conditions.",
                }
            )

        # Validate target_question (when set directly, not via section resolution).
        if self.target_question:
            if self.target_question.survey_id != self.question.survey_id:
                raise ValidationError(
                    {
                        "target_question": "Target question must belong to the same survey as the triggering question.",
                    }
                )

            # SHOW/HIDE must match the target's hidden_by_default toggle.
            if (
                self.action == self.Action.SHOW
                and not self.target_question.hidden_by_default
            ):
                raise ValidationError(
                    {
                        "action": "SHOW conditions can only target questions that are hidden by default. "
                        "Mark the target question as 'hidden by default' first.",
                    }
                )
            if (
                self.action == self.Action.HIDE
                and self.target_question.hidden_by_default
            ):
                raise ValidationError(
                    {
                        "action": "HIDE conditions can only target questions that are shown by default. "
                        "The target question is already hidden by default.",
                    }
                )

        # Validate target_group.
        if self.target_group:
            # Must belong to the same survey.
            if self.target_group not in list(
                self.question.survey.question_groups.all()
            ):
                raise ValidationError(
                    {
                        "target_group": "Target section must belong to the same survey as the triggering question.",
                    }
                )
            # Must not be the source question's group (no-op jump).
            if self.target_group_id == self.question.group_id:
                raise ValidationError(
                    {
                        "target_group": "Cannot jump to the section the triggering question belongs to.",
                    }
                )
            # Must be non-empty.
            if not SurveyQuestion.objects.filter(
                survey=self.question.survey, group=self.target_group
            ).exists():
                raise ValidationError(
                    {
                        "target_group": "Cannot jump to an empty section.",
                    }
                )

        # JUMP_TO must be forward-only (target must come after source in
        # the resolved question order).
        if self.action == self.Action.JUMP_TO:
            from .branching import resolved_question_order

            order = resolved_question_order(self.question.survey)
            try:
                source_idx = order.index(self.question_id)
                # Resolve the target question ID (direct or via section).
                target_q_id = self.target_question_id
                if target_q_id is None and self.target_group_id is not None:
                    target_q = (
                        SurveyQuestion.objects.filter(
                            survey=self.question.survey, group=self.target_group
                        )
                        .order_by("order", "id")
                        .first()
                    )
                    if target_q:
                        target_q_id = target_q.id
                if target_q_id is not None:
                    target_idx = order.index(target_q_id)
                else:
                    target_idx = -1
            except ValueError:
                # Question not yet saved or not in the survey — skip the check
                pass
            else:
                if target_idx <= source_idx:
                    raise ValidationError(
                        {
                            "target_question": "Jump target must come after the triggering question in the survey order. "
                            "Backward jumps are not supported.",
                        }
                    )

        operators_requiring_value = {
            self.Operator.EQUALS,
            self.Operator.NOT_EQUALS,
            self.Operator.CONTAINS,
            self.Operator.NOT_CONTAINS,
            self.Operator.GREATER_THAN,
            self.Operator.GREATER_EQUAL,
            self.Operator.LESS_THAN,
            self.Operator.LESS_EQUAL,
        }
        if self.operator in operators_requiring_value and not self.value:
            raise ValidationError(
                {"value": "This operator requires a comparison value."}
            )


class SurveyMembership(models.Model):
    class Role(models.TextChoices):
        CREATOR = "creator", "Creator"
        EDITOR = "editor", "Editor"
        # One notch below EDITOR: can generate token batches / QR codes and
        # see completion counts, but never edit the survey or read results.
        # Survey-type-agnostic (appraisal is one consumer — see
        # docs/appraisal-implementation-plan.md §3.1).
        DISTRIBUTOR = "distributor", "Distributor"
        VIEWER = "viewer", "Viewer"

    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="memberships"
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="survey_memberships"
    )
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.VIEWER)
    can_change_survey_style = models.BooleanField(
        default=False,
        help_text="Allow this member to edit the survey's visual style (colours, fonts, branding). "
        "Only effective on paid tiers; free-tier users are always denied.",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("survey", "user")


class SurveyResponse(models.Model):
    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="responses"
    )
    # Sensitive demographics encrypted per-survey (legacy - kept for backwards compatibility)
    enc_demographics = models.BinaryField(null=True, blank=True)
    # Non-sensitive answers stored normally (when survey is not encrypted)
    answers = models.JSONField(default=dict)
    # Encrypted answers (when survey has patient data or user chooses encryption)
    enc_answers = models.BinaryField(
        null=True,
        blank=True,
        help_text="Encrypted survey answers (AES-256-GCM) for patient data surveys",
    )
    submitted_at = models.DateTimeField(auto_now_add=True)
    submitted_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="survey_responses",
    )
    # Optional link to an invite token to enforce one-response-per-token
    # Using OneToOne ensures the token can be consumed exactly once.
    access_token = models.OneToOneField(
        "SurveyAccessToken",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="response",
    )

    # Receipt token for data subject rights requests — a short, participant-
    # friendly code shown once on the thank-you page (issue #376). Populated
    # for pseudonymous responses (token/authenticated visibility) always, and
    # for anonymous responses (public/unlisted) when the survey's
    # allow_response_redaction toggle is on at publication. The code contains
    # no personal information; a participant who discards it leaves their
    # response effectively anonymous.
    receipt_token = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        unique=True,
        db_index=True,
        help_text=(
            "Receipt token for data subject requests — short code shown "
            "once after submission"
        ),
    )

    # Data subject request freeze fields
    class FreezeSource(models.TextChoices):
        CONTROLLER = "controller", "Controller-initiated"
        PLATFORM = "platform", "Platform-initiated (DSR escalation)"

    is_frozen = models.BooleanField(
        default=False,
        help_text="Response is frozen pending data subject request resolution",
    )
    frozen_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this response was frozen",
    )
    frozen_reason = models.TextField(
        blank=True,
        help_text="Reason for freezing (e.g., 'Data subject request pending')",
    )
    frozen_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="frozen_responses",
        help_text="User who froze this response",
    )
    freeze_source = models.CharField(
        max_length=20,
        choices=FreezeSource.choices,
        blank=True,
        help_text="Whether freeze was controller or platform initiated",
    )

    def _to_bytes(self, data) -> bytes:
        """Convert memoryview or bytes to bytes."""
        if isinstance(data, memoryview):
            return data.tobytes()
        if isinstance(data, bytes):
            return data
        return bytes(data)

    def store_demographics(self, survey_key: bytes, demographics: dict):
        self.enc_demographics = encrypt_sensitive(survey_key, demographics)

    def load_demographics(self, survey_key: bytes) -> dict:
        if not self.enc_demographics:
            return {}
        return decrypt_sensitive(survey_key, self._to_bytes(self.enc_demographics))

    def store_answers(self, survey_key: bytes, answers: dict):
        """
        Encrypt and store survey answers with a symmetric key (legacy path).

        Args:
            survey_key: Survey's KEK (32-byte key)
            answers: Dictionary of question_id -> answer

        This encrypts the entire answers dictionary, providing complete
        protection for surveys collecting patient data.

        Prefer store_submission() for surveys with a submission keypair:
        that path encrypts with the survey's public key and requires no
        secret key material on the server.
        """
        self.enc_answers = encrypt_sensitive(survey_key, answers)
        # Clear plaintext answers when encrypting
        self.answers = {}

    def store_submission(
        self, public_key: bytes, answers: dict, demographics: dict | None = None
    ):
        """
        Encrypt and store a response using the survey's public key.

        Args:
            public_key: Survey's raw X25519 public key
                (Survey.submission_public_key)
            answers: Dictionary of question_id -> answer
            demographics: Optional patient demographics

        Uses hybrid encryption (random per-response DEK wrapped to the
        survey's public key), so the server can encrypt without any secret
        key material. Decryption requires the survey's private key, which is
        only available after the owner unlocks the survey.
        """
        payload = {"answers": answers}
        if demographics:
            payload["demographics"] = demographics
        self.enc_answers = encrypt_for_submission(public_key, payload)
        # Clear plaintext fields
        self.answers = {}
        self.enc_demographics = None

    def load_answers(self, survey_key: bytes) -> dict:
        """
        Decrypt and return survey answers.

        Args:
            survey_key: Survey's KEK (legacy symmetric surveys) or the
                survey's private key (submission-keypair surveys), depending
                on the blob format.

        Returns:
            Dictionary of question_id -> answer

        If answers are not encrypted, returns the plaintext answers field.
        """
        if self.enc_answers:
            if is_submission_blob(self.enc_answers):
                payload = decrypt_submission(
                    survey_key, self._to_bytes(self.enc_answers)
                )
                return payload.get("answers", payload)
            return decrypt_sensitive(survey_key, self._to_bytes(self.enc_answers))
        return self.answers

    def store_complete_response(
        self, survey_key: bytes, answers: dict, demographics: dict | None = None
    ):
        """
        Store a complete encrypted response (answers + demographics).

        Args:
            survey_key: Survey's KEK (32-byte key)
            answers: Dictionary of question_id -> answer
            demographics: Optional patient demographics

        This is the preferred method for patient data surveys - encrypts
        everything in one consistent format.
        """
        # Combine into single encrypted blob
        full_response = {"answers": answers}
        if demographics:
            full_response["demographics"] = demographics

        self.enc_answers = encrypt_sensitive(survey_key, full_response)
        # Clear plaintext fields
        self.answers = {}
        self.enc_demographics = None

    def load_complete_response(self, survey_key: bytes) -> dict:
        """
        Load a complete decrypted response.

        Args:
            survey_key: Survey's KEK (legacy symmetric surveys) or the
                survey's private key (submission-keypair surveys), depending
                on the blob format.

        Returns:
            Dictionary with 'answers' and optionally 'demographics' keys

        Falls back to legacy format if enc_answers not present.
        """
        if self.enc_answers:
            if is_submission_blob(self.enc_answers):
                return decrypt_submission(survey_key, self._to_bytes(self.enc_answers))
            return decrypt_sensitive(survey_key, self._to_bytes(self.enc_answers))

        # Legacy format: separate fields
        result = {"answers": self.answers}
        if self.enc_demographics:
            result["demographics"] = self.load_demographics(survey_key)
        return result

    @property
    def is_encrypted(self) -> bool:
        """Check if this response has encrypted data."""
        return bool(self.enc_answers or self.enc_demographics)

    @property
    def is_pseudonymous(self) -> bool:
        """
        Check if this response is pseudonymous (can be linked to an individual).

        Returns True if:
        - Response has a submitted_by (authenticated user)
        - Response has an access_token (invited respondent)
        - Survey visibility is 'authenticated' or 'token'

        Returns False for anonymous responses (public/unlisted visibility
        with no authentication).
        """
        if self.submitted_by_id or self.access_token_id:
            return True
        return self.survey.visibility in [
            Survey.Visibility.AUTHENTICATED,
            Survey.Visibility.TOKEN,
        ]

    @staticmethod
    def _new_receipt_token() -> str:
        """Short participant-friendly redaction code (issue #376).

        8 characters from the Crockford base32 alphabet (no I/L/O/U) —
        long enough to resist guessing, short enough to read aloud or
        copy by hand, like a 2FA code. Generated uppercase; lookups by
        copy-paste are exact.
        """
        alphabet = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
        return "".join(secrets.choice(alphabet) for _ in range(8))

    def generate_receipt_token(self) -> str | None:
        """
        Generate a receipt token for data subject rights requests.

        Pseudonymous responses (authenticated/token visibility, or any
        response with a submitted_by/access_token) always get a token.
        Anonymous responses (public/unlisted without a credential) get a
        token only when the survey has allow_response_redaction=True —
        the publication-time toggle (issue #376: every participant of a
        redaction-enabled survey is shown the token once on the
        thank-you page).

        Returns:
            The receipt token (short code string) if generated or already
            present, else None.
        """
        if not self.is_pseudonymous:
            # Anonymous response — only issue a token when the creator
            # enabled redaction at publication.
            if not getattr(self.survey, "allow_response_redaction", True):
                return None

        if not self.receipt_token:
            import logging

            logger = logging.getLogger(__name__)
            for _ in range(5):
                candidate = self._new_receipt_token()
                try:
                    with transaction.atomic():
                        self.receipt_token = candidate
                        self.save(update_fields=["receipt_token"])
                    break
                except IntegrityError:
                    # 40-bit space — a collision means a concurrent code
                    # took it; regenerate. The savepoint keeps the outer
                    # transaction usable after the failed save, and the
                    # in-memory candidate is discarded so a later failure
                    # can never leave a token that belongs to another
                    # response.
                    self.receipt_token = None
                    continue
            else:
                logger.warning(
                    "Receipt token generation exhausted retries; "
                    "response left without a token",
                    extra={"survey_id": self.survey_id},
                )

        return self.receipt_token

    def freeze(
        self,
        reason: str,
        frozen_by_user: User,
        source: str = "controller",
    ) -> None:
        """
        Freeze this response pending data subject request resolution.

        Frozen responses:
        - Are excluded from exports
        - Appear greyed out in results
        - Cannot be modified by controller
        - Are preserved for potential ICO investigation

        Args:
            reason: Why the response is being frozen
            frozen_by_user: User performing the freeze
            source: "controller" or "platform" - affects unfreeze permissions
        """
        self.is_frozen = True
        self.frozen_at = timezone.now()
        self.frozen_reason = reason
        self.frozen_by = frozen_by_user
        self.freeze_source = source
        self.save(
            update_fields=[
                "is_frozen",
                "frozen_at",
                "frozen_reason",
                "frozen_by",
                "freeze_source",
            ]
        )

    def can_unfreeze(self, user: User) -> bool:
        """
        Check if user can unfreeze this response.

        - Controller-initiated freezes: controller/org admin/team admin can unfreeze
        - Platform-initiated freezes: only platform admin can unfreeze

        Args:
            user: User attempting to unfreeze

        Returns:
            True if user has permission to unfreeze
        """
        if not self.is_frozen:
            return False

        # Platform admin can always unfreeze
        if user.is_superuser:
            return True

        # Platform-initiated freezes require platform admin
        if self.freeze_source == self.FreezeSource.PLATFORM:
            return False

        # Controller-initiated: check if user has controller permissions
        survey = self.survey

        # Survey owner
        if survey.owner_id == user.id:
            return True

        # Organization admin
        if survey.organization:
            from .models import OrganizationMembership

            membership = OrganizationMembership.objects.filter(
                organization=survey.organization,
                user=user,
                role=OrganizationMembership.Role.ADMIN,
            ).first()
            if membership:
                return True

        # Team admin
        if survey.team:
            from .models import TeamMembership

            membership = TeamMembership.objects.filter(
                team=survey.team,
                user=user,
                role=TeamMembership.Role.ADMIN,
            ).first()
            if membership:
                return True

        return False

    def unfreeze(self, resolution_note: str = "", unfrozen_by: User = None) -> None:
        """
        Unfreeze this response after data subject request is resolved.

        Args:
            resolution_note: Optional note about how the request was resolved
            unfrozen_by: User performing the unfreeze (for audit trail)
        """
        # Store resolution in frozen_reason before clearing
        if resolution_note:
            self.frozen_reason = (
                f"RESOLVED: {resolution_note} (was: {self.frozen_reason})"
            )

        self.is_frozen = False
        self.frozen_at = None
        self.frozen_by = None
        self.freeze_source = ""
        self.save(
            update_fields=[
                "is_frozen",
                "frozen_at",
                "frozen_reason",
                "frozen_by",
                "freeze_source",
            ]
        )

    @property
    def is_platform_frozen(self) -> bool:
        """Check if this response was frozen by platform admin."""
        return self.is_frozen and self.freeze_source == self.FreezeSource.PLATFORM

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["survey", "submitted_by"],
                name="one_response_per_user_per_survey",
            )
        ]
        indexes = [
            models.Index(fields=["receipt_token"]),
            models.Index(fields=["is_frozen"]),
        ]


class DataSubjectRequest(models.Model):
    """
    Tracks data subject rights requests from survey respondents.

    When a respondent contacts CheckTick to exercise their GDPR rights,
    this model tracks the request through the escalation process:

    1. Request received → notify controller
    2. Controller has 30 days to respond
    3. If no response → freeze the response, escalate
    4. Resolution → unfreeze or delete as appropriate

    For encrypted surveys, we cannot independently verify or action requests.
    The controller must decrypt and action. We can only freeze access.
    """

    class RequestType(models.TextChoices):
        ACCESS = "access", "Right of Access (Art. 15)"
        ERASURE = "erasure", "Right to Erasure (Art. 17)"
        RECTIFICATION = "rectification", "Right to Rectification (Art. 16)"
        OBJECTION = "objection", "Right to Object (Art. 21)"
        PORTABILITY = "portability", "Right to Data Portability (Art. 20)"
        RESTRICTION = "restriction", "Right to Restriction (Art. 18)"

    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        REFERRED = "referred", "Referred to Controller"
        CONTROLLER_RESPONDED = "responded", "Controller Responded"
        ESCALATED = "escalated", "Escalated (Controller Non-Responsive)"
        FROZEN = "frozen", "Response Frozen"
        RESOLVED = "resolved", "Resolved"
        REJECTED = "rejected", "Rejected (Invalid Request)"

    # Link to specific response (if identifiable)
    response = models.ForeignKey(
        SurveyResponse,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="data_subject_requests",
        help_text="Specific response if identified via receipt token",
    )

    # Link to survey (always required)
    survey = models.ForeignKey(
        Survey,
        on_delete=models.CASCADE,
        related_name="data_subject_requests",
    )

    # Request details
    request_type = models.CharField(
        max_length=20,
        choices=RequestType.choices,
    )
    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.RECEIVED,
    )

    # Respondent contact info
    respondent_email = models.EmailField(
        help_text="Email address of the person making the request",
    )
    receipt_token = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text="Receipt token provided by respondent (if available)",
    )

    # Request content
    request_details = models.TextField(
        help_text="Details of the request as provided by the respondent",
    )

    # Controller notification tracking
    controller_notified_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the controller was first notified",
    )
    controller_deadline = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Deadline for controller response (30 days from notification)",
    )
    controller_reminder_sent_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a reminder was sent to the controller",
    )

    # Controller response
    controller_response = models.TextField(
        blank=True,
        help_text="Controller's response to the request",
    )
    controller_responded_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the controller responded",
    )

    # Resolution
    resolution_notes = models.TextField(
        blank=True,
        help_text="Notes on how the request was resolved",
    )
    resolved_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the request was resolved",
    )
    resolved_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_dsr_requests",
        help_text="Admin who resolved the request",
    )

    # Escalation tracking
    escalated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the request was escalated due to controller non-response",
    )
    ico_reported = models.BooleanField(
        default=False,
        help_text="Whether this case was reported to the ICO",
    )
    ico_reported_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When reported to ICO",
    )

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Audit trail
    created_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="created_dsr_requests",
        help_text="Admin who created this request record",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["controller_deadline"]),
            models.Index(fields=["receipt_token"]),
        ]
        verbose_name = "Data Subject Request"
        verbose_name_plural = "Data Subject Requests"

    def __str__(self) -> str:
        return f"DSR-{self.id}: {self.get_request_type_display()} ({self.get_status_display()})"

    def notify_controller(self) -> None:
        """
        Notify the survey controller about this data subject request.

        Sets the notification timestamp and calculates the 30-day deadline.
        """
        from datetime import timedelta

        self.controller_notified_at = timezone.now()
        self.controller_deadline = self.controller_notified_at + timedelta(days=30)
        self.status = self.Status.REFERRED
        self.save(
            update_fields=[
                "controller_notified_at",
                "controller_deadline",
                "status",
                "updated_at",
            ]
        )

        # TODO: Send email notification to controller
        # self._send_controller_notification_email()

    def record_controller_response(self, response_text: str) -> None:
        """Record the controller's response to this request."""
        self.controller_response = response_text
        self.controller_responded_at = timezone.now()
        self.status = self.Status.CONTROLLER_RESPONDED
        self.save(
            update_fields=[
                "controller_response",
                "controller_responded_at",
                "status",
                "updated_at",
            ]
        )

    def escalate(self, freeze_response: bool = True) -> None:
        """
        Escalate the request due to controller non-response.

        Args:
            freeze_response: Whether to freeze the associated response
        """
        self.escalated_at = timezone.now()
        self.status = self.Status.ESCALATED
        self.save(update_fields=["escalated_at", "status", "updated_at"])

        if freeze_response and self.response:
            self.response.freeze(
                reason=f"Data subject request escalated (DSR-{self.id})",
                frozen_by_user=self.created_by,
                source="platform",  # Platform-initiated freeze
            )
            self.status = self.Status.FROZEN
            self.save(update_fields=["status", "updated_at"])

            # Log the freeze action
            ResponseFreezeLog.objects.create(
                response=self.response,
                action=ResponseFreezeLog.Action.FREEZE,
                source=SurveyResponse.FreezeSource.PLATFORM,
                reason=f"DSR escalation - controller non-responsive (DSR-{self.id})",
                performed_by=self.created_by,
                data_subject_request=self,
            )

    def resolve(self, resolution_notes: str, resolved_by: User) -> None:
        """
        Mark the request as resolved.

        Args:
            resolution_notes: How the request was resolved
            resolved_by: Admin resolving the request
        """
        self.resolution_notes = resolution_notes
        self.resolved_at = timezone.now()
        self.resolved_by = resolved_by
        self.status = self.Status.RESOLVED
        self.save(
            update_fields=[
                "resolution_notes",
                "resolved_at",
                "resolved_by",
                "status",
                "updated_at",
            ]
        )

        # Unfreeze response if it was frozen
        if self.response and self.response.is_frozen:
            self.response.unfreeze(resolution_note=resolution_notes)

    @property
    def is_overdue(self) -> bool:
        """Check if controller deadline has passed."""
        if not self.controller_deadline:
            return False
        return timezone.now() > self.controller_deadline

    @property
    def days_until_deadline(self) -> int | None:
        """Days remaining until controller deadline."""
        if not self.controller_deadline:
            return None
        delta = self.controller_deadline - timezone.now()
        return delta.days

    @classmethod
    def find_by_receipt_token(cls, receipt_token: str) -> "DataSubjectRequest | None":
        """Find a data subject request by receipt token."""
        return cls.objects.filter(receipt_token=receipt_token).first()


class ResponseFreezeLog(models.Model):
    """
    Audit log for response freeze/unfreeze actions.

    Every freeze and unfreeze action is logged here for compliance
    and audit purposes.
    """

    class Action(models.TextChoices):
        FREEZE = "freeze", "Frozen"
        UNFREEZE = "unfreeze", "Unfrozen"

    response = models.ForeignKey(
        SurveyResponse,
        on_delete=models.CASCADE,
        related_name="freeze_logs",
    )
    action = models.CharField(
        max_length=20,
        choices=Action.choices,
    )
    source = models.CharField(
        max_length=20,
        choices=SurveyResponse.FreezeSource.choices,
        help_text="Whether freeze was controller or platform initiated",
    )
    reason = models.TextField(
        help_text="Reason for the freeze/unfreeze action",
    )
    performed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="freeze_actions",
    )
    data_subject_request = models.ForeignKey(
        DataSubjectRequest,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="freeze_logs",
        help_text="Linked DSR if this freeze was due to a data subject request",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "Response Freeze Log"
        verbose_name_plural = "Response Freeze Logs"

    def __str__(self) -> str:
        return f"{self.get_action_display()} response {self.response_id} by {self.performed_by}"


class SurveyAccessToken(models.Model):
    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="access_tokens"
    )
    token = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="created_access_tokens"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    used_at = models.DateTimeField(null=True, blank=True)
    used_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="used_access_tokens",
    )
    note = models.CharField(max_length=255, blank=True)
    for_authenticated = models.BooleanField(
        default=False,
        help_text="True if this token is for authenticated user invitation (not anonymous token)",
    )
    # [Respondent categories] Category values carried by this token batch
    # (dimension -> value), e.g. {"rater_role": "peer"} for a peer-rater
    # batch. Blank = no token-borne values; the dimension falls back to
    # its next resolution source (self_select > system > profile). See
    # docs/respondent-categories-implementation-plan.md.
    category_values = models.JSONField(
        default=dict,
        blank=True,
        help_text=(
            "Category values carried by this token batch (dimension -> value). "
            "Blank = no token-borne values; the dimension falls back to its "
            "next resolution source."
        ),
    )

    class Meta:
        indexes = [
            models.Index(fields=["survey", "expires_at"]),
        ]

    def is_valid(self) -> bool:  # pragma: no cover
        if self.used_at:
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return True


class SurveyProgress(models.Model):
    """
    Tracks partial survey progress for logged-in users and anonymous sessions.
    Allows users to resume incomplete surveys.
    """

    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="progress_records"
    )

    # For authenticated users
    user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="survey_progress",
    )

    # For anonymous users (token/unlisted/public)
    session_key = models.CharField(max_length=40, null=True, blank=True, db_index=True)

    # Optional link to access token for token-based surveys
    access_token = models.ForeignKey(
        SurveyAccessToken,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="progress",
    )

    # Progress data
    partial_answers = models.JSONField(default=dict)
    current_question_id = models.IntegerField(null=True, blank=True)
    total_questions = models.IntegerField(default=0)
    answered_count = models.IntegerField(default=0)

    # Timestamps
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_question_answered_at = models.DateTimeField(null=True, blank=True)

    # Auto-cleanup: delete old progress after 30 days
    expires_at = models.DateTimeField()

    # [Planned] Resume token for public surveys only. Authenticated and token
    # surveys resume via the user FK / access_token FK and do not need this
    # field populated. Null for non-public surveys.
    resume_token = models.UUIDField(
        default=uuid.uuid4,
        unique=True,
        editable=False,
        null=True,
        blank=True,
        db_index=True,
        help_text="Bearer token for resuming a public survey (opt-in only)",
    )

    # [Planned] Explicit lifecycle. Today "in progress" is inferred from the
    # row existing; this makes it queryable and lets the retention job
    # distinguish abandoned from active.
    class Status(models.TextChoices):
        IN_PROGRESS = "in_progress", "In progress"
        COMPLETED = "completed", "Completed"
        ABANDONED = "abandoned", "Abandoned"

    status = models.CharField(
        max_length=20,
        choices=Status.choices,
        default=Status.IN_PROGRESS,
        help_text="Lifecycle state of this progress record",
    )

    # [Planned] Resume position inside a repeat instance.
    # current_question_id (above) identifies the question; this identifies
    # *which* instance of a repeating section.
    current_repeat_index = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Index of the repeat instance the participant was on",
    )

    # [Planned] Section menu selection. Only populated for surveys with
    # layout = \"section_menu\" (see docs/survey-layouts.md). Empty list for
    # linear surveys.
    selected_group_ids = models.JSONField(
        default=list,
        blank=True,
        help_text="Section IDs the participant selected in a section_menu survey",
    )

    # [Planned] RCT arm assignment (see docs/survey-layouts-technical.md
    # §Randomised (RCT) layout). Only populated for surveys with
    # layout = "rct". Null for other layouts. The seed is set on first
    # access (system-generated unless RandomisedMenu.seed is set); the
    # assigned_arm FK is the audit record of which arm the participant
    # was randomised to. selected_group_ids is resolved from the arm's
    # group set at first access and preserved on resume — see
    # _assign_arm_for_progress in views.py. Designed to be reusable as
    # the precedent for a future Delphi "delphi_round" FK: arms and
    # rounds are orthogonal dimensions.
    randomisation_seed = models.BigIntegerField(
        null=True,
        blank=True,
        help_text=("Stable seed used for RCT arm allocation (set on first access)"),
    )
    assigned_arm = models.ForeignKey(
        "RandomisedArm",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="progress_records",
        help_text=(
            "The RCT arm this participant was assigned to at first access. "
            "Null for non-RCT surveys."
        ),
    )

    # [Planned] Timestamp when the survey was submitted (status=COMPLETED).
    completed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the participant submitted the survey (status=COMPLETED)",
    )

    # [Planned] Matrix layout: sections the participant has marked complete
    # (see docs/survey-layouts-technical.md §Matrix (free navigation) layout).
    # Only populated for surveys with layout = "matrix". Empty list for other
    # layouts. A section is added to this list by the ``complete_section``
    # action (which validates the section's required questions first) and
    # removed when the participant edits a completed section (save_draft on a
    # completed section un-marks it so the landing page shows "in progress"
    # again). Final ``submit_survey`` re-validates all required questions
    # regardless of this list — it is a soft UX indicator, not a hard gate.
    # Designed to be reusable as the precedent for a future Delphi
    # ``delphi_completed_rounds`` field: within-round completion tracking is
    # the same shape.
    completed_group_ids = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Section IDs the participant has marked complete in a matrix "
            "survey (soft indicator; final submit re-validates)."
        ),
    )

    # Delphi layout: the round the participant is currently on (FK to
    # DelphiRound). Only populated for surveys with layout = "delphi". Null
    # for other layouts. The precedent is ``assigned_arm`` (RCT) — same
    # shape, separate field. Arms and rounds are orthogonal dimensions.
    # Set at first access by ``assign_round_for_progress`` in delphi.py and
    # advanced when the current round closes and the next opens.
    delphi_round = models.ForeignKey(
        "DelphiRound",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="progress_rows",
        help_text=(
            "The Delphi round this participant is currently on. Null for "
            "non-Delphi surveys."
        ),
    )
    # Delphi layout: rounds the participant has completed (list of round
    # IDs). The precedent is ``completed_group_ids`` (Matrix) — same shape
    # (list of IDs, soft indicator). Used to gate round advancement: a
    # participant must complete the current round before advancing to the
    # next.
    delphi_completed_rounds = models.JSONField(
        default=list,
        blank=True,
        help_text=(
            "Round IDs the participant has completed in a Delphi survey "
            "(soft indicator; round advancement gates on this)."
        ),
    )

    # Diary layout: the participant's enrolment anchor (first access
    # time). Only populated for surveys with layout = "diary". Null for
    # other layouts. Used to compute window start/end times when
    # anchor = "enrolment" (the default). The precedent is
    # ``created_at`` (used by Staged/Delphi as the enrolment anchor) —
    # diary uses a dedicated field so the enrolment time is stable even
    # if ``created_at`` is repurposed for other bookkeeping.
    diary_enrolled_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the participant first accessed a diary survey. Used as "
            "the anchor for window calculations when DiaryMenu.anchor = "
            "'enrolment'. Null for non-diary surveys."
        ),
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["survey", "user"],
                condition=Q(user__isnull=False),
                name="one_progress_per_user_per_survey",
            ),
            models.UniqueConstraint(
                fields=["survey", "session_key"],
                condition=Q(session_key__isnull=False),
                name="one_progress_per_session_per_survey",
            ),
        ]
        indexes = [
            models.Index(fields=["survey", "user"]),
            models.Index(fields=["survey", "session_key"]),
            models.Index(fields=["expires_at"]),
        ]

    def calculate_progress_percentage(self) -> int:
        """Calculate progress as percentage (0-100)"""
        if self.total_questions == 0:
            return 0
        return int((self.answered_count / self.total_questions) * 100)

    def update_progress(self, answers: dict, current_q_id: int | None = None):
        """Update progress with new answers"""
        self.partial_answers.update(answers)
        self.answered_count = len([v for v in self.partial_answers.values() if v])
        if current_q_id:
            self.current_question_id = current_q_id
        self.last_question_answered_at = timezone.now()
        self.save()

    def mark_completed(self) -> None:
        """Mark this progress record as completed (survey submitted).

        Replaces the previous behaviour of deleting the row on submit. The
        row is kept with status=COMPLETED and completed_at set for audit, then
        swept by the retention job. The resume token (if any) is invalidated
        by clearing it — the token's job is done once the response exists.
        """
        self.status = self.Status.COMPLETED
        self.completed_at = timezone.now()
        self.resume_token = None
        self.save(update_fields=["status", "completed_at", "resume_token"])

    def mark_abandoned(self) -> None:
        """Mark this progress record as abandoned (retention sweep)."""
        self.status = self.Status.ABANDONED
        self.save(update_fields=["status"])

    def is_expired(self) -> bool:
        """Check if this progress record has passed its expiry."""
        return timezone.now() > self.expires_at

    @classmethod
    def find_by_resume_token(cls, resume_token: uuid.UUID) -> "SurveyProgress | None":
        """Find an active, non-expired progress record by resume token.

        Returns None if the token does not match an in-progress, non-expired
        row. Callers must not reveal whether the token existed — return a
        neutral error page for both invalid and expired tokens.
        """
        try:
            progress = cls.objects.select_related("survey").get(
                resume_token=resume_token,
                status=cls.Status.IN_PROGRESS,
            )
        except cls.DoesNotExist:
            return None
        if progress.is_expired():
            return None
        return progress


class SectionMenu(models.Model):
    """Configuration for a survey with ``layout = section_menu``.

    A SectionMenu is a OneToOne related to ``Survey`` and holds the
    picker-level settings (prompt text, min/max selected, order mode,
    convenience toggles). Per-section settings (mandatory vs pickable,
    estimated time) live on ``SectionMenuItem`` rows.

    See docs/survey-layouts.md §Data model. A ``linear`` survey has no
    ``SectionMenu`` row and renders exactly as it does today.
    """

    survey = models.OneToOneField(
        Survey,
        related_name="section_menu",
        on_delete=models.CASCADE,
    )
    prompt_text = models.CharField(
        max_length=255,
        default="Which sections would you like to complete?",
        help_text="Prompt shown to the participant on the picker page.",
    )
    min_selected = models.PositiveIntegerField(
        default=1,
        help_text=(
            "Minimum number of pickable sections the participant must select. "
            "May be 0 only if at least one section is mandatory."
        ),
    )
    max_selected = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Maximum number of pickable sections (blank = no cap).",
    )

    class OrderMode(models.TextChoices):
        AUTHORED = "authored", "As authored"
        PARTICIPANT = "participant", "In pick order"

    order_mode = models.CharField(
        max_length=20,
        choices=OrderMode.choices,
        default=OrderMode.AUTHORED,
        help_text=(
            "How chosen sections are ordered after selection. 'authored' "
            "uses the Organise page order; 'participant' uses the order the "
            "participant ticked the boxes."
        ),
    )
    show_select_all = models.BooleanField(
        default=False,
        help_text='Show a "Select all" button on the picker page.',
    )
    show_estimated_time = models.BooleanField(
        default=False,
        help_text="Show per-section estimated time on the picker page.",
    )
    intro_content = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Optional landing/intro content block rendered above the picker "
            "page. Stored as a dict with keys: heading, subtitle, "
            "body_md (Markdown), links (list of {label, url})."
        ),
    )

    def __str__(self) -> str:
        return f"SectionMenu for {self.survey.name}"


class SectionMenuItem(models.Model):
    """Per-section configuration for a ``SectionMenu``.

    One row per ``QuestionGroup`` in the survey. ``is_pickable=False``
    marks a section as mandatory (always included, cannot be deselected
    by the participant). ``order`` follows the Organise page order.
    """

    menu = models.ForeignKey(
        SectionMenu, related_name="items", on_delete=models.CASCADE
    )
    group = models.ForeignKey(QuestionGroup, on_delete=models.CASCADE)
    is_pickable = models.BooleanField(
        default=True,
        help_text="False = mandatory (always included, cannot be deselected).",
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text="Display order on the picker (matches Organise page order).",
    )
    estimated_minutes = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="Optional estimated completion time (shown when show_estimated_time is on).",
    )

    class Meta:
        unique_together = ("menu", "group")
        ordering = ["order", "id"]

    def __str__(self) -> str:
        tag = "pickable" if self.is_pickable else "mandatory"
        return f"{self.group.name} ({tag})"


class RandomisedMenu(models.Model):
    """Configuration for a survey with ``layout = rct``.

    A RandomisedMenu is a OneToOne related to ``Survey`` and holds the
    allocation strategy (balanced blocked vs simple weighted) plus an
    optional fixed seed for reproducible dry-runs. Per-arm settings
    (name, allocation ratio, group subset) live on ``RandomisedArm``
    rows.

    See docs/survey-layouts-technical.md §Randomised (RCT) layout. A
    ``linear`` or ``section_menu`` survey has no ``RandomisedMenu`` row.
    """

    survey = models.OneToOneField(
        Survey,
        related_name="randomised_menu",
        on_delete=models.CASCADE,
    )

    class AllocationStrategy(models.TextChoices):
        BALANCED = "balanced", "Balanced (blocked)"
        SIMPLE = "simple", "Simple (weighted)"

    allocation_strategy = models.CharField(
        max_length=20,
        choices=AllocationStrategy.choices,
        default=AllocationStrategy.BALANCED,
        help_text=(
            "How participants are assigned to arms. 'balanced' uses "
            "permuted blocks of size sum(ratios) so arm counts stay "
            "close to the ratios; 'simple' is an independent weighted "
            "draw per participant."
        ),
    )
    seed = models.BigIntegerField(
        null=True,
        blank=True,
        help_text=(
            "Optional fixed seed for deterministic allocation across "
            "runs (useful for dry-runs). Blank = system-generated per "
            "participant. Leave blank for real trials to avoid "
            "predictability."
        ),
    )

    def __str__(self) -> str:
        return f"RandomisedMenu for {self.survey.name}"


class RandomisedArm(models.Model):
    """A single arm of an RCT survey.

    Each arm has a name, an integer ``allocation_ratio`` (e.g. 1 for a
    1:1 trial, 2 for a 2:1 arm), an ``order`` for display, and an M2M
    to the ``QuestionGroup``s the arm sees. A group may belong to
    multiple arms (e.g. a demographics section shared by all arms).
    """

    menu = models.ForeignKey(
        RandomisedMenu,
        related_name="arms",
        on_delete=models.CASCADE,
    )
    name = models.CharField(
        max_length=100,
        help_text="Arm name (e.g. 'Intervention', 'Control').",
    )
    allocation_ratio = models.PositiveIntegerField(
        default=1,
        help_text=(
            "Integer ratio for balanced allocation. 1:1 uses ratio 1 on "
            "each arm; 2:1 uses ratio 2 on the larger arm."
        ),
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text="Display order on the Organise page and in the arm badges.",
    )
    groups = models.ManyToManyField(
        QuestionGroup,
        related_name="arms",
        blank=True,
        help_text=(
            "Sections this arm sees. A group may appear in multiple arms. "
            "Groups not in any arm are unreachable — warned on the "
            "Organise page."
        ),
    )

    class Meta:
        unique_together = ("menu", "name")
        ordering = ["order", "id"]

    def __str__(self) -> str:
        return f"{self.name} (ratio {self.allocation_ratio})"


class StagedMenu(models.Model):
    """Configuration for a survey with ``layout = staged``.

    A StagedMenu is a OneToOne related to ``Survey`` and holds the anchor
    for phase windows (offsets measured from participant enrolment or from
    survey open). Per-phase settings (name, start/end offsets, group
    membership) live on ``StagedPhase`` rows.

    See docs/survey-layouts-technical.md §Staged (longitudinal) layout.
    A ``linear`` / ``section_menu`` / ``rct`` / ``guided`` survey has no
    ``StagedMenu`` row.
    """

    survey = models.OneToOneField(
        Survey,
        related_name="staged_menu",
        on_delete=models.CASCADE,
    )

    class Anchor(models.TextChoices):
        ENROLMENT = "enrolment", "From participant enrolment"
        SURVEY_OPEN = "survey_open", "From survey open date"

    anchor = models.CharField(
        max_length=20,
        choices=Anchor.choices,
        default=Anchor.ENROLMENT,
        help_text=(
            "Reference point for phase windows. 'enrolment' offsets from "
            "the participant's first access (SurveyProgress.created_at); "
            "'survey_open' offsets from Survey.start_at. Use 'survey_open' "
            "when all participants should move through phases on the same "
            "calendar schedule."
        ),
    )

    def __str__(self) -> str:
        return f"StagedMenu for {self.survey.name}"


class StagedPhase(models.Model):
    """A single phase of a staged (longitudinal) survey.

    Each phase has a name (e.g. 'Baseline', 'Follow-up', '6-month review'),
    an ``order`` for display, and a window defined as integer-day offsets
    from the StagedMenu anchor: ``[anchor + start_offset_days,
    anchor + end_offset_days)``. ``end_offset_days`` is null for an
    open-ended phase. A group may appear in multiple phases (e.g. a
    demographics section open in every phase).
    """

    menu = models.ForeignKey(
        StagedMenu,
        related_name="phases",
        on_delete=models.CASCADE,
    )
    name = models.CharField(
        max_length=100,
        help_text="Phase name (e.g. 'Baseline', 'Follow-up').",
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text="Display order on the Organise page and in the phase badges.",
    )
    start_offset_days = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Days after the anchor when this phase opens. 0 = opens at the anchor time."
        ),
    )
    end_offset_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "Days after the anchor when this phase closes (exclusive). "
            "Blank = open-ended (never closes)."
        ),
    )
    groups = models.ManyToManyField(
        QuestionGroup,
        related_name="phases",
        blank=True,
        help_text=(
            "Sections that unlock during this phase. A group may appear in "
            "multiple phases (e.g. a demographics section open in every "
            "phase). Groups not in any phase are unreachable — warned on "
            "the Organise page."
        ),
    )

    class Meta:
        unique_together = ("menu", "name")
        ordering = ["order", "id"]

    def __str__(self) -> str:
        end = self.end_offset_days if self.end_offset_days is not None else "\u221e"
        return f"{self.name} (days {self.start_offset_days}\u2013{end})"


class MatrixMenu(models.Model):
    """Configuration for a survey with ``layout = matrix``.

    A MatrixMenu is a OneToOne related to ``Survey`` and holds the
    landing-page-level settings (prompt text, order mode, whether completed
    sections can be revisited). Unlike the other layout menus
    (``SectionMenu``, ``RandomisedMenu``, ``StagedMenu``), there is no
    per-section config model — every section in the survey is a card on the
    matrix landing page by default. The participant navigates freely between
    sections and marks each complete when done.

    See docs/survey-layouts-technical.md §Matrix (free navigation) layout.
    A ``linear`` / ``section_menu`` / ``rct`` / ``guided`` / ``staged`` survey
    has no ``MatrixMenu`` row.
    """

    survey = models.OneToOneField(
        Survey,
        related_name="matrix_menu",
        on_delete=models.CASCADE,
    )
    prompt_text = models.CharField(
        max_length=255,
        default="Click a section to begin. You can complete them in any order.",
        help_text="Prompt shown to the participant on the matrix landing page.",
    )

    class OrderMode(models.TextChoices):
        AUTHORED = "authored", "As authored"
        PARTICIPANT = "participant", "In visit order"

    order_mode = models.CharField(
        max_length=20,
        choices=OrderMode.choices,
        default=OrderMode.AUTHORED,
        help_text=(
            "How section cards are ordered on the landing page. 'authored' "
            "uses the Organise page order; 'participant' orders by the order "
            "the participant first visited each section (most-recently-visited "
            "last)."
        ),
    )
    allow_revisit = models.BooleanField(
        default=True,
        help_text=(
            "Allow participants to revisit and edit completed sections before "
            "final submission. Editing a completed section un-marks it as "
            "complete so the landing page shows 'in progress' again."
        ),
    )

    def __str__(self) -> str:
        return f"MatrixMenu for {self.survey.name}"


class DelphiMenu(models.Model):
    """Configuration for a survey with ``layout = delphi``.

    A DelphiMenu is a OneToOne related to ``Survey`` and holds the
    consensus-round-level settings (anchor for round windows, min/max
    rounds, progress visibility, revision toggle). Per-round settings
    (name, window offsets, group membership) live on ``DelphiRound`` rows.

    See docs/survey-layouts-technical.md §Delphi (consensus rounds).
    A ``linear`` / ``section_menu`` / ``rct`` / ``guided`` / ``staged`` /
    ``matrix`` survey has no ``DelphiMenu`` row.
    """

    survey = models.OneToOneField(
        Survey,
        related_name="delphi_menu",
        on_delete=models.CASCADE,
    )

    class Anchor(models.TextChoices):
        ENROLMENT = "enrolment", "From participant enrolment"
        SURVEY_OPEN = "survey_open", "From survey open date"

    anchor = models.CharField(
        max_length=20,
        choices=Anchor.choices,
        default=Anchor.ENROLMENT,
        help_text=(
            "Reference point for round windows. 'enrolment' offsets from "
            "the participant's first access (SurveyProgress.created_at); "
            "'survey_open' offsets from Survey.start_at. Use 'survey_open' "
            "when all participants should move through rounds on the same "
            "calendar schedule."
        ),
    )
    min_rounds = models.PositiveIntegerField(
        default=2,
        help_text="Minimum number of rounds before the survey can complete.",
    )
    max_rounds = models.PositiveIntegerField(
        default=3,
        help_text="Maximum number of rounds. After the last round closes, the survey is complete.",
    )
    show_progress = models.BooleanField(
        default=True,
        help_text="Show participants which round they are in and how many remain.",
    )
    allow_revision = models.BooleanField(
        default=True,
        help_text=(
            "Allow participants to revise their previous-round answers in "
            "the current round. When False, previous-round questions render "
            "blank in subsequent rounds."
        ),
    )

    def __str__(self) -> str:
        return f"DelphiMenu for {self.survey.name}"


class DelphiRound(models.Model):
    """A single round of a Delphi survey.

    Like ``StagedPhase`` (start/end offsets, M2M to groups) but for
    consensus rounds. Each round has a window and a section set. The
    author opens and closes rounds manually (via ``opened_at`` /
    ``closed_at``) or via the window offsets. A group may appear in
    multiple rounds (e.g. a demographics section open in every round).
    """

    menu = models.ForeignKey(
        DelphiMenu,
        related_name="rounds",
        on_delete=models.CASCADE,
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text="Display order. Round 1, Round 2, etc.",
    )
    name = models.CharField(
        max_length=100,
        default="Round 1",
        help_text="Round name (e.g. 'Round 1', 'Initial survey', 'Revision round').",
    )
    start_offset_days = models.PositiveIntegerField(
        default=0,
        help_text=(
            "Days after the anchor when this round opens. 0 = opens at the anchor time."
        ),
    )
    end_offset_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "Days after the anchor when this round closes (exclusive). "
            "Blank = open-ended (never closes automatically)."
        ),
    )
    groups = models.ManyToManyField(
        QuestionGroup,
        related_name="delphi_rounds",
        blank=True,
        help_text=(
            "Sections that are active during this round. A group may appear "
            "in multiple rounds (e.g. a demographics section open in every "
            "round). Groups not in any round are unreachable \u2014 warned "
            "on the Organise page."
        ),
    )
    opened_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the author manually opened this round. Overrides the "
            "window offset. Null = use the window offset."
        ),
    )
    closed_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the author manually closed this round. Once set, the "
            "round is closed regardless of the window offset."
        ),
    )

    class Meta:
        unique_together = ("menu", "order")
        ordering = ["order", "id"]

    def __str__(self) -> str:
        end = self.end_offset_days if self.end_offset_days is not None else "\u221e"
        return f"{self.name} (days {self.start_offset_days}\u2013{end})"


class DelphiRoundFeedback(models.Model):
    """Pre-computed inter-round feedback cache.

    Created when the author clicks "Generate inter-round feedback" after
    closing a round. Stores the aggregated quantitative stats (always
    computed) and, optionally, the sanitised qualitative theme markdown
    (only when the author opts into the LLM thematic analysis path).

    The quantitative stats (``stats_json``) are always populated \u2014 they
    are pure Python and require no LLM. The qualitative fields
    (``theme_markdown``, ``llm_*``) are only populated when the author
    clicks the "Generate LLM theme summary" button; they are blank when
    the author chooses manual thematic analysis only (via the
    "Download comments" button).

    See docs/survey-layouts-technical.md §Delphi \u00a7Inter-round feedback
    generation.
    """

    round = models.ForeignKey(
        DelphiRound,
        related_name="feedback",
        on_delete=models.CASCADE,
    )
    question = models.ForeignKey(
        "SurveyQuestion",
        on_delete=models.CASCADE,
    )
    stats_json = models.JSONField(
        default=dict,
        help_text="Aggregated quantitative stats (median/IQR/distribution/etc.).",
    )
    theme_markdown = models.TextField(
        blank=True,
        help_text=(
            "Sanitised LLM theme summary (qualitative questions, opt-in "
            "only). Blank when the author chose manual analysis only."
        ),
    )
    llm_generated = models.BooleanField(
        default=False,
        help_text=(
            "True if the LLM theme summary was generated for this question. "
            "False if the author chose manual analysis only or the LLM failed."
        ),
    )
    generated_at = models.DateTimeField(auto_now_add=True)
    llm_model = models.CharField(max_length=100, blank=True)
    llm_token_count = models.PositiveIntegerField(default=0)
    llm_success = models.BooleanField(default=False)

    class Meta:
        unique_together = ("round", "question")

    def __str__(self) -> str:
        return f"Feedback for {self.question.text[:50]} in {self.round}"


class DiaryMenu(models.Model):
    """Configuration for a survey with ``layout = diary``.

    A DiaryMenu is a OneToOne related to ``Survey`` and holds the
    schedule type and parameters for a diary / EMA (ecological momentary
    assessment) survey. Per-window state (expected time, actual
    submission time, link to SurveyProgress) lives on ``DiaryEntry``
    rows.

    See docs/diary-ema-implementation-plan.md §3 Data model.
    A non-diary survey has no ``DiaryMenu`` row.
    """

    survey = models.OneToOneField(
        Survey,
        related_name="diary_menu",
        on_delete=models.CASCADE,
    )

    class ScheduleType(models.TextChoices):
        FIXED_INTERVAL = "fixed_interval", "Fixed interval (e.g. every 6 hours)"
        EVENT_TRIGGERED = "event_triggered", "Event-triggered (participant-initiated)"
        BURST = "burst", "Burst (e.g. 7 days on, 7 days off)"

    schedule_type = models.CharField(
        max_length=20,
        choices=ScheduleType.choices,
        default=ScheduleType.FIXED_INTERVAL,
        help_text=(
            "How diary windows are scheduled. 'fixed_interval' opens a "
            "window every `interval_hours` hours (e.g. every 6 hours = "
            "4×/day). 'event_triggered' has no scheduled windows — the "
            "participant initiates entries from the landing page. 'burst' "
            "cycles between on-periods (daily entries) and off-periods "
            "(no entries)."
        ),
    )
    interval_hours = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text=(
            "For fixed_interval: hours between windows (e.g. 6 = 4×/day). "
            "For burst: hours per on-day window (default 24 = one daily "
            "entry). Ignored for event_triggered."
        ),
    )
    burst_on_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="For burst: number of on-days in each cycle (e.g. 7).",
    )
    burst_off_days = models.PositiveIntegerField(
        null=True,
        blank=True,
        help_text="For burst: number of off-days in each cycle (e.g. 7).",
    )

    class Anchor(models.TextChoices):
        ENROLMENT = "enrolment", "From participant enrolment"
        SURVEY_OPEN = "survey_open", "From survey open date"

    anchor = models.CharField(
        max_length=20,
        choices=Anchor.choices,
        default=Anchor.ENROLMENT,
        help_text=(
            "Reference point for window start times. 'enrolment' offsets "
            "from the participant's first access (SurveyProgress."
            "diary_enrolled_at); 'survey_open' offsets from Survey.start_at. "
            "Use 'survey_open' when all participants should be on the same "
            "calendar schedule."
        ),
    )
    compliance_threshold_pct = models.PositiveIntegerField(
        default=80,
        help_text=(
            "Warn on the compliance dashboard if a participant submits "
            "fewer than this percentage of expected entries."
        ),
    )
    grace_minutes = models.PositiveIntegerField(
        default=30,
        help_text=(
            "A window stays submittable for this many minutes after its "
            "scheduled end. Prevents edge-case missed entries when the "
            "participant is a few minutes late."
        ),
    )
    show_progress = models.BooleanField(
        default=True,
        help_text=(
            "Show participants which window they are in and their "
            "compliance summary on the diary landing page."
        ),
    )
    intro_content = models.JSONField(
        null=True,
        blank=True,
        default=None,
        help_text=(
            "Optional landing/intro content block rendered above the diary "
            "landing page. Stored as a dict with keys: heading, subtitle, "
            "body_md (Markdown), links (list of {label, url})."
        ),
    )

    def __str__(self) -> str:
        return f"DiaryMenu for {self.survey.name}"


class DiaryEntry(models.Model):
    """One scheduled window for one participant in a diary survey.

    This is the compliance audit trail: the expected time the window
    opened, the actual time the participant submitted (null if missed),
    and a link to the SurveyProgress row carrying the responses. One
    DiaryEntry per (participant, scheduled window).

    The precedent is StagedPhase (window offsets) + SurveyProgress
    (response carrier), combined into a per-window row. Unlike Staged
    (which recomputes open phases on each access), DiaryEntry rows are
    materialised lazily on first access in the window so the compliance
    audit trail is stable and queryable.

    See docs/diary-ema-implementation-plan.md §3 Data model.
    """

    menu = models.ForeignKey(
        DiaryMenu,
        related_name="entries",
        on_delete=models.CASCADE,
    )
    progress = models.ForeignKey(
        "SurveyProgress",
        related_name="diary_entries",
        on_delete=models.CASCADE,
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text="Window order (0 = first window from the anchor).",
    )
    expected_start = models.DateTimeField(
        help_text="When the window was scheduled to open (UTC).",
    )
    expected_end = models.DateTimeField(
        help_text="When the window was scheduled to close (UTC, exclusive).",
    )
    submitted_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the participant submitted this entry. Null if the window "
            "closed without a submission."
        ),
    )
    is_missed = models.BooleanField(
        default=False,
        help_text=(
            "True if the window closed (past grace) without a submission. "
            "Set by the runtime when the next access finds an unsent entry "
            "past its grace period."
        ),
    )

    class Meta:
        unique_together = ("menu", "progress", "order")
        ordering = ["progress", "order", "id"]

    def __str__(self) -> str:
        status = (
            "submitted"
            if self.submitted_at
            else ("missed" if self.is_missed else "pending")
        )
        return f"DiaryEntry #{self.order} ({status}) for {self.progress}"


class RespondentCategory(models.Model):
    """One category dimension per survey (e.g. rater_role, site, cohort).

    Respondent categories is a cross-cutting feature (not a layout) that lets
    a survey author categorise respondents along one or more author-defined
    dimensions within a single published survey, so different respondents
    see different subsets of the same survey without cloning it. It
    generalises the per-layout FK pattern the codebase already uses
    (``assigned_arm`` for RCT, ``delphi_round`` for Delphi, ``access_token``
    for token visibility) and unblocks the 360 / multi-rater assessment
    pattern.

    Dimensions are author-defined; there is no fixed enum. ``name`` is the
    key used in ``required_categories`` rules and ``category_values`` maps;
    the UI shows ``display_name`` instead so authors never have to read the
    underscore key. ``allowed_values`` is the free-text options list the
    author types on the Organise page. ``free_text`` opts a dimension out
    of the roster: the token-batch form renders a text input instead of a
    ``<select>`` over ``allowed_values``, for large rotating rosters that
    would have to be re-authored every intake (issue #353). Values are
    strings either way, so resolution, substitution, reporting, and the
    ``category_*`` CSV columns are unchanged. ``resolution_source`` records how
    each respondent is put into a category — one source per dimension (the
    Organise page select offers the three workable ones; ``profile`` is
    reserved for the outline grammar until profile-based resolution has
    meaningful fields to offer).

    See docs/respondent-categories-implementation-plan.md. A survey with no
    ``RespondentCategory`` rows behaves exactly as before —
    ``required_categories`` defaults to ``{}`` everywhere and the runtime
    filter is a no-op.
    """

    survey = models.ForeignKey(
        Survey,
        related_name="respondent_categories",
        on_delete=models.CASCADE,
    )
    name = models.CharField(
        max_length=50,
        help_text=(
            "Dimension key, e.g. 'rater_role', 'site', 'cohort'. Slug-like. "
            "Used as the key in required_categories rules and category_values "
            "maps."
        ),
    )
    label = models.CharField(
        max_length=100,
        blank=True,
        help_text="Human label for the Organise page (defaults to name).",
    )
    allowed_values = models.JSONField(
        default=list,
        help_text=(
            "List of allowed values for this dimension, e.g. "
            "['self', 'peer', 'supervisor', 'patient']. Author-defined; there "
            "is no fixed enum."
        ),
    )
    free_text = models.BooleanField(
        default=False,
        help_text=(
            "When set, the token-batch form accepts any typed value for this "
            "dimension instead of a select over allowed_values. allowed_values "
            "is still used for section visibility rules and system assignment."
        ),
    )

    class ResolutionSource(models.TextChoices):
        # Values are stored in the DB and are part of the outline grammar
        # (source: token|self_select|system|profile) — never rename them.
        # Labels are user-facing: they read as answers to the Organise page
        # question "How is each respondent put into a category?". PROFILE is
        # hidden from the Organise page select (see views.survey_groups)
        # until profile-based resolution has meaningful fields to offer.
        TOKEN = "token", "I pick it for each batch of invitations"
        SELF_SELECT = "self_select", "They pick it themselves in the survey"
        SYSTEM = "system", "CheckTick assigns it at random"
        PROFILE = "profile", "Read from their profile"

    resolution_source = models.CharField(
        max_length=20,
        choices=ResolutionSource.choices,
        default=ResolutionSource.TOKEN,
        help_text=("How each respondent's category is decided."),
    )
    # For resolution_source = self_select: the question whose answer
    # populates this dimension. For profile: the profile field key.
    source_question = models.ForeignKey(
        "SurveyQuestion",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="resolved_categories",
        help_text=(
            "For self_select resolution: the question whose answer populates "
            "this dimension."
        ),
    )
    profile_field = models.CharField(
        max_length=100,
        blank=True,
        help_text=(
            "For profile resolution: the UserProfile/Org field key to read "
            "the value from."
        ),
    )
    default_value = models.CharField(
        max_length=200,
        blank=True,
        help_text=(
            "Fallback value for {{dim}} substitution in content blocks when "
            "the dimension is unresolved for this respondent — e.g. the "
            "appraisal subject's name, so anonymous patients (no token) "
            "still see who the feedback is about. Token-borne values always "
            "win over the default."
        ),
    )
    order = models.PositiveIntegerField(
        default=0,
        help_text="Display order on the Organise page.",
    )

    class Meta:
        unique_together = ("survey", "name")
        ordering = ["order", "id"]

    @property
    def display_name(self) -> str:
        """Human-facing name: the label if set, else the key prettified.

        The Organise page rows, the Tokens page, and the preview panel show
        this instead of the underscore key (``rater_role`` renders as
        ``Rater Role``). The raw ``name`` remains the key used in the
        outline grammar, ``required_categories`` rules, and CSV headers.
        """
        return self.label or self.name.replace("_", " ").title()

    def __str__(self) -> str:
        return f"{self.name} ({self.survey.name})"


class RespondentAssignment(models.Model):
    """The resolved category value for one participant x dimension.

    Resolved once at first access and preserved on resume — same lifecycle
    as ``assigned_arm`` (RCT) and ``delphi_round`` (Delphi). One row per
    ``SurveyProgress`` x ``RespondentCategory``.
    """

    progress = models.ForeignKey(
        SurveyProgress,
        related_name="category_assignments",
        on_delete=models.CASCADE,
    )
    category = models.ForeignKey(
        RespondentCategory,
        related_name="assignments",
        on_delete=models.CASCADE,
    )
    value = models.CharField(
        max_length=100,
        help_text=("The resolved category value for this participant x dimension."),
    )

    class Meta:
        unique_together = ("progress", "category")

    def __str__(self) -> str:
        return f"{self.category.name}={self.value} for {self.progress}"


def validate_markdown_survey(md_text: str) -> list[dict]:
    if not md_text or not md_text.strip():
        raise ValidationError("Empty markdown")
    # Placeholder minimal validation
    return []


class AuditLog(models.Model):
    """
    Unified audit log for all security-relevant events.

    Tracks organization/survey actions, authentication events, and security
    changes for healthcare compliance and forensic analysis.
    """

    class Scope(models.TextChoices):
        ORGANIZATION = "organization", "Organization"
        SURVEY = "survey", "Survey"
        SECURITY = "security", "Security"  # Authentication, 2FA, password events
        ACCOUNT = "account", "Account"  # User account changes
        DATA_GOVERNANCE = (
            "data_governance",
            "Data Governance",
        )  # Exports, retention, deletion

    class Action(models.TextChoices):
        # Original actions
        ADD = "add", "Add"
        REMOVE = "remove", "Remove"
        UPDATE = "update", "Update"
        CREATE = "create", "Create"
        INVITE = "invite", "Invite"
        KEY_RECOVERY = "key_recovery", "Key Recovery"
        # Authentication actions
        LOGIN_SUCCESS = "login_success", "Successful Login"
        LOGIN_FAILED = "login_failed", "Failed Login Attempt"
        LOGOUT = "logout", "Logout"
        ACCOUNT_LOCKED = "account_locked", "Account Locked"
        # 2FA actions
        TWO_FA_ENABLED = "2fa_enabled", "2FA Enabled"
        TWO_FA_DISABLED = "2fa_disabled", "2FA Disabled"
        TWO_FA_VERIFIED = "2fa_verified", "2FA Verification Success"
        TWO_FA_FAILED = "2fa_failed", "2FA Verification Failed"
        BACKUP_CODES_GENERATED = "backup_codes_generated", "Backup Codes Generated"
        BACKUP_CODE_USED = "backup_code_used", "Backup Code Used"
        # Account changes
        PASSWORD_CHANGED = "password_changed", "Password Changed"
        PASSWORD_RESET = "password_reset", "Password Reset Requested"
        EMAIL_CHANGED = "email_changed", "Email Address Changed"
        USER_CREATED = "user_created", "User Account Created"
        USER_DEACTIVATED = "user_deactivated", "User Account Deactivated"
        USER_DELETED = "user_deleted", "User Account Deleted"
        # Data governance actions
        DATA_EXPORTED = "data_exported", "Data Exported"
        # Promotion lifecycle actions
        PROMOTION_ACTIVATED = "promotion_activated", "Promotion Activated"
        PROMOTION_ENDING_SOON = "promotion_ending_soon", "Promotion Ending Soon"
        PROMOTION_EXPIRED = "promotion_expired", "Promotion Expired"
        PROMOTION_RECONCILED = "promotion_reconciled", "Promotion Reconciled"
        # Encryption posture actions
        ENCRYPTION_OPT_OUT_DECLARED = (
            "encryption_opt_out_declared",
            "Encryption Opt-out Declared",
        )
        ENCRYPTION_OPT_OUT_REVOKED = (
            "encryption_opt_out_revoked",
            "Encryption Opt-out Revoked",
        )
        RESPONSES_ENCRYPTED_BACKFILL = (
            "responses_encrypted_backfill",
            "Responses Encrypted (Backfill Migration)",
        )
        NO_PATIENT_DATA_DECLARED = (
            "no_patient_data_declared",
            "No Patient Data Declared",
        )

    class Severity(models.TextChoices):
        INFO = "info", "Information"
        WARNING = "warning", "Warning"
        CRITICAL = "critical", "Critical"

    # Who performed the action (nullable for failed logins, system events)
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="audit_logs",
    )
    scope = models.CharField(max_length=20, choices=Scope.choices)
    organization = models.ForeignKey(
        Organization, null=True, blank=True, on_delete=models.CASCADE
    )
    survey = models.ForeignKey(Survey, null=True, blank=True, on_delete=models.CASCADE)
    action = models.CharField(max_length=30, choices=Action.choices)
    target_user = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="audit_targets",
    )
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # Security-specific fields (for authentication/security events)
    severity = models.CharField(
        max_length=20,
        choices=Severity.choices,
        default=Severity.INFO,
        blank=True,
    )
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    username_attempted = models.CharField(
        max_length=255,
        blank=True,
        help_text="Username used in login attempt (for failed logins)",
    )
    message = models.TextField(blank=True, help_text="Human-readable event description")

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["scope", "organization", "survey"]),
            models.Index(fields=["created_at"]),
            models.Index(fields=["action", "-created_at"]),
            models.Index(fields=["actor", "-created_at"]),
            models.Index(fields=["severity", "-created_at"]),
            models.Index(fields=["ip_address", "-created_at"]),
        ]
        verbose_name = "Audit Log"
        verbose_name_plural = "Audit Logs"

    def __str__(self):
        actor_name = (
            self.actor.username if self.actor else self.username_attempted or "System"
        )
        return f"{self.get_action_display()} by {actor_name} at {self.created_at}"

    @classmethod
    def log_security_event(
        cls,
        action: str,
        actor=None,
        request=None,
        message: str = "",
        severity: str = None,
        username_attempted: str = "",
        metadata: dict = None,
        target_user=None,
    ) -> "AuditLog":
        """
        Convenience method to log a security event.

        Args:
            action: Type of action from Action choices
            actor: User who triggered the event (optional)
            request: HTTP request object for IP/user-agent extraction
            message: Human-readable description
            severity: Event severity (auto-determined if not provided)
            username_attempted: Username tried (for failed logins)
            metadata: Additional structured data
            target_user: User affected by the action (if different from actor)

        Returns:
            The created AuditLog instance
        """
        # Auto-determine severity based on action if not provided
        if severity is None:
            critical_actions = [
                cls.Action.ACCOUNT_LOCKED,
                cls.Action.TWO_FA_DISABLED,
                cls.Action.PASSWORD_CHANGED,
                cls.Action.USER_DEACTIVATED,
                cls.Action.KEY_RECOVERY,
            ]
            warning_actions = [
                cls.Action.LOGIN_FAILED,
                cls.Action.TWO_FA_FAILED,
            ]
            if action in critical_actions:
                severity = cls.Severity.CRITICAL
            elif action in warning_actions:
                severity = cls.Severity.WARNING
            else:
                severity = cls.Severity.INFO

        # Extract IP and user agent from request
        ip_address = None
        user_agent = ""
        if request:
            ip_address = cls._get_client_ip(request)
            user_agent = request.META.get("HTTP_USER_AGENT", "")[:1000]

        return cls.objects.create(
            actor=actor,
            scope=cls.Scope.SECURITY,
            action=action,
            severity=severity,
            message=message,
            ip_address=ip_address,
            user_agent=user_agent,
            username_attempted=username_attempted,
            metadata=metadata or {},
            target_user=target_user,
        )

    @classmethod
    def log_data_governance(
        cls,
        action: str,
        actor,
        survey,
        request=None,
        message: str = "",
        metadata: dict = None,
    ) -> "AuditLog":
        """
        Convenience method to log data governance events (exports, deletions, retention).

        Args:
            action: Type of action from Action choices (e.g., DATA_EXPORTED)
            actor: User who performed the action
            survey: Survey affected by the action
            request: HTTP request object for IP/user-agent extraction
            message: Human-readable description
            metadata: Additional structured data

        Returns:
            The created AuditLog instance
        """
        full_metadata = metadata or {}
        full_metadata["survey_id"] = str(survey.id)
        full_metadata["survey_slug"] = survey.slug
        full_metadata["survey_name"] = survey.name

        # Extract IP and user agent from request
        ip_address = None
        user_agent = ""
        if request:
            ip_address = cls._get_client_ip(request)
            user_agent = request.META.get("HTTP_USER_AGENT", "")[:1000]

        return cls.objects.create(
            actor=actor,
            scope=cls.Scope.DATA_GOVERNANCE,
            action=action,
            severity=cls.Severity.INFO,  # Data governance events are informational
            message=message,
            ip_address=ip_address,
            user_agent=user_agent,
            metadata=full_metadata,
        )

    @staticmethod
    def _get_client_ip(request) -> str:
        """Extract client IP address from request, handling proxies."""
        if request is None:
            return None
        x_forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR")
        if x_forwarded_for:
            return x_forwarded_for.split(",")[0].strip()
        return request.META.get("REMOTE_ADDR")


class LLMConversationSession(models.Model):
    """
    Stores LLM conversation sessions for AI-assisted survey generation.
    Allows users to continue conversations across requests.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="llm_conversations"
    )
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="llm_conversations"
    )

    # Conversation state
    conversation_history = models.JSONField(
        default=list,
        help_text="List of {role, content, timestamp} message dictionaries",
    )
    current_markdown = models.TextField(
        blank=True, help_text="Latest generated markdown"
    )

    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_active = models.BooleanField(
        default=True,
        help_text="Only one active session per user-survey pair",
    )

    class Meta:
        ordering = ["-updated_at"]
        indexes = [
            models.Index(fields=["survey", "user", "-updated_at"]),
            models.Index(fields=["is_active", "-updated_at"]),
        ]
        verbose_name = "LLM Conversation Session"
        verbose_name_plural = "LLM Conversation Sessions"

    def __str__(self):
        return f"LLM Session for {self.survey.name} by {self.user.username}"

    def add_message(self, role: str, content: str):
        """Add message to conversation history."""
        self.conversation_history.append(
            {"role": role, "content": content, "timestamp": timezone.now().isoformat()}
        )
        self.save()

    def get_conversation_for_llm(self) -> list:
        """Get conversation history in LLM format (without timestamps)."""
        return [
            {"role": msg["role"], "content": msg["content"]}
            for msg in self.conversation_history
        ]


# -------------------- Collections (definitions) --------------------


class CollectionDefinition(models.Model):
    class Cardinality(models.TextChoices):
        ONE = "one", "One"
        MANY = "many", "Many"

    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="collections"
    )
    key = models.SlugField(
        help_text="Stable key used in response JSON; unique per survey"
    )
    name = models.CharField(max_length=255)
    cardinality = models.CharField(
        max_length=10, choices=Cardinality.choices, default=Cardinality.MANY
    )
    min_count = models.PositiveIntegerField(default=0)
    max_count = models.PositiveIntegerField(null=True, blank=True)
    parent = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.CASCADE, related_name="children"
    )

    class Meta:
        unique_together = ("survey", "key")
        indexes = [models.Index(fields=["survey", "parent"])]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.name} ({self.key})"

    def ancestors(self) -> list["CollectionDefinition"]:
        chain: list[CollectionDefinition] = []
        node = self.parent
        # Walk up the tree
        while node is not None:
            chain.append(node)
            node = node.parent
        return chain

    def clean(self):  # pragma: no cover - covered via tests
        from django.core.exceptions import ValidationError

        # Parent must be in the same survey
        if self.parent and self.parent.survey_id != self.survey_id:
            raise ValidationError(
                {"parent": "Parent collection must belong to the same survey."}
            )
        # Depth cap (2 levels: parent -> child). If parent has a parent, this would be level 3.
        if self.parent and self.parent.parent_id:
            raise ValidationError({"parent": "Maximum nesting depth is 2."})
        # Cardinality constraints
        if self.cardinality == self.Cardinality.ONE:
            if self.max_count is not None and self.max_count != 1:
                raise ValidationError(
                    {"max_count": "For cardinality 'one', max_count must be 1."}
                )
            if self.min_count not in (0, 1):
                raise ValidationError(
                    {"min_count": "For cardinality 'one', min_count must be 0 or 1."}
                )
        # min/max relationship
        if self.max_count is not None and self.min_count > self.max_count:
            raise ValidationError({"min_count": "min_count cannot exceed max_count."})
        # Cycle prevention: parent chain cannot include self
        for anc in self.ancestors():
            # If this instance already has a PK, ensure no ancestor is itself
            if self.pk and anc.pk == self.pk:
                raise ValidationError(
                    {"parent": "Collections cannot reference themselves (cycle)."}
                )


class CollectionItem(models.Model):
    class ItemType(models.TextChoices):
        GROUP = "group", "Group"
        COLLECTION = "collection", "Collection"

    collection = models.ForeignKey(
        CollectionDefinition, on_delete=models.CASCADE, related_name="items"
    )
    item_type = models.CharField(max_length=20, choices=ItemType.choices)
    group = models.ForeignKey(
        QuestionGroup, null=True, blank=True, on_delete=models.CASCADE
    )
    child_collection = models.ForeignKey(
        CollectionDefinition,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="parent_links",
    )
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["collection", "order"],
                name="uq_collectionitem_order_per_collection",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover
        target = self.group or self.child_collection
        return f"{self.item_type}: {target}"

    def clean(self):  # pragma: no cover - covered via tests
        from django.core.exceptions import ValidationError

        # Exactly one of group or child_collection must be set
        if bool(self.group) == bool(self.child_collection):
            raise ValidationError(
                "Provide either a group or a child_collection, not both."
            )
        # item_type must match the provided field
        if self.item_type == self.ItemType.GROUP and not self.group:
            raise ValidationError({"group": "group must be set for item_type 'group'."})
        if self.item_type == self.ItemType.COLLECTION and not self.child_collection:
            raise ValidationError(
                {
                    "child_collection": "child_collection must be set for item_type 'collection'."
                }
            )
        # Group must belong to the same survey
        if self.group:
            survey_id = self.collection.survey_id
            if not self.group.surveys.filter(id=survey_id).exists():
                raise ValidationError(
                    {"group": "Selected group is not attached to this survey."}
                )
        # Child collection must be in same survey and be a direct child of this collection
        if self.child_collection:
            if self.child_collection.survey_id != self.collection.survey_id:
                raise ValidationError(
                    {
                        "child_collection": "Child collection must belong to the same survey."
                    }
                )
            if self.child_collection.parent_id != self.collection_id:
                raise ValidationError(
                    {
                        "child_collection": "Child collection's parent must be this collection."
                    }
                )


# ============================================================================
# Data Governance Models
# ============================================================================


class DataExport(models.Model):
    """
    Tracks data exports for audit trail and download management.

    - UUID primary key for secure, non-sequential export identification
    - Download tokens prevent unauthorized access after export creation
    - Audit trail tracks who exported what and when
    - Downloaded_at tracks actual downloads for compliance reporting
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    survey = models.ForeignKey(Survey, on_delete=models.CASCADE, related_name="exports")
    created_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="exports"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # Download management
    download_token = models.CharField(max_length=64, unique=True, db_index=True)
    download_url_expires_at = models.DateTimeField()
    downloaded_at = models.DateTimeField(null=True, blank=True)
    download_count = models.PositiveIntegerField(default=0)

    # Export metadata
    file_size_bytes = models.BigIntegerField(null=True, blank=True)
    response_count = models.PositiveIntegerField()
    export_format = models.CharField(max_length=10, default="csv")  # Future: json, xlsx

    # Encryption (stored exports are encrypted at rest)
    is_encrypted = models.BooleanField(default=True)
    encryption_key_id = models.CharField(max_length=255, null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["survey", "-created_at"]),
            models.Index(fields=["download_token"]),
        ]

    def __str__(self) -> str:
        return f"Export {self.id} for {self.survey.title} ({self.created_at})"

    @property
    def is_download_url_expired(self) -> bool:
        """Check if the download URL has expired."""
        from django.utils import timezone

        return timezone.now() > self.download_url_expires_at

    def mark_downloaded(self) -> None:
        """Record that this export was downloaded."""
        from django.utils import timezone

        if not self.downloaded_at:
            self.downloaded_at = timezone.now()
        self.download_count += 1
        self.save(update_fields=["downloaded_at", "download_count"])


class LegalHold(models.Model):
    """
    Legal hold prevents automatic deletion of survey data.

    - OneToOne with Survey - one hold per survey
    - Blocks all automatic deletion processes
    - Requires reason and authority for audit compliance
    - Can only be placed/removed by org owners
    """

    survey = models.OneToOneField(
        Survey, on_delete=models.CASCADE, related_name="legal_hold"
    )
    placed_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="legal_holds_placed"
    )
    placed_at = models.DateTimeField(auto_now_add=True)

    reason = models.TextField()
    authority = models.CharField(max_length=255)  # e.g., "Court order XYZ-2024-001"

    removed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="legal_holds_removed",
    )
    removed_at = models.DateTimeField(null=True, blank=True)
    removal_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-placed_at"]

    def __str__(self) -> str:
        status = "Active" if not self.removed_at else "Removed"
        return f"Legal Hold ({status}) on {self.survey.title}"

    @property
    def is_active(self) -> bool:
        """Check if this legal hold is currently active."""
        return self.removed_at is None

    def remove(self, user: User, reason: str) -> None:
        """Remove the legal hold."""
        from django.utils import timezone

        # Store values before updating for email notification
        hold_placed_date = self.placed_at
        hold_duration = timezone.now() - self.placed_at

        self.removed_by = user
        self.removed_at = timezone.now()
        self.removal_reason = reason
        self.save(update_fields=["removed_by", "removed_at", "removal_reason"])

        # Send email notification
        self._send_legal_hold_removed_notification(
            user=user,
            reason=reason,
            hold_placed_date=hold_placed_date,
            hold_duration=hold_duration,
        )

    def _send_legal_hold_removed_notification(
        self, user: User, reason: str, hold_placed_date, hold_duration
    ) -> None:
        """Send email notification when legal hold is removed."""
        from django.conf import settings
        from django.template.loader import render_to_string

        from checktick_app.core.email_utils import (
            get_platform_branding,
            send_branded_email,
        )

        subject = f"Legal Hold Removed: {self.survey.name}"

        branding = get_platform_branding()

        # Calculate hold duration in days
        days_duration = hold_duration.days

        # Format new deletion date if survey is closed
        new_deletion_date = None
        if self.survey.deletion_date:
            new_deletion_date = self.survey.deletion_date.strftime("%B %d, %Y")

        markdown_content = render_to_string(
            "emails/data_governance/legal_hold_removed.md",
            {
                "survey": self.survey,
                "removed_by": user,
                "removed_date": self.removed_at.strftime("%B %d, %Y at %I:%M %p"),
                "hold_placed_date": hold_placed_date.strftime("%B %d, %Y"),
                "hold_duration": f"{days_duration} days",
                "reason": reason,
                "new_deletion_date": new_deletion_date,
                "brand_title": branding["title"],
                "site_url": getattr(settings, "SITE_URL", "http://localhost:8000"),
            },
        )

        # Send to survey owner
        send_branded_email(
            to_email=self.survey.owner.email,
            subject=subject,
            markdown_content=markdown_content,
            branding=branding,
        )

        # Send to organization owner if exists
        if self.survey.organization:
            if self.survey.organization.owner.email != self.survey.owner.email:
                send_branded_email(
                    to_email=self.survey.organization.owner.email,
                    subject=subject,
                    markdown_content=markdown_content,
                    branding=branding,
                )


class DataCustodian(models.Model):
    """
    Grant download-only access to specific surveys for external auditors.

    - User has download access without organization membership
    - Access can be time-limited (expires_at)
    - No edit permissions - read/export only
    - Audit trail of who granted access and why
    """

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="custodian_assignments"
    )
    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="data_custodians"
    )

    granted_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="custodian_grants",
    )
    granted_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    reason = models.TextField()  # Why this user needs access

    revoked_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="custodian_revocations",
    )
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-granted_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["user", "survey"],
                condition=models.Q(revoked_at__isnull=True),
                name="uq_active_custodian_per_user_survey",
            ),
        ]

    def __str__(self) -> str:
        status = "Active" if self.is_active else "Revoked"
        return f"Data Custodian ({status}): {self.user.email} on {self.survey.title}"

    @property
    def is_active(self) -> bool:
        """Check if this custodian assignment is currently active."""
        from django.utils import timezone

        if self.revoked_at:
            return False
        if self.expires_at and timezone.now() > self.expires_at:
            return False
        return True

    def revoke(self, user: User) -> None:
        """Revoke custodian access."""
        from django.utils import timezone

        self.revoked_by = user
        self.revoked_at = timezone.now()
        self.save(update_fields=["revoked_by", "revoked_at"])


class DataRetentionExtension(models.Model):
    """
    Audit trail for retention period extensions.

    - Immutable log of each extension request
    - Tracks who requested, when, and why
    - Shows progression of retention period over time
    - Critical for compliance audits
    """

    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="retention_extensions"
    )
    requested_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, related_name="retention_extensions"
    )
    requested_at = models.DateTimeField(auto_now_add=True)

    # Extension details
    previous_deletion_date = models.DateTimeField()
    new_deletion_date = models.DateTimeField()
    months_extended = models.PositiveIntegerField()

    # Justification for audit trail
    reason = models.TextField()

    # Approval workflow (future: require org owner approval)
    approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="retention_extension_approvals",
    )
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-requested_at"]
        indexes = [
            models.Index(fields=["survey", "-requested_at"]),
        ]

    def __str__(self) -> str:
        return f"Retention extension for {self.survey.title} (+{self.months_extended} months)"

    @property
    def is_approved(self) -> bool:
        """Check if this extension has been approved."""
        return self.approved_at is not None

    @property
    def days_extended(self) -> int:
        """Calculate the number of days extended."""
        delta = self.new_deletion_date - self.previous_deletion_date
        return delta.days


# ============================================================================
# DataSet Models - Dropdown List Management
# ============================================================================


class DataSet(models.Model):
    """
    Unified model for all dropdown datasets.

    Supports:
    - NHS Data Dictionary standardised lists (read-only)
    - External API datasets (synced periodically)
    - User-created custom lists
    - Customized versions of NHS DD lists (based on parent)

    NHS DD lists are the gold standard - they cannot be edited directly.
    Users can create custom versions based on NHS DD lists as templates.
    """

    CATEGORY_CHOICES = [
        ("nhs_dd", "NHS Data Dictionary"),
        ("external_api", "External API"),
        ("user_created", "User Created"),
        ("rcpch", "RCPCH API"),
        ("snomed", "SNOMED CT"),
        ("reference", "Reference Data"),
    ]

    SOURCE_TYPE_CHOICES = [
        ("api", "External API"),
        ("manual", "Manual Entry"),
        ("imported", "Imported from File"),
        ("scrape", "Web Scraping"),
        ("snomed_db", "SNOMED CT Database"),
    ]

    # Identity
    key = models.SlugField(
        max_length=100,
        unique=True,
        db_index=True,
        help_text="Unique identifier for this dataset (e.g., 'main_specialty_codes')",
    )
    name = models.CharField(
        max_length=255, help_text="Display name (e.g., 'Main Specialty Codes')"
    )
    description = models.TextField(blank=True)

    # Categorization
    category = models.CharField(
        max_length=50,
        choices=CATEGORY_CHOICES,
        default="user_created",
        db_index=True,
        help_text="Category of this dataset",
    )

    # Source tracking
    source_type = models.CharField(
        max_length=20,
        choices=SOURCE_TYPE_CHOICES,
        default="manual",
        help_text="How this dataset was created",
    )

    # NHS DD / Reference information
    reference_url = models.URLField(
        blank=True,
        help_text="Source reference URL (e.g., NHS Data Dictionary page)",
    )
    nhs_dd_page_id = models.CharField(
        max_length=100,
        blank=True,
        help_text="NHS DD page identifier for tracking updates",
    )

    # Custom vs Standard flag
    is_custom = models.BooleanField(
        default=True,
        db_index=True,
        help_text="False for standard NHS DD lists (read-only), True for user-created/customized",
    )

    # Parent relationship - for customized versions of NHS DD lists
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="customizations",
        help_text="Parent dataset if this is a customized version",
    )

    # For API-sourced datasets
    external_api_endpoint = models.CharField(
        max_length=255,
        blank=True,
        help_text="API endpoint path for external datasets",
    )
    external_api_url = models.URLField(
        blank=True, help_text="Full API URL if different from default"
    )
    sync_frequency_hours = models.IntegerField(
        default=24,
        null=True,
        blank=True,
        help_text="How often to sync from external API (hours)",
    )
    last_synced_at = models.DateTimeField(
        null=True, blank=True, help_text="Last successful sync from API"
    )

    # For web scraping
    last_scraped = models.DateTimeField(
        null=True, blank=True, help_text="Last successful scrape from source URL"
    )
    nhs_dd_published_date = models.DateField(
        null=True,
        blank=True,
        help_text="Date the NHS DD list was published (if available)",
    )

    # Sharing and ownership
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="datasets",
        help_text="Organization that owns this dataset (null = global/platform-wide)",
    )
    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="datasets",
        help_text="Team this dataset is shared with (null = personal or org/global)",
    )
    is_global = models.BooleanField(
        default=False,
        db_index=True,
        help_text="True for platform-wide datasets available to all users",
    )

    # Data storage
    options = models.JSONField(
        default=list,
        help_text="List of option strings for dropdown display",
    )

    # Format specification (for display and parsing)
    format_pattern = models.CharField(
        max_length=50,
        blank=True,
        help_text="Format pattern: 'CODE - NAME', 'NAME (CODE)', 'CODE | NAME', etc.",
    )

    # Metadata
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="created_datasets",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    version = models.IntegerField(
        default=1, help_text="Version number, incremented on updates"
    )

    # Publishing tracking
    published_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this dataset was published globally (if applicable)",
    )

    # Tags for discovery and filtering
    tags = models.JSONField(
        default=list,
        blank=True,
        help_text="List of tags for categorization and filtering (e.g., ['medical', 'NHS', 'England'])",
    )

    # SNOMED CT fields — only populated when category = "snomed"
    SNOMED_QUERY_TYPE_CHOICES = [
        ("refset", "Named refset — fetch all members of a specific SNOMED refset"),
        ("descendants", "Hierarchy descendants — all concepts under a root SCTID"),
        ("ecl", "ECL expression — evaluated live against snomed.db (Phase 2)"),
        ("mapped", "Mapped codes — e.g. OPCS-4 procedures via SNOMED map"),
    ]
    snomed_refset_id = models.CharField(
        max_length=30,
        blank=True,
        db_index=True,
        help_text="SCTID of the refset or root concept (e.g. '999002391000000104')",
    )
    snomed_query_type = models.CharField(
        max_length=20,
        choices=SNOMED_QUERY_TYPE_CHOICES,
        blank=True,
        help_text="How to query snomed.db for this dataset's options",
    )
    snomed_ecl = models.TextField(
        blank=True,
        help_text="SNOMED ECL expression — used only when snomed_query_type = 'ecl'",
    )
    snomed_release_date = models.DateField(
        null=True,
        blank=True,
        help_text="Release date of the snomed.db this dataset was seeded from",
    )
    snomed_member_count = models.IntegerField(
        null=True,
        blank=True,
        help_text="Number of concepts in this dataset at last seed. Drives UI widget choice: "
        "<500 = dropdown, 500-2000 = searchable select, >2000 = typeahead.",
    )
    is_featured = models.BooleanField(
        default=False,
        db_index=True,
        help_text="Show in the default dataset browser. Used to surface curated SNOMED "
        "datasets without exposing all 460+ refsets.",
    )

    # Active flag for soft deletion
    is_active = models.BooleanField(
        default=True,
        db_index=True,
        help_text="False to hide dataset without deleting",
    )

    class Meta:
        ordering = ["category", "name"]
        indexes = [
            models.Index(fields=["category", "is_active"]),
            models.Index(fields=["organization", "is_active"]),
            models.Index(fields=["team", "is_active"]),
            models.Index(fields=["is_global", "is_active"]),
            models.Index(fields=["last_synced_at"]),
            models.Index(fields=["is_custom"]),
            models.Index(fields=["published_at"]),
        ]
        constraints = [
            # NHS DD lists must be global and not have an organization
            models.CheckConstraint(
                condition=~models.Q(category="nhs_dd", organization__isnull=False),
                name="nhs_dd_must_be_global",
            ),
            # Platform global datasets (not published) cannot have an organization
            # Published datasets CAN have organization for attribution
            models.CheckConstraint(
                condition=~models.Q(
                    is_global=True,
                    organization__isnull=False,
                    published_at__isnull=True,
                ),
                name="platform_global_datasets_no_org",
            ),
            # A dataset is scoped to at most one of organization or team
            models.CheckConstraint(
                condition=~models.Q(
                    organization__isnull=False,
                    team__isnull=False,
                ),
                name="dataset_org_or_team_not_both",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.key})"

    @property
    def is_editable(self) -> bool:
        """NHS DD standard lists are read-only, custom lists are editable."""
        return self.is_custom

    @property
    def needs_sync(self) -> bool:
        """Check if this API-sourced dataset needs syncing."""
        if self.source_type != "api" or not self.sync_frequency_hours:
            return False

        if not self.last_synced_at:
            return True

        from django.utils import timezone

        next_sync = self.last_synced_at + timezone.timedelta(
            hours=self.sync_frequency_hours
        )
        return timezone.now() >= next_sync

    def create_custom_version(
        self, user: User, organization: Organization, custom_name: str = None
    ) -> "DataSet":
        """
        Create a customized version of this dataset.

        Allowed for any global dataset. Creates a copy that user can edit.

        Args:
            user: User creating the custom version
            organization: Organization to own the custom version (can be None for individual users)
            custom_name: Optional custom name (defaults to "{name} (Custom)")

        Returns:
            New DataSet instance as a custom version

        Raises:
            ValueError: If this dataset is not global
        """
        if not self.is_global:
            raise ValueError("Can only create custom versions of global datasets")

        # Generate unique key for custom version
        import time

        if organization:
            custom_key = f"{self.key}_custom_{organization.id}_{int(time.time())}"
        else:
            # Individual user custom version
            custom_key = f"{self.key}_custom_u{user.id}_{int(time.time())}"

        return DataSet.objects.create(
            key=custom_key,
            name=custom_name or f"{self.name} (Custom)",
            description=f"Customized version of {self.name}\n\n{self.description}",
            category="user_created",  # Custom versions are always user_created
            source_type="manual",
            is_custom=True,
            parent=self,
            organization=organization,  # Can be None for individual users
            is_global=False,
            options=self.options.copy(),  # Start with parent's options
            format_pattern=self.format_pattern,
            tags=self.tags.copy() if self.tags else [],  # Inherit tags
            created_by=user,
        )

    def publish(self) -> None:
        """
        Publish this dataset globally.

        Makes a dataset available to all users.
        Can be called on organization-owned or individual user datasets.
        Sets published_at timestamp and makes dataset global.

        Raises:
            ValueError: If dataset is already global or is NHS DD
        """
        from django.utils import timezone

        if self.is_global:
            raise ValueError("Dataset is already published globally")

        if self.category == "nhs_dd":
            raise ValueError("NHS Data Dictionary datasets cannot be published")

        # Make global and track when published
        self.is_global = True
        self.published_at = timezone.now()
        # Keep organization reference for attribution (can be None for individual users)
        self.save(update_fields=["is_global", "published_at", "updated_at"])

    def has_dependents(self) -> bool:
        """
        Check if other users/organizations have created custom versions from this dataset.

        Returns True if there are any custom versions created by different users/organizations,
        indicating that others depend on this dataset.

        Returns:
            bool: True if dependents exist, False otherwise
        """
        if not self.is_global:
            return False

        # Get all custom versions
        dependents = DataSet.objects.filter(
            parent=self,
            is_active=True,
        )

        # Exclude dependents from the same organization (if org-owned)
        # or created by the same user (if individual)
        if self.organization:
            dependents = dependents.exclude(organization=self.organization)
        else:
            # Individual user dataset - exclude versions by same user
            dependents = dependents.exclude(
                created_by=self.created_by, organization__isnull=True
            )

        return dependents.count() > 0

    def increment_version(self) -> None:
        """Increment version number when dataset is updated."""
        self.version += 1
        self.save(update_fields=["version", "updated_at"])


# ============================================================================
# Recovery Request Models - Ethical Data Recovery
# ============================================================================


class RecoveryRequest(models.Model):
    """
    Tracks recovery requests for users who have lost both password and recovery phrase.

    Implements the ethical recovery workflow with:
    - Identity verification (photo ID, video call, security questions)
    - Dual administrator authorization (two different admins must approve)
    - Time delay (24-48 hours after approval before execution)
    - Full audit trail for regulatory compliance

    This enables data recovery while preventing unauthorized access through
    multiple layers of verification and mandatory waiting periods.
    """

    class Status(models.TextChoices):
        PENDING_VERIFICATION = "pending_verification", "Pending Identity Verification"
        VERIFICATION_IN_PROGRESS = (
            "verification_in_progress",
            "Identity Verification In Progress",
        )
        AWAITING_PRIMARY = "awaiting_primary", "Awaiting Primary Authorization"
        AWAITING_SECONDARY = "awaiting_secondary", "Awaiting Secondary Authorization"
        IN_TIME_DELAY = "in_time_delay", "In Time Delay Period"
        READY_FOR_EXECUTION = "ready_for_execution", "Ready for Execution"
        COMPLETED = "completed", "Completed"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    # Primary key as UUID for non-sequential, secure identification
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Human-readable request ID (e.g., ABC-123-XYZ)
    request_code = models.CharField(
        max_length=20,
        unique=True,
        editable=False,
        help_text="Human-readable request code for reference",
    )

    # User requesting recovery
    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="recovery_requests"
    )
    survey = models.ForeignKey(
        Survey, on_delete=models.CASCADE, related_name="recovery_requests"
    )

    # Current status
    status = models.CharField(
        max_length=50, choices=Status.choices, default=Status.PENDING_VERIFICATION
    )

    # Timestamps for workflow stages
    submitted_at = models.DateTimeField(auto_now_add=True)
    verification_completed_at = models.DateTimeField(null=True, blank=True)
    approved_at = models.DateTimeField(
        null=True, blank=True, help_text="When both approvals completed"
    )
    time_delay_until = models.DateTimeField(
        null=True, blank=True, help_text="Recovery can execute after this time"
    )
    completed_at = models.DateTimeField(null=True, blank=True)

    # Time delay configuration (depends on user tier)
    time_delay_hours = models.PositiveIntegerField(
        default=48,
        help_text="Hours to wait after approval before execution (24h org, 48h individual)",
    )

    # Primary authorization
    primary_approver = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recovery_primary_approvals",
    )
    primary_approved_at = models.DateTimeField(null=True, blank=True)
    primary_reason = models.TextField(
        blank=True, help_text="Primary approver's verification notes"
    )

    # Secondary authorization (must be different admin)
    secondary_approver = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recovery_secondary_approvals",
    )
    secondary_approved_at = models.DateTimeField(null=True, blank=True)
    secondary_reason = models.TextField(
        blank=True, help_text="Secondary approver's verification notes"
    )

    # Rejection details
    rejected_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recovery_rejections",
    )
    rejected_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.TextField(blank=True)

    # Cancellation details
    cancelled_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recovery_cancellations",
    )
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)

    # Execution details
    executed_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recovery_executions",
    )
    custodian_component_used = models.BooleanField(
        default=False,
        help_text="Whether platform custodian component was used for recovery",
    )

    # Vault path for escrowed key
    vault_recovery_path = models.CharField(
        max_length=500,
        blank=True,
        help_text="Vault path to escrowed recovery key",
    )

    # User context at time of request (for verification)
    user_context = models.JSONField(
        default=dict,
        blank=True,
        help_text="User details captured at request time (email, account age, etc.)",
    )

    class Meta:
        ordering = ["-submitted_at"]
        indexes = [
            models.Index(fields=["status", "-submitted_at"]),
            models.Index(fields=["user", "-submitted_at"]),
            models.Index(fields=["survey", "-submitted_at"]),
            models.Index(fields=["time_delay_until"]),
            models.Index(fields=["request_code"]),
        ]

    def __str__(self) -> str:
        return f"Recovery Request {self.request_code} - {self.user.email}"

    def save(self, *args, **kwargs):
        """Generate request code on first save."""
        if not self.request_code:
            self.request_code = self._generate_request_code()
        super().save(*args, **kwargs)

    def _generate_request_code(self) -> str:
        """Generate human-readable request code like ABC-123-XYZ."""
        import random
        import string

        chars = string.ascii_uppercase
        digits = string.digits

        part1 = "".join(random.choices(chars, k=3))
        part2 = "".join(random.choices(digits, k=3))
        part3 = "".join(random.choices(chars, k=3))

        return f"{part1}-{part2}-{part3}"

    def approve_primary(self, admin: User, reason: str) -> None:
        """Record primary approval."""
        if self.status != self.Status.AWAITING_PRIMARY:
            raise ValueError(
                f"Cannot approve: status is {self.status}, expected awaiting_primary"
            )

        self.primary_approver = admin
        self.primary_approved_at = timezone.now()
        self.primary_reason = reason
        self.status = self.Status.AWAITING_SECONDARY
        self.save()

        # Log to audit trail
        self._create_audit_entry(
            event_type="primary_approval",
            actor=admin,
            details={"reason": reason},
        )

    def approve_secondary(self, admin: User, reason: str) -> None:
        """Record secondary approval and start time delay."""
        if self.status != self.Status.AWAITING_SECONDARY:
            raise ValueError(
                f"Cannot approve: status is {self.status}, expected awaiting_secondary"
            )

        if admin == self.primary_approver:
            raise ValueError("Secondary approver must be different from primary")

        from datetime import timedelta

        self.secondary_approver = admin
        self.secondary_approved_at = timezone.now()
        self.secondary_reason = reason
        self.approved_at = timezone.now()
        self.time_delay_until = timezone.now() + timedelta(hours=self.time_delay_hours)
        self.status = self.Status.IN_TIME_DELAY
        self.save()

        # Log to audit trail
        self._create_audit_entry(
            event_type="secondary_approval",
            actor=admin,
            details={
                "reason": reason,
                "time_delay_until": self.time_delay_until.isoformat(),
            },
        )

        # Schedule time delay completion check (will be done via Celery in production)
        # send_time_delay_notification.apply_async(eta=self.time_delay_until)

    def reject(self, admin: User, reason: str) -> None:
        """Reject the recovery request."""
        self.rejected_by = admin
        self.rejected_at = timezone.now()
        self.rejection_reason = reason
        self.status = self.Status.REJECTED
        self.save()

        self._create_audit_entry(
            event_type="rejection",
            actor=admin,
            details={"reason": reason},
        )

    def cancel(self, user: User, reason: str) -> None:
        """Cancel the recovery request (user or admin)."""
        self.cancelled_by = user
        self.cancelled_at = timezone.now()
        self.cancellation_reason = reason
        self.status = self.Status.CANCELLED
        self.save()

        self._create_audit_entry(
            event_type="cancellation",
            actor=user,
            details={"reason": reason},
        )

    def check_time_delay_complete(self) -> bool:
        """Check if time delay has passed and update status if needed."""
        if self.status != self.Status.IN_TIME_DELAY:
            return False

        if self.time_delay_until and timezone.now() >= self.time_delay_until:
            self.status = self.Status.READY_FOR_EXECUTION
            self.save(update_fields=["status"])

            self._create_audit_entry(
                event_type="time_delay_complete",
                actor=None,  # System action
                details={"time_delay_hours": self.time_delay_hours},
            )

            return True

        return False

    def execute_recovery(
        self,
        admin: User,
        new_password: str,
        *,
        custodian_component: bytes,
    ) -> bytes:
        """
        Execute the recovery - decrypt escrowed KEK and re-encrypt with new password.

        Returns the recovered survey KEK.

        Security: the platform custodian component must be supplied by the caller
        (reconstructed from 3 of 4 Shamir shares via the
        ``execute_platform_recovery`` management command). This method must NEVER
        read the custodian component from settings — doing so would let a single
        superuser decrypt any user's survey KEK without custodian participation,
        defeating the split-knowledge control documented in ``docs/vault.md``
        ("Platform Key Rotation") and ``docs/compliance/recovery-dashboard.md``.
        See F6 in ``docs/compliance/security-review-august-2026.md``.
        """
        if self.status != self.Status.READY_FOR_EXECUTION:
            raise ValueError(
                f"Cannot execute: status is {self.status}, expected ready_for_execution"
            )

        if not isinstance(custodian_component, (bytes, bytearray)):
            raise TypeError("custodian_component must be bytes")
        if len(custodian_component) == 0:
            raise ValueError(
                "custodian_component must be reconstructed from custodian shares "
                "and supplied explicitly; it must never be read from settings"
            )
        custodian_component = bytes(custodian_component)

        from .vault_client import get_vault_client

        vault = get_vault_client()

        # Recover KEK from Vault
        survey_kek = vault.recover_user_survey_kek(
            user_id=self.user.id,
            survey_id=self.survey.id,
            admin_id=admin.id,
            verification_notes=f"Recovery request {self.request_code}",
            platform_custodian_component=custodian_component,
        )

        # Re-encrypt with new password
        from .utils import encrypt_kek_with_passphrase

        self.survey.encrypted_kek_password = encrypt_kek_with_passphrase(
            survey_kek, new_password
        )
        self.survey.save(update_fields=["encrypted_kek_password"])

        # Update request status
        self.executed_by = admin
        self.custodian_component_used = True
        self.completed_at = timezone.now()
        self.status = self.Status.COMPLETED
        self.save()

        self._create_audit_entry(
            event_type="recovery_executed",
            actor=admin,
            details={
                "survey_id": self.survey.id,
                "custodian_used": True,
            },
            severity="critical",
        )

        return survey_kek

    @property
    def time_remaining(self):
        """Get time remaining in delay period."""
        if self.status != self.Status.IN_TIME_DELAY or not self.time_delay_until:
            return None

        remaining = self.time_delay_until - timezone.now()
        if remaining.total_seconds() < 0:
            return None

        return remaining

    @property
    def is_verification_complete(self) -> bool:
        """Check if all required identity verifications are complete."""
        verifications = self.identity_verifications.filter(status="verified")

        # Require at least photo_id and one of video_call or security_questions
        has_photo_id = verifications.filter(verification_type="photo_id").exists()
        has_video_or_questions = verifications.filter(
            verification_type__in=["video_call", "security_questions"]
        ).exists()

        return has_photo_id and has_video_or_questions

    def _create_audit_entry(
        self, event_type: str, actor: User | None, details: dict, severity: str = "info"
    ) -> "RecoveryAuditEntry":
        """Create an audit entry for this recovery request."""
        return RecoveryAuditEntry.objects.create(
            recovery_request=self,
            event_type=event_type,
            severity=severity,
            actor_type=(
                "system"
                if actor is None
                else (
                    "admin" if hasattr(actor, "is_staff") and actor.is_staff else "user"
                )
            ),
            actor_id=actor.id if actor else None,
            actor_email=actor.email if actor else None,
            details=details,
        )


class IdentityVerification(models.Model):
    """
    Tracks identity verification steps for recovery requests.

    Supports multiple verification methods:
    - Photo ID (government-issued identification)
    - Video call (live verification by admin)
    - Security questions (questions about account/data)
    - Employment verification (for org users)
    """

    class VerificationType(models.TextChoices):
        PHOTO_ID = "photo_id", "Photo ID"
        VIDEO_CALL = "video_call", "Video Verification Call"
        SECURITY_QUESTIONS = "security_questions", "Security Questions"
        EMPLOYMENT_VERIFICATION = "employment_verification", "Employment Verification"
        SSO_REAUTHENTICATION = "sso_reauth", "SSO Re-authentication"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUBMITTED = "submitted", "Submitted"
        VERIFIED = "verified", "Verified"
        REJECTED = "rejected", "Rejected"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recovery_request = models.ForeignKey(
        RecoveryRequest, on_delete=models.CASCADE, related_name="identity_verifications"
    )
    verification_type = models.CharField(
        max_length=50, choices=VerificationType.choices
    )
    status = models.CharField(
        max_length=20, choices=Status.choices, default=Status.PENDING
    )

    # Document storage (path to encrypted file, not stored in DB)
    document_path = models.CharField(
        max_length=500,
        blank=True,
        help_text="Encrypted storage path for uploaded documents",
    )
    document_type = models.CharField(
        max_length=100,
        blank=True,
        help_text="Type of document (e.g., UK Driving Licence)",
    )

    # Timestamps
    submitted_at = models.DateTimeField(null=True, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)

    # Verification by admin
    verified_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="identity_verifications",
    )
    verification_notes = models.TextField(
        blank=True, help_text="Admin notes on verification"
    )

    # For video calls
    video_call_scheduled_at = models.DateTimeField(null=True, blank=True)
    video_call_duration_minutes = models.IntegerField(null=True, blank=True)
    video_recording_path = models.CharField(
        max_length=500,
        blank=True,
        help_text="Path to encrypted video recording (if enabled)",
    )

    # For security questions
    questions_asked = models.JSONField(
        default=list, blank=True, help_text="List of questions asked"
    )
    correct_answers = models.IntegerField(
        null=True, blank=True, help_text="Number of correct answers"
    )
    total_questions = models.IntegerField(
        null=True, blank=True, help_text="Total questions asked"
    )

    # Metadata
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    # Auto-deletion tracking
    auto_delete_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Documents auto-deleted 30 days after request completion",
    )

    class Meta:
        ordering = ["created_at"]
        indexes = [
            models.Index(fields=["recovery_request", "verification_type"]),
            models.Index(fields=["status"]),
            models.Index(fields=["auto_delete_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.get_verification_type_display()} - {self.get_status_display()}"

    def submit_document(self, document_path: str, document_type: str = "") -> None:
        """Record document submission."""
        self.document_path = document_path
        self.document_type = document_type
        self.submitted_at = timezone.now()
        self.status = self.Status.SUBMITTED
        self.save()

    def verify(self, admin: User, notes: str) -> None:
        """Mark verification as complete."""
        self.verified_by = admin
        self.verification_notes = notes
        self.verified_at = timezone.now()
        self.status = self.Status.VERIFIED
        self.save()

        # Check if all verifications complete and update parent request
        request = self.recovery_request
        if request.is_verification_complete and request.status in [
            RecoveryRequest.Status.PENDING_VERIFICATION,
            RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
        ]:
            request.verification_completed_at = timezone.now()
            request.status = RecoveryRequest.Status.AWAITING_PRIMARY
            request.save()

    def reject(self, admin: User, notes: str) -> None:
        """Reject this verification (user must resubmit)."""
        self.verified_by = admin
        self.verification_notes = notes
        self.verified_at = timezone.now()
        self.status = self.Status.REJECTED
        self.save()

    def schedule_auto_deletion(self) -> None:
        """Schedule document auto-deletion 30 days after request completion."""
        from datetime import timedelta

        if self.recovery_request.completed_at:
            self.auto_delete_at = self.recovery_request.completed_at + timedelta(
                days=30
            )
            self.save(update_fields=["auto_delete_at"])


class RecoveryAuditEntry(models.Model):
    """
    Immutable audit trail for recovery request actions.

    Every action on a recovery request is logged here for:
    - Regulatory compliance (GDPR, NHS IG)
    - Security monitoring and alerting
    - Dispute resolution
    - SIEM integration

    Entries include cryptographic hashes for tamper detection.
    """

    class Severity(models.TextChoices):
        INFO = "info", "Information"
        WARNING = "warning", "Warning"
        CRITICAL = "critical", "Critical"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    recovery_request = models.ForeignKey(
        RecoveryRequest, on_delete=models.CASCADE, related_name="audit_entries"
    )

    # Timestamp (cannot be modified)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)

    # Event details
    event_type = models.CharField(
        max_length=100,
        db_index=True,
        help_text="Type of event (e.g., request_submitted, primary_approval, recovery_executed)",
    )
    severity = models.CharField(
        max_length=20, choices=Severity.choices, default=Severity.INFO
    )

    # Actor information
    actor_type = models.CharField(
        max_length=20,
        help_text="user, admin, or system",
    )
    actor_id = models.IntegerField(null=True, blank=True)
    actor_email = models.EmailField(null=True, blank=True)
    actor_ip = models.GenericIPAddressField(null=True, blank=True)
    actor_user_agent = models.TextField(blank=True)

    # Event details (JSON for flexibility)
    details = models.JSONField(default=dict)

    # Cryptographic integrity
    entry_hash = models.CharField(
        max_length=64,
        blank=True,
        help_text="SHA-256 hash of entry for tamper detection",
    )
    previous_hash = models.CharField(
        max_length=64,
        blank=True,
        help_text="Hash of previous entry in chain",
    )

    # SIEM forwarding status
    forwarded_to_siem = models.BooleanField(default=False)
    forwarded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [
            models.Index(fields=["recovery_request", "-timestamp"]),
            models.Index(fields=["event_type", "-timestamp"]),
            models.Index(fields=["severity", "-timestamp"]),
            models.Index(fields=["actor_id"]),
            models.Index(fields=["forwarded_to_siem"]),
        ]
        # Prevent deletion of audit entries
        verbose_name = "Recovery Audit Entry"
        verbose_name_plural = "Recovery Audit Entries"

    def __str__(self) -> str:
        return f"{self.timestamp} - {self.event_type}"

    def save(self, *args, **kwargs):
        """Generate entry hash on save."""
        if not self.entry_hash:
            self._generate_hash()
        super().save(*args, **kwargs)

    def _generate_hash(self) -> None:
        """Generate SHA-256 hash of entry content."""
        import hashlib
        import json

        # Get previous entry hash
        previous = (
            RecoveryAuditEntry.objects.filter(recovery_request=self.recovery_request)
            .exclude(id=self.id)
            .order_by("-timestamp")
            .first()
        )

        self.previous_hash = previous.entry_hash if previous else ""

        # Create hash of entry content
        content = {
            "recovery_request_id": str(self.recovery_request_id),
            "timestamp": self.timestamp.isoformat() if self.timestamp else "",
            "event_type": self.event_type,
            "severity": self.severity,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "actor_email": self.actor_email,
            "details": self.details,
            "previous_hash": self.previous_hash,
        }

        content_str = json.dumps(content, sort_keys=True)
        self.entry_hash = hashlib.sha256(content_str.encode()).hexdigest()

    def verify_integrity(self) -> bool:
        """Verify this entry hasn't been tampered with."""
        import hashlib
        import json

        content = {
            "recovery_request_id": str(self.recovery_request_id),
            "timestamp": self.timestamp.isoformat() if self.timestamp else "",
            "event_type": self.event_type,
            "severity": self.severity,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "actor_email": self.actor_email,
            "details": self.details,
            "previous_hash": self.previous_hash,
        }

        content_str = json.dumps(content, sort_keys=True)
        computed_hash = hashlib.sha256(content_str.encode()).hexdigest()

        return computed_hash == self.entry_hash

    def to_siem_format(self) -> dict:
        """Format entry for SIEM forwarding (Elasticsearch, Splunk, etc.)."""
        return {
            "@timestamp": self.timestamp.isoformat(),
            "event": {
                "kind": "event",
                "category": ["authentication", "iam"],
                "type": [self.event_type],
                "severity": self.severity,
            },
            "checktick": {
                "recovery_request": {
                    "id": str(self.recovery_request_id),
                    "code": self.recovery_request.request_code,
                    "user_id": self.recovery_request.user_id,
                    "survey_id": self.recovery_request.survey_id,
                },
                "audit_entry": {
                    "id": str(self.id),
                    "event_type": self.event_type,
                    "details": self.details,
                    "entry_hash": self.entry_hash,
                },
            },
            "user": {
                "type": self.actor_type,
                "id": str(self.actor_id) if self.actor_id else None,
                "email": self.actor_email,
            },
            "source": {
                "ip": self.actor_ip,
                "user_agent": self.actor_user_agent,
            },
        }


class PlatformKeyVersion(models.Model):
    """
    Stores versioned Vault components for platform master key.

    The platform master key is split using XOR into two components:
    - Vault component (stored here)
    - Custodian component (stored offline on YubiKeys/paper/USB)

    Platform Master Key = vault_component XOR custodian_component

    Key rotation support:
    - Old versions remain in database for decrypting old surveys
    - Only one version is "active" for new escrows
    - Multiple custodian USB drives needed (one per version) if using Option B rotation
    - For Option A rotation (Shamir share rotation only), one custodian set at a time
    """

    version = models.CharField(
        max_length=20,
        unique=True,
        primary_key=True,
        help_text="Version identifier (e.g., 'v1', 'v2', 'v3')",
    )

    vault_component = models.BinaryField(
        help_text="Vault-stored component of the split platform key (32 bytes). "
        "Useless alone - requires custodian component to reconstruct platform key."
    )

    created_at = models.DateTimeField(
        default=timezone.now,
        help_text="When this version was created",
    )

    activated_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this version became active for new escrows",
    )

    retired_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this version stopped being used for new escrows. "
        "Still needed for decrypting old surveys.",
    )

    shares_last_rotated = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When Shamir shares were last rotated (for Option A: same platform key, new shares)",
    )

    notes = models.TextField(
        blank=True,
        help_text="Administrative notes about this version (e.g., reason for rotation)",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["activated_at"]),
            models.Index(fields=["retired_at"]),
        ]

    def __str__(self) -> str:
        status = (
            "active"
            if self.is_active()
            else "retired" if self.retired_at else "pending"
        )
        return f"Platform Key {self.version} ({status})"

    def is_active(self) -> bool:
        """Check if this version is currently active for new escrows."""
        return self.activated_at is not None and self.retired_at is None

    def needs_share_rotation(self, rotation_policy_days: int = 730) -> bool:
        """
        Check if Shamir shares should be rotated (e.g., every 2 years).

        Args:
            rotation_policy_days: Number of days before rotation recommended

        Returns:
            True if shares haven't been rotated within policy period
        """
        if not self.shares_last_rotated:
            # Never rotated - check against creation date
            if not self.activated_at:
                return False
            elapsed = timezone.now() - self.activated_at
        else:
            elapsed = timezone.now() - self.shares_last_rotated

        from datetime import timedelta

        return elapsed > timedelta(days=rotation_policy_days)

    @classmethod
    def get_active_version(cls):
        """Get the currently active platform key version for new escrows."""
        return cls.objects.filter(
            activated_at__isnull=False, retired_at__isnull=True
        ).first()

    @classmethod
    def get_version(cls, version_id: str):
        """Retrieve a specific version for decryption."""
        return cls.objects.get(version=version_id)

    def activate(self) -> None:
        """
        Activate this version for new escrows.
        Retires any currently active version.
        """
        # Retire currently active version
        current_active = self.get_active_version()
        if current_active and current_active.version != self.version:
            current_active.retired_at = timezone.now()
            current_active.save()

        # Activate this version
        if not self.activated_at:
            self.activated_at = timezone.now()
            self.save()

    def retire(self) -> None:
        """Retire this version (stop using for new escrows)."""
        if not self.retired_at:
            self.retired_at = timezone.now()
            self.save()


class UserSurveyKEKEscrow(models.Model):
    """
    Database metadata for user survey KEK escrows stored in Vault.

    The actual encrypted KEK is stored in HashiCorp Vault. This model
    tracks metadata including which platform key version was used,
    enabling correct version lookup during recovery.

    Recovery flow:
    1. Query this model to get platform_key_version
    2. Fetch corresponding PlatformKeyVersion.vault_component
    3. Admin provides custodian component (from YubiKeys/USB)
    4. Reconstruct platform key = vault_component XOR custodian_component
    5. Decrypt user's KEK from Vault using platform key
    """

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="survey_kek_escrows",
        help_text="User whose survey KEK is escrowed",
    )

    survey = models.ForeignKey(
        Survey,
        on_delete=models.CASCADE,
        related_name="kek_escrows",
        help_text="Survey whose KEK is escrowed",
    )

    platform_key_version = models.ForeignKey(
        PlatformKeyVersion,
        on_delete=models.PROTECT,  # Cannot delete version while escrows exist
        related_name="escrows",
        help_text="Which platform key version was used to encrypt this KEK",
    )

    vault_path = models.CharField(
        max_length=500,
        unique=True,
        help_text="Path in Vault where encrypted KEK is stored",
    )

    escrowed_at = models.DateTimeField(
        auto_now_add=True,
        help_text="When the KEK was escrowed",
    )

    email_encrypted = models.BooleanField(
        default=True,
        help_text="Whether user's email was encrypted in Vault for verification",
    )

    # Recovery tracking
    recovered_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of times this KEK has been recovered (audit trail)",
    )

    last_recovered_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When this KEK was last recovered",
    )

    last_recovered_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recovered_keks",
        help_text="Admin who last recovered this KEK",
    )

    class Meta:
        unique_together = [["user", "survey"]]
        ordering = ["-escrowed_at"]
        indexes = [
            models.Index(fields=["user", "-escrowed_at"]),
            models.Index(fields=["survey", "-escrowed_at"]),
            models.Index(fields=["platform_key_version", "-escrowed_at"]),
            models.Index(fields=["vault_path"]),
        ]
        verbose_name = "User Survey KEK Escrow"
        verbose_name_plural = "User Survey KEK Escrows"

    def __str__(self) -> str:
        return f"Escrow: User {self.user_id} / Survey {self.survey_id} (Platform Key {self.platform_key_version.version})"

    def record_recovery(self, admin: User) -> None:
        """Record a recovery operation for audit purposes."""
        self.recovered_count += 1
        self.last_recovered_at = timezone.now()
        self.last_recovered_by = admin
        self.save()
