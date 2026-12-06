"""Tests for billing and subscription management.

Tests focus on:
1. Features are unlocked on successful subscription
2. Downgrade workflow functions correctly
3. Features are NOT unlocked on unsuccessful subscription
4. Organizations cannot downgrade
5. Payment records are created correctly
6. VAT calculations are accurate
7. CSV export contains only financial data (no PII)
8. Subscription expiry handling works correctly
"""

import csv
from datetime import date, timedelta
from io import StringIO
import json
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import Client, RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
import pytest

from checktick_app.core.admin import PaymentAdmin
from checktick_app.core.models import Payment, Promotion, UserProfile
from checktick_app.core.services.promotion_resolver import (
    resolve_effective_pricing_for_user,
)
from checktick_app.core.tier_limits import get_tier_limits
from checktick_app.surveys.models import AuditLog, Organization, Survey

User = get_user_model()


@pytest.fixture
def free_user(db):
    """Create a free tier user."""
    user = User.objects.create_user(
        username="freeuser@example.com",
        email="freeuser@example.com",
        password="TestPass123!",
    )
    user.profile.account_tier = UserProfile.AccountTier.FREE
    user.profile.save()
    return user


@pytest.fixture
def pro_user(db):
    """Create a pro tier user with active subscription."""
    user = User.objects.create_user(
        username="prouser@example.com",
        email="prouser@example.com",
        password="TestPass123!",
    )
    user.profile.account_tier = UserProfile.AccountTier.PRO
    user.profile.payment_subscription_id = "sub_test123"
    user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
    user.profile.payment_customer_id = "ctm_test123"
    user.profile.payment_provider = "paddle"
    user.profile.save()
    return user


@pytest.fixture
def org_user(db):
    """Create a user with an organization."""
    user = User.objects.create_user(
        username="orguser@example.com",
        email="orguser@example.com",
        password="TestPass123!",
    )
    org = Organization.objects.create(name="Test Organization", owner=user)
    user.profile.organization = org
    user.profile.account_tier = UserProfile.AccountTier.PRO
    user.profile.payment_subscription_id = "sub_org123"
    user.profile.payment_customer_id = "ctm_org123"
    user.profile.payment_provider = "paddle"
    user.profile.save()
    return user


