"""Billing views for subscription management and payment webhooks."""

from functools import wraps
import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django_ratelimit.decorators import ratelimit

from checktick_app.core.billing import PaymentAPIError, payment_client
from checktick_app.core.email_utils import (
    send_payment_failed_email,
    send_refund_processed_email,
    send_subscription_cancelled_email,
    send_subscription_created_email,
)
from checktick_app.core.models import Payment, UserProfile, WebhookEvent
from checktick_app.surveys.models import AuditLog

from .decorators import email_confirmed_required

logger = logging.getLogger(__name__)


def billing_enabled_required(view_func):
    """Decorator that blocks access to billing views when SELF_HOSTED is True.

    Self-hosted instances have all features enabled without billing.
    """

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if settings.SELF_HOSTED:
            messages.info(
                request,
                "Billing is not available on self-hosted instances. "
                "All features are already enabled.",
            )
            return redirect("core:home")
        return view_func(request, *args, **kwargs)

    return wrapper


@login_required
@email_confirmed_required
@require_http_methods(["GET"])
def subscription_portal(request: HttpRequest) -> HttpResponse:
    """Subscription management portal.

    Shows current subscription status and provides links to:
    - Upgrade/downgrade tier
    - Manage payment method
    - View billing history
    - Cancel subscription
    """
    user = request.user
    profile = user.profile

    # Check if user can downgrade (count active surveys)
    from checktick_app.core.tier_limits import get_tier_limits
    from checktick_app.surveys.models import Survey

    survey_count = Survey.objects.filter(
        owner=user, status__in=["draft", "active"]
    ).count()

    free_tier_limits = get_tier_limits("free")
    can_downgrade = (
        free_tier_limits.max_surveys is None
        or survey_count <= free_tier_limits.max_surveys
    )
    surveys_to_remove = (
        0 if can_downgrade else survey_count - free_tier_limits.max_surveys
    )

    context = {
        "current_tier": profile.account_tier,
        "subscription_status": profile.subscription_status,
        "billing_cycle": profile.last_checkout_billing_cycle or "monthly",
        "payment_customer_id": profile.payment_customer_id,
        "payment_subscription_id": profile.payment_subscription_id,
        "payment_environment": settings.PAYMENT_ENVIRONMENT,
        "self_hosted": settings.SELF_HOSTED,  # Hide billing for self-hosters
        "survey_count": survey_count,
        "can_downgrade": can_downgrade,
        "surveys_to_remove": surveys_to_remove,
        "free_tier_limit": free_tier_limits.max_surveys,
    }

    # If user has a subscription, fetch current details from payment processor
    if profile.payment_subscription_id and profile.payment_provider == "gocardless":
        try:
            subscription_data = payment_client.get_subscription(
                profile.payment_subscription_id
            )
            context["subscription_data"] = subscription_data
        except PaymentAPIError as e:
            logger.error(f"Error fetching subscription: {e}")
            messages.error(request, "Unable to fetch subscription details.")

    return render(request, "core/subscription_portal.html", context)


@login_required
@email_confirmed_required
@billing_enabled_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def cancel_subscription(request: HttpRequest) -> HttpResponse:
    """Cancel user's subscription.

    Subscription will remain active until the end of the billing period,
    then account will be downgraded to FREE tier.
    """
    user = request.user
    profile = user.profile

    if not profile.payment_subscription_id or profile.payment_provider != "gocardless":
        messages.error(request, "No active subscription found.")
        return redirect("core:subscription_portal")

    try:
        # Cancel subscription (GoCardless cancels immediately but subscription
        # runs until the end of the current interval)
        payment_client.cancel_subscription(profile.payment_subscription_id)

        # Update status
        profile.subscription_status = UserProfile.SubscriptionStatus.CANCELED
        profile.save(update_fields=["subscription_status", "updated_at"])

        # Check if user will have surveys auto-closed
        from checktick_app.core.tier_limits import get_tier_limits
        from checktick_app.surveys.models import Survey

        survey_count = Survey.objects.filter(
            owner=user, status__in=["draft", "active", "published"]
        ).count()

        free_tier_limits = get_tier_limits("free")

        if free_tier_limits.max_surveys and survey_count > free_tier_limits.max_surveys:
            surveys_to_close = survey_count - free_tier_limits.max_surveys
            messages.success(
                request,
                f"Your subscription has been cancelled. You will retain access to paid features until the end of your billing period. "
                f"At that time, your {surveys_to_close} oldest survey(s) will be automatically closed (read-only). "
                f"You can still view and export data from closed surveys.",
            )
        else:
            messages.success(
                request,
                "Your subscription has been cancelled. You will retain access to paid features until the end of your billing period.",
            )

        logger.info(
            f"User {user.username} cancelled subscription {profile.payment_subscription_id}"
        )

    except PaymentAPIError as e:
        logger.error(f"Error cancelling subscription: {e}")

        messages.error(
            request,
            "Unable to cancel subscription. Please try again or contact support.",
        )

    return redirect("core:subscription_portal")


@login_required
@billing_enabled_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def switch_billing_cycle(request: HttpRequest) -> HttpResponse:
    """Switch the billing cycle on an existing subscription.

    GoCardless doesn't support changing interval_unit on an existing
    subscription, so switching requires cancelling the old subscription
    and creating a new one with the new billing cycle. The user's mandate
    is reused (no need to re-authorise Direct Debit).
    """
    from checktick_app.core.billing import create_subscription_for_user

    user = request.user
    profile = user.profile

    if not profile.payment_subscription_id or profile.payment_provider != "gocardless":
        messages.error(request, "No active subscription found.")
        return redirect("core:subscription_portal")

    new_cycle = request.POST.get("billing_cycle", "").strip().lower()
    if new_cycle not in ("monthly", "annual"):
        messages.error(request, "Invalid billing cycle selected.")
        return redirect("core:subscription_portal")

    current_cycle = profile.last_checkout_billing_cycle or "monthly"
    if new_cycle == current_cycle:
        messages.info(request, f"You are already on {current_cycle} billing.")
        return redirect("core:subscription_portal")

    if not profile.payment_mandate_id:
        messages.error(
            request,
            "No payment mandate found. Please contact support to switch billing cycle.",
        )
        return redirect("core:subscription_portal")

    tier = profile.account_tier

    try:
        # Cancel the existing subscription (runs until end of current period)
        payment_client.cancel_subscription(profile.payment_subscription_id)
        logger.info("Cancelled subscription to switch billing cycle")

        # Create a new subscription with the new billing cycle, reusing the mandate.
        # The returned subscription ID is intentionally not logged to avoid
        # leaking sensitive identifiers in clear text (CodeQL).
        create_subscription_for_user(
            user=user,
            tier=tier,
            mandate_id=profile.payment_mandate_id,
            billing_cycle=new_cycle,
        )

        messages.success(
            request,
            f"Your billing cycle has been switched to {new_cycle}. "
            "Your old subscription has been cancelled and a new one created. "
            "You will be charged at the new rate on your next billing date.",
        )
        logger.info("Switched billing cycle: new subscription created")

    except PaymentAPIError as e:
        logger.error(f"Error switching billing cycle for {user.username}: {e}")
        messages.error(
            request,
            "Unable to switch billing cycle. Please try again or contact support.",
        )

    return redirect("core:subscription_portal")


