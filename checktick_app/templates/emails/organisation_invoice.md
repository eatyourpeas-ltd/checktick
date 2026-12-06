## {{ brand_title }} — Invoice {{ invoice_number }}

Hi {{ contact_name }},

Thank you for choosing {{ brand_title }}. Please find your invoice below — payment
is due by bank transfer (BACS) using the reference shown.

### Invoice Details

| Description                                                     |                   Amount |
| --------------------------------------------------------------- | -----------------------: |
| {{ service_description }} ({{ billing_cycle }})                 |      {{ amount_ex_vat }} |
| VAT @ {{ vat_rate }}                                            |         {{ vat_amount }} |
| **Total (inc. VAT)**                                            | **{{ amount_inc_vat }}** |

|                    |                                    |
| ------------------ | ---------------------------------- |
| **Invoice Number** | {{ invoice_number }}               |
| **Invoice Date**   | {{ invoice_date }}                 |
| **Due Date**       | {{ due_date }}                     |
| **Customer**       | {{ organisation_name }}            |
| **Reference**      | {{ invoice_number }}               |

{% if vat_number %}**VAT Registration Number**: GB {{ vat_number }}

{% endif %}**Supplier**: {{ company_name }}{% if company_address %}
{{ company_address }}{% endif %}

### How to Pay

Please pay the total (inc. VAT) by bank transfer, quoting the reference
**{{ invoice_number }}**. If you need our bank details, or a purchase order
reference to be added to the invoice, simply reply to this email.

Once your payment clears, your organisation will be activated and your
Responsible Officer can start running appraisal cycles.

---

The {{ brand_title }} Team