class TestFeatureUnlockingOnSuccessfulSubscription:
    """Test that features are properly unlocked when subscription succeeds."""

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.send_subscription_created_email")
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_successful_subscription_upgrades_to_pro(
        self, mock_validate, mock_email, free_user
    ):
        """Test successful GoCardless subscription.created webhook upgrades user to PRO tier."""
        # Mock webhook validation to return True
        mock_validate.return_value = True

        # Set up payment mandate ID (GoCardless uses mandates)
        free_user.profile.payment_mandate_id = "MD0001"
        free_user.profile.payment_provider = "gocardless"
        free_user.profile.account_tier = (
            UserProfile.AccountTier.PRO
        )  # Set by redirect flow completion
        free_user.profile.save()

        # GoCardless sends events in an array
        payload = {
            "events": [
                {
                    "id": "EV0001",
                    "resource_type": "subscriptions",
                    "action": "created",
                    "links": {
                        "subscription": "SB0001",
                        "mandate": "MD0001",
                    },
                }
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200

        free_user.profile.refresh_from_db()
        # Verify subscription ID was stored
        assert free_user.profile.payment_subscription_id == "SB0001"
        assert (
            free_user.profile.subscription_status
            == UserProfile.SubscriptionStatus.ACTIVE
        )

        # Verify welcome email was sent
        mock_email.assert_called_once()

    @pytest.mark.django_db
    def test_pro_user_can_create_unlimited_surveys(self, pro_user):
        """Test PRO tier has unlimited survey creation."""
        limits = get_tier_limits(UserProfile.AccountTier.PRO)
        assert limits.max_surveys is None  # Unlimited

        # Create more than free tier limit (3)
        for i in range(10):
            Survey.objects.create(
                name=f"Survey {i+1}", owner=pro_user, slug=f"pro-survey-{i+1}"
            )

        assert Survey.objects.filter(owner=pro_user).count() == 10


class TestFeatureNotUnlockedOnUnsuccessfulSubscription:
    """Test that features remain locked if subscription doesn't succeed."""

    @pytest.mark.django_db
    def test_past_due_subscription_does_not_upgrade_tier(self, free_user):
        """Test subscription with past_due status doesn't upgrade user."""
        free_user.profile.payment_customer_id = "ctm_pastdue"
        free_user.profile.payment_provider = "paddle"
        free_user.profile.save()

        initial_tier = free_user.profile.account_tier

        payload = {
            "event_type": "subscription.past_due",
            "data": {
                "id": "sub_pastdue",
                "customer_id": "ctm_pastdue",
                "status": "past_due",
            },
        }

        client = Client()
        _ = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        free_user.profile.refresh_from_db()

        # Tier should remain unchanged
        assert free_user.profile.account_tier == initial_tier
        # Status may be set but tier shouldn't upgrade
        if hasattr(free_user.profile, "subscription_status"):
            assert (
                free_user.profile.subscription_status
                != UserProfile.SubscriptionStatus.ACTIVE
            )

    @pytest.mark.django_db
    def test_free_user_cannot_create_more_than_3_surveys(self, free_user):
        """Test free tier is limited to 3 surveys."""
        limits = get_tier_limits(UserProfile.AccountTier.FREE)
        assert limits.max_surveys == 3

        # Create 3 surveys (at the limit)
        for i in range(3):
            Survey.objects.create(
                name=f"Survey {i+1}", owner=free_user, slug=f"free-survey-{i+1}"
            )

        # The 4th survey creation should be prevented by application logic
        # (This is enforced in views/forms, not the model itself)
        assert Survey.objects.filter(owner=free_user).count() == 3


class TestDowngradeWorkflow:
    """Test subscription cancellation and downgrade workflow."""

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.send_subscription_cancelled_email")
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_cancel_subscription_downgrades_to_free(
        self, mock_validate, mock_email, pro_user
    ):
        """Test GoCardless subscription.cancelled webhook downgrades user to FREE."""
        # Mock webhook validation
        mock_validate.return_value = True

        # Update user to use GoCardless
        pro_user.profile.payment_provider = "gocardless"
        pro_user.profile.save()

        # Create surveys within free tier limit
        Survey.objects.create(name="Survey 1", owner=pro_user, slug="survey-1")
        Survey.objects.create(name="Survey 2", owner=pro_user, slug="survey-2")

        # GoCardless event format
        payload = {
            "events": [
                {
                    "id": "EV0002",
                    "resource_type": "subscriptions",
                    "action": "cancelled",
                    "links": {
                        "subscription": pro_user.profile.payment_subscription_id,
                    },
                }
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200

        pro_user.profile.refresh_from_db()
        # Verify downgrade to FREE
        assert pro_user.profile.account_tier == UserProfile.AccountTier.FREE
        assert (
            pro_user.profile.subscription_status
            == UserProfile.SubscriptionStatus.CANCELED
        )
        assert pro_user.profile.payment_subscription_id == ""

        # Verify cancellation email sent
        mock_email.assert_called_once()

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.send_subscription_cancelled_email")
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_cancel_auto_closes_excess_surveys(
        self, mock_validate, mock_email, pro_user
    ):
        """Test cancellation auto-closes surveys exceeding free tier limit (3)."""
        # Mock webhook validation
        mock_validate.return_value = True

        # Update user to use GoCardless
        pro_user.profile.payment_provider = "gocardless"
        pro_user.profile.save()

        # Create 5 surveys
        for i in range(5):
            Survey.objects.create(
                name=f"Survey {i+1}", owner=pro_user, slug=f"survey-{i+1}"
            )

        # GoCardless event format
        payload = {
            "events": [
                {
                    "id": "EV0003",
                    "resource_type": "subscriptions",
                    "action": "cancelled",
                    "links": {
                        "subscription": pro_user.profile.payment_subscription_id,
                    },
                }
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200

        # Should auto-close 2 surveys (5 - 3 = 2)
        closed_surveys = Survey.objects.filter(
            owner=pro_user, status=Survey.Status.CLOSED
        ).count()
        assert closed_surveys == 2

        # Email should include survey closure warning
        call_args = mock_email.call_args[0]
        assert call_args[4] == 2  # surveys_to_close parameter


class TestOrganizationDowngradeProtection:
    """Test that organization users are protected from downgrades."""

    @pytest.mark.django_db
    def test_organization_user_downgrade_preserves_org(self, org_user):
        """Test downgrade doesn't break organization structure."""
        initial_org = org_user.profile.organization

        payload = {
            "event_type": "subscription.canceled",
            "data": {
                "id": org_user.profile.payment_subscription_id,
                "status": "canceled",
                "current_billing_period": {
                    "ends_at": (timezone.now() + timedelta(days=7)).isoformat()
                },
            },
        }

        client = Client()
        _ = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        org_user.profile.refresh_from_db()

        # Organization should still exist
        assert org_user.profile.organization is not None
        assert org_user.profile.organization == initial_org
        assert Organization.objects.filter(id=initial_org.id).exists()

    @pytest.mark.django_db
    def test_org_owner_manages_subscription_for_all_members(self, org_user):
        """Test that org owner's subscription affects all org members."""
        # This is a placeholder test - actual implementation depends on your business logic
        # For now, just verify the org structure is maintained
        assert org_user.profile.organization is not None
        assert org_user.profile.organization.owner == org_user


class TestPaymentRecordCreation:
    """Test that payment records are created correctly for VAT tracking."""

    @pytest.fixture
    def pro_user_gocardless(self, db):
        """Create a pro tier user with GoCardless subscription."""
        user = User.objects.create_user(
            username="gcuser@example.com",
            email="gcuser@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.payment_subscription_id = "SB_TEST123"
        user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
        user.profile.payment_customer_id = "CU_TEST123"
        user.profile.payment_mandate_id = "MD_TEST123"
        user.profile.payment_provider = "gocardless"
        user.profile.save()
        return user

    @pytest.mark.django_db
    def test_payment_record_created_from_subscription(self, pro_user_gocardless):
        """Test Payment.create_from_subscription creates correct record."""
        payment = Payment.create_from_subscription(
            user=pro_user_gocardless,
            tier="pro",
            payment_id="PM_TEST123",
            subscription_id="SB_TEST123",
        )

        assert payment.invoice_number.startswith("INV-")
        assert payment.user == pro_user_gocardless
        assert payment.tier == "pro"
        assert payment.payment_id == "PM_TEST123"
        assert payment.subscription_id == "SB_TEST123"
        assert payment.status == Payment.PaymentStatus.CONFIRMED
        assert payment.customer_email == pro_user_gocardless.email

    @pytest.mark.django_db
    def test_payment_vat_calculation_correct(self, pro_user_gocardless):
        """Test VAT amounts are calculated correctly for pro tier.

        The inc-VAT amount is derived from amount_ex_vat and settings.VAT_RATE
        via checktick_app.core.pricing, so the assertions are computed from
        the configured values rather than hardcoded.
        """
        from checktick_app.core.pricing import get_tier_amounts

        expected = get_tier_amounts("pro")
        payment = Payment.create_from_subscription(
            user=pro_user_gocardless,
            tier="pro",
            payment_id="PM_TEST456",
            subscription_id="SB_TEST456",
        )

        assert payment.amount_ex_vat == expected["amount_ex_vat"]
        assert payment.amount_inc_vat == expected["amount"]
        assert payment.vat_amount == expected["vat_amount"]
        assert float(payment.vat_rate) == float(settings.VAT_RATE)
        # Sanity check at the default 20% rate: £10 ex VAT -> £12 inc VAT.
        if float(settings.VAT_RATE) == 0.20:
            assert payment.amount_ex_vat == 1000
            assert payment.amount_inc_vat == 1200
            assert payment.vat_amount == 200

    @pytest.mark.django_db
    def test_payment_display_methods(self, pro_user_gocardless):
        """Test payment display methods format correctly."""
        from checktick_app.core.pricing import get_tier_amounts

        expected = get_tier_amounts("pro")
        payment = Payment.create_from_subscription(
            user=pro_user_gocardless,
            tier="pro",
            payment_id="PM_TEST789",
            subscription_id="SB_TEST789",
        )

        assert (
            payment.get_amount_ex_vat_display()
            == f"£{expected['amount_ex_vat'] / 100:.2f}"
        )
        assert (
            payment.get_vat_amount_display() == f"£{expected['vat_amount'] / 100:.2f}"
        )
        assert (
            payment.get_amount_inc_vat_display() == f"£{expected['amount'] / 100:.2f}"
        )
        assert (
            payment.get_vat_rate_display() == f"{int(float(settings.VAT_RATE) * 100)}%"
        )

    @pytest.mark.django_db
    def test_team_tier_vat_calculation(self, db):
        """Test VAT calculation for team tiers."""
        from checktick_app.core.pricing import get_tier_amounts

        user = User.objects.create_user(
            username="teamuser@example.com",
            email="teamuser@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.TEAM_SMALL
        user.profile.save()

        expected = get_tier_amounts("team_small")
        payment = Payment.create_from_subscription(
            user=user,
            tier="team_small",
            payment_id="PM_TEAM123",
            subscription_id="SB_TEAM123",
        )

        assert payment.amount_ex_vat == expected["amount_ex_vat"]
        assert payment.amount_inc_vat == expected["amount"]
        assert payment.vat_amount == expected["vat_amount"]
        # Sanity check at the default 20% rate: £62.50 ex VAT -> £75 inc VAT.
        if float(settings.VAT_RATE) == 0.20:
            assert payment.amount_ex_vat == 6250
            assert payment.amount_inc_vat == 7500
            assert payment.vat_amount == 1250

    @pytest.mark.django_db
    def test_payment_with_percent_discount_promotion_applies_vat_to_discounted_amount(
        self, pro_user_gocardless
    ):
        """VAT must be computed on the promotion-discounted ex-VAT amount.

        Scenario: Pro tier (£20 ex VAT) with a 25% discount promotion.
        Expected: ex-VAT = £15.00, VAT = £3.00, inc-VAT = £18.00 (at 20%).
        """
        from checktick_app.core.models import Promotion

        promotion = Promotion.objects.create(
            name="25% off Pro",
            scope_type=Promotion.ScopeType.TIER,
            target_tier="pro",
            effect_type=Promotion.EffectType.PERCENT_DISCOUNT,
            effect_value="25.00",
            is_active=True,
        )

        # Simulate the resolved pricing that checkout would produce.
        # Base: £20 ex VAT / £24 inc VAT. 25% discount on both: £15 / £18.
        payment = Payment.create_from_subscription(
            user=pro_user_gocardless,
            tier="pro",
            payment_id="PM_PROMO_PCT",
            subscription_id="SB_PROMO_PCT",
            resolved_amount_ex_vat=1500,
            applied_promotion=promotion,
            effective_tier="pro",
        )

        assert payment.amount_ex_vat == 1500  # £15.00 ex VAT (discounted)
        assert payment.vat_amount == 300  # £3.00 VAT (20% of £15)
        assert payment.amount_inc_vat == 1800  # £18.00 inc VAT
        assert float(payment.vat_rate) == float(settings.VAT_RATE)
        assert payment.applied_promotion_id == promotion.id
        assert payment.effective_tier == "pro"

    @pytest.mark.django_db
    def test_payment_with_fixed_discount_promotion_applies_vat_to_discounted_amount(
        self, pro_user_gocardless
    ):
        """Fixed-discount promotions reduce the ex-VAT amount; VAT follows.

        Scenario: Pro tier (£20 ex VAT) with a £5 fixed discount.
        Expected: ex-VAT = £15.00, VAT = £3.00, inc-VAT = £18.00 (at 20%).
        """
        from checktick_app.core.models import Promotion

        promotion = Promotion.objects.create(
            name="£5 off Pro",
            scope_type=Promotion.ScopeType.TIER,
            target_tier="pro",
            effect_type=Promotion.EffectType.FIXED_DISCOUNT,
            effect_value="5.00",
            is_active=True,
        )

        payment = Payment.create_from_subscription(
            user=pro_user_gocardless,
            tier="pro",
            payment_id="PM_PROMO_FIXED",
            subscription_id="SB_PROMO_FIXED",
            resolved_amount_ex_vat=1500,
            applied_promotion=promotion,
            effective_tier="pro",
        )

        assert payment.amount_ex_vat == 1500
        assert payment.vat_amount == 300
        assert payment.amount_inc_vat == 1800
        assert payment.applied_promotion_id == promotion.id

    @pytest.mark.django_db
    def test_payment_with_set_price_promotion_uses_promotion_value_as_inc_vat(
        self, pro_user_gocardless
    ):
        """set_price promotions fix the inc-VAT amount; ex-VAT is derived.

        Scenario: Pro tier with a "Now £15/month" set_price promotion.
        The £15 is the inc-VAT amount charged to the customer. Ex-VAT is
        derived from it via VAT_RATE: £15 / 1.20 = £12.50.
        """
        from checktick_app.core.models import Promotion

        promotion = Promotion.objects.create(
            name="Pro for £15",
            scope_type=Promotion.ScopeType.TIER,
            target_tier="pro",
            effect_type=Promotion.EffectType.SET_PRICE,
            effect_value="15.00",
            is_active=True,
        )

        # set_price promotions set both ex-VAT and inc-VAT to the promotion
        # value in the resolver. We pass both explicitly.
        payment = Payment.create_from_subscription(
            user=pro_user_gocardless,
            tier="pro",
            payment_id="PM_PROMO_SET",
            subscription_id="SB_PROMO_SET",
            resolved_amount_ex_vat=1500,
            resolved_amount_inc_vat=1500,
            applied_promotion=promotion,
            effective_tier="pro",
        )

        assert payment.amount_inc_vat == 1500  # £15.00 as set by promotion
        assert payment.amount_ex_vat == 1500  # ex-VAT matches (set_price semantics)
        assert payment.vat_amount == 0  # No VAT breakdown for set_price
        assert payment.applied_promotion_id == promotion.id

    @pytest.mark.django_db
    def test_payment_without_promotion_context_falls_back_to_base_tier(
        self, pro_user_gocardless
    ):
        """When no resolved pricing is passed, fall back to base tier pricing.

        This is the backwards-compatible path for subscriptions created before
        the promotion-tracking fix, or for code paths that don't resolve
        promotions.
        """
        from checktick_app.core.pricing import get_tier_amounts

        expected = get_tier_amounts("pro")
        payment = Payment.create_from_subscription(
            user=pro_user_gocardless,
            tier="pro",
            payment_id="PM_NO_PROMO",
            subscription_id="SB_NO_PROMO",
        )

        assert payment.amount_ex_vat == expected["amount_ex_vat"]
        assert payment.amount_inc_vat == expected["amount"]
        assert payment.vat_amount == expected["vat_amount"]
        assert payment.applied_promotion_id is None
        assert payment.effective_tier == "pro"

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_payment_confirmed_webhook_creates_payment_record(
        self, mock_validate, pro_user_gocardless
    ):
        """Test GoCardless payment.confirmed webhook creates Payment record."""
        mock_validate.return_value = True

        # No payment records initially
        assert Payment.objects.count() == 0

        payload = {
            "events": [
                {
                    "id": "EV_CONFIRM",
                    "resource_type": "payments",
                    "action": "confirmed",
                    "links": {
                        "payment": "PM_WEBHOOK123",
                        "subscription": pro_user_gocardless.profile.payment_subscription_id,
                    },
                }
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200

        # Payment record should be created
        assert Payment.objects.count() == 1
        payment = Payment.objects.first()
        assert payment.payment_id == "PM_WEBHOOK123"
        assert payment.user == pro_user_gocardless

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_payment_confirmed_webhook_uses_cached_annual_billing_cycle(
        self, mock_validate, pro_user_gocardless
    ):
        """Webhook creates Payment with billing_cycle from cached profile."""
        mock_validate.return_value = True

        # Simulate an annual checkout having cached the billing cycle
        profile = pro_user_gocardless.profile
        profile.last_checkout_billing_cycle = "annual"
        profile.last_checkout_amount_ex_vat = 19200  # £192 ex VAT (annual discounted)
        profile.save(
            update_fields=[
                "last_checkout_billing_cycle",
                "last_checkout_amount_ex_vat",
            ]
        )

        payload = {
            "events": [
                {
                    "id": "EV_CONFIRM_ANNUAL",
                    "resource_type": "payments",
                    "action": "confirmed",
                    "links": {
                        "payment": "PM_WEBHOOK_ANNUAL",
                        "subscription": profile.payment_subscription_id,
                    },
                }
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200
        assert Payment.objects.count() == 1
        payment = Payment.objects.first()
        assert payment.billing_cycle == "annual"
        # Should use the cached annual ex-VAT amount, not the monthly base
        assert payment.amount_ex_vat == 19200
        assert payment.amount_inc_vat == 23040  # £230.40 inc VAT at 20%


class TestRefundWebhookLifecycle:
    """Test refund lifecycle updates driven by payment provider webhooks."""

    @pytest.fixture
    def refund_payment(self, db):
        user = User.objects.create_user(
            username="refund-user@example.com",
            email="refund-user@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.payment_provider = "gocardless"
        user.profile.save()

        return Payment.objects.create(
            user=user,
            invoice_number="INV-REFUND-WEBHOOK",
            invoice_date=date(2026, 2, 1),
            payment_provider="gocardless",
            payment_id="PM-REFUND-WEBHOOK",
            subscription_id="SB-REFUND-WEBHOOK",
            tier="pro",
            amount_ex_vat=500,
            vat_amount=100,
            amount_inc_vat=600,
            vat_rate=0.20,
            currency="GBP",
            customer_email=user.email,
            customer_name=user.username,
            status=Payment.PaymentStatus.CONFIRMED,
        )

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_refund_created_marks_payment_refunded(self, mock_validate, refund_payment):
        """Refund created events should move the local payment into refunded state."""
        mock_validate.return_value = True

        payload = {
            "events": [
                {
                    "id": "EV-REF-CREATED",
                    "resource_type": "refunds",
                    "action": "created",
                    "links": {"refund": "RF-CREATED-1"},
                    "resource_metadata": {
                        "payment_record_id": str(refund_payment.id),
                        "reason": "Promotion correction",
                    },
                }
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200
        refund_payment.refresh_from_db()
        assert refund_payment.status == Payment.PaymentStatus.REFUNDED
        assert AuditLog.objects.filter(
            metadata__provider_refund_id="RF-CREATED-1",
            metadata__refund_event_action="created",
            metadata__payment_id=str(refund_payment.id),
        ).exists()

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.send_refund_processed_email")
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_refund_paid_sends_customer_notification_once(
        self, mock_validate, mock_refund_email, refund_payment
    ):
        """Refund paid events should notify the customer once even if webhooks retry."""
        mock_validate.return_value = True
        refund_payment.status = Payment.PaymentStatus.REFUNDED
        refund_payment.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            actor=None,
            scope=AuditLog.Scope.ACCOUNT,
            action=AuditLog.Action.PROMOTION_RECONCILED,
            severity=AuditLog.Severity.INFO,
            message="Refund requested via admin.",
            metadata={
                "payment_id": str(refund_payment.id),
                "provider_refund_id": "RF-PAID-1",
            },
        )

        payload = {
            "events": [
                {
                    "id": "EV-REF-PAID",
                    "resource_type": "refunds",
                    "action": "paid",
                    "links": {"refund": "RF-PAID-1"},
                }
            ]
        }

        client = Client()
        first_response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        second_response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert first_response.status_code == 200
        assert second_response.status_code == 200
        mock_refund_email.assert_called_once_with(
            user=refund_payment.user,
            payment=refund_payment,
            refund_reason="",
        )
        assert (
            AuditLog.objects.filter(
                metadata__provider_refund_id="RF-PAID-1",
                metadata__refund_event_action="paid",
            ).count()
            == 1
        )

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_refund_failed_restores_confirmed_status(
        self, mock_validate, refund_payment
    ):
        """Refund failure events should restore the local payment to confirmed."""
        mock_validate.return_value = True
        refund_payment.status = Payment.PaymentStatus.REFUNDED
        refund_payment.save(update_fields=["status", "updated_at"])

        AuditLog.objects.create(
            actor=None,
            scope=AuditLog.Scope.ACCOUNT,
            action=AuditLog.Action.PROMOTION_RECONCILED,
            severity=AuditLog.Severity.INFO,
            message="Refund requested via admin.",
            metadata={
                "payment_id": str(refund_payment.id),
                "provider_refund_id": "RF-FAILED-1",
            },
        )

        payload = {
            "events": [
                {
                    "id": "EV-REF-FAILED",
                    "resource_type": "refunds",
                    "action": "failed",
                    "links": {"refund": "RF-FAILED-1"},
                }
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200
        refund_payment.refresh_from_db()
        assert refund_payment.status == Payment.PaymentStatus.CONFIRMED
        assert AuditLog.objects.filter(
            metadata__provider_refund_id="RF-FAILED-1",
            metadata__refund_event_action="failed",
        ).exists()


class TestWebhookSignatureSecurity:
    """Test webhook signature verification failure modes."""

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_payment_webhook_rejects_invalid_signature(self, mock_verify):
        """Webhook endpoint should reject requests when signature verification fails."""
        mock_verify.return_value = False

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps({"events": []}),
            content_type="application/json",
        )

        assert response.status_code == 403

    @pytest.mark.django_db
    @override_settings(PAYMENT_WEBHOOK_SECRET="", DEBUG=False)
    def test_verify_signature_fails_without_configured_secret(self):
        """Signature verification must fail when webhook secret is missing."""
        from checktick_app.core.views_billing import (
            verify_gocardless_webhook_signature,
        )

        factory = RequestFactory()
        request = factory.post(
            reverse("core:payment_webhook"),
            data=json.dumps({"events": []}),
            content_type="application/json",
            HTTP_WEBHOOK_SIGNATURE="dummy-signature",
        )

        assert verify_gocardless_webhook_signature(request) is False

    @pytest.mark.django_db
    @override_settings(PAYMENT_WEBHOOK_SECRET="", DEBUG=True)
    def test_verify_signature_still_fails_in_debug_without_secret(self):
        """Debug mode should not bypass webhook secret requirements."""
        from checktick_app.core.views_billing import (
            verify_gocardless_webhook_signature,
        )

        factory = RequestFactory()
        request = factory.post(
            reverse("core:payment_webhook"),
            data=json.dumps({"events": []}),
            content_type="application/json",
            HTTP_WEBHOOK_SIGNATURE="dummy-signature",
        )

        assert verify_gocardless_webhook_signature(request) is False


class TestWebhookReplayProtection:
    """F14: GoCardless webhook must reject replayed events.

    The webhook signature only proves the body was signed with the webhook
    secret; it does not prevent a captured body+signature from being replayed.
    Each GoCardless event carries a unique ``id`` (``EV...``). The handler
    must record every processed event id and skip re-processing on replay so
    that a captured webhook cannot duplicate payment records, re-send welcome
    emails, or re-trigger other side effects.
    """

    @pytest.fixture
    def gocardless_user(self, db):
        """Pro user with a GoCardless subscription and mandate."""
        user = User.objects.create_user(
            username="replay@example.com",
            email="replay@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.payment_subscription_id = "SB_REPLAY"
        user.profile.payment_mandate_id = "MD_REPLAY"
        user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
        user.profile.payment_customer_id = "CU_REPLAY"
        user.profile.payment_provider = "gocardless"
        user.profile.save()
        return user

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.send_subscription_created_email")
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_replayed_subscription_created_event_does_not_resend_email(
        self, mock_validate, mock_email, gocardless_user
    ):
        """Replaying a subscriptions.created event must not re-send the welcome email."""
        mock_validate.return_value = True

        payload = {
            "events": [
                {
                    "id": "EV_REPLAY_SUB",
                    "resource_type": "subscriptions",
                    "action": "created",
                    "links": {
                        "subscription": "SB_REPLAY_NEW",
                        "mandate": "MD_REPLAY",
                    },
                }
            ]
        }

        client = Client()
        first = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        second = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert first.status_code == 200
        assert second.status_code == 200
        # Welcome email must be sent exactly once, not on replay.
        assert mock_email.call_count == 1

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_replayed_payment_confirmed_event_does_not_duplicate_audit_side_effects(
        self, mock_validate, gocardless_user
    ):
        """Replaying a payments.confirmed event must not re-run the handler.

        Even though ``handle_gocardless_payment_confirmed`` guards against
        duplicate ``Payment`` rows via ``payment_id``, the surrounding handler
        still re-runs (e.g. reactivating a PAST_DUE subscription, logging).
        The event-id idempotency check must short-circuit the whole handler on
        replay.
        """
        mock_validate.return_value = True

        # Mark the subscription past_due so the confirmed handler has a
        # visible side effect (it flips it back to ACTIVE).
        profile = gocardless_user.profile
        profile.subscription_status = UserProfile.SubscriptionStatus.PAST_DUE
        profile.save(update_fields=["subscription_status", "updated_at"])

        payload = {
            "events": [
                {
                    "id": "EV_REPLAY_PAY",
                    "resource_type": "payments",
                    "action": "confirmed",
                    "links": {
                        "payment": "PM_REPLAY",
                        "subscription": "SB_REPLAY",
                    },
                }
            ]
        }

        client = Client()
        first = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )
        # Flip back to PAST_DUE to make a second replay observable.
        profile.refresh_from_db()
        assert profile.subscription_status == UserProfile.SubscriptionStatus.ACTIVE
        profile.subscription_status = UserProfile.SubscriptionStatus.PAST_DUE
        profile.save(update_fields=["subscription_status", "updated_at"])

        second = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert first.status_code == 200
        assert second.status_code == 200
        # The replay must NOT have re-activated the subscription.
        profile.refresh_from_db()
        assert profile.subscription_status == UserProfile.SubscriptionStatus.PAST_DUE
        # And no duplicate Payment record.
        assert Payment.objects.filter(payment_id="PM_REPLAY").count() == 1

    @pytest.mark.django_db
    @patch("checktick_app.core.views_billing.verify_gocardless_webhook_signature")
    def test_distinct_events_in_same_webhook_are_all_processed(
        self, mock_validate, gocardless_user
    ):
        """The idempotency guard must not block distinct event ids in one webhook."""
        mock_validate.return_value = True

        payload = {
            "events": [
                {
                    "id": "EV_MULTI_1",
                    "resource_type": "payments",
                    "action": "confirmed",
                    "links": {
                        "payment": "PM_MULTI_1",
                        "subscription": "SB_REPLAY",
                    },
                },
                {
                    "id": "EV_MULTI_2",
                    "resource_type": "payments",
                    "action": "confirmed",
                    "links": {
                        "payment": "PM_MULTI_2",
                        "subscription": "SB_REPLAY",
                    },
                },
            ]
        }

        client = Client()
        response = client.post(
            reverse("core:payment_webhook"),
            data=json.dumps(payload),
            content_type="application/json",
        )

        assert response.status_code == 200
        assert (
            Payment.objects.filter(payment_id__in=["PM_MULTI_1", "PM_MULTI_2"]).count()
            == 2
        )

    @pytest.mark.django_db
    def test_duplicate_provider_payment_id_rejected_by_unique_constraint(self, db):
        """F14 defence-in-depth: two Payment rows with the same non-empty provider payment_id must be rejected.

        The ``WebhookEvent`` idempotency guard is the primary defence, but a
        partial unique constraint on ``Payment.payment_id`` is the second
        layer so a replayed ``payments.confirmed`` cannot create a duplicate
        Payment row even if the idempotency record is missing.
        """
        from django.db import IntegrityError, transaction as db_transaction

        user = User.objects.create_user(
            username="dup@example.com",
            email="dup@example.com",
            password="TestPass123!",
        )
        Payment.objects.create(
            user=user,
            invoice_number="INV-DUP-1",
            invoice_date=date(2026, 8, 2),
            payment_provider="gocardless",
            payment_id="PM_DUP_UNIQUE",
            subscription_id="SB_DUP",
            tier="pro",
            amount_ex_vat=2000,
            vat_amount=400,
            amount_inc_vat=2400,
            vat_rate=0.20,
            currency="GBP",
            customer_email=user.email,
            customer_name=user.username,
            status=Payment.PaymentStatus.CONFIRMED,
        )

        with pytest.raises(IntegrityError):
            with db_transaction.atomic():
                Payment.objects.create(
                    user=user,
                    invoice_number="INV-DUP-2",
                    invoice_date=date(2026, 8, 2),
                    payment_provider="gocardless",
                    payment_id="PM_DUP_UNIQUE",
                    subscription_id="SB_DUP",
                    tier="pro",
                    amount_ex_vat=2000,
                    vat_amount=400,
                    amount_inc_vat=2400,
                    vat_rate=0.20,
                    currency="GBP",
                    customer_email=user.email,
                    customer_name=user.username,
                    status=Payment.PaymentStatus.CONFIRMED,
                )

    @pytest.mark.django_db
    def test_blank_provider_payment_id_allows_multiple_manual_payments(self, db):
        """Manual/offline payments with a blank payment_id must remain allowed.

        The unique constraint is partial (``payment_id__gt=""``) so the
        platform admin refund view and refundable-payments query — which both
        anticipate blank ``payment_id`` records — keep working.
        """
        user = User.objects.create_user(
            username="manual@example.com",
            email="manual@example.com",
            password="TestPass123!",
        )
        for i in range(2):
            Payment.objects.create(
                user=user,
                invoice_number=f"INV-MANUAL-{i}",
                invoice_date=date(2026, 8, 2),
                payment_provider="manual",
                payment_id="",
                subscription_id="",
                tier="pro",
                amount_ex_vat=2000,
                vat_amount=400,
                amount_inc_vat=2400,
                vat_rate=0.20,
                currency="GBP",
                customer_email=user.email,
                customer_name=user.username,
                status=Payment.PaymentStatus.CONFIRMED,
            )

        assert Payment.objects.filter(payment_id="").count() == 2


class TestVATCSVExport:
    """Test CSV export for VAT returns contains only financial data."""

    @pytest.fixture
    def sample_payments(self, db):
        """Create sample payments for export testing."""
        user1 = User.objects.create_user(
            username="user1@example.com",
            email="user1@example.com",
            password="TestPass123!",
        )
        user2 = User.objects.create_user(
            username="user2@example.com",
            email="user2@example.com",
            password="TestPass123!",
        )

        # Create confirmed payments
        p1 = Payment.objects.create(
            user=user1,
            invoice_number="INV-20251201-ABC12345",
            invoice_date=date.today(),
            tier="pro",
            amount_ex_vat=500,
            vat_amount=100,
            amount_inc_vat=600,
            vat_rate=0.20,
            customer_email="user1@example.com",
            customer_name="User One",
            subscription_id="SB_001",
            payment_id="PM_001",
            status=Payment.PaymentStatus.CONFIRMED,
        )
        p2 = Payment.objects.create(
            user=user2,
            invoice_number="INV-20251202-DEF67890",
            invoice_date=date.today(),
            tier="team_small",
            amount_ex_vat=2500,
            vat_amount=500,
            amount_inc_vat=3000,
            vat_rate=0.20,
            customer_email="user2@example.com",
            customer_name="User Two",
            subscription_id="SB_002",
            payment_id="PM_002",
            status=Payment.PaymentStatus.CONFIRMED,
        )

        return [p1, p2]

    @pytest.mark.django_db
    def test_csv_export_excludes_personal_data(self, sample_payments):
        """Test CSV export does not include customer email or name."""
        admin = PaymentAdmin(Payment, AdminSite())
        factory = RequestFactory()
        request = factory.get("/admin/core/payment/")
        request.user = MagicMock()

        queryset = Payment.objects.all()
        response = admin._generate_csv(queryset, "test.csv")

        content = response.content.decode("utf-8")

        # Should NOT contain email addresses
        assert "user1@example.com" not in content
        assert "user2@example.com" not in content

        # Should NOT contain customer names
        assert "User One" not in content
        assert "User Two" not in content

        # SHOULD contain financial data
        assert "INV-20251201-ABC12345" in content
        assert "5.00" in content  # Amount ex VAT
        assert "1.00" in content  # VAT amount
        assert "6.00" in content  # Total inc VAT

    @pytest.mark.django_db
    def test_csv_export_contains_required_vat_fields(self, sample_payments):
        """Test CSV export contains all fields required for VAT return."""
        admin = PaymentAdmin(Payment, AdminSite())
        factory = RequestFactory()
        request = factory.get("/admin/core/payment/")
        request.user = MagicMock()

        queryset = Payment.objects.all()
        response = admin._generate_csv(queryset, "test.csv")

        content = response.content.decode("utf-8")
        reader = csv.reader(StringIO(content))
        rows = list(reader)
        header = rows[0]

        # Check required columns for VAT return
        assert "Invoice Number" in header
        assert "Invoice Date" in header
        assert "Amount (ex VAT) GBP" in header
        assert "VAT Rate %" in header
        assert "VAT Amount GBP" in header
        assert "Total (inc VAT) GBP" in header

        # Personal data columns should NOT be present
        assert "Customer Email" not in header
        assert "Customer Name" not in header

    @pytest.mark.django_db
    def test_csv_export_totals_correct(self, sample_payments):
        """Test CSV export totals are calculated correctly."""
        admin = PaymentAdmin(Payment, AdminSite())
        factory = RequestFactory()
        request = factory.get("/admin/core/payment/")
        request.user = MagicMock()

        queryset = Payment.objects.all()
        response = admin._generate_csv(queryset, "test.csv")

        content = response.content.decode("utf-8")
        reader = csv.reader(StringIO(content))
        rows = list(reader)

        # Find totals row
        totals_row = None
        for row in rows:
            if row and row[0] == "TOTALS":
                totals_row = row
                break

        assert totals_row is not None
        # Total ex VAT: 5.00 + 25.00 = 30.00
        assert "30.00" in totals_row
        # Total VAT: 1.00 + 5.00 = 6.00
        assert "6.00" in totals_row
        # Total inc VAT: 6.00 + 30.00 = 36.00
        assert "36.00" in totals_row


class TestSubscriptionExpiryCommand:
    """Test the process_expired_subscriptions management command."""

    @pytest.fixture
    def expired_user(self, db):
        """Create a user with an expired subscription."""
        user = User.objects.create_user(
            username="expired@example.com",
            email="expired@example.com",
            password="TestPass123!",
        )
        # Subscription ended 2 days ago (GoCardless — no grace period)
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.subscription_status = UserProfile.SubscriptionStatus.CANCELED
        user.profile.payment_subscription_id = "sub_expired_test"
        user.profile.payment_provider = "gocardless"
        user.profile.subscription_current_period_end = timezone.now() - timedelta(
            days=2
        )
        user.profile.save()
        return user

    @pytest.fixture
    def past_due_user(self, db):
        """Create a user with past due subscription (within grace period)."""
        user = User.objects.create_user(
            username="pastdue@example.com",
            email="pastdue@example.com",
            password="TestPass123!",
        )
        # Past due but within 7 day grace period
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.subscription_status = UserProfile.SubscriptionStatus.PAST_DUE
        user.profile.subscription_current_period_end = timezone.now() - timedelta(
            days=3
        )
        user.profile.save()
        return user

    @pytest.fixture
    def past_due_expired_user(self, db):
        """Create a user with past due subscription (grace period expired)."""
        user = User.objects.create_user(
            username="pastdueexpired@example.com",
            email="pastdueexpired@example.com",
            password="TestPass123!",
        )
        # Past due and grace period expired
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.subscription_status = UserProfile.SubscriptionStatus.PAST_DUE
        user.profile.subscription_current_period_end = timezone.now() - timedelta(
            days=10
        )
        user.profile.save()
        # Manually set updated_at to simulate being past_due for > 7 days
        UserProfile.objects.filter(pk=user.profile.pk).update(
            updated_at=timezone.now() - timedelta(days=10)
        )
        user.profile.refresh_from_db()
        return user

    @pytest.mark.django_db
    @patch("checktick_app.core.email_utils.send_subscription_expired_email")
    def test_expired_subscription_downgrades_user(self, mock_email, expired_user):
        """Test expired subscription downgrades user to free tier."""
        from django.core.management import call_command

        # Create some surveys
        for i in range(5):
            Survey.objects.create(
                name=f"Survey {i+1}", owner=expired_user, slug=f"expired-survey-{i+1}"
            )

        call_command("process_expired_subscriptions")

        expired_user.profile.refresh_from_db()
        assert expired_user.profile.account_tier == UserProfile.AccountTier.FREE

        # 2 surveys should be closed (5 - 3 free limit = 2)
        closed = Survey.objects.filter(
            owner=expired_user, status=Survey.Status.CLOSED
        ).count()
        assert closed == 2

    @pytest.mark.django_db
    def test_past_due_within_grace_period_not_downgraded(self, past_due_user):
        """Test past due user within grace period is not downgraded."""
        from django.core.management import call_command

        initial_tier = past_due_user.profile.account_tier

        call_command("process_expired_subscriptions")

        past_due_user.profile.refresh_from_db()
        assert past_due_user.profile.account_tier == initial_tier

    @pytest.mark.django_db
    @patch("checktick_app.core.email_utils.send_subscription_expired_email")
    def test_past_due_grace_period_expired_downgrades(
        self, mock_email, past_due_expired_user
    ):
        """Test past due user after grace period is downgraded."""
        from django.core.management import call_command

        call_command("process_expired_subscriptions")

        past_due_expired_user.profile.refresh_from_db()
        assert (
            past_due_expired_user.profile.account_tier == UserProfile.AccountTier.FREE
        )


@pytest.mark.django_db
class TestSurveyReopenOnUpgrade:
    """Test UserProfile.reopen_surveys_on_upgrade and the closed_by_downgrade flag.

    Covers the re-open-on-resubscribe workflow:
    - force_downgrade_tier sets closed_by_downgrade=True on auto-closed surveys.
    - reopen_surveys_on_upgrade reopens only auto-closed surveys, up to the
      new tier's max_surveys limit, in newest-first order.
    - User-closed surveys are left untouched.
    - Re-opened surveys return to DRAFT (not auto-published).
    """

    @pytest.fixture
    def pro_user(db):
        user = User.objects.create_user(
            username="reopen-pro@example.com",
            email="reopen-pro@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
        user.profile.save()
        return user

    def test_force_downgrade_sets_closed_by_downgrade_flag(self, pro_user):
        """Auto-closed surveys are flagged closed_by_downgrade=True."""
        for i in range(5):
            Survey.objects.create(
                name=f"Survey {i + 1}",
                owner=pro_user,
                slug=f"reopen-survey-{i + 1}",
            )

        pro_user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)

        closed = Survey.objects.filter(owner=pro_user, status=Survey.Status.CLOSED)
        assert closed.count() == 2  # 5 - 3 free limit
        assert all(s.closed_by_downgrade for s in closed)

    def test_reopen_on_upgrade_reopens_auto_closed_surveys(self, pro_user):
        """Re-subscribing to Pro reopens all auto-closed surveys."""
        for i in range(5):
            Survey.objects.create(
                name=f"Survey {i + 1}",
                owner=pro_user,
                slug=f"reopen-survey-{i + 1}",
            )
        pro_user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)
        assert (
            Survey.objects.filter(owner=pro_user, status=Survey.Status.CLOSED).count()
            == 2
        )

        reopened = pro_user.profile.reopen_surveys_on_upgrade(
            UserProfile.AccountTier.PRO
        )

        assert reopened == 2
        assert (
            Survey.objects.filter(owner=pro_user, status=Survey.Status.CLOSED).count()
            == 0
        )
        # Re-opened surveys return to DRAFT, not PUBLISHED.
        reopened_surveys = Survey.objects.filter(
            owner=pro_user, status=Survey.Status.DRAFT
        )
        assert reopened_surveys.count() == 5

    def test_reopen_does_not_touch_user_closed_surveys(self, pro_user):
        """Surveys the user closed manually stay closed on re-subscription."""
        for i in range(5):
            Survey.objects.create(
                name=f"Survey {i + 1}",
                owner=pro_user,
                slug=f"reopen-survey-{i + 1}",
            )
        # User manually closes one survey (not via downgrade).
        manual = Survey.objects.filter(owner=pro_user).first()
        manual.status = Survey.Status.CLOSED
        manual.closed_by_downgrade = False
        manual.save(update_fields=["status", "closed_by_downgrade"])

        # Downgrade closes 2 more (4 active - 3 free limit = 1, but we have
        # 4 active after manual close, so 1 auto-closed).
        pro_user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)
        auto_closed = Survey.objects.filter(
            owner=pro_user, status=Survey.Status.CLOSED, closed_by_downgrade=True
        )
        assert auto_closed.count() == 1

        reopened = pro_user.profile.reopen_surveys_on_upgrade(
            UserProfile.AccountTier.PRO
        )
        assert reopened == 1

        # Manual closure stays closed.
        manual.refresh_from_db()
        assert manual.status == Survey.Status.CLOSED
        assert manual.closed_by_downgrade is False

    def test_reopen_respects_new_tier_limit(self, pro_user):
        """Reopen caps at the new tier's max_surveys limit."""
        # Pro has unlimited surveys, but free has 3. Downgrade from pro with
        # 7 surveys closes 4. Re-subscribing to free (limit 3) reopens 0
        # because the 3 active surveys already fill the limit.
        for i in range(7):
            Survey.objects.create(
                name=f"Survey {i + 1}",
                owner=pro_user,
                slug=f"reopen-survey-{i + 1}",
            )
        pro_user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)
        assert (
            Survey.objects.filter(
                owner=pro_user,
                status=Survey.Status.CLOSED,
                closed_by_downgrade=True,
            ).count()
            == 4
        )

        # Re-subscribe to free (limit 3). 3 active surveys already, so 0
        # can be re-opened.
        reopened = pro_user.profile.reopen_surveys_on_upgrade(
            UserProfile.AccountTier.FREE
        )
        assert reopened == 0
        assert (
            Survey.objects.filter(
                owner=pro_user,
                status=Survey.Status.CLOSED,
                closed_by_downgrade=True,
            ).count()
            == 4
        )

    def test_reopen_no_auto_closed_surveys_returns_zero(self, pro_user):
        """reopen_surveys_on_upgrade returns 0 when nothing to re-open."""
        reopened = pro_user.profile.reopen_surveys_on_upgrade(
            UserProfile.AccountTier.PRO
        )
        assert reopened == 0

    def test_reopen_invalid_tier_returns_zero(self, pro_user):
        """reopen_surveys_on_upgrade returns 0 for an invalid tier."""
        reopened = pro_user.profile.reopen_surveys_on_upgrade("not_a_tier")
        assert reopened == 0

    def test_reopen_clears_closed_at_and_closed_by(self, pro_user):
        """Re-opening clears the closed_at/closed_by fields (closure undone)."""
        for i in range(5):
            Survey.objects.create(
                name=f"Survey {i + 1}",
                owner=pro_user,
                slug=f"reopen-survey-{i + 1}",
            )
        pro_user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)

        pro_user.profile.reopen_surveys_on_upgrade(UserProfile.AccountTier.PRO)
        reopened = Survey.objects.filter(owner=pro_user, status=Survey.Status.DRAFT)
        for s in reopened:
            assert s.closed_at is None
            assert s.closed_by is None
            assert s.closed_by_downgrade is False


@pytest.mark.django_db
class TestReopenOnCheckoutResubscribe:
    """Test that create_subscription_for_user re-opens auto-closed surveys.

    Covers the GoCardless checkout re-subscribe path: a user who was
    previously downgraded (surveys auto-closed) and then re-subscribes
    via the checkout flow should have their auto-closed surveys
    re-opened by create_subscription_for_user.
    """

    @pytest.fixture
    def lapsed_user_with_closed_surveys(self, db):
        """A free user with 2 auto-closed surveys from a previous downgrade."""
        user = User.objects.create_user(
            username="lapsed-resub@example.com",
            email="lapsed-resub@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
        user.profile.payment_provider = "gocardless"
        user.profile.payment_mandate_id = "MD_lapsed_resub"
        user.profile.save()
        for i in range(5):
            Survey.objects.create(
                name=f"Survey {i + 1}",
                owner=user,
                slug=f"resub-survey-{i + 1}",
            )
        # Downgrade closes 2 surveys.
        user.profile.force_downgrade_tier(UserProfile.AccountTier.FREE)
        assert (
            Survey.objects.filter(
                owner=user, status=Survey.Status.CLOSED, closed_by_downgrade=True
            ).count()
            == 2
        )
        return user

    @patch("checktick_app.core.billing.payment_client")
    def test_create_subscription_reopens_auto_closed_surveys(
        self, mock_payment_client, lapsed_user_with_closed_surveys
    ):
        """create_subscription_for_user re-opens surveys closed by downgrade."""
        from checktick_app.core.billing import create_subscription_for_user

        mock_payment_client.create_subscription.return_value = {
            "id": "sub_new_resub",
            "links": {"mandate": "MD_lapsed_resub"},
        }

        user = lapsed_user_with_closed_surveys
        create_subscription_for_user(
            user=user,
            tier=UserProfile.AccountTier.PRO,
            mandate_id="MD_lapsed_resub",
            billing_cycle="monthly",
        )

        # All auto-closed surveys should be re-opened.
        assert (
            Survey.objects.filter(
                owner=user, status=Survey.Status.CLOSED, closed_by_downgrade=True
            ).count()
            == 0
        )
        # Re-opened surveys are in DRAFT.
        assert (
            Survey.objects.filter(owner=user, status=Survey.Status.DRAFT).count() == 5
        )

    @patch("checktick_app.core.billing.payment_client")
    def test_create_subscription_no_op_for_first_time_subscriber(
        self, mock_payment_client, db
    ):
        """create_subscription_for_user is a no-op when no surveys to re-open."""
        from checktick_app.core.billing import create_subscription_for_user

        user = User.objects.create_user(
            username="newsub@example.com",
            email="newsub@example.com",
            password="TestPass123!",
        )
        user.profile.payment_provider = "gocardless"
        user.profile.payment_mandate_id = "MD_new"
        user.profile.save()

        mock_payment_client.create_subscription.return_value = {
            "id": "sub_new",
            "links": {"mandate": "MD_new"},
        }

        create_subscription_for_user(
            user=user,
            tier=UserProfile.AccountTier.PRO,
            mandate_id="MD_new",
            billing_cycle="monthly",
        )

        # No surveys exist, so nothing to re-open; no error.
        assert Survey.objects.filter(owner=user).count() == 0


@pytest.mark.django_db
class TestPreExpiryWarningCommand:
    """Test the process_expiring_subscriptions management command.

    Verifies the three warning windows (1 month, 1 week, 1 day) fire and
    that idempotency via last_expiry_warning_stage prevents re-sends.
    """

    @pytest.fixture
    def expiring_user(self, db):
        """Pro user with subscription ending in 30 days."""
        user = User.objects.create_user(
            username="expiring@example.com",
            email="expiring@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
        user.profile.subscription_current_period_end = timezone.now() + timedelta(
            days=30
        )
        user.profile.save()
        return user

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_one_month_warning_fires(self, mock_email, expiring_user):
        """1-month warning fires when 30 days remain."""
        from django.core.management import call_command

        call_command("process_expiring_subscriptions")

        expiring_user.profile.refresh_from_db()
        assert expiring_user.profile.last_expiry_warning_stage == "1month"
        mock_email.assert_called_once()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_one_week_warning_fires(self, mock_email, expiring_user):
        """1-week warning fires when 7 days remain and 1month already sent."""
        from django.core.management import call_command

        # Simulate 1month already sent, now 7 days out.
        expiring_user.profile.last_expiry_warning_stage = "1month"
        expiring_user.profile.subscription_current_period_end = (
            timezone.now() + timedelta(days=7)
        )
        expiring_user.profile.save()

        call_command("process_expiring_subscriptions")

        expiring_user.profile.refresh_from_db()
        assert expiring_user.profile.last_expiry_warning_stage == "1week"
        mock_email.assert_called_once()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_one_day_warning_fires(self, mock_email, expiring_user):
        """1-day warning fires when 1 day remains and earlier stages sent."""
        from django.core.management import call_command

        expiring_user.profile.last_expiry_warning_stage = "1week"
        expiring_user.profile.subscription_current_period_end = (
            timezone.now() + timedelta(days=1)
        )
        expiring_user.profile.save()

        call_command("process_expiring_subscriptions")

        expiring_user.profile.refresh_from_db()
        assert expiring_user.profile.last_expiry_warning_stage == "1day"
        mock_email.assert_called_once()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_idempotent_no_resend_within_stage(self, mock_email, expiring_user):
        """Running twice in the same window does not re-send."""
        from django.core.management import call_command

        call_command("process_expiring_subscriptions")
        call_command("process_expiring_subscriptions")

        mock_email.assert_called_once()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_skips_already_in_later_stage(self, mock_email, expiring_user):
        """If 1week was sent, 1month is not re-sent even if within 30 days."""
        from django.core.management import call_command

        expiring_user.profile.last_expiry_warning_stage = "1week"
        expiring_user.profile.subscription_current_period_end = (
            timezone.now() + timedelta(days=20)
        )
        expiring_user.profile.save()

        call_command("process_expiring_subscriptions")

        mock_email.assert_not_called()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_skips_free_tier(self, mock_email, expiring_user):
        """Free tier users are skipped even with a period end set."""
        from django.core.management import call_command

        expiring_user.profile.account_tier = UserProfile.AccountTier.FREE
        expiring_user.profile.save()

        call_command("process_expiring_subscriptions")

        mock_email.assert_not_called()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_skips_past_expiry(self, mock_email, expiring_user):
        """Profiles with period end in the past are skipped (handled by
        process_expired_subscriptions, not this command)."""
        from django.core.management import call_command

        expiring_user.profile.subscription_current_period_end = (
            timezone.now() - timedelta(days=1)
        )
        expiring_user.profile.save()

        call_command("process_expiring_subscriptions")

        mock_email.assert_not_called()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_dry_run_sends_no_emails(self, mock_email, expiring_user):
        """--dry-run does not send emails or update the profile."""
        from django.core.management import call_command

        call_command("process_expiring_subscriptions", dry_run=True)

        expiring_user.profile.refresh_from_db()
        assert expiring_user.profile.last_expiry_warning_stage == ""
        mock_email.assert_not_called()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_skips_when_no_period_end(self, mock_email, db):
        """Profiles with no subscription_current_period_end are skipped."""
        from django.core.management import call_command

        user = User.objects.create_user(
            username="noexpiry@example.com",
            email="noexpiry@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
        user.profile.subscription_current_period_end = None
        user.profile.save()

        call_command("process_expiring_subscriptions")

        mock_email.assert_not_called()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_expiring_subscriptions.send_subscription_expiring_email"
    )
    def test_canceled_still_active_gets_warning(self, mock_email, expiring_user):
        """CANCELED (cancel-at-period-end) users still get warnings."""
        from django.core.management import call_command

        expiring_user.profile.subscription_status = (
            UserProfile.SubscriptionStatus.CANCELED
        )
        expiring_user.profile.save()

        call_command("process_expiring_subscriptions")

        mock_email.assert_called_once()


class TestPromotionLifecycleCommand:
    """Test the process_promotion_lifecycle management command."""

    @pytest.fixture
    def promoted_user(self, db):
        user = User.objects.create_user(
            username="promo-user@example.com",
            email="promo-user@example.com",
            password="TestPass123!",
        )
        user.profile.account_tier = UserProfile.AccountTier.PRO
        user.profile.payment_subscription_id = "sub_live_123"
        user.profile.subscription_status = UserProfile.SubscriptionStatus.ACTIVE
        user.profile.payment_provider = "gocardless"
        user.profile.save()
        return user

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.send_promotion_expired_email"
    )
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.send_promotion_ending_soon_email"
    )
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.send_promotion_activated_email"
    )
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.PaymentClient"
    )
    def test_promotion_lifecycle_dry_run_has_no_side_effects(
        self,
        mock_payment_client_cls,
        mock_activated_email,
        mock_ending_email,
        mock_expired_email,
        promoted_user,
    ):
        Promotion.objects.create(
            name="Dry Run Promo",
            scope_type=Promotion.ScopeType.ACCOUNT,
            target_user=promoted_user,
            effect_type=Promotion.EffectType.PERCENT_DISCOUNT,
            effect_value="10.00",
            is_active=True,
            starts_at=timezone.now() - timedelta(days=1),
            ends_at=timezone.now() + timedelta(days=3),
        )
        mock_payment_client = mock_payment_client_cls.return_value
        mock_payment_client.get_subscription.return_value = {"amount": "2500"}

        call_command("process_promotion_lifecycle", "--dry-run")

        mock_payment_client.update_subscription.assert_not_called()
        mock_activated_email.assert_not_called()
        mock_ending_email.assert_not_called()
        mock_expired_email.assert_not_called()
        assert not AuditLog.objects.filter(
            action=AuditLog.Action.PROMOTION_RECONCILED
        ).exists()

    @pytest.mark.django_db
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.send_promotion_expired_email"
    )
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.send_promotion_ending_soon_email"
    )
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.send_promotion_activated_email"
    )
    @patch(
        "checktick_app.core.management.commands.process_promotion_lifecycle.PaymentClient"
    )
    def test_promotion_lifecycle_reconciles_and_logs(
        self,
        mock_payment_client_cls,
        mock_activated_email,
        mock_ending_email,
        mock_expired_email,
        promoted_user,
    ):
        promo = Promotion.objects.create(
            name="Live Promo",
            scope_type=Promotion.ScopeType.ACCOUNT,
            target_user=promoted_user,
            effect_type=Promotion.EffectType.FIXED_DISCOUNT,
            effect_value="5.00",
            is_active=True,
            starts_at=timezone.now() - timedelta(days=1),
            ends_at=timezone.now() + timedelta(days=2),
        )
        mock_payment_client = mock_payment_client_cls.return_value
        mock_payment_client.get_subscription.return_value = {"amount": "2000"}
        mock_payment_client.update_subscription.return_value = {"id": "sub_live_123"}

        expected_resolution = resolve_effective_pricing_for_user(promoted_user)

        call_command("process_promotion_lifecycle")

        mock_payment_client.update_subscription.assert_called_once()
        update_call = mock_payment_client.update_subscription.call_args
        assert update_call.args[0] == "sub_live_123"
        assert (
            update_call.kwargs["amount"] == expected_resolution.effective_amount_pence
        )
        assert update_call.kwargs["metadata"]["applied_promotion_id"] == str(promo.id)
        mock_activated_email.assert_called_once()
        mock_ending_email.assert_called_once()
        mock_expired_email.assert_not_called()
        assert AuditLog.objects.filter(
            action=AuditLog.Action.PROMOTION_RECONCILED,
            metadata__target_id="sub_live_123",
        ).exists()
        assert AuditLog.objects.filter(
            action=AuditLog.Action.PROMOTION_ACTIVATED,
            metadata__promotion_id=str(promo.id),
        ).exists()
        assert AuditLog.objects.filter(
            action=AuditLog.Action.PROMOTION_ENDING_SOON,
            metadata__promotion_id=str(promo.id),
        ).exists()


class TestVATConfiguration:
    """Test VAT configuration values.

    The inc-VAT ``amount`` is no longer stored in SUBSCRIPTION_TIERS; it is
    computed from ``amount_ex_vat`` and ``settings.VAT_RATE`` via
    ``checktick_app.core.pricing``. These tests verify that contract.
    """

    def test_vat_rate_configured(self):
        """Test VAT_RATE is configured correctly."""
        vat_rate = getattr(settings, "VAT_RATE", None)
        assert vat_rate is not None
        assert 0 <= vat_rate <= 1  # Should be decimal (e.g., 0.20 for 20%)

    def test_subscription_tiers_have_ex_vat_amounts(self):
        """Test all subscription tiers define amount_ex_vat (the canonical field)."""
        tiers = getattr(settings, "SUBSCRIPTION_TIERS", {})

        for tier_key, tier_config in tiers.items():
            assert "amount_ex_vat" in tier_config, f"{tier_key} missing amount_ex_vat"
            # Inc-VAT `amount` is computed at runtime, not stored.
            assert "amount" not in tier_config, (
                f"{tier_key} should not store `amount` directly; it is "
                "computed from amount_ex_vat and VAT_RATE via core.pricing"
            )

    def test_vat_calculation_correct_for_pro(self):
        """Test VAT calculation is correct for pro tier."""
        from checktick_app.core.pricing import get_tier_amounts

        amounts = get_tier_amounts("pro")
        pro = settings.SUBSCRIPTION_TIERS["pro"]

        # Pro tier: 1 seat at BASE_SEAT_PRICE_EX_VAT ex VAT.
        assert pro["amount_ex_vat"] == settings.BASE_SEAT_PRICE_EX_VAT
        assert amounts["amount_ex_vat"] == settings.BASE_SEAT_PRICE_EX_VAT
        assert amounts["amount"] == int(
            round(amounts["amount_ex_vat"] * (1 + float(settings.VAT_RATE)))
        )
        assert amounts["vat_amount"] == amounts["amount"] - amounts["amount_ex_vat"]
        # Sanity check at the default 20% rate: £10 ex VAT -> £12 inc VAT.
        if float(settings.VAT_RATE) == 0.20:
            assert amounts["amount_ex_vat"] == 1000
            assert amounts["amount"] == 1200
            assert amounts["vat_amount"] == 200

    def test_vat_calculation_correct_for_team_small(self):
        """Test VAT calculation is correct for team_small tier."""
        from checktick_app.core.pricing import get_tier_amounts

        amounts = get_tier_amounts("team_small")
        team = settings.SUBSCRIPTION_TIERS["team_small"]

        # Team Small: explicit £62.50/month ex VAT (not base × seats).
        assert team["amount_ex_vat"] == 6250
        assert amounts["amount"] == int(
            round(amounts["amount_ex_vat"] * (1 + float(settings.VAT_RATE)))
        )
        # Sanity check at the default 20% rate: £62.50 ex VAT -> £75 inc VAT.
        if float(settings.VAT_RATE) == 0.20:
            assert amounts["amount_ex_vat"] == 6250
            assert amounts["amount"] == 7500
            assert amounts["vat_amount"] == 1250

    def test_inc_vat_follows_env_vat_rate(self, settings):
        """Inc-VAT amount must change when VAT_RATE changes.

        This is the core contract of the env-driven VAT model: updating
        ``VAT_RATE`` in the environment flows through to checkout amounts,
        not just invoice labels.
        """
        from checktick_app.core.pricing import compute_inc_vat

        ex_vat = 2000  # £20.00
        assert compute_inc_vat(ex_vat, vat_rate=0.20) == 2400  # £24.00
        assert compute_inc_vat(ex_vat, vat_rate=0.05) == 2100  # £21.00
        assert compute_inc_vat(ex_vat, vat_rate=0.0) == 2000  # £20.00
        assert compute_inc_vat(0) == 0


class TestAnnualBillingPricing:
    """Test annual billing price calculation.

    Annual billing applies a configurable discount (default 20%) to the
    monthly price × 12. VAT is computed on the discounted annual ex-VAT
    amount, not the undiscounted amount.
    """

    def test_annual_discount_percent_configured(self):
        """ANNUAL_DISCOUNT_PERCENT is configured and sensible."""
        discount = getattr(settings, "ANNUAL_DISCOUNT_PERCENT", None)
        assert discount is not None
        assert 0 <= float(discount) <= 100

    def test_tiers_have_billing_cycles_config(self):
        """Fixed-price tiers define billing_cycles with monthly and annual."""
        tiers = settings.SUBSCRIPTION_TIERS
        for tier_key in ("pro", "team_small", "team_medium", "team_large"):
            cfg = tiers[tier_key]
            assert "billing_cycles" in cfg, f"{tier_key} missing billing_cycles"
            cycles = cfg["billing_cycles"]
            assert "monthly" in cycles, f"{tier_key} missing monthly cycle"
            assert "annual" in cycles, f"{tier_key} missing annual cycle"
            assert cycles["monthly"]["interval_unit"] == "monthly"
            assert cycles["annual"]["interval_unit"] == "yearly"

    def test_annual_price_calculation_for_pro(self):
        """Annual Pro price = monthly × 12 × (1 - discount).

        At £20/mo ex VAT and 20% annual discount:
            £20 × 12 = £240, × 0.80 = £192 ex VAT per year.
        """
        from checktick_app.core.pricing import get_tier_amounts

        monthly = get_tier_amounts("pro", billing_cycle="monthly")
        annual = get_tier_amounts("pro", billing_cycle="annual")

        discount = float(settings.ANNUAL_DISCOUNT_PERCENT) / 100
        expected_annual_ex = int(round(monthly["amount_ex_vat"] * 12 * (1 - discount)))
        assert annual["amount_ex_vat"] == expected_annual_ex
        # Sanity check at defaults (£20/mo, 20% discount, 20% VAT)
        if float(settings.VAT_RATE) == 0.20 and discount == 0.20:
            assert annual["amount_ex_vat"] == 19200  # £192.00 ex VAT
            assert annual["amount"] == 23040  # £230.40 inc VAT
            assert annual["vat_amount"] == 3840  # £38.40 VAT

    def test_annual_price_with_zero_discount(self):
        """With 0% annual discount, annual = monthly × 12 exactly."""
        from checktick_app.core.pricing import get_tier_amounts

        monthly = get_tier_amounts("pro", billing_cycle="monthly")
        with override_settings(ANNUAL_DISCOUNT_PERCENT=0):
            annual = get_tier_amounts("pro", billing_cycle="annual")
        assert annual["amount_ex_vat"] == monthly["amount_ex_vat"] * 12

    def test_annual_vat_computed_on_discounted_amount(self):
        """VAT must be computed on the discounted annual ex-VAT, not base."""
        from checktick_app.core.pricing import compute_inc_vat, get_tier_amounts

        annual = get_tier_amounts("pro", billing_cycle="annual")
        # VAT should equal compute_inc_vat(discounted_ex_vat) - discounted_ex_vat
        assert annual["amount"] == compute_inc_vat(annual["amount_ex_vat"])
        assert annual["vat_amount"] == annual["amount"] - annual["amount_ex_vat"]

    def test_monthly_billing_is_default_and_backwards_compatible(self):
        """Calling get_tier_amounts without billing_cycle returns monthly."""
        from checktick_app.core.pricing import get_tier_amounts

        default = get_tier_amounts("pro")
        monthly = get_tier_amounts("pro", billing_cycle="monthly")
        assert default == monthly

    def test_annual_price_for_team_small(self):
        """Team Small annual = £62.50 × 12 × (1 - 16.6667%) = £625 ex VAT."""
        from checktick_app.core.pricing import get_tier_amounts

        annual = get_tier_amounts("team_small", billing_cycle="annual")
        if (
            float(settings.VAT_RATE) == 0.20
            and float(settings.ANNUAL_DISCOUNT_PERCENT) == 16.6667
        ):
            assert annual["amount_ex_vat"] == 62500  # £625.00
            assert annual["amount"] == 75000  # £750.00 inc VAT

    @pytest.mark.django_db
    def test_annual_billing_with_percent_discount_promotion_stacks(self):
        """Annual discount + promotion discount stack correctly.

        Scenario: Pro annual (after the annual discount) with a 10%
        promotion. The promotion applies on top of the annual-discounted
        base: base × 0.90.
        """
        from django.contrib.auth import get_user_model

        from checktick_app.core.models import Promotion
        from checktick_app.core.pricing import get_tier_amounts
        from checktick_app.core.services.promotion_resolver import (
            resolve_effective_pricing_for_user,
        )

        User = get_user_model()
        user = User.objects.create_user(
            username="annual-promo@example.com",
            email="annual-promo@example.com",
            password="TestPass123!",
        )

        promotion = Promotion.objects.create(
            name="10% off annual",
            scope_type=Promotion.ScopeType.TIER,
            target_tier="pro",
            effect_type=Promotion.EffectType.PERCENT_DISCOUNT,
            effect_value="10.00",
            is_active=True,
        )

        resolution = resolve_effective_pricing_for_user(
            user, base_tier="pro", billing_cycle="annual"
        )

        base = get_tier_amounts("pro", billing_cycle="annual")["amount_ex_vat"]
        assert resolution.base_amount_ex_vat_pence == base
        assert resolution.effective_amount_ex_vat_pence == int(base * 0.90)
        assert resolution.applied_promotion.id == promotion.id


class TestBillingCycleModelFields:
    """Test that Payment and UserProfile have billing_cycle fields."""

    @pytest.mark.django_db
    def test_payment_has_billing_cycle_field_with_monthly_default(self, db):
        """Payment.billing_cycle defaults to 'monthly'."""
        user = User.objects.create_user(
            username="bc-test@example.com",
            email="bc-test@example.com",
            password="TestPass123!",
        )
        payment = Payment.objects.create(
            user=user,
            invoice_number="INV-BC-TEST",
            invoice_date=date.today(),
            payment_provider="gocardless",
            payment_id="PM-BC-TEST",
            subscription_id="SB-BC-TEST",
            tier="pro",
            amount_ex_vat=2000,
            vat_amount=400,
            amount_inc_vat=2400,
            vat_rate=0.20,
            customer_email=user.email,
            customer_name=user.username,
            status=Payment.PaymentStatus.CONFIRMED,
        )
        assert payment.billing_cycle == "monthly"

    @pytest.mark.django_db
    def test_payment_can_store_annual_billing_cycle(self, db):
        """Payment.billing_cycle can be set to 'annual'."""
        user = User.objects.create_user(
            username="bc-annual@example.com",
            email="bc-annual@example.com",
            password="TestPass123!",
        )
        payment = Payment.objects.create(
            user=user,
            invoice_number="INV-BC-ANNUAL",
            invoice_date=date.today(),
            payment_provider="gocardless",
            payment_id="PM-BC-ANNUAL",
            subscription_id="SB-BC-ANNUAL",
            tier="pro",
            amount_ex_vat=19200,
            vat_amount=3840,
            amount_inc_vat=23040,
            vat_rate=0.20,
            billing_cycle="annual",
            customer_email=user.email,
            customer_name=user.username,
            status=Payment.PaymentStatus.CONFIRMED,
        )
        assert payment.billing_cycle == "annual"

    @pytest.mark.django_db
    def test_userprofile_has_last_checkout_billing_cycle_field(self, db):
        """UserProfile.last_checkout_billing_cycle defaults to 'monthly'."""
        user = User.objects.create_user(
            username="profile-bc@example.com",
            email="profile-bc@example.com",
            password="TestPass123!",
        )
        assert user.profile.last_checkout_billing_cycle == "monthly"

    @pytest.mark.django_db
    def test_payment_create_from_subscription_accepts_billing_cycle(self, db):
        """Payment.create_from_subscription accepts billing_cycle kwarg."""
        from checktick_app.core.pricing import get_tier_amounts

        user = User.objects.create_user(
            username="create-bc@example.com",
            email="create-bc@example.com",
            password="TestPass123!",
        )
        expected = get_tier_amounts("pro", billing_cycle="annual")
        payment = Payment.create_from_subscription(
            user=user,
            tier="pro",
            payment_id="PM-CREATE-BC",
            subscription_id="SB-CREATE-BC",
            billing_cycle="annual",
        )
        assert payment.billing_cycle == "annual"
        assert payment.amount_ex_vat == expected["amount_ex_vat"]
        assert payment.amount_inc_vat == expected["amount"]


class TestCheckoutBillingCycle:
    """Test that billing_cycle flows through the checkout flow to GoCardless.

    These tests verify that create_subscription_for_user:
    1. Accepts a billing_cycle parameter
    2. Passes the correct interval_unit to GoCardless (yearly for annual)
    3. Caches the billing cycle on UserProfile for the webhook handler
    4. Computes the correct annual amount (with discount)
    """

    @pytest.mark.django_db
    def test_annual_checkout_passes_yearly_interval_to_gocardless(self, monkeypatch):
        """Annual checkout sends interval_unit='yearly' to GoCardless."""
        from checktick_app.core.billing import create_subscription_for_user

        user = User.objects.create_user(
            username="annual-checkout@example.com",
            email="annual-checkout@example.com",
            password="TestPass123!",
        )

        captured = {}

        def fake_create_subscription(**kwargs):
            captured.update(kwargs)
            return {"id": "SUB_ANNUAL_123"}

        monkeypatch.setattr(
            "checktick_app.core.billing.payment_client.create_subscription",
            fake_create_subscription,
        )

        create_subscription_for_user(
            user=user,
            tier="pro",
            mandate_id="MD123",
            billing_cycle="annual",
        )

        assert captured["interval_unit"] == "yearly"
        assert captured["interval"] == 1
        # Annual amount is the discounted inc-VAT amount from the pricing
        # helpers (annual = monthly × 12 minus the annual discount).
        from checktick_app.core.pricing import get_tier_amounts

        assert (
            captured["amount"]
            == get_tier_amounts("pro", billing_cycle="annual")["amount"]
        )

    @pytest.mark.django_db
    def test_monthly_checkout_passes_monthly_interval_to_gocardless(self, monkeypatch):
        """Monthly checkout (default) sends interval_unit='monthly'."""
        from checktick_app.core.billing import create_subscription_for_user

        user = User.objects.create_user(
            username="monthly-checkout@example.com",
            email="monthly-checkout@example.com",
            password="TestPass123!",
        )

        captured = {}

        def fake_create_subscription(**kwargs):
            captured.update(kwargs)
            return {"id": "SUB_MONTHLY_123"}

        monkeypatch.setattr(
            "checktick_app.core.billing.payment_client.create_subscription",
            fake_create_subscription,
        )

        # No billing_cycle kwarg — should default to monthly
        create_subscription_for_user(
            user=user,
            tier="pro",
            mandate_id="MD456",
        )

        assert captured["interval_unit"] == "monthly"
        assert captured["interval"] == 1
        # Monthly inc-VAT amount from the pricing helpers.
        from checktick_app.core.pricing import get_tier_amounts

        assert captured["amount"] == get_tier_amounts("pro")["amount"]

    @pytest.mark.django_db
    def test_annual_checkout_caches_billing_cycle_on_profile(self, monkeypatch):
        """Annual checkout caches billing_cycle on UserProfile for webhook."""
        from checktick_app.core.billing import create_subscription_for_user

        user = User.objects.create_user(
            username="cache-annual@example.com",
            email="cache-annual@example.com",
            password="TestPass123!",
        )

        monkeypatch.setattr(
            "checktick_app.core.billing.payment_client.create_subscription",
            lambda **kwargs: {"id": "SUB_CACHE_123"},
        )

        create_subscription_for_user(
            user=user,
            tier="pro",
            mandate_id="MD789",
            billing_cycle="annual",
        )

        user.profile.refresh_from_db()
        assert user.profile.last_checkout_billing_cycle == "annual"
        from checktick_app.core.pricing import get_tier_amounts

        assert (
            user.profile.last_checkout_amount_ex_vat
            == get_tier_amounts("pro", billing_cycle="annual")["amount_ex_vat"]
        )

    @pytest.mark.django_db
    def test_monthly_checkout_caches_monthly_on_profile(self, monkeypatch):
        """Monthly checkout caches 'monthly' on UserProfile."""
        from checktick_app.core.billing import create_subscription_for_user

        user = User.objects.create_user(
            username="cache-monthly@example.com",
            email="cache-monthly@example.com",
            password="TestPass123!",
        )

        monkeypatch.setattr(
            "checktick_app.core.billing.payment_client.create_subscription",
            lambda **kwargs: {"id": "SUB_CACHE_456"},
        )

        create_subscription_for_user(
            user=user,
            tier="pro",
            mandate_id="MD000",
            billing_cycle="monthly",
        )

        user.profile.refresh_from_db()
        assert user.profile.last_checkout_billing_cycle == "monthly"
        from checktick_app.core.pricing import get_tier_amounts

        assert (
            user.profile.last_checkout_amount_ex_vat
            == get_tier_amounts("pro")["amount_ex_vat"]
        )