@login_required
@billing_enabled_required
@require_http_methods(["GET"])
def payment_history(request: HttpRequest) -> HttpResponse:
    """Show payment history page.

    GoCardless doesn't have a customer portal like Paddle, so we show
    payment history on our own page. Customers can view their mandate
    in their bank's online banking.
    """
    user = request.user
    profile = user.profile

    if not profile.payment_customer_id or profile.payment_provider != "gocardless":
        messages.error(
            request,
            "No payment account found. Payment history is only available for users with active or past subscriptions.",
        )
        return redirect("core:subscription_portal")

    # Fetch payments from GoCardless
    payments = []
    try:
        payments = payment_client.list_payments(profile.payment_customer_id)
    except PaymentAPIError as e:
        logger.error(f"Error fetching payment history: {e}")
        messages.error(request, "Unable to fetch payment history.")

    context = {
        "payments": payments,
        "current_tier": profile.account_tier,
        "subscription_status": profile.subscription_status,
    }

    return render(request, "core/payment_history.html", context)


@login_required
@require_http_methods(["GET"])
@ratelimit(key="ip", rate="10/m", block=True)
def checkout_success(request: HttpRequest) -> HttpResponse:
    """Handle successful checkout completion.

    This page is shown after user completes payment in Paddle checkout.
    The webhook should have already processed the subscription, so we just
    show a success message and refresh the user's tier info.
    """
    from checktick_app.surveys.models import Team, TeamMembership

    tier = request.GET.get("tier", "pro")

    # Refresh user profile to get latest tier info (in case webhook already updated it)
    request.user.profile.refresh_from_db()

    # For team tiers, get the user's team for naming
    user_team = None
    is_team_tier = tier.startswith("team_")
    if is_team_tier:
        user_team = Team.objects.filter(owner=request.user).first()

    # Check if user can manage any team:
    # - Team owner
    # - Team admin
    # - Organisation admin (for any org they admin)
    can_manage_teams = False
    account_tier = request.user.profile.account_tier

    # Check for team tiers (team_small, team_medium, team_large)
    if account_tier.startswith("team_") or account_tier in [
        "organization",
        "enterprise",
    ]:
        # Check if user owns any team
        if Team.objects.filter(owner=request.user).exists():
            can_manage_teams = True
        # Check if user is admin of any team
        elif TeamMembership.objects.filter(user=request.user, role="admin").exists():
            can_manage_teams = True
        # Check if user is org admin (organization/enterprise tiers)
        elif account_tier in ["organization", "enterprise"]:
            from checktick_app.surveys.models import Organization

            user_orgs = Organization.objects.filter(
                organizationmembership__user=request.user,
                organizationmembership__role="admin",
            )
            if user_orgs.exists():
                can_manage_teams = True

    context = {
        "tier": tier,
        "current_tier": request.user.profile.account_tier,
        "is_team_tier": is_team_tier,
        "user_team": user_team,
        "can_manage_teams": can_manage_teams,
    }

    messages.success(
        request,
        "Payment successful! Your account has been upgraded. It may take a few moments for all features to activate.",
    )

    return render(request, "core/checkout_success.html", context)


@login_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="10/h", block=True)
def update_team_name(request: HttpRequest) -> HttpResponse:
    """Update the team name for the user's owned team.

    Called from checkout success page when user names their team.
    """
    from checktick_app.surveys.models import Team

    team_name = request.POST.get("team_name", "").strip()

    if not team_name:
        return JsonResponse({"error": "Team name is required"}, status=400)

    if len(team_name) > 100:
        return JsonResponse(
            {"error": "Team name must be 100 characters or less"}, status=400
        )

    # Get the user's owned team
    team = Team.objects.filter(owner=request.user).first()

    if not team:
        return JsonResponse({"error": "No team found"}, status=404)

    team.name = team_name
    team.save(update_fields=["name"])

    logger.info(f"Team {team.id} renamed to '{team_name}' by {request.user.username}")

    return JsonResponse({"success": True, "team_name": team_name})


# =============================================================================
# GoCardless Checkout Flow
# =============================================================================


@login_required
@email_confirmed_required
@billing_enabled_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="10/h", block=True)
def start_checkout(request: HttpRequest) -> HttpResponse:
    """Start GoCardless checkout by creating a redirect flow.

    Creates a redirect flow and redirects the user to GoCardless
    to set up their Direct Debit mandate.
    """
    from checktick_app.core.billing import get_or_create_redirect_flow

    tier = request.POST.get("tier", "pro")
    billing_cycle = request.POST.get("billing_cycle", "monthly")

    # Validate tier
    if tier not in settings.SUBSCRIPTION_TIERS:
        messages.error(request, "Invalid subscription tier selected.")
        return redirect("core:pricing")

    # Project pass: one pass per account per rolling 12 months.
    if tier == "project":
        from checktick_app.core.billing import project_pass_eligible

        eligible, reason = project_pass_eligible(request.user)
        if not eligible:
            messages.warning(request, reason)
            return redirect("core:pricing")

    # Validate billing cycle
    if billing_cycle not in ("monthly", "annual"):
        billing_cycle = "monthly"

    # Generate a unique session token
    import uuid

    session_token = str(uuid.uuid4())

    # Store checkout info in session
    request.session["checkout_session_token"] = session_token
    request.session["checkout_tier"] = tier
    request.session["checkout_billing_cycle"] = billing_cycle

    # Build success URL
    success_url = request.build_absolute_uri(reverse("core:checkout_complete"))

    try:
        redirect_url = get_or_create_redirect_flow(
            user=request.user,
            tier=tier,
            success_url=success_url,
            session_token=session_token,
        )

        if not redirect_url:
            messages.error(request, "Failed to create checkout session.")
            return redirect("core:pricing")

        logger.info("Starting checkout for selected tier")
        return redirect(redirect_url)

    except Exception as e:
        logger.error(f"Error creating redirect flow for {request.user.username}: {e}")
        messages.error(request, "An error occurred. Please try again.")
        return redirect("core:pricing")


