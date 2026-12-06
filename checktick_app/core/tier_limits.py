"""Centralized account tier limits and enforcement.

This module provides a single source of truth for all tier-based feature limits.
Adjust thresholds here to change limits across the entire application.
"""

from dataclasses import dataclass
from typing import Any

from django.conf import settings


def _tier_price_pounds(tier: str) -> str:
    """Return the inc-VAT monthly price for a tier as a pound string (e.g. '£24').

    Reads from the central pricing helper so messages stay in sync with
    ``VAT_RATE`` and ``BASE_SEAT_PRICE_EX_VAT``.
    """
    from checktick_app.core.pricing import get_tier_amounts

    amount = get_tier_amounts(tier)["amount"]
    if amount <= 0:
        return "£?"
    pounds = amount / 100
    return f"£{int(pounds)}" if pounds == int(pounds) else f"£{pounds:.2f}"


@dataclass
class TierLimits:
    """Limits for a specific account tier."""

    # Survey limits
    max_surveys: int | None  # None = unlimited

    # Collaboration limits
    can_add_editors: bool
    can_add_viewers: bool
    max_collaborators_per_survey: int | None  # None = unlimited

    # Team features
    can_create_teams: bool
    max_team_members: int | None  # None = unlimited, only for team tiers

    # Organization features
    can_create_organizations: bool
    can_create_sub_organizations: bool
    max_organization_members: int | None  # None = unlimited

    # Branding and customization
    can_customize_branding: bool
    can_use_custom_domain: bool
    can_white_label: bool

    # Advanced features
    can_use_api: bool
    can_export_data: bool
    can_use_webhooks: bool

    # Patient data and encryption
    can_collect_patient_data: bool  # FREE tier cannot collect patient data

    # Datasets
    can_create_datasets: bool  # FREE tier cannot create custom datasets

    # Survey layouts (see docs/survey-layouts.md). Free tier is restricted
    # to linear; all paid tiers get every layout. The list contains
    # Survey.Layout values ("linear", "section_menu", "rct", "guided",
    # "staged", "matrix", "delphi", "diary").
    allowed_layouts: list[str]

    # Support level
    support_level: str  # "community", "email", "priority"


