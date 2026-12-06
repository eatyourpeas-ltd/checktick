"""Tests for the invoiced organisation setup admin action.

The invoiced flow records a manual Payment (no GoCardless mandate) and
completes organisation setup once payment clears.

Covers:
- The action redirects pending, active organisations to the confirmation page.
- Already-setup or inactive organisations are skipped.
- Confirming the form creates a confirmed manual Payment with the ex-VAT /
  VAT / inc-VAT breakdown, and marks setup complete (token cleared, ACTIVE).
- The annual amount is pre-filled from per-seat billing terms with the
  configured annual discount applied.
"""

from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse
import pytest

from checktick_app.core.models import Payment
from checktick_app.surveys.models import Organization

User = get_user_model()
TEST_PASSWORD = "x"


@pytest.fixture
def admin_user(db):
    return User.objects.create_superuser(
        username="super",
        email="super@example.com",
        password=TEST_PASSWORD,
    )


@pytest.fixture
def admin_client(admin_user):
    client = Client()
    client.force_login(admin_user)
    return client


def _make_invoice_org(db, name, billing_type=Organization.BillingType.INVOICE, **kw):
    return Organization.objects.create(
        name=name,
        billing_type=billing_type,
        billing_contact_email=f"billing@{name.replace(' ', '').lower()}.nhs.uk",
        billing_cycle="annual",
        **kw,
    )


def test_action_redirects_pending_active_orgs(admin_client, db):
    org = _make_invoice_org(db, "Trust A")
    url = reverse("admin:surveys_organization_changelist")
    response = admin_client.post(
        url,
        {"action": "complete_setup_invoiced", "_selected_action": [str(org.id)]},
        follow=False,
    )
    assert response.status_code == 302
    assert (
        reverse("admin:surveys_organization_activate-invoiced") in response["Location"]
    )
    assert f"ids={org.id}" in response["Location"]


def test_action_skips_already_setup_and_inactive(admin_client, db):
    org = _make_invoice_org(db, "Trust B")
    org.complete_setup()
    inactive = _make_invoice_org(db, "Trust C", is_active=False)

    url = reverse("admin:surveys_organization_changelist")
    response = admin_client.post(
        url,
        {
            "action": "complete_setup_invoiced",
            "_selected_action": [str(org.id), str(inactive.id)],
        },
        follow=True,
    )
    assert response.status_code == 200
    assert not Payment.objects.filter(tier="organization").exists()


def test_confirm_creates_payment_and_activates(admin_client, db):
    org = _make_invoice_org(db, "Trust D")
    url = reverse("admin:surveys_organization_activate-invoiced")
    admin_client.post(f"{url}?ids={org.id}", {f"amount_{org.id}": "4032.00"})

    org.refresh_from_db()
    assert org.setup_completed_at is not None
    assert org.setup_token == ""
    assert org.subscription_status == Organization.SubscriptionStatus.ACTIVE

    payment = Payment.objects.get(tier="organization")
    assert payment.payment_provider == "manual"
    assert payment.payment_id == ""
    assert payment.status == Payment.PaymentStatus.CONFIRMED
    assert payment.amount_ex_vat == 403200
    assert payment.vat_amount == 80640
    assert payment.amount_inc_vat == 483840
    assert payment.billing_cycle == "annual"
    assert payment.customer_email == "billing@trustd.nhs.uk"
    assert payment.billing_period_start == date.today()
    assert payment.billing_period_end == date.today() + timedelta(days=365)


def test_confirm_activates_per_seat_org_with_prefill(admin_client, db):
    org = _make_invoice_org(
        db,
        "Trust E",
        billing_type=Organization.BillingType.PER_SEAT,
        price_per_seat=1.25,
        max_seats=336,
    )
    url = reverse("admin:surveys_organization_activate-invoiced")
    response = admin_client.get(f"{url}?ids={org.id}")

    from checktick_app.core.pricing import compute_annual_amount

    # £1.25/seat/month × 336 contracted seats (no members yet → max_seats)
    monthly_pence = int(float(org.price_per_seat) * org.max_seats * 100)
    expected_annual_pence = compute_annual_amount(monthly_pence)
    assert f'value="{expected_annual_pence / 100:.2f}"' in response.content.decode()


def test_invalid_amount_skips_org(admin_client, db):
    org = _make_invoice_org(db, "Trust F")
    url = reverse("admin:surveys_organization_activate-invoiced")
    admin_client.post(f"{url}?ids={org.id}", {f"amount_{org.id}": ""})

    org.refresh_from_db()
    assert org.setup_completed_at is None
    assert not Payment.objects.filter(tier="organization").exists()


# --- Invoice issuance and confirmation ---------------------------------------


def test_send_invoice_creates_pending_payment_and_emails(admin_client, db, mailoutbox):
    org = _make_invoice_org(db, "Trust G")
    url = reverse("admin:surveys_organization_activate-invoiced")
    admin_client.post(
        f"{url}?ids={org.id}",
        {f"amount_{org.id}": "4032.00", "mode": "invoice"},
    )

    org.refresh_from_db()
    assert org.setup_completed_at is None  # not activated yet
    assert org.subscription_status == Organization.SubscriptionStatus.QUOTE_SENT

    payment = Payment.objects.get(tier="organization")
    assert payment.status == Payment.PaymentStatus.PENDING
    assert payment.amount_ex_vat == 403200
    assert payment.customer_email == "billing@trustg.nhs.uk"
    assert len(mailoutbox) == 1
    assert f"Invoice {payment.invoice_number}" in mailoutbox[0].subject
    assert "billing@trustg.nhs.uk" in mailoutbox[0].to


def test_confirm_marks_pending_invoice_confirmed_no_duplicate(
    admin_client, db, mailoutbox
):
    org = _make_invoice_org(db, "Trust H")
    url = reverse("admin:surveys_organization_activate-invoiced")

    # Step 1: send the invoice.
    admin_client.post(
        f"{url}?ids={org.id}",
        {f"amount_{org.id}": "4032.00", "mode": "invoice"},
    )
    assert Payment.objects.filter(tier="organization").count() == 1

    # Step 2: the cheque clears — confirm and activate.
    admin_client.post(
        f"{url}?ids={org.id}",
        {f"amount_{org.id}": "4032.00", "mode": "confirm"},
    )

    # No duplicate payment row — the pending invoice was confirmed.
    assert Payment.objects.filter(tier="organization").count() == 1
    payment = Payment.objects.get(tier="organization")
    assert payment.status == Payment.PaymentStatus.CONFIRMED
    assert payment.confirmed_at is not None

    org.refresh_from_db()
    assert org.setup_completed_at is not None
    assert org.subscription_status == Organization.SubscriptionStatus.ACTIVE