@login_required
@billing_enabled_required
@require_http_methods(["GET"])
@ratelimit(key="user", rate="10/h", block=True)
def checkout_complete(request: HttpRequest) -> HttpResponse:
    """Complete GoCardless checkout after user returns from redirect.

    Called when customer returns from GoCardless after authorising Direct Debit.
    Completes the redirect flow and creates the subscription.
    """
    from checktick_app.core.billing import (
        complete_mandate_setup,
        create_subscription_for_user,
    )

    redirect_flow_id = request.GET.get("redirect_flow_id")
    if not redirect_flow_id:
        messages.error(request, "Invalid checkout session.")
        return redirect("core:pricing")

    # Get session data
    session_token = request.session.get("checkout_session_token")
    tier = request.session.get("checkout_tier", "pro")
    billing_cycle = request.session.get("checkout_billing_cycle", "monthly")

    if not session_token:
        messages.error(request, "Checkout session expired. Please try again.")
        return redirect("core:pricing")

    try:
        # Complete the redirect flow (creates customer and mandate)
        customer_id, mandate_id = complete_mandate_setup(
            user=request.user,
            redirect_flow_id=redirect_flow_id,
            session_token=session_token,
        )

        # Project pass: create a one-off payment instead of a subscription.
        # The pass activates when GoCardless confirms the payment via webhook
        # (Direct Debit one-offs take several working days).
        if tier == "project":
            from checktick_app.core.billing import create_project_pass_payment

            payment_id = create_project_pass_payment(
                user=request.user, mandate_id=mandate_id
            )
            request.session.pop("checkout_session_token", None)
            request.session.pop("checkout_tier", None)
            logger.info(
                f"Project pass checkout complete for {request.user.username}: "
                f"payment={payment_id}"
            )
            messages.success(
                request,
                "Your Project pass payment has been set up. It will activate "
                "as soon as the Direct Debit payment is confirmed (usually a "
                "few working days) — we'll email you when it's live. This was "
                "a one-off payment: nothing further will be taken from your "
                "account unless you later choose to upgrade.",
            )
            return redirect("core:checkout_success")

        # Create the subscription
        subscription_id = create_subscription_for_user(
            user=request.user,
            tier=tier,
            mandate_id=mandate_id,
            billing_cycle=billing_cycle,
        )

        # For team tiers, create the team immediately (don't wait for webhook)
        # This ensures the user can access team management features right away
        # Wrapped in try/except to ensure subscription isn't lost if team creation fails
        if tier.startswith("team_"):
            from checktick_app.surveys.models import Team, TeamMembership

            try:
                # Check if team already exists
                existing_team = Team.objects.filter(owner=request.user).first()
                if not existing_team:
                    # Determine team size from tier
                    size_map = {
                        "team_small": Team.Size.SMALL,
                        "team_medium": Team.Size.MEDIUM,
                        "team_large": Team.Size.LARGE,
                    }
                    team_size = size_map.get(tier, Team.Size.SMALL)

                    # Create team
                    team = Team.objects.create(
                        name=f"{request.user.username}'s Team",
                        owner=request.user,
                        size=team_size,
                        subscription_id=subscription_id,
                    )

                    # Add owner as team admin
                    TeamMembership.objects.create(
                        team=team, user=request.user, role=TeamMembership.Role.ADMIN
                    )

                    logger.info(
                        f"Created team {team.id} for {request.user.username} (tier: {tier})"
                    )
            except Exception as e:
                # Log error but don't fail checkout - webhook will retry team creation
                logger.error(
                    f"Failed to auto-create team for {request.user.username} during checkout: {e}. "
                    f"Webhook will retry team creation."
                )

        # Clear session data
        request.session.pop("checkout_session_token", None)
        request.session.pop("checkout_tier", None)

        logger.info(
            f"Checkout complete for {request.user.username}: "
            f"subscription={subscription_id}, tier={tier}"
        )

        messages.success(request, "Your subscription has been set up successfully!")
        return redirect("core:checkout_success")

    except Exception as e:
        logger.error(f"Error completing checkout for {request.user.username}: {e}")
        messages.error(
            request,
            "An error occurred setting up your subscription. Please contact support.",
        )
        return redirect("core:pricing")


# Safe: External webhook from GoCardless - CSRF tokens not applicable for server-to-server calls.
# Security provided by HMAC-SHA256 signature verification (see verify_gocardless_webhook_signature).
@csrf_exempt  # nosemgrep: python.django.security.audit.csrf-exempt.no-csrf-exempt
@require_http_methods(["POST"])
@ratelimit(key="ip", rate="100/m", block=True)
def payment_webhook(request: HttpRequest) -> HttpResponse:
    """Handle GoCardless webhook events.

    GoCardless sends webhooks for:
    - mandates: created, submitted, active, failed, cancelled, expired
    - subscriptions: created, payment_created, cancelled, finished
    - payments: created, submitted, confirmed, paid_out, failed, cancelled

    Reference: https://developer.gocardless.com/api-reference/#appendix-webhooks
    """
    # Verify webhook signature (important for security)
    if not verify_gocardless_webhook_signature(request):
        logger.warning("Invalid GoCardless webhook signature")
        return JsonResponse({"error": "Invalid signature"}, status=403)

    try:
        payload = json.loads(request.body)
        events = payload.get("events", [])

        logger.info(f"Received GoCardless webhook with {len(events)} event(s)")

        # GoCardless sends an array of events in each webhook. Each event has a
        # unique ``id`` (``EV...``). Record every processed event id in a
        # transaction with the event's side effects so a replayed webhook
        # (captured body+signature) is skipped before any handler runs. This is
        # the primary defence against the F14 replay-attack vector; the HMAC
        # signature only proves authenticity, not freshness.
        for event in events:
            resource_type = event.get("resource_type")
            action = event.get("action")
            event_id = event.get("id")
            event_type = f"{resource_type}.{action}" if resource_type else ""

            if not event_id:
                logger.warning(
                    "GoCardless event missing id; skipping (cannot deduplicate)"
                )
                continue

            with transaction.atomic():
                # select_for_update locks the row if it exists, but the
                # important part is the unique constraint: a concurrent insert
                # of the same event_id raises IntegrityError. We create the
                # idempotency record *before* dispatching so a crash mid-handler
                # leaves the event marked processed (and the side effects are
                # rolled back by the transaction).
                _, created = WebhookEvent.objects.get_or_create(
                    event_id=event_id, defaults={"event_type": event_type}
                )
                if not created:
                    logger.info(
                        "Skipping already-processed GoCardless event %s (%s)",
                        event_id,
                        event_type,
                    )
                    continue

                logger.info(f"Processing GoCardless event: {event_type} ({event_id})")
                _dispatch_gocardless_event(event, resource_type, action, event_id)

        return JsonResponse({"status": "success"}, status=200)

    except Exception as e:
        logger.error(f"Error processing payment webhook: {e}", exc_info=True)
        return JsonResponse({"error": "Internal error"}, status=500)


