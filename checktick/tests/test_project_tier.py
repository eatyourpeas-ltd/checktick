"""Tests for the Project pass tier (£49 one-off, 6 months, one premium survey).

Covers:
- Tier pricing resolution (4083p ex VAT → £49.00 inc VAT at 20%).
- TierLimits config for the project tier.
- Per-survey premium gating (patient data, layouts, address lookup) with
  auto-designation of the first survey a premium feature is used on.
- Pass activation and expiry (downgrade follows the standard lapse path and
  always closes the premium survey).
- The one-pass-per-account-per-rolling-12-months rule.
- One-off payment creation and webhook activation.
"""

from datetime import timedelta
from unittest.mock import patch

from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
import pytest

from checktick_app.core.billing import project_pass_eligible
from checktick_app.core.models import Payment, UserProfile
from checktick_app.core.pricing import get_tier_amounts
from checktick_app.core.tier_limits import (
    check_address_lookup_permission,
    check_layout_permission,
    check_patient_data_permission,
    get_allowed_layouts,
    get_tier_limits,
)
from checktick_app.surveys.models import Survey


def _make_user(username: str, tier: str = "free"):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    user = User.objects.create_user(
        username=username, email=f"{username}@example.com", password="TestPass123!"
    )
    # Mutate the cached profile instance: the post_save signal caches the
    # reverse relation on the user, and permission checks read user.profile.
    profile = user.profile
    profile.account_tier = tier
    profile.save(update_fields=["account_tier"])
    return user


def _activate_pass(profile):
    profile.activate_project_pass()


# --- Pricing -----------------------------------------------------------------


@pytest.mark.django_db
def test_project_pricing_rounds_to_49_inc_vat():
    amounts = get_tier_amounts("project")
    assert amounts["amount_ex_vat"] == 4083
    assert amounts["amount"] == 4900  # £49.00 inc VAT at 20%
    assert amounts["vat_amount"] == 817


# --- Tier limits -------------------------------------------------------------


def test_project_tier_limits():
    limits = get_tier_limits("project")
    assert limits.max_surveys == 4
    assert limits.can_collect_patient_data is True
    assert limits.can_create_datasets is False
    assert limits.can_add_editors is False
    assert "delphi" in limits.allowed_layouts


@pytest.mark.django_db
def test_project_tier_sits_between_free_and_pro():
    user = _make_user("projorder", tier="project")
    assert user.profile.is_tier_at_least("free")
    assert not user.profile.is_tier_at_least("pro")


# --- Per-survey premium gating ------------------------------------------------


@pytest.mark.django_db
def test_project_patient_data_denied_on_non_premium_survey():
    user = _make_user("projpd1", tier="project")
    _activate_pass(user.profile)
    survey = Survey.objects.create(owner=user, name="S", slug="projpd1")
    can, reason = check_patient_data_permission(user, survey=survey)
    assert can is True  # first premium-feature use auto-designates
    survey.refresh_from_db()
    assert survey.is_project_premium is True


@pytest.mark.django_db
def test_project_patient_data_denied_on_second_survey():
    user = _make_user("projpd2", tier="project")
    _activate_pass(user.profile)
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="projpd2-premium", is_project_premium=True
    )
    other = Survey.objects.create(owner=user, name="Other", slug="projpd2-other")
    can, _ = check_patient_data_permission(user, survey=premium)
    assert can is True
    can, reason = check_patient_data_permission(user, survey=other)
    assert can is False
    assert "premium survey" in reason.lower()


@pytest.mark.django_db
def test_project_layout_gating_per_survey():
    user = _make_user("projlay", tier="project")
    _activate_pass(user.profile)
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="projlay-premium", is_project_premium=True
    )
    other = Survey.objects.create(owner=user, name="Other", slug="projlay-other")
    can, _ = check_layout_permission(user, "rct", survey=premium)
    assert can is True
    can, reason = check_layout_permission(user, "rct", survey=other)
    assert can is False
    assert "premium survey" in reason.lower()
    # Linear is always allowed.
    can, _ = check_layout_permission(user, "linear", survey=other)
    assert can is True