# Define limits for each tier - SINGLE SOURCE OF TRUTH
# Note: Self-hosted instances (SELF_HOSTED=True) automatically get Enterprise features
# but without billing requirements. Enterprise tier is for managed hosting customers.
TIER_LIMITS_CONFIG = {
    "free": TierLimits(
        max_surveys=3,
        can_add_editors=False,
        can_add_viewers=False,
        max_collaborators_per_survey=0,
        can_create_teams=False,
        max_team_members=None,
        can_create_organizations=False,
        can_create_sub_organizations=False,
        max_organization_members=None,
        can_customize_branding=False,
        can_use_custom_domain=False,
        can_white_label=False,
        can_use_api=True,  # Basic API access for all
        can_export_data=True,  # Can export own data
        can_use_webhooks=False,
        can_collect_patient_data=False,  # FREE tier cannot use patient_details_encrypted templates (but all surveys are encrypted)
        can_create_datasets=False,  # FREE tier cannot create custom datasets
        allowed_layouts=["linear"],  # Free tier: linear only
        support_level="community",
    ),
    "project": TierLimits(
        # Project pass: £49 one-off for 6 months. One designated premium
        # survey (Survey.is_project_premium) may use patient-data templates
        # and any layout; the owner's other surveys follow free-tier rules.
        # The per-survey fence is enforced in check_patient_data_permission /
        # check_layout_permission via the optional ``survey`` argument.
        max_surveys=4,  # 1 premium + the free tier's 3
        can_add_editors=False,
        can_add_viewers=False,
        max_collaborators_per_survey=0,
        can_create_teams=False,
        max_team_members=None,
        can_create_organizations=False,
        can_create_sub_organizations=False,
        max_organization_members=None,
        can_customize_branding=False,
        can_use_custom_domain=False,
        can_white_label=False,
        can_use_api=True,  # Basic API access (same as free)
        can_export_data=True,
        can_use_webhooks=False,
        can_collect_patient_data=True,  # premium survey only (per-survey gate)
        can_create_datasets=False,
        allowed_layouts=[
            "linear",
            "section_menu",
            "rct",
            "guided",
            "staged",
            "matrix",
            "delphi",
            "diary",
        ],  # premium survey only (per-survey gate)
        support_level="email",
    ),
    "pro": TierLimits(
        max_surveys=None,  # Unlimited
        can_add_editors=True,
        can_add_viewers=False,
        max_collaborators_per_survey=10,
        can_create_teams=False,
        max_team_members=None,
        can_create_organizations=False,
        can_create_sub_organizations=False,
        max_organization_members=None,
        can_customize_branding=False,
        can_use_custom_domain=False,
        can_white_label=False,
        can_use_api=True,
        can_export_data=True,
        can_use_webhooks=False,
        can_collect_patient_data=True,
        can_create_datasets=True,
        allowed_layouts=[
            "linear",
            "section_menu",
            "rct",
            "guided",
            "staged",
            "matrix",
            "delphi",
            "diary",
        ],
        support_level="email",
    ),
    "team_small": TierLimits(
        max_surveys=50,
        can_add_editors=True,
        can_add_viewers=True,
        max_collaborators_per_survey=None,  # Unlimited within team
        can_create_teams=True,
        max_team_members=5,
        can_create_organizations=False,
        can_create_sub_organizations=False,
        max_organization_members=None,
        can_customize_branding=False,
        can_use_custom_domain=False,
        can_white_label=False,
        can_use_api=True,
        can_export_data=True,
        can_use_webhooks=False,
        can_collect_patient_data=True,
        can_create_datasets=True,
        allowed_layouts=[
            "linear",
            "section_menu",
            "rct",
            "guided",
            "staged",
            "matrix",
            "delphi",
            "diary",
        ],
        support_level="email",
    ),
    "team_medium": TierLimits(
        max_surveys=50,
        can_add_editors=True,
        can_add_viewers=True,
        max_collaborators_per_survey=None,  # Unlimited within team
        can_create_teams=True,
        max_team_members=10,
        can_create_organizations=False,
        can_create_sub_organizations=False,
        max_organization_members=None,
        can_customize_branding=False,
        can_use_custom_domain=False,
        can_white_label=False,
        can_use_api=True,
        can_export_data=True,
        can_use_webhooks=False,
        can_collect_patient_data=True,
        can_create_datasets=True,
        allowed_layouts=[
            "linear",
            "section_menu",
            "rct",
            "guided",
            "staged",
            "matrix",
            "delphi",
            "diary",
        ],
        support_level="email",
    ),
    "team_large": TierLimits(
        max_surveys=50,
        can_add_editors=True,
        can_add_viewers=True,
        max_collaborators_per_survey=None,  # Unlimited within team
        can_create_teams=True,
        max_team_members=20,
        can_create_organizations=False,
        can_create_sub_organizations=False,
        max_organization_members=None,
        can_customize_branding=False,
        can_use_custom_domain=False,
        can_white_label=False,
        can_use_api=True,
        can_export_data=True,
        can_use_webhooks=False,
        can_collect_patient_data=True,
        can_create_datasets=True,
        allowed_layouts=[
            "linear",
            "section_menu",
            "rct",
            "guided",
            "staged",
            "matrix",
            "delphi",
            "diary",
        ],
        support_level="email",
    ),
    "organization": TierLimits(
        max_surveys=None,  # Unlimited
        can_add_editors=True,
        can_add_viewers=True,
        max_collaborators_per_survey=None,  # Unlimited
        can_create_teams=True,
        max_team_members=None,  # Unlimited for org-hosted teams
        can_create_organizations=True,
        can_create_sub_organizations=False,
        max_organization_members=None,  # Unlimited
        can_customize_branding=False,
        can_use_custom_domain=False,
        can_white_label=False,
        can_use_api=True,
        can_export_data=True,
        can_use_webhooks=True,
        can_collect_patient_data=True,
        can_create_datasets=True,
        allowed_layouts=[
            "linear",
            "section_menu",
            "rct",
            "guided",
            "staged",
            "matrix",
            "delphi",
            "diary",
        ],
        support_level="email",
    ),
    "enterprise": TierLimits(
        # Enterprise: Managed hosting by CheckTick with dedicated infrastructure
        # Billed separately, custom pricing (£200+/month)
        # NOT the same as self-hosted (which is free)
        max_surveys=None,  # Unlimited
        can_add_editors=True,
        can_add_viewers=True,
        max_collaborators_per_survey=None,  # Unlimited
        can_create_teams=True,
        max_team_members=None,  # Unlimited
        can_create_organizations=True,
        can_create_sub_organizations=True,
        max_organization_members=None,  # Unlimited
        can_customize_branding=True,
        can_use_custom_domain=True,
        can_white_label=True,
        can_use_api=True,
        can_export_data=True,
        can_use_webhooks=True,
        can_collect_patient_data=True,
        can_create_datasets=True,
        allowed_layouts=[
            "linear",
            "section_menu",
            "rct",
            "guided",
            "staged",
            "matrix",
            "delphi",
            "diary",
        ],
        support_level="priority",
    ),
}