def _dispatch_gocardless_event(
    event: dict, resource_type: str | None, action: str | None, event_id: str
) -> None:
    """Route a single (already-deduplicated) GoCardless event to its handler."""
    # Route to appropriate handler based on resource_type and action
    if resource_type == "subscriptions":
        if action == "created":
            handle_gocardless_subscription_created(event)
        elif action == "cancelled":
            handle_gocardless_subscription_cancelled(event)
        elif action == "finished":
            handle_gocardless_subscription_finished(event)
        elif action == "payment_created":
            # A payment was created for this subscription
            logger.info(f"Subscription payment created: {event_id}")
        else:
            logger.info(f"Ignoring subscription action: {action}")

    elif resource_type == "payments":
        if action == "confirmed":
            handle_gocardless_payment_confirmed(event)
        elif action == "failed":
            handle_gocardless_payment_failed(event)
        elif action == "cancelled":
            handle_gocardless_payment_cancelled(event)
        elif action in ["created", "submitted", "paid_out"]:
            # Informational events
            logger.info(f"Payment {action}: {event_id}")
        else:
            logger.info(f"Ignoring payment action: {action}")

    elif resource_type == "refunds":
        if action == "created":
            handle_gocardless_refund_created(event)
        elif action == "paid":
            handle_gocardless_refund_paid(event)
        elif action == "failed":
            handle_gocardless_refund_failed(event)
        elif action == "funds_returned":
            handle_gocardless_refund_funds_returned(event)
        elif action == "refund_settled":
            handle_gocardless_refund_settled(event)
        else:
            logger.info(f"Ignoring refund action: {action}")

    elif resource_type == "mandates":
        if action == "active":
            handle_gocardless_mandate_active(event)
        elif action in ["failed", "cancelled", "expired"]:
            handle_gocardless_mandate_inactive(event, action)
        elif action in ["created", "submitted"]:
            logger.info(f"Mandate {action}: {event_id}")
        else:
            logger.info(f"Ignoring mandate action: {action}")

    else:
        logger.info(f"Ignoring resource type: {resource_type}")


