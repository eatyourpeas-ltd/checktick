from decimal import Decimal
import logging
import os

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, views as auth_views
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.template.loader import render_to_string
from django.utils import timezone, translation
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from django_ratelimit.core import is_ratelimited
from django_ratelimit.decorators import ratelimit

from checktick_app.surveys.models import (
    Organization,
    OrganizationMembership,
    QuestionGroup,
    Survey,
    SurveyAccessToken,
    SurveyMembership,
    SurveyResponse,
    TeamMembership,
)

from .captcha import verify_captcha
from .email_confirmation import EmailConfirmationManager
from .forms import (
    BrandingConfigForm,
    SignupForm,
    UserEmailPreferencesForm,
    UserLanguagePreferenceForm,
)
from .models import UserLanguagePreference

logger = logging.getLogger(__name__)

try:
    from .models import SiteBranding, UserEmailPreferences
except ImportError:
    SiteBranding = None
    UserEmailPreferences = None

try:
    from .theme_utils import (
        _sanitize_css_value,
        normalize_daisyui_builder_css,
        sanitize_font_family,
    )
except ImportError:

    def normalize_daisyui_builder_css(s: str) -> str:
        """No-op fallback if theme utils or migrations are unavailable."""
        return s

    def _sanitize_css_value(s: str) -> str:  # type: ignore[misc]
        return s.replace("<", "").replace(">", "").replace("{", "").replace("}", "")

    def sanitize_font_family(val: str) -> str:  # type: ignore[misc]
        import re as _re

        val = val.replace("{", "").replace("}", "").replace(";", "")
        val = _re.sub(r"url\s*\([^)]*\)?", "", val, flags=_re.IGNORECASE)
        val = _re.sub(r"https?://\S*", "", val, flags=_re.IGNORECASE)
        return val


try:
    from .themes import DARK_THEMES, LIGHT_THEMES, generate_theme_css_for_brand
except ImportError:
    LIGHT_THEMES = []
    DARK_THEMES = []
    generate_theme_css_for_brand = None


# Django's session key for storing language preference
LANGUAGE_SESSION_KEY = "_language"


PUBLIC_PROMOTION_TIERS = [
    "free",
    "pro",
    "team_small",
    "team_medium",
    "team_large",
]


def _format_promotion_value(value: Decimal) -> str:
    value = value.quantize(Decimal("0.01"))
    if value == value.to_integral_value():
        return str(int(value))
    return f"{value:.2f}"


def _to_pounds(pence: int) -> str:
    pounds = pence / 100
    return f"£{int(pounds)}" if pounds == int(pounds) else f"£{pounds:.2f}"


def _apply_promotion_to_amount(promotion, amount_pence: int) -> int | None:
    """Apply a price-bearing promotion effect to an amount in pence.

    Mirrors the checkout maths in promotion_resolver._apply_effect so the
    displayed discounted price matches what will actually be charged.
    Returns None for effects without a price (for example tier overrides).
    """
    if promotion.effect_type == "percent_discount":
        ratio = max(
            Decimal("0"), min(Decimal("100"), promotion.effect_value)
        ) / Decimal("100")
        discount = int(Decimal(amount_pence) * ratio)
        return max(0, amount_pence - discount)
    if promotion.effect_type == "fixed_discount":
        discount = int((promotion.effect_value * Decimal("100")).quantize(Decimal("1")))
        return max(0, amount_pence - max(0, discount))
    if promotion.effect_type == "set_price":
        return max(
            0, int((promotion.effect_value * Decimal("100")).quantize(Decimal("1")))
        )
    return None


def _months_remaining(ends_at, now) -> int | None:
    """Whole calendar months between now and ends_at (None if open-ended)."""
    if not ends_at:
        return None
    months = (ends_at.year - now.year) * 12 + (ends_at.month - now.month)
    if ends_at.day < now.day:
        months -= 1
    return max(0, months)


def _promotion_short_text(promotion) -> str:
    effect_type = promotion.effect_type
    value_text = _format_promotion_value(promotion.effect_value)

    if effect_type == "percent_discount":
        return f"{value_text}% off"
    if effect_type == "fixed_discount":
        return f"£{value_text} off"
    if effect_type == "set_price":
        return f"Now £{value_text}/month"
    if effect_type == "tier_override" and promotion.effect_tier:
        return f"Upgrade to {promotion.get_effect_tier_display()}"
    return "Limited-time offer"


def _select_best_promotion(promotions, specificity: int):
    if not promotions:
        return None
    return sorted(
        promotions,
        key=lambda p: (
            -specificity,
            p.priority,
            -p.created_at.timestamp(),
        ),
    )[0]