def get_tier_limits(tier: str) -> TierLimits:
    """Get limits for a specific tier.

    Args:
        tier: Account tier name (free, pro, team_small, team_medium, team_large, organization, enterprise)

    Returns:
        TierLimits object with all limits for the tier
    """
    # In self-hosted mode, everyone gets enterprise limits
    if getattr(settings, "SELF_HOSTED", False):
        return TIER_LIMITS_CONFIG["enterprise"]

    return TIER_LIMITS_CONFIG.get(tier.lower(), TIER_LIMITS_CONFIG["free"])


def check_survey_creation_limit(user) -> tuple[bool, str]:
    """Check if user can create another survey.

    Args:
        user: User object with profile

    Returns:
        (can_create, reason) - Boolean and error message if limit reached
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    # Refresh profile from database to ensure we have latest tier
    user.profile.refresh_from_db()

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    # No limit
    if limits.max_surveys is None:
        return True, ""

    # Check current count
    from checktick_app.surveys.models import Survey

    survey_count = Survey.objects.filter(owner=user, is_original=True).count()

    if survey_count >= limits.max_surveys:
        # Customize message based on current tier
        if effective_tier == "free":
            upgrade_msg = (
                f"Upgrade to Pro ({_tier_price_pounds('pro')}/mo) for unlimited "
                f"surveys or Team Small ({_tier_price_pounds('team_small')}/mo) "
                "for team collaboration."
            )
        elif effective_tier.startswith("team_"):
            upgrade_msg = "Upgrade to Organisation tier for unlimited surveys."
        else:
            upgrade_msg = "Upgrade to Pro for unlimited surveys."

        return False, (
            f"You've reached the limit of {limits.max_surveys} surveys for your "
            f"{effective_tier.replace('_', ' ').title()} tier. {upgrade_msg}"
        )

    return True, ""


def check_collaboration_limit(
    user, collaboration_type: str = "editor"
) -> tuple[bool, str]:
    """Check if user can add a collaborator of the specified type.

    Args:
        user: User object with profile
        collaboration_type: "editor" or "viewer"

    Returns:
        (can_add, reason) - Boolean and error message if not allowed
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    # Refresh profile from database to ensure we have latest tier
    user.profile.refresh_from_db()

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if collaboration_type == "editor":
        if not limits.can_add_editors:
            return False, (
                "Adding editors requires Pro tier or higher. "
                "Upgrade to enable team collaboration."
            )
    elif collaboration_type == "viewer":
        if not limits.can_add_viewers:
            return False, (
                "Adding viewers requires Organization tier. "
                "Pro tier supports editors only."
            )

    return True, ""