def verify_gocardless_webhook_signature(request: HttpRequest) -> bool:
    """Verify GoCardless webhook signature.

    GoCardless signs all webhooks with a signature in the Webhook-Signature header.
    Reference: https://developer.gocardless.com/api-reference/#appendix-webhooks

    Args:
        request: The HttpRequest object

    Returns:
        bool: True if signature is valid, False otherwise
    """
    import hashlib
    import hmac

    # Get signature from header
    signature = request.headers.get("Webhook-Signature")
    if not signature:
        logger.warning("Missing Webhook-Signature header")
        return False

    # Get webhook secret from settings
    webhook_secret = settings.PAYMENT_WEBHOOK_SECRET
    if not webhook_secret:
        logger.error("PAYMENT_WEBHOOK_SECRET not configured")
        return False

    # GoCardless signature is a simple HMAC-SHA256 of the request body
    # The signature is hex-encoded
    body = request.body

    # Calculate expected signature
    expected_signature = hmac.new(
        webhook_secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()

    # Compare signatures (constant-time comparison to prevent timing attacks)
    if not hmac.compare_digest(signature, expected_signature):
        logger.warning("Signature mismatch")
        return False

    return True


# =============================================================================
# GoCardless Event Handlers
# =============================================================================


def _refund_event_metadata(event: dict) -> dict:
    """Merge refund metadata from the triggering request and refund resource."""
    metadata = {}
    if isinstance(event.get("metadata"), dict):
        metadata.update(event["metadata"])
    if isinstance(event.get("resource_metadata"), dict):
        metadata.update(event["resource_metadata"])
    return metadata


def _resolve_payment_for_refund_event(event: dict) -> Payment | None:
    """Resolve a local Payment record for a refund webhook event."""
    links = event.get("links", {})
    metadata = _refund_event_metadata(event)

    payment_record_id = metadata.get("payment_record_id")
    if payment_record_id:
        try:
            return Payment.objects.select_related("user").get(id=int(payment_record_id))
        except (Payment.DoesNotExist, ValueError, TypeError):
            logger.warning(
                "Refund event referenced unknown local payment record: %s",
                payment_record_id,
            )

    provider_payment_id = links.get("payment")
    if provider_payment_id:
        payment = (
            Payment.objects.select_related("user")
            .filter(payment_id=provider_payment_id)
            .order_by("-created_at")
            .first()
        )
        if payment:
            return payment

    provider_refund_id = links.get("refund")
    if provider_refund_id:
        audit_entry = (
            AuditLog.objects.filter(metadata__provider_refund_id=provider_refund_id)
            .order_by("-created_at")
            .first()
        )
        if audit_entry:
            logged_payment_id = audit_entry.metadata.get("payment_id")
            try:
                return Payment.objects.select_related("user").get(
                    id=int(logged_payment_id)
                )
            except (Payment.DoesNotExist, ValueError, TypeError):
                logger.warning(
                    "Refund event matched audit log but local payment was missing: %s",
                    logged_payment_id,
                )

    return None


def _refund_event_already_logged(provider_refund_id: str, action: str) -> bool:
    """Return True if this refund webhook action has already been audited."""
    if not provider_refund_id:
        return False
    return AuditLog.objects.filter(
        scope=AuditLog.Scope.ACCOUNT,
        action=AuditLog.Action.PROMOTION_RECONCILED,
        metadata__provider_refund_id=provider_refund_id,
        metadata__refund_event_action=action,
    ).exists()


def _log_refund_event(
    *,
    payment: Payment | None,
    provider_refund_id: str,
    action: str,
    message: str,
    severity: str,
    refund_reason: str = "",
) -> None:
    """Persist a refund lifecycle event into the audit trail once."""
    if _refund_event_already_logged(provider_refund_id, action):
        return

    adjustment_status = {
        "created": "pending",
        "paid": "completed",
        "refund_settled": "completed",
        "failed": "reversed",
        "funds_returned": "reversed",
    }.get(action, "requested")

    metadata = {
        "provider_refund_id": provider_refund_id,
        "refund_event_action": action,
        "refund_reason": refund_reason,
        "adjustment_type": "refund",
        "adjustment_status": adjustment_status,
    }
    if payment:
        metadata.update(
            {
                "payment_id": str(payment.id),
                "invoice_number": payment.invoice_number,
                "provider_payment_id": payment.payment_id,
            }
        )

    AuditLog.objects.create(
        actor=None,
        scope=AuditLog.Scope.ACCOUNT,
        action=AuditLog.Action.PROMOTION_RECONCILED,
        severity=severity,
        target_user=payment.user if payment else None,
        message=message,
        metadata=metadata,
    )


def handle_gocardless_subscription_created(event: dict) -> None:
    """Handle GoCardless subscriptions.created event.

    This is called when a new subscription is successfully created.
    The subscription is linked via the mandate, which is linked to the customer.

    Args:
        event: The GoCardless event object
    """
    links = event.get("links", {})
    subscription_id = links.get("subscription")
    mandate_id = links.get("mandate")

    logger.info(
        f"GoCardless subscription created: {subscription_id} (mandate: {mandate_id})"
    )

    # Find user by mandate_id (stored when redirect flow completes)
    try:
        profile = UserProfile.objects.get(
            payment_mandate_id=mandate_id, payment_provider="gocardless"
        )
    except UserProfile.DoesNotExist:
        logger.error(f"No user found for mandate ID: {mandate_id}")
        return

    # Update profile with subscription ID
    profile.payment_subscription_id = subscription_id
    profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
    profile.save(
        update_fields=[
            "payment_subscription_id",
            "subscription_status",
            "updated_at",
        ]
    )

    logger.info(
        f"Subscription {subscription_id} linked to user {profile.user.username}"
    )

    # Send welcome email
    try:
        # Determine billing cycle from cached checkout info
        billing_cycle = profile.last_checkout_billing_cycle or "monthly"
        send_subscription_created_email(
            profile.user, profile.account_tier, billing_cycle
        )
        logger.info(f"Welcome email sent to {profile.user.email}")
    except Exception as e:
        logger.error(f"Failed to send welcome email to {profile.user.email}: {e}")


def handle_gocardless_subscription_cancelled(event: dict) -> None:
    """Handle GoCardless subscriptions.cancelled event.

    This is called when a subscription is cancelled (by user or admin).

    Args:
        event: The GoCardless event object
    """
    links = event.get("links", {})
    subscription_id = links.get("subscription")

    logger.info(f"GoCardless subscription cancelled: {subscription_id}")

    try:
        profile = UserProfile.objects.get(
            payment_subscription_id=subscription_id, payment_provider="gocardless"
        )
    except UserProfile.DoesNotExist:
        logger.error(f"No user found for subscription ID: {subscription_id}")
        return

    # Store info for email before downgrade
    old_tier = profile.account_tier

    # Count surveys before downgrade
    from checktick_app.surveys.models import Survey

    survey_count = (
        Survey.objects.filter(owner=profile.user)
        .exclude(status=Survey.Status.CLOSED)
        .count()
    )

    # Calculate how many surveys will be auto-closed
    free_tier_limit = 3
    surveys_to_close = max(0, survey_count - free_tier_limit)

    # Downgrade to FREE tier
    success, message = profile.force_downgrade_tier(UserProfile.AccountTier.FREE)

    if not success:
        logger.error(f"Failed to downgrade user {profile.user.username}: {message}")
    else:
        logger.info(f"User {profile.user.username} downgraded to FREE: {message}")

    profile.subscription_status = UserProfile.SubscriptionStatus.CANCELED
    profile.payment_subscription_id = ""
    profile.save()

    logger.info(f"Subscription canceled for user {profile.user.username}")

    # Send cancellation email
    try:
        send_subscription_cancelled_email(
            profile.user,
            old_tier,
            None,  # access_until - GoCardless cancels immediately
            survey_count,
            surveys_to_close,
            free_tier_limit,
        )
        logger.info(f"Cancellation email sent to {profile.user.email}")
    except Exception as e:
        logger.error(f"Failed to send cancellation email to {profile.user.email}: {e}")


def handle_gocardless_subscription_finished(event: dict) -> None:
    """Handle GoCardless subscriptions.finished event.

    This is called when a subscription reaches its end date (if set).

    Args:
        event: The GoCardless event object
    """
    links = event.get("links", {})
    subscription_id = links.get("subscription")

    logger.info(f"GoCardless subscription finished: {subscription_id}")

    # Treat the same as cancelled
    handle_gocardless_subscription_cancelled(event)


def handle_gocardless_payment_confirmed(event: dict) -> None:
    """Handle GoCardless payments.confirmed event.

    This is called when a payment is confirmed (money has been collected).
    Creates a Payment record for VAT tracking.

    Args:
        event: The GoCardless event object
    """
    from .models import Payment

    links = event.get("links", {})
    payment_id = links.get("payment")
    subscription_id = links.get("subscription")

    logger.info(
        f"GoCardless payment confirmed: {payment_id} (subscription: {subscription_id})"
    )

    if not subscription_id:
        # One-off payment (Project pass): no subscription link. Resolve the
        # user from the payment metadata written at checkout.
        _handle_project_pass_payment_confirmed(event, payment_id)
        return

    # Update subscription status to active if it was past due
    try:
        profile = UserProfile.objects.get(
            payment_subscription_id=subscription_id, payment_provider="gocardless"
        )
        if profile.subscription_status == UserProfile.SubscriptionStatus.PAST_DUE:
            profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
            profile.save(update_fields=["subscription_status", "updated_at"])
            logger.info(
                f"Payment confirmed, reactivated subscription for {profile.user.username}"
            )

        # Create payment record for VAT tracking
        # Check if we already have a record for this payment
        if not Payment.objects.filter(payment_id=payment_id).exists():
            billing_period_end = None
            if profile.subscription_current_period_end:
                billing_period_end = profile.subscription_current_period_end.date()

            # Pass the resolved pricing from checkout (includes any applied
            # promotion) so VAT is computed on the actually-charged amount,
            # not the base tier price. Falls back to base tier pricing if the
            # cache is empty (e.g. subscriptions created before this fix).
            resolved_ex_vat = (
                profile.last_checkout_amount_ex_vat
                if profile.last_checkout_amount_ex_vat
                else None
            )
            billing_cycle = profile.last_checkout_billing_cycle or "monthly"
            payment = Payment.create_from_subscription(
                user=profile.user,
                tier=profile.account_tier,
                payment_id=payment_id,
                subscription_id=subscription_id,
                billing_period_end=billing_period_end,
                billing_cycle=billing_cycle,
                resolved_amount_ex_vat=resolved_ex_vat,
                applied_promotion=profile.last_checkout_applied_promotion,
                effective_tier=profile.last_checkout_effective_tier,
            )
            logger.info(
                f"Created payment record {payment.invoice_number} for {profile.user.username}"
            )

    except UserProfile.DoesNotExist:
        logger.warning(f"No user found for subscription ID: {subscription_id}")


def _handle_project_pass_payment_confirmed(event: dict, payment_id: str) -> None:
    """Activate a Project pass when its one-off payment is confirmed.

    The user is resolved from the payment metadata written by
    ``billing.create_project_pass_payment``. Idempotent: the Payment row's
    unique ``payment_id`` constraint and an already-active pass both prevent
    double activation on webhook replays.
    """
    from .billing import payment_client
    from .models import Payment

    if not payment_id:
        logger.info("One-off payment confirmed without payment id; ignoring")
        return

    try:
        gc_payment = payment_client.get_payment(payment_id)
    except Exception as e:
        logger.error(f"Failed to fetch one-off payment {payment_id}: {e}")
        return

    metadata = gc_payment.get("metadata") or {}
    if metadata.get("tier") != "project":
        logger.info(f"One-off payment {payment_id} is not a Project pass; ignoring")
        return

    user_id = metadata.get("user_id")
    profile = UserProfile.objects.filter(user_id=user_id).first()
    if profile is None:
        logger.warning(f"No profile found for Project pass user_id={user_id}")
        return

    # Idempotency: skip if this payment already produced a Payment row.
    if Payment.objects.filter(payment_id=payment_id).exists():
        logger.info(f"Project pass payment {payment_id} already recorded")
        return

    # Activate the pass (6 months from confirmation) and record the payment
    # for VAT reporting. The premium survey is designated lazily when the
    # owner first uses a premium feature on a survey.
    profile.activate_project_pass()

    from django.utils import timezone

    payment = Payment.create_from_subscription(
        user=profile.user,
        tier="project",
        payment_id=payment_id,
        subscription_id="",
        billing_period_start=timezone.now().date(),
        billing_period_end=(
            profile.subscription_current_period_end.date()
            if profile.subscription_current_period_end
            else None
        ),
        billing_cycle="monthly",
        resolved_amount_ex_vat=profile.last_checkout_amount_ex_vat or None,
        effective_tier="project",
    )
    payment.status = Payment.PaymentStatus.CONFIRMED
    payment.confirmed_at = timezone.now()
    payment.save(update_fields=["status", "confirmed_at", "updated_at"])

    logger.info(
        f"Project pass activated for {profile.user.username} "
        f"(payment {payment_id}, invoice {payment.invoice_number})"
    )

    try:
        from .email_utils import send_project_pass_activated_email

        send_project_pass_activated_email(user=profile.user)
    except ImportError:
        pass
    except Exception as e:
        logger.error(
            f"Failed to send Project pass activation email to {profile.user.email}: {e}"
        )


def handle_gocardless_payment_failed(event: dict) -> None:
    """Handle GoCardless payments.failed event.

    This is called when a payment fails (insufficient funds, etc.).

    Args:
        event: The GoCardless event object
    """
    links = event.get("links", {})
    payment_id = links.get("payment")
    subscription_id = links.get("subscription")
    details = event.get("details", {})
    cause = details.get("cause", "unknown")
    description = details.get("description", "")

    logger.info(f"GoCardless payment failed: {payment_id} (cause: {cause})")

    if not subscription_id:
        logger.info("Payment not linked to subscription, ignoring")
        return

    try:
        profile = UserProfile.objects.get(
            payment_subscription_id=subscription_id, payment_provider="gocardless"
        )
        profile.subscription_status = UserProfile.SubscriptionStatus.PAST_DUE
        profile.save(update_fields=["subscription_status", "updated_at"])
        logger.info(f"Payment failed for user {profile.user.username}: {description}")

        # Send payment failed email notification
        try:
            send_payment_failed_email(
                user=profile.user,
                tier=profile.account_tier,
                failure_reason=description,
                grace_period_days=7,
            )
            logger.info(f"Payment failed email sent to {profile.user.email}")
        except Exception as e:
            logger.error(f"Failed to send payment failed email: {e}")

    except UserProfile.DoesNotExist:
        logger.warning(f"No user found for subscription ID: {subscription_id}")


def handle_gocardless_payment_cancelled(event: dict) -> None:
    """Handle GoCardless payments.cancelled event.

    This is called when a payment is cancelled before being submitted.

    Args:
        event: The GoCardless event object
    """
    links = event.get("links", {})
    payment_id = links.get("payment")
    subscription_id = links.get("subscription")

    logger.info(
        f"GoCardless payment cancelled: {payment_id} (subscription: {subscription_id})"
    )
    # Usually informational - no action needed


def handle_gocardless_refund_created(event: dict) -> None:
    """Handle refund creation webhook events."""
    links = event.get("links", {})
    provider_refund_id = links.get("refund", "")
    payment = _resolve_payment_for_refund_event(event)
    refund_reason = _refund_event_metadata(event).get("reason", "")

    logger.info("GoCardless refund created: %s", provider_refund_id)

    if not payment:
        logger.warning("Refund created event could not be matched to a local payment")
        return

    if payment.status != Payment.PaymentStatus.REFUNDED:
        payment.status = Payment.PaymentStatus.REFUNDED
        payment.save(update_fields=["status", "updated_at"])

    _log_refund_event(
        payment=payment,
        provider_refund_id=provider_refund_id,
        action="created",
        message=f"Refund created for payment {payment.invoice_number}.",
        severity=AuditLog.Severity.INFO,
        refund_reason=refund_reason,
    )


def handle_gocardless_refund_paid(event: dict) -> None:
    """Handle refund paid webhook events and notify the customer once."""
    links = event.get("links", {})
    provider_refund_id = links.get("refund", "")
    payment = _resolve_payment_for_refund_event(event)
    refund_reason = _refund_event_metadata(event).get("reason", "")

    logger.info("GoCardless refund paid: %s", provider_refund_id)

    if not payment:
        logger.warning("Refund paid event could not be matched to a local payment")
        return

    if payment.status != Payment.PaymentStatus.REFUNDED:
        payment.status = Payment.PaymentStatus.REFUNDED
        payment.save(update_fields=["status", "updated_at"])

    if not _refund_event_already_logged(provider_refund_id, "paid"):
        try:
            send_refund_processed_email(
                user=payment.user,
                payment=payment,
                refund_reason=refund_reason,
            )
        except Exception as exc:
            logger.error(
                "Failed to send refund processed email for refund %s: %s",
                provider_refund_id,
                exc,
            )

    _log_refund_event(
        payment=payment,
        provider_refund_id=provider_refund_id,
        action="paid",
        message=f"Refund paid for payment {payment.invoice_number}.",
        severity=AuditLog.Severity.INFO,
        refund_reason=refund_reason,
    )


def handle_gocardless_refund_failed(event: dict) -> None:
    """Handle refund failure events by restoring the payment to confirmed."""
    links = event.get("links", {})
    provider_refund_id = links.get("refund", "")
    payment = _resolve_payment_for_refund_event(event)
    refund_reason = _refund_event_metadata(event).get("reason", "")

    logger.warning("GoCardless refund failed: %s", provider_refund_id)

    if not payment:
        logger.warning("Refund failed event could not be matched to a local payment")
        return

    if payment.status != Payment.PaymentStatus.CONFIRMED:
        payment.status = Payment.PaymentStatus.CONFIRMED
        payment.save(update_fields=["status", "updated_at"])

    _log_refund_event(
        payment=payment,
        provider_refund_id=provider_refund_id,
        action="failed",
        message=f"Refund failed for payment {payment.invoice_number}; payment restored to confirmed.",
        severity=AuditLog.Severity.WARNING,
        refund_reason=refund_reason,
    )


def handle_gocardless_refund_funds_returned(event: dict) -> None:
    """Handle returned refund funds by restoring the payment to confirmed."""
    links = event.get("links", {})
    provider_refund_id = links.get("refund", "")
    payment = _resolve_payment_for_refund_event(event)
    refund_reason = _refund_event_metadata(event).get("reason", "")

    logger.warning("GoCardless refund funds returned: %s", provider_refund_id)

    if not payment:
        logger.warning(
            "Refund funds_returned event could not be matched to a local payment"
        )
        return

    if payment.status != Payment.PaymentStatus.CONFIRMED:
        payment.status = Payment.PaymentStatus.CONFIRMED
        payment.save(update_fields=["status", "updated_at"])

    _log_refund_event(
        payment=payment,
        provider_refund_id=provider_refund_id,
        action="funds_returned",
        message=f"Refund funds returned for payment {payment.invoice_number}; payment restored to confirmed.",
        severity=AuditLog.Severity.WARNING,
        refund_reason=refund_reason,
    )


def handle_gocardless_refund_settled(event: dict) -> None:
    """Handle refund settlement events for reconciliation visibility."""
    links = event.get("links", {})
    provider_refund_id = links.get("refund", "")
    payment = _resolve_payment_for_refund_event(event)
    refund_reason = _refund_event_metadata(event).get("reason", "")

    logger.info("GoCardless refund settled: %s", provider_refund_id)

    _log_refund_event(
        payment=payment,
        provider_refund_id=provider_refund_id,
        action="refund_settled",
        message=(
            f"Refund settled for payment {payment.invoice_number}."
            if payment
            else "Refund settled for an unmapped payment."
        ),
        severity=AuditLog.Severity.INFO,
        refund_reason=refund_reason,
    )


def handle_gocardless_mandate_active(event: dict) -> None:
    """Handle GoCardless mandates.active event.

    This is called when a mandate becomes active (customer has authorised).
    The mandate is the authorisation to collect payments from the customer.

    Args:
        event: The GoCardless event object
    """
    links = event.get("links", {})
    mandate_id = links.get("mandate")
    customer_id = links.get("customer")

    logger.info(f"GoCardless mandate active: {mandate_id} (customer: {customer_id})")

    # Update user's mandate status if we have the mandate stored
    try:
        profile = UserProfile.objects.get(
            payment_mandate_id=mandate_id, payment_provider="gocardless"
        )
        logger.info(f"Mandate active for user {profile.user.username}")
        # The subscription creation will be handled separately
    except UserProfile.DoesNotExist:
        logger.info(
            f"No user found for mandate ID: {mandate_id} - may not be stored yet"
        )


def handle_gocardless_mandate_inactive(event: dict, action: str) -> None:
    """Handle GoCardless mandates.failed/cancelled/expired events.

    This is called when a mandate becomes inactive for any reason.

    Args:
        event: The GoCardless event object
        action: The action that caused the mandate to become inactive
    """
    links = event.get("links", {})
    mandate_id = links.get("mandate")
    details = event.get("details", {})
    cause = details.get("cause", "unknown")
    description = details.get("description", "")

    logger.info(f"GoCardless mandate {action}: {mandate_id} (cause: {cause})")

    try:
        profile = UserProfile.objects.get(
            payment_mandate_id=mandate_id, payment_provider="gocardless"
        )
        logger.warning(
            f"Mandate {action} for user {profile.user.username}: {description}"
        )
        # If mandate fails, any associated subscription will also fail
        # The subscription.cancelled webhook will handle the downgrade
    except UserProfile.DoesNotExist:
        logger.info(f"No user found for mandate ID: {mandate_id}")


# =============================================================================
# Legacy Paddle Handlers (to be removed after migration)
# =============================================================================


def handle_subscription_created(payload: dict) -> HttpResponse:
    """Handle subscription.created webhook."""
    data = payload.get("data", {})
    subscription_id = data.get("id")
    customer_id = data.get("customer_id")
    status = data.get("status")
    custom_data = data.get("custom_data", {})

    logger.info(f"Processing subscription.created: {subscription_id}")

    # Try to find user by customer ID first
    try:
        profile = UserProfile.objects.get(
            payment_customer_id=customer_id, payment_provider="paddle"
        )
    except UserProfile.DoesNotExist:
        # If not found by customer_id, try to find by user_id in custom_data
        user_id = custom_data.get("userId")
        if user_id:
            try:
                from django.contrib.auth import get_user_model

                User = get_user_model()
                user = User.objects.get(id=user_id)
                profile = user.profile
                # Set the customer_id for future webhooks
                profile.payment_customer_id = customer_id
                profile.payment_provider = "paddle"
            except (User.DoesNotExist, ValueError):
                logger.error(f"No user found for user_id in custom_data: {user_id}")
                return JsonResponse({"error": "User not found"}, status=404)
        else:
            logger.error(
                f"No user found for customer ID: {customer_id} and no userId in custom_data"
            )
            return JsonResponse({"error": "User not found"}, status=404)

    # Update profile
    profile.payment_subscription_id = subscription_id
    profile.subscription_status = status

    # Parse billing period end date
    billing_period = data.get("current_billing_period", {})
    ends_at = billing_period.get("ends_at")
    if ends_at:
        from django.utils.dateparse import parse_datetime

        profile.subscription_current_period_end = parse_datetime(ends_at)

    # Determine tier from price ID
    items = data.get("items", [])
    billing_cycle = "Monthly"  # Default
    if items:
        price_data = items[0].get("price", {})
        price_id = price_data.get("id")

        # Extract billing cycle from price data
        billing_details = price_data.get("billing_cycle", {})
        interval = billing_details.get("interval", "month")
        frequency = billing_details.get("frequency", 1)
        if interval == "year" or frequency == 12:
            billing_cycle = "Yearly"

        # Map price_id to tier
        tier = get_tier_from_price_id(price_id)
        if tier:
            old_tier = profile.account_tier
            profile.account_tier = tier
            profile.tier_changed_at = timezone.now()
            logger.info(
                f"Upgrading user {profile.user.username} from {old_tier} to {tier}"
            )
        else:
            logger.warning(f"Could not determine tier from price_id: {price_id}")
    else:
        logger.warning("No items found in subscription data")

    profile.save()

    # Auto-create team for Team tier users if they don't have one
    # This ensures they become a team admin and see the User Management link
    # Note: Pro tier users are individual accounts with encryption but no collaborators
    team_tiers = [
        UserProfile.AccountTier.TEAM_SMALL,
        UserProfile.AccountTier.TEAM_MEDIUM,
        UserProfile.AccountTier.TEAM_LARGE,
    ]
    if profile.account_tier in team_tiers:
        from checktick_app.surveys.models import Team, TeamMembership

        existing_team = Team.objects.filter(owner=profile.user).first()
        if not existing_team:
            # Determine team size from tier
            size_map = {
                UserProfile.AccountTier.TEAM_SMALL: Team.Size.SMALL,
                UserProfile.AccountTier.TEAM_MEDIUM: Team.Size.MEDIUM,
                UserProfile.AccountTier.TEAM_LARGE: Team.Size.LARGE,
            }
            team_size = size_map.get(profile.account_tier, Team.Size.SMALL)
            team = Team.objects.create(
                name=f"{profile.user.username}'s Team",
                owner=profile.user,
                size=team_size,
            )
            TeamMembership.objects.get_or_create(
                team=team,
                user=profile.user,
                defaults={"role": TeamMembership.Role.ADMIN},
            )
            logger.info(
                f"Auto-created team for {profile.user.username} after subscription upgrade to {profile.account_tier}"
            )

    logger.info(
        f"Subscription created for user {profile.user.username}: {subscription_id} (tier: {profile.account_tier})"
    )

    # Send welcome email
    try:
        send_subscription_created_email(
            profile.user, profile.account_tier, billing_cycle
        )
        logger.info(f"Welcome email sent to {profile.user.email}")
    except Exception as e:
        logger.error(f"Failed to send welcome email to {profile.user.email}: {e}")

    return JsonResponse({"status": "success"}, status=200)


def handle_subscription_updated(payload: dict) -> HttpResponse:
    """Handle subscription.updated webhook."""
    data = payload.get("data", {})
    subscription_id = data.get("id")
    status = data.get("status")

    logger.info(f"Processing subscription.updated: {subscription_id}")

    try:
        profile = UserProfile.objects.get(
            payment_subscription_id=subscription_id, payment_provider="paddle"
        )
    except UserProfile.DoesNotExist:
        logger.error(f"No user found for subscription ID: {subscription_id}")
        return JsonResponse({"error": "Subscription not found"}, status=404)

    # Update status
    profile.subscription_status = status
    profile.subscription_current_period_end = data.get(
        "current_billing_period", {}
    ).get("ends_at")
    profile.save(
        update_fields=[
            "subscription_status",
            "subscription_current_period_end",
            "updated_at",
        ]
    )

    logger.info(
        f"Subscription updated for user {profile.user.username}: status={status}"
    )

    return JsonResponse({"status": "success"}, status=200)


def handle_subscription_canceled(payload: dict) -> HttpResponse:
    """Handle subscription.canceled webhook."""
    data = payload.get("data", {})
    subscription_id = data.get("id")

    logger.info(f"Processing subscription.canceled: {subscription_id}")

    try:
        profile = UserProfile.objects.get(
            payment_subscription_id=subscription_id, payment_provider="paddle"
        )
    except UserProfile.DoesNotExist:
        logger.error(f"No user found for subscription ID: {subscription_id}")
        return JsonResponse({"error": "Subscription not found"}, status=404)

    # Store info for email before downgrade
    old_tier = profile.account_tier

    # Get current billing period end date for the email
    billing_period = data.get("current_billing_period", {})
    ends_at = billing_period.get("ends_at")
    access_until = None
    if ends_at:
        from django.utils.dateparse import parse_datetime

        access_until = parse_datetime(ends_at)

    # Count surveys before downgrade
    from checktick_app.surveys.models import Survey

    survey_count = (
        Survey.objects.filter(owner=profile.user)
        .exclude(status=Survey.Status.CLOSED)
        .count()
    )

    # Calculate how many surveys will be auto-closed
    free_tier_limit = 3
    surveys_to_close = max(0, survey_count - free_tier_limit)

    # Downgrade to FREE tier, auto-closing excess surveys
    success, message = profile.force_downgrade_tier(UserProfile.AccountTier.FREE)

    if not success:
        logger.error(f"Failed to downgrade user {profile.user.username}: {message}")
    else:
        logger.info(f"User {profile.user.username} downgraded to FREE: {message}")

    profile.subscription_status = UserProfile.SubscriptionStatus.CANCELED
    profile.payment_subscription_id = ""
    profile.save()

    logger.info(
        f"Subscription canceled for user {profile.user.username}: downgrade_success={success}"
    )

    # Send cancellation email
    try:
        send_subscription_cancelled_email(
            profile.user,
            old_tier,
            access_until,
            survey_count,
            surveys_to_close,
            free_tier_limit,
        )
        logger.info(f"Cancellation email sent to {profile.user.email}")
    except Exception as e:
        logger.error(f"Failed to send cancellation email to {profile.user.email}: {e}")

    return JsonResponse({"status": "success"}, status=200)


def handle_subscription_past_due(payload: dict) -> HttpResponse:
    """Handle subscription.past_due webhook."""
    data = payload.get("data", {})
    subscription_id = data.get("id")

    logger.info(f"Processing subscription.past_due: {subscription_id}")

    try:
        profile = UserProfile.objects.get(
            payment_subscription_id=subscription_id, payment_provider="paddle"
        )
    except UserProfile.DoesNotExist:
        logger.error(f"No user found for subscription ID: {subscription_id}")
        return JsonResponse({"error": "Subscription not found"}, status=404)

    profile.subscription_status = UserProfile.SubscriptionStatus.PAST_DUE
    profile.save(update_fields=["subscription_status", "updated_at"])

    logger.info(f"Subscription past due for user {profile.user.username}")

    # TODO: Send email notification to user

    return JsonResponse({"status": "success"}, status=200)


def handle_transaction_completed(payload: dict) -> HttpResponse:
    """Handle transaction.completed webhook."""
    data = payload.get("data", {})
    transaction_id = data.get("id")
    customer_id = data.get("customer_id")

    logger.info(f"Processing transaction.completed: {transaction_id}")

    # Update subscription status to active if it was past due
    try:
        profile = UserProfile.objects.get(
            payment_customer_id=customer_id, payment_provider="paddle"
        )
        if profile.subscription_status == UserProfile.SubscriptionStatus.PAST_DUE:
            profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
            profile.save(update_fields=["subscription_status", "updated_at"])
            logger.info(
                f"Transaction completed, reactivated subscription for {profile.user.username}"
            )
    except UserProfile.DoesNotExist:
        logger.warning(f"No user found for customer ID in transaction: {customer_id}")

    return JsonResponse({"status": "success"}, status=200)


def handle_transaction_failed(payload: dict) -> HttpResponse:
    """Handle transaction.payment_failed webhook."""
    data = payload.get("data", {})
    transaction_id = data.get("id")
    customer_id = data.get("customer_id")

    logger.info(f"Processing transaction.payment_failed: {transaction_id}")

    # Mark subscription as past due or unpaid
    try:
        profile = UserProfile.objects.get(
            payment_customer_id=customer_id, payment_provider="paddle"
        )
        profile.subscription_status = UserProfile.SubscriptionStatus.PAST_DUE
        profile.save(update_fields=["subscription_status", "updated_at"])
        logger.info(f"Payment failed for user {profile.user.username}")
        # TODO: Send email notification
    except UserProfile.DoesNotExist:
        logger.warning(
            f"No user found for customer ID in failed transaction: {customer_id}"
        )

    return JsonResponse({"status": "success"}, status=200)


def get_tier_from_price_id(price_id: str) -> str:
    """DEPRECATED: Map payment processor price ID to CheckTick account tier.

    This function is for legacy Paddle support only.
    GoCardless uses metadata to store tier directly.

    Args:
        price_id: Payment processor price ID

    Returns:
        Account tier string or empty string if not found
    """
    # For GoCardless, tier is stored in subscription metadata
    # This function is kept for backward compatibility with any existing Paddle subscriptions
    logger.warning(
        f"get_tier_from_price_id called with {price_id} - this is deprecated for GoCardless"
    )
    return ""