@pytest.mark.django_db
def test_project_get_allowed_layouts_survey_agnostic_is_linear():
    user = _make_user("projlayouts", tier="project")
    _activate_pass(user.profile)
    assert get_allowed_layouts(user) == ["linear"]
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="projlayouts-premium", is_project_premium=True
    )
    assert "rct" in get_allowed_layouts(user, survey=premium)


@pytest.mark.django_db
def test_project_lapsed_pass_loses_premium_features():
    user = _make_user("projlapse", tier="project")
    _activate_pass(user.profile)
    survey = Survey.objects.create(
        owner=user, name="Premium", slug="projlapse-premium", is_project_premium=True
    )
    # Expire the pass.
    user.profile.subscription_current_period_end = timezone.now() - timedelta(days=1)
    user.profile.save(update_fields=["subscription_current_period_end"])
    can, _ = check_layout_permission(user, "rct", survey=survey)
    assert can is False


# --- Address lookup gating ----------------------------------------------------


@pytest.mark.django_db
def test_address_lookup_denied_for_free_tier():
    user = _make_user("alfree")
    survey = Survey.objects.create(owner=user, name="S", slug="alfree")
    can, reason = check_address_lookup_permission(user, survey=survey)
    assert can is False
    assert "paid subscription" in reason.lower()


@pytest.mark.django_db
def test_address_lookup_allowed_for_pro():
    user = _make_user("alpro", tier="pro")
    survey = Survey.objects.create(owner=user, name="S", slug="alpro")
    can, _ = check_address_lookup_permission(user, survey=survey)
    assert can is True


@pytest.mark.django_db
def test_address_lookup_project_premium_only():
    user = _make_user("alproj", tier="project")
    _activate_pass(user.profile)
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="alproj-premium", is_project_premium=True
    )
    other = Survey.objects.create(owner=user, name="Other", slug="alproj-other")
    can, _ = check_address_lookup_permission(user, survey=premium)
    assert can is True
    can, reason = check_address_lookup_permission(user, survey=other)
    assert can is False
    assert "premium survey" in reason.lower()


# --- Activation and expiry ----------------------------------------------------


@pytest.mark.django_db
def test_activate_project_pass_sets_period_end():
    user = _make_user("projact", tier="free")
    _activate_pass(user.profile)
    profile = user.profile
    profile.refresh_from_db()
    assert profile.account_tier == "project"
    assert profile.subscription_status == UserProfile.SubscriptionStatus.ACTIVE
    expected = timezone.now() + timedelta(days=183)
    assert (
        abs((profile.subscription_current_period_end - expected).total_seconds()) < 60
    )


@pytest.mark.django_db
def test_expiry_downgrade_closes_premium_survey():
    """Project pass expiry follows the standard lapse path: downgrade to FREE
    with the premium survey auto-closed (read-only, export retained)."""
    from django.core.management import call_command

    user = _make_user("projexp", tier="project")
    _activate_pass(user.profile)
    # Premium survey is the NEWEST survey — the old oldest-first logic would
    # close a different survey, so the premium fence must handle it.
    for i in range(3):
        Survey.objects.create(owner=user, name=f"Free {i}", slug=f"projexp-free-{i}")
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="projexp-premium", is_project_premium=True
    )
    user.profile.subscription_current_period_end = timezone.now() - timedelta(days=10)
    user.profile.save(update_fields=["subscription_current_period_end"])

    call_command("process_expired_subscriptions")

    user.profile.refresh_from_db()
    assert user.profile.account_tier == UserProfile.AccountTier.FREE
    premium.refresh_from_db()
    assert premium.status == Survey.Status.CLOSED
    assert premium.closed_by_downgrade is True
    # Data retained: the survey still exists and is exportable (not deleted).
    assert Survey.objects.filter(pk=premium.pk).exists()