def check_collaborators_per_survey_limit(
    survey, additional_count: int = 1
) -> tuple[bool, str]:
    """Check if survey can have more collaborators added.

    Args:
        survey: Survey object
        additional_count: Number of collaborators to add

    Returns:
        (can_add, reason) - Boolean and error message if limit reached
    """
    if not hasattr(survey.owner, "profile"):
        return False, "Survey owner profile not found"

    # Refresh profile from database to ensure we have latest tier
    survey.owner.profile.refresh_from_db()

    effective_tier = survey.owner.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    # No limit
    if limits.max_collaborators_per_survey is None:
        return True, ""

    # Count current collaborators
    from checktick_app.surveys.models import SurveyMembership

    current_count = SurveyMembership.objects.filter(survey=survey).count()

    if current_count + additional_count > limits.max_collaborators_per_survey:
        return False, (
            f"Survey has reached the limit of {limits.max_collaborators_per_survey} "
            f"collaborators for {effective_tier.title()} tier. "
            f"Upgrade to Organisation for unlimited collaboration."
        )

    return True, ""


def check_branding_permission(user) -> tuple[bool, str]:
    """Check if user can customize platform branding.

    Args:
        user: User object with profile

    Returns:
        (can_customize, reason) - Boolean and error message if not allowed
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if not limits.can_customize_branding:
        return False, (
            "Custom branding requires Enterprise tier. "
            "Contact us for Enterprise pricing."
        )

    return True, ""


def check_sub_organization_permission(user) -> tuple[bool, str]:
    """Check if user can create sub-organizations.

    Args:
        user: User object with profile

    Returns:
        (can_create, reason) - Boolean and error message if not allowed
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if not limits.can_create_sub_organizations:
        return False, (
            "Sub-organizations require Enterprise tier. "
            "Contact us for Enterprise pricing."
        )

    return True, ""


def check_webhook_permission(user) -> tuple[bool, str]:
    """Check if user can use webhooks.

    Args:
        user: User object with profile

    Returns:
        (can_use, reason) - Boolean and error message if not allowed
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if not limits.can_use_webhooks:
        return False, (
            "Webhooks require Organisation tier or higher. "
            "Upgrade to enable webhook integrations."
        )

    return True, ""


def _is_project_premium_survey(user, survey) -> bool:
    """True if ``survey`` is (or becomes) the user's Project premium survey.

    For an active Project pass with no designated premium survey yet, the
    first survey the owner uses a premium feature on (patient-data template,
    non-linear layout, address lookup) is auto-designated. This avoids a
    separate designation UI while keeping exactly one premium survey per
    account. Returns False for non-project tiers or lapsed passes.
    """
    if survey is None:
        return False
    from checktick_app.surveys.models import Survey

    profile = user.profile
    if profile.get_effective_tier() != "project":
        return False
    if not profile.has_active_project_pass:
        return False
    if survey.is_project_premium and survey.owner_id == user.id:
        return True
    if Survey.objects.filter(owner=user, is_project_premium=True).exists():
        return False
    # Auto-designate the first survey a premium feature is used on.
    survey.is_project_premium = True
    survey.save(update_fields=["is_project_premium"])
    return True


def check_patient_data_permission(user, survey=None) -> tuple[bool, str]:
    """Check if user can collect patient data in surveys.

    Args:
        user: User object with profile
        survey: Optional Survey the template would be added to. Required for
            Project tier accounts, whose single premium survey is the only
            one allowed to collect patient data.

    Returns:
        (can_collect, reason) - Boolean and error message if not allowed

    Note:
        "Patient data collection" means using the patient_details_encrypted template
        for NHS numbers, clinical data, etc. This is restricted to paid tiers.

        However, ALL surveys (including FREE tier) are encrypted - this just controls
        whether you can use the special patient data templates that trigger
        whole-response encryption.
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if not limits.can_collect_patient_data:
        return False, (
            "Collecting patient data (NHS numbers, clinical information) requires a paid subscription. "
            f"Upgrade to Pro ({_tier_price_pounds('pro')}/mo) or higher. Note: All surveys are encrypted, this only controls "
            "access to specialized patient data templates."
        )

    if effective_tier == "project" and not _is_project_premium_survey(user, survey):
        return False, (
            "Your Project pass covers patient-data collection on your single "
            "premium survey only. Upgrade to Pro "
            f"({_tier_price_pounds('pro')}/mo) to collect patient data on "
            "every survey."
        )

    return True, ""