def _get_public_pricing_context() -> dict:
    from checktick_app.core.models import PricingOverride, Promotion
    from checktick_app.core.pricing import get_effective_tiers

    effective_tiers = PricingOverride.get_effective_tiers()
    effective_tiers_annual = get_effective_tiers(billing_cycle="annual")

    tier_display = {
        key: _to_pounds(cfg["amount"])
        for key, cfg in effective_tiers.items()
        if cfg.get("amount", 0) > 0
    }
    tier_pounds = {key: cfg["amount"] // 100 for key, cfg in effective_tiers.items()}

    # Annual prices for the monthly/annual toggle on the pricing page.
    tier_display_annual = {
        key: _to_pounds(cfg["amount"])
        for key, cfg in effective_tiers_annual.items()
        if cfg.get("amount", 0) > 0
    }
    tier_pounds_annual = {
        key: cfg["amount"] // 100 for key, cfg in effective_tiers_annual.items()
    }

    # Project pass value signpost: how much cheaper the £49 one-off pass is
    # than 6 months of Pro at the effective (override-aware) prices, inc VAT.
    # Computed here so it stays in sync with VAT_RATE and PricingOverrides.
    project_saving_percent = None
    project_amount = effective_tiers.get("project", {}).get("amount", 0)
    pro_six_month_amount = effective_tiers.get("pro", {}).get("amount", 0) * 6
    if project_amount > 0 and pro_six_month_amount > project_amount:
        project_saving_percent = round(
            (1 - project_amount / pro_six_month_amount) * 100
        )

    now = timezone.now()
    promotions_qs = (
        Promotion.objects.filter(is_active=True)
        .filter(scope_type__in=[Promotion.ScopeType.PLATFORM, Promotion.ScopeType.TIER])
        .filter(Q(starts_at__isnull=True) | Q(starts_at__lte=now))
        .filter(Q(ends_at__isnull=True) | Q(ends_at__gte=now))
    )

    platform_promotion = _select_best_promotion(
        [p for p in promotions_qs if p.scope_type == Promotion.ScopeType.PLATFORM],
        specificity=1,
    )

    tier_promotion_lookup = {}
    for tier in PUBLIC_PROMOTION_TIERS:
        tier_promotions = [
            p
            for p in promotions_qs
            if p.scope_type == Promotion.ScopeType.TIER and p.target_tier == tier
        ]
        tier_promotion_lookup[tier] = _select_best_promotion(
            tier_promotions,
            specificity=2,
        )

    promotions_by_tier = {}
    promotion_summaries = []
    seen_promotions = set()
    for tier in PUBLIC_PROMOTION_TIERS:
        promotion = tier_promotion_lookup.get(tier) or platform_promotion
        if promotion is None or tier == "free":
            # Free is free: a discount carries no price change there, so the
            # public pricing/signup pages never display a promotion against it.
            promotions_by_tier[tier] = None
            continue

        base_monthly = effective_tiers.get(tier, {}).get("amount", 0)
        base_annual = effective_tiers_annual.get(tier, {}).get("amount", 0)
        discounted_monthly = _apply_promotion_to_amount(promotion, base_monthly)
        discounted_annual = _apply_promotion_to_amount(promotion, base_annual)
        pricing = None
        if discounted_monthly is not None:
            months_left = _months_remaining(promotion.ends_at, now)
            if months_left is None:
                months_text = ""
            elif months_left == 0:
                months_text = "ends soon"
            else:
                months_text = f"{months_left} mth{'s' if months_left != 1 else ''} left"
            pricing = {
                "monthly": {
                    "original": _to_pounds(base_monthly),
                    "discounted": _to_pounds(discounted_monthly),
                },
                "annual": {
                    "original": _to_pounds(base_annual),
                    "discounted": _to_pounds(discounted_annual),
                },
                "months_left": months_left,
            }
            short_text = _promotion_short_text(promotion)
            promo_note = f"{short_text} · {months_text}" if months_text else short_text
        else:
            promo_note = _promotion_short_text(promotion)

        info = {
            "id": promotion.id,
            "name": promotion.name,
            "short_text": _promotion_short_text(promotion),
            "promo_note": promo_note,
            "pricing": pricing,
            "ends_at": promotion.ends_at,
            "scope_type": promotion.scope_type,
        }
        promotions_by_tier[tier] = info

        if promotion.id not in seen_promotions:
            seen_promotions.add(promotion.id)
            promotion_summaries.append(info)

    homepage_promotion = promotion_summaries[0] if promotion_summaries else None

    return {
        "subscription_tiers": effective_tiers,
        "tier_display": tier_display,
        "tier_pounds": tier_pounds,
        "tier_display_annual": tier_display_annual,
        "tier_pounds_annual": tier_pounds_annual,
        "annual_discount_percent": float(
            getattr(settings, "ANNUAL_DISCOUNT_PERCENT", 20)
        ),
        "promotions_by_tier": promotions_by_tier,
        "active_public_promotions": promotion_summaries,
        "homepage_promotion": homepage_promotion,
        "project_saving_percent": project_saving_percent,
    }


def platform_favicon(request):
    """Serve the platform icon as a standalone SVG favicon.

    Renders the same components/icons/checktick.html component used inline
    across the UI, so the browser tab icon can never drift from the platform
    icon. Respondent survey pages fall back to this when the survey has no
    icon (survey.style.icon_url) and no brand icon (brand.icon_url) is
    configured.
    """
    svg = render_to_string("components/icons/checktick.html")
    resp = HttpResponse(svg, content_type="image/svg+xml")
    # The icon can change with component/branding updates; cache for an hour.
    resp["Cache-Control"] = "public, max-age=3600"
    return resp


def home(request):
    context = _get_public_pricing_context()

    # Show email confirmation notice to authenticated users with unconfirmed
    # email. OIDC users are exempt: their provider verified the email (the
    # email_confirmed_required decorator exempts them too) and they have no
    # confirmation link to click, so prompting them is noise. The OIDC backend
    # syncs profile.email_confirmed at login; the oidc check here also covers
    # sessions that predate that sync.
    user_oidc_verified = (
        hasattr(request.user, "oidc") and request.user.oidc.email_verified
    )
    if (
        request.user.is_authenticated
        and not request.user.profile.email_confirmed
        and not user_oidc_verified
    ):
        # Add context variable so template can show resend option
        context["show_email_confirmation_notice"] = True
        # Also add a message that explains the resend functionality. The
        # resend action must live on THIS page: 2FA-gated users (unconfirmed
        # email, no device) are redirected here by Require2FAMiddleware and
        # cannot reach /profile/, where the resend form also lives.
        messages.warning(
            request,
            "Nearly there! Check your email and confirm your account. If it hasn't arrived, use the Resend confirmation email button on this page.",
        )

    return render(request, "core/home.html", context)


def hosting(request):
    return render(request, "core/hosting.html")


def pricing(request):
    """Display pricing tiers with GoCardless redirect flow integration.

    Self-hosted instances redirect to home as billing is not applicable.
    """
    from django.conf import settings

    # Self-hosted instances don't need pricing - redirect to home
    if getattr(settings, "SELF_HOSTED", False):
        messages.info(
            request,
            "Pricing is not applicable for self-hosted instances. "
            "All features are already enabled.",
        )
        return redirect("core:home")

    # Check if coming from signup with a pending tier selection
    auto_open_checkout = request.session.pop("auto_open_checkout", False)
    pending_tier = request.session.get("pending_tier", "")
    pending_billing_cycle = request.session.get("pending_billing_cycle", "monthly")

    context = {
        "self_hosted": False,  # Always False here since we redirect above
        "auto_open_checkout": auto_open_checkout,
        "pending_tier": pending_tier,
        "pending_billing_cycle": pending_billing_cycle,
    }
    context.update(_get_public_pricing_context())
    return render(request, "core/pricing.html", context)


def healthz(request):
    """Health endpoint for load balancers and readiness probes.

    Returns 200 OK with JSON when all critical services are operational.
    Returns 503 Service Unavailable when any critical service is degraded,
    so that load balancers / the platform mark the instance as unhealthy and
    alert the platform owner.

    Checks:
    - Database connectivity
    - Vault reachability and sealed status
    - SNOMED CT database presence (non-critical: degraded but not 503)
    """
    status = {
        "status": "ok",
        "db": "ok",
        "vault": "ok",
        "snomed": "ok",
    }
    http_status = 200

    # Database check
    try:
        from django.db import connection

        connection.ensure_connection()
    except Exception as e:
        logger.error("healthz: database check failed: %s", e)
        status["db"] = "error"
        status["status"] = "error"
        http_status = 503

    # Vault check — sealed vault is a critical failure: survey encryption is broken.
    # Use the singleton accessor; health_check() itself is unauthenticated (it
    # calls /sys/health directly) so it does NOT mint an AppRole token lease
    # on every probe — that pattern previously caused lease-accumulation OOMs
    # that re-sealed Vault.
    try:
        from checktick_app.surveys.vault_client import get_vault_client

        vault_health = get_vault_client().health_check()
        # Check "error" BEFORE "sealed": on a transient failure (DNS blip,
        # timeout, TLS error) health_check() returns sealed=True alongside the
        # error, so a sealed-first check misreports an unreachable Vault as
        # sealed and masks the real cause in logs/alerts.
        if vault_health.get("error"):
            logger.error("healthz: Vault error: %s", vault_health["error"])
            status["vault"] = "unreachable"
            status["status"] = "degraded"
            http_status = 503
        elif vault_health.get("sealed"):
            logger.error("healthz: Vault is sealed")
            status["vault"] = "sealed"
            status["status"] = "degraded"
            http_status = 503
        elif not vault_health.get("initialized"):
            logger.warning("healthz: Vault is not initialized")
            status["vault"] = "uninitialized"
            status["status"] = "degraded"
            http_status = 503
    except Exception as e:
        logger.error("healthz: Vault check failed: %s", e)
        status["vault"] = "unreachable"
        status["status"] = "degraded"
        http_status = 503

    # SNOMED check — absence is non-critical (features simply unavailable)
    snomed_db_path = getattr(settings, "SNOMED_DB_PATH", None) or os.environ.get(
        "SNOMED_DB_PATH", ""
    )
    if snomed_db_path and os.path.isfile(snomed_db_path):
        try:
            import sqlite3 as _sqlite3

            conn = _sqlite3.connect(f"file:{snomed_db_path}?mode=ro", uri=True)
            conn.execute("SELECT COUNT(*) FROM concepts LIMIT 1").fetchone()
            conn.close()
            status["snomed"] = "ok"
        except Exception as e:
            logger.warning("healthz: snomed.db present but not readable: %s", e)
            status["snomed"] = "error"
            if status["status"] == "ok":
                status["status"] = "degraded"
    else:
        status["snomed"] = "unavailable"
        # Downgrade overall status only if currently ok, not if already degraded/error
        if status["status"] == "ok":
            status["status"] = "degraded"
        # Do NOT set http_status = 503 for SNOMED — it is optional

    return JsonResponse(status, status=http_status)


@login_required
def profile(request):
    # Handle resend confirmation email
    if request.method == "POST" and request.POST.get("action") == "resend_confirmation":
        if not request.user.profile.email_confirmed:
            # Same budget as the dedicated resend endpoint (see
            # resend_confirmation_email below): one user, 5 confirmation
            # emails per hour across BOTH paths, so this form cannot be
            # used to bypass the endpoint's rate limit.
            if is_ratelimited(
                request,
                group="resend_confirmation",
                key="user",
                rate="5/h",
                increment=True,
            ):
                messages.error(
                    request,
                    "Too many confirmation emails requested. Please try again later.",
                )
                return redirect("core:profile")
            try:
                from .email_confirmation import EmailConfirmationManager

                confirmation, success, error_info = (
                    EmailConfirmationManager.send_confirmation_email(
                        request.user, request
                    )
                )
                if success:
                    messages.success(
                        request,
                        "Confirmation email has been sent. Please check your inbox.",
                    )
                else:
                    logger.warning(
                        "Failed to send confirmation email",
                        extra={
                            "username": request.user.username,
                            "email": request.user.email,
                            "error_info": error_info,
                        },
                    )
                    messages.error(
                        request,
                        "Failed to send confirmation email. Please try again later.",
                    )
            except Exception as e:
                logger.error(
                    "Failed to resend confirmation email",
                    extra={
                        "email": request.user.email,
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                    },
                )
                messages.error(
                    request,
                    "Failed to send confirmation email. Please try again later.",
                )
        else:
            messages.info(request, "Your email is already confirmed.")
        return redirect("core:profile")

    sb = None
    # Handle language preference form submission
    if request.method == "POST" and request.POST.get("action") == "update_language":
        lang_pref, created = UserLanguagePreference.objects.get_or_create(
            user=request.user
        )
        form = UserLanguagePreferenceForm(request.POST, instance=lang_pref)
        if form.is_valid():
            saved_pref = form.save()
            # Immediately activate the new language and store in session
            translation.activate(saved_pref.language)
            request.LANGUAGE_CODE = saved_pref.language
            request.session[LANGUAGE_SESSION_KEY] = saved_pref.language
            request.session.modified = True
            print(f"DEBUG: Saved language: {saved_pref.language}")
            print(
                f"DEBUG: Session key set to: {request.session.get(LANGUAGE_SESSION_KEY)}"
            )
            print(f"DEBUG: request.LANGUAGE_CODE: {request.LANGUAGE_CODE}")
            messages.success(request, _("Language preference updated successfully."))
        else:
            print(f"DEBUG: Form errors: {form.errors}")
            messages.error(
                request, _("There was an error updating your language preference.")
            )
        return redirect("core:profile")
    # Handle email preferences form submission
    if request.method == "POST" and request.POST.get("action") == "update_email_prefs":
        if UserEmailPreferences is not None:
            prefs = UserEmailPreferences.get_or_create_for_user(request.user)
            form = UserEmailPreferencesForm(request.POST, instance=prefs)
            if form.is_valid():
                form.save()
                messages.success(request, _("Email preferences updated successfully."))
            else:
                messages.error(
                    request, _("There was an error updating your email preferences.")
                )
        return redirect("core:profile")
    if request.method == "POST" and request.POST.get("action") == "upgrade_to_org":
        # Create a new organisation owned by this user, and make them ADMIN
        with transaction.atomic():
            org_name = (
                request.POST.get("org_name")
                or f"{request.user.username}'s Organisation"
            )
            org = Organization.objects.create(name=org_name, owner=request.user)
            OrganizationMembership.objects.get_or_create(
                organization=org,
                user=request.user,
                defaults={"role": OrganizationMembership.Role.ADMIN},
            )
        messages.success(
            request,
            _(
                "Organisation created. You are now an organisation admin and can host surveys and build a team."
            ),
        )
        return redirect("surveys:org_users", org_id=org.id)
    if request.method == "POST" and request.POST.get("action") == "reset_org_theme":
        # Handle organization theme reset (org owners only)
        primary_owned_org = Organization.objects.filter(owner=request.user).first()
        if primary_owned_org:
            org = primary_owned_org
            org.default_theme = ""
            org.theme_preset_light = ""
            org.theme_preset_dark = ""
            org.theme_light_css = ""
            org.theme_dark_css = ""
            org.save()
            logger.info(
                f"Organization theme reset to defaults by {request.user.username} (org_id={org.id})"
            )
            messages.success(
                request, _("Organization theme reset to platform defaults.")
            )
        return redirect("core:profile")
    if request.method == "POST" and request.POST.get("action") == "update_org_theme":
        # Handle organization theme update (org owners only)
        primary_owned_org = Organization.objects.filter(owner=request.user).first()
        if primary_owned_org:
            org = primary_owned_org
            org.theme_preset_light = (
                request.POST.get("org_theme_preset_light") or ""
            ).strip()
            org.theme_preset_dark = (
                request.POST.get("org_theme_preset_dark") or ""
            ).strip()

            # Get custom CSS (optional - overrides preset if provided)
            raw_light = request.POST.get("org_theme_light_css") or ""
            raw_dark = request.POST.get("org_theme_dark_css") or ""

            # Generate theme CSS from presets and custom overrides
            if generate_theme_css_for_brand:
                try:
                    generated_light, generated_dark = generate_theme_css_for_brand(
                        org.theme_preset_light or settings.BRAND_THEME_PRESET_LIGHT,
                        org.theme_preset_dark or settings.BRAND_THEME_PRESET_DARK,
                        raw_light,
                        raw_dark,
                    )
                    org.theme_light_css = generated_light
                    org.theme_dark_css = generated_dark
                except Exception as e:
                    logger.error(f"Failed to generate org theme CSS: {e}")
                    # Fall back to normalizing raw CSS
                    org.theme_light_css = normalize_daisyui_builder_css(raw_light)
                    org.theme_dark_css = normalize_daisyui_builder_css(raw_dark)
            else:
                # Fallback if theme generation not available
                org.theme_light_css = normalize_daisyui_builder_css(raw_light)
                org.theme_dark_css = normalize_daisyui_builder_css(raw_dark)

            org.save()
            logger.info(
                f"Organization theme updated by {request.user.username} (org_id={org.id}, "
                f"light={org.theme_preset_light}, dark={org.theme_preset_dark})"
            )
            messages.success(request, _("Organization theme saved."))
        return redirect("core:profile")
    if request.method == "POST" and request.POST.get("action") == "update_branding":
        if not request.user.is_superuser:
            return redirect("core:profile")
        if SiteBranding is not None:
            sb, created = SiteBranding.objects.get_or_create(pk=1)
            sb.default_theme = request.POST.get("default_theme") or sb.default_theme
            _icon_url = (request.POST.get("icon_url") or "").strip()
            _icon_url_dark = (request.POST.get("icon_url_dark") or "").strip()
            # Validate icon URLs: only allow http://, https://, and relative
            # paths starting with `/`.  Rejects javascript:, data:, file:,
            # vbscript: and any other scheme (security-review F13).  Although
            # this view is superuser-only, the value is rendered across
            # public-facing templates, so we validate at write time as well.
            for _label, _val in (
                ("Icon URL", _icon_url),
                ("Dark icon URL", _icon_url_dark),
            ):
                if _val and not _val.lower().startswith(("http://", "https://", "/")):
                    messages.error(
                        request,
                        _(
                            f"{_label} must start with https://, http://, or be a relative path."
                        ),
                    )
                    return redirect("core:profile")
            sb.icon_url = _icon_url
            if request.FILES.get("icon_file"):
                sb.icon_file = request.FILES["icon_file"]
            # Dark icon fields
            sb.icon_url_dark = _icon_url_dark
            if request.FILES.get("icon_file_dark"):
                sb.icon_file_dark = request.FILES["icon_file_dark"]
            sb.font_heading = sanitize_font_family(
                (request.POST.get("font_heading") or "").strip()
            )
            sb.font_body = sanitize_font_family(
                (request.POST.get("font_body") or "").strip()
            )
            sb.font_css_url = (request.POST.get("font_css_url") or "").strip()

            # Save theme presets
            sb.theme_preset_light = (
                request.POST.get("theme_preset_light")
                or settings.BRAND_THEME_PRESET_LIGHT
            ).strip()
            sb.theme_preset_dark = (
                request.POST.get("theme_preset_dark")
                or settings.BRAND_THEME_PRESET_DARK
            ).strip()

            # Get custom CSS (optional - overrides preset if provided)
            raw_light = request.POST.get("theme_light_css") or ""
            raw_dark = request.POST.get("theme_dark_css") or ""

            # Generate theme CSS from presets and custom overrides
            if generate_theme_css_for_brand:
                try:
                    generated_light, generated_dark = generate_theme_css_for_brand(
                        sb.theme_preset_light, sb.theme_preset_dark, raw_light, raw_dark
                    )
                    sb.theme_light_css = generated_light
                    sb.theme_dark_css = generated_dark
                except Exception as e:
                    logger.error(f"Failed to generate theme CSS: {e}")
                    # Fall back to normalizing raw CSS
                    sb.theme_light_css = normalize_daisyui_builder_css(raw_light)
                    sb.theme_dark_css = normalize_daisyui_builder_css(raw_dark)
            else:
                # Fallback if theme generation not available
                sb.theme_light_css = normalize_daisyui_builder_css(raw_light)
                sb.theme_dark_css = normalize_daisyui_builder_css(raw_dark)

            sb.save()
            logger.info(
                f"Platform theme updated by {request.user.username} (superuser, "
                f"theme={sb.default_theme}, light={sb.theme_preset_light}, dark={sb.theme_preset_dark})"
            )
            messages.success(request, _("Project theme saved."))
        return redirect("core:profile")
    if SiteBranding is not None and sb is None:
        try:
            sb = SiteBranding.objects.first()
        except Exception:
            sb = None
    # Lightweight stats for badges
    user = request.user
    # Pick a primary organisation if present: prefer one the user owns; else first membership
    primary_owned_org = Organization.objects.filter(owner=user).first()
    first_membership = (
        OrganizationMembership.objects.filter(user=user)
        .select_related("organization")
        .first()
    )
    org = primary_owned_org or (
        first_membership.organization if first_membership else None
    )

    # Check if user has any surveys with encryption enabled
    has_encryption_setup = Survey.objects.filter(
        owner=user,
        encrypted_kek_password__isnull=False,
        encrypted_kek_recovery__isnull=False,
    ).exists()

    # Check if user has any surveys with OIDC encryption
    has_oidc_encryption = Survey.objects.filter(
        owner=user,
        encrypted_kek_oidc__isnull=False,
    ).exists()

    stats = {
        "is_superuser": getattr(user, "is_superuser", False),
        "is_staff": getattr(user, "is_staff", False),
        "orgs_owned": Organization.objects.filter(owner=user).count(),
        "org_admin_count": OrganizationMembership.objects.filter(
            user=user, role=OrganizationMembership.Role.ADMIN
        ).count(),
        "org_memberships": OrganizationMembership.objects.filter(user=user).count(),
        "team_admin_count": TeamMembership.objects.filter(
            user=user, role=TeamMembership.Role.ADMIN
        ).count(),
        "team_memberships": TeamMembership.objects.filter(user=user).count(),
        "surveys_owned": Survey.objects.filter(owner=user).count(),
        "survey_creator_count": SurveyMembership.objects.filter(
            user=user, role=SurveyMembership.Role.CREATOR
        ).count(),
        "survey_viewer_count": SurveyMembership.objects.filter(
            user=user, role=SurveyMembership.Role.VIEWER
        ).count(),
        "groups_owned": QuestionGroup.objects.filter(owner=user).count(),
        "question_groups_owned": QuestionGroup.objects.filter(
            owner=user
        ).count(),  # Alias for template clarity
        "responses_submitted": SurveyResponse.objects.filter(submitted_by=user).count(),
        "tokens_created": SurveyAccessToken.objects.filter(created_by=user).count(),
        "has_encryption_setup": has_encryption_setup,
        "has_oidc_encryption": has_oidc_encryption,
    }
    # Prepare language preference form
    lang_pref, created = UserLanguagePreference.objects.get_or_create(user=user)
    language_form = UserLanguagePreferenceForm(instance=lang_pref)
    # Prepare email preferences form
    email_prefs_form = None
    if UserEmailPreferences is not None:
        prefs = UserEmailPreferences.get_or_create_for_user(user)
        email_prefs_form = UserEmailPreferencesForm(instance=prefs)

    # Prepare theme choices for template
    light_theme_choices = (
        [(theme, theme) for theme in LIGHT_THEMES] if LIGHT_THEMES else []
    )
    dark_theme_choices = (
        [(theme, theme) for theme in DARK_THEMES] if DARK_THEMES else []
    )

    # Check if user can manage any users (owns org, is org/team admin, or is staff)
    can_manage_any_users = (
        user.is_staff
        or stats["orgs_owned"] > 0
        or stats["org_admin_count"] > 0
        or stats["team_admin_count"] > 0
    )

    # Get subscription information
    profile = user.profile
    subscription_info = {
        "tier": profile.account_tier,
        "tier_display": profile.get_account_tier_display(),
        "subscription_status": profile.subscription_status,
        "created_at": profile.created_at,
        "payment_provider": profile.payment_provider,
        "tier_changed_at": profile.tier_changed_at,
        "subscription_current_period_end": profile.subscription_current_period_end,
    }

    # Signpost any promotion currently applied to this account's pricing
    # (same resolution used at checkout and by the lifecycle cron).
    from .services.promotion_resolver import resolve_effective_pricing_for_user

    applied_promotion = resolve_effective_pricing_for_user(user).applied_promotion
    active_promotion = None
    if applied_promotion is not None:
        active_promotion = {
            "name": applied_promotion.name,
            "short_text": _promotion_short_text(applied_promotion),
            "ends_at": applied_promotion.ends_at,
        }

    # 2FA status for password users
    from .views_2fa import check_2fa_required, is_password_user

    is_password_user_flag = is_password_user(user)
    has_2fa = check_2fa_required(user) if is_password_user_flag else False

    return render(
        request,
        "core/profile.html",
        {
            "sb": sb,
            "stats": stats,
            "org": org,
            "language_form": language_form,
            "email_prefs_form": email_prefs_form,
            "can_safely_delete_account": can_user_safely_delete_own_account(user),
            "can_manage_any_users": can_manage_any_users,
            "light_theme_choices": light_theme_choices,
            "dark_theme_choices": dark_theme_choices,
            "subscription_info": subscription_info,
            "active_promotion": active_promotion,
            "is_password_user": is_password_user_flag,
            "has_2fa": has_2fa,
        },
    )


@require_http_methods(["GET", "POST"])
@ratelimit(group="signup", key="ip", rate="10/h", method="POST", block=True)
def signup(request):
    # Get the 'next' URL from query params (e.g., from survey invite link)
    next_url = request.GET.get("next") or request.POST.get("next")

    # Validate next_url to prevent open redirect vulnerabilities
    if next_url and not url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        next_url = None

    # Get selected tier before form validation (not a form field, just POST data)
    # nosemgrep: python.django.security.django-using-request-post-after-is-valid
    selected_tier = (
        request.POST.get("tier", "free").lower() if request.method == "POST" else "free"
    )
    # Get billing cycle before form validation (not a form field, just POST data)
    # nosemgrep: python.django.security.django-using-request-post-after-is-valid
    selected_billing_cycle = (
        request.POST.get("billing_cycle", "monthly").lower()
        if request.method == "POST"
        else "monthly"
    )
    if selected_billing_cycle not in ("monthly", "annual"):
        selected_billing_cycle = "monthly"

    if request.method == "POST":
        form = SignupForm(request.POST)
        # Fail closed while HCAPTCHA_SECRET is configured (issue #382): no
        # verified captcha token, no account. An unset secret disables the
        # check — the same convention as the survey-response flow.
        if form.is_valid() and verify_captcha(request):
            user = form.save()
            # With multiple AUTHENTICATION_BACKENDS configured (e.g., ModelBackend + Axes),
            # login() requires an explicit backend unless the user was authenticated via authenticate().
            # Since we just created the user, log them in using the default ModelBackend.
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")

            # Mark user as having unconfirmed email initially
            user.profile.email_confirmed = False
            user.profile.save(update_fields=["email_confirmed"])

            # Send email confirmation
            try:
                from .email_confirmation import EmailConfirmationManager

                confirmation, email_success, error_info = (
                    EmailConfirmationManager.send_confirmation_email(user, request)
                )

                # If user came from a survey invitation, store the URL for after confirmation
                if next_url:
                    request.session["post_confirmation_redirect"] = next_url

                if email_success:
                    messages.info(
                        request,
                        "Please check your email to confirm your account before accessing features.",
                    )
                else:
                    # Email failed to send - this might indicate an invalid email address
                    logger.warning(
                        "Email confirmation delivery failed",
                        extra={
                            "username": user.username,
                            "email": user.email,
                            "error_info": error_info,
                        },
                    )

                    # Check if this is a permanent delivery failure that indicates an invalid email
                    # Common patterns for emails that bounce immediately:
                    if error_info and error_info.get("type") in [
                        "SMTPRecipientsRefused",
                        "gaierror",
                    ]:
                        # These errors typically indicate invalid email addresses
                        # As a medical application, we can only store information on valid accounts
                        logger.warning(
                            "Deleting account due to invalid email address",
                            extra={
                                "username": user.username,
                                "email": user.email,
                                "error_type": error_info.get("type"),
                            },
                        )
                        user.delete()
                        messages.error(
                            request,
                            "We apologise that it has not been possible to create an account with this email address as it has been rejected by your provider. If you are sure the email address is correct please contact us on info@checktick.uk",
                        )
                        return redirect("core:signup")
                    else:
                        # Other errors might be temporary - don't delete account
                        messages.warning(
                            request,
                            "We had trouble sending a confirmation email. Please contact support if you don't receive it.",
                        )
            except Exception as e:
                logger.error(
                    "Failed to send confirmation email",
                    extra={
                        "email": user.email,
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                    },
                )
                messages.warning(
                    request,
                    "We had trouble sending a confirmation email. Please contact support if you don't receive it.",
                )

            # Send welcome email
            try:
                from .email_utils import send_welcome_email

                welcome_sent = send_welcome_email(user)
                if not welcome_sent:
                    # If welcome email failed to send, this might indicate an invalid email
                    logger.warning(
                        "Welcome email failed for user",
                        extra={
                            "username": user.username,
                            "email": user.email,
                        },
                    )
            except Exception as e:
                # Don't block signup if email fails
                logger.error(
                    "Failed to send welcome email",
                    extra={
                        "username": user.username,
                        "error_type": type(e).__name__,
                        "error_message": str(e),
                    },
                )

            # Handle tier-based signup flow
            # For all tiers, redirect to home since email is not confirmed yet
            # User will be redirected appropriately after confirming email
            if selected_tier in (
                "project",
                "pro",
                "team_small",
                "team_medium",
                "team_large",
            ):
                # Store tier choice for after email confirmation
                request.session["pending_tier"] = selected_tier
                # Store billing cycle choice (monthly/annual) for checkout after confirmation
                request.session["pending_billing_cycle"] = selected_billing_cycle
                messages.warning(
                    request,
                    "Please confirm your email address before accessing premium features.",
                )

            return redirect("core:home")
        if form.is_valid():
            # The form data was valid but captcha verification failed (or
            # hCaptcha could not be reached). Fail closed — no account is
            # created — and re-render so the user can re-solve the challenge.
            messages.error(
                request,
                "CAPTCHA verification failed. Please complete the verification and try again.",
            )
    else:
        form = SignupForm()
    context = {
        "form": form,
        "next": next_url,
    }
    context.update(_get_public_pricing_context())
    return render(request, "registration/signup.html", context)


def confirm_email(request, token):
    """Handle email confirmation via token."""

    user = EmailConfirmationManager.verify_token(token)

    if user:
        messages.success(request, "Your email has been successfully confirmed!")
        # Log the user in if not already logged in
        if not request.user.is_authenticated:
            login(request, user, backend="django.contrib.auth.backends.ModelBackend")

        # Check if user has a stored redirect URL from signup
        post_confirmation_redirect = request.session.pop(
            "post_confirmation_redirect", None
        )
        pending_tier = request.session.pop("pending_tier", None)

        if post_confirmation_redirect:
            # User came from survey invitation - redirect back to survey
            messages.success(request, "Welcome! You can now complete the survey.")
            return redirect(post_confirmation_redirect)
        elif pending_tier:
            # User had selected a paid tier - redirect to pricing
            request.session["pending_tier"] = pending_tier
            request.session["auto_open_checkout"] = True
            messages.success(
                request,
                f"Email confirmed! Proceeding with {pending_tier.upper().replace('_', ' ')} subscription setup.",
            )
            return redirect("core:pricing")
        else:
            # Regular confirmation - go to home
            messages.success(
                request, "Email confirmed! You can now access all features."
            )
            return redirect("core:home")
    else:
        # verify_token returns None when the token is missing, expired, or has
        # already been consumed. Email clients and security scanners commonly
        # pre-fetch the confirmation link, which confirms the email and clears
        # the token before the user clicks. In that case the user is genuinely
        # confirmed, so show a friendly message instead of a scary error.
        if request.user.is_authenticated and request.user.profile.email_confirmed:
            messages.success(
                request,
                "Welcome to CheckTick! Your email is confirmed and you can now access all features.",
            )
        else:
            messages.error(request, "Invalid or expired confirmation link.")

    return redirect("core:home")


@require_http_methods(["POST"])
@ratelimit(group="resend_confirmation", key="user", rate="5/h", block=True)
def resend_confirmation_email(request):
    """Resend confirmation email to the current user.

    POST-only on purpose: it has a side effect (sends email), and the
    route is middleware-exempt, so a GET must never trigger a send —
    mail prefetchers or link scanners could otherwise spam inboxes.

    Rate limited to 5 sends per hour per user, sharing the
    ``resend_confirmation`` budget with the profile-page resend action
    so neither path can be used to bypass the other.
    """
    if not request.user.is_authenticated:
        messages.error(request, "You must be logged in to resend confirmation email.")
        return redirect("login")

    if request.user.profile.email_confirmed:
        messages.info(request, "Your email is already confirmed.")
        return redirect("core:home")

    try:
        from .email_confirmation import EmailConfirmationManager

        confirmation, success, error_info = (
            EmailConfirmationManager.send_confirmation_email(request.user, request)
        )
        if success:
            messages.success(
                request, "Confirmation email has been resent. Please check your inbox."
            )
        else:
            logger.warning(
                "Failed to send confirmation email",
                extra={
                    "username": request.user.username,
                    "email": request.user.email,
                    "error_info": error_info,
                },
            )
            messages.error(
                request, "Failed to send confirmation email. Please try again later."
            )
    except Exception as e:
        logger.error(
            "Failed to resend confirmation email",
            extra={
                "email": request.user.email,
                "error_type": type(e).__name__,
                "error_message": str(e),
            },
        )
        messages.error(
            request, "Failed to send confirmation email. Please try again later."
        )

    return redirect("core:home")


def complete_signup(request):
    """
    Complete signup for users who authenticated via OIDC from login page.
    They're already authenticated but need to choose account type and complete setup.
    """
    # Check if user needs signup completion
    if not request.session.get("needs_signup_completion"):
        # User already completed signup or came here by mistake
        return redirect("core:home")

    if request.method == "POST":
        account_type = request.POST.get("account_type")

        # Tier/billing-cycle chosen on the signup page (hidden fields fed from
        # sessionStorage — see signup.js and complete_signup.html). OIDC users
        # must reach billing for paid tiers exactly like password users after
        # email confirmation does.
        tier = request.POST.get("tier", "free").lower()
        billing_cycle = request.POST.get("billing_cycle", "monthly").lower()
        if billing_cycle not in ("monthly", "annual"):
            billing_cycle = "monthly"

        # Get next URL from POST (from hidden field populated via sessionStorage)
        next_url = request.POST.get("next")
        if next_url and url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            request.session["pending_next_url"] = next_url

        # Mark OIDC signup as completed
        if hasattr(request.user, "oidc"):
            request.user.oidc.signup_completed = True
            request.user.oidc.save()
            logger.info(
                f"Marked OIDC signup as completed for user: {request.user.email}"
            )

        # Send welcome email
        try:
            from .email_utils import send_welcome_email

            send_welcome_email(request.user)
        except Exception as e:
            logger.error(
                f"Failed to send welcome email to {request.user.username}: {e}"
            )

        if account_type == "org":
            with transaction.atomic():
                org_name = (
                    request.POST.get("org_name")
                    or f"{request.user.username}'s Organisation"
                )
                org = Organization.objects.create(name=org_name, owner=request.user)
                OrganizationMembership.objects.create(
                    organization=org,
                    user=request.user,
                    role=OrganizationMembership.Role.ADMIN,
                )
            # Clear the signup completion flag
            pending_next_url = request.session.pop("pending_next_url", None)
            request.session.pop("needs_signup_completion", None)

            if pending_next_url:
                messages.success(
                    request,
                    _("Organisation created. You can now complete the survey."),
                )
                return redirect(pending_next_url)

            messages.success(
                request, _("Organisation created. You are an organisation admin.")
            )
            return redirect("surveys:org_users", org_id=org.id)

        # Individual account - just clear the flag and redirect
        # Check if there's a pending survey URL from invite flow
        pending_next_url = request.session.pop("pending_next_url", None)
        request.session.pop("needs_signup_completion", None)

        if pending_next_url:
            messages.success(
                request,
                _("Account setup complete! You can now complete the survey."),
            )
            return redirect(pending_next_url)

        # A paid tier chosen on the signup page must reach billing — same
        # contract as the password flow, where confirm_email sends the user
        # to pricing with auto_open_checkout once the email is confirmed.
        # Priority mirrors confirm_email: a pending survey invite wins over
        # the tier. Org/enterprise signups have no self-serve checkout
        # (bespoke per-seat billing is set up by the platform admin), so
        # they keep the organisation flow above.
        if tier in (
            "project",
            "pro",
            "team_small",
            "team_medium",
            "team_large",
        ):
            request.session["pending_tier"] = tier
            request.session["pending_billing_cycle"] = billing_cycle
            request.session["auto_open_checkout"] = True
            messages.success(
                request,
                _("Account setup complete! Proceeding with your subscription setup."),
            )
            return redirect("core:pricing")

        messages.success(
            request,
            _(
                "Account setup complete! Welcome to CheckTick. Start by creating your first survey."
            ),
        )
        return redirect("surveys:list")

    context = {
        "user": request.user,
    }
    context.update(_get_public_pricing_context())
    return render(request, "registration/complete_signup.html", context)


class BrandedPasswordResetView(auth_views.PasswordResetView):
    """Password reset view that ensures brand context is available to email templates.

    We pass extra_email_context on each request so templates like
    registration/password_reset_subject.txt can use {{ brand.title }}.
    Additionally, we ensure an HTML alternative is attached via
    html_email_template_name.
    """

    template_name = "registration/password_reset_form.html"
    subject_template_name = "registration/password_reset_subject.txt"
    email_template_name = "registration/password_reset_email.txt"
    html_email_template_name = "registration/password_reset_email.html"

    def form_valid(self, form):
        """Override to inject brand context into email templates."""
        # Use get_platform_branding() so brand includes colors/fonts needed by base_email.html.
        try:
            from checktick_app.core.email_utils import get_platform_branding

            brand = get_platform_branding()
        except Exception:
            brand = {"title": getattr(settings, "BRAND_TITLE", "CheckTick")}

        # Inject brand context into extra_email_context
        self.extra_email_context = {
            **(self.extra_email_context or {}),
            "brand": brand,
            "site_url": getattr(settings, "SITE_URL", ""),
        }
        return super().form_valid(form)


## Removed DirectPasswordResetConfirmView to use Django's standard confirm flow.


# Note: User and organization deletion is handled through Django Admin interface
# by superusers only. Regular users cannot delete accounts for security reasons.
# This protects against accidental data loss and maintains audit trails.


def can_user_safely_delete_own_account(user):
    """
    Check if a user can safely delete their own account without affecting others.

    Users can delete their account if:
    - They are not in any organizations
    - None of their surveys have collaborators
    - They are not collaborators on others' surveys
    """
    if not user.is_authenticated:
        return False

    # Check org memberships
    has_org_memberships = OrganizationMembership.objects.filter(user=user).exists()
    if has_org_memberships:
        return False

    # Check if any of their surveys have collaborators
    user_surveys = Survey.objects.filter(owner=user)
    for survey in user_surveys:
        has_collaborators = (
            SurveyMembership.objects.filter(survey=survey).exclude(user=user).exists()
        )
        if has_collaborators:
            return False

    # Check if they are a collaborator on others' surveys (not their own)
    is_collaborator = (
        SurveyMembership.objects.filter(user=user).exclude(survey__owner=user).exists()
    )
    if is_collaborator:
        return False

    return True


@login_required
def my_surveys(request):
    """
    Show surveys the user has participated in (completed).
    Displays survey name, completion date, and survey open/close period.
    """
    from checktick_app.surveys.models import SurveyResponse

    # Get all responses by this user, with related survey data
    responses = (
        SurveyResponse.objects.filter(submitted_by=request.user)
        .select_related("survey", "survey__organization")
        .order_by("-submitted_at")
    )

    # Build participation list with relevant info
    participations = []
    for response in responses:
        survey = response.survey
        participations.append(
            {
                "survey_name": survey.name,
                "organization_name": (
                    survey.organization.name if survey.organization else None
                ),
                "submitted_at": response.submitted_at,
                "survey_start_at": survey.start_at,
                "survey_end_at": survey.end_at,
                "survey_status": survey.status,
                "survey_slug": survey.slug,
                "is_live": survey.is_live() if hasattr(survey, "is_live") else False,
            }
        )

    return render(
        request,
        "core/my_surveys.html",
        {
            "participations": participations,
            "total_count": len(participations),
        },
    )


@login_required
def delete_account(request):
    """
    Allow individual users to delete their own account if it's safe to do so.
    Safe deletion means no impact on other users or shared data.
    """
    if request.method != "POST":
        return redirect("core:profile")

    user = request.user

    # Check if user can safely delete their account
    if not can_user_safely_delete_own_account(user):
        messages.error(
            request,
            _(
                "Cannot delete account. You are either part of an organization, "
                "have surveys with collaborators, or are a collaborator on other surveys. "
                "Please contact an administrator for assistance."
            ),
        )
        return redirect("core:profile")

    try:
        with transaction.atomic():
            # Get count of surveys for confirmation message
            survey_count = Survey.objects.filter(owner=user).count()

            # Delete user (CASCADE will handle owned surveys and responses)
            user.delete()

            # Add success message to session
            messages.success(
                request,
                _(
                    f"Your account and {survey_count} survey(s) have been permanently deleted. "
                    "Thank you for using CheckTick."
                ),
            )

        # Redirect to home page after successful deletion
        return redirect("/")

    except Exception as e:
        messages.error(
            request,
            _(
                "An error occurred while deleting your account. Please try again or contact support."
            ),
        )
        logger.error(f"Error deleting user account {user.id}: {e}")
        return redirect("core:profile")


def can_configure_branding(user):
    """Check if user can access branding configuration.

    Returns:
        bool: True if user can configure branding
    """
    if not user.is_authenticated:
        return False

    # Self-hosted: superusers can configure
    if getattr(settings, "SELF_HOSTED", False):
        return user.is_superuser

    # Hosted: Enterprise tier users can configure
    if hasattr(user, "profile"):
        can_customize, _ = user.profile.can_customize_branding()
        return can_customize

    return False


@login_required
def configure_branding(request):
    """View to configure site branding.

    Available to:
    - Self-hosted: Superusers
    - Hosted SaaS: Enterprise tier users

    Allows customization of themes, logos, and typography.
    """
    # Check permission
    if not can_configure_branding(request.user):
        messages.error(
            request,
            _(
                "You don't have permission to configure branding. "
                "This feature requires Enterprise tier."
            ),
        )
        return redirect("core:profile")

    # Get or create singleton SiteBranding instance
    branding, created = SiteBranding.objects.get_or_create(pk=1)

    if request.method == "POST":
        form = BrandingConfigForm(request.POST, request.FILES, instance=branding)
        if form.is_valid():
            form.save()
            messages.success(request, _("Branding configuration updated successfully!"))
            logger.info(
                f"Branding configuration updated by {request.user.username} "
                f"(theme={branding.default_theme})"
            )
            return redirect("core:configure_branding")
        else:
            messages.error(
                request, _("There was an error updating the branding configuration.")
            )
    else:
        form = BrandingConfigForm(instance=branding)

    return render(
        request,
        "core/configure_branding.html",
        {
            "form": form,
            "branding": branding,
        },
    )


def org_setup(request, token: str):
    """Organization setup/onboarding view.

    This view handles the setup flow for organization owners:
    1. Validates the setup token
    2. Shows organization details and T&Cs
    3. Creates user account if needed (or logs in existing)
    4. Makes user the org owner/admin
    5. Redirects to payment (if self-service) or dashboard (if invoiced)

    Args:
        token: The setup token from the invite link
    """
    from django.contrib.auth import get_user_model

    User = get_user_model()

    # Find organization by setup token
    try:
        org = Organization.objects.get(setup_token=token, is_active=True)
    except Organization.DoesNotExist:
        messages.error(
            request,
            _(
                "Invalid or expired organization setup link. Please contact your administrator."
            ),
        )
        return redirect("core:home")

    # Check if already set up
    if org.setup_completed_at:
        messages.info(
            request,
            _(
                "This organization has already been set up. Please sign in to access it."
            ),
        )
        return redirect("login")

    if request.method == "POST":
        # Handle form submission
        email = request.POST.get("email", "").strip().lower()
        password = request.POST.get("password", "")
        accept_terms = request.POST.get("accept_terms")

        if not accept_terms:
            messages.error(request, _("You must accept the terms and conditions."))
            return render(request, "core/org_setup.html", {"org": org, "email": email})

        if not email:
            messages.error(request, _("Email is required."))
            return render(request, "core/org_setup.html", {"org": org})

        # Look up the user — but always run the password hasher first to normalise
        # response timing.  Without this, the "user not found" path returns
        # significantly faster (no hash work) and leaks account-existence via
        # a timing side-channel.
        existing_user = User.objects.filter(email__iexact=email).first()

        if existing_user:
            # Existing user — verify their password.
            from django.contrib.auth import authenticate

            user = authenticate(request, username=email, password=password)
            if not user:
                # Do NOT reveal that an account already exists; use a uniform message.
                messages.error(
                    request,
                    _("Invalid email or password. Please try again."),
                )
                return render(
                    request,
                    "core/org_setup.html",
                    {"org": org, "email": email},
                )
        else:
            # Run the default password hasher once so the response time is the same
            # whether or not the email corresponds to an existing account.
            make_password(password)

            # New user — create account.
            if not password or len(password) < 8:
                messages.error(request, _("Password must be at least 8 characters."))
                return render(
                    request, "core/org_setup.html", {"org": org, "email": email}
                )

            user = User.objects.create_user(
                username=email,
                email=email,
                password=password,
            )

        # Update organization ownership and complete setup
        org.owner = user
        org.complete_setup()

        # Ensure user is an admin member
        OrganizationMembership.objects.get_or_create(
            organization=org,
            user=user,
            defaults={"role": OrganizationMembership.Role.ADMIN},
        )

        # Update user's profile to organization tier
        from checktick_app.core.models import UserProfile

        profile = UserProfile.get_or_create_for_user(user)
        profile.account_tier = UserProfile.AccountTier.ORGANIZATION
        profile.save(update_fields=["account_tier", "updated_at"])

        # Log the user in
        login(request, user, backend="django.contrib.auth.backends.ModelBackend")

        # Send welcome email
        try:
            from .email_utils import send_welcome_email

            send_welcome_email(user)
        except Exception as e:
            logger.error(f"Failed to send welcome email: {e}")

        messages.success(
            request,
            _("Welcome to %(org_name)s! Your organization account is now active.")
            % {"org_name": org.name},
        )

        # Redirect based on billing type
        if org.billing_type == Organization.BillingType.INVOICE:
            # Invoice billing - no payment needed, go to dashboard
            return redirect("surveys:list")
        else:
            # Self-service payment - redirect to checkout
            # TODO: Implement payment checkout with custom price
            return redirect("surveys:list")

    # GET request - show setup form
    return render(
        request,
        "core/org_setup.html",
        {
            "org": org,
        },
    )