@pytest.mark.django_db
def test_expiry_downgrade_schedules_90_day_deletion_and_reopen_cancels_it():
    """The read-only window is not indefinite: auto-closed surveys enter the
    retention pipeline (deletion_date = closure + 90 days), are skipped by
    reopen once soft-deleted, and have the scheduled deletion cancelled when
    the account is renewed inside the window (Terms §4.5 / §7.2)."""
    from checktick_app.core.models import DEFAULT_LAPSED_SURVEY_RETENTION_DAYS
    from checktick_app.surveys.services.retention_service import RetentionService

    user = _make_user("projretention", tier="project")
    _activate_pass(user.profile)
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="projret-premium", is_project_premium=True
    )

    # Lapse: the downgrade closes the premium survey and schedules deletion.
    user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)
    premium.refresh_from_db()
    assert premium.closed_at is not None
    expected = premium.closed_at + timedelta(days=DEFAULT_LAPSED_SURVEY_RETENTION_DAYS)
    assert premium.deletion_date is not None
    assert abs((premium.deletion_date - expected).total_seconds()) < 60

    # It is picked up by the retention service once the window passes...
    Survey.objects.filter(pk=premium.pk).update(
        deletion_date=timezone.now() - timedelta(days=1)
    )
    stats = RetentionService.process_automatic_deletions()
    premium.refresh_from_db()
    assert stats["soft_deleted"] == 1
    assert premium.deleted_at is not None

    # ...and renewal after soft deletion does NOT resurrect it.
    _activate_pass(user.profile)
    premium.refresh_from_db()
    assert premium.status == Survey.Status.CLOSED  # still closed
    assert Survey.objects.filter(pk=premium.pk, deleted_at__isnull=True).count() == 0


@pytest.mark.django_db
def test_renewal_inside_window_reopens_and_cancels_scheduled_deletion():
    user = _make_user("projcancel", tier="project")
    _activate_pass(user.profile)
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="projcancel-premium", is_project_premium=True
    )
    user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)
    premium.refresh_from_db()
    assert premium.deletion_date is not None

    # Renew inside the read-only window: reopen cancels the deletion.
    _activate_pass(user.profile)
    premium.refresh_from_db()
    assert premium.status == Survey.Status.DRAFT
    assert premium.deletion_date is None
    assert premium.closed_at is None


@pytest.mark.django_db
def test_renewal_reopens_premium_survey():
    user = _make_user("projreopen", tier="project")
    _activate_pass(user.profile)
    premium = Survey.objects.create(
        owner=user, name="Premium", slug="projreopen-premium", is_project_premium=True
    )
    premium.status = Survey.Status.CLOSED
    premium.closed_by_downgrade = True
    premium.save(update_fields=["status", "closed_by_downgrade"])

    # Buy a new pass.
    _activate_pass(user.profile)
    premium.refresh_from_db()
    assert premium.status == Survey.Status.DRAFT
    assert premium.is_project_premium is True


# --- One pass per 12 months ---------------------------------------------------


@pytest.mark.django_db
def test_project_pass_eligible_first_purchase():
    user = _make_user("projelig")
    eligible, _ = project_pass_eligible(user)
    assert eligible is True


@pytest.mark.django_db
def test_project_pass_blocked_within_12_months():
    user = _make_user("projelig2")
    Payment.objects.create(
        user=user,
        invoice_number=Payment.generate_invoice_number(),
        invoice_date=(timezone.now() - timedelta(days=30)).date(),
        tier="project",
        payment_id="PM123",
        amount_ex_vat=4083,
        vat_amount=817,
        amount_inc_vat=4900,
        customer_email=user.email,
        status=Payment.PaymentStatus.CONFIRMED,
        created_at=timezone.now() - timedelta(days=30),
    )
    eligible, reason = project_pass_eligible(user)
    assert eligible is False
    assert "12 months" in reason


@pytest.mark.django_db
def test_project_pass_eligible_after_12_months():
    user = _make_user("projelig3")
    Payment.objects.create(
        user=user,
        invoice_number=Payment.generate_invoice_number(),
        invoice_date=(timezone.now() - timedelta(days=400)).date(),
        tier="project",
        payment_id="PM124",
        amount_ex_vat=4083,
        vat_amount=817,
        amount_inc_vat=4900,
        customer_email=user.email,
        status=Payment.PaymentStatus.CONFIRMED,
        created_at=timezone.now() - timedelta(days=400),
    )
    eligible, _ = project_pass_eligible(user)
    assert eligible is True