def check_layout_permission(user, layout: str, survey=None) -> tuple[bool, str]:
    """Check if user's tier allows a specific survey layout.

    Args:
        user: User object with profile
        layout: Survey.Layout value ("linear", "section_menu", "rct",
            "guided", "staged", "matrix", "delphi", "diary")
        survey: Optional Survey the layout would be applied to. Required for
            Project tier accounts, whose single premium survey is the only
            one allowed to use non-linear layouts.

    Returns:
        (can_use, reason) - Boolean and error message if not allowed
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if layout not in limits.allowed_layouts:
        return False, (
            f"The {layout.replace('_', ' ').title()} layout requires a paid subscription. "
            f"Upgrade to Pro ({_tier_price_pounds('pro')}/mo) or higher "
            "to use advanced survey layouts."
        )

    if effective_tier == "project" and layout != "linear":
        if not _is_project_premium_survey(user, survey):
            return False, (
                "Your Project pass covers advanced layouts on your single "
                "premium survey only. Upgrade to Pro "
                f"({_tier_price_pounds('pro')}/mo) to use every layout on "
                "every survey."
            )

    return True, ""


def get_allowed_layouts(user, survey=None) -> list[str]:
    """Return the list of layout names the user's tier allows.

    Convenience wrapper for templates. For Project tier accounts the full
    set is only returned when ``survey`` is the account's premium survey;
    otherwise linear only.
    """
    if not hasattr(user, "profile"):
        return ["linear"]
    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)
    if effective_tier == "project" and not _is_project_premium_survey(user, survey):
        return ["linear"]
    return limits.allowed_layouts


def check_address_lookup_permission(user, survey=None) -> tuple[bool, str]:
    """Check if the survey owner's tier allows postcode address lookup.

    Address lookup uses the charged OS Places API, so it is gated to paid
    tiers. Project tier accounts may use it only on their premium survey.

    Args:
        user: The survey owner (not the respondent).
        survey: Optional Survey the lookup would run against.

    Returns:
        (allowed, reason) - Boolean and error message if not allowed.
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if effective_tier == "project":
        if _is_project_premium_survey(user, survey):
            return True, ""
        return False, (
            "Address lookup is available on your Project premium survey only. "
            f"Upgrade to Pro ({_tier_price_pounds('pro')}/mo) to use it on "
            "every survey."
        )

    if not limits.can_collect_patient_data:
        # Free tier (and any tier without paid features) does not include
        # the charged OS Places lookup.
        return False, (
            "Address lookup requires a paid subscription. "
            f"Upgrade to Pro ({_tier_price_pounds('pro')}/mo) or higher. "
            "Respondents can still enter addresses manually."
        )

    return True, ""