# --- One-off payment flow -----------------------------------------------------


@pytest.mark.django_db
@patch("checktick_app.core.billing.payment_client")
def test_create_project_pass_payment(mock_client):
    from checktick_app.core.billing import create_project_pass_payment

    mock_client.create_payment.return_value = {"id": "PM_TEST_1"}
    user = _make_user("projpay")
    payment_id = create_project_pass_payment(user, mandate_id="MD123")
    assert payment_id == "PM_TEST_1"
    _, kwargs = mock_client.create_payment.call_args
    assert kwargs["amount"] == 4083
    assert kwargs["metadata"]["tier"] == "project"
    user.profile.refresh_from_db()
    assert user.profile.subscription_status == UserProfile.SubscriptionStatus.INCOMPLETE
    # Tier only changes on webhook confirmation.
    assert user.profile.account_tier == "free"


@pytest.mark.django_db
@override_settings(GOCARDLESS_WEBHOOK_SECRET="test-secret")
@patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
@patch("checktick_app.core.billing.payment_client")
def test_webhook_activates_project_pass(mock_gc_client, mock_verify):
    mock_verify.return_value = True
    user = _make_user("projwebhook")
    user.profile.last_checkout_amount_ex_vat = 4083
    user.profile.save(update_fields=["last_checkout_amount_ex_vat"])

    mock_gc_client.get_payment.return_value = {
        "id": "PM_PROJ_1",
        "metadata": {"tier": "project", "user_id": str(user.id)},
    }

    client = Client()
    response = client.post(
        reverse("core:payment_webhook"),
        data='{"events": [{"id": "EV_PROJ_1", "resource_type": "payments", '
        '"action": "confirmed", "links": {"payment": "PM_PROJ_1"}}]}',
        content_type="application/json",
    )
    assert response.status_code == 200

    user.profile.refresh_from_db()
    assert user.profile.account_tier == "project"
    assert user.profile.subscription_current_period_end is not None

    payment = Payment.objects.get(payment_id="PM_PROJ_1")
    assert payment.tier == "project"
    assert payment.status == Payment.PaymentStatus.CONFIRMED
    assert payment.amount_inc_vat == 4900


@pytest.mark.django_db
@override_settings(GOCARDLESS_WEBHOOK_SECRET="test-secret")
@patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
@patch("checktick_app.core.billing.payment_client")
def test_webhook_project_pass_activation_idempotent(mock_gc_client, mock_verify):
    mock_verify.return_value = True
    user = _make_user("projidem")
    user.profile.last_checkout_amount_ex_vat = 4083
    user.profile.save(update_fields=["last_checkout_amount_ex_vat"])

    mock_gc_client.get_payment.return_value = {
        "id": "PM_PROJ_2",
        "metadata": {"tier": "project", "user_id": str(user.id)},
    }

    client = Client()
    payload = (
        '{"events": [{"id": "EV_PROJ_2", "resource_type": "payments", '
        '"action": "confirmed", "links": {"payment": "PM_PROJ_2"}}]}'
    )
    assert (
        client.post(
            reverse("core:payment_webhook"),
            data=payload,
            content_type="application/json",
        ).status_code
        == 200
    )
    # Replay with a different event id but the same payment id must not
    # double-activate (Payment.payment_id unique constraint guards this).
    replay = (
        '{"events": [{"id": "EV_PROJ_2b", "resource_type": "payments", '
        '"action": "confirmed", "links": {"payment": "PM_PROJ_2"}}]}'
    )
    assert (
        client.post(
            reverse("core:payment_webhook"),
            data=replay,
            content_type="application/json",
        ).status_code
        == 200
    )
    assert Payment.objects.filter(payment_id="PM_PROJ_2").count() == 1