def check_dataset_creation_permission(user) -> tuple[bool, str]:
    """Check if user's tier allows creating custom datasets.

    Args:
        user: User object with profile

    Returns:
        (can_create, reason) - Boolean and error message if not allowed

    Note:
        This is the tier gate only. Role-based rules (org VIEWER /
        DATA_CUSTODIAN cannot create datasets) are enforced separately in
        ``surveys.permissions.can_create_datasets``.

        Existing datasets created before a downgrade remain active and usable
        in surveys; their owners can still view and delete them, but cannot
        create new datasets or edit existing ones until they upgrade.
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if not limits.can_create_datasets:
        return False, (
            "Creating custom datasets requires a paid subscription. "
            f"Upgrade to Pro ({_tier_price_pounds('pro')}/mo) or higher. "
            "Any datasets you already created remain usable in your surveys."
        )

    return True, ""


def get_feature_availability(user) -> dict[str, Any]:
    """Get complete feature availability for a user.

    Useful for displaying in UI (account settings, upgrade prompts, etc.)

    Args:
        user: User object with profile

    Returns:
        Dictionary with all feature availability and limits
    """
    if not hasattr(user, "profile"):
        return {}

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    # Count current usage
    from checktick_app.surveys.models import Survey

    survey_count = Survey.objects.filter(owner=user, is_original=True).count()

    return {
        "tier": effective_tier,
        "tier_display": effective_tier.title(),
        "is_self_hosted": getattr(settings, "SELF_HOSTED", False),
        "surveys": {
            "current": survey_count,
            "limit": limits.max_surveys,
            "unlimited": limits.max_surveys is None,
            "remaining": (
                limits.max_surveys - survey_count
                if limits.max_surveys is not None
                else None
            ),
        },
        "collaboration": {
            "can_add_editors": limits.can_add_editors,
            "can_add_viewers": limits.can_add_viewers,
            "max_per_survey": limits.max_collaborators_per_survey,
            "unlimited_per_survey": limits.max_collaborators_per_survey is None,
        },
        "teams": {
            "can_create": limits.can_create_teams,
            "max_members": limits.max_team_members,
            "unlimited_members": limits.max_team_members is None,
        },
        "organizations": {
            "can_create": limits.can_create_organizations,
            "can_create_sub_organizations": limits.can_create_sub_organizations,
        },
        "branding": {
            "can_customize": limits.can_customize_branding,
            "can_use_custom_domain": limits.can_use_custom_domain,
            "can_white_label": limits.can_white_label,
        },
        "advanced": {
            "can_use_api": limits.can_use_api,
            "can_export_data": limits.can_export_data,
            "can_use_webhooks": limits.can_use_webhooks,
        },
        "patient_data": {
            "can_collect": limits.can_collect_patient_data,
        },
        "datasets": {
            "can_create": limits.can_create_datasets,
        },
        "layouts": {
            "allowed": limits.allowed_layouts,
            "linear_only": limits.allowed_layouts == ["linear"],
        },
        "support": {
            "level": limits.support_level,
        },
    }


def check_team_creation_permission(user) -> tuple[bool, str]:
    """Check if user can create a team.

    Args:
        user: User object with profile

    Returns:
        (can_create, reason) - Boolean and error message if not allowed
    """
    if not hasattr(user, "profile"):
        return False, "User profile not found"

    effective_tier = user.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    if not limits.can_create_teams:
        return False, (
            "Creating teams requires Team tier or higher. "
            f"Upgrade to Team Small ({_tier_price_pounds('team_small')}/mo) to enable team collaboration."
        )

    return True, ""


def check_team_member_limit(team, additional_count: int = 1) -> tuple[bool, str]:
    """Check if team can have more members added.

    Args:
        team: Team object
        additional_count: Number of members to add

    Returns:
        (can_add, reason) - Boolean and error message if limit reached
    """
    if not hasattr(team.owner, "profile"):
        return False, "Team owner profile not found"

    # Refresh profile from database to ensure we have latest tier
    team.owner.profile.refresh_from_db()

    effective_tier = team.owner.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    # No limit (org-hosted teams or enterprise)
    if limits.max_team_members is None:
        return True, ""

    # Count current members
    from checktick_app.surveys.models import TeamMembership

    current_count = TeamMembership.objects.filter(team=team).count()

    if current_count + additional_count > limits.max_team_members:
        return False, (
            f"Team has reached the limit of {limits.max_team_members} "
            f"members for {effective_tier.replace('_', ' ').title()} tier. "
            f"Upgrade to a larger team size or Organization tier for unlimited members."
        )

    return True, ""


def check_team_survey_limit(team) -> tuple[bool, str]:
    """Check if team can create another survey.

    Args:
        team: Team object

    Returns:
        (can_create, reason) - Boolean and error message if limit reached
    """
    if not hasattr(team.owner, "profile"):
        return False, "Team owner profile not found"

    # Refresh profile from database to ensure we have latest tier
    team.owner.profile.refresh_from_db()

    effective_tier = team.owner.profile.get_effective_tier()
    limits = get_tier_limits(effective_tier)

    # No limit (organisation or enterprise)
    if limits.max_surveys is None:
        return True, ""

    # Count current team surveys
    from checktick_app.surveys.models import Survey

    survey_count = Survey.objects.filter(team=team, is_original=True).count()

    if survey_count >= team.max_surveys:
        return False, (
            f"Team has reached the limit of {team.max_surveys} surveys. "
            f"Upgrade to Organisation tier for unlimited surveys."
        )

    return True, ""
