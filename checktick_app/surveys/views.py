from __future__ import annotations

from copy import deepcopy
import csv
from datetime import date, datetime, time
import difflib
import io
import json
import logging
import random
import re
import secrets
from typing import Any, Iterable, Union
import uuid

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError, models, transaction
from django.db.models import Q, QuerySet
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseForbidden,
    JsonResponse,
    QueryDict,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.views.decorators.http import require_http_methods
from django_ratelimit.core import is_ratelimited
from django_ratelimit.decorators import ratelimit

from checktick_app.context_processors import branding as platform_branding
from checktick_app.core.captcha import verify_captcha
from checktick_app.core.decorators import email_confirmed_required
from checktick_app.core.theme_utils import is_safe_url, sanitize_font_family

from .allocation import MAX_SEED, pick_arm
from .color import hex_to_oklch
from .delphi import assign_round_for_progress as _delphi_assign_round
from .diary import (
    compliance_for_progress as _diary_compliance,
    current_window as _diary_current_window,
    ensure_entry_for_current_window as _diary_ensure_entry,
    mark_missed_entries as _diary_mark_missed,
    next_window as _diary_next_window,
)
from .doc_extract import (
    MESSAGE_BY_CODE,
    DocImportError,
    extract_text,
    truncate_for_llm,
)
from .external_datasets import get_available_datasets
from .llm_client import (
    ConversationalSurveyLLM,
    load_doc_import_prompt_from_docs,
)
from .markdown_import import BulkParseError, parse_bulk_markdown_with_collections
from .matrix import (
    add_completed_group as _matrix_add_completed,
    all_sections_complete as _matrix_all_complete,
    landing_card_states as _matrix_card_states,
    missing_required_question_ids as _matrix_missing_required,
    remove_completed_group as _matrix_remove_completed,
)
from .models import (
    SUPPORTED_SURVEY_LANGUAGES,
    AuditLog,
    CollectionDefinition,
    CollectionItem,
    DataSet,
    DelphiMenu,
    DelphiRound,
    DelphiRoundFeedback,
    DiaryEntry,
    DiaryMenu,
    LLMConversationSession,
    MatrixMenu,
    Organization,
    OrganizationMembership,
    PublishedQuestionGroup,
    QuestionGroup,
    RandomisedArm,
    RandomisedMenu,
    RecoveryRequest,
    RespondentAssignment,
    RespondentCategory,
    SectionMenu,
    SectionMenuItem,
    StagedMenu,
    StagedPhase,
    Survey,
    SurveyAccessToken,
    SurveyMembership,
    SurveyProgress,
    SurveyQuestion,
    SurveyQuestionCondition,
    SurveyResponse,
    Team,
    TeamMembership,
)
from .permissions import (
    can_change_survey_style,
    can_create_datasets,
    can_edit_dataset,
    can_edit_survey,
    can_export_survey_data,
    can_manage_org_users,
    can_manage_survey_users,
    require_can_change_survey_style,
    require_can_create_datasets,
    require_can_distribute,
    require_can_edit,
    require_can_edit_dataset,
    require_can_view,
)
from .services.address_lookup import ADDRESS_FIELD_KEYS, AddressLookupService
from .staged import open_group_ids as _staged_open_group_ids
from .utils import parse_datetime_aware, verify_key

logger = logging.getLogger(__name__)


# Default name for the auto-created QuestionGroup on survey creation.
# User-facing label is "Section" (see docs/surveys.md for the naming split);
# the model field stays "QuestionGroup". "Section 1" is intentionally ordinal
# so it reads correctly if a second section is added later, and is rarely seen
# because single-section surveys hide the section chrome (Tier 2.2).
DEFAULT_SECTION_NAME = "Section 1"


def _safe_next_url(request, next_url):
    """Validate a user-supplied ``next`` redirect URL.

    Returns the URL if it is safe (same-host or relative), otherwise ``None``.
    Uses Django's ``url_has_allowed_host_and_scheme`` — the same pattern used
    in the signup/OIDC flows (see security review F1).
    """
    if not next_url:
        return None
    if url_has_allowed_host_and_scheme(
        next_url,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return next_url
    return None


def create_default_section(survey: Survey, owner) -> QuestionGroup:
    """Create the auto-default QuestionGroup for a newly-created survey.

    Every question must belong to a QuestionGroup (the data model requires it),
    so creating the group up-front removes the "name a group first" gate from
    the survey-builder workflow. The group is trivially renameable and
    deletable like any other group.

    Returns the created QuestionGroup.
    """
    group = QuestionGroup.objects.create(name=DEFAULT_SECTION_NAME, owner=owner)
    survey.question_groups.add(group)
    return group


def _sanitise_brand_overrides(overrides: dict) -> dict:
    """Return a copy of `overrides` with unsafe icon_url / font_css_url dropped.

    Defence-in-depth read-time guard for survey.style fields rendered into
    <img src>/<link href> attributes.  The write-time validator
    (survey_style_update) is the primary defence, but values written via admin,
    import, or legacy data could still reach templates, so we re-check here
    (security-review F13).
    """
    out = dict(overrides)
    for key in ("icon_url", "font_css_url"):
        val = out.get(key)
        if val and not is_safe_url(val):
            out[key] = None
    return out


# Demographics field definitions: key -> display label
DEMOGRAPHIC_FIELD_DEFS: dict[str, str] = {
    "first_name": "First name",
    "surname": "Surname",
    "date_of_birth": "Date of birth",
    "ethnicity": "Ethnicity",
    "sex": "Sex",
    "gender": "Gender",
    "nhs_number": "NHS number",
    "hospital_number": "Hospital number",
    "mrn": "MRN",
    "post_code": "Post code",
    "address_first_line": "Address line 1",
    "address_second_line": "Address line 2",
    "city": "City",
    "country": "Country",
}


def _get_patient_group_and_fields(
    survey: Survey,
) -> tuple[QuestionGroup | None, list[str]]:
    group = survey.question_groups.filter(
        schema__template="patient_details_encrypted"
    ).first()
    if not group:
        return None, []
    raw = group.schema or {}
    sel = raw.get("fields") or []
    # sanitize selection
    fields = [k for k in sel if k in DEMOGRAPHIC_FIELD_DEFS]
    return group, fields


def _enrich_demographics_with_imd(
    demo: dict[str, str], patient_group: QuestionGroup | None
) -> dict[str, str]:
    """
    If include_imd is enabled and a postcode is present, look up IMD decile.

    Adds 'imd_decile' (1-10, where 1=most deprived) to the demographics dict.
    The IMD lookup is non-blocking - if it fails, the submission continues
    without IMD data.

    Args:
        demo: Demographics dictionary (may contain 'post_code')
        patient_group: The patient details group (contains include_imd setting)

    Returns:
        Demographics dict, potentially enriched with imd_decile
    """
    if not patient_group:
        return demo

    schema = patient_group.schema or {}
    include_imd = bool(schema.get("include_imd"))

    if not include_imd:
        return demo

    postcode = demo.get("post_code", "").strip()
    if not postcode:
        return demo

    # Import here to avoid circular imports
    from .services.imd_service import IMDService

    if not IMDService.is_configured():
        logger.warning("IMD lookup requested but API not configured")
        return demo

    result = IMDService.lookup_imd(postcode)

    if result.is_valid:
        demo["imd_decile"] = str(result.imd_decile)
        if result.imd_rank is not None:
            demo["imd_rank"] = str(result.imd_rank)
        logger.info(f"IMD lookup for {postcode}: decile={result.imd_decile}")
    else:
        logger.warning(f"IMD lookup failed for {postcode}: {result.error}")

    return demo


# Professional details (non-encrypted) field definitions
PROFESSIONAL_FIELD_DEFS: dict[str, str] = {
    "title": "Title",
    "first_name": "First name",
    "surname": "Surname",
    "job_title": "Job title",
    "employing_trust": "Employing Trust",
    "employing_health_board": "Employing Health Board",
    "integrated_care_board": "Integrated Care Board",
    "nhs_england_region": "NHS England region",
    "country": "Country",
    "gp_surgery": "GP surgery",
}

# Fields that can optionally include an ODS code alongside their text
PROFESSIONAL_ODS_FIELDS = {
    "employing_trust",
    "employing_health_board",
    "integrated_care_board",
    "gp_surgery",
}

# Map professional fields to external dataset keys (for prefilled dropdowns)
PROFESSIONAL_FIELD_TO_DATASET = {
    "employing_trust": "nhs_trusts",
    "employing_health_board": "welsh_lhbs",
    "integrated_care_board": "integrated_care_boards",
    "nhs_england_region": "nhs_england_regions",
    "gp_surgery": "hospitals_england_wales",  # GP surgeries could use hospitals dataset
}

PATIENT_TEMPLATE_DEFAULT_FIELDS = [
    "first_name",
    "surname",
    "hospital_number",
    "date_of_birth",
]

PROFESSIONAL_TEMPLATE_DEFAULT_FIELDS = [
    "title",
    "first_name",
    "surname",
    "job_title",
    "employing_trust",
    "employing_health_board",
    "integrated_care_board",
    "nhs_england_region",
    "country",
    "gp_surgery",
]

PROFESSIONAL_TEMPLATE_DEFAULT_ODS = {
    "employing_trust": False,
    "employing_health_board": False,
    "integrated_care_board": False,
    "gp_surgery": False,
}


CONDITION_OPERATORS_REQUIRING_VALUE = {
    SurveyQuestionCondition.Operator.EQUALS,
    SurveyQuestionCondition.Operator.NOT_EQUALS,
    SurveyQuestionCondition.Operator.CONTAINS,
    SurveyQuestionCondition.Operator.NOT_CONTAINS,
    SurveyQuestionCondition.Operator.GREATER_THAN,
    SurveyQuestionCondition.Operator.GREATER_EQUAL,
    SurveyQuestionCondition.Operator.LESS_THAN,
    SurveyQuestionCondition.Operator.LESS_EQUAL,
}


def _normalize_patient_template_options(raw: Any) -> dict[str, Any]:
    """Return a normalized patient template options payload.

    Ensures we have a field entry for every known demographic key and that each
    entry includes a boolean ``selected`` flag. ``include_imd`` is only enabled
    when Post code is selected. This helper accepts historic formats where
    ``fields`` could be a simple list of strings or a list of dicts without an
    explicit ``selected`` flag.
    """

    options = raw if isinstance(raw, dict) else {}
    if not isinstance(options, dict):
        options = {}
    else:
        options = {**options}

    template_key = options.get("template") or "patient_details_encrypted"
    fields_data = options.get("fields")

    selected_keys: set[str] = set()
    meta_map: dict[str, dict[str, Any]] = {}

    if isinstance(fields_data, list):
        for item in fields_data:
            if isinstance(item, str):
                selected_keys.add(item)
            elif isinstance(item, dict):
                key = item.get("key") or item.get("value")
                if not key:
                    continue
                meta_map[key] = item
                if "selected" in item:
                    if bool(item.get("selected")):
                        selected_keys.add(key)
                else:
                    # Pre-refactor payloads only listed selected fields
                    selected_keys.add(key)
    elif isinstance(fields_data, dict):
        for key, val in fields_data.items():
            if val:
                selected_keys.add(str(key))

    if not selected_keys and not meta_map:
        selected_keys = set(PATIENT_TEMPLATE_DEFAULT_FIELDS)

    normalized_fields: list[dict[str, Any]] = []
    for key, label in DEMOGRAPHIC_FIELD_DEFS.items():
        meta = meta_map.get(key, {}) if isinstance(meta_map.get(key), dict) else {}
        if "selected" in meta:
            selected = bool(meta.get("selected"))
        else:
            selected = key in selected_keys
        display_label = meta.get("label") or label
        normalized_fields.append(
            {
                "key": key,
                "label": display_label,
                "selected": bool(selected),
            }
        )

    include_imd = bool(options.get("include_imd"))
    has_postcode = any(
        field["key"] == "post_code" and field.get("selected")
        for field in normalized_fields
    )
    if not has_postcode:
        include_imd = False

    normalized: dict[str, Any] = {
        "template": template_key,
        "fields": normalized_fields,
        "include_imd": include_imd,
    }

    for key, value in options.items():
        if key not in normalized:
            normalized[key] = value

    return normalized


def _normalize_professional_template_options(raw: Any) -> dict[str, Any]:
    """Return a normalized professional template options payload.

    Populates every known professional field with a ``selected`` flag and, for
    fields that support ODS, an ``ods_enabled`` flag. Accepts historic formats
    where ``fields`` was a list of strings or dicts with ``has_ods``.
    """

    options = raw if isinstance(raw, dict) else {}
    if not isinstance(options, dict):
        options = {}
    else:
        options = {**options}

    template_key = options.get("template") or "professional_details"
    fields_data = options.get("fields")

    selected_keys: set[str] = set()
    meta_map: dict[str, dict[str, Any]] = {}

    if isinstance(fields_data, list):
        for item in fields_data:
            if isinstance(item, str):
                selected_keys.add(item)
            elif isinstance(item, dict):
                key = item.get("key") or item.get("value")
                if not key:
                    continue
                meta_map[key] = item
                if "selected" in item:
                    if bool(item.get("selected")):
                        selected_keys.add(key)
                else:
                    selected_keys.add(key)
    elif isinstance(fields_data, dict):
        for key, val in fields_data.items():
            if val:
                selected_keys.add(str(key))

    if not selected_keys and not meta_map:
        selected_keys = set(PROFESSIONAL_TEMPLATE_DEFAULT_FIELDS)

    ods_map = options.get("ods") if isinstance(options.get("ods"), dict) else {}

    normalized_fields: list[dict[str, Any]] = []
    for key, label in PROFESSIONAL_FIELD_DEFS.items():
        meta = meta_map.get(key, {}) if isinstance(meta_map.get(key), dict) else {}
        if "selected" in meta:
            selected = bool(meta.get("selected"))
        else:
            selected = key in selected_keys
        display_label = meta.get("label") or label
        allow_ods = key in PROFESSIONAL_ODS_FIELDS

        if "ods_enabled" in meta:
            ods_enabled = bool(meta.get("ods_enabled"))
        elif "has_ods" in meta:
            ods_enabled = bool(meta.get("has_ods"))
        elif allow_ods and isinstance(ods_map, dict):
            ods_enabled = bool(ods_map.get(key))
        else:
            ods_enabled = bool(PROFESSIONAL_TEMPLATE_DEFAULT_ODS.get(key))

        if not selected or not allow_ods:
            ods_enabled = False

        field_entry = {
            "key": key,
            "label": display_label,
            "selected": bool(selected),
            "allow_ods": allow_ods,
            "ods_enabled": bool(ods_enabled),
        }
        # Legacy compatibility for template rendering code that still expects has_ods
        field_entry["has_ods"] = field_entry["allow_ods"] and field_entry["ods_enabled"]
        normalized_fields.append(field_entry)

    normalized_ods = {
        field["key"]: field["ods_enabled"]
        for field in normalized_fields
        if field["allow_ods"]
    }

    normalized: dict[str, Any] = {
        "template": template_key,
        "fields": normalized_fields,
        "ods": normalized_ods,
    }

    for key, value in options.items():
        if key not in normalized:
            normalized[key] = value

    return normalized


def _render_template_question_row(
    request: HttpRequest,
    survey: Survey,
    question: SurveyQuestion,
    *,
    group: QuestionGroup | None = None,
    keep_open: bool = False,
    message: str | None = None,
    error_message: str | None = None,
) -> HttpResponse:
    """Re-render a single question row after an HTMX update."""

    question.refresh_from_db()
    prepared = _prepare_question_rendering(survey, [question])
    if prepared:
        question = prepared[0]
    if question.type == SurveyQuestion.Types.TEMPLATE_PATIENT:
        question.options = _normalize_patient_template_options(question.options)
    elif question.type == SurveyQuestion.Types.TEMPLATE_PROFESSIONAL:
        question.options = _normalize_professional_template_options(question.options)

    ctx: dict[str, Any] = {
        "q": question,
        "keep_template_panel_open": keep_open,
    }
    if message:
        ctx["row_message"] = message
    if error_message:
        ctx["row_message_error"] = error_message
    if group is not None:
        ctx["group"] = group
    else:
        ctx["groups"] = survey.question_groups.filter(owner=request.user)
    return render(request, "surveys/partials/question_row.html", ctx)


def _get_professional_group_and_fields(
    survey: Survey,
) -> tuple[QuestionGroup | None, list[str], dict[str, bool]]:
    """Return the Professional details group, selected fields, and ODS toggles map.

    Schema example:
    {"template": "professional_details", "fields": [...], "ods": {field: bool}}
    """
    group = survey.question_groups.filter(
        schema__template="professional_details"
    ).first()
    if not group:
        return None, [], {}
    raw = group.schema or {}
    sel = raw.get("fields") or []
    fields = [k for k in sel if k in PROFESSIONAL_FIELD_DEFS]
    ods_map = raw.get("ods") or {}
    # sanitize ods map to only allowed fields
    ods_clean = {k: bool(ods_map.get(k)) for k in PROFESSIONAL_ODS_FIELDS}
    return group, fields, ods_clean


def _get_professional_dataset_options() -> dict[str, list[dict[str, str]]]:
    """Materialise dataset options for professional fields, keyed by field key.

    Professional-field dropdowns (employing trust, health board, etc.) are
    rendered server-side so that anonymous survey respondents never need to
    call the datasets REST API (which requires authentication). Returns
    ``{field_key: [{"value": code, "label": name}, ...], ...}`` for every
    field in :data:`PROFESSIONAL_FIELD_TO_DATASET` whose dataset exists and
    is active. Fields whose dataset is missing are omitted so the template
    can fall back to a text input.
    """
    keys = set(PROFESSIONAL_FIELD_TO_DATASET.values())
    datasets = {
        ds.key: ds for ds in DataSet.objects.filter(key__in=keys, is_active=True)
    }
    options_by_field: dict[str, list[dict[str, str]]] = {}
    for field_key, dataset_key in PROFESSIONAL_FIELD_TO_DATASET.items():
        dataset = datasets.get(dataset_key)
        if dataset is None:
            continue
        raw = dataset.options
        if isinstance(raw, dict) and raw:
            options_by_field[field_key] = [
                {"value": code, "label": name} for code, name in raw.items()
            ]
        elif isinstance(raw, list) and raw:
            normalised: list[dict[str, str]] = []
            for opt in raw:
                if isinstance(opt, dict):
                    value = str(opt.get("value", opt.get("label", "")))
                    label = str(opt.get("label", value))
                else:
                    value = label = str(opt)
                normalised.append({"value": value, "label": label})
            options_by_field[field_key] = normalised
    return options_by_field


def _survey_collects_patient_data(survey: Survey) -> bool:
    grp, fields = _get_patient_group_and_fields(survey)
    return bool(grp and fields)


@login_required
@email_confirmed_required
def survey_list(request: HttpRequest) -> HttpResponse:
    """Display surveys the user has access to, grouped by access type.

    Access types:
    - Owned: Surveys the user created
    - Team: Surveys belonging to teams the user is a member of
    - Organisation: Surveys in organisations the user is a member of
    - Shared: Surveys explicitly shared with the user via SurveyMembership
    """
    from .models import LANGUAGE_FLAGS, LANGUAGE_NAMES, SurveyMembership

    user = request.user

    # Collect pending authenticated invitations for this user.
    # Used for auto-redirect (pure participants) and the template banner.
    pending_invitations = []
    if user.is_authenticated:
        from django.utils import timezone as _tz

        _now = _tz.now()
        _tokens = (
            SurveyAccessToken.objects.filter(
                for_authenticated=True,
                used_at__isnull=True,
                note__icontains=f"Invited: {user.email}",
            )
            .select_related("survey")
            .order_by("created_at")
        )
        for _tok in _tokens:
            _s = _tok.survey
            _live = (
                _s.status == Survey.Status.PUBLISHED
                and (_s.start_at is None or _s.start_at <= _now)
                and (_s.end_at is None or _now <= _s.end_at)
            )
            pending_invitations.append({"token": _tok, "survey": _s, "is_live": _live})

        # Auto-redirect pure participants (no owned surveys and no
        # distributor memberships) to their first live invite. A
        # distributor membership is real survey access — the appraisee
        # distributing their appraisal survey must not be swallowed by
        # the participant redirect (docs/appraisal-implementation-plan.md
        # §11).
        live_invites = [pi for pi in pending_invitations if pi["is_live"]]
        if live_invites:
            owns_any = Survey.objects.filter(owner=user).exists()
            distributes_any = SurveyMembership.objects.filter(
                user=user, role=SurveyMembership.Role.DISTRIBUTOR
            ).exists()
            if not owns_any and not distributes_any:
                return redirect("surveys:take", slug=live_invites[0]["survey"].slug)

    if not user.is_authenticated:
        return render(
            request,
            "surveys/list.html",
            {
                "surveys": Survey.objects.none(),
                "surveys_with_translations": [],
                "grouped_surveys": [],
                "supported_languages": SUPPORTED_SURVEY_LANGUAGES,
                "language_flags": LANGUAGE_FLAGS,
            },
        )

    # Collect all surveys the user can access, with role information
    survey_access = {}  # survey_id -> {survey, role, source, source_name}

    # 1. Owned surveys - user is the creator/owner
    owned_surveys = Survey.objects.filter(owner=user, is_original=True).select_related(
        "team", "organization"
    )
    for survey in owned_surveys:
        survey_access[survey.id] = {
            "survey": survey,
            "role": "owner",
            "source": "owned",
            "source_name": None,
            "can_edit": True,
            "can_manage": True,
        }

    # 2. Team surveys - surveys belonging to teams user is a member of
    team_memberships = TeamMembership.objects.filter(user=user).select_related("team")
    team_ids = [tm.team_id for tm in team_memberships]
    team_roles = {tm.team_id: tm.role for tm in team_memberships}

    if team_ids:
        team_surveys = Survey.objects.filter(
            team_id__in=team_ids, is_original=True
        ).select_related("team", "organization")
        for survey in team_surveys:
            if survey.id not in survey_access:  # Don't override owned
                team_role = team_roles.get(survey.team_id)
                can_edit = team_role in [
                    TeamMembership.Role.ADMIN,
                    TeamMembership.Role.CREATOR,
                ]
                survey_access[survey.id] = {
                    "survey": survey,
                    "role": team_role,
                    "source": "team",
                    "source_name": survey.team.name if survey.team else None,
                    "can_edit": can_edit,
                    "can_manage": team_role == TeamMembership.Role.ADMIN,
                }

    # 3. Organisation surveys - surveys in orgs user is a member of
    org_memberships = user.org_memberships.select_related("organization")  # type: ignore[attr-defined]
    org_roles = {om.organization_id: om.role for om in org_memberships}

    if org_roles:
        org_surveys = Survey.objects.filter(
            organization_id__in=list(org_roles.keys()), is_original=True
        ).select_related("team", "organization")
        for survey in org_surveys:
            if survey.id not in survey_access:  # Don't override owned or team
                org_role = org_roles.get(survey.organization_id)
                can_edit = org_role in [
                    OrganizationMembership.Role.ADMIN,
                    OrganizationMembership.Role.CREATOR,
                ]
                survey_access[survey.id] = {
                    "survey": survey,
                    "role": org_role,
                    "source": "organisation",
                    "source_name": (
                        survey.organization.name if survey.organization else None
                    ),
                    "can_edit": can_edit,
                    "can_manage": org_role == OrganizationMembership.Role.ADMIN,
                }

    # 4. Explicit SurveyMembership - surveys shared directly with user
    survey_memberships = SurveyMembership.objects.filter(user=user).select_related(
        "survey", "survey__team", "survey__organization"
    )
    for sm in survey_memberships:
        survey = sm.survey
        if not survey.is_original:
            continue
        if survey.id not in survey_access:  # Don't override higher access
            if sm.role == SurveyMembership.Role.DISTRIBUTOR:
                # Distributors get their own honest display group: they
                # distribute (tokens, QR, completion counts) but cannot
                # edit or read results (docs/appraisal-implementation-plan.md
                # §11).
                survey_access[survey.id] = {
                    "survey": survey,
                    "role": sm.role,
                    "source": "distributing",
                    "source_name": None,
                    "can_edit": False,
                    "can_manage": False,
                }
            else:
                can_edit = sm.role in [
                    SurveyMembership.Role.CREATOR,
                    SurveyMembership.Role.EDITOR,
                ]
                survey_access[survey.id] = {
                    "survey": survey,
                    "role": sm.role,
                    "source": "shared",
                    "source_name": None,
                    "can_edit": can_edit,
                    "can_manage": sm.role == SurveyMembership.Role.CREATOR,
                }

    # Group surveys by source for display
    grouped_surveys = {
        "owned": [],
        "team": {},  # team_name -> [surveys]
        "organisation": {},  # org_name -> [surveys]
        "shared": [],
        "distributing": [],
    }

    for access_info in survey_access.values():
        survey = access_info["survey"]
        source = access_info["source"]

        # Get translations
        translations = survey.get_available_translations()
        translation_data = [
            {
                "survey": trans,
                "flag": LANGUAGE_FLAGS.get(trans.language, "🏳️"),
                "language_name": LANGUAGE_NAMES.get(trans.language, trans.language),
                "status": trans.status,
            }
            for trans in translations
        ]

        survey_data = {
            "survey": survey,
            "translations": translation_data,
            "translation_count": len(translation_data),
            "flag": LANGUAGE_FLAGS.get(survey.language, "🏳️"),
            "language_name": LANGUAGE_NAMES.get(survey.language, survey.language),
            "role": access_info["role"],
            "source": source,
            "source_name": access_info["source_name"],
            "can_edit": access_info["can_edit"],
            "can_manage": access_info["can_manage"],
        }

        if source == "owned":
            grouped_surveys["owned"].append(survey_data)
        elif source == "team":
            team_name = access_info["source_name"] or "Unknown Team"
            if team_name not in grouped_surveys["team"]:
                grouped_surveys["team"][team_name] = []
            grouped_surveys["team"][team_name].append(survey_data)
        elif source == "organisation":
            org_name = access_info["source_name"] or "Unknown Organisation"
            if org_name not in grouped_surveys["organisation"]:
                grouped_surveys["organisation"][org_name] = []
            grouped_surveys["organisation"][org_name].append(survey_data)
        elif source == "shared":
            grouped_surveys["shared"].append(survey_data)
        elif source == "distributing":
            grouped_surveys["distributing"].append(survey_data)

    # Sort within each group by survey name
    grouped_surveys["owned"].sort(key=lambda x: x["survey"].name.lower())
    grouped_surveys["shared"].sort(key=lambda x: x["survey"].name.lower())
    grouped_surveys["distributing"].sort(key=lambda x: x["survey"].name.lower())
    for team_name in grouped_surveys["team"]:
        grouped_surveys["team"][team_name].sort(key=lambda x: x["survey"].name.lower())
    for org_name in grouped_surveys["organisation"]:
        grouped_surveys["organisation"][org_name].sort(
            key=lambda x: x["survey"].name.lower()
        )

    # Flatten for backwards compatibility with template (surveys_with_translations)
    all_surveys = list(survey_access.values())
    surveys_with_translations = [
        {
            "survey": item["survey"],
            "translations": item["survey"].get_available_translations(),
            "translation_count": len(item["survey"].get_available_translations()),
            "flag": LANGUAGE_FLAGS.get(item["survey"].language, "🏳️"),
            "language_name": LANGUAGE_NAMES.get(
                item["survey"].language, item["survey"].language
            ),
            "role": item["role"],
            "can_edit": item["can_edit"],
            "can_manage": item["can_manage"],
        }
        for item in all_surveys
    ]

    # Get the original queryset for tier limits
    original_surveys = Survey.objects.filter(
        id__in=[s["survey"].id for s in surveys_with_translations]
    )

    return render(
        request,
        "surveys/list.html",
        {
            "surveys": original_surveys,
            "surveys_with_translations": surveys_with_translations,
            "grouped_surveys": grouped_surveys,
            "supported_languages": SUPPORTED_SURVEY_LANGUAGES,
            "language_flags": LANGUAGE_FLAGS,
            "pending_invitations": pending_invitations,
        },
    )


class SurveyCreateForm(forms.ModelForm):
    slug = forms.SlugField(
        required=False, help_text="Leave blank to auto-generate from name"
    )

    # Encryption options
    ENCRYPTION_CHOICES = [
        ("none", "No encryption"),
        ("option2", "Password + Recovery Phrase encryption"),
    ]

    encryption_option = forms.ChoiceField(
        choices=ENCRYPTION_CHOICES,
        required=False,
        initial="none",
        widget=forms.RadioSelect,
        help_text="Choose encryption method for sensitive survey data",
    )

    password = forms.CharField(
        widget=forms.PasswordInput,
        required=False,
        help_text="Password for unlocking encrypted survey data",
    )

    recovery_phrase = forms.CharField(
        widget=forms.Textarea(attrs={"rows": 3}),
        required=False,
        help_text="12-word recovery phrase as backup unlock method",
    )

    class Meta:
        model = Survey
        fields = ["name", "slug", "description"]

    def clean_name(self):
        name = self.cleaned_data.get("name")
        if not name:
            raise forms.ValidationError("Name is required")
        return name

    def clean_slug(self):
        slug = self.cleaned_data.get("slug")
        name = self.cleaned_data.get("name", "")

        # If slug is not provided, generate it from name
        if not slug and name:
            # Clean the name: remove brackets, apostrophes, and other non-alphanumeric chars
            import re

            cleaned_name = re.sub(
                r"[^\w\s-]", "", name
            )  # Remove special chars except spaces and hyphens
            slug = slugify(cleaned_name)

        # If still no slug after generation, raise error
        if not slug:
            raise forms.ValidationError("Could not generate slug from name")

        # Check for uniqueness
        if Survey.objects.filter(slug=slug).exists():
            raise forms.ValidationError("Slug already in use")

        return slug

    def clean(self):
        cleaned_data = super().clean()
        encryption_option = cleaned_data.get("encryption_option")
        password = cleaned_data.get("password")
        recovery_phrase = cleaned_data.get("recovery_phrase")

        if encryption_option == "option2":
            if not password:
                raise forms.ValidationError("Password is required for encryption")
            if not recovery_phrase:
                raise forms.ValidationError(
                    "Recovery phrase is required for encryption"
                )

            # Validate recovery phrase has 12 words
            words = recovery_phrase.strip().split()
            if len(words) != 12:
                raise forms.ValidationError("Recovery phrase must be exactly 12 words")

        return cleaned_data


@login_required
@email_confirmed_required
@require_http_methods(["GET", "POST"])
def survey_create(request: HttpRequest) -> HttpResponse:
    """
    Create a new survey with encryption support.

    Supports traditional dual-path encryption for all users.
    OIDC integration will be re-added after UserOIDC model integration is complete.
    """
    # Check tier limits for survey creation
    from checktick_app.core.tier_limits import check_survey_creation_limit

    can_create, reason = check_survey_creation_limit(request.user)
    if not can_create:
        messages.error(request, reason)
        return redirect("surveys:list")
    if request.method == "POST":
        form = SurveyCreateForm(request.POST)
        if form.is_valid():
            survey: Survey = form.save(commit=False)
            survey.owner = request.user

            # Auto-assign to the user's organisation if they are an owner or admin.
            # This ensures the survey appears in the User Management hub.
            if not survey.organization_id:
                user_org = (
                    Organization.objects.filter(
                        models.Q(owner=request.user)
                        | models.Q(
                            memberships__user=request.user,
                            memberships__role=OrganizationMembership.Role.ADMIN,
                        )
                    )
                    .distinct()
                    .first()
                )
                if user_org:
                    survey.organization = user_org

            # Handle traditional encryption if requested
            encryption_option = form.cleaned_data.get("encryption_option")

            if encryption_option == "option2":
                # Set up dual encryption
                password = form.cleaned_data.get("password")
                recovery_phrase = form.cleaned_data.get("recovery_phrase")

                if password and recovery_phrase:
                    try:
                        # Generate a submission keypair: responses are
                        # encrypted with the public key; the private key is
                        # wrapped with the owner's credentials below.
                        survey_kek = survey.setup_submission_keypair()

                        # Store hash for legacy API compatibility
                        from .utils import make_key_hash

                        digest, salt = make_key_hash(survey_kek)
                        survey.key_hash = digest
                        survey.key_salt = salt

                        # Save the survey first to get a primary key
                        survey.save()

                        # Set up dual encryption
                        recovery_words = recovery_phrase.strip().split()
                        survey.set_dual_encryption(survey_kek, password, recovery_words)

                        # Also set up OIDC encryption if user has OIDC authentication
                        if hasattr(request.user, "oidc"):
                            try:
                                survey.set_oidc_encryption(survey_kek, request.user)
                                logger.info(
                                    f"Added OIDC encryption for survey {survey.slug} (provider: {request.user.oidc.provider})"
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Failed to add OIDC encryption to survey {survey.slug}: {e}"
                                )
                                # Don't fail the entire survey creation if OIDC encryption fails

                        # Also set up organization encryption if user belongs to an organization
                        if (
                            survey.organization
                            and survey.organization.encrypted_master_key
                        ):
                            try:
                                survey.set_org_encryption(
                                    survey_kek, survey.organization
                                )
                                logger.info(
                                    f"Added organization encryption for survey {survey.slug} (org: {survey.organization.name})"
                                )
                            except Exception as e:
                                logger.warning(
                                    f"Failed to add organization encryption to survey {survey.slug}: {e}"
                                )
                                # Don't fail the entire survey creation if org encryption fails

                        # Auto-create the default section so the user can start
                        # adding questions immediately without naming a group.
                        create_default_section(survey, request.user)

                        # Determine success message based on encryption methods
                        if hasattr(request.user, "oidc"):
                            provider_name = _oidc_provider_display(request)
                            messages.success(
                                request,
                                f"Survey created with dual-path encryption + automatic {provider_name} unlock! "
                                "Keep your password and recovery phrase safe.",
                            )
                        else:
                            messages.success(
                                request,
                                "Survey created with dual-path encryption! "
                                "Keep your password and recovery phrase safe.",
                            )
                        return redirect("surveys:dashboard", slug=survey.slug)

                    except Exception as e:
                        logger.error(f"Failed to create encrypted survey: {e}")
                        messages.error(
                            request,
                            "Failed to set up encryption. Please check your password and recovery phrase.",
                        )
                        return render(request, "surveys/create.html", {"form": form})

            # No encryption or other options
            survey.save()
            # Auto-create the default section so the user can start
            # adding questions immediately without naming a group.
            create_default_section(survey, request.user)
            return redirect("surveys:dashboard", slug=survey.slug)
    else:
        form = SurveyCreateForm()
    return render(request, "surveys/create.html", {"form": form})


@login_required
def survey_clone(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Clone an existing survey, creating a complete copy with all questions and settings.
    """
    # Get the source survey
    survey = get_object_or_404(Survey, slug=slug)

    # Check permissions - require edit access to clone
    require_can_edit(request.user, survey)

    try:
        # Create the clone using the model method
        cloned_survey = survey.create_clone()

        messages.success(
            request,
            f'Survey cloned successfully! The new survey "{cloned_survey.name}" has been created as a draft.',
        )
        return redirect("surveys:dashboard", slug=cloned_survey.slug)

    except Exception as e:
        logger.error(f"Failed to clone survey {slug}: {e}")
        messages.error(
            request, "Failed to clone survey. Please try again or contact support."
        )
        return redirect("surveys:list")


@login_required
@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="10/m", block=True)
def survey_detail(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    # Only authenticated users with view permission may access any survey
    require_can_view(request.user, survey)

    # Prevent the survey owner from submitting responses directly in the live view
    if request.user.is_authenticated and survey.owner_id == request.user.id:
        messages.info(
            request,
            "You are the owner. Use Groups to manage questions or Preview to see the participant view.",
        )
        return redirect("surveys:groups", slug=slug)

    # Determine demographics and professional configuration upfront
    patient_group, demographics_fields = _get_patient_group_and_fields(survey)
    prof_group, professional_fields, professional_ods = (
        _get_professional_group_and_fields(survey)
    )

    if request.method == "POST":
        answers = {}
        template_patient_payload: dict[str, str] = {}
        template_professional_payload: dict[str, str] = {}
        repeat_config = _build_repeat_config(survey)
        repeatable_qids = _repeatable_question_ids(survey, repeat_config)
        for q in survey.questions.all():
            key = f"q_{q.id}"
            if q.type == SurveyQuestion.Types.TEMPLATE_PATIENT:
                fields_meta = []
                opts = q.options or {}
                try:
                    fields_meta = opts.get("fields", []) if hasattr(opts, "get") else []
                except Exception:
                    fields_meta = []
                block: dict[str, str] = {}
                for field in fields_meta:
                    fkey = field.get("key") if isinstance(field, dict) else field
                    if not fkey:
                        continue
                    selected = True
                    if isinstance(field, dict) and "selected" in field:
                        selected = bool(field.get("selected"))
                    if not selected:
                        continue
                    val = request.POST.get(f"{key}_{fkey}")
                    if val:
                        block[str(fkey)] = val
                if opts.get("address_lookup"):
                    if "post_code" not in block:
                        val = request.POST.get(f"{key}_post_code")
                        if val:
                            block["post_code"] = val
                    for af in ADDRESS_FIELD_KEYS:
                        val = request.POST.get(f"{key}_{af}")
                        if val:
                            block[str(af)] = val
                if block:
                    template_patient_payload.update(block)
                answers[str(q.id)] = {
                    "template": "patient_details_encrypted",
                    "fields": list(block.keys()),
                }
                continue
            if q.type == SurveyQuestion.Types.TEMPLATE_PROFESSIONAL:
                fields_meta = []
                opts = q.options or {}
                try:
                    fields_meta = opts.get("fields", []) if hasattr(opts, "get") else []
                except Exception:
                    fields_meta = []
                block: dict[str, str] = {}
                for field in fields_meta:
                    fkey = field.get("key") if isinstance(field, dict) else field
                    if not fkey:
                        continue
                    selected = True
                    if isinstance(field, dict) and "selected" in field:
                        selected = bool(field.get("selected"))
                    if not selected:
                        continue
                    val = request.POST.get(f"{key}_{fkey}")
                    if val:
                        block[str(fkey)] = val
                    allow_ods = (
                        bool(field.get("allow_ods"))
                        if isinstance(field, dict)
                        else False
                    )
                    ods_enabled = (
                        bool(field.get("ods_enabled"))
                        if isinstance(field, dict)
                        else False
                    )
                    if allow_ods and ods_enabled:
                        ods_val = request.POST.get(f"{key}_{fkey}_ods")
                        if ods_val:
                            block[f"{fkey}_ods"] = ods_val
                if opts.get("address_lookup"):
                    if "post_code" not in block:
                        val = request.POST.get(f"{key}_post_code")
                        if val:
                            block["post_code"] = val
                    for af in ADDRESS_FIELD_KEYS:
                        val = request.POST.get(f"{key}_{af}")
                        if val:
                            block[str(af)] = val
                if block:
                    template_professional_payload.update(block)
                answers[str(q.id)] = {
                    "template": "professional_details",
                    "fields": list(block.keys()),
                }
                continue
            value = _collect_question_answer(q, request.POST, repeatable_qids)
            answers[str(q.id)] = value
            followups = _collect_question_followups(q, request.POST)
            if followups:
                answers[f"{q.id}_followup"] = followups

        # Validate repeat min_count on submission.
        min_errors = _validate_repeat_min_counts(survey, answers, repeat_config)
        if min_errors:
            for msg in min_errors:
                messages.error(request, msg)
            return redirect("surveys:detail", slug=slug)

        # Validate date/time/datetime answers (parseable + within range).
        datetime_errors = _validate_text_format_answers(survey, answers)
        if datetime_errors:
            for msg in datetime_errors:
                messages.error(request, msg)
            return redirect("surveys:detail", slug=slug)

        # Collect professional details (non-encrypted)
        professional_payload = {**template_professional_payload}
        for field in professional_fields:
            val = request.POST.get(f"prof_{field}")
            if val:
                professional_payload[field] = val
            # Optional ODS code for certain fields
            if professional_ods.get(field):
                ods_val = request.POST.get(f"prof_{field}_ods")
                if ods_val:
                    professional_payload[f"{field}_ods"] = ods_val

        resp = SurveyResponse(
            survey=survey,
            answers={
                **answers,
                **(
                    {"professional": professional_payload}
                    if professional_payload
                    else {}
                ),
            },
            submitted_by=request.user if request.user.is_authenticated else None,
        )
        # Optionally store demographics if provided under special keys
        demo = {**template_patient_payload}
        for field in demographics_fields:
            val = request.POST.get(field)
            if val:
                demo[field] = val
        # Enrich with IMD data if enabled and postcode is present
        demo = _enrich_demographics_with_imd(demo, patient_group)
        if survey.has_submission_keypair() and survey.status != Survey.Status.DRAFT:
            # Public-key submission encryption: no key material needed from
            # the participant; decryption requires the owner's unlock.
            resp.store_submission(
                bytes(survey.submission_public_key),
                resp.answers,
                demo or None,
            )
        elif demo:
            # Legacy path: demographics-only encryption when the owner has
            # unlocked this survey in the current session.
            survey_key = get_survey_key_from_session(request, slug)
            if survey_key:
                resp.store_demographics(survey_key, demo)
        try:
            resp.save()
        except Exception:
            messages.error(request, "You have already submitted this survey.")
            return redirect("surveys:detail", slug=slug)

        messages.success(request, "Thank you for your response.")
        return redirect("surveys:detail", slug=slug)

    _prepare_question_rendering(survey)
    # Prepare ordered questions by group position, then by question order within group
    all_questions = list(
        survey.questions.select_related("group").prefetch_related("images").all()
    )
    qs = _order_questions_by_group(survey, all_questions)
    # Reassign: grid rows are filtered out of the participant-facing
    # sequence (they render inline inside their stem).
    qs = _annotate_question_render_sequence(survey, qs)
    has_patient_template = any(
        getattr(q, "type", None) == SurveyQuestion.Types.TEMPLATE_PATIENT for q in qs
    )
    has_professional_template = any(
        getattr(q, "type", None) == SurveyQuestion.Types.TEMPLATE_PROFESSIONAL
        for q in qs
    )
    show_patient_details = patient_group is not None and not has_patient_template
    show_professional_details = prof_group is not None and not has_professional_template
    # Suppress the section header for single-section surveys so participants
    # see "just questions" (matches the builder's invisible-until-needed model).
    distinct_group_ids = {q.group_id for q in qs if q.group_id}
    single_section = len(distinct_group_ids) <= 1
    # Style overrides
    style = survey.style or {}
    brand_overrides = _sanitise_brand_overrides(
        {
            "title": style.get("title"),
            "icon_url": style.get("icon_url"),
            "theme_name": style.get("theme_name"),
            "font_heading": style.get("font_heading"),
            "font_body": style.get("font_body"),
            "primary_hex": style.get("primary_color"),
            "font_css_url": style.get("font_css_url"),
        }
    )

    # Build branching configuration for client-side logic
    branching_config = _build_branching_config(qs)
    repeat_config = _build_repeat_config(survey)
    repeatable_qids = _repeatable_question_ids(survey, repeat_config)

    ctx = {
        "survey": survey,
        "questions": qs,
        "branching_config": json.dumps(branching_config),
        "single_section": single_section,
        "show_patient_details": show_patient_details,
        "demographics_fields": demographics_fields,
        "demographic_defs": DEMOGRAPHIC_FIELD_DEFS,
        "demographics_fields_with_labels": [
            (k, DEMOGRAPHIC_FIELD_DEFS[k]) for k in demographics_fields
        ],
        "show_professional_details": show_professional_details,
        "professional_fields": professional_fields,
        "professional_defs": PROFESSIONAL_FIELD_DEFS,
        "professional_ods": professional_ods,
        "professional_field_datasets": PROFESSIONAL_FIELD_TO_DATASET,
        "address_lookup_configured": AddressLookupService.is_configured(),
        "professional_dataset_options": (
            _get_professional_dataset_options()
            if (show_professional_details or has_professional_template)
            else {}
        ),
        "repeat_config": repeat_config,
        "repeat_config_json": json.dumps(repeat_config),
        "repeatable_qids_json": json.dumps(sorted(str(x) for x in repeatable_qids)),
    }

    # Import language constants for flags
    if any(
        v for k, v in brand_overrides.items() if k != "primary_hex"
    ) or brand_overrides.get("primary_hex"):
        # Only override if any per-survey style is set; otherwise use context processor defaults
        ctx["brand"] = {
            "title": brand_overrides.get("title")
            or getattr(settings, "BRAND_TITLE", "CheckTick"),
            "icon_url": brand_overrides.get("icon_url")
            or getattr(settings, "BRAND_ICON_URL", "/static/favicon.ico"),
            "theme_name": brand_overrides.get("theme_name")
            or getattr(settings, "BRAND_THEME", "checktick"),
            "font_heading": sanitize_font_family(
                brand_overrides.get("font_heading")
                or getattr(
                    settings,
                    "BRAND_FONT_HEADING",
                    "'IBM Plex Sans', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, 'Apple Color Emoji', 'Segoe UI Emoji'",
                )
            ),
            "font_body": sanitize_font_family(
                brand_overrides.get("font_body")
                or getattr(
                    settings,
                    "BRAND_FONT_BODY",
                    "Merriweather, ui-serif, Georgia, Cambria, 'Times New Roman', Times, serif",
                )
            ),
            "font_css_url": brand_overrides.get("font_css_url")
            or getattr(
                settings,
                "BRAND_FONT_CSS_URL",
                "https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;600;700&family=Merriweather:wght@300;400;700&display=swap",
            ),
            "primary": hex_to_oklch(brand_overrides.get("primary_hex") or ""),
        }
    return render(
        request,
        "surveys/detail.html",
        ctx,
    )


@login_required
@require_http_methods(["GET", "POST"])
def survey_preview(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    # Handle POST in preview mode - redirect to preview thank you without saving
    if request.method == "POST":
        return redirect("surveys:preview_thank_you", slug=slug)

    # Render the same detail template in preview mode
    # Section menu: simulate selection (step 9). If the survey uses
    # section_menu layout, the preview shows a Simulate Selection panel.
    # When ``?simulate_groups=1,3`` is present, the questions are filtered
    # to those groups (plus mandatory ones).
    simulated_group_ids: list[int] | None = None
    section_menu_preview = None
    section_menu_has_explicit_selection = False
    if survey.layout == Survey.Layout.SECTION_MENU:
        menu = getattr(survey, "section_menu", None)
        if menu is None:
            menu = SectionMenu.objects.create(survey=survey)
        _sync_section_menu_items(menu, survey)
        mandatory_ids = set(
            menu.items.filter(is_pickable=False).values_list("group_id", flat=True)
        )
        pickable_items = list(
            menu.items.filter(is_pickable=True)
            .select_related("group")
            .order_by("order")
        )
        # Default preview: only mandatory sections render (pickable sections
        # are hidden until the author ticks them in the simulate panel).
        # This mirrors what a participant sees before they pick anything.
        simulated_group_ids = list(mandatory_ids)
        section_menu_preview = {
            "menu": menu,
            "pickable_items": pickable_items,
            "mandatory_ids": mandatory_ids,
        }
        if "simulate_groups" in request.GET:
            section_menu_has_explicit_selection = True
            # The simulate panel submits multiple checkboxes all named
            # ``simulate_groups``, which the browser serialises as repeated
            # query keys (``?simulate_groups=1&simulate_groups=3``).
            # ``request.GET.get()`` only returns the first value, silently
            # dropping the rest, so use ``getlist()`` and also tolerate
            # comma-separated values for bookmarked/shareable URLs.
            sim_values: list[str] = list(request.GET.getlist("simulate_groups"))
            # Flatten any comma-separated entries (e.g. "1,3") into individual ids.
            sim_ids: set[int] = set()
            for entry in sim_values:
                for piece in str(entry).split(","):
                    piece = piece.strip()
                    if piece.isdigit():
                        sim_ids.add(int(piece))
            simulated_group_ids = list((sim_ids | mandatory_ids))

    # RCT: simulate arm (step 8). If ``?simulate_arm=<arm_id>`` is present,
    # the questions are filtered to that arm's groups (ordered by
    # _resolved_group_order_ids). A "Simulate arm" panel on the preview
    # page lets the author pick an arm without a real participant.
    rct_preview = None
    if survey.layout == Survey.Layout.RCT:
        rmenu = getattr(survey, "randomised_menu", None)
        if rmenu is None:
            rmenu = RandomisedMenu.objects.create(survey=survey)
        rct_arms = list(rmenu.arms.order_by("order", "id").prefetch_related("groups"))
        rct_preview = {"menu": rmenu, "arms": rct_arms}
        sim_arm_raw = request.GET.get("simulate_arm", "")
        if sim_arm_raw.isdigit():
            sim_arm_id = int(sim_arm_raw)
            sim_arm = next((a for a in rct_arms if a.id == sim_arm_id), None)
            if sim_arm is not None:
                arm_group_ids = set(sim_arm.groups.values_list("id", flat=True))
                if arm_group_ids:
                    ordered = _resolved_group_order_ids(survey)
                    simulated_group_ids = [g for g in ordered if g in arm_group_ids]
                else:
                    simulated_group_ids = []

    # Staged: simulate phase (step 6). If ``?simulate_phase=<phase_id>`` is
    # present, the questions are filtered to that phase's groups (ordered
    # by _resolved_group_order_ids) regardless of whether the phase is
    # currently open. A "Simulate phase" panel on the preview page lets the
    # author preview a future phase without waiting for its window.
    staged_preview = None
    if survey.layout == Survey.Layout.STAGED:
        smenu = getattr(survey, "staged_menu", None)
        if smenu is None:
            smenu = StagedMenu.objects.create(survey=survey)
        staged_phases = list(
            smenu.phases.order_by("order", "id").prefetch_related("groups")
        )
        staged_preview = {"menu": smenu, "phases": staged_phases}
        sim_phase_raw = request.GET.get("simulate_phase", "")
        if sim_phase_raw.isdigit():
            sim_phase_id = int(sim_phase_raw)
            sim_phase = next((p for p in staged_phases if p.id == sim_phase_id), None)
            if sim_phase is not None:
                phase_group_ids = set(sim_phase.groups.values_list("id", flat=True))
                if phase_group_ids:
                    ordered = _resolved_group_order_ids(survey)
                    simulated_group_ids = [g for g in ordered if g in phase_group_ids]
                else:
                    simulated_group_ids = []

    # Matrix: simulate section (step 6). If ``?simulate_section=<gid>`` is
    # present, the questions are filtered to that one section so the author
    # can preview what a participant would see when they open that card.
    matrix_preview = None
    if survey.layout == Survey.Layout.MATRIX:
        mmenu = getattr(survey, "matrix_menu", None)
        if mmenu is None:
            mmenu = MatrixMenu.objects.create(survey=survey)
        matrix_preview = {"menu": mmenu}
        sim_section_raw = request.GET.get("simulate_section", "")
        if sim_section_raw.isdigit():
            sim_section_id = int(sim_section_raw)
            survey_group_ids = set(survey.question_groups.values_list("id", flat=True))
            if sim_section_id in survey_group_ids:
                simulated_group_ids = [sim_section_id]

    # Delphi: simulate round. If ``?simulate_round=<round_id>`` is present,
    # the questions are filtered to that round's groups (ordered by
    # _resolved_group_order_ids) regardless of whether the round is
    # currently open. A "Simulate round" panel on the preview page lets the
    # author preview a future round without waiting for its window.
    delphi_preview = None
    if survey.layout == Survey.Layout.DELPHI:
        dmenu = getattr(survey, "delphi_menu", None)
        if dmenu is None:
            dmenu = DelphiMenu.objects.create(survey=survey)
        delphi_rounds = list(
            dmenu.rounds.order_by("order", "id").prefetch_related("groups")
        )
        delphi_preview = {"menu": dmenu, "rounds": delphi_rounds}
        sim_round_raw = request.GET.get("simulate_round", "")
        if sim_round_raw.isdigit():
            sim_round_id = int(sim_round_raw)
            sim_round = next((r for r in delphi_rounds if r.id == sim_round_id), None)
            if sim_round is not None:
                round_group_ids = set(sim_round.groups.values_list("id", flat=True))
                if round_group_ids:
                    ordered = _resolved_group_order_ids(survey)
                    simulated_group_ids = [g for g in ordered if g in round_group_ids]
                else:
                    simulated_group_ids = []

    # Diary / EMA: simulate window (see docs/diary-ema-implementation-
    # plan.md §8 Preview). A "Simulate window" panel on the preview page
    # lets the author preview what a participant would see when a window
    # is open. Since a diary entry uses the full group set, the simulation
    # just renders all questions (no filtering needed). The panel shows
    # the current schedule config and a note about the current window
    # status.
    diary_preview = None
    if survey.layout == Survey.Layout.DIARY:
        dmenu = getattr(survey, "diary_menu", None)
        if dmenu is None:
            dmenu = DiaryMenu.objects.create(survey=survey)
        diary_preview = {"menu": dmenu}

    # Respondent categories: simulate category values (see docs/
    # respondent-categories-implementation-plan.md §Preview). If
    # ``?simulate_category=<dim>:<value>,<dim>:<value>`` is present, the
    # category filter uses the simulated values instead of resolving from
    # token/question/profile. A "Simulate category" panel on the preview
    # page lets the author pick a value per dimension without a real
    # participant. Available for any layout when the survey has
    # RespondentCategory rows. The simulated values also drive {{dim}}
    # substitution in content blocks (docs/
    # content-block-category-substitution-implementation-plan.md
    # §Substitution contract).
    category_preview = None
    sim_values: dict[str, str] = {}
    if survey.respondent_categories.exists():
        categories = list(survey.respondent_categories.order_by("order", "id"))
        category_preview = {"categories": categories}
        sim_cat_raw = request.GET.get("simulate_category", "")
        if sim_cat_raw:
            for pair in sim_cat_raw.split(","):
                pair = pair.strip()
                if ":" in pair:
                    dim, val = pair.split(":", 1)
                    sim_values[dim.strip()] = val.strip()
        # Free-text dimensions (issue #353): the simulate panel renders a
        # per-dimension text input instead of a select over allowed_values,
        # so any typed value can be simulated.
        for cat in categories:
            if cat.free_text:
                sim_val = (
                    request.GET.get(f"simulate_category_{cat.name}", "") or ""
                ).strip()
                if sim_val:
                    sim_values[cat.name] = sim_val
        # Echo the applied values back to the panel inputs.
        category_preview["values"] = sim_values
        if sim_values:
            category_visible = _category_visible_group_ids(survey, sim_values)
            if category_visible is not None:
                if simulated_group_ids is None:
                    simulated_group_ids = list(category_visible)
                else:
                    simulated_group_ids = [
                        gid for gid in simulated_group_ids if gid in category_visible
                    ]

    _prepare_question_rendering(survey)
    all_questions = list(
        survey.questions.select_related("group", "dataset")
        .prefetch_related("images")
        .all()
    )
    # Hint for the Simulate category panel (issue #349 edge case 3): when a
    # content block carries a {{dim}} placeholder, the panel explains that
    # picking simulated values is how the author sees them substituted —
    # the author is never shown a bare placeholder with no explanation.
    if category_preview is not None:
        category_preview["has_placeholders"] = any(
            q.type == SurveyQuestion.Types.CONTENT_BLOCK
            and any(
                _CATEGORY_PLACEHOLDER_RE.search(str((q.options or {}).get(field) or ""))
                for field in ("heading", "subtitle", "body_md")
            )
            for q in all_questions
        )
    qs = _order_questions_by_group(survey, all_questions, simulated_group_ids)
    _inject_dataset_options(qs)
    # Content block {{dim}} substitution: the preview path substitutes the
    # ?simulate_category= values (empty when absent — same semantics as the
    # live path: known-but-unresolved renders empty).
    # Reassign: grid rows are filtered out of the participant-facing
    # sequence (they render inline inside their stem).
    qs = _annotate_question_render_sequence(survey, qs, sim_values)
    patient_group, demographics_fields = _get_patient_group_and_fields(survey)
    prof_group, professional_fields, professional_ods = (
        _get_professional_group_and_fields(survey)
    )
    show_patient_details = patient_group is not None
    show_professional_details = prof_group is not None
    has_professional_template = any(
        getattr(q, "type", None) == SurveyQuestion.Types.TEMPLATE_PROFESSIONAL
        for q in qs
    )
    # Suppress the section header for single-section surveys so participants
    # see "just questions" (matches the builder's invisible-until-needed model).
    distinct_group_ids = {q.group_id for q in qs if q.group_id}
    single_section = len(distinct_group_ids) <= 1
    style = survey.style or {}
    brand_overrides = _sanitise_brand_overrides(
        {
            "title": style.get("title"),
            "icon_url": style.get("icon_url"),
            "theme_name": style.get("theme_name"),
            "font_heading": style.get("font_heading"),
            "font_body": style.get("font_body"),
            "primary_hex": style.get("primary_color"),
            "font_css_url": style.get("font_css_url"),
        }
    )

    # Build branching configuration for client-side logic
    branching_config = _build_branching_config(qs)
    repeat_config = _build_repeat_config(survey)
    repeatable_qids = _repeatable_question_ids(survey, repeat_config)

    ctx = {
        "survey": survey,
        "questions": qs,
        "branching_config": json.dumps(branching_config),
        "repeat_config": repeat_config,
        "repeat_config_json": json.dumps(repeat_config),
        "repeatable_qids_json": json.dumps(sorted(str(x) for x in repeatable_qids)),
        "single_section": single_section,
        "show_patient_details": show_patient_details,
        "demographics_fields": demographics_fields,
        "demographic_defs": DEMOGRAPHIC_FIELD_DEFS,
        "demographics_fields_with_labels": [
            (k, DEMOGRAPHIC_FIELD_DEFS[k]) for k in demographics_fields
        ],
        "show_professional_details": show_professional_details,
        "professional_fields": professional_fields,
        "professional_defs": PROFESSIONAL_FIELD_DEFS,
        "professional_ods": professional_ods,
        "professional_field_datasets": PROFESSIONAL_FIELD_TO_DATASET,
        "address_lookup_configured": AddressLookupService.is_configured(),
        "professional_dataset_options": (
            _get_professional_dataset_options()
            if (show_professional_details or has_professional_template)
            else {}
        ),
        "is_preview": True,  # Flag to indicate this is preview mode
        # Section menu simulate selection panel (step 9).
        "section_menu_preview": section_menu_preview,
        "simulated_group_ids": simulated_group_ids or [],
        "section_menu_has_explicit_selection": section_menu_has_explicit_selection,
        # RCT simulate arm panel (step 8).
        "rct_preview": rct_preview,
        # Staged simulate phase panel (step 6).
        "staged_preview": staged_preview,
        # Matrix simulate section panel (step 6).
        "matrix_preview": matrix_preview,
        # Delphi simulate round panel.
        "delphi_preview": delphi_preview,
        # Diary simulate window panel.
        "diary_preview": diary_preview,
        # Respondent categories simulate panel.
        "category_preview": category_preview,
        # Guided layout: preview also renders one question per screen so the
        # author can test the flow without a real participant.
        "is_guided": survey.layout == Survey.Layout.GUIDED,
    }
    if any(
        v for k, v in brand_overrides.items() if k != "primary_hex"
    ) or brand_overrides.get("primary_hex"):
        ctx["brand"] = {
            "title": brand_overrides.get("title")
            or getattr(settings, "BRAND_TITLE", "CheckTick"),
            "icon_url": brand_overrides.get("icon_url")
            or getattr(settings, "BRAND_ICON_URL", "/static/favicon.ico"),
            "theme_name": brand_overrides.get("theme_name")
            or getattr(settings, "BRAND_THEME", "checktick"),
            "font_heading": sanitize_font_family(
                brand_overrides.get("font_heading")
                or getattr(
                    settings,
                    "BRAND_FONT_HEADING",
                    "'IBM Plex Sans', ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Helvetica, Arial, 'Apple Color Emoji', 'Segoe UI Emoji'",
                )
            ),
            "font_body": sanitize_font_family(
                brand_overrides.get("font_body")
                or getattr(
                    settings,
                    "BRAND_FONT_BODY",
                    "Merriweather, ui-serif, Georgia, Cambria, 'Times New Roman', Times, serif",
                )
            ),
            "font_css_url": brand_overrides.get("font_css_url")
            or getattr(
                settings,
                "BRAND_FONT_CSS_URL",
                "https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;600;700&family=Merriweather:wght@300;400;700&display=swap",
            ),
            "primary": hex_to_oklch(brand_overrides.get("primary_hex") or ""),
        }
    return render(
        request,
        "surveys/detail.html",
        ctx,
    )


def _prefetch_conditions(
    qs: QuerySet[SurveyQuestion],
) -> QuerySet[SurveyQuestion]:
    try:
        return qs.prefetch_related(
            "conditions__target_question",
        )
    except DatabaseError as exc:  # pragma: no cover - exercised via tests
        logger.warning("Skipping condition prefetch due to database error: %s", exc)
        return qs


def _load_conditions(question: SurveyQuestion) -> list[SurveyQuestionCondition]:
    try:
        return list(question.conditions.all())
    except DatabaseError as exc:  # pragma: no cover - exercised via tests
        logger.warning(
            "Skipping condition load for question %s due to database error: %s",
            question.id,
            exc,
        )
        return []


def _resolve_section_target_question(
    survey: Survey, group: QuestionGroup
) -> SurveyQuestion | None:
    """Resolve a section (group) target to its first question.

    Used at config-build time so the participant JS and the Survey Map see a
    normal jump_to with a target_question, even when the author targeted a
    whole section via target_group.
    """
    return (
        SurveyQuestion.objects.filter(survey=survey, group=group)
        .order_by("order", "id")
        .first()
    )


def _build_branching_config(questions: list[SurveyQuestion]) -> dict[str, Any]:
    """
    Build JavaScript-friendly configuration for client-side branching logic.

    Returns a dictionary that will be JSON-serialized for the frontend:
    {
        "questions": [question_ids in order],
        "conditions": {question_id: [conditions]},
        "show_conditions": {question_id: [incoming SHOW conditions]}
    }
    """
    config: dict[str, Any] = {
        "questions": [],
        "conditions": {},
        "show_conditions": {},
        "hidden_by_default": {},
    }

    for q in questions:
        q_id = str(q.id)
        config["questions"].append(q_id)
        config["hidden_by_default"][q_id] = bool(q.hidden_by_default)

        # Get outgoing conditions from this question
        try:
            conditions = list(q.conditions.all())
        except Exception:
            conditions = []

        if conditions:
            config["conditions"][q_id] = []
            for cond in conditions:
                # Resolve section targets (target_group) to the first question
                # in the section at config-build time.
                target_question_id = None
                if cond.target_question_id is not None:
                    target_question_id = str(cond.target_question_id)
                elif cond.target_group_id is not None:
                    resolved = _resolve_section_target_question(
                        cond.question.survey, cond.target_group
                    )
                    if resolved is not None:
                        target_question_id = str(resolved.id)
                cond_data = {
                    "operator": cond.operator,
                    "value": cond.value or "",
                    "action": cond.action,
                    "target_question": target_question_id,
                }
                config["conditions"][q_id].append(cond_data)

    # Build show_conditions map (incoming SHOW conditions)
    for q in questions:
        q_id = str(q.id)
        try:
            show_conditions = SurveyQuestionCondition.objects.filter(
                target_question=q, action=SurveyQuestionCondition.Action.SHOW
            ).select_related("question")

            if show_conditions.exists():
                config["show_conditions"][q_id] = []
                for cond in show_conditions:
                    cond_data = {
                        "source_question": str(cond.question.id),
                        "operator": cond.operator,
                        "value": cond.value or "",
                    }
                    config["show_conditions"][q_id].append(cond_data)
        except Exception:
            pass

    return config


def _build_repeat_config(survey: Survey) -> dict[int, dict]:
    """Return ``{group_id: {key, name, min, max}}`` for repeatable groups.

    A group is considered repeatable when it belongs to a
    :class:`CollectionDefinition` that permits more than one instance
    (``max_count`` is ``None`` for unlimited, or greater than 1).
    Groups linked to a single-instance collection (``cardinality == one`` or
    ``max_count == 1``) are not given a repeat UI.
    """
    config: dict[int, dict] = {}
    try:
        items = list(
            CollectionItem.objects.select_related("collection").filter(
                collection__survey=survey, group__isnull=False
            )
        )
    except Exception:
        return config
    for item in items:
        col = item.collection
        max_c = col.max_count
        if max_c is not None and int(max_c) <= 1:
            continue
        if item.group_id in config:
            continue
        config[item.group_id] = {
            "key": col.key,
            "name": col.name,
            "min": col.min_count or 0,
            "max": max_c,  # None => unlimited
        }
    return config


def _repeatable_question_ids(
    survey: Survey, repeat_config: dict[int, dict]
) -> set[int]:
    """Return the set of question ids whose group is repeatable.

    Template patient/professional questions are excluded because they use
    field-level sub-inputs (``q_{qid}_{field}``) that are not compatible with
    the per-instance repeat field naming.
    """
    if not repeat_config:
        return set()
    try:
        return set(
            survey.questions.filter(group_id__in=repeat_config.keys())
            .exclude(
                type__in=[
                    SurveyQuestion.Types.TEMPLATE_PATIENT,
                    SurveyQuestion.Types.TEMPLATE_PROFESSIONAL,
                ]
            )
            .values_list("id", flat=True)
        )
    except Exception:
        return set()


def _collect_question_answer(
    q: SurveyQuestion, post: QueryDict, repeatable_qids: set[int]
):
    """Collect a single (non-template) question's answer from POST data.

    For repeatable questions, returns an ordered list of per-instance values
    (one entry per non-empty instance). For non-repeatable questions, returns
    a scalar (text/select/radio) or a list (``mc_multi``/``orderable``),
    preserving the legacy answer shape.
    """
    is_multi = q.type in {"mc_multi", "orderable"}
    if q.id in repeatable_qids:
        instances: dict[int, Any] = {}
        pattern = re.compile(rf"^q_{q.id}(?:__r(\d+))?$")
        for key in post.keys():
            m = pattern.match(key)
            if not m:
                continue
            idx = int(m.group(1)) if m.group(1) else 0
            instances[idx] = post.getlist(key) if is_multi else post.get(key)
        ordered: list[Any] = []
        for idx in sorted(instances):
            v = instances[idx]
            if is_multi:
                if v:
                    ordered.append(v)
            else:
                if v not in (None, "", []):
                    ordered.append(v)
        return ordered
    return post.getlist(f"q_{q.id}") if is_multi else post.get(f"q_{q.id}")


def _option_followup_requirements(q: SurveyQuestion) -> list[dict[str, Any]]:
    """Follow-up requirements for a question's options.

    Returns one entry per option with an enabled follow-up:
    ``{value, label, fu, answer_key}`` where ``value`` is the option's
    submitted value, ``label`` its display text, ``fu`` the
    followup_text dict, and ``answer_key`` the suffix used in the
    stored follow-up answers (renderable option index for choice
    questions — group-heading markers never consume an index — or the
    yes/no/dont_know value for yes/no questions).
    """
    requirements: list[dict[str, Any]] = []
    options = q.options if isinstance(q.options, list) else []
    idx = 0
    for opt in options:
        if not isinstance(opt, dict):
            continue
        if opt.get("type") in {"option_group", "question_followup"}:
            continue
        fu = opt.get("followup_text")
        if isinstance(fu, dict) and fu.get("enabled"):
            answer_key = (
                str(opt.get("value") or "")
                if q.type == SurveyQuestion.Types.YESNO
                else str(idx)
            )
            requirements.append(
                {
                    "value": opt.get("value"),
                    "label": str(opt.get("label") or ""),
                    "fu": fu,
                    "answer_key": answer_key,
                }
            )
        idx += 1
    return requirements


def _validate_required_followups(survey: Survey, answers: dict) -> list[str]:
    """Validate required option follow-ups on final submission.

    A follow-up marked required must be answered whenever its option
    was selected — the follow-up is only shown, and only enforced, when
    the parent option is chosen. Returns human-readable error messages.
    """
    errors: list[str] = []
    for q in survey.questions.all():
        if q.type not in {
            SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE,
            SurveyQuestion.Types.MULTIPLE_CHOICE_MULTI,
            SurveyQuestion.Types.DROPDOWN,
            SurveyQuestion.Types.YESNO,
        }:
            continue
        requirements = _option_followup_requirements(q)
        if not any(req["fu"].get("required") for req in requirements):
            continue
        followup_answers = answers.get(f"{q.id}_followup") or {}
        if not isinstance(followup_answers, dict):
            continue
        selected = answers.get(str(q.id))
        if q.type == SurveyQuestion.Types.MULTIPLE_CHOICE_MULTI:
            selected_values = selected if isinstance(selected, list) else []
        else:
            selected_values = [selected] if selected else []
        for req in requirements:
            if not req["fu"].get("required"):
                continue
            if req["value"] not in selected_values:
                continue
            if followup_answers.get(req["answer_key"]):
                continue
            errors.append(
                f"'{q.text}': the follow-up for '{req['label']}' is required."
            )
    return errors


def _collect_question_followups(q: SurveyQuestion, post: QueryDict) -> dict[str, str]:
    """Collect follow-up text inputs for a question from POST data.

    Follow-up inputs are named ``q_{id}_followup_{suffix}`` where the suffix is
    the option index (per-option follow-ups), ``yes``/``no`` (yes/no questions),
    or ``any`` (question-level follow-up offered after all options). Returns a
    mapping of suffix to non-empty value; empty dict when nothing was entered.
    """
    prefix = f"q_{q.id}_followup_"
    followups: dict[str, str] = {}
    for key in post.keys():
        if not key.startswith(prefix):
            continue
        suffix = key[len(prefix) :]
        if not suffix:
            continue
        value = (post.get(key) or "").strip()
        if value:
            followups[suffix] = value
    return followups


def _validate_repeat_min_counts(
    survey: Survey, answers: dict, repeat_config: dict[int, dict]
) -> list[str]:
    """Return a list of validation error messages for repeat min_count.

    For each repeatable group with ``min_count > 0``, checks that at least
    that many non-empty instances were submitted across the group's questions.
    A group is considered to have N instances if at least one question in the
    group has N or more non-empty instance values.
    """
    if not repeat_config:
        return []
    errors: list[str] = []
    for group_id, info in repeat_config.items():
        min_count = info.get("min") or 0
        if min_count <= 0:
            continue
        # Find the maximum instance count across all questions in this group.
        max_instances = 0
        question_ids = list(
            survey.questions.filter(group_id=group_id)
            .exclude(
                type__in=[
                    SurveyQuestion.Types.TEMPLATE_PATIENT,
                    SurveyQuestion.Types.TEMPLATE_PROFESSIONAL,
                ]
            )
            .values_list("id", flat=True)
        )
        for qid in question_ids:
            stored = answers.get(str(qid))
            if isinstance(stored, list):
                max_instances = max(max_instances, len(stored))
        if max_instances < min_count:
            name = info.get("name") or "this section"
            errors.append(
                f"{name}: please add at least {min_count} "
                f"{'entry' if min_count == 1 else 'entries'} "
                f"(you provided {max_instances})."
            )
    return errors


def _resolved_group_order_ids(
    survey: Survey, selected_group_ids: list[int] | None = None
) -> list[int]:
    """Return group IDs in the same display order as the /groups page.

    Order rule:
    1) Explicit IDs from ``survey.style['group_order']`` (valid IDs only)
    2) Remaining groups sorted by name (case-insensitive), then id

    When ``selected_group_ids`` is provided (section_menu layout), the
    result is filtered to only those IDs. This is the single hook the
    section_menu layout adds to the runtime ordering pipeline (see
    docs/survey-layouts.md §Runtime). Mandatory sections are expected to
    be included in ``selected_group_ids`` by the caller (the picker
    handler unions them in before storing on SurveyProgress).
    """
    groups = list(survey.question_groups.only("id", "name").all())
    groups_map = {g.id: g for g in groups}

    style = survey.style or {}
    raw_order = style.get("group_order", [])
    explicit_ids: list[int] = []
    if isinstance(raw_order, list):
        for gid in raw_order:
            if str(gid).isdigit():
                gid_int = int(gid)
                if gid_int in groups_map and gid_int not in explicit_ids:
                    explicit_ids.append(gid_int)

    remaining = sorted(
        (g for g in groups if g.id not in explicit_ids),
        key=lambda g: ((g.name or "").lower(), g.id),
    )
    ordered = explicit_ids + [g.id for g in remaining]
    if selected_group_ids is None:
        return ordered
    selected_set = {int(gid) for gid in selected_group_ids if str(gid).isdigit()}
    return [gid for gid in ordered if gid in selected_set]


def _render_delphi_feedback_body(feedback) -> str:
    """Render a single ``DelphiRoundFeedback`` row as Markdown.

    Produces a human-readable summary of the quantitative stats (median,
    IQR, distribution) and, if generated, the LLM theme markdown. The
    output is Markdown (rendered to sanitised HTML by the caller via
    ``render_content_block_markdown``).
    """
    stats = feedback.stats_json if isinstance(feedback.stats_json, dict) else {}
    parts: list[str] = []

    q_type = stats.get("question_type", "")
    count = stats.get("count", 0)

    if count == 0:
        parts.append(
            "*No responses were submitted for this question in the previous round.*"
        )
    elif q_type in ("likert", "number"):
        median = stats.get("median", "—")
        q1 = stats.get("q1", "—")
        q3 = stats.get("q3", "—")
        parts.append(
            f"**Median:** {median}  \n**IQR:** {q1}–{q3}  \n**Responses:** {count}"
        )
        dist = stats.get("distribution", {})
        if dist:
            parts.append("\n**Distribution:**")
            for value, cnt in sorted(dist.items()):
                parts.append(f"- {value}: {cnt}")
    elif q_type == "yesno":
        yes = stats.get("yes_count", 0)
        no = stats.get("no_count", 0)
        dk = stats.get("dont_know_count", 0)
        pct = stats.get("yes_pct", 0)
        parts.append(
            f"**Yes:** {yes} ({pct}%)  \n**No:** {no}  \n**Don't know:** {dk}  \n**Responses:** {count}"
        )
    elif q_type in ("mc_single", "mc_multi", "dropdown"):
        dist = stats.get("distribution", {})
        parts.append(f"**Responses:** {count}\n\n**Distribution:**")
        for label, cnt in dist.items():
            parts.append(f"- {label}: {cnt}")
    elif q_type == "text":
        # Qualitative: if LLM themes were generated, show them. Otherwise
        # prompt the participant to download the comments manually.
        if feedback.llm_generated and feedback.theme_markdown:
            parts.append(feedback.theme_markdown)
        else:
            parts.append(
                "*Free-text responses were collected. Download the comments "
                "from the survey dashboard to review them manually.*"
            )
    else:
        parts.append(f"**Responses:** {count}")

    return "\n".join(parts)


def _render_delphi_feedback_summary(feedback_rows: list) -> str:
    """Render all ``DelphiRoundFeedback`` rows for a round as a combined Markdown summary.

    Each question's feedback is rendered as a section with its question
    text as the heading. Used by the content block aggregate feedback
    substitution so a single content block shows the full inter-round
    feedback summary.
    """
    if not feedback_rows:
        return "*No inter-round feedback has been generated yet.*"
    parts: list[str] = []
    for fb in feedback_rows:
        q_text = fb.question.text if fb.question else "Unknown question"
        parts.append(f"### {q_text}\n")
        parts.append(_render_delphi_feedback_body(fb))
        parts.append("")
    return "\n".join(parts)


# {{<dimension>}} placeholder in content block heading / subtitle / body_md
# and, since issue #352, in link labels and consent statements — substituted
# with the participant's resolved respondent-category values at render time.
# An optional ``|default:<text>`` segment supplies fallback text for the
# known-but-unresolved case (issue #351). See docs/
# content-block-category-substitution-implementation-plan.md
# §Substitution contract.
_CATEGORY_PLACEHOLDER_RE = re.compile(r"\{\{([A-Za-z0-9_]+)(?:\|default:([^}]*))?\}\}")


def _substitute_category_placeholders(
    text: str | None,
    category_values: dict[str, str] | None,
    known_dims: set[str],
    *,
    escape_values: bool = False,
    dim_defaults: dict[str, str] | None = None,
) -> str:
    """Substitute ``{{<dimension>}}`` placeholders in content block text.

    Rules (docs/content-block-category-substitution-implementation-plan.md
    §Substitution contract):

    - ``category_values=None`` → no substitution (the builder detail path
      shows the raw placeholder exactly as typed).
    - Unknown dimension (not defined on the survey) → left literal, so a
      typo like ``{{subjekt}}`` renders visibly and the author catches it
      in preview — including when the placeholder carries a ``|default:``
      segment (the default must not mask the typo).
    - Known but unresolved dimension → the dimension's ``default_value``
      (RespondentCategory.default_value — e.g. the appraisal subject's
      name for anonymous patients), then the placeholder's optional
      ``{{dim|default:<text>}}`` fallback (issue #351), else an empty
      string (same semantics as the visibility rules: unresolved = not
      shown). A resolved value always wins over both defaults.
    - ``escape_values=True`` inserts ``escape(value)`` — for substitution
      into already-rendered, sanitised HTML (the ``body_md`` path). The
      plain-text fields (heading / subtitle / link labels / consent
      statements) substitute the raw value and rely on template
      auto-escaping. The ``|default:`` text is authored
      source text, not participant data: it substitutes as typed on the
      plain-text fields (auto-escaped by the template) and as-rendered
      on the ``body_md`` path — markdown has already escaped and
      sanitised it with the surrounding body, so it is never re-escaped
      (that would double-encode entities like ``&`` → ``&amp;amp;``).
      ``dim_defaults`` is author-configured on the Organise page and is
      substituted like the ``|default:`` text (as typed / as-rendered).
    """
    if not text or category_values is None:
        return text or ""

    def _repl(match: re.Match[str]) -> str:
        dim = match.group(1)
        if dim not in known_dims:
            return match.group(0)
        value = str(category_values.get(dim, ""))
        if value:
            return escape(value) if escape_values else value
        # Known but unresolved: the dimension's configured default_value,
        # then the placeholder's optional ``|default:`` text (issue #351),
        # else render empty (unresolved = not shown).
        default = (dim_defaults or {}).get(dim) or match.group(2) or ""
        return default

    return _CATEGORY_PLACEHOLDER_RE.sub(_repl, text)


def _substituted_content_block_links(
    links: Any,
    category_values: dict[str, str] | None,
    known_dims: set[str],
    dim_defaults: dict[str, str] | None = None,
) -> list[Any]:
    """Return ``links`` with ``{{<dimension>}}`` labels substituted (issue #352).

    The annotated list carries new dicts — the stored ``options`` payload is
    never mutated, so a later ``question.save()`` on an annotated instance
    can never persist a participant's resolved category value into the
    survey definition. Non-dict entries pass through untouched; labels
    substitute the raw value (``detail.html`` / ``question_preview.html``
    auto-escape ``link.label``).
    """
    if not isinstance(links, list):
        return []
    substituted: list[Any] = []
    for link in links:
        if not isinstance(link, dict):
            substituted.append(link)
            continue
        substituted.append(
            {
                **link,
                "label": _substitute_category_placeholders(
                    str(link.get("label") or ""),
                    category_values,
                    known_dims,
                    dim_defaults=dim_defaults,
                ),
            }
        )
    return substituted


def _annotate_question_render_sequence(
    survey: Survey,
    questions: list[SurveyQuestion],
    category_values: dict[str, str] | None = None,
) -> list[SurveyQuestion]:
    """Attach rendering helper attrs consumed by ``surveys/detail.html``.

    For Delphi surveys, content blocks marked as aggregate feedback
    (``options.is_delphi_feedback = True``) have their ``body_md`` and
    ``heading`` substituted from the ``DelphiRoundFeedback`` cache for
    the previous round at view time. See docs/survey-layouts-technical.md
    §Delphi §Inter-round feedback rendering.

    When ``category_values`` is a dict, ``{{<dimension>}}`` placeholders in
    content block heading / subtitle / body_md — and, since issue #352, in
    each ``options.links[].label`` and the ``options.consent.statement`` —
    are substituted with the participant's resolved category values (live
    + preview paths); ``None`` means no substitution (the builder detail
    path shows the raw placeholder). Link labels and consent statements
    substitute the raw value: the templates auto-escape them, so no
    ``escape_values`` (that flag exists only for the sanitised-HTML
    ``body_md`` path). See docs/content-block-category-substitution-
    implementation-plan.md §Substitution contract.

    Grid rows render inline under their parent grid stem, so they are
    filtered out of the participant-facing sequence here and attached to
    their stem as ``grid_rows`` instead (the builder path does the same
    in ``_prepare_question_rendering``). ``num_scale_values`` /
    ``grid_scale_values`` are attached for Likert / grid questions so the
    radio renderers have their value lists — ``_prepare_question_rendering``
    sets ``num_scale_values`` for the builder, but the take path re-queries
    its own instances, so without this a published ``render: radio`` Likert
    rendered no inputs at all.
    """
    # Grid rows: attach to stems, filter out of the render sequence.
    grid_parent_ids = [q.id for q in questions if q.type == SurveyQuestion.Types.GRID]
    rows_by_parent: dict[int, list[SurveyQuestion]] = {}
    if grid_parent_ids:
        for row in SurveyQuestion.objects.filter(
            parent_id__in=grid_parent_ids
        ).order_by("order", "id"):
            rows_by_parent.setdefault(row.parent_id, []).append(row)
    for q in questions:
        setattr(
            q,
            "grid_rows",
            rows_by_parent.get(q.id, []) if q.type == SurveyQuestion.Types.GRID else [],
        )
    questions = [q for q in questions if q.parent_id is None]

    questions_with_show_conditions = set(
        SurveyQuestionCondition.objects.filter(
            target_question__survey=survey,
            action=SurveyQuestionCondition.Action.SHOW,
        ).values_list("target_question_id", flat=True)
    )

    # Delphi: prefetch the previous round's feedback cache so content blocks
    # marked as aggregate feedback can substitute their body_md/heading.
    delphi_feedback_rows: list[DelphiRoundFeedback] = []
    if survey.layout == Survey.Layout.DELPHI:
        from .delphi import _previous_round_for_survey

        prev_round = _previous_round_for_survey(survey)
        if prev_round is not None:
            delphi_feedback_rows = list(
                DelphiRoundFeedback.objects.filter(round=prev_round)
                .select_related("question")
                .order_by("question__order", "question__id")
            )

    # Respondent categories: known dimension names for {{dim}} placeholder
    # substitution in content blocks (lazily populated on the first content
    # block — see docs/content-block-category-substitution-implementation-
    # plan.md §Substitution contract). category_dim_defaults carries each
    # dimension's configured fallback value (lazy, same pattern).
    known_category_dims: set[str] | None = None
    category_dim_defaults: dict[str, str] | None = None

    for i, q in enumerate(questions, start=1):
        setattr(q, "idx", i)
        prev_gid = questions[i - 2].group_id if i - 2 >= 0 else None
        next_gid = questions[i].group_id if i < len(questions) else None
        curr_gid = q.group_id
        setattr(q, "group_start", bool(curr_gid and curr_gid != prev_gid))
        setattr(q, "group_end", bool(curr_gid and curr_gid != next_gid))
        setattr(q, "has_show_condition", q.id in questions_with_show_conditions)
        # Likert number scales: value list for the radio renderer. Grid rows
        # are filtered out above and render inside their stem's table, so
        # they need no per-row value list here — the stem carries
        # ``grid_scale_values`` for all of its rows.
        if q.type == SurveyQuestion.Types.LIKERT and isinstance(q.options, list):
            first = q.options[0] if q.options else None
            if isinstance(first, dict) and first.get("type") == "number-scale":
                try:
                    minv = int(first.get("min", 1))
                    maxv = int(first.get("max", 5))
                except (TypeError, ValueError):
                    minv, maxv = 1, 5
                if maxv < minv:
                    minv, maxv = maxv, minv
                setattr(q, "num_scale_values", list(range(minv, maxv + 1)))
            else:
                setattr(q, "num_scale_values", None)
        else:
            setattr(q, "num_scale_values", None)
        # Grid stems: value list for the shared column scale.
        if q.type == SurveyQuestion.Types.GRID and isinstance(q.options, dict):
            scale = q.options.get("scale")
            if isinstance(scale, dict) and scale.get("type") == "number-scale":
                try:
                    minv = int(scale.get("min", 1))
                    maxv = int(scale.get("max", 5))
                except (TypeError, ValueError):
                    minv, maxv = 1, 5
                if maxv < minv:
                    minv, maxv = maxv, minv
                setattr(q, "grid_scale_values", list(range(minv, maxv + 1)))
            else:
                setattr(q, "grid_scale_values", [])
        else:
            setattr(q, "grid_scale_values", [])
        # Content block: pre-render the Markdown body to sanitised HTML and
        # extract heading/subtitle/links/consent so the template emits them
        # without |safe on raw content.
        if q.type == SurveyQuestion.Types.CONTENT_BLOCK:
            from checktick_app.core.markdown_safety import (
                render_content_block_markdown,
            )

            opts = q.options if isinstance(q.options, dict) else {}
            # Known category dimensions for {{dim}} substitution (fetched
            # once; None category_values is the builder path, which never
            # substitutes). dim_defaults carries each dimension's
            # configured fallback (e.g. the appraisal subject's name for
            # anonymous patients).
            if known_category_dims is None:
                known_category_dims = (
                    set(survey.respondent_categories.values_list("name", flat=True))
                    if category_values is not None
                    else set()
                )
            if category_dim_defaults is None:
                category_dim_defaults = {
                    c.name: c.default_value
                    for c in survey.respondent_categories.filter(
                        ~models.Q(default_value="")
                    )
                    if c.default_value
                }
            # Delphi aggregate feedback substitution: if this content block is
            # marked as aggregate feedback (``is_delphi_feedback = True``),
            # substitute the body_md with a combined summary of all feedback
            # rows from the previous round. The author marks a content block
            # as feedback via the builder's content block configure panel.
            if (
                survey.layout == Survey.Layout.DELPHI
                and opts.get("is_delphi_feedback")
                and delphi_feedback_rows
            ):
                feedback_body = _render_delphi_feedback_summary(delphi_feedback_rows)
                setattr(
                    q,
                    "content_block_html",
                    render_content_block_markdown(feedback_body),
                )
                # Substitution applies to author-written text only — the
                # generated feedback body above is system-produced and
                # already context-specific (issue #349 edge case 1).
                setattr(
                    q,
                    "content_block_heading",
                    _substitute_category_placeholders(
                        opts.get("heading", "Inter-round feedback"),
                        category_values,
                        known_category_dims,
                        dim_defaults=category_dim_defaults,
                    ),
                )
                setattr(
                    q,
                    "content_block_subtitle",
                    _substitute_category_placeholders(
                        opts.get("subtitle", ""),
                        category_values,
                        known_category_dims,
                        dim_defaults=category_dim_defaults,
                    ),
                )
                setattr(
                    q,
                    "content_block_links",
                    _substituted_content_block_links(
                        opts.get("links", []),
                        category_values,
                        known_category_dims,
                        dim_defaults=category_dim_defaults,
                    ),
                )
                setattr(q, "content_block_image", None)
                setattr(q, "content_block_consent", None)
                continue
            body_html = render_content_block_markdown(opts.get("body_md", ""))
            if category_values is not None:
                # Substitute into the sanitised HTML with an entity-escaped
                # value — never through |safe paths unescaped (issue #349
                # privacy notes). Safe by construction: the Markdown body is
                # already sanitised and the inserted text is escaped.
                body_html = mark_safe(  # nosemgrep
                    _substitute_category_placeholders(
                        str(body_html),
                        category_values,
                        known_category_dims,
                        escape_values=True,
                        dim_defaults=category_dim_defaults,
                    )
                )
            setattr(q, "content_block_html", body_html)
            setattr(
                q,
                "content_block_heading",
                _substitute_category_placeholders(
                    opts.get("heading", ""),
                    category_values,
                    known_category_dims,
                    dim_defaults=category_dim_defaults,
                ),
            )
            setattr(
                q,
                "content_block_subtitle",
                _substitute_category_placeholders(
                    opts.get("subtitle", ""),
                    category_values,
                    known_category_dims,
                    dim_defaults=category_dim_defaults,
                ),
            )
            setattr(
                q,
                "content_block_links",
                _substituted_content_block_links(
                    opts.get("links", []),
                    category_values,
                    known_category_dims,
                    dim_defaults=category_dim_defaults,
                ),
            )
            # Resolve the image if one is set.
            image_id = opts.get("image_id")
            if image_id:
                from checktick_app.surveys.models import QuestionImage

                img = QuestionImage.objects.filter(
                    id=image_id, question_id=q.id
                ).first()
                setattr(q, "content_block_image", img)
            else:
                setattr(q, "content_block_image", None)
            # Resolve the consent linked question.
            consent = opts.get("consent")
            if isinstance(consent, dict) and consent.get("question_id"):
                consent_q = SurveyQuestion.objects.filter(
                    id=consent["question_id"], survey_id=q.survey_id
                ).first()
                setattr(
                    q,
                    "content_block_consent",
                    {
                        "question": consent_q,
                        # Substituted raw (issue #352) — the take/preview
                        # templates auto-escape the statement.
                        "statement": _substitute_category_placeholders(
                            consent.get("statement", ""),
                            category_values,
                            known_category_dims,
                            dim_defaults=category_dim_defaults,
                        ),
                        "required": consent.get("required", False),
                    },
                )
            else:
                setattr(q, "content_block_consent", None)
        else:
            setattr(q, "content_block_html", None)
            setattr(q, "content_block_heading", None)
            setattr(q, "content_block_subtitle", None)
            setattr(q, "content_block_links", None)
            setattr(q, "content_block_image", None)
            setattr(q, "content_block_consent", None)

    return questions


def _order_questions_by_group(
    survey: Survey,
    questions: list[SurveyQuestion],
    selected_group_ids: list[int] | None = None,
) -> list[SurveyQuestion]:
    """Order questions by group position, then by question.order within each group.

    When ``selected_group_ids`` is provided (section_menu layout), groups
    not in the selection are dropped — see ``_resolved_group_order_ids``.
    """
    group_order = _resolved_group_order_ids(survey, selected_group_ids)

    # Filter out linked consent yesno questions — they are rendered inline by
    # their parent content block, not as standalone questions.
    questions = [q for q in questions if not _is_linked_consent_question(q)]

    # Separate questions by group
    grouped_questions: dict[int | None, list[SurveyQuestion]] = {}
    ungrouped_questions: list[SurveyQuestion] = []

    for q in questions:
        if q.group_id:
            grouped_questions.setdefault(q.group_id, []).append(q)
        else:
            ungrouped_questions.append(q)

    # Sort questions within each group by their order field
    for group_id in grouped_questions:
        grouped_questions[group_id].sort(key=lambda q: (q.order, q.id))

    ordered: list[SurveyQuestion] = []

    # Add groups in resolved order
    for gid in group_order:
        if gid in grouped_questions:
            ordered.extend(grouped_questions[gid])
            del grouped_questions[gid]

    # Any remaining (e.g. orphaned group refs) sorted by group name then id.
    # When filtering by selected_group_ids, these are intentionally excluded
    # (non-selected sections) — drop them rather than appending.
    if selected_group_ids is None:
        remaining_group_ids = sorted(
            grouped_questions.keys(),
            key=lambda gid: (
                (
                    (grouped_questions[gid][0].group.name or "").lower()
                    if grouped_questions[gid] and grouped_questions[gid][0].group
                    else ""
                ),
                gid,
            ),
        )
        for gid in remaining_group_ids:
            ordered.extend(grouped_questions[gid])

    # Add ungrouped questions at the end, sorted by order.
    # When filtering by selected_group_ids, ungrouped questions (no section)
    # are kept — they don't belong to any selectable section.
    ungrouped_questions.sort(key=lambda q: (q.order, q.id))
    ordered.extend(ungrouped_questions)

    return ordered


def _inject_dataset_options(questions: list) -> None:
    """Resolve dataset options into each question's ``options`` field for rendering.

    When a dropdown question is linked to a :class:`DataSet` via the ``dataset``
    ForeignKey, ``SurveyQuestion.options`` is stored as ``[]`` — the canonical
    options come from the dataset.  This helper materialises those options onto
    each question's ``options`` attribute so that the detail template can render
    them with the standard ``as_list``/``option_value``/``option_label`` filters.

    - Non-SNOMED datasets: ``DataSet.options`` is a ``{code: name}`` dict.
    - SNOMED datasets: options are fetched live from ``snomed.db`` via
      :func:`snomed_resolver.get_options`.  The stored response value is the
      SCTID (stable identifier); the preferred term is the display label.

    Requires questions to have been loaded with ``select_related("dataset")``.

    When snomed.db is unavailable, ``q.snomed_unavailable`` is set to ``True``
    so the template can render an informative placeholder instead of an empty
    ``<select>``.
    """
    from .snomed_resolver import (
        SnomedUnavailableError,
        get_options as snomed_get_options,
        options_as_value_label,
    )

    snomed_cache: dict[int, list[dict[str, str]]] = {}

    for q in questions:
        try:
            dataset = getattr(q, "dataset", None)
            if dataset is None:
                continue
            if dataset.category == "snomed":
                try:
                    dataset_id = int(getattr(dataset, "id", 0) or 0)
                    resolved = snomed_cache.get(dataset_id)
                    if resolved is None:
                        raw = snomed_get_options(dataset)
                        resolved = options_as_value_label(raw)
                        snomed_cache[dataset_id] = resolved
                    q.options = resolved
                except SnomedUnavailableError:
                    q.options = []
                    setattr(q, "snomed_unavailable", True)
                    continue
                setattr(q, "snomed_unavailable", False)
            elif isinstance(dataset.options, dict) and dataset.options:
                q.options = [
                    {"value": k, "label": v} for k, v in dataset.options.items()
                ]
            elif isinstance(dataset.options, list) and dataset.options:
                q.options = dataset.options
        except Exception:
            pass


def _is_linked_consent_question(q: SurveyQuestion) -> bool:
    """Return True if ``q`` is a yesno question linked to a content block.

    These questions are created by the content block configure panel to store
    consent answers. They are hidden from the builder question list — managed
    via the content block's configure panel. Identified by the
    ``_content_block_parent`` marker in their options list.
    """
    if q.type != SurveyQuestion.Types.YESNO:
        return False
    opts = q.options
    if not isinstance(opts, list):
        return False
    return any(isinstance(o, dict) and "_content_block_parent" in o for o in opts)


def _is_grid_row(q: SurveyQuestion) -> bool:
    """Return True if ``q`` is a row of a grid question.

    Grid rows are real questions with real answers, but they render inline
    under their parent grid — never as standalone cards in the builder list
    or the branching target picker.
    """
    return q.parent_id is not None


def _grid_scale(options: Any) -> dict[str, Any]:
    """Return the shared column scale config stored on a grid parent.

    Grid parents keep the shared scale in ``options["scale"]`` so the edit
    form can prefill it. Rows carry their own copy in their ``options`` so
    every flat consumer (rendering, analytics, exports) works unchanged.
    """
    if isinstance(options, dict):
        scale = options.get("scale")
        if isinstance(scale, dict):
            return scale
    return {}


def _attach_move_notices(survey: Survey, questions: list[SurveyQuestion]) -> None:
    """Attach per-question ``move_info`` used by the builder Move button.

    The dict summarises the branching side-effects of moving the question to
    another section, so the Move modal can signpost them before the user
    confirms:

    - ``outgoing_conditions`` — rules attached to this question; they travel
      with it (FK on the question).
    - ``incoming_jumps`` — jump_to rules from other questions targeting this
      question; they keep pointing at it, so the jump will land in its new
      section.
    - ``is_section_anchor`` — the question is currently the first question of
      its section AND there are jump_to rules targeting the section itself
      (``target_group``). Those resolve to the first question at config-build
      time, so moving the anchor out re-points them at whatever becomes first.
    """
    top_level = [q for q in questions if q.id is not None]
    if not top_level:
        return
    ids = [q.id for q in top_level]
    group_ids = list({q.group_id for q in top_level if q.group_id})
    try:
        incoming: dict[int, int] = {}
        if ids:
            for row in (
                SurveyQuestionCondition.objects.filter(
                    target_question_id__in=ids,
                    action=SurveyQuestionCondition.Action.JUMP_TO,
                )
                .values("target_question_id")
                .annotate(n=models.Count("id"))
            ):
                incoming[row["target_question_id"]] = row["n"]
        section_jump_groups: set[int] = set()
        if group_ids:
            section_jump_groups = set(
                SurveyQuestionCondition.objects.filter(
                    target_group_id__in=group_ids,
                    action=SurveyQuestionCondition.Action.JUMP_TO,
                ).values_list("target_group_id", flat=True)
            )
        anchors: set[int] = set()
        if section_jump_groups:
            for gid in section_jump_groups:
                first_q = _resolve_section_target_question(
                    survey,
                    QuestionGroup.objects.get(id=gid, surveys=survey),
                )
                if first_q is not None:
                    anchors.add(first_q.id)
    except Exception as exc:  # pragma: no cover - defensive guard
        logger.exception("Failed to compute move notices: %s", exc)
        incoming, anchors = {}, set()
    for q in top_level:
        setattr(
            q,
            "move_info",
            {
                "outgoing_conditions": len(q.conditions.all()),
                "incoming_jumps": incoming.get(q.id, 0),
                "is_section_anchor": q.id in anchors,
            },
        )


def _prepare_question_rendering(
    survey: Survey, questions: Iterable[SurveyQuestion] | None = None
) -> list[SurveyQuestion]:
    """Attach view helper attributes used by the builder templates.

    Currently sets ``num_scale_values`` for likert questions, along with
    ``builder_payload`` and ``builder_payload_json`` that power the client-side
    editor. Returns the processed sequence so callers can reuse the prepared
    objects.
    """

    questions_iter: list[SurveyQuestion] = []
    try:
        if questions is None:
            base_qs = survey.questions.select_related("group").all()
            questions_iter = list(_prefetch_conditions(base_qs))
        elif isinstance(questions, QuerySet):
            base_qs = questions.select_related("group")
            questions_iter = list(_prefetch_conditions(base_qs))
        else:
            questions_iter = [q for q in questions if isinstance(q, SurveyQuestion)]
            ids = [q.id for q in questions_iter if q.id is not None]
            if ids:
                hydrated_qs = survey.questions.select_related("group").filter(
                    id__in=ids
                )
                hydrated_qs = _prefetch_conditions(hydrated_qs)
                hydrated = {q.id: q for q in hydrated_qs}
                questions_iter = [hydrated.get(q.id, q) for q in questions_iter]
    except Exception as exc:  # pragma: no cover - defensive guard
        logger.exception("Falling back to raw question list: %s", exc)
        if questions is None:
            questions_iter = list(survey.questions.select_related("group"))
        elif isinstance(questions, QuerySet):
            questions_iter = list(questions)
        else:
            questions_iter = [q for q in questions if isinstance(q, SurveyQuestion)]

    # Filter out linked consent yesno questions (created by content blocks).
    # They are hidden from the builder list — managed via the content block's
    # configure panel. Identified by the ``_content_block_parent`` marker in
    # their options list.
    questions_iter = [q for q in questions_iter if not _is_linked_consent_question(q)]

    # Grid rows render inline under their parent grid card — filter them out
    # of the top-level builder list and attach them to their parents instead
    # (as ``grid_rows``), same hiding contract as linked consent questions.
    grid_parents = [q for q in questions_iter if q.type == SurveyQuestion.Types.GRID]
    if grid_parents:
        parent_ids = [q.id for q in grid_parents if q.id is not None]
        rows_by_parent: dict[int, list[SurveyQuestion]] = {}
        if parent_ids:
            for row in (
                SurveyQuestion.objects.filter(parent_id__in=parent_ids)
                .select_related("group")
                .order_by("order", "id")
            ):
                rows_by_parent.setdefault(row.parent_id, []).append(row)
        for parent in grid_parents:
            rows = rows_by_parent.get(parent.id, [])
            setattr(parent, "grid_rows", rows)
            # The builder card shows the grid as required when any row is —
            # the stem itself is stored required=False (clean() enforces).
            setattr(parent, "grid_rows_required", any(bool(r.required) for r in rows))
    for q in questions_iter:
        if not hasattr(q, "grid_rows"):
            setattr(q, "grid_rows", [])
    questions_iter = [q for q in questions_iter if not _is_grid_row(q)]

    _attach_move_notices(survey, questions_iter)

    all_questions_meta: list[dict[str, Any]] = []
    try:
        for item in (
            survey.questions.select_related("group")
            .only("id", "text", "order", "group__name", "hidden_by_default")
            # Grid rows render inline under their parent — never offered as
            # branching targets (jumping into a table cell is incoherent).
            .filter(parent__isnull=True)
            .all()
        ):
            text = (item.text or "Untitled question").strip() or "Untitled question"
            order_display = item.order + 1 if item.order is not None else None
            prefix = f"Q{order_display}" if order_display else f"ID {item.id}"
            group_name = item.group.name if getattr(item, "group", None) else ""
            label = f"{prefix} • {text}"
            if group_name:
                label = f"{label} ({group_name})"
            all_questions_meta.append(
                {
                    "id": item.id,
                    "order": item.order,
                    "label": label,
                    "group_id": item.group_id,
                    "group_name": group_name,
                    "hidden_by_default": bool(item.hidden_by_default),
                }
            )
    except Exception:
        all_questions_meta = []

    all_groups_meta: list[dict[str, Any]] = []
    try:
        for grp in survey.question_groups.only("id", "name").all():
            all_groups_meta.append(
                {"id": grp.id, "label": grp.name or f"Group {grp.id}"}
            )
    except Exception:
        all_groups_meta = []

    operators_meta = [
        {
            "value": value,
            "label": label,
            "requires_value": value in CONDITION_OPERATORS_REQUIRING_VALUE,
        }
        for value, label in SurveyQuestionCondition.Operator.choices
    ]
    actions_meta = [
        {
            "value": value,
            "label": label,
        }
        for value, label in SurveyQuestionCondition.Action.choices
    ]
    condition_meta = {
        "operators": operators_meta,
        "actions": actions_meta,
    }

    # Content blocks: batch-resolve the referenced images (options.image_id)
    # in one query so the builder row can show a thumbnail. Mirrors the
    # take-side annotation in _annotate_question_render_sequence
    # (q.content_block_image).
    content_block_image_ids: set[Any] = set()
    for q in questions_iter:
        if q.type == SurveyQuestion.Types.CONTENT_BLOCK and isinstance(q.options, dict):
            image_id = q.options.get("image_id")
            if image_id:
                content_block_image_ids.add(image_id)
    content_block_images: dict[int, Any] = {}
    if content_block_image_ids:
        from .models import QuestionImage

        for img in QuestionImage.objects.filter(id__in=content_block_image_ids):
            content_block_images[img.id] = img

    for q in questions_iter:
        try:
            if q.type == SurveyQuestion.Types.TEMPLATE_PATIENT:
                q.options = _normalize_patient_template_options(q.options)
            elif q.type == SurveyQuestion.Types.TEMPLATE_PROFESSIONAL:
                q.options = _normalize_professional_template_options(q.options)
            if q.type == SurveyQuestion.Types.CONTENT_BLOCK:
                image_id = (
                    q.options.get("image_id") if isinstance(q.options, dict) else None
                )
                img = content_block_images.get(image_id) if image_id else None
                # Guard against a stale image_id pointing at another
                # question's image — same constraint as the take-side filter
                # (id=image_id, question_id=q.id).
                setattr(
                    q,
                    "content_block_image",
                    img if img is not None and img.question_id == q.id else None,
                )
            if (
                q.type == "likert"
                and isinstance(q.options, list)
                and q.options
                and isinstance(q.options[0], dict)
                and q.options[0].get("type") == "number-scale"
            ):
                meta = q.options[0]
                minv = int(meta.get("min", 1))
                maxv = int(meta.get("max", 5))
                if maxv < minv:
                    minv, maxv = maxv, minv
                setattr(q, "num_scale_values", list(range(minv, maxv + 1)))
            else:
                setattr(q, "num_scale_values", None)
            payload = _serialize_question_for_builder(
                q,
                all_questions=all_questions_meta,
                all_groups=all_groups_meta,
                condition_meta=condition_meta,
            )
            setattr(q, "builder_payload", payload)
            try:
                # Encode <, > and & as JSON Unicode escapes so the blob is
                # safe to embed in an HTML element with |safe.  This prevents
                # both closing-tag break-out (</script>) AND opening-tag
                # injection (<script>) when the browser parses the hidden div.
                payload_json = (
                    json.dumps(payload, separators=(",", ":"))
                    .replace("&", "\\u0026")
                    .replace("<", "\\u003c")
                    .replace(">", "\\u003e")
                )
            except TypeError:
                payload_json = "null"
            setattr(q, "builder_payload_json", payload_json)
        except Exception:
            setattr(q, "num_scale_values", None)
            setattr(q, "builder_payload", {})
            setattr(q, "builder_payload_json", "null")
    return questions_iter


def _parse_builder_question_form(data: QueryDict) -> dict[str, Any]:
    # Note: no group_id here — a question's section is implied by the route
    # (group variants filter by gid). Moving between sections uses the
    # dedicated builder_question_move / builder_group_question_move routes.
    from django.utils.html import strip_tags as _strip_tags

    text = _strip_tags((data.get("text") or "").strip())
    qtype = (data.get("type") or SurveyQuestion.Types.TEXT).strip()
    if not qtype:
        qtype = SurveyQuestion.Types.TEXT
    required = (data.get("required") or "").lower() in {"on", "true", "1", "yes"}
    hidden_by_default = (data.get("hidden_by_default") or "").lower() in {
        "on",
        "true",
        "1",
        "yes",
    }

    options: Any = []
    # Grid rows to create — populated by the GRID branch below.
    grid_new_rows: list[str] = []
    if qtype in {
        SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE,
        SurveyQuestion.Types.MULTIPLE_CHOICE_MULTI,
        SurveyQuestion.Types.DROPDOWN,
        SurveyQuestion.Types.ORDERABLE,
        SurveyQuestion.Types.IMAGE_CHOICE,
    }:
        raw = data.get("options", "")
        option_lines = [line.strip() for line in raw.splitlines() if line.strip()]

        # Parse follow-up text configuration for each option
        # Format: option_N_followup=on, option_N_followup_label="custom label"
        # N is the index among *renderable* options: for mc_single, lines in
        # [square brackets] are group headings (census-style grouped choice),
        # stored as marker entries that never consume a follow-up index.
        options = []
        renderable_idx = 0
        for _, opt_text in enumerate(option_lines):
            opt_text = _strip_tags(opt_text)
            if (
                qtype == SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE
                and opt_text.startswith("[")
                and opt_text.endswith("]")
                and len(opt_text) > 2
            ):
                options.append(
                    {"type": "option_group", "label": opt_text[1:-1].strip()}
                )
                continue
            opt_dict: dict[str, Any] = {"label": opt_text, "value": opt_text}

            # Check if this option should have a follow-up text input
            followup_key = f"option_{renderable_idx}_followup"
            followup_label_key = f"option_{renderable_idx}_followup_label"
            followup_type_key = f"option_{renderable_idx}_followup_type"
            followup_required_key = f"option_{renderable_idx}_followup_required"
            renderable_idx += 1

            if data.get(followup_key) in {"on", "true", "1", "yes"}:
                followup_label = (data.get(followup_label_key) or "").strip()
                if not followup_label:
                    followup_label = f"Please elaborate on '{opt_text}'"
                # Typed follow-ups (GMC 360): the follow-up can be a
                # free-text box (default) or a Yes/No question shown
                # when this option is selected, and can be required
                # when shown.
                fu_type = (data.get(followup_type_key) or "text").strip()
                if fu_type not in {"text", "yesno"}:
                    fu_type = "text"
                fu_required = data.get(followup_required_key) in {
                    "on",
                    "true",
                    "1",
                    "yes",
                }
                opt_dict["followup_text"] = {
                    "enabled": True,
                    "label": followup_label,
                    "type": fu_type,
                    "required": fu_required,
                }

            options.append(opt_dict)

        # Grouped single-choice display mode: ``cascading`` = dependent
        # dropdowns, ``cascading_radios`` = reveal the selected group's
        # sub-options as radios. Stored as a config marker; absence means
        # the expanded default. Only meaningful when the options include
        # [group] headings.
        grouped_render_mode = (data.get("grouped_render") or "").strip()
        if (
            qtype == SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE
            and grouped_render_mode in {"cascading", "cascading_radios"}
        ):
            options.append({"type": "option_group_render", "mode": grouped_render_mode})

        # Question-level follow-up: a single text box offered after all options.
        # Intended for dataset-backed option lists where per-option follow-ups
        # don't scale; stored as a marker entry in the options list.
        if qtype in {
            SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE,
            SurveyQuestion.Types.MULTIPLE_CHOICE_MULTI,
            SurveyQuestion.Types.DROPDOWN,
        } and data.get("question_followup") in {"on", "true", "1", "yes"}:
            qfu_label = (data.get("question_followup_label") or "").strip()
            if not qfu_label:
                qfu_label = "Please specify"
            options.append(
                {
                    "type": "question_followup",
                    "enabled": True,
                    "label": qfu_label,
                }
            )

        # Prefilled dataset handling is now done via dataset_key return value
        # Options remain as list for compatibility
    elif qtype == SurveyQuestion.Types.YESNO:
        # For Yes/No questions, allow custom display labels (e.g. "Agree",
        # "No, thank you"). The stored value stays "yes"/"no" so branching,
        # exports, and summaries are unaffected.
        options = [
            {
                "label": (data.get("yesno_yes_label") or "").strip() or "Yes",
                "value": "yes",
            },
            {
                "label": (data.get("yesno_no_label") or "").strip() or "No",
                "value": "no",
            },
        ]

        # Optional third answer ("Don't know") with its own display label.
        # The stored value is "dont_know" so branching/exports stay value-based.
        if data.get("yesno_include_dontknow") in {"on", "true", "1", "yes"}:
            options.append(
                {
                    "label": (data.get("yesno_dontknow_label") or "").strip()
                    or "Don't know",
                    "value": "dont_know",
                }
            )

        for idx, opt in enumerate(options):
            followup_key = f"yesno_{opt['value']}_followup"
            followup_label_key = f"yesno_{opt['value']}_followup_label"

            if data.get(followup_key) in {"on", "true", "1", "yes"}:
                followup_label = (data.get(followup_label_key) or "").strip()
                if not followup_label:
                    followup_label = "Please elaborate"
                opt["followup_text"] = {"enabled": True, "label": followup_label}
    elif qtype == SurveyQuestion.Types.LIKERT:
        likert_mode = (data.get("likert_mode") or "categories").strip()
        likert_render = (data.get("likert_render") or "slider").strip().lower()
        if likert_render not in {"slider", "radio"}:
            likert_render = "slider"
        if likert_mode == "number":
            try:
                min_v = int(data.get("likert_min", "1"))
            except (TypeError, ValueError):
                min_v = 1
            try:
                max_v = int(data.get("likert_max", "5"))
            except (TypeError, ValueError):
                max_v = 5
            number_opts: dict[str, Any] = {
                "type": "number-scale",
                "min": min_v,
                "max": max_v,
                "left": (data.get("likert_left_label") or "").strip(),
                "right": (data.get("likert_right_label") or "").strip(),
            }
            if likert_render != "slider":
                number_opts["render"] = likert_render
            options = [number_opts]
        else:
            raw = data.get("likert_categories", "")
            labels = [line.strip() for line in raw.splitlines() if line.strip()]
            if likert_render != "slider":
                options = [
                    {"type": "categories", "labels": labels, "render": likert_render}
                ]
            else:
                options = labels
    elif qtype == SurveyQuestion.Types.GRID:
        # Grid: a stem with no answer of its own plus rows sharing one
        # scale. The likert_* fields build the shared scale (rows always
        # render as radios — a slider can't express a table cell, and
        # "Does not apply" needs an explicit choice). Row labels come
        # from the grid_rows textarea (create) or grid_new_rows (edit —
        # existing rows post as grid_row_id_<id> inputs and are handled
        # by the edit view, not here).
        likert_mode = (data.get("likert_mode") or "number").strip()
        if likert_mode not in {"number", "categories"}:
            likert_mode = "number"
        if likert_mode == "number":
            try:
                min_v = int(data.get("likert_min", "1"))
            except (TypeError, ValueError):
                min_v = 1
            try:
                max_v = int(data.get("likert_max", "5"))
            except (TypeError, ValueError):
                max_v = 5
            if max_v < min_v:
                min_v, max_v = max_v, min_v
            scale: dict[str, Any] = {
                "type": "number-scale",
                "min": min_v,
                "max": max_v,
                "left": (data.get("likert_left_label") or "").strip(),
                "right": (data.get("likert_right_label") or "").strip(),
                "render": "radio",
            }
        else:
            raw = data.get("likert_categories", "")
            labels = [line.strip() for line in raw.splitlines() if line.strip()]
            scale = {"type": "categories", "labels": labels, "render": "radio"}
        if data.get("grid_include_na") in {"on", "true", "1", "yes"}:
            scale["na_label"] = (
                data.get("grid_na_label") or ""
            ).strip() or "Does not apply"
        options = {"type": "grid", "row_type": "likert", "scale": scale}
        # Rows to CREATE — the textarea always posts as grid_new_rows.
        # Existing rows post as grid_row_id_<id> inputs and are handled by
        # the edit view's row sync, not here.
        rows_raw = data.get("grid_new_rows", "")
        grid_new_rows = [line.strip() for line in rows_raw.splitlines() if line.strip()]
    elif qtype == SurveyQuestion.Types.TEXT:
        text_format = (data.get("text_format") or "free").strip()
        if text_format not in {"number", "free", "date", "time", "datetime"}:
            text_format = "free"
        option: dict[str, Any] = {"type": "text", "format": text_format}
        if text_format in _TEXT_DATETIME_FORMATS:
            text_min = _clean_text_range_value(data.get("text_min"), text_format)
            text_max = _clean_text_range_value(data.get("text_max"), text_format)
            # Drop the whole range when min > max — native inputs should prevent
            # this, but a crafted POST must not persist a contradictory range.
            lo = _parse_datetime_answer(text_min, text_format) if text_min else None
            hi = _parse_datetime_answer(text_max, text_format) if text_max else None
            if lo and hi and lo > hi:
                text_min = text_max = None
            if text_min:
                option["min"] = text_min
            if text_max:
                option["max"] = text_max
        options = [option]
    else:
        options = []

    # Extract dataset key for dropdown questions
    dataset_key = None
    if qtype == SurveyQuestion.Types.DROPDOWN:
        dataset_key = (data.get("prefilled_dataset") or "").strip() or None

    # Content blocks have no answer — required is meaningless and must be False.
    if qtype == SurveyQuestion.Types.CONTENT_BLOCK:
        required = False

    return {
        "text": text,
        "type": qtype,
        "required": required,
        "hidden_by_default": hidden_by_default,
        "options": options,
        "dataset_key": dataset_key,
        "grid_new_rows": grid_new_rows,
    }


_TEXT_DATETIME_FORMATS = {"date", "time", "datetime"}


def _clean_text_range_value(raw: Any, fmt: str) -> str | None:
    """Normalise a min/max range value for a date/time/datetime text question.

    Returns the canonical string, or None when blank or invalid. Invalid input
    is silently dropped rather than persisted — the builder uses native date/
    time inputs, so malformed values can only arrive from a crafted POST.
    """
    if not raw:
        return None
    value = str(raw).strip()
    if not value:
        return None
    try:
        if fmt == "date":
            return date.fromisoformat(value[:10]).isoformat()
        if fmt == "time":
            return time.fromisoformat(value).isoformat()
        return datetime.fromisoformat(value).isoformat()
    except ValueError:
        return None


def _parse_datetime_answer(value: Any, fmt: str):
    """Parse a submitted date/time/datetime answer, or None if invalid."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if fmt == "date":
            return date.fromisoformat(text[:10])
        if fmt == "time":
            return time.fromisoformat(text)
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _question_text_format(question) -> str | None:
    """Return the text format (free/number/date/time/datetime) for a question."""
    if question.type != SurveyQuestion.Types.TEXT:
        return None
    options = question.options
    first = None
    if isinstance(options, list) and options and isinstance(options[0], dict):
        first = options[0]
    elif isinstance(options, dict):
        first = options
    if not first:
        return "free"
    fmt = str(first.get("format") or "free")
    return fmt if fmt in {"free", "number", "date", "time", "datetime"} else "free"


def _safe_participant_redirect(request: HttpRequest, survey: Survey):
    """Redirect back to the current participant-facing URL.

    ``request.path_info`` is server-resolved (never user-supplied) so it is
    safe in practice, but request-derived redirect targets are still flagged
    by CodeQL's open-redirect query — validate with Django's
    ``url_has_allowed_host_and_scheme`` and fall back to the named take URL.
    """
    safe_path = request.path_info or request.path
    if url_has_allowed_host_and_scheme(
        safe_path,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return redirect(safe_path)
    return redirect("surveys:take", slug=survey.slug)


def _validate_text_format_answers(survey: Survey, answers: dict) -> list[str]:
    """Validate submitted answers for date/time/datetime text questions.

    Server-side counterpart of the native HTML date/time inputs: rejects
    answers that are unparseable or outside the configured min/max range.
    Returns a list of human-readable error messages.
    """
    errors: list[str] = []
    for q in survey.questions.all():
        fmt = _question_text_format(q)
        if fmt not in _TEXT_DATETIME_FORMATS:
            continue
        answer = answers.get(str(q.id))
        if _is_blank_answer_value(answer):
            continue
        values = answer if isinstance(answer, list) else [answer]
        first_option = q.options[0] if isinstance(q.options, list) and q.options else {}
        lo = (
            _parse_datetime_answer(first_option.get("min"), fmt)
            if isinstance(first_option, dict)
            else None
        )
        hi = (
            _parse_datetime_answer(first_option.get("max"), fmt)
            if isinstance(first_option, dict)
            else None
        )
        for value in values:
            if _is_blank_answer_value(value):
                continue
            parsed = _parse_datetime_answer(value, fmt)
            if parsed is None:
                errors.append(
                    f"'{q.text}' requires a valid "
                    + {
                        "date": "date (YYYY-MM-DD)",
                        "time": "time (HH:MM)",
                        "datetime": "date and time",
                    }[fmt]
                    + "."
                )
                continue
            if lo and parsed < lo:
                errors.append(
                    f"'{q.text}' cannot be earlier than {first_option.get('min')}."
                )
            elif hi and parsed > hi:
                errors.append(
                    f"'{q.text}' cannot be later than {first_option.get('max')}."
                )
    return errors


def _is_blank_answer_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list):
        return not any(not _is_blank_answer_value(v) for v in value)
    return False


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _build_condition_payload(
    survey: Survey,
    question: SurveyQuestion,
    data: QueryDict,
    *,
    instance: SurveyQuestionCondition | None = None,
) -> dict[str, Any]:
    operator = (data.get("operator") or "").strip() or (
        instance.operator if instance else SurveyQuestionCondition.Operator.EQUALS
    )
    if operator not in SurveyQuestionCondition.Operator.values:
        operator = SurveyQuestionCondition.Operator.EQUALS

    action = (data.get("action") or "").strip() or (
        instance.action if instance else SurveyQuestionCondition.Action.JUMP_TO
    )
    if action not in SurveyQuestionCondition.Action.values:
        action = SurveyQuestionCondition.Action.JUMP_TO

    description = (data.get("description") or "").strip()
    if not description and instance and instance.description:
        description = instance.description

    value = data.get("value")
    if value is None and instance is not None:
        value = instance.value
    else:
        value = (value or "").strip()

    order_raw = data.get("order")
    order = _safe_int(order_raw)
    if order is None:
        order = instance.order if instance else None
    if order is None:
        next_order = (
            question.conditions.aggregate(models.Max("order")).get("order__max") or -1
        ) + 1
        order = next_order

    target_question: SurveyQuestion | None = None
    target_group: QuestionGroup | None = None
    target_question_raw = data.get("target_question")
    target_group_raw = data.get("target_group")
    target_type = (data.get("target_type") or "").strip()

    # Allow END_SURVEY without target
    if action == "end_survey":
        target_question = None
        target_group = None
    elif target_type == "section" or (not target_question_raw and target_group_raw):
        # Section target: resolve to a QuestionGroup.
        if not target_group_raw:
            raise ValidationError({"target_group": "Target section is required."})
        target_group_id = _safe_int(target_group_raw)
        if target_group_id is None:
            raise ValidationError({"target_group": "Invalid target section."})
        try:
            target_group = QuestionGroup.objects.get(id=target_group_id, surveys=survey)
        except QuestionGroup.DoesNotExist as exc:
            raise ValidationError(
                {"target_group": "Target section must belong to this survey."}
            ) from exc
    elif target_question_raw:
        target_question_id = _safe_int(target_question_raw)
        if target_question_id is None:
            raise ValidationError({"target_question": "Invalid target question."})
        try:
            target_question = SurveyQuestion.objects.get(
                id=target_question_id, survey=survey
            )
        except SurveyQuestion.DoesNotExist as exc:
            raise ValidationError(
                {"target_question": "Target question must belong to this survey."}
            ) from exc
    elif instance:
        target_question = instance.target_question
        target_group = instance.target_group
    else:
        raise ValidationError(
            {
                "target_question": "Target question or section is required (unless action is END_SURVEY).",
            }
        )

    return {
        "operator": operator,
        "action": action,
        "description": description,
        "value": value or "",
        "order": order,
        "target_question": target_question,
        "target_group": target_group,
    }


def _duplicate_question(question: SurveyQuestion) -> SurveyQuestion:
    """Clone a question immediately after the original within the survey order.

    Grid questions clone their rows as a block: room is made after the cloned
    stem (everything past it shifts by the row count), then the rows are
    inserted in their original relative order under the cloned parent.
    """
    order = question.order
    with transaction.atomic():
        SurveyQuestion.objects.filter(survey=question.survey, order__gt=order).update(
            order=models.F("order") + 1
        )
        cloned = SurveyQuestion.objects.create(
            survey=question.survey,
            group=question.group,
            text=question.text,
            type=question.type,
            options=deepcopy(question.options),
            required=question.required,
            order=order + 1,
        )
        if question.type == SurveyQuestion.Types.GRID:
            rows = list(question.subquestions.order_by("order", "id"))
            if rows:
                # Shift everything after the cloned stem past the row block.
                # The source rows were shifted by +1 above and sit after the
                # clone, so they move with the rest.
                SurveyQuestion.objects.filter(
                    survey=question.survey, order__gt=cloned.order
                ).update(order=models.F("order") + len(rows))
                for idx, row in enumerate(rows):
                    SurveyQuestion.objects.create(
                        survey=question.survey,
                        group=question.group,
                        parent=cloned,
                        text=row.text,
                        type=row.type,
                        options=deepcopy(row.options),
                        required=row.required,
                        hidden_by_default=row.hidden_by_default,
                        order=cloned.order + 1 + idx,
                    )
    return cloned


def _serialize_question_for_builder(
    question: SurveyQuestion,
    *,
    all_questions: Iterable[dict[str, Any]] | None = None,
    all_groups: Iterable[dict[str, Any]] | None = None,
    condition_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "id": question.id,
        "text": question.text or "",
        "type": question.type,
        "required": bool(question.required),
        "hidden_by_default": bool(question.hidden_by_default),
        "group_id": question.group_id,
        "survey_slug": question.survey.slug if hasattr(question, "survey") else None,
    }

    options = question.options or []
    if question.type == SurveyQuestion.Types.GRID:
        # Grid: expose the shared scale in the same likert_* keys the edit
        # form reads, plus the row list so the edit pane can prefill the
        # row chips. required reflects the rows (the stem is stored False).
        scale = _grid_scale(options)
        payload["likert_mode"] = (
            "number" if scale.get("type") == "number-scale" else "categories"
        )
        try:
            payload["likert_min"] = int(scale.get("min", 1))
        except (TypeError, ValueError):
            payload["likert_min"] = 1
        try:
            payload["likert_max"] = int(scale.get("max", 5))
        except (TypeError, ValueError):
            payload["likert_max"] = 5
        payload["likert_left_label"] = str(scale.get("left") or "")
        payload["likert_right_label"] = str(scale.get("right") or "")
        labels = scale.get("labels")
        payload["likert_categories"] = (
            [str(x) for x in labels] if isinstance(labels, list) else []
        )
        payload["likert_render"] = "radio"
        na_label = scale.get("na_label")
        payload["grid_include_na"] = bool(na_label)
        payload["grid_na_label"] = str(na_label or "")
        payload["grid_rows"] = [
            {"id": row.id, "text": row.text}
            for row in getattr(question, "grid_rows", [])
        ]
        payload["required"] = any(
            bool(r.required) for r in getattr(question, "grid_rows", [])
        )
    elif question.type == SurveyQuestion.Types.TEXT:
        fmt = "free"
        text_min = ""
        text_max = ""
        if isinstance(options, list) and options and isinstance(options[0], dict):
            fmt = str(options[0].get("format") or fmt)
            text_min = str(options[0].get("min") or "")
            text_max = str(options[0].get("max") or "")
        payload["text_format"] = fmt
        payload["text_min"] = text_min
        payload["text_max"] = text_max
    elif question.type in {
        SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE,
        SurveyQuestion.Types.MULTIPLE_CHOICE_MULTI,
        SurveyQuestion.Types.DROPDOWN,
        SurveyQuestion.Types.ORDERABLE,
        SurveyQuestion.Types.IMAGE_CHOICE,
    }:
        values: list[str] = []
        option_followup_config: dict[str, dict[str, Any]] = {}
        prefilled_dataset: str | None = None
        question_followup_cfg: dict[str, Any] | None = None
        # Follow-up config keys are indexed by position among renderable
        # options — group headings never consume an index.
        renderable_idx = 0

        # Check if options is a prefilled dataset dict
        if isinstance(options, dict) and options.get("type") == "prefilled":
            prefilled_dataset = options.get("dataset_key")
            option_values = options.get("values", [])
            if isinstance(option_values, list):
                for idx, opt in enumerate(option_values):
                    if isinstance(opt, dict) and opt.get("type") == "question_followup":
                        if opt.get("enabled"):
                            question_followup_cfg = {
                                "label": opt.get("label", "Please specify")
                            }
                        continue
                    if isinstance(opt, str):
                        val = opt.strip()
                        if val:
                            values.append(val)
                    elif isinstance(opt, dict):
                        label = opt.get("label", "").strip()
                        if label:
                            values.append(label)
                        # Check for follow-up text configuration
                        if opt.get("followup_text") and opt["followup_text"].get(
                            "enabled"
                        ):
                            option_followup_config[str(idx)] = {
                                "label": opt["followup_text"].get(
                                    "label", "Please elaborate"
                                ),
                                "type": opt["followup_text"].get("type", "text"),
                                "required": bool(opt["followup_text"].get("required")),
                            }
        elif isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict) and opt.get("type") == "question_followup":
                    if opt.get("enabled"):
                        question_followup_cfg = {
                            "label": opt.get("label", "Please specify")
                        }
                    continue
                if isinstance(opt, dict) and opt.get("type") == "option_group":
                    # Grouped single-choice heading — round-trips to the
                    # builder textarea as a [bracketed] line, never consumes
                    # a follow-up index.
                    values.append(f"[{opt.get('label', '')}]")
                    continue
                if isinstance(opt, str):
                    val = opt.strip()
                    if val:
                        values.append(val)
                elif isinstance(opt, dict):
                    candidate = opt.get("label") or opt.get("value")
                    if candidate:
                        values.append(str(candidate).strip())
                    # Check for follow-up text configuration
                    if opt.get("followup_text") and opt["followup_text"].get("enabled"):
                        option_followup_config[str(renderable_idx)] = {
                            "label": opt["followup_text"].get(
                                "label", "Please elaborate"
                            ),
                            "type": opt["followup_text"].get("type", "text"),
                            "required": bool(opt["followup_text"].get("required")),
                        }
                renderable_idx += 1

        payload["options"] = values
        if option_followup_config:
            payload["followup_config"] = option_followup_config
        if question_followup_cfg:
            payload["question_followup"] = question_followup_cfg
        if question.type == SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE and isinstance(
            options, list
        ):
            payload["grouped_render"] = next(
                (
                    opt.get("mode")
                    for opt in options
                    if isinstance(opt, dict)
                    and opt.get("type") == "option_group_render"
                    and opt.get("mode") in ("cascading", "cascading_radios")
                ),
                "expanded",
            )
        # Include dataset key if linked to a dataset
        if question.dataset:
            payload["prefilled_dataset"] = question.dataset.key
        elif prefilled_dataset:
            # Backward compatibility for old metadata format
            payload["prefilled_dataset"] = prefilled_dataset

        # For image questions, include the uploaded images
        if question.type == SurveyQuestion.Types.IMAGE_CHOICE:
            images_data = []
            try:
                for img in question.images.all():
                    images_data.append(
                        {
                            "id": img.id,
                            "url": img.url,
                            "label": img.label or "",
                            "order": img.order,
                        }
                    )
            except Exception:
                pass
            payload["images"] = images_data
    elif question.type == SurveyQuestion.Types.YESNO:
        # For Yes/No questions, check for follow-up text config
        yesno_followup_config: dict[str, dict[str, Any]] = {}
        if isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict):
                    value = opt.get("value")
                    if (
                        value in ("yes", "no", "dont_know")
                        and opt.get("followup_text")
                        and opt["followup_text"].get("enabled")
                    ):
                        yesno_followup_config[value] = {
                            "label": opt["followup_text"].get(
                                "label", "Please elaborate"
                            )
                        }
        if yesno_followup_config:
            payload["yesno_followup_config"] = yesno_followup_config
        # Expose the display labels so the builder can prefill them.
        yesno_labels: dict[str, str] = {}
        if isinstance(options, list):
            for opt in options:
                if isinstance(opt, dict) and opt.get("value") in (
                    "yes",
                    "no",
                    "dont_know",
                ):
                    label = str(opt.get("label") or "").strip()
                    if label:
                        yesno_labels[str(opt["value"])] = label
        if yesno_labels:
            payload["yesno_labels"] = yesno_labels
    elif question.type == SurveyQuestion.Types.LIKERT:
        # A categories question may be stored either as a plain list of label
        # strings (builder default) or as a single dict wrapper of the form
        # {"type": "categories", "labels": [...], "render": ...} (markdown
        # import, or builder when a non-default render mode is chosen).
        categories_meta = None
        if (
            isinstance(options, list)
            and options
            and isinstance(options[0], dict)
            and options[0].get("type") == "categories"
        ):
            categories_meta = options[0]
        if (
            isinstance(options, list)
            and options
            and isinstance(options[0], dict)
            and options[0].get("type") == "number-scale"
        ):
            meta = options[0]
            payload["likert_mode"] = "number"
            try:
                payload["likert_min"] = int(meta.get("min", 1))
            except (TypeError, ValueError):
                payload["likert_min"] = 1
            try:
                payload["likert_max"] = int(meta.get("max", 5))
            except (TypeError, ValueError):
                payload["likert_max"] = 5
            payload["likert_left_label"] = str(meta.get("left") or "").strip()
            payload["likert_right_label"] = str(meta.get("right") or "").strip()
            render_val = str(meta.get("render") or "slider").strip().lower()
            if render_val not in {"slider", "radio"}:
                render_val = "slider"
            payload["likert_render"] = render_val
        else:
            payload["likert_mode"] = "categories"
            labels: list[str] = []
            if categories_meta is not None:
                labels = [
                    str(label).strip()
                    for label in (categories_meta.get("labels") or [])
                    if str(label).strip()
                ]
            elif isinstance(options, list):
                for opt in options:
                    if isinstance(opt, str):
                        val = opt.strip()
                        if val:
                            labels.append(val)
                    elif isinstance(opt, dict):
                        candidate = opt.get("label") or opt.get("value")
                        if candidate:
                            labels.append(str(candidate).strip())
            payload["likert_categories"] = labels
            render_val = (
                str(categories_meta.get("render") or "slider").strip().lower()
                if categories_meta is not None
                else "slider"
            )
            if render_val not in {"slider", "radio"}:
                render_val = "slider"
            payload["likert_render"] = render_val

    operators_meta = list((condition_meta or {}).get("operators", []))
    if not operators_meta:
        operators_meta = [
            {
                "value": value,
                "label": label,
                "requires_value": value in CONDITION_OPERATORS_REQUIRING_VALUE,
            }
            for value, label in SurveyQuestionCondition.Operator.choices
        ]
    actions_meta = list((condition_meta or {}).get("actions", []))
    if not actions_meta:
        actions_meta = [
            {
                "value": value,
                "label": label,
            }
            for value, label in SurveyQuestionCondition.Action.choices
        ]

    target_questions: list[dict[str, Any]] = []
    default_question_id: int | None = None
    if all_questions:
        for meta in all_questions:
            if meta.get("id") == question.id:
                continue
            entry = {
                "id": meta.get("id"),
                "label": meta.get("label") or f"Question {meta.get('id')}",
                "group_id": meta.get("group_id"),
                "group_name": meta.get("group_name"),
                "hidden_by_default": bool(meta.get("hidden_by_default")),
            }
            target_questions.append(entry)
            if default_question_id is None and entry.get("id") is not None:
                default_question_id = int(entry["id"])

    has_question_targets = bool(target_questions)

    # Build the list of sections (groups) available as jump targets,
    # excluding the triggering question's own section (no-op jump).
    target_sections: list[dict[str, Any]] = []
    if all_groups:
        for grp in all_groups:
            if grp.get("id") == question.group_id:
                continue
            target_sections.append(
                {
                    "id": grp.get("id"),
                    "label": grp.get("label") or f"Section {grp.get('id')}",
                }
            )

    payload["condition_options"] = {
        "operators": operators_meta,
        "actions": actions_meta,
        "target_questions": target_questions,
        "target_sections": target_sections,
        "has_question_targets": has_question_targets,
        "has_section_targets": bool(target_sections),
        "default_question_id": default_question_id,
        "can_create": has_question_targets or bool(target_sections),
    }

    conditions_payload: list[dict[str, Any]] = []
    for cond in _load_conditions(question):
        target_type = "question"
        target_label = ""
        target_id: int | None = None
        target_group_id: int | None = None
        if cond.target_question is not None:
            target_id = cond.target_question.id
            target_label = (
                cond.target_question.text or f"Question {target_id}"
            ).strip()
        elif cond.target_group is not None:
            target_type = "section"
            target_group_id = cond.target_group.id
            target_label = cond.target_group.name or f"Section {target_group_id}"

        if cond.operator in CONDITION_OPERATORS_REQUIRING_VALUE:
            comparison = cond.value or ""
            condition_clause = f'{cond.get_operator_display()} "{comparison}"'.strip()
        else:
            condition_clause = cond.get_operator_display()
        summary = (
            f"{condition_clause} → {cond.get_action_display()} {target_label}".strip()
        )

        conditions_payload.append(
            {
                "id": cond.id,
                "operator": cond.operator,
                "operator_label": cond.get_operator_display(),
                "action": cond.action,
                "action_label": cond.get_action_display(),
                "value": cond.value or "",
                "description": cond.description or "",
                "order": cond.order,
                "target": {
                    "type": target_type,
                    "id": target_id,
                    "group_id": target_group_id,
                    "label": target_label,
                },
                "summary": summary,
                "requires_value": cond.operator in CONDITION_OPERATORS_REQUIRING_VALUE,
            }
        )

    payload["conditions"] = conditions_payload

    return payload


@login_required
@email_confirmed_required
@ratelimit(key="user", rate="100/h", block=True)
def survey_dashboard(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)
    total = survey.responses.count()
    # Simple analytics
    now = timezone.now()
    start_today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    last7 = now - timezone.timedelta(days=7)
    today_count = survey.responses.filter(submitted_at__gte=start_today).count()
    last7_count = survey.responses.filter(submitted_at__gte=last7).count()
    # Sparkline data: last 14 full days (oldest -> newest)
    from collections import OrderedDict

    spark_points = ""
    spark_labels = []
    invites_points = ""
    survey_not_started = survey.start_at and survey.start_at > now

    if not survey_not_started:
        # Show from publication date (or last 14 days, whichever is more recent)
        # This gives a complete picture of the survey's lifetime submissions
        if survey.start_at:
            # Use the survey's publication start date
            survey_start_day = survey.start_at.replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            start_date = survey_start_day
        else:
            # No start date specified - show last 14 days as fallback
            start_date = start_today - timezone.timedelta(days=13)

        # Ensure we always show at least 2 days for a proper line graph
        if start_date == start_today:
            start_date = start_today - timezone.timedelta(days=1)

        day_counts = OrderedDict()
        current_day = start_date
        # Always include at least up to and including today
        end_day = start_today + timezone.timedelta(days=1)
        # Also build invites-per-day alongside response counts so we can
        # render both series in the sparkline.
        invite_day_counts = OrderedDict()
        while current_day < end_day:
            next_day = current_day + timezone.timedelta(days=1)
            day_counts[current_day.date().isoformat()] = survey.responses.filter(
                submitted_at__gte=current_day, submitted_at__lt=next_day
            ).count()
            invite_day_counts[current_day.date().isoformat()] = (
                survey.access_tokens.filter(
                    created_at__gte=current_day,
                    created_at__lt=next_day,
                    note__icontains="Invited",
                ).count()
            )
            current_day = next_day

        # Build sparkline polyline points (0..100 width, 0..24 height)
        response_values = list(day_counts.values())
        invite_values = list(invite_day_counts.values())
        dates = list(day_counts.keys())

        if response_values or invite_values:  # Create sparkline even if all zeros
            # Use combined max so both series share the same vertical scale
            max_v = max(
                max(response_values) if response_values else 0,
                max(invite_values) if invite_values else 0,
            )
            max_v = max_v if max_v > 0 else 1
            n = len(dates)
            width = 100.0
            height = 24.0
            dx = width / (n - 1) if n > 1 else width

            # Response series (primary)
            resp_pts = []
            for i, v in enumerate(response_values):
                x = dx * i
                y = height - (float(v) / float(max_v)) * height
                resp_pts.append(f"{x:.1f},{y:.1f}")
            spark_points = " ".join(resp_pts)

            # Invite series (secondary)
            invite_pts = []
            for i, v in enumerate(invite_values):
                x = dx * i
                y = height - (float(v) / float(max_v)) * height
                invite_pts.append(f"{x:.1f},{y:.1f}")
            invites_points = " ".join(invite_pts)

            # Create labels for axis
            if n > 0:
                spark_labels = [
                    {"date": dates[0], "label": "Start"},
                    {"date": dates[-1], "label": "Today"},
                    {"max_count": max_v},
                ]
    # Derived status
    is_live = survey.is_live()
    is_closed = survey.is_closed
    is_closed_early = survey.is_closed_early
    visible = (
        survey.get_visibility_display()
        if hasattr(survey, "get_visibility_display")
        else "Authenticated"
    )

    # Debug information
    print(
        f"Survey {survey.slug}: is_closed={is_closed}, is_closed_early={is_closed_early}, closed_at={survey.closed_at}, end_at={survey.end_at}"
    )
    groups = (
        survey.question_groups.filter(owner=request.user)
        .annotate(
            q_count=models.Count(
                "surveyquestion", filter=models.Q(surveyquestion__survey=survey)
            )
        )
        .order_by("name")
    )
    # Per-survey style overrides for branding on dashboard
    style = survey.style or {}
    # Sanitize CSS fields at read-time to prevent </style> breakout via |safe.
    from checktick_app.core.theme_utils import sanitize_css_block as _sanitize_css

    if style.get("theme_css_light") or style.get("theme_css_dark"):
        style = dict(style)
        style["theme_css_light"] = _sanitize_css(style.get("theme_css_light") or "")
        style["theme_css_dark"] = _sanitize_css(style.get("theme_css_dark") or "")
        survey.style = style  # mutate in-memory only; not saved
    brand_overrides = _sanitise_brand_overrides(
        {
            "title": style.get("title"),
            "icon_url": style.get("icon_url"),
            "theme_name": style.get("theme_name"),
            "font_heading": style.get("font_heading"),
            "font_body": style.get("font_body"),
            "primary_hex": style.get("primary_color"),
            "font_css_url": style.get("font_css_url"),
        }
    )

    # Compute response analytics for insights charts.
    # Answer content is unlock-gated (planning doc §5.4): when the survey has
    # encrypted responses and no key is available in this session, the charts
    # render a placeholder instead. Counts/sparklines above use metadata only.
    from .services.response_analytics import compute_response_analytics

    survey_key = get_survey_key_from_session(request, slug)
    has_encrypted_responses = survey.responses.filter(
        enc_answers__isnull=False
    ).exists()
    insights_locked = has_encrypted_responses and not survey_key
    analytics = (
        None
        if insights_locked
        else compute_response_analytics(survey, survey_key=survey_key)
    )

    # Diary compliance dashboard (only for diary layout). Shows per-participant
    # expected/submitted/missed/compliance % so the author can monitor adherence.
    # See docs/diary-ema-implementation-plan.md §10 Compliance dashboard.
    diary_compliance_rows: list[dict] = []
    diary_menu_obj = None
    if survey.layout == Survey.Layout.DIARY:
        diary_menu_obj = getattr(survey, "diary_menu", None)
        if diary_menu_obj is not None:
            now_ts = timezone.now()
            for progress in SurveyProgress.objects.filter(
                survey=survey, diary_enrolled_at__isnull=False
            ).order_by("diary_enrolled_at"):
                anchor = progress.diary_enrolled_at
                entries = list(
                    progress.diary_entries.filter(menu=diary_menu_obj).order_by(
                        "order", "id"
                    )
                )
                stats = _diary_compliance(
                    diary_menu_obj, entries, anchor=anchor, now=now_ts
                )
                participant_label = (
                    progress.user.get_username()
                    if progress.user
                    else f"Participant #{progress.id}"
                )
                diary_compliance_rows.append(
                    {
                        "participant": participant_label,
                        "enrolled_at": progress.diary_enrolled_at,
                        **stats,
                        "below_threshold": (
                            stats["compliance_pct"]
                            < diary_menu_obj.compliance_threshold_pct
                        ),
                    }
                )

    ctx = {
        "survey": survey,
        "total": total,
        "groups": groups,
        "is_live": is_live,
        "is_closed": is_closed,
        "is_closed_early": is_closed_early,
        "visible": visible,
        "today_count": today_count,
        "last7_count": last7_count,
        "spark_points": spark_points,
        "spark_labels": spark_labels,
        # Invites stats
        "invites_sent": survey.access_tokens.filter(note__icontains="Invited").count(),
        "invites_pending": survey.access_tokens.filter(
            note__icontains="Invited", response__isnull=True
        ).count(),
        "invites_points": invites_points,
        "survey_not_started": survey_not_started,
        "can_manage_users": can_manage_survey_users(request.user, survey),
        "can_change_style": can_change_survey_style(request.user, survey),
        # Survey Map is a builder tool (require_can_edit on the route); only
        # surface the dashboard link to users who can actually edit the survey.
        "can_edit": can_edit_survey(request.user, survey),
        # Data governance
        "can_export": (
            survey.is_closed and can_export_survey_data(request.user, survey)
        ),
        # Export history (last 5 exports for this survey)
        "recent_exports": survey.exports.select_related("created_by").order_by(
            "-created_at"
        )[:5],
        # Data subject requests
        "has_pending_dsr": survey.has_pending_dsr,
        "dsr_warning_message": survey.dsr_warning_message,
        "is_suspended": survey.is_suspended,
        # Check if survey has any questions for signposting
        "has_questions": survey.question_groups.filter(
            surveyquestion__survey=survey
        ).exists(),
        # Translation management
        "available_translations": survey.get_available_translations(),
        "supported_languages": SUPPORTED_SURVEY_LANGUAGES,
        # Response insights
        "analytics": analytics,
        "insights_locked": insights_locked,
        # Diary compliance dashboard (only for diary layout).
        "diary_compliance_rows": diary_compliance_rows,
        "diary_menu_obj": diary_menu_obj,
        # Security upgrade banner (planning doc §4.3 phase 3)
        "needs_encryption_migration": (
            survey.requires_whole_response_encryption()
            and survey.needs_encryption_migration()
        ),
    }

    # Import language constants for flags
    from .models import LANGUAGE_FLAGS

    ctx["language_flags"] = LANGUAGE_FLAGS

    if any(
        v for k, v in brand_overrides.items() if k != "primary_hex"
    ) or brand_overrides.get("primary_hex"):
        # Management pages always use platform fonts (heading/body/font CSS).
        # Only non-font branding (title, icon, theme, primary colour) may be
        # overridden per-survey; survey fonts apply on respondent-facing pages.
        base_brand = platform_branding(request)["brand"]
        ctx["brand"] = {
            **base_brand,
            "title": brand_overrides.get("title") or base_brand["title"],
            "icon_url": brand_overrides.get("icon_url") or base_brand["icon_url"],
            "theme_name": brand_overrides.get("theme_name") or base_brand["theme_name"],
            "primary": hex_to_oklch(brand_overrides.get("primary_hex") or ""),
        }
    return render(request, "surveys/dashboard.html", ctx)


@login_required
@email_confirmed_required
@ratelimit(key="user", rate="100/h", block=True)
def survey_summary(request: HttpRequest, slug: str) -> HttpResponse:
    """Summary report view — ``GET /surveys/{slug}/summary/``.

    Per ``docs/reporting-and-exports.md`` (Summary Report → Access Control):
      - Access: owner / organisation admin / view-permission members
        (same as dashboard).
      - Unlock-gated when any response has ``enc_answers`` set; available
        without unlock for plaintext-only surveys.
      - Date-range query params ``?from=&to=`` (ISO date, applied to
        ``submitted_at``).
      - Rate limit: 100 requests per hour per user.
      - Audit-logged.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    from .services.response_analytics import (
        compute_survey_summary,
        filter_responses_by_date,
    )

    # Date-range filtering applied upstream of all compute functions.
    date_from = request.GET.get("from") or None
    date_to = request.GET.get("to") or None
    responses, date_error = filter_responses_by_date(survey, date_from, date_to)

    # Unlock gate: when any response has enc_answers, the survey must be
    # unlocked to read answer content. Plaintext-only surveys render the
    # summary without unlock (planning doc §3.1).
    survey_key = get_survey_key_from_session(request, slug)
    has_encrypted_responses = survey.responses.filter(
        enc_answers__isnull=False
    ).exists()
    summary_locked = has_encrypted_responses and not survey_key

    summary = (
        None
        if summary_locked
        else compute_survey_summary(survey, responses=responses, survey_key=survey_key)
    )

    # Audit the summary view (metadata only — never the responses or the
    # computed summary, per AGENTS.md).
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.SURVEY,
        survey=survey,
        action=AuditLog.Action.UPDATE,
        severity=AuditLog.Severity.INFO,
        message="Viewed survey summary report",
        metadata={
            "survey_id": str(survey.id),
            "survey_slug": survey.slug,
            "total_responses": responses.count(),
            "date_from": date_from or "",
            "date_to": date_to or "",
            "encrypted_responses": has_encrypted_responses,
            "unlocked": bool(survey_key),
        },
    )

    ctx = {
        "survey": survey,
        "summary": summary,
        "summary_locked": summary_locked,
        "date_from": date_from or "",
        "date_to": date_to or "",
        "date_error": date_error or "",
        "total_responses": responses.count() if summary else 0,
        # Unlock link for the locked-state UI.
        "unlock_url": reverse("surveys:unlock", kwargs={"slug": slug}),
        # Demographics are never surfaced in the summary (planning doc §4.4
        # out-of-scope; they stay in the CSV export).
    }
    return render(request, "surveys/summary.html", ctx)


@login_required
@email_confirmed_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="20/h", block=True)
def survey_summary_themes(request: HttpRequest, slug: str) -> JsonResponse:
    """LLM theme summarisation endpoint — ``POST /surveys/{slug}/summary/themes/``.

    Per ``docs/reporting-and-exports.md`` (Summary Report → LLM Theme Analysis):
      - Per-question LLM theme summarisation (one question at a time).
      - Same access + unlock gate as the summary view.
      - Separate rate limit (20 requests per hour per user) — LLM calls are
        expensive.
      - Audit-logged with metadata only: question id, response count, token
        count, model name, success/failure, duration. Never the free-text
        input or the LLM output verbatim, per AGENTS.md.
      - Returns sanitised markdown.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    # Unlock gate — same predicate as the summary view. Without unlock there
    # is no decrypted free text to send to the LLM, so we fail closed.
    survey_key = get_survey_key_from_session(request, slug)
    has_encrypted_responses = survey.responses.filter(
        enc_answers__isnull=False
    ).exists()
    if has_encrypted_responses and not survey_key:
        return JsonResponse(
            {"error": "Unlock the survey first to summarise themes."},
            status=403,
        )

    # Resolve the target question. Only text/textarea questions are eligible;
    # numeric / chartable questions are out of scope for theme analysis.
    question_id = request.POST.get("question_id")
    if not question_id:
        return JsonResponse({"error": "question_id is required."}, status=400)
    try:
        qid_int = int(question_id)
    except ValueError:
        return JsonResponse({"error": "Invalid question_id."}, status=400)

    question = get_object_or_404(SurveyQuestion, survey=survey, id=qid_int)
    # Theme analysis is available for free-text questions — both `text`
    # (single-line) and `long_text` (textarea). Numeric, choice, likert,
    # and template questions are out of scope.
    if question.type not in ("text", "long_text"):
        return JsonResponse(
            {"error": "Theme analysis is only available for text questions."},
            status=400,
        )

    # Date-range filter (optional; defaults to all responses).
    from .services.response_analytics import filter_responses_by_date

    date_from = request.POST.get("from") or None
    date_to = request.POST.get("to") or None
    responses, date_error = filter_responses_by_date(survey, date_from, date_to)
    if date_error:
        return JsonResponse({"error": date_error}, status=400)

    # Collate the decrypted free text for this question only.
    from .services.response_analytics import (
        compute_text_collation,
    )

    collation = compute_text_collation(
        question,
        responses,
        survey_key=survey_key,
        total_responses=responses.count(),
    )
    response_texts = collation.responses
    if not response_texts:
        return JsonResponse(
            {
                "summary": "",
                "error": "No responses to summarise for this question.",
                "success": False,
            },
            status=200,
        )

    from .theme_analyzer import summarise_themes

    result = summarise_themes(
        question.text,
        response_texts,
    )

    # Audit-log with metadata only (planning doc §3.3, AGENTS.md). Never log
    # the input free text or the LLM output verbatim.
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.SURVEY,
        survey=survey,
        action=AuditLog.Action.UPDATE,
        severity=AuditLog.Severity.INFO,
        message="LLM theme analysis requested",
        metadata={
            "survey_id": str(survey.id),
            "survey_slug": survey.slug,
            "question_id": str(question.id),
            "response_count": len(response_texts),
            "token_count": result.get("token_count", 0),
            "model_name": result.get("model_name", ""),
            "duration_ms": result.get("duration_ms", 0),
            "success": bool(result.get("success")),
            # Intentionally no input text or output summary here.
        },
    )

    return JsonResponse(
        {
            "summary": result.get("summary", ""),
            "success": bool(result.get("success")),
            "error": result.get("error", ""),
            "question_id": str(question.id),
        },
        status=200 if result.get("success") else 503,
    )


@login_required
@email_confirmed_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="10/h", block=True)
def delphi_generate_feedback(request: HttpRequest, slug: str) -> JsonResponse:
    """Generate inter-round feedback for a closed Delphi round.

    ``POST /surveys/{slug}/delphi/feedback/generate/``

    Called by the "Generate inter-round feedback" button on the Organise
    page. Aggregates the closed round's responses (quantitative stats +
    optional LLM themes) and caches the result on ``DelphiRoundFeedback``
    rows so participant views don't re-run the aggregation or the LLM.

    Access: ``require_can_edit`` (only the survey owner / org admin can
    generate feedback). Unlock gate: the survey must be unlocked if it
    has encrypted responses (the aggregation needs decrypted answers).

    POST params:
      - ``round_id``: the ID of the closed round to generate feedback for.
      - ``use_llm``: "1" to opt into LLM thematic analysis (default: off).

    Audit-logged with metadata only (round id, question count, response
    count, LLM success/failure). Never the free-text input or the LLM
    output verbatim, per AGENTS.md.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    if survey.layout != Survey.Layout.DELPHI:
        return JsonResponse({"error": "Not a Delphi survey."}, status=400)

    survey_key = get_survey_key_from_session(request, slug)
    has_encrypted_responses = survey.responses.filter(
        enc_answers__isnull=False
    ).exists()
    if has_encrypted_responses and not survey_key:
        return JsonResponse(
            {"error": "Unlock the survey first to generate feedback."},
            status=403,
        )

    round_id = request.POST.get("round_id")
    if not round_id:
        return JsonResponse({"error": "round_id is required."}, status=400)
    try:
        round_id_int = int(round_id)
    except ValueError:
        return JsonResponse({"error": "Invalid round_id."}, status=400)

    menu = getattr(survey, "delphi_menu", None)
    if menu is None:
        return JsonResponse({"error": "No Delphi menu configured."}, status=400)

    try:
        rnd = menu.rounds.get(id=round_id_int)
    except DelphiRound.DoesNotExist:
        return JsonResponse({"error": "Round not found."}, status=404)

    # The round must be closed before feedback can be generated.
    if rnd.closed_at is None:
        return JsonResponse(
            {"error": "Close the round before generating feedback."},
            status=400,
        )

    use_llm = request.POST.get("use_llm") == "1"

    # Collect the round's group IDs.
    group_ids = list(rnd.groups.values_list("id", flat=True))
    if not group_ids:
        return JsonResponse(
            {"error": "This round has no sections assigned."},
            status=400,
        )

    # Generate the feedback (quantitative + optional LLM themes).
    from .delphi import generate_round_feedback

    feedback_data = generate_round_feedback(
        survey.id,
        group_ids,
        survey_key=survey_key,
        use_llm=use_llm,
    )

    # Cache the feedback on DelphiRoundFeedback rows (replace existing).
    DelphiRoundFeedback.objects.filter(round=rnd).delete()
    llm_success_count = 0
    for q_id, fb in feedback_data.items():
        DelphiRoundFeedback.objects.create(
            round=rnd,
            question_id=q_id,
            stats_json=fb.get("stats", {}),
            theme_markdown=fb.get("theme_markdown", ""),
            llm_generated=fb.get("llm_generated", False),
            llm_model=fb.get("llm_model", ""),
            llm_token_count=fb.get("llm_token_count", 0),
            llm_success=fb.get("llm_success", False),
        )
        if fb.get("llm_success"):
            llm_success_count += 1

    # Audit-log with metadata only.
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.SURVEY,
        survey=survey,
        action=AuditLog.Action.UPDATE,
        severity=AuditLog.Severity.INFO,
        message="Delphi inter-round feedback generated",
        metadata={
            "survey_id": str(survey.id),
            "survey_slug": survey.slug,
            "round_id": str(rnd.id),
            "round_name": rnd.name,
            "question_count": len(feedback_data),
            "llm_used": use_llm,
            "llm_success_count": llm_success_count,
        },
    )

    return JsonResponse(
        {
            "success": True,
            "round_id": str(rnd.id),
            "question_count": len(feedback_data),
            "llm_used": use_llm,
            "llm_success_count": llm_success_count,
        }
    )


@login_required
@email_confirmed_required
@require_http_methods(["GET"])
def delphi_download_comments(request: HttpRequest, slug: str):
    """Download free-text comments for a Delphi round as CSV.

    ``GET /surveys/{slug}/delphi/feedback/comments/``

    Called by the "Download comments" button on the Organise page. Always
    available — no LLM required, no tier gate. Returns a CSV file with one
    row per response (columns: question, response) for manual thematic
    analysis in NVivo, Excel, or SPSS.

    Access: ``require_can_edit``. Unlock gate: the survey must be unlocked
    if it has encrypted responses.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    if survey.layout != Survey.Layout.DELPHI:
        return JsonResponse({"error": "Not a Delphi survey."}, status=400)

    survey_key = get_survey_key_from_session(request, slug)
    has_encrypted_responses = survey.responses.filter(
        enc_answers__isnull=False
    ).exists()
    if has_encrypted_responses and not survey_key:
        messages.error(request, _("Unlock the survey first to download comments."))
        return redirect("surveys:unlock", slug=slug)

    round_id = request.GET.get("round_id")
    if not round_id:
        return JsonResponse({"error": "round_id is required."}, status=400)
    try:
        round_id_int = int(round_id)
    except ValueError:
        return JsonResponse({"error": "Invalid round_id."}, status=400)

    menu = getattr(survey, "delphi_menu", None)
    if menu is None:
        return JsonResponse({"error": "No Delphi menu configured."}, status=400)

    try:
        rnd = menu.rounds.get(id=round_id_int)
    except DelphiRound.DoesNotExist:
        return JsonResponse({"error": "Round not found."}, status=404)

    group_ids = list(rnd.groups.values_list("id", flat=True))
    if not group_ids:
        return JsonResponse(
            {"error": "This round has no sections assigned."},
            status=400,
        )

    from .delphi import collate_round_comments, round_comments_to_csv

    collated = collate_round_comments(survey.id, group_ids, survey_key=survey_key)
    csv_content = round_comments_to_csv(collated)

    # Audit-log with metadata only.
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.SURVEY,
        survey=survey,
        action=AuditLog.Action.UPDATE,
        severity=AuditLog.Severity.INFO,
        message="Delphi comments downloaded",
        metadata={
            "survey_id": str(survey.id),
            "survey_slug": survey.slug,
            "round_id": str(rnd.id),
            "round_name": rnd.name,
            "question_count": len(collated),
        },
    )

    from django.http import HttpResponse

    response = HttpResponse(csv_content, content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="delphi-comments-{survey.slug}-round-{rnd.order}.csv"'
    )
    return response


@login_required
@email_confirmed_required
def diary_export_compliance_csv(request: HttpRequest, slug: str) -> HttpResponse:
    """Export the DiaryEntry audit trail as CSV.

    ``GET /surveys/{slug}/diary/compliance/export/``

    Called by the "Export compliance CSV" button on the dashboard. Returns
    a CSV file with one row per DiaryEntry (columns: participant, window
    order, expected_start, expected_end, submitted_at, is_missed) —
    suitable for regulatory submissions and data monitoring committee
    reports.

    Access: ``require_can_edit``.
    """
    import csv
    import io

    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    if survey.layout != Survey.Layout.DIARY:
        return HttpResponse("Not a diary survey.", status=400)

    menu = getattr(survey, "diary_menu", None)
    if menu is None:
        return HttpResponse("No diary menu configured.", status=400)

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "participant",
            "window_order",
            "expected_start",
            "expected_end",
            "submitted_at",
            "is_missed",
        ]
    )
    for entry in (
        DiaryEntry.objects.filter(menu=menu)
        .select_related("progress", "progress__user")
        .order_by("progress__user__username", "order", "id")
    ):
        participant = (
            entry.progress.user.get_username()
            if entry.progress.user
            else f"Participant #{entry.progress.id}"
        )
        writer.writerow(
            [
                participant,
                entry.order,
                entry.expected_start.isoformat() if entry.expected_start else "",
                entry.expected_end.isoformat() if entry.expected_end else "",
                entry.submitted_at.isoformat() if entry.submitted_at else "",
                "yes" if entry.is_missed else "no",
            ]
        )
    resp = HttpResponse(output.getvalue(), content_type="text/csv")
    resp["Content-Disposition"] = (
        f'attachment; filename="diary-compliance-{survey.slug}.csv"'
    )
    return resp


@login_required
@require_http_methods(["POST"])
def update_survey_title(request: HttpRequest, slug: str) -> JsonResponse:
    """Update the title/name of a survey via AJAX."""
    try:
        survey = get_object_or_404(Survey, slug=slug)
        require_can_edit(request.user, survey)

        data = json.loads(request.body)
        new_title = data.get("title", "").strip()
        new_description = data.get("description", None)
        if new_description is not None:
            new_description = new_description.strip()

        if not new_title:
            return JsonResponse({"success": False, "error": "Title cannot be empty"})

        survey.name = new_title
        if new_description is not None:
            survey.description = new_description
            survey.save(update_fields=["name", "description"])
        else:
            survey.save(update_fields=["name"])

        return JsonResponse(
            {"success": True, "title": survey.name, "description": survey.description}
        )
    except PermissionDenied as e:
        return JsonResponse({"success": False, "error": str(e)}, status=403)
    except Exception as e:
        return JsonResponse({"success": False, "error": str(e)})


@login_required
def survey_invites_pending(request: HttpRequest, slug: str) -> HttpResponse:
    """List invited email addresses and their completion status.

    This shows all tokens created via the invite workflow, indicating
    whether each invite has been completed or is still pending.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    # Get all tokens that were created via invite workflow
    tokens = survey.access_tokens.filter(note__icontains="Invited").order_by(
        "-created_at"
    )

    invites = []
    pending_count = 0
    completed_count = 0

    for t in tokens:
        # Note format used when creating invites: 'Invited: email@domain'
        email = None
        if t.note and ":" in t.note:
            email = t.note.split(":", 1)[1].strip()

        # Check if this token has been used (has a response)
        has_response = hasattr(t, "response") and t.response is not None
        # Also check used_at field for token surveys
        is_completed = has_response or t.used_at is not None

        if is_completed:
            completed_count += 1
        else:
            pending_count += 1

        invites.append(
            {
                "token": t,
                "email": email or t.note or "",
                "is_completed": is_completed,
                "completed_at": t.used_at,
            }
        )

    return render(
        request,
        "surveys/invites_pending.html",
        {
            "survey": survey,
            "invites": invites,
            "pending_count": pending_count,
            "completed_count": completed_count,
        },
    )


@login_required
@require_http_methods(["POST"])
def survey_invite_resend(
    request: HttpRequest, slug: str, token_id: int
) -> HttpResponse:
    """Resend an invitation email for a pending access token.

    Only allows resending for tokens that haven't been used yet (no response).
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    token = get_object_or_404(
        SurveyAccessToken,
        id=token_id,
        survey=survey,
        note__icontains="Invited",
        response__isnull=True,
    )

    # Extract email from note (format: "Invited: email@domain.com")
    email = None
    if token.note and ":" in token.note:
        email = token.note.split(":", 1)[1].strip()

    if not email or "@" not in email:
        messages.error(request, "Cannot resend: invalid email address in token note.")
        return redirect("surveys:invites_pending", slug=slug)

    # Send the invitation email
    from checktick_app.core.email_utils import send_survey_invite_email

    contact_email = request.user.email if request.user.email else None

    if send_survey_invite_email(
        to_email=email,
        survey=survey,
        token=token.token,
        contact_email=contact_email,
    ):
        messages.success(request, f"Invitation resent to {email}")
    else:
        messages.error(request, f"Failed to resend invitation to {email}")

    return redirect("surveys:invites_pending", slug=slug)


@login_required
@require_http_methods(["GET", "POST"])
def survey_delete(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Delete a survey with confirmation.

    GET: Show confirmation page
    POST: Delete survey if name confirmation matches

    Only owner or org admin can delete surveys.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    if request.method == "GET":
        # Show confirmation page
        return render(
            request,
            "surveys/delete_confirm.html",
            {"survey": survey},
        )

    # POST: Process deletion with confirmation
    confirm_name = request.POST.get("confirm_name", "").strip()

    if not confirm_name:
        messages.error(request, "Please enter the survey name to confirm deletion.")
        return render(
            request,
            "surveys/delete_confirm.html",
            {"survey": survey, "error": "confirmation_required"},
            status=400,
        )

    if confirm_name != survey.name:
        messages.error(
            request,
            f"Survey name does not match. Please type '{survey.name}' exactly to confirm deletion.",
        )
        return render(
            request,
            "surveys/delete_confirm.html",
            {"survey": survey, "error": "name_mismatch", "confirm_name": confirm_name},
            status=400,
        )

    # Log deletion before deleting
    survey_name = survey.name
    survey_slug = survey.slug
    organization = survey.organization

    # Delete survey (cascades to questions, responses, etc.)
    survey.delete()

    # Create audit log
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.SURVEY,
        survey=None,  # Survey is deleted
        organization=organization,
        action=AuditLog.Action.REMOVE,
        target_user=request.user,
        metadata={
            "survey_name": survey_name,
            "survey_slug": survey_slug,
        },
    )

    messages.success(request, f"Survey '{survey_name}' has been permanently deleted.")

    # Redirect to surveys list or home
    return redirect("core:home")


def _parse_email_addresses(text: str) -> list[str]:
    """Parse email addresses from various formats.

    Supports:
    - One per line: email@domain.com
    - Outlook format: Name <email@domain.com>
    - Semicolon separated: email1@domain.com; email2@domain.com
    - Combined: Name1 <email1@domain.com>; Name2 <email2@domain.com>

    Returns list of email addresses.
    """
    import re

    # First split by semicolons and newlines
    raw_entries = re.split(r"[;\n]", text)

    email_list = []
    # Extract email from each entry (handle both plain and "Name <email>" formats)
    email_pattern = r"<([^>]+)>|([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})"

    for entry in raw_entries:
        entry = entry.strip()
        if not entry:
            continue

        # Try to find email in angle brackets first (Outlook format)
        match = re.search(email_pattern, entry)
        if match:
            # Group 1 is email in angle brackets, group 2 is plain email
            email = match.group(1) or match.group(2)
            if email:
                email_list.append(email.strip())

    return email_list


def _parse_respondent_audience(survey: Survey, request: HttpRequest) -> dict:
    """Parse the respondent-audience selection from a publish POST, applying
    it to the survey.

    Returns a dict with:
        audience: the effective audience (POST value or the survey's current)
        audience_provided: whether the POST explicitly chose an audience
    """
    audience = request.POST.get("respondent_audience")
    audience_provided = bool(audience)
    if audience_provided and audience in Survey.RespondentAudience.values:
        if audience != survey.respondent_audience or not survey.audience_confirmed:
            survey.respondent_audience = audience
            survey.audience_confirmed = True
            # Persist immediately: the caller may return early (e.g. redirect
            # to encryption setup) before its own survey.save()
            survey.save(update_fields=["respondent_audience", "audience_confirmed"])
    return {
        "audience": survey.respondent_audience,
        "audience_provided": audience_provided,
    }


def _audit_patient_data_declaration(survey: Survey, user) -> None:
    """Audit-log the creator's no-patient-data declaration at publication.

    The declaration (required for public/unlisted/token visibility) is the
    platform owner's defensive record that the creator asserted the survey
    is not patient-facing and gathers no patient-identifiable data. The
    declaration text recorded here matches the publish-page wording.
    """
    if not survey.no_patient_data_ack:
        return
    AuditLog.objects.create(
        actor=user,
        scope=AuditLog.Scope.SURVEY,
        survey=survey,
        action=AuditLog.Action.NO_PATIENT_DATA_DECLARED,
        severity=AuditLog.Severity.INFO,
        message=(
            "Creator confirmed no patient-identifiable data is collected; "
            "patient-facing surveys must not be published on a public or "
            "unlisted link."
        ),
        metadata={"survey_id": survey.pk},
    )


@login_required
@require_http_methods(["GET", "POST"])
def survey_publish_settings(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Dedicated publish settings page with clearer UX.
    Handles both initial publish and editing published surveys.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    if request.method == "POST":
        action = request.POST.get("action", "publish")

        # Parse fields
        visibility = request.POST.get("visibility") or survey.visibility
        start_at_str = request.POST.get("start_at") or None
        end_at_str = request.POST.get("end_at") or None
        max_responses = request.POST.get("max_responses") or None
        captcha_required = bool(request.POST.get("captcha_required"))
        allow_resume = bool(request.POST.get("allow_resume"))
        allow_response_redaction = bool(request.POST.get("allow_response_redaction"))
        # If survey is already published with no_patient_data_ack=True, preserve it (disabled checkboxes don't submit)
        no_patient_data_ack = bool(request.POST.get("no_patient_data_ack")) or (
            survey.status == Survey.Status.PUBLISHED and survey.no_patient_data_ack
        )
        invite_emails = request.POST.get("invite_emails", "").strip()

        # Parse dates
        start_at = parse_datetime_aware(start_at_str)
        end_at = parse_datetime_aware(end_at_str)

        if max_responses:
            try:
                max_responses = int(max_responses)
            except ValueError:
                max_responses = None

        # Validate patient data acknowledgment for non-auth visibility
        collects_patient = _survey_collects_patient_data(survey)
        if (
            visibility
            in {
                Survey.Visibility.PUBLIC,
                Survey.Visibility.UNLISTED,
                Survey.Visibility.TOKEN,
            }
            and collects_patient
        ):
            if not no_patient_data_ack:
                messages.error(
                    request,
                    "To use public, unlisted, or tokenized visibility, confirm that no patient data is collected.",
                )
                return render(
                    request, "surveys/publish_settings.html", {"survey": survey}
                )

        # Handle different actions
        if action == "close":
            # Close the survey and start retention period
            survey.close_survey(request.user)

            # Send closure confirmation email
            _send_survey_closure_notification(survey, request.user)

            messages.success(
                request,
                f"Survey has been closed. Data will be retained for {survey.retention_months} months.",
            )
            return redirect("surveys:dashboard", slug=slug)

        elif action == "reopen":
            # Reopen a closed survey
            survey.status = Survey.Status.PUBLISHED
            survey.closed_at = None
            survey.closed_by = None
            survey.save()

            messages.success(
                request,
                "Survey has been reopened and is now accepting responses.",
            )
            return redirect("surveys:dashboard", slug=slug)

        elif action == "publish":
            # Publishing for the first time
            prev_status = survey.status

            # Respondent audience confirmation (encryption planning doc §5.2):
            # the creator must confirm who fills the survey in before
            # publishing.
            audience_info = _parse_respondent_audience(survey, request)
            if prev_status != Survey.Status.PUBLISHED and not (
                survey.audience_confirmed and audience_info["audience_provided"]
            ):
                messages.error(
                    request,
                    "Please confirm who will fill in this survey before "
                    "publishing (Respondents section).",
                )
                return render(
                    request, "surveys/publish_settings.html", {"survey": survey}
                )

            # Require at least one recipient email for token/authenticated (invite-only) surveys.
            allow_any_authenticated = (
                request.POST.get("allow_any_authenticated") == "on"
                if visibility == Survey.Visibility.AUTHENTICATED
                else False
            )
            needs_recipients = visibility == Survey.Visibility.TOKEN or (
                visibility == Survey.Visibility.AUTHENTICATED
                and not allow_any_authenticated
            )
            if needs_recipients and not invite_emails:
                messages.error(
                    request,
                    "Please add at least one recipient email address before publishing "
                    "an invitation-only survey.",
                )
                return render(
                    request, "surveys/publish_settings.html", {"survey": survey}
                )

            # Check if encryption setup is needed
            # Every survey encrypts responses at rest; there is no opt-out.
            # Note: Survey count limits are already enforced at survey creation time
            needs_encryption_setup = (
                prev_status != Survey.Status.PUBLISHED
                and not survey.has_any_encryption()
            )

            if needs_encryption_setup:
                # Store pending publish settings in session
                request.session["pending_publish"] = {
                    "slug": slug,
                    "visibility": visibility,
                    "start_at": start_at.isoformat() if start_at else None,
                    "end_at": end_at.isoformat() if end_at else None,
                    "max_responses": max_responses,
                    "captcha_required": captcha_required,
                    "no_patient_data_ack": no_patient_data_ack,
                    "allow_any_authenticated": allow_any_authenticated,
                    "allow_resume": allow_resume,
                    "allow_response_redaction": allow_response_redaction,
                    "invite_emails": invite_emails,
                }
                messages.info(
                    request,
                    "All surveys require encryption before publishing. "
                    "Please set up encryption for your survey.",
                )
                return redirect("surveys:encryption_setup", slug=slug)

            # Apply settings
            survey.visibility = visibility
            survey.start_at = start_at
            survey.end_at = end_at
            survey.max_responses = max_responses
            survey.captcha_required = captcha_required
            survey.no_patient_data_ack = no_patient_data_ack
            survey.allow_resume = allow_resume
            survey.allow_response_redaction = allow_response_redaction

            # Handle allow_any_authenticated for authenticated surveys
            # (allow_any_authenticated already computed above for validation)
            if visibility == Survey.Visibility.AUTHENTICATED:
                survey.allow_any_authenticated = allow_any_authenticated
            else:
                survey.allow_any_authenticated = False

            # Set status to PUBLISHED
            survey.status = Survey.Status.PUBLISHED

            # On first publish, set published_at and start_at if not provided
            if prev_status != Survey.Status.PUBLISHED and not survey.published_at:
                survey.published_at = timezone.now()
                # If start_at not provided, set it to now (survey starts immediately)
                if not survey.start_at:
                    survey.start_at = timezone.now()

            # Generate unlisted key if needed
            if (
                survey.visibility == Survey.Visibility.UNLISTED
                and not survey.unlisted_key
            ):
                import secrets

                survey.unlisted_key = secrets.token_urlsafe(24)

            survey.save()

            # Audit-record the creator's no-patient-data declaration on first
            # publish (the platform owner's defensive record — the ack cannot
            # change after publication).
            if prev_status != Survey.Status.PUBLISHED:
                _audit_patient_data_declaration(survey, request.user)

            # Publish selected translations if any are checked
            published_count = 0
            publish_translations = request.POST.getlist("publish_translations")
            if publish_translations:
                for translation_slug in publish_translations:
                    try:
                        translation = Survey.objects.get(
                            slug=translation_slug, translated_from=survey
                        )
                        if translation.status != Survey.Status.PUBLISHED:
                            translation.status = Survey.Status.PUBLISHED
                            translation.published_at = timezone.now()
                            # Copy relevant publish settings from parent
                            translation.visibility = survey.visibility
                            translation.start_at = survey.start_at
                            translation.end_at = survey.end_at
                            translation.max_responses = survey.max_responses
                            translation.captcha_required = survey.captcha_required
                            translation.no_patient_data_ack = survey.no_patient_data_ack
                            translation.allow_any_authenticated = (
                                survey.allow_any_authenticated
                            )
                            if survey.visibility == Survey.Visibility.UNLISTED:
                                # Generate unique unlisted key for translation
                                # Always generate new key to avoid duplicates
                                import secrets

                                translation.unlisted_key = secrets.token_urlsafe(24)
                            translation.save()
                            published_count += 1
                    except Survey.DoesNotExist:
                        continue

                if published_count > 0:
                    messages.success(
                        request,
                        f"Survey published with {published_count} translation(s)!",
                    )

            # Process invite emails if provided - start async sending
            if invite_emails and visibility in [
                Survey.Visibility.TOKEN,
                Survey.Visibility.AUTHENTICATED,
            ]:
                import threading
                import uuid

                from django.core.cache import cache

                # Parse email addresses
                email_list = _parse_email_addresses(invite_emails)

                # Generate task ID
                task_id = str(uuid.uuid4())

                # Set initial status in cache
                cache.set(
                    f"email_task_{task_id}",
                    {
                        "status": "processing",
                        "progress": 0,
                        "message": f"Starting to send {len(email_list)} invitation(s)...",
                        "sent_count": 0,
                        "failed_count": 0,
                    },
                    timeout=3600,
                )

                # Start background thread
                thread = threading.Thread(
                    target=_send_invites_background,
                    args=(
                        survey.id,
                        email_list,
                        visibility,
                        survey.end_at,
                        request.user.email if request.user.email else None,
                        request.user.id,
                        task_id,
                    ),
                )
                thread.start()

                # Store task ID in session for status tracking
                request.session["pending_invites"] = {
                    "slug": slug,
                    "task_id": task_id,
                    "email_count": len(email_list),
                }

                if published_count > 0:
                    messages.success(
                        request,
                        f"Survey published with {published_count} translation(s)! Sending invitations...",
                    )
                else:
                    messages.success(
                        request, "Survey has been published! Sending invitations..."
                    )
            else:
                if published_count > 0:
                    messages.success(
                        request,
                        f"Survey published with {published_count} translation(s)!",
                    )
                else:
                    messages.success(request, "Survey has been published successfully!")

            return redirect("surveys:dashboard", slug=slug)

        elif action == "save":
            # Saving changes to already-published survey
            survey.visibility = visibility
            survey.start_at = start_at
            survey.end_at = end_at
            survey.max_responses = max_responses
            survey.captcha_required = captcha_required
            survey.no_patient_data_ack = no_patient_data_ack
            survey.allow_resume = allow_resume
            survey.allow_response_redaction = allow_response_redaction

            # Handle allow_any_authenticated for authenticated surveys
            if visibility == Survey.Visibility.AUTHENTICATED:
                allow_any_authenticated = (
                    request.POST.get("allow_any_authenticated") == "on"
                )
                survey.allow_any_authenticated = allow_any_authenticated
            else:
                survey.allow_any_authenticated = False

            # Generate unlisted key if needed
            if (
                survey.visibility == Survey.Visibility.UNLISTED
                and not survey.unlisted_key
            ):
                import secrets

                survey.unlisted_key = secrets.token_urlsafe(24)

            survey.save()

            # Publish selected translations if any are checked
            publish_translations = request.POST.getlist("publish_translations")
            published_count = 0
            if publish_translations:
                for translation_slug in publish_translations:
                    try:
                        translation = Survey.objects.get(
                            slug=translation_slug, translated_from=survey
                        )
                        if translation.status != Survey.Status.PUBLISHED:
                            translation.status = Survey.Status.PUBLISHED
                            translation.published_at = timezone.now()
                            # Copy relevant publish settings from parent
                            translation.visibility = survey.visibility
                            translation.start_at = survey.start_at
                            translation.end_at = survey.end_at
                            translation.max_responses = survey.max_responses
                            translation.captcha_required = survey.captcha_required
                            translation.no_patient_data_ack = survey.no_patient_data_ack
                            translation.allow_any_authenticated = (
                                survey.allow_any_authenticated
                            )
                            if survey.visibility == Survey.Visibility.UNLISTED:
                                # Generate unique unlisted key for translation
                                # Always generate new key to avoid duplicates
                                import secrets

                                translation.unlisted_key = secrets.token_urlsafe(24)
                            translation.save()
                            published_count += 1
                    except Survey.DoesNotExist:
                        continue

            # Process invite emails if provided - use async sending
            if invite_emails and visibility in [
                Survey.Visibility.TOKEN,
                Survey.Visibility.AUTHENTICATED,
            ]:
                # Store invitation request in session for status tracking
                request.session["pending_invites"] = {
                    "slug": slug,
                    "email_count": len(_parse_email_addresses(invite_emails)),
                }

                messages.success(request, "Settings updated! Sending invitations...")
            else:
                if published_count > 0:
                    messages.success(
                        request,
                        f"Settings updated! Published {published_count} translation(s).",
                    )
                else:
                    messages.success(request, "Publication settings updated.")

            return redirect("surveys:dashboard", slug=slug)

    # GET request - show the form
    # Get available translations
    available_translations = survey.get_available_translations()

    # Check if there are any draft translations
    has_draft_translations = any(
        t.status == Survey.Status.DRAFT for t in available_translations
    )

    # Get supported languages for dropdown
    supported_languages = [
        {"code": code, "name": name}
        for code, name in SUPPORTED_SURVEY_LANGUAGES
        if code != survey.language
    ]

    context = {
        "survey": survey,
        "available_translations": available_translations,
        "has_draft_translations": has_draft_translations,
        "supported_languages": supported_languages,
        "is_sso_user": hasattr(request.user, "oidc"),
        "collects_patient_data": _survey_collects_patient_data(survey),
    }

    return render(request, "surveys/publish_settings.html", context)


@login_required
@require_http_methods(["POST"])
def create_translation_async(request: HttpRequest, slug: str) -> JsonResponse:
    """
    Create a translation of a survey asynchronously.
    Returns a task_id for polling status.
    """
    import json
    import threading
    import uuid

    from django.core.cache import cache

    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    # Handle both JSON and form data
    if request.content_type == "application/json":
        try:
            data = json.loads(request.body)
            target_language = data.get("target_language") or data.get("language")
            force_retranslate = data.get("force_retranslate", False)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)
    else:
        target_language = request.POST.get("language") or request.POST.get(
            "target_language"
        )
        force_retranslate = request.POST.get("force_retranslate") == "true"

    if not target_language:
        return JsonResponse({"error": "Language parameter required"}, status=400)

    # Validate language code
    if target_language not in dict(SUPPORTED_SURVEY_LANGUAGES):
        return JsonResponse({"error": "Invalid language code"}, status=400)

    # Check if translation already exists
    existing = survey.get_translation(target_language)
    if existing and not force_retranslate:
        return JsonResponse(
            {
                "error": f"Translation to {target_language} already exists",
                "translation_slug": existing.slug,
            },
            status=400,
        )

    # Generate task ID
    task_id = str(uuid.uuid4())

    # Set initial status
    cache.set(
        f"translation_task_{task_id}",
        {
            "status": "processing",
            "progress": 0,
            "message": "Creating translation...",
        },
        timeout=3600,  # 1 hour
    )

    def translate_in_background():
        import logging
        import traceback

        logger = logging.getLogger(__name__)
        translation = None
        is_retranslate = False  # Track if we're re-translating an existing survey

        try:
            # Create or get existing translation survey
            cache.set(
                f"translation_task_{task_id}",
                {
                    "status": "processing",
                    "progress": 25,
                    "message": (
                        "Creating survey structure..."
                        if not existing
                        else "Preparing to re-translate..."
                    ),
                },
                timeout=3600,
            )

            if existing and force_retranslate:
                # Re-use existing translation survey
                translation = existing
                is_retranslate = True  # Mark as re-translate to preserve on failure
                logger.info(
                    f"Re-translating existing survey {translation.slug} for {survey.slug} in {target_language}"
                )
            else:
                # Create new translation survey
                translation = survey.create_translation(target_language=target_language)
                logger.info(
                    f"Created translation survey {translation.slug} for {survey.slug} in {target_language}"
                )

            # Run LLM translation
            cache.set(
                f"translation_task_{task_id}",
                {
                    "status": "processing",
                    "progress": 50,
                    "message": "Translating content with AI...",
                },
                timeout=3600,
            )

            results = survey.translate_survey_content(translation, use_llm=True)
            logger.info(
                f"Translation results for {translation.slug}: {results['translated_fields']} fields, errors: {results['errors']}"
            )

            # Update final status
            if results["success"]:
                cache.set(
                    f"translation_task_{task_id}",
                    {
                        "status": "completed",
                        "progress": 100,
                        "message": "Translation completed successfully",
                        "translation_slug": translation.slug,
                        "translated_fields": results["translated_fields"],
                        "warnings": results.get("warnings", []),
                    },
                    timeout=3600,
                )
            else:
                error_msg = (
                    "; ".join(results["errors"])
                    if results["errors"]
                    else "Unknown error"
                )
                logger.error(f"Translation failed for {translation.slug}: {error_msg}")

                # Only delete if this was a new translation, not a re-translate
                if translation and not is_retranslate:
                    logger.info(
                        f"Deleting failed translation survey {translation.slug}"
                    )
                    translation.delete()
                elif is_retranslate:
                    logger.info(
                        f"Preserving existing translation survey {translation.slug} after failed re-translate"
                    )

                cache.set(
                    f"translation_task_{task_id}",
                    {
                        "status": "error",
                        "progress": 100,
                        "message": f"Translation failed: {error_msg}",
                        "errors": results["errors"],
                    },
                    timeout=3600,
                )

        except Exception as e:
            error_details = traceback.format_exc()
            logger.error(f"Translation exception for {survey.slug}: {error_details}")

            # Only delete the failed translation if it was just created, not if re-translating
            if translation and not is_retranslate:
                try:
                    logger.info(
                        f"Deleting failed translation survey {translation.slug} after exception"
                    )
                    translation.delete()
                except Exception as delete_error:
                    logger.error(f"Failed to delete translation survey: {delete_error}")
            elif translation and is_retranslate:
                logger.info(
                    f"Preserving existing translation survey {translation.slug} after exception"
                )

            cache.set(
                f"translation_task_{task_id}",
                {
                    "status": "error",
                    "progress": 100,
                    "message": f"Translation error: {str(e)}",
                },
                timeout=3600,
            )

    # Start background thread
    thread = threading.Thread(target=translate_in_background)
    thread.daemon = True
    thread.start()

    return JsonResponse({"task_id": task_id})


@login_required
@require_http_methods(["GET"])
def translation_status(request: HttpRequest, slug: str, task_id: str) -> JsonResponse:
    """Poll status of an async translation task."""
    from django.core.cache import cache

    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    status_data = cache.get(f"translation_task_{task_id}")

    if not status_data:
        return JsonResponse(
            {"status": "error", "message": "Task not found or expired"}, status=404
        )

    return JsonResponse(status_data)


def _send_invites_background(
    survey_id: int,
    email_list: list[str],
    visibility: str,
    end_at,
    contact_email: str,
    user_id: int,
    task_id: str,
    include_qr_code: bool = True,
) -> None:
    """Background task to send survey invitation emails."""
    from django.conf import settings
    from django.contrib.auth import get_user_model
    from django.core.cache import cache

    from checktick_app.core.email_utils import (
        send_authenticated_survey_invite_existing_user,
        send_authenticated_survey_invite_new_user,
        send_survey_invite_email,
    )
    from checktick_app.core.qr_utils import generate_qr_code_data_uri

    User = get_user_model()

    try:
        survey = Survey.objects.get(id=survey_id)
        user = User.objects.get(id=user_id)

        sent_count = 0
        failed_emails = []
        total_emails = len(email_list)

        for idx, email_address in enumerate(email_list):
            # Update progress
            progress = int(((idx + 1) / total_emails) * 100)
            cache.set(
                f"email_task_{task_id}",
                {
                    "status": "processing",
                    "progress": progress,
                    "message": f"Sending invitation {idx + 1} of {total_emails}...",
                    "sent_count": sent_count,
                    "failed_count": len(failed_emails),
                },
                timeout=3600,
            )

            # Validate email format (basic check)
            if "@" not in email_address or "." not in email_address.split("@")[1]:
                failed_emails.append(f"{email_address} (invalid format)")
                continue

            if visibility == Survey.Visibility.TOKEN:
                # Create anonymous token
                token = SurveyAccessToken(
                    survey=survey,
                    token=secrets.token_urlsafe(24),
                    created_by=user,
                    expires_at=end_at if end_at else None,
                    note=f"Invited: {email_address}",
                    for_authenticated=False,
                )
                token.save()

                # Generate QR code for the survey link if requested
                qr_code_data_uri = None
                if include_qr_code:
                    site_url = getattr(settings, "SITE_URL", "http://localhost:8000")
                    survey_link = (
                        f"{site_url}/surveys/{survey.slug}/take/token/{token.token}/"
                    )
                    qr_code_data_uri = generate_qr_code_data_uri(survey_link, size=200)

                # Send invitation email
                if send_survey_invite_email(
                    to_email=email_address,
                    survey=survey,
                    token=token.token,
                    contact_email=contact_email,
                    qr_code_data_uri=qr_code_data_uri,
                ):
                    sent_count += 1
                else:
                    failed_emails.append(email_address)

            elif visibility == Survey.Visibility.AUTHENTICATED:
                # Create authenticated invitation token
                token = SurveyAccessToken(
                    survey=survey,
                    token=secrets.token_urlsafe(24),
                    created_by=user,
                    expires_at=end_at if end_at else None,
                    note=f"Invited: {email_address}",
                    for_authenticated=True,
                )
                token.save()

                # Generate QR code for the survey link if requested
                qr_code_data_uri = None
                if include_qr_code:
                    site_url = getattr(settings, "SITE_URL", "http://localhost:8000")
                    survey_link = f"{site_url}/surveys/{survey.slug}/take/"
                    qr_code_data_uri = generate_qr_code_data_uri(survey_link, size=200)

                # Check if user exists
                user_exists = User.objects.filter(email=email_address).exists()

                # Send appropriate email
                if user_exists:
                    email_sent = send_authenticated_survey_invite_existing_user(
                        to_email=email_address,
                        survey=survey,
                        contact_email=contact_email,
                        qr_code_data_uri=qr_code_data_uri,
                    )
                else:
                    email_sent = send_authenticated_survey_invite_new_user(
                        to_email=email_address,
                        survey=survey,
                        contact_email=contact_email,
                        qr_code_data_uri=qr_code_data_uri,
                    )

                if email_sent:
                    sent_count += 1
                else:
                    failed_emails.append(email_address)

        # Update final status
        cache.set(
            f"email_task_{task_id}",
            {
                "status": "completed",
                "progress": 100,
                "message": "All invitations processed",
                "sent_count": sent_count,
                "failed_emails": failed_emails,
            },
            timeout=3600,
        )

    except Exception as e:
        cache.set(
            f"email_task_{task_id}",
            {
                "status": "error",
                "message": f"Failed to send invitations: {str(e)}",
            },
            timeout=3600,
        )


@login_required
@require_http_methods(["POST"])
def send_invites_async(request: HttpRequest, slug: str) -> JsonResponse:
    """Start async email sending for survey invitations."""
    import threading
    import uuid

    from django.core.cache import cache

    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    invite_emails = request.POST.get("invite_emails", "").strip()

    if not invite_emails:
        return JsonResponse({"error": "No email addresses provided"}, status=400)

    # Parse email addresses
    email_list = _parse_email_addresses(invite_emails)

    if not email_list:
        return JsonResponse({"error": "No valid email addresses found"}, status=400)

    # Get parameters
    visibility = survey.visibility
    end_at = survey.end_at
    contact_email = request.user.email if request.user.email else None
    include_qr_code = request.POST.get("include_qr_code") == "on"

    # Generate task ID
    task_id = str(uuid.uuid4())

    # Set initial status in cache
    cache.set(
        f"email_task_{task_id}",
        {
            "status": "processing",
            "progress": 0,
            "message": f"Starting to send {len(email_list)} invitation(s)...",
            "sent_count": 0,
            "failed_count": 0,
        },
        timeout=3600,
    )

    # Start background thread
    thread = threading.Thread(
        target=_send_invites_background,
        args=(
            survey.id,
            email_list,
            visibility,
            end_at,
            contact_email,
            request.user.id,
            task_id,
            include_qr_code,
        ),
    )
    thread.start()

    return JsonResponse({"task_id": task_id, "total_emails": len(email_list)})


@login_required
@require_http_methods(["GET"])
def email_status(request: HttpRequest, slug: str, task_id: str) -> JsonResponse:
    """Poll status of an async email sending task."""
    from django.core.cache import cache

    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    status_data = cache.get(f"email_task_{task_id}")

    if not status_data:
        return JsonResponse(
            {"status": "error", "message": "Task not found or expired"}, status=404
        )

    return JsonResponse(status_data)


@login_required
@require_http_methods(["GET"])
@ratelimit(key="user", rate="100/h", block=True)
def get_qr_code(request: HttpRequest, slug: str) -> JsonResponse:
    """Generate a QR code for a survey URL.

    Security considerations:
    - Requires authentication (@login_required)
    - Requires view permission on the survey (require_can_view)
    - Rate limited to 100 requests per hour per user
    - Validates URL contains the survey slug to prevent abuse
    - Validates URL is from the same host (prevents generating QR for arbitrary URLs)
    """
    from urllib.parse import urlparse

    from checktick_app.core.qr_utils import generate_qr_code_data_uri

    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    url = request.GET.get("url")
    if not url:
        return JsonResponse({"error": "URL parameter required"}, status=400)

    # Security: Validate URL is for this survey
    if survey.slug not in url:
        return JsonResponse({"error": "Invalid URL for this survey"}, status=400)

    # Security: Validate URL is from the same host (prevent QR codes for arbitrary external URLs)
    try:
        parsed_url = urlparse(url)
        request_host = request.get_host().split(":")[0]  # Remove port if present
        url_host = parsed_url.netloc.split(":")[0] if parsed_url.netloc else ""

        # Allow if URL host matches request host, or if it's a relative URL
        if url_host and url_host != request_host:
            # Also check against SITE_URL setting for cases where host differs
            site_url = getattr(settings, "SITE_URL", "")
            if site_url:
                site_host = urlparse(site_url).netloc.split(":")[0]
                if url_host != site_host:
                    return JsonResponse(
                        {"error": "URL must be for this site"}, status=400
                    )
            else:
                return JsonResponse({"error": "URL must be for this site"}, status=400)
    except Exception:
        return JsonResponse({"error": "Invalid URL format"}, status=400)

    qr_code = generate_qr_code_data_uri(url, size=200)
    return JsonResponse({"qr_code": qr_code})


@login_required
@require_http_methods(["POST"])
def survey_publish_update(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    # Check if this is a reopen action
    action = request.POST.get("action")
    if action == "reopen":
        # Reopen a closed survey
        survey.status = Survey.Status.PUBLISHED
        survey.closed_at = None
        survey.closed_by = None
        survey.save()

        messages.success(
            request,
            "Survey has been reopened and is now accepting responses.",
        )
        return redirect("surveys:dashboard", slug=slug)

    # Parse fields
    status = request.POST.get("status") or survey.status
    visibility = request.POST.get("visibility") or survey.visibility
    start_at = request.POST.get("start_at") or None
    end_at = request.POST.get("end_at") or None
    max_responses = request.POST.get("max_responses") or None
    captcha_required = request.POST.get("captcha_required") in ("true", "on", "1", True)
    no_patient_data_ack = request.POST.get("no_patient_data_ack") in (
        "true",
        "on",
        "1",
        True,
    )

    # Coerce types
    if start_at:
        start_at = parse_datetime_aware(start_at)
    if end_at:
        end_at = parse_datetime_aware(end_at)
    if max_responses:
        try:
            max_responses = int(max_responses)
            if max_responses <= 0:
                max_responses = None
        except Exception:
            max_responses = None

    # Enforce patient-data + non-auth visibility disclaimer
    collects_patient = _survey_collects_patient_data(survey)
    if (
        visibility
        in {
            Survey.Visibility.PUBLIC,
            Survey.Visibility.UNLISTED,
            Survey.Visibility.TOKEN,
        }
        and collects_patient
    ):
        if not no_patient_data_ack and visibility != Survey.Visibility.AUTHENTICATED:
            messages.error(
                request,
                "To use public, unlisted, or tokenized visibility, confirm that no patient data is collected.",
            )
            return redirect("surveys:dashboard", slug=slug)

    # Check if encryption setup is needed
    prev_status = survey.status

    # Respondent audience (encryption planning doc §5.2): the creator must
    # confirm who fills the survey in before publishing. The call applies
    # the POSTed audience (side effect); the return is not needed here.
    _parse_respondent_audience(survey, request)
    if (
        prev_status != Survey.Status.PUBLISHED
        and status == Survey.Status.PUBLISHED
        and not survey.audience_confirmed
    ):
        messages.error(
            request,
            "Please confirm who will fill in this survey before publishing "
            "(Respondents section).",
        )
        return redirect("surveys:publish_settings", slug=slug)

    # Determine if we need to redirect to encryption setup
    # Encryption is required for every survey — responses are always
    # encrypted at rest.
    # Organization + SSO users: auto-encrypt without setup page
    # Organization + Password users: need setup if no encryption yet
    # Individual + SSO users: need to choose SSO-only vs SSO+recovery
    # Individual + Password users: need setup if no encryption yet

    is_org_member = survey.organization is not None
    is_sso_user = hasattr(request.user, "oidc")
    is_first_publish = (
        prev_status != Survey.Status.PUBLISHED and status == Survey.Status.PUBLISHED
    )
    has_encryption = survey.has_any_encryption()

    # Auto-encrypt for organization SSO users (no setup page needed)
    # Applies to ALL surveys (not just patient data surveys)
    if is_org_member and is_sso_user and is_first_publish and not has_encryption:
        # Generate a submission keypair (public key encrypts responses;
        # the private key is wrapped with the owner's OIDC identity below)
        kek = survey.setup_submission_keypair()

        # Set up OIDC encryption for automatic unlock
        try:
            survey.set_oidc_encryption(kek, request.user)
            logger.info(
                f"Added OIDC encryption for org survey {survey.slug} during publish (provider: {request.user.oidc.provider})"
            )
        except Exception as e:
            logger.error(f"Failed to add OIDC encryption: {e}")
            messages.error(
                request, "Failed to set up SSO encryption. Please try again."
            )
            return redirect("surveys:dashboard", slug=slug)

        # Set up organization encryption for admin recovery
        if survey.organization and survey.organization.encrypted_master_key:
            try:
                survey.set_org_encryption(kek, survey.organization)
                logger.info(
                    f"Added organization encryption for survey {survey.slug} during publish (org: {survey.organization.name})"
                )
            except Exception as e:
                logger.warning(f"Failed to add organization encryption: {e}")

        # Continue with publish (encryption is set up)
        provider_name = _oidc_provider_display(request)
        messages.success(
            request,
            f"Survey encrypted automatically with your {provider_name} account + organization recovery.",
        )

    # All other cases: check if encryption setup is needed
    # Redirect to setup if survey has no encryption on first publish —
    # every survey encrypts responses at rest; there is no opt-out.
    elif is_first_publish and not has_encryption:
        # Store pending publish settings in session
        request.session["pending_publish"] = {
            "slug": slug,
            "status": status,
            "visibility": visibility,
            "start_at": start_at.isoformat() if start_at else None,
            "end_at": end_at.isoformat() if end_at else None,
            "max_responses": max_responses,
            "captcha_required": captcha_required,
            "no_patient_data_ack": no_patient_data_ack,
            "allow_any_authenticated": (
                request.POST.get("allow_any_authenticated") == "on"
                if visibility == Survey.Visibility.AUTHENTICATED
                else False
            ),
            "invite_emails": "",
        }
        # Redirect to encryption setup page
        return redirect("surveys:encryption_setup", slug=slug)

    # Apply changes
    survey.status = status
    survey.visibility = visibility
    survey.start_at = start_at
    survey.end_at = end_at
    survey.max_responses = max_responses
    survey.captcha_required = captcha_required
    survey.no_patient_data_ack = no_patient_data_ack
    # On first publish, set published_at and start_at if not provided
    if (
        prev_status != Survey.Status.PUBLISHED
        and status == Survey.Status.PUBLISHED
        and not survey.published_at
    ):
        survey.published_at = timezone.now()
        # If start_at not provided, set it to now
        if not survey.start_at:
            survey.start_at = timezone.now()
    # Generate unlisted key if needed
    if survey.visibility == Survey.Visibility.UNLISTED and not survey.unlisted_key:
        survey.unlisted_key = secrets.token_urlsafe(24)
    survey.save()
    # Audit-record the creator's no-patient-data declaration on first publish.
    if prev_status != Survey.Status.PUBLISHED and status == Survey.Status.PUBLISHED:
        _audit_patient_data_declaration(survey, request.user)
    messages.success(request, "Publish settings updated.")
    return redirect("surveys:dashboard", slug=slug)


@login_required
@require_http_methods(["GET", "POST"])
def survey_encryption_setup(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Encryption setup page for users publishing surveys.

    - SSO individual users: choose between SSO-only or SSO+recovery
    - Password individual users: password + recovery phrase (traditional)
    - Organization users: should not reach this page (auto-encrypted)
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    # Check if we have pending publish settings
    pending = request.session.get("pending_publish", {})
    if pending.get("slug") != slug:
        messages.error(request, "No pending publish action found.")
        return redirect("surveys:dashboard", slug=slug)

    # Check if survey already has encryption
    if survey.has_any_encryption():
        messages.info(request, "Survey already has encryption enabled.")
        return redirect("surveys:dashboard", slug=slug)

    is_sso_user = hasattr(request.user, "oidc")
    is_org_member = survey.organization is not None

    if request.method == "POST":
        from .utils import generate_bip39_phrase

        # Generate a submission keypair: responses are encrypted with the
        # public key; the private key (kek) is wrapped with the owner's
        # chosen credentials in each branch below.
        kek = survey.setup_submission_keypair()

        # Handle SSO user choice (individual users only)
        if is_sso_user and not is_org_member:
            encryption_choice = request.POST.get("encryption_choice", "")

            if encryption_choice == "sso_only":
                # SSO-only encryption (no password/recovery phrase)
                try:
                    survey.set_oidc_encryption(kek, request.user)
                    logger.info(
                        f"Set up SSO-only encryption for survey {survey.slug} (provider: {request.user.oidc.provider})"
                    )
                except Exception as e:
                    logger.error(f"Failed to set up SSO-only encryption: {e}")
                    messages.error(
                        request, "Failed to set up SSO encryption. Please try again."
                    )
                    return render(
                        request,
                        "surveys/encryption_setup.html",
                        {
                            "survey": survey,
                            "is_sso_user": is_sso_user,
                            "is_org_member": is_org_member,
                        },
                    )

                # Apply pending publish settings and complete
                _apply_pending_publish_settings(survey, pending)
                _send_pending_invites(request, survey, pending)

                # Clear session data
                if "pending_publish" in request.session:
                    del request.session["pending_publish"]

                provider_name = _oidc_provider_display(request)
                messages.success(
                    request,
                    f"Survey published with SSO-only encryption ({provider_name}). "
                    f"Your survey will auto-unlock when you sign in.",
                )
                return redirect("surveys:dashboard", slug=slug)

            elif encryption_choice == "sso_recovery":
                # SSO + recovery phrase (belt and braces)
                recovery_words = generate_bip39_phrase(12)

                try:
                    # Set up OIDC encryption
                    survey.set_oidc_encryption(kek, request.user)
                    # Set up recovery phrase encryption (no password)
                    from .utils import create_recovery_hint, encrypt_kek_with_passphrase

                    recovery_phrase = " ".join(recovery_words)
                    survey.encrypted_kek_recovery = encrypt_kek_with_passphrase(
                        kek, recovery_phrase
                    )
                    survey.recovery_code_hint = create_recovery_hint(recovery_words)
                    survey.save(
                        update_fields=["encrypted_kek_recovery", "recovery_code_hint"]
                    )

                    logger.info(
                        f"Set up SSO+recovery encryption for survey {survey.slug} (provider: {request.user.oidc.provider})"
                    )
                except Exception as e:
                    logger.error(f"Failed to set up SSO+recovery encryption: {e}")
                    messages.error(
                        request, "Failed to set up encryption. Please try again."
                    )
                    return render(
                        request,
                        "surveys/encryption_setup.html",
                        {
                            "survey": survey,
                            "is_sso_user": is_sso_user,
                            "is_org_member": is_org_member,
                        },
                    )

                # Apply pending publish settings
                _apply_pending_publish_settings(survey, pending)
                _send_pending_invites(request, survey, pending)

                # Store recovery phrase for display
                request.session["encryption_display"] = {
                    "slug": slug,
                    "recovery_phrase": recovery_phrase,
                    "recovery_hint": survey.recovery_code_hint,
                    "is_sso_recovery": True,
                }

                # Clear pending publish settings
                if "pending_publish" in request.session:
                    del request.session["pending_publish"]

                # Redirect to recovery phrase display
                return redirect("surveys:encryption_display", slug=slug)

            else:
                messages.error(request, "Please select an encryption option.")
                return render(
                    request,
                    "surveys/encryption_setup.html",
                    {
                        "survey": survey,
                        "is_sso_user": is_sso_user,
                        "is_org_member": is_org_member,
                    },
                )

        # Handle password-based user (traditional dual encryption)
        else:
            password = request.POST.get("password", "").strip()
            password_confirm = request.POST.get("password_confirm", "").strip()

            # Validate password
            if not password:
                messages.error(request, "Password is required.")
                return render(
                    request,
                    "surveys/encryption_setup.html",
                    {
                        "survey": survey,
                        "is_sso_user": is_sso_user,
                        "is_org_member": is_org_member,
                    },
                )

            if len(password) < 12:
                messages.error(request, "Password must be at least 12 characters.")
                return render(
                    request,
                    "surveys/encryption_setup.html",
                    {
                        "survey": survey,
                        "is_sso_user": is_sso_user,
                        "is_org_member": is_org_member,
                    },
                )

            if password != password_confirm:
                messages.error(request, "Passwords do not match.")
                return render(
                    request,
                    "surveys/encryption_setup.html",
                    {
                        "survey": survey,
                        "is_sso_user": is_sso_user,
                        "is_org_member": is_org_member,
                    },
                )

            # Generate 12-word recovery phrase
            recovery_words = generate_bip39_phrase(12)

            # Set up dual encryption
            survey.set_dual_encryption(kek, password, recovery_words)

            # Also set up OIDC encryption if user has OIDC authentication (org password users)
            if is_sso_user:
                try:
                    survey.set_oidc_encryption(kek, request.user)
                    logger.info(
                        f"Added OIDC encryption for survey {survey.slug} during encryption setup (provider: {request.user.oidc.provider})"
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to add OIDC encryption to survey {survey.slug}: {e}"
                    )

            # Also set up organization encryption if survey belongs to an organization
            if survey.organization and survey.organization.encrypted_master_key:
                try:
                    survey.set_org_encryption(kek, survey.organization)
                    logger.info(
                        f"Added organization encryption for survey {survey.slug} during encryption setup (org: {survey.organization.name})"
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to add organization encryption to survey {survey.slug}: {e}"
                    )

            # Apply pending publish settings
            _apply_pending_publish_settings(survey, pending)
            _send_pending_invites(request, survey, pending)

            # Store KEK and recovery phrase in session for key display page (one-time access)
            request.session["encryption_display"] = {
                "slug": slug,
                "kek_hex": kek.hex(),
                "recovery_phrase": " ".join(recovery_words),
                "recovery_hint": survey.recovery_code_hint,
            }

            # Clear pending publish settings
            if "pending_publish" in request.session:
                del request.session["pending_publish"]

            # Redirect to key display page
            return redirect("surveys:encryption_display", slug=slug)

    # GET request: show encryption setup form
    return render(
        request,
        "surveys/encryption_setup.html",
        {
            "survey": survey,
            "is_sso_user": is_sso_user,
            "is_org_member": is_org_member,
        },
    )


def _send_pending_invites(request: HttpRequest, survey: Survey, pending: dict) -> None:
    """
    Send invitation emails that were queued before the encryption setup redirect.
    Called after _apply_pending_publish_settings in survey_encryption_setup.
    """
    import threading
    import uuid

    from django.core.cache import cache

    invite_emails = pending.get("invite_emails", "")
    if not invite_emails:
        return

    if survey.visibility not in (
        Survey.Visibility.TOKEN,
        Survey.Visibility.AUTHENTICATED,
    ):
        return

    email_list = _parse_email_addresses(invite_emails)
    if not email_list:
        return

    task_id = str(uuid.uuid4())
    cache.set(
        f"email_task_{task_id}",
        {
            "status": "processing",
            "progress": 0,
            "message": f"Starting to send {len(email_list)} invitation(s)...",
            "sent_count": 0,
            "failed_count": 0,
        },
        timeout=3600,
    )
    thread = threading.Thread(
        target=_send_invites_background,
        args=(
            survey.id,
            email_list,
            survey.visibility,
            survey.end_at,
            request.user.email if request.user.email else None,
            request.user.id,
            task_id,
            True,  # include_qr_code
        ),
    )
    thread.start()
    request.session["pending_invites"] = {
        "slug": survey.slug,
        "task_id": task_id,
        "email_count": len(email_list),
    }


def _oidc_provider_display(request: HttpRequest) -> str:
    """
    Human-readable SSO provider name for user-facing messages.

    Prefers the stored UserOIDC provider. Accounts created before provider
    detection was fixed are stored as "unknown" - the stored value must not
    be rewritten because it participates in encryption key derivation - so
    fall back to the provider chosen at login from the session.
    """
    provider = ""
    if hasattr(request.user, "oidc"):
        provider = (request.user.oidc.provider or "").strip()
    if not provider or provider == "unknown":
        provider = (request.session.get("oidc_provider") or "").strip() or provider
    if not provider or provider == "unknown":
        return "SSO"
    return {"azure": "Microsoft 365"}.get(provider, provider.title())


def _apply_pending_publish_settings(survey: Survey, pending: dict) -> None:
    """
    Helper function to apply pending publish settings to a survey.
    Used by survey_encryption_setup after encryption is configured.
    """
    # Set status to PUBLISHED (this is a publish action)
    survey.status = Survey.Status.PUBLISHED
    survey.visibility = pending.get("visibility", survey.visibility)
    start_at_str = pending.get("start_at")
    end_at_str = pending.get("end_at")
    survey.start_at = parse_datetime_aware(start_at_str)
    survey.end_at = parse_datetime_aware(end_at_str)
    survey.max_responses = pending.get("max_responses")
    survey.captcha_required = pending.get("captcha_required", False)
    survey.no_patient_data_ack = pending.get("no_patient_data_ack", False)
    survey.allow_resume = pending.get("allow_resume", True)
    survey.allow_response_redaction = pending.get("allow_response_redaction", True)

    # Restore allow_any_authenticated from pending settings
    if survey.visibility == Survey.Visibility.AUTHENTICATED:
        survey.allow_any_authenticated = pending.get("allow_any_authenticated", False)
    else:
        survey.allow_any_authenticated = False

    # Set published_at and start_at if first publish
    if survey.status == Survey.Status.PUBLISHED and not survey.published_at:
        survey.published_at = timezone.now()
        # If start_at not provided, set it to now
        if not survey.start_at:
            survey.start_at = timezone.now()

    # Generate unlisted key if needed
    if survey.visibility == Survey.Visibility.UNLISTED and not survey.unlisted_key:
        survey.unlisted_key = secrets.token_urlsafe(24)

    survey.save()


@login_required
@require_http_methods(["GET", "POST"])
def survey_encryption_display(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Display encryption key and recovery phrase once after setup.
    Keys are stored in session and cleared after viewing.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    # Check if we have encryption display data in session
    display_data = request.session.get("encryption_display", {})
    if display_data.get("slug") != slug:
        messages.error(
            request,
            "Encryption keys have already been displayed or no setup data found.",
        )
        return redirect("surveys:dashboard", slug=slug)

    # Prepare display data
    kek_hex = display_data.get("kek_hex", "")
    recovery_phrase = display_data.get("recovery_phrase", "")
    recovery_hint = display_data.get("recovery_hint", "")
    recovery_words = recovery_phrase.split() if recovery_phrase else []

    if request.method == "POST":
        # User has acknowledged viewing the keys - clear session data
        if "encryption_display" in request.session:
            del request.session["encryption_display"]
        messages.success(
            request, "Survey published successfully with encryption enabled."
        )
        return redirect("surveys:dashboard", slug=slug)

    context = {
        "survey": survey,
        "kek_hex": kek_hex,
        "recovery_phrase": recovery_phrase,
        "recovery_words": recovery_words,
        "recovery_hint": recovery_hint,
    }
    return render(request, "surveys/encryption_display.html", context)


@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="10/m", block=True)
def survey_take_resume(request: HttpRequest, resume_token: uuid.UUID) -> HttpResponse:
    """Resume a public survey via an opt-in resume token.

    This route is only meaningful for public/unlisted surveys where the
    participant has explicitly clicked "Save and come back later" and been
    issued a resume token. Authenticated and token surveys resume via their
    existing credentials (user FK / access token) and do not use this route.

    See docs/survey-progress-tracking.md §Resume Tokens.
    """
    progress = SurveyProgress.find_by_resume_token(resume_token)
    if progress is None:
        # Neutral error page — never reveal whether the token existed.
        return render(
            request,
            "surveys/resume_expired.html",
            {"status": 404},
            status=404,
        )

    survey = progress.survey
    if not survey.is_live():
        return redirect("surveys:closed", slug=survey.slug)
    if survey.visibility not in (Survey.Visibility.PUBLIC, Survey.Visibility.UNLISTED):
        # Resume tokens are only for public/unlisted surveys. An
        # authenticated/token survey should never have a resume token; if
        # we find one, treat it as expired to avoid leaking information.
        return render(
            request,
            "surveys/resume_expired.html",
            {"status": 404},
            status=404,
        )

    # Delegate to the standard submission handler, passing the progress
    # record so it doesn't create a new one.
    return _handle_participant_submission(
        request, survey, token_obj=None, progress=progress
    )


@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="10/m", block=True)
def survey_take(request: HttpRequest, slug: str) -> HttpResponse:
    """Participant-facing endpoint. Supports AUTHENTICATED and PUBLIC visibility here.
    UNLISTED and TOKEN have dedicated routes.
    """
    survey = get_object_or_404(Survey, slug=slug)
    if not survey.is_live():
        # Determine specific reason for being closed
        from django.utils import timezone

        now = timezone.now()
        if survey.status == Survey.Status.DRAFT:
            # Unpublished surveys are forbidden to participants
            return HttpResponseForbidden()
        if survey.status != Survey.Status.PUBLISHED:
            return redirect("surveys:closed", slug=slug)
        elif survey.start_at and survey.start_at > now:
            return redirect(f"/surveys/{slug}/closed/?reason=not_started")
        elif survey.end_at and now > survey.end_at:
            return redirect(f"/surveys/{slug}/closed/?reason=ended")
        elif survey.max_responses and hasattr(survey, "responses"):
            if survey.responses.count() >= survey.max_responses:
                return redirect(f"/surveys/{slug}/closed/?reason=max_responses")
        return redirect("surveys:closed", slug=slug)
    if survey.visibility == Survey.Visibility.UNLISTED:
        raise Http404()
    if survey.visibility == Survey.Visibility.TOKEN:
        # Redirect to generic info page or 404
        raise Http404()
    if (
        survey.visibility == Survey.Visibility.AUTHENTICATED
        and not request.user.is_authenticated
    ):
        # Enforce login
        messages.info(request, "Please sign in to take this survey.")
        return redirect("/accounts/login/?next=" + request.path)

    # For authenticated surveys, check invitation if not allowing any authenticated
    invitation_token = None
    if (
        survey.visibility == Survey.Visibility.AUTHENTICATED
        and request.user.is_authenticated
        and not survey.allow_any_authenticated
    ):
        # Check if user has a valid invitation
        user_email = request.user.email
        invite_filter = {
            "survey": survey,
            "for_authenticated": True,
            "note__icontains": f"Invited: {user_email}",
        }
        has_invitation = SurveyAccessToken.objects.filter(**invite_filter).exists()

        if not has_invitation:
            messages.error(
                request,
                "You do not have permission to access this survey. "
                "This survey is invitation-only.",
            )
            return redirect("surveys:closed", slug=slug)

        # Resolve an unused invitation so the submission consumes it: the
        # response links to the token and used_at/used_by are set, which is
        # how the invites dashboard tracks completion. If every invitation
        # for this email is already used, pass None — duplicate submissions
        # are still blocked by the one-response-per-user constraint.
        invitation_token = (
            SurveyAccessToken.objects.filter(**invite_filter, used_at__isnull=True)
            .order_by("-created_at")
            .first()
        )

    # If survey requires CAPTCHA for anonymous users
    if (
        request.method == "POST"
        and not request.user.is_authenticated
        and survey.captcha_required
    ):
        if not verify_captcha(request):
            messages.error(request, "CAPTCHA verification failed.")
            return redirect("surveys:take", slug=slug)

    return _handle_participant_submission(request, survey, token_obj=invitation_token)


@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="10/m", block=True)
def survey_take_unlisted(request: HttpRequest, slug: str, key: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    if (
        not survey.is_live()
        or survey.visibility != Survey.Visibility.UNLISTED
        or survey.unlisted_key != key
    ):
        # Determine specific reason if survey exists but is closed
        if (
            survey.visibility == Survey.Visibility.UNLISTED
            and survey.unlisted_key == key
        ):
            if not survey.is_live():
                from django.utils import timezone

                now = timezone.now()
                if survey.status != Survey.Status.PUBLISHED:
                    return redirect("surveys:closed", slug=slug)
                elif survey.start_at and survey.start_at > now:
                    return redirect(f"/surveys/{slug}/closed/?reason=not_started")
                elif survey.end_at and now > survey.end_at:
                    return redirect(f"/surveys/{slug}/closed/?reason=ended")
                elif survey.max_responses and hasattr(survey, "responses"):
                    if survey.responses.count() >= survey.max_responses:
                        return redirect(f"/surveys/{slug}/closed/?reason=max_responses")
        raise Http404()
    if (
        request.method == "POST"
        and not request.user.is_authenticated
        and survey.captcha_required
    ):
        if not verify_captcha(request):
            messages.error(request, "CAPTCHA verification failed.")
            return redirect("surveys:take_unlisted", slug=slug, key=key)
    return _handle_participant_submission(request, survey, token_obj=None)


@require_http_methods(["GET", "POST"])
@ratelimit(key="ip", rate="10/m", block=True)
def survey_take_token(request: HttpRequest, slug: str, token: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    if not survey.is_live() or survey.visibility != Survey.Visibility.TOKEN:
        if survey.visibility == Survey.Visibility.TOKEN and not survey.is_live():
            # Survey exists and has correct visibility but is closed
            from django.utils import timezone

            now = timezone.now()
            if survey.status != Survey.Status.PUBLISHED:
                return redirect("surveys:closed", slug=slug)
            elif survey.start_at and survey.start_at > now:
                return redirect(f"/surveys/{slug}/closed/?reason=not_started")
            elif survey.end_at and now > survey.end_at:
                return redirect(f"/surveys/{slug}/closed/?reason=ended")
            elif survey.max_responses and hasattr(survey, "responses"):
                if survey.responses.count() >= survey.max_responses:
                    return redirect(f"/surveys/{slug}/closed/?reason=max_responses")
        raise Http404()
    tok = get_object_or_404(SurveyAccessToken, survey=survey, token=token)
    if not tok.is_valid():
        # Token expired or already used - redirect to closed page
        if tok.used_at:
            return redirect(f"/surveys/{slug}/closed/?reason=token_used")
        else:
            return redirect(f"/surveys/{slug}/closed/?reason=token_expired")
    if (
        request.method == "POST"
        and not request.user.is_authenticated
        and survey.captcha_required
    ):
        if not verify_captcha(request):
            messages.error(request, "CAPTCHA verification failed.")
            return redirect("surveys:take_token", slug=slug, token=token)
    return _handle_participant_submission(request, survey, token_obj=tok)


def _render_section_menu_picker(
    request: HttpRequest, survey: Survey, progress: SurveyProgress | None
) -> HttpResponse:
    """Render the section menu picker page (see docs/survey-layouts.md step 5).

    The picker is a pre-step: the participant chooses which pickable
    sections to complete. Mandatory sections are shown as locked/included.
    On POST (action=select_sections) the selection is stored on
    SurveyProgress.selected_group_ids and the take view re-renders with
    the filtered question list.
    """
    menu = getattr(survey, "section_menu", None)
    if menu is None:
        # No config yet — create a default menu so the picker can render.
        menu = SectionMenu.objects.create(survey=survey)
    # Sync items so every survey group has a row.
    _sync_section_menu_items(menu, survey)
    items_by_group = {
        item.group_id: item for item in menu.items.select_related("group")
    }
    order_ids = _resolved_group_order_ids(survey)
    # Build a list of (group, item) in authored order, with question counts.
    from django.db.models import Count, Q as _Q

    groups_qs = survey.question_groups.annotate(
        q_count=Count("surveyquestion", filter=_Q(surveyquestion__survey=survey))
    )
    groups_map = {g.id: g for g in groups_qs}
    picker_rows = []
    for gid in order_ids:
        g = groups_map.get(gid)
        if not g:
            continue
        item = items_by_group.get(gid)
        picker_rows.append(
            {
                "group": g,
                "item": item,
                "is_mandatory": bool(item and not item.is_pickable),
                "estimated_minutes": item.estimated_minutes if item else None,
            }
        )
    mandatory_rows = [r for r in picker_rows if r["is_mandatory"]]
    pickable_rows = [r for r in picker_rows if not r["is_mandatory"]]
    intro_block = _build_intro_content(menu.intro_content)
    ctx = {
        "survey": survey,
        "menu": menu,
        "mandatory_rows": mandatory_rows,
        "pickable_rows": pickable_rows,
        "show_select_all": menu.show_select_all,
        "show_estimated_time": menu.show_estimated_time,
        "min_selected": menu.min_selected,
        "max_selected": menu.max_selected,
        "is_preview": False,
        "intro_block": intro_block,
        "show_progress": progress is not None,
        "progress_percentage": (
            progress.calculate_progress_percentage() if progress else 0
        ),
        "answered_count": progress.answered_count if progress else 0,
        "total_questions": progress.total_questions if progress else 0,
        "saved_answers": progress.partial_answers if progress else {},
        "last_saved": (
            progress.updated_at if progress and progress.answered_count > 0 else None
        ),
        # Step indicator: the picker is step 1.
        "picker_step": True,
    }
    return render(request, "surveys/section_menu_picker.html", ctx)


def _collect_matrix_section_answers(survey: Survey, post) -> dict:
    """Collect answers from POST for a matrix section view.

    Only the current section's questions are rendered in the form, so only
    those will have POST values. Reuses ``_collect_question_answer`` so the
    answer shape matches the existing submission path.
    """
    answers: dict = {}
    repeat_config = _build_repeat_config(survey)
    repeatable_qids = _repeatable_question_ids(survey, repeat_config)
    for q in survey.questions.all():
        value = _collect_question_answer(q, post, repeatable_qids)
        if value:
            answers[str(q.id)] = value
        followups = _collect_question_followups(q, post)
        if followups:
            answers[f"{q.id}_followup"] = followups
    return answers


def _build_intro_content(raw: dict | None) -> dict | None:
    """Build a landing-block context dict from an ``intro_content`` JSON field.

    Returns ``None`` if no intro content is configured. Used by the
    Section menu picker and Diary landing pages to render an optional
    landing/intro (welcome text, consent, privacy notice) above the
    layout-specific UI.
    """
    if not raw or not isinstance(raw, dict):
        return None
    from checktick_app.core.markdown_safety import render_content_block_markdown

    return {
        "heading": str(raw.get("heading", "") or ""),
        "subtitle": str(raw.get("subtitle", "") or ""),
        "html": render_content_block_markdown(raw.get("body_md", "") or ""),
        "links": raw.get("links", []) or [],
        "image_url": str(raw.get("image_url", "") or ""),
        "image_alt": str(raw.get("image_alt", "") or ""),
    }


def _parse_intro_content_form(post) -> dict | None:
    """Parse intro content fields from a POST form into a dict (or None).

    Fields: intro_enabled (checkbox), intro_heading, intro_subtitle,
    intro_body_md, intro_image_url, intro_image_alt,
    intro_link_label_N / intro_link_url_N pairs.

    Link URLs are sanitised via ``sanitise_link_url`` (same as content
    block questions) so ``javascript:`` and other dangerous schemes never
    reach the rendered page. Image URLs must be relative paths (starting
    with ``/``) or use ``http``/``https`` — this prevents ``data:`` URI
    phishing and ``javascript:`` injection.
    """
    from checktick_app.core.markdown_safety import sanitise_link_url

    if not post.get("intro_enabled"):
        return None
    links: list[dict[str, str]] = []
    link_labels = post.getlist("intro_link_labels")
    link_urls = post.getlist("intro_link_urls")
    for i, label in enumerate(link_labels):
        url = link_urls[i] if i < len(link_urls) else ""
        label = (label or "").strip()
        url = sanitise_link_url((url or "").strip())
        if label and url:
            links.append({"label": label, "url": url})
    # Image URL: must be a relative path (e.g. /media/...) or an
    # http/https URL. Reject data:, javascript:, and other schemes.
    raw_image_url = (post.get("intro_image_url", "") or "").strip()
    image_url = ""
    if raw_image_url:
        if raw_image_url.startswith("/"):
            image_url = raw_image_url
        else:
            image_url = sanitise_link_url(raw_image_url)
    content: dict = {
        "heading": (post.get("intro_heading", "") or "").strip(),
        "subtitle": (post.get("intro_subtitle", "") or "").strip(),
        "body_md": (post.get("intro_body_md", "") or "").strip(),
        "links": links,
        "image_url": image_url,
        "image_alt": (post.get("intro_image_alt", "") or "").strip(),
    }
    # Return None if completely empty.
    if not any(content.values()):
        return None
    return content


def _render_matrix_landing(
    request: HttpRequest, survey: Survey, progress: SurveyProgress
) -> HttpResponse:
    """Render the matrix landing page (cards with completion indicators).

    See docs/survey-layouts-technical.md §Matrix (free navigation) layout
    §Runtime hook. Each section is a card showing its state (complete /
    in_progress / not_started) and a link to open that section. A final
    "Submit survey" button is shown when all sections are complete.
    """
    menu = getattr(survey, "matrix_menu", None)
    if menu is None:
        menu = MatrixMenu.objects.create(survey=survey)
    group_ids = _resolved_group_order_ids(survey)
    cards = _matrix_card_states(progress, survey.id, group_ids)
    # Attach the QuestionGroup objects for template rendering.
    groups_map = {g.id: g for g in survey.question_groups.all()}
    for card in cards:
        card["group"] = groups_map.get(card["group_id"])
    all_complete = _matrix_all_complete(progress, survey.id, group_ids)
    # Content block landing: if the first question in the first group (by
    # authored order) is a content_block, render it above the cards as a
    # landing header. See docs/survey-layouts-technical.md §Content blocks.
    landing_block = None
    if group_ids:
        first_group_questions = SurveyQuestion.objects.filter(
            survey_id=survey.id, group_id=group_ids[0]
        ).order_by("order", "id")[:1]
        for q in first_group_questions:
            if q.type == SurveyQuestion.Types.CONTENT_BLOCK:
                from checktick_app.core.markdown_safety import (
                    render_content_block_markdown,
                )

                opts = q.options if isinstance(q.options, dict) else {}
                landing_block = {
                    "text": q.text,
                    "heading": opts.get("heading", ""),
                    "subtitle": opts.get("subtitle", ""),
                    "html": render_content_block_markdown(opts.get("body_md", "")),
                    "links": opts.get("links", []),
                }
            break
    ctx = {
        "survey": survey,
        "matrix_menu": menu,
        "matrix_cards": cards,
        "all_sections_complete": all_complete,
        "landing_block": landing_block,
        "is_preview": False,
        # Progress tracking
        "show_progress": progress is not None,
        "progress_percentage": (
            progress.calculate_progress_percentage() if progress else 0
        ),
        "answered_count": progress.answered_count if progress else 0,
        "total_questions": progress.total_questions if progress else 0,
        "saved_answers": progress.partial_answers if progress else {},
        "last_saved": (
            progress.updated_at if progress and progress.answered_count > 0 else None
        ),
    }
    return render(request, "surveys/matrix_landing.html", ctx)


def _matrix_final_submit(
    request: HttpRequest,
    survey: Survey,
    token_obj: SurveyAccessToken | None,
    progress: SurveyProgress,
) -> HttpResponse:
    """Handle the final ``submit_survey`` action for a matrix survey.

    Re-validates all required questions across all sections (hard gate —
    ``completed_group_ids`` is a soft indicator and can lie if the participant
    edited a section after marking it complete). Builds the SurveyResponse
    from ``progress.partial_answers`` (accumulated across section visits)
    plus demographics/professional from POST.
    """
    # Merge any pending answers from the current POST (the landing page's
    # submit form may include demographics/professional fields).
    answers = dict(progress.partial_answers or {})
    # Collect demographics from POST (same as the existing submission path).
    patient_group, demographics_fields = _get_patient_group_and_fields(survey)
    demo = {}
    for field in demographics_fields:
        val = request.POST.get(field)
        if val:
            demo[field] = val
    demo = _enrich_demographics_with_imd(demo, patient_group)
    # Collect professional details from POST.
    _prof_group, professional_fields, professional_ods = (
        _get_professional_group_and_fields(survey)
    )
    professional_payload = {}
    for field in professional_fields:
        val = request.POST.get(f"prof_{field}")
        if val:
            professional_payload[field] = val
        if professional_ods.get(field):
            ods_val = request.POST.get(f"prof_{field}_ods")
            if ods_val:
                professional_payload[f"{field}_ods"] = ods_val
    # Hard gate: re-validate all required questions across all sections.
    group_ids = _resolved_group_order_ids(survey)
    missing_sections: list[str] = []
    groups_map = {g.id: g for g in survey.question_groups.all()}
    for gid in group_ids:
        missing = _matrix_missing_required(answers, survey.id, gid)
        if missing:
            gname = groups_map.get(gid)
            missing_sections.append(gname.name if gname else f"Section {gid}")
    if missing_sections:
        messages.error(
            request,
            _(
                "Some sections still have unanswered required questions: "
                "%(sections)s. Please complete them before submitting."
            )
            % {"sections": ", ".join(missing_sections)},
        )
        return redirect(reverse("surveys:take", kwargs={"slug": survey.slug}))
    # Validate repeat min_count on final submission.
    repeat_config = _build_repeat_config(survey)
    min_errors = _validate_repeat_min_counts(survey, answers, repeat_config)
    if min_errors:
        for msg in min_errors:
            messages.error(request, msg)
        return redirect(reverse("surveys:take", kwargs={"slug": survey.slug}))
    # Validate date/time/datetime answers.
    datetime_errors = _validate_text_format_answers(survey, answers)
    if datetime_errors:
        for msg in datetime_errors:
            messages.error(request, msg)
        return redirect(reverse("surveys:take", kwargs={"slug": survey.slug}))
    # Build the SurveyResponse from accumulated answers.
    resp = SurveyResponse(
        survey=survey,
        answers={
            **answers,
            **({"professional": professional_payload} if professional_payload else {}),
        },
        submitted_by=request.user if request.user.is_authenticated else None,
        access_token=token_obj if token_obj else None,
    )
    if survey.has_submission_keypair() and survey.status != Survey.Status.DRAFT:
        resp.store_submission(
            bytes(survey.submission_public_key),
            resp.answers,
            demo or None,
        )
    elif demo:
        survey_key = get_survey_key_from_session(request, survey.slug)
        if survey_key:
            resp.store_demographics(survey_key, demo)
    try:
        resp.save()
    except Exception:
        messages.error(request, "You have already submitted this survey.")
        return redirect("surveys:take", slug=survey.slug)
    # Mark token as used.
    if token_obj:
        token_obj.used_at = timezone.now()
        if request.user.is_authenticated:
            token_obj.used_by = request.user
        token_obj.save(update_fields=["used_at", "used_by"])
    # Mark progress as completed.
    progress.mark_completed()
    # Store the receipt token in session for the one-time thank-you
    # display. Anonymous responses (public/unlisted) get a token when the
    # creator enabled redaction at publication; pseudonymous ones always
    # do (issue #376).
    token = resp.generate_receipt_token()
    if token:
        request.session[f"receipt_token_{survey.slug}"] = str(token)
    _stash_category_snapshot(request, survey, progress)
    messages.success(request, "Thank you for your response.")
    return redirect("surveys:thank_you", slug=survey.slug)


def _diary_anchor(menu: DiaryMenu, progress: SurveyProgress, survey: Survey):
    """Return the anchor datetime for diary window calculations.

    For the ``enrolment`` anchor, uses ``progress.diary_enrolled_at``
    (set on first access), falling back to ``progress.created_at``. For
    the ``survey_open`` anchor, uses ``survey.start_at``.
    """
    if menu.anchor == DiaryMenu.Anchor.SURVEY_OPEN:
        return survey.start_at
    return progress.diary_enrolled_at or progress.created_at


def _render_diary_landing(
    request: HttpRequest,
    survey: Survey,
    progress: SurveyProgress,
    menu: DiaryMenu,
    anchor,
    now,
) -> HttpResponse:
    """Render the diary landing page showing the current window + compliance.

    See docs/diary-ema-implementation-plan.md §5 Runtime hook. The landing
    page shows the current window's status (open / next opens at …), the
    participant's compliance summary, and a "Start this entry" button if a
    window is open.
    """
    current = _diary_current_window(
        menu,
        anchor=anchor,
        now=now,
        grace_minutes=menu.grace_minutes,
    )
    nxt = _diary_next_window(menu, anchor=anchor, now=now)
    entries = list(progress.diary_entries.filter(menu=menu).order_by("order", "id"))
    compliance = _diary_compliance(menu, entries, anchor=anchor, now=now)
    intro_block = _build_intro_content(menu.intro_content)
    ctx = {
        "survey": survey,
        "diary_menu": menu,
        "current_window": current,
        "next_window": nxt,
        "compliance": compliance,
        "entries": entries,
        "is_preview": False,
        "show_progress": menu.show_progress,
        "intro_block": intro_block,
    }
    return render(request, "surveys/diary_landing.html", ctx)


def _render_diary_waiting(
    request: HttpRequest,
    survey: Survey,
    progress: SurveyProgress,
    menu: DiaryMenu,
    anchor,
    now,
) -> HttpResponse:
    """Render the diary landing page when no window is currently open.

    Same template as the landing page, but ``current_window`` is None so
    the template shows "next entry opens at …" instead of a start button.
    """
    return _render_diary_landing(request, survey, progress, menu, anchor, now)


def _diary_submit_entry(
    request: HttpRequest,
    survey: Survey,
    token_obj: SurveyAccessToken | None,
    progress: SurveyProgress,
    menu: DiaryMenu,
    anchor,
    now,
) -> HttpResponse:
    """Handle the ``submit_entry`` action for a diary survey.

    Validates required questions, builds the SurveyResponse, marks the
    DiaryEntry.submitted_at, and marks progress as completed for this
    entry. Mirrors ``_matrix_final_submit`` but for a single diary entry.
    """
    # Ensure a DiaryEntry exists for the current window.
    entry = _diary_ensure_entry(menu, progress, now=now, anchor=anchor)
    if entry is None or entry.is_missed:
        messages.error(
            request,
            _("No diary window is currently open for submission."),
        )
        return redirect(reverse("surveys:take", kwargs={"slug": survey.slug}))
    # Collect answers from POST (same as the standard submission path).
    answers = {}
    repeat_config = _build_repeat_config(survey)
    repeatable_qids = _repeatable_question_ids(survey, repeat_config)
    for q in survey.questions.all():
        value = _collect_question_answer(q, request.POST, repeatable_qids)
        if value:
            answers[str(q.id)] = value
        followups = _collect_question_followups(q, request.POST)
        if followups:
            answers[f"{q.id}_followup"] = followups
    # Validate required questions across the full group set.
    group_ids = _resolved_group_order_ids(survey)
    missing_sections: list[str] = []
    groups_map = {g.id: g for g in survey.question_groups.all()}
    for gid in group_ids:
        missing = _matrix_missing_required(answers, survey.id, gid)
        if missing:
            gname = groups_map.get(gid)
            missing_sections.append(gname.name if gname else f"Section {gid}")
    if missing_sections:
        messages.error(
            request,
            _(
                "Some sections still have unanswered required questions: "
                "%(sections)s. Please complete them before submitting."
            )
            % {"sections": ", ".join(missing_sections)},
        )
        return redirect(
            reverse("surveys:take", kwargs={"slug": survey.slug}) + "?entry=1"
        )
    # Validate repeat min_count on final submission.
    min_errors = _validate_repeat_min_counts(survey, answers, repeat_config)
    if min_errors:
        for msg in min_errors:
            messages.error(request, msg)
        return redirect(
            reverse("surveys:take", kwargs={"slug": survey.slug}) + "?entry=1"
        )
    # Validate date/time/datetime answers.
    datetime_errors = _validate_text_format_answers(survey, answers)
    if datetime_errors:
        for msg in datetime_errors:
            messages.error(request, msg)
        return redirect(
            reverse("surveys:take", kwargs={"slug": survey.slug}) + "?entry=1"
        )
    # Build the SurveyResponse.
    patient_group, demographics_fields = _get_patient_group_and_fields(survey)
    demo = {}
    for field in demographics_fields:
        val = request.POST.get(field)
        if val:
            demo[field] = val
    demo = _enrich_demographics_with_imd(demo, patient_group)
    _prof_group, professional_fields, professional_ods = (
        _get_professional_group_and_fields(survey)
    )
    professional_payload = {}
    for field in professional_fields:
        val = request.POST.get(f"prof_{field}")
        if val:
            professional_payload[field] = val
        if professional_ods.get(field):
            ods_val = request.POST.get(f"prof_{field}_ods")
            if ods_val:
                professional_payload[f"{field}_ods"] = ods_val
    resp = SurveyResponse(
        survey=survey,
        answers={
            **answers,
            **({"professional": professional_payload} if professional_payload else {}),
        },
        submitted_by=request.user if request.user.is_authenticated else None,
        access_token=token_obj if token_obj else None,
    )
    if survey.has_submission_keypair() and survey.status != Survey.Status.DRAFT:
        resp.store_submission(
            bytes(survey.submission_public_key),
            resp.answers,
            demo or None,
        )
    elif demo:
        survey_key = get_survey_key_from_session(request, survey.slug)
        if survey_key:
            resp.store_demographics(survey_key, demo)
    try:
        resp.save()
    except Exception:
        messages.error(request, "You have already submitted this survey.")
        return redirect("surveys:take", slug=survey.slug)
    # Mark the DiaryEntry as submitted.
    entry.submitted_at = now
    entry.save(update_fields=["submitted_at"])
    # Mark token as used.
    if token_obj:
        token_obj.used_at = now
        if request.user.is_authenticated:
            token_obj.used_by = request.user
        token_obj.save(update_fields=["used_at", "used_by"])
    # Mark progress as completed for this entry.
    progress.mark_completed()
    # Store the receipt token in session for the one-time thank-you
    # display (issue #376 — see _matrix_final_submit).
    token = resp.generate_receipt_token()
    if token:
        request.session[f"receipt_token_{survey.slug}"] = str(token)
    _stash_category_snapshot(request, survey, progress)
    messages.success(request, _("Thank you for your diary entry."))
    return redirect("surveys:thank_you", slug=survey.slug)


def _get_or_create_session_progress(
    request: HttpRequest, survey: Survey
) -> SurveyProgress:
    """
    Get or create the session-keyed SurveyProgress row used as an anonymous
    participant's throwaway progress record (matrix completion tracking,
    section-menu picker selections, save-resume).

    Reuses the existing row on repeat requests: the
    one_progress_per_session_per_survey unique constraint means a bare
    create() raises IntegrityError whenever the same session hits the
    picker or matrix landing page a second time. get_or_create also
    recovers from the concurrent-request create race.
    """
    from datetime import timedelta

    if not request.session.session_key:
        request.session.create()
    progress, _created = SurveyProgress.objects.get_or_create(
        survey=survey,
        session_key=request.session.session_key,
        defaults={
            "user": request.user if request.user.is_authenticated else None,
            "total_questions": survey.questions.count(),
            "expires_at": timezone.now() + timedelta(days=30),
        },
    )
    return progress


def _handle_participant_submission(
    request: HttpRequest,
    survey: Survey,
    token_obj: SurveyAccessToken | None,
    progress: SurveyProgress | None = None,
) -> HttpResponse:
    # Block survey owner from taking their own survey
    if request.user.is_authenticated and survey.owner_id == request.user.id:
        messages.info(
            request,
            "You cannot submit responses to your own survey. Use Preview to test the survey.",
        )
        return redirect("surveys:dashboard", slug=survey.slug)

    # Disallow collecting patient data on non-authenticated visibilities unless explicitly acknowledged at publish.
    collects_patient = _survey_collects_patient_data(survey)
    if (
        collects_patient
        and survey.visibility != Survey.Visibility.AUTHENTICATED
        and not survey.no_patient_data_ack
    ):
        messages.error(
            request,
            "This survey cannot be taken without authentication due to patient data.",
        )
        raise Http404()

    # Get or create progress record (or use the one passed in from the
    # resume route)
    if progress is None:
        progress, _created = _get_or_create_progress(request, survey, token_obj)

    # Matrix layout requires a progress row for server-side completion
    # tracking (completed_group_ids). For public/unlisted surveys without
    # a credential, _get_or_create_progress returns None — create a
    # session-based row so matrix can track section states. This mirrors
    # the section_menu picker's throwaway progress row handling.
    if progress is None and survey.layout == Survey.Layout.MATRIX:
        progress = _get_or_create_session_progress(request, survey)

    # Section menu picker submission (see docs/survey-layouts.md step 5).
    # The picker is a pre-step: the participant's chosen group IDs (plus
    # mandatory ones) are stored on SurveyProgress.selected_group_ids, then
    # the take view re-renders with the filtered question list.
    if (
        request.method == "POST"
        and request.POST.get("action") == "select_sections"
        and survey.layout == Survey.Layout.SECTION_MENU
    ):
        if progress is None:
            # Public/unlisted without a credential: use the throwaway
            # session-keyed progress row to hold the selection. Reuses the
            # existing row on repeat submissions (see
            # _get_or_create_session_progress) instead of crashing on the
            # one_progress_per_session_per_survey constraint.
            progress = _get_or_create_session_progress(request, survey)
        chosen_raw = request.POST.getlist("selected_groups")
        chosen_ids = {int(x) for x in chosen_raw if str(x).isdigit()}
        # Union with mandatory sections from the SectionMenu config.
        mandatory_ids: set[int] = set()
        menu = getattr(survey, "section_menu", None)
        if menu is not None:
            mandatory_ids = set(
                menu.items.filter(is_pickable=False).values_list("group_id", flat=True)
            )
        # Only keep IDs that are actually in this survey.
        survey_group_ids = set(survey.question_groups.values_list("id", flat=True))
        final_ids = (chosen_ids | mandatory_ids) & survey_group_ids
        # Validate min/max against the menu config (pickable only).
        pickable_chosen = chosen_ids & {
            item.group_id for item in (menu.items.all() if menu else [])
        }
        if menu is not None:
            min_sel = menu.min_selected or 0
            if len(pickable_chosen) < min_sel:
                messages.error(
                    request,
                    _("Select at least %(n)d section(s).") % {"n": min_sel},
                )
                return _safe_participant_redirect(request, survey)
            if menu.max_selected and len(pickable_chosen) > menu.max_selected:
                messages.error(
                    request,
                    _("Select at most %(n)d section(s).") % {"n": menu.max_selected},
                )
                return _safe_participant_redirect(request, survey)
        # Order the final selection by the resolved group order (authored)
        # unless the menu says participant order — in which case keep the
        # participant's tick order, with mandatory sections first in authored
        # order.
        if menu is not None and menu.order_mode == SectionMenu.OrderMode.PARTICIPANT:
            # Preserve tick order for pickable; mandatory first in authored order.
            authored = _resolved_group_order_ids(survey)
            mandatory_ordered = [gid for gid in authored if gid in mandatory_ids]
            pickable_ordered = [
                int(x) for x in chosen_raw if str(x).isdigit() and int(x) in chosen_ids
            ]
            ordered_ids = mandatory_ordered + pickable_ordered
        else:
            ordered_ids = _resolved_group_order_ids(survey, list(final_ids))
        progress.selected_group_ids = ordered_ids
        progress.save(update_fields=["selected_group_ids"])
        messages.success(request, _("Sections selected. Let's begin."))
        return _safe_participant_redirect(request, survey)

    # Section menu: 'change_sections' clears the selection so the picker
    # re-renders on the next GET. The participant re-picks.
    if (
        request.method == "POST"
        and request.POST.get("action") == "change_sections"
        and survey.layout == Survey.Layout.SECTION_MENU
        and progress is not None
    ):
        progress.selected_group_ids = []
        progress.save(update_fields=["selected_group_ids"])
        return _safe_participant_redirect(request, survey)

    # Matrix layout: 'complete_section' validates one section's required
    # questions, saves the draft, marks it complete on
    # SurveyProgress.completed_group_ids, and redirects to the landing page.
    # See docs/survey-layouts-technical.md §Matrix (free navigation) layout
    # §Runtime hook.
    if (
        request.method == "POST"
        and request.POST.get("action") == "complete_section"
        and survey.layout == Survey.Layout.MATRIX
        and progress is not None
    ):
        section_id_raw = request.POST.get("section_id", "")
        if not section_id_raw.isdigit():
            messages.error(request, _("Invalid section."))
            return _safe_participant_redirect(request, survey)
        section_id = int(section_id_raw)
        # Collect answers from POST (only this section's questions are rendered).
        answers = _collect_matrix_section_answers(survey, request.POST)
        progress.partial_answers.update(answers)
        progress.answered_count = len(
            [v for v in progress.partial_answers.values() if v]
        )
        progress.last_question_answered_at = timezone.now()
        # Validate required questions in this section.
        missing = _matrix_missing_required(
            progress.partial_answers, survey.id, section_id
        )
        if missing:
            progress.save(
                update_fields=[
                    "partial_answers",
                    "answered_count",
                    "last_question_answered_at",
                ]
            )
            messages.error(
                request,
                _(
                    "Please answer all required questions in this section "
                    "before marking it complete."
                ),
            )
            # Redirect back to the same section.
            return redirect(
                reverse("surveys:take", kwargs={"slug": survey.slug})
                + f"?section={section_id}"
            )
        _matrix_add_completed(progress, section_id)
        progress.save(
            update_fields=[
                "partial_answers",
                "answered_count",
                "last_question_answered_at",
                "completed_group_ids",
            ]
        )
        messages.success(request, _("Section marked complete."))
        return redirect(reverse("surveys:take", kwargs={"slug": survey.slug}))

    # Matrix layout: 'submit_survey' is the final whole-survey submission.
    # Re-validates all required questions across all sections (hard gate —
    # completed_group_ids is a soft indicator and can lie if the participant
    # edited a section after marking it complete). Builds the SurveyResponse
    # from progress.partial_answers (accumulated across section visits) plus
    # demographics/professional from POST.
    if (
        request.method == "POST"
        and request.POST.get("action") == "submit_survey"
        and survey.layout == Survey.Layout.MATRIX
        and progress is not None
    ):
        return _matrix_final_submit(request, survey, token_obj, progress)

    # Diary layout: 'submit_entry' is the diary entry submission. Validates
    # required questions, builds the SurveyResponse, marks the DiaryEntry as
    # submitted, and marks progress as completed. See
    # docs/diary-ema-implementation-plan.md §5 Runtime hook.
    if (
        request.method == "POST"
        and request.POST.get("action") == "submit_entry"
        and survey.layout == Survey.Layout.DIARY
        and progress is not None
    ):
        menu = getattr(survey, "diary_menu", None)
        if menu is None:
            messages.error(
                request,
                _(
                    "This survey is configured as a diary / EMA survey "
                    "but has no schedule set up. Please contact the survey author."
                ),
            )
            return redirect("surveys:detail", slug=survey.slug)
        now = timezone.now()
        if (
            menu.anchor == DiaryMenu.Anchor.ENROLMENT
            and progress.diary_enrolled_at is None
        ):
            progress.diary_enrolled_at = now
            progress.save(update_fields=["diary_enrolled_at"])
        anchor = _diary_anchor(menu, progress, survey)
        return _diary_submit_entry(
            request, survey, token_obj, progress, menu, anchor, now
        )

    if request.method == "POST":
        # Check if this is a draft save (AJAX request)
        is_draft = request.POST.get("action") == "save_draft"
        is_ajax = request.headers.get("X-Requested-With") == "XMLHttpRequest"

        # Prevent duplicate submission for tokenized link
        if token_obj and SurveyResponse.objects.filter(access_token=token_obj).exists():
            return redirect(f"/surveys/{survey.slug}/closed/?reason=token_used")

        answers = {}
        repeat_config = _build_repeat_config(survey)
        repeatable_qids = _repeatable_question_ids(survey, repeat_config)
        for q in survey.questions.all():
            value = _collect_question_answer(q, request.POST, repeatable_qids)
            # Only save non-empty answers for draft
            if value or not is_draft:
                answers[str(q.id)] = value
            followups = _collect_question_followups(q, request.POST)
            if followups:
                answers[f"{q.id}_followup"] = followups

        # If this is a draft save, update progress and return JSON
        if is_draft and is_ajax:
            if progress is None:
                # Server-side progress is disabled for this survey
                # (public/unlisted without credential, or allow_resume=False).
                # Client-side localStorage handles crash recovery.
                return JsonResponse(
                    {
                        "success": True,
                        "progress": {
                            "percentage": 0,
                            "answered": 0,
                            "total": survey.questions.count(),
                        },
                        "server_save_disabled": True,
                    }
                )
            progress.update_progress(answers)
            # Matrix: editing a completed section un-marks it so the landing
            # page shows "in progress" again (see docs/survey-layouts-
            # technical.md §Matrix (free navigation) layout §Save and resume).
            if survey.layout == Survey.Layout.MATRIX:
                section_id_raw = request.POST.get("section_id", "")
                if section_id_raw.isdigit():
                    _matrix_remove_completed(progress, int(section_id_raw))
                    progress.save(update_fields=["completed_group_ids"])
            return JsonResponse(
                {
                    "success": True,
                    "progress": {
                        "percentage": progress.calculate_progress_percentage(),
                        "answered": progress.answered_count,
                        "total": progress.total_questions,
                    },
                }
            )

        # "Save and come back later" — explicit opt-in to server-side
        # progress for public/unlisted surveys. Creates a SurveyProgress
        # row with a resume token and returns the resume URL. See
        # docs/survey-progress-tracking.md §Resume Tokens.
        is_save_resume = request.POST.get("action") == "save_resume"
        if is_save_resume and is_ajax:
            if not survey.allow_resume:
                return JsonResponse(
                    {"success": False, "error": "Resume is disabled for this survey."},
                    status=403,
                )
            # For public/unlisted surveys, create a progress row with a
            # resume token if one doesn't exist yet. For authenticated/token
            # surveys, the existing progress row is reused (resume is
            # automatic via the user FK / access token).
            if progress is None:
                # Check for an existing row by session_key (public surveys)
                # before creating a new one, so a second "save and come back
                # later" reuses the same resume token.
                if not request.session.session_key:
                    request.session.create()

                existing = SurveyProgress.objects.filter(
                    survey=survey,
                    session_key=request.session.session_key,
                    status=SurveyProgress.Status.IN_PROGRESS,
                ).first()
                if request.user.is_authenticated:
                    existing = (
                        existing
                        or SurveyProgress.objects.filter(
                            survey=survey,
                            user=request.user,
                            status=SurveyProgress.Status.IN_PROGRESS,
                        ).first()
                    )

                if existing:
                    progress = existing
                else:
                    # No in-progress row, but a completed/abandoned row may
                    # already occupy the session's unique slot — reuse it
                    # instead of failing the insert.
                    progress = _get_or_create_session_progress(request, survey)
            progress.update_progress(answers)
            resume_url = request.build_absolute_uri(
                reverse(
                    "surveys:take_resume",
                    kwargs={"resume_token": progress.resume_token},
                )
            )
            return JsonResponse(
                {
                    "success": True,
                    "resume_url": resume_url,
                    "resume_token": str(progress.resume_token),
                }
            )

        # "Email token" — send a resume or opt-out token link to the
        # participant's email address. The address is NOT stored server-
        # side (see docs/survey-progress-tracking.md §Email Delivery).
        is_email_token = request.POST.get("action") == "email_token"
        if is_email_token and is_ajax:
            email_address = request.POST.get("email", "").strip()
            token_type = request.POST.get("token_type", "resume")
            if not email_address or "@" not in email_address:
                return JsonResponse(
                    {"success": False, "error": "A valid email address is required."},
                    status=400,
                )
            if token_type not in ("resume", "opt_out"):
                return JsonResponse(
                    {"success": False, "error": "Invalid token type."}, status=400
                )

            # Build the token URL. For resume tokens, look up the progress
            # row. For opt-out tokens, the receipt token is in the session
            # (set on submit). Either way, we send the URL and do not store
            # the email address.
            if token_type == "resume":
                # Look up the progress row by session_key (public surveys
                # don't auto-create a progress row, so _get_or_create_progress
                # returned None). The participant must have already clicked
                # "save and come back later" to have a resume token.
                if progress is None or progress.resume_token is None:
                    if not request.session.session_key:
                        request.session.create()
                    session_key = request.session.session_key
                    progress = SurveyProgress.objects.filter(
                        survey=survey,
                        session_key=session_key,
                        status=SurveyProgress.Status.IN_PROGRESS,
                        resume_token__isnull=False,
                    ).first()
                if progress is None or progress.resume_token is None:
                    return JsonResponse(
                        {"success": False, "error": "No resume token available."},
                        status=400,
                    )
                token_url = request.build_absolute_uri(
                    reverse(
                        "surveys:take_resume",
                        kwargs={"resume_token": progress.resume_token},
                    )
                )
            else:  # opt_out
                # The token comes from the POST body (the thank-you page
                # passes the displayed token value — the session no longer
                # holds it because the one-time display pops it on first
                # view), falling back to the session for compatibility.
                receipt_token = request.POST.get(
                    "token", ""
                ).strip() or request.session.get(f"receipt_token_{survey.slug}")
                if (
                    not receipt_token
                    or not SurveyResponse.objects.filter(
                        survey=survey, receipt_token=receipt_token
                    ).exists()
                ):
                    return JsonResponse(
                        {"success": False, "error": "No redaction token available."},
                        status=400,
                    )
                # The opt-out token is the receipt token itself; the URL is
                # the thank-you page with the token pre-filled (the participant
                # uses the token value to request deletion via DSR).
                token_url = request.build_absolute_uri(
                    reverse("surveys:thank_you", kwargs={"slug": survey.slug})
                )
                token_url += f"?token={receipt_token}"

            from checktick_app.core.email_utils import send_token_email

            sent = send_token_email(
                to_email=email_address,
                survey_name=survey.name,
                token_url=token_url,
                token_type=token_type,
            )
            # Log only the fact that an email was sent — never the address.
            logger.info(
                "Token email sent",
                extra={
                    "survey_id": survey.id,
                    "token_type": token_type,
                    "sent": sent,
                },
            )
            return JsonResponse({"success": sent})

        # Validate repeat min_count on final submission (not drafts).
        min_errors = _validate_repeat_min_counts(survey, answers, repeat_config)
        if min_errors:
            for msg in min_errors:
                messages.error(request, msg)
            # Redirect back to the same participant-facing URL (validated;
            # see _safe_participant_redirect).
            return _safe_participant_redirect(request, survey)

        # Validate required option follow-ups (GMC 360): a follow-up
        # marked required must be answered when its option was selected.
        followup_errors = _validate_required_followups(survey, answers)
        if followup_errors:
            for msg in followup_errors:
                messages.error(request, msg)
            return _safe_participant_redirect(request, survey)

        # Validate date/time/datetime answers (parseable + within range).
        datetime_errors = _validate_text_format_answers(survey, answers)
        if datetime_errors:
            for msg in datetime_errors:
                messages.error(request, msg)
            return _safe_participant_redirect(request, survey)

        # Professional details (non-encrypted)
        _prof_group, professional_fields, professional_ods = (
            _get_professional_group_and_fields(survey)
        )
        professional_payload = {}
        for field in professional_fields:
            val = request.POST.get(f"prof_{field}")
            if val:
                professional_payload[field] = val
            if professional_ods.get(field):
                ods_val = request.POST.get(f"prof_{field}_ods")
                if ods_val:
                    professional_payload[f"{field}_ods"] = ods_val

        resp = SurveyResponse(
            survey=survey,
            answers={
                **answers,
                **(
                    {"professional": professional_payload}
                    if professional_payload
                    else {}
                ),
            },
            submitted_by=request.user if request.user.is_authenticated else None,
            access_token=token_obj if token_obj else None,
        )
        # Demographics: collect if authenticated and key in session
        patient_group, demographics_fields = _get_patient_group_and_fields(survey)
        demo = {}
        for field in demographics_fields:
            val = request.POST.get(field)
            if val:
                demo[field] = val
        # Enrich with IMD data if enabled and postcode is present
        demo = _enrich_demographics_with_imd(demo, patient_group)
        if survey.has_submission_keypair() and survey.status != Survey.Status.DRAFT:
            # Public-key submission encryption: no key material needed from
            # the participant; decryption requires the owner's unlock.
            resp.store_submission(
                bytes(survey.submission_public_key),
                resp.answers,
                demo or None,
            )
        elif demo:
            # Legacy path: demographics-only encryption when the owner has
            # unlocked this survey in the current session.
            survey_key = get_survey_key_from_session(request, survey.slug)
            if survey_key:
                resp.store_demographics(survey_key, demo)

        try:
            resp.save()
        except Exception:
            messages.error(request, "You have already submitted this survey.")
            return redirect("surveys:take", slug=survey.slug)

        # Mark token as used
        if token_obj:
            token_obj.used_at = timezone.now()
            if request.user.is_authenticated:
                token_obj.used_by = request.user
            token_obj.save(update_fields=["used_at", "used_by"])

        # Mark progress as completed (replaces the previous delete-on-submit
        # behaviour — the row is kept for audit then swept by the retention
        # job). The resume token is invalidated by mark_completed().
        if progress:
            progress.mark_completed()

        # Store the receipt token in session for the one-time thank-you
        # display. Anonymous responses (public/unlisted) get a token when
        # the creator enabled redaction at publication; pseudonymous ones
        # always do (issue #376: the token is shown to every participant
        # of a redaction-enabled survey — no opt-in step).
        token = resp.generate_receipt_token()
        if token:
            request.session[f"receipt_token_{survey.slug}"] = str(token)
        # One-time category echo on the thank-you page (issue #349
        # decision 4).
        _stash_category_snapshot(request, survey, progress)

        messages.success(request, "Thank you for your response.")
        # Redirect to thank-you page
        return redirect("surveys:thank_you", slug=survey.slug)

    # GET: render using existing detail template
    # RCT arm assignment (see docs/survey-layouts-technical.md §Randomised
    # (RCT) layout §Runtime hook). When the survey uses the rct layout and
    # the participant has not yet been assigned an arm (assigned_arm is
    # None), ensure a RandomisedMenu, assign an arm via
    # _assign_arm_for_progress, resolve selected_group_ids from the arm's
    # groups (ordered by _resolved_group_order_ids so the arm's sections
    # keep the Organise-page order), and store both on SurveyProgress.
    # On resume, assigned_arm is already set and selected_group_ids is
    # already populated, so the assignment is skipped. There is no picker
    # for RCT — the participant never sees their arm.
    selected_group_ids: list[int] = []
    if survey.layout == Survey.Layout.RCT and progress is not None:
        if progress.assigned_arm_id is None:
            menu = _ensure_randomised_menu(survey)
            try:
                arm = _assign_arm_for_progress(progress, menu)
            except ValueError:
                # No arms configured (or all arms empty). Block the take
                # view with a clear error rather than crashing.
                messages.error(
                    request,
                    _(
                        "This survey is configured as a randomised trial but "
                        "has no arms set up. Please contact the survey author."
                    ),
                )
                return redirect("surveys:detail", slug=survey.slug)
            # Resolve selected_group_ids from the arm's groups, ordered by
            # the Organise-page order so the arm's sections keep their
            # authored sequence.
            arm_group_ids = set(arm.groups.values_list("id", flat=True))
            if arm_group_ids:
                ordered_ids = _resolved_group_order_ids(survey)
                selected_group_ids = [g for g in ordered_ids if g in arm_group_ids]
                progress.selected_group_ids = selected_group_ids
                progress.save(update_fields=["selected_group_ids"])
            else:
                # Empty arm — fall back to all sections so the survey is
                # still completable; the warnings step flags this.
                selected_group_ids = []
        else:
            raw = progress.selected_group_ids or []
            if isinstance(raw, list):
                selected_group_ids = [int(x) for x in raw if str(x).isdigit()]
    # Section menu picker (see docs/survey-layouts.md step 5). When the
    # survey uses the section_menu layout and the participant has not yet
    # selected sections (selected_group_ids is empty), render the picker
    # instead of the question list. On resume, selected_group_ids is
    # populated so the picker is skipped.
    elif survey.layout == Survey.Layout.SECTION_MENU and progress is not None:
        raw = progress.selected_group_ids or []
        if isinstance(raw, list):
            selected_group_ids = [int(x) for x in raw if str(x).isdigit()]
    # Staged (longitudinal) layout (see docs/survey-layouts-technical.md
    # §Staged (longitudinal) layout). Unlike rct (fixed arm assignment)
    # and section_menu (participant picks once), staged recomputes the
    # currently-open phases on every access and resolves
    # selected_group_ids from their union. The open set changes over time,
    # so we never read a stored value — we recompute and overwrite each
    # visit. Reuses the same _resolved_group_order_ids filtering hook as
    # the other layouts; StagedPhase is the precedent for a future
    # DelphiRound.
    if survey.layout == Survey.Layout.STAGED and progress is not None:
        menu = getattr(survey, "staged_menu", None)
        open_ids: set[int] = set()
        if menu is not None:
            open_ids = set(
                _staged_open_group_ids(
                    menu,
                    enrolment=progress.created_at,
                    survey_start=survey.start_at,
                    now=timezone.now(),
                )
            )
        ordered_ids = _resolved_group_order_ids(survey)
        selected_group_ids = [g for g in ordered_ids if g in open_ids]
        progress.selected_group_ids = selected_group_ids
        progress.save(update_fields=["selected_group_ids"])
        if not selected_group_ids:
            # No phase is currently open (or no StagedMenu / no phases
            # configured yet). Render a friendly "check back later" page
            # instead of an empty form. The participant's progress row is
            # preserved so resume works when a phase opens later. We never
            # leak future-phase sections to a participant.
            return render(
                request,
                "surveys/staged_no_phases.html",
                {"survey": survey, "is_preview": False},
            )
    # Matrix (free navigation) layout (see docs/survey-layouts-technical.md
    # §Matrix (free navigation) layout). Unlike the other layouts (which
    # filter selected_group_ids and render a single take page), matrix has a
    # landing page + per-section take pages. On GET without ?section=<gid>,
    # render the landing page (cards with completion indicators). On GET with
    # ?section=<gid>, filter selected_group_ids to just that one group so
    # the existing detail.html renders only that section's questions.
    if survey.layout == Survey.Layout.MATRIX and progress is not None:
        section_id_raw = request.GET.get("section", "")
        if not section_id_raw or not section_id_raw.isdigit():
            return _render_matrix_landing(request, survey, progress)
        section_id = int(section_id_raw)
        # Validate that the section belongs to this survey.
        survey_group_ids = set(survey.question_groups.values_list("id", flat=True))
        if section_id not in survey_group_ids:
            return _render_matrix_landing(request, survey, progress)
        # Filter to just this one section.
        selected_group_ids = [section_id]
    # Delphi (consensus rounds) layout (see docs/survey-layouts-technical.md
    # §Delphi (consensus rounds)). Like staged, the open set is recomputed
    # on each access — but instead of phases, the participant is assigned to
    # a round (FK on SurveyProgress). The round's group set becomes their
    # selected_group_ids. When no round is open, a friendly "check back
    # later" page renders. When the assigned round has closed, the
    # participant advances to the next open round. Reuses the same
    # _resolved_group_order_ids filtering hook as the other layouts.
    if survey.layout == Survey.Layout.DELPHI and progress is not None:
        menu = getattr(survey, "delphi_menu", None)
        if menu is None:
            # No DelphiMenu configured — block with a clear error.
            messages.error(
                request,
                _(
                    "This survey is configured as a Delphi consensus round "
                    "but has no rounds set up. Please contact the survey author."
                ),
            )
            return redirect("surveys:detail", slug=survey.slug)
        rnd = _delphi_assign_round(progress, menu, now=timezone.now())
        if rnd is None:
            # No round is currently open. Render a friendly "check back
            # later" page. The participant's progress row is preserved so
            # resume works when a round opens later.
            return render(
                request,
                "surveys/delphi_no_round.html",
                {"survey": survey, "is_preview": False},
            )
        round_group_ids = set(rnd.groups.values_list("id", flat=True))
        if round_group_ids:
            ordered_ids = _resolved_group_order_ids(survey)
            selected_group_ids = [g for g in ordered_ids if g in round_group_ids]
            progress.selected_group_ids = selected_group_ids
            progress.save(update_fields=["selected_group_ids"])
        else:
            # Round with no groups — render the no-round page (graceful).
            return render(
                request,
                "surveys/delphi_no_round.html",
                {"survey": survey, "is_preview": False},
            )
    # Diary / EMA layout (see docs/diary-ema-implementation-plan.md §5
    # Runtime hook). A diary entry is just a short survey with the same
    # group set each time; the difference from other layouts is the
    # *trigger*, not the *selection*. On each access:
    # 1. Compute the anchor (enrolment or survey_open).
    # 2. Set diary_enrolled_at on first access (enrolment anchor).
    # 3. Mark past-unsent entries as missed (compliance audit trail).
    # 4. Ensure a DiaryEntry exists for the current window.
    # 5. If no window is open, render the diary landing/waiting page.
    # 6. If a window is open, render the entry form (full group set).
    # On submit (action=submit_entry), set entry.submitted_at and mark
    # progress as completed for this entry.
    if survey.layout == Survey.Layout.DIARY and progress is not None:
        menu = getattr(survey, "diary_menu", None)
        if menu is None:
            messages.error(
                request,
                _(
                    "This survey is configured as a diary / EMA survey "
                    "but has no schedule set up. Please contact the survey author."
                ),
            )
            return redirect("surveys:detail", slug=survey.slug)
        now = timezone.now()
        # Set enrolment anchor on first access.
        if (
            menu.anchor == DiaryMenu.Anchor.ENROLMENT
            and progress.diary_enrolled_at is None
        ):
            progress.diary_enrolled_at = now
            progress.save(update_fields=["diary_enrolled_at"])
        anchor = _diary_anchor(menu, progress, survey)
        # Mark past-unsent entries as missed (compliance audit trail).
        _diary_mark_missed(menu, progress, now=now, anchor=anchor)
        # Ensure a DiaryEntry exists for the current window.
        entry = _diary_ensure_entry(menu, progress, now=now, anchor=anchor)
        if entry is None or entry.is_missed:
            # No window open, or the current window has closed (missed).
            # Render the diary landing/waiting page.
            return _render_diary_waiting(request, survey, progress, menu, anchor, now)
        # A window is open. On GET without ?entry=1, render the landing page
        # (with a "Start this entry" button). On GET with ?entry=1, render
        # the entry form (the full group set, like a linear survey).
        if request.method == "GET" and not request.GET.get("entry"):
            return _render_diary_landing(request, survey, progress, menu, anchor, now)
        # Render the entry form: a diary entry uses the full group set.
        selected_group_ids = _resolved_group_order_ids(survey)
        progress.selected_group_ids = selected_group_ids
        progress.save(update_fields=["selected_group_ids"])
    show_picker = survey.layout == Survey.Layout.SECTION_MENU and not selected_group_ids
    if show_picker:
        return _render_section_menu_picker(request, survey, progress)

    # Respondent categories (see docs/respondent-categories-implementation-
    # plan.md §Runtime hook). Category-based visibility is a static pre-step
    # filter, not a branching rule — the same argument as §Runtime — why no
    # new branching action is needed. Resolve category values for the
    # progress record (if the survey has categories), then drop any group
    # whose required_categories don't match the resolved values. The result
    # is intersected with selected_group_ids (set by section_menu / rct /
    # matrix / staged / delphi above) so the two filters compose. A survey
    # with no RespondentCategory rows has _category_visible_group_ids
    # return None and the filter is a no-op.
    category_visible: set[int] | None = None
    resolved_categories: dict[str, str] = {}
    if progress is not None and survey.respondent_categories.exists():
        resolved_categories = _resolve_categories_for_progress(progress)
        category_visible = _category_visible_group_ids(survey, resolved_categories)

    _prepare_question_rendering(survey)
    all_questions = list(survey.questions.select_related("group", "dataset").all())
    # Staged: an empty open set means "no sections available right now",
    # not "show everything". Pass the (possibly empty) list explicitly so
    # _order_questions_by_group filters to nothing rather than falling
    # back to all sections. Other layouts use the ``or None`` form so an
    # empty selection renders everything (linear) or is gated by the
    # picker (section_menu) / arm fallback (rct).
    if survey.layout == Survey.Layout.STAGED:
        filter_ids: list[int] | None = selected_group_ids
    elif survey.layout == Survey.Layout.DELPHI:
        filter_ids: list[int] | None = selected_group_ids
    else:
        filter_ids = selected_group_ids or None
    # Compose the category filter with the layout filter. If category_visible
    # is None (no categories / no rules), leave filter_ids unchanged.
    if category_visible is not None:
        if filter_ids is None:
            filter_ids = list(category_visible)
        else:
            filter_ids = [gid for gid in filter_ids if gid in category_visible]
    qs = _order_questions_by_group(survey, all_questions, filter_ids)
    _inject_dataset_options(qs)
    # Content block {{dim}} substitution: the live path always passes a map
    # (empty when anonymous / no categories) so known-but-unresolved
    # dimensions render empty, matching the visibility-rule semantics.
    # Reassign: grid rows are filtered out of the participant-facing
    # sequence (they render inline inside their stem).
    qs = _annotate_question_render_sequence(survey, qs, resolved_categories)
    patient_group, demographics_fields = _get_patient_group_and_fields(survey)
    prof_group, professional_fields, professional_ods = (
        _get_professional_group_and_fields(survey)
    )
    show_patient_details = patient_group is not None
    show_professional_details = prof_group is not None
    has_professional_template = any(
        getattr(q, "type", None) == SurveyQuestion.Types.TEMPLATE_PROFESSIONAL
        for q in qs
    )
    # Suppress the section header for single-section surveys so participants
    # see "just questions" (matches the builder's invisible-until-needed model).
    distinct_group_ids = {q.group_id for q in qs if q.group_id}
    single_section = len(distinct_group_ids) <= 1
    # Sanitise survey.style CSS in-memory before rendering so that a malicious
    # theme_css_light/dark cannot break out of the <style> block via |safe.
    from checktick_app.core.theme_utils import sanitize_css_block as _sanitize_css

    style = dict(survey.style or {})
    if style.get("theme_css_light") or style.get("theme_css_dark"):
        style["theme_css_light"] = _sanitize_css(style.get("theme_css_light") or "")
        style["theme_css_dark"] = _sanitize_css(style.get("theme_css_dark") or "")
        survey.style = style
    # Build branching configuration for client-side logic
    branching_config = _build_branching_config(qs)
    repeat_config = _build_repeat_config(survey)
    repeatable_qids = _repeatable_question_ids(survey, repeat_config)

    ctx = {
        "survey": survey,
        "questions": qs,
        "branching_config": json.dumps(branching_config),
        "repeat_config": repeat_config,
        "repeat_config_json": json.dumps(repeat_config),
        "repeatable_qids_json": json.dumps(sorted(str(x) for x in repeatable_qids)),
        "single_section": single_section,
        "show_patient_details": show_patient_details,
        "demographics_fields": demographics_fields,
        "demographic_defs": DEMOGRAPHIC_FIELD_DEFS,
        "demographics_fields_with_labels": [
            (k, DEMOGRAPHIC_FIELD_DEFS[k]) for k in demographics_fields
        ],
        "show_professional_details": show_professional_details,
        "professional_fields": professional_fields,
        "professional_defs": PROFESSIONAL_FIELD_DEFS,
        "professional_ods": professional_ods,
        "professional_field_datasets": PROFESSIONAL_FIELD_TO_DATASET,
        "address_lookup_configured": AddressLookupService.is_configured(),
        "professional_dataset_options": (
            _get_professional_dataset_options()
            if (show_professional_details or has_professional_template)
            else {}
        ),
        "is_preview": False,  # Flag to indicate this is public submission
        # Section menu: the selected group IDs (for the 'Change sections' link).
        "selected_group_ids": selected_group_ids,
        "is_section_menu": survey.layout == Survey.Layout.SECTION_MENU,
        # Guided layout: one question per screen (see docs/survey-layouts-
        # technical.md §Guided layout). The rendering is a client-side layer
        # on top of the existing pipeline — all questions still render in
        # the DOM and guided.js shows one at a time.
        "is_guided": survey.layout == Survey.Layout.GUIDED,
        # Matrix layout: per-section navigation (see docs/survey-layouts-
        # technical.md §Matrix (free navigation) layout). The current section
        # ID is passed so the template can render matrix nav (Back to
        # overview, Complete section).
        "is_matrix": survey.layout == Survey.Layout.MATRIX,
        "matrix_section_id": (
            int(request.GET.get("section", ""))
            if request.GET.get("section", "").isdigit()
            else None
        ),
        # Progress tracking (None for public/unlisted surveys without
        # credential — see _get_or_create_progress)
        "show_progress": progress is not None,
        "progress_percentage": (
            progress.calculate_progress_percentage() if progress else 0
        ),
        "answered_count": progress.answered_count if progress else 0,
        "total_questions": progress.total_questions if progress else 0,
        "saved_answers": progress.partial_answers if progress else {},
        "last_saved": (
            progress.updated_at if progress and progress.answered_count > 0 else None
        ),
    }
    return render(request, "surveys/detail.html", ctx)


@require_http_methods(["GET"])
def survey_closed(request: HttpRequest, slug: str) -> HttpResponse:
    """Landing page for surveys that are closed, ended, or at capacity.

    Provides user-friendly messaging instead of 404 errors.
    Accepts optional 'reason' query parameter to customize the message.
    """
    survey = Survey.objects.filter(slug=slug).first()
    reason = request.GET.get("reason", "closed")
    return render(
        request, "surveys/survey_closed.html", {"survey": survey, "reason": reason}
    )


def _stash_category_snapshot(
    request: HttpRequest, survey: Survey, progress: SurveyProgress | None
) -> None:
    """Stash the participant's resolved category values in the session for
    the thank-you page echo (issue #349 decision 4 — the values are the
    rater's own context, e.g. the 360 subject they were rating).

    One-time display, same session pattern as the receipt token. Nothing is
    stashed when there is no progress (anonymous) or nothing resolved.
    """
    if progress is None or not survey.respondent_categories.exists():
        return
    resolved = _resolve_categories_for_progress(progress)
    if resolved:
        request.session[f"category_values_{survey.slug}"] = resolved


@require_http_methods(["GET"])
def survey_thank_you(request: HttpRequest, slug: str) -> HttpResponse:
    """Simple post-submission landing page for participants.

    Does not leak whether a survey exists beyond being reachable from a valid submission.
    For pseudonymous surveys, displays a one-time receipt token that the respondent
    can use to exercise their data subject rights (access, rectification, erasure).
    """
    survey = Survey.objects.filter(slug=slug).first()

    # Retrieve and clear receipt token from session (one-time display)
    receipt_token = request.session.pop(f"receipt_token_{slug}", None)
    # One-time echo of the participant's resolved category values (issue
    # #349 decision 4). Enriched with display names when the survey exists;
    # the values are the participant's own context, auto-escaped by the
    # template.
    category_values = request.session.pop(f"category_values_{slug}", None)
    category_echo: list[tuple[str, str]] = []
    if category_values and survey is not None:
        labels = {c.name: c.display_name for c in survey.respondent_categories.all()}
        category_echo = [
            (labels.get(dim, dim), val) for dim, val in category_values.items()
        ]

    # Render generic thank you even if survey missing to avoid information leakage
    return render(
        request,
        "surveys/thank_you.html",
        {
            "survey": survey,
            "is_preview": False,
            "receipt_token": receipt_token,
            "category_echo": category_echo,
        },
    )


@login_required
@require_http_methods(["GET"])
def survey_preview_thank_you(request: HttpRequest, slug: str) -> HttpResponse:
    """Thank you page for preview mode - no data is saved."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)
    return render(
        request,
        "surveys/preview_thank_you.html",
        {"survey": survey, "is_preview": True},
    )


def _category_value_counts(survey: Survey) -> dict[str, dict[str, int]]:
    """Distinct category values already carried by token batches.

    Returns ``{dimension_name: {value: token_count}}`` for every dimension
    that has at least one token-borne value. Used by the Tokens page to
    surface distinct-value counts (a typo split shows as two near-identical
    values) and by the token-batch POST to warn when a newly typed
    free-text value nearly duplicates one already in use (issue #353).
    """
    counts: dict[str, dict[str, int]] = {}
    for t in survey.access_tokens.all():
        cv = t.category_values or {}
        for dim, val in cv.items():
            if isinstance(val, str) and val.strip():
                per_dim = counts.setdefault(dim, {})
                per_dim[val] = per_dim.get(val, 0) + 1
    return counts


def _survey_360_dims(
    survey: Survey,
) -> tuple[RespondentCategory | None, RespondentCategory | None]:
    """The 360 pattern's dimensions, when the survey carries the convention.

    Returns ``(subject_category, role_category)`` when the survey defines a
    token-source ``subject`` dimension and a token-source ``rater_role``
    dimension, the roles have a roster to loop over, and the subject has a
    roster to pick from (or is free-text). Otherwise ``(None, None)`` — the
    Tokens page then hides the "Generate full 360 set" action (issue #355).
    The first cut hardcodes the 360 convention; only generalise if another
    pattern emerges.
    """
    cats = {c.name: c for c in survey.respondent_categories.all()}
    subject_category = cats.get("subject")
    role_category = cats.get("rater_role")
    if subject_category is None or role_category is None:
        return None, None
    token_source = RespondentCategory.ResolutionSource.TOKEN
    if subject_category.resolution_source != token_source:
        return None, None
    if role_category.resolution_source != token_source:
        return None, None
    if not role_category.allowed_values:
        return None, None
    if not subject_category.free_text and not subject_category.allowed_values:
        return None, None
    return subject_category, role_category


def _create_token_batch(
    survey: Survey,
    *,
    created_by: User,
    count: int,
    note: str,
    expires_at: datetime | None,
    category_values: dict[str, str],
) -> list[SurveyAccessToken]:
    """Create one token batch; every token carries the same category_values.

    Shared by the batch-form POST and the "Generate full 360 set" action
    (issue #355) — the latter is a loop over roles, no new model.
    """
    created = []
    # NB: the loop variable must not be ``_`` — that name is bound to
    # gettext at module level; a local ``_`` assignment would shadow it
    # with UnboundLocalError.
    for _n in range(max(0, min(count, 1000))):
        t = SurveyAccessToken(
            survey=survey,
            token=secrets.token_urlsafe(24),
            created_by=created_by,
            expires_at=expires_at,
            note=note,
            category_values=category_values,
        )
        t.save()
        created.append(t)
    return created


def _warn_near_duplicate_category_values(
    request: HttpRequest,
    survey: Survey,
    cats: Iterable[RespondentCategory],
    new_values: dict[str, str],
) -> None:
    """Issue #353 mitigation, shared by every category-values write path.

    For free-text dimensions, warn when the typed value is a
    near-duplicate (fuzzy match) of a value already used by other batches —
    a typo would silently split a subject into two reporting groups.
    Non-blocking: the batch/edit still goes through.
    """
    existing_counts = _category_value_counts(survey)
    for cat in cats:
        val = new_values.get(cat.name)
        if not cat.free_text or not val:
            continue
        used = existing_counts.get(cat.name) or {}
        if val in used:
            continue  # Exact reuse of a previous value — not a typo.
        close = difflib.get_close_matches(val, list(used), n=1, cutoff=0.8)
        if close:
            messages.warning(
                request,
                _(
                    '"%(val)s" looks similar to "%(other)s", which you '
                    "have already used for %(dim)s. If this is a typo, "
                    "the two sets of responses will be counted "
                    "separately."
                )
                % {"val": val, "other": close[0], "dim": cat.display_name},
            )


def _survey_tokens_generate_360_set(
    request: HttpRequest, survey: Survey
) -> HttpResponse:
    """Issue #355: "Generate full 360 set for a subject".

    One batch per ``rater_role`` value, every token carrying
    ``{"subject": <subject>, "rater_role": <role>}`` — the whole 360 in
    one action instead of N separate form submissions. Reuses the existing
    batch creation path (``_create_token_batch``) in a loop; no new model.
    Only offered when the survey carries the 360 convention
    (``_survey_360_dims``) — a direct POST against a non-360 survey is
    rejected.
    """
    subject_category, role_category = _survey_360_dims(survey)
    if subject_category is None or role_category is None:
        messages.error(
            request,
            _(
                "This survey does not have the token-based subject and "
                "rater_role dimensions the 'Generate full 360 set' action "
                "needs."
            ),
        )
        return redirect("surveys:tokens", slug=survey.slug)
    subject = (request.POST.get("subject") or "").strip()
    if not subject:
        messages.error(request, _("Pick a subject for the 360 set."))
        return redirect("surveys:tokens", slug=survey.slug)
    _warn_near_duplicate_category_values(
        request, survey, [subject_category], {subject_category.name: subject}
    )
    created_total = 0
    for role in role_category.allowed_values:
        raw_count = request.POST.get(f"count_{role}", "0")
        try:
            role_count = int(raw_count)
        except (TypeError, ValueError):
            role_count = 0
        if role_count <= 0:
            continue  # Roles left at zero get no batch.
        created = _create_token_batch(
            survey,
            created_by=request.user,
            count=role_count,
            note="",
            expires_at=None,
            category_values={
                subject_category.name: subject,
                role_category.name: str(role),
            },
        )
        created_total += len(created)
    messages.success(request, f"Created {created_total} tokens for {subject}.")
    return redirect("surveys:tokens", slug=survey.slug)


@login_required
@require_http_methods(["GET", "POST"])
def survey_tokens(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    # Distributors can generate token batches / QR codes and see completion
    # counts (used_at) — the tokens page is their surface. Response content
    # is never shown here. Edit-level actions on this page (per-token
    # category overrides) stay gated by can_edit below.
    require_can_distribute(request.user, survey)
    if request.method == "POST":
        # Issue #355: the "Generate full 360 set" action posts with
        # action=generate_360_set; the plain batch form posts without it.
        if request.POST.get("action") == "generate_360_set":
            return _survey_tokens_generate_360_set(request, survey)
        try:
            count = int(request.POST.get("count", "0"))
        except ValueError:
            count = 0
        note = (request.POST.get("note") or "").strip()

        expires_raw = request.POST.get("expires_at")
        expires_at = parse_datetime_aware(expires_raw)
        # Respondent categories: category_values for this batch (see
        # docs/respondent-categories-implementation-plan.md §Publication
        # workflow). Each token in the batch carries the same
        # category_values (e.g. {"rater_role": "peer"} for a peer-rater
        # batch). Only dimensions defined on the survey are kept; others
        # are silently dropped. Free-text dimensions (issue #353) arrive
        # from a text input and are trimmed here like any other value.
        cats = list(survey.respondent_categories.all())
        category_values: dict[str, str] = {}
        for cat in cats:
            raw_val = (request.POST.get(f"category_{cat.name}", "") or "").strip()
            if raw_val:
                category_values[cat.name] = raw_val
        _warn_near_duplicate_category_values(request, survey, cats, category_values)
        created = _create_token_batch(
            survey,
            created_by=request.user,
            count=count,
            note=note,
            expires_at=expires_at,
            category_values=category_values,
        )
        # Audit the batch generation (metadata only — never the token
        # strings or the category values, which may carry subject names;
        # see the AGENTS.md logging rules).
        AuditLog.objects.create(
            actor=request.user,
            scope=AuditLog.Scope.SURVEY,
            survey=survey,
            action=AuditLog.Action.CREATE,
            severity=AuditLog.Severity.INFO,
            message="Generated invitation token batch.",
            metadata={
                "count": len(created),
                "dimensions": sorted(category_values.keys()),
                "note_present": bool(note),
            },
        )
        messages.success(request, f"Created {len(created)} tokens.")
        return redirect("surveys:tokens", slug=slug)
    # Issue #356: filter the flat token list by the subject dimension's
    # token-borne value so organisers can scan completion per subject.
    # The CSV export stays flat and unchanged.
    subject_filter = (request.GET.get("subject") or "").strip()
    tokens_qs = survey.access_tokens.order_by("-created_at")
    if subject_filter:
        tokens_qs = tokens_qs.filter(category_values__subject=subject_filter)
    tokens = tokens_qs[:500]
    respondent_categories = list(survey.respondent_categories.order_by("order", "id"))
    # Distinct-value counts per dimension (issue #353): surfaced on the
    # Tokens page so a free-text typo split is visible, and offered as
    # datalist suggestions in the batch form so authors reuse values.
    category_value_counts = _category_value_counts(survey)
    subject_category, role_category = _survey_360_dims(survey)
    subject_choices = sorted((category_value_counts.get("subject") or {}).keys())
    # Appraisal rater identification notice: raters on an appraisal survey's
    # tokens page are told the organisation's opt-in status (Terms §5.4,
    # Privacy Notice §11.5). Local import — surveys must not import the
    # appraisal app at module level.
    from checktick_app.appraisal.models import AppraisalRelationship

    appraisal_rel = (
        AppraisalRelationship.objects.filter(survey=survey)
        .select_related("organization")
        .first()
    )
    return render(
        request,
        "surveys/tokens.html",
        {
            "survey": survey,
            "tokens": tokens,
            "respondent_categories": respondent_categories,
            "category_value_counts": category_value_counts,
            "subject_filter": subject_filter,
            "subject_choices": subject_choices,
            "subject_category": subject_category,
            "role_category": role_category,
            "can_edit": can_edit_survey(request.user, survey),
            "appraisal_opt_in": (
                appraisal_rel.organization.allow_rater_unmasking
                if appraisal_rel
                else None
            ),
        },
    )


@login_required
@require_http_methods(["POST"])
def survey_token_categories_edit(
    request: HttpRequest, slug: str, token_id: int
) -> HttpResponse:
    """Issue #354: token-level category value override.

    Edits one invitation's ``category_values`` in place — the edge-case
    escape hatch (one extra peer rater for an existing subject, a
    mis-tagged reused link). Batch generation stays the primary flow. A
    used invitation's values are part of the audit trail and cannot be
    edited; the edit itself is audit-logged.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    token = get_object_or_404(SurveyAccessToken, survey=survey, id=token_id)
    if token.used_at:
        messages.error(
            request,
            _(
                "This invitation has already been used, so its category "
                "values are part of the audit trail and can no longer be "
                "edited. Generate a new batch instead."
            ),
        )
        return redirect("surveys:tokens", slug=survey.slug)
    cats = list(survey.respondent_categories.order_by("order", "id"))
    old_values = dict(token.category_values or {})
    new_values: dict[str, str] = {}
    for cat in cats:
        raw_val = (request.POST.get(f"category_{cat.name}", "") or "").strip()
        if raw_val:
            new_values[cat.name] = raw_val
    changed_dims = sorted(
        name
        for name in set(old_values) | set(new_values)
        if old_values.get(name) != new_values.get(name)
    )
    if not changed_dims:
        messages.info(
            request,
            _("No changes — this invitation's category values stay as " "they are."),
        )
        return redirect("surveys:tokens", slug=survey.slug)
    _warn_near_duplicate_category_values(request, survey, cats, new_values)
    token.category_values = new_values
    token.save(update_fields=["category_values"])
    # Audit-log metadata only: the token id and the changed dimension
    # keys. Never the values (subject names are personal data — see the
    # AGENTS.md logging rules) and never the token string itself (a
    # single-use credential).
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.SURVEY,
        survey=survey,
        action=AuditLog.Action.UPDATE,
        severity=AuditLog.Severity.INFO,
        message="Invite token category values edited before use.",
        metadata={"token_id": token.id, "dimensions": changed_dims},
    )
    messages.success(request, _("Category values updated for this invitation."))
    return redirect("surveys:tokens", slug=survey.slug)


@login_required
def survey_tokens_export_csv(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    # Token strings are distribution material, not results — distributors
    # need the CSV to send tokens to raters.
    require_can_distribute(request.user, survey)
    output = io.StringIO()
    writer = csv.writer(output)
    cats = list(survey.respondent_categories.order_by("order", "id"))
    header = ["token", "created_at", "expires_at", "used_at", "used_by", "note"]
    for cat in cats:
        header.append(f"category_{cat.name}")
    writer.writerow(header)
    for t in survey.access_tokens.all():
        row = [
            t.token,
            t.created_at.isoformat(),
            t.expires_at.isoformat() if t.expires_at else "",
            t.used_at.isoformat() if t.used_at else "",
            (t.used_by_id or ""),
            t.note,
        ]
        cv = t.category_values or {}
        for cat in cats:
            row.append(cv.get(cat.name, ""))
        writer.writerow(row)
    resp = HttpResponse(output.getvalue(), content_type="text/csv")
    resp["Content-Disposition"] = f"attachment; filename=survey_{survey.id}_tokens.csv"
    return resp


@login_required
@require_http_methods(["POST"])
def survey_style_update(request: HttpRequest, slug: str) -> HttpResponse:
    import re as _re

    # Safe CSS font-stack: alphanumerics, spaces, commas, hyphens, underscores,
    # dots, single quotes, and parentheses (for generic families like sans-serif).
    # Anything outside this allowlist could break out of the <style> block.
    _SAFE_FONT_RE = _re.compile(r"^[A-Za-z0-9 ,'\-_.()/]+$")

    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    require_can_change_survey_style(request.user, survey)
    style = survey.style or {}

    # Check if this is the full form submission (has any style fields) or just NHS toggle
    style_fields = (
        "title",
        "icon_url",
        "theme_name",
        "font_heading",
        "font_body",
        "primary_color",
        "font_css_url",
    )
    is_full_form = any(key in request.POST for key in style_fields)

    if is_full_form:
        # Accept simple fields; ignore if blank to allow fallback to platform defaults
        for key in style_fields:
            val = (request.POST.get(key) or "").strip()
            if val:
                # Validate font values against a strict CSS font-stack allowlist to
                # prevent CSS break-out XSS (pen-test Finding #1).
                if key in ("font_heading", "font_body") and not _SAFE_FONT_RE.match(
                    val
                ):
                    messages.error(
                        request,
                        "Invalid font value. Only alphanumeric characters, spaces, commas, hyphens, and quotes are allowed.",
                    )
                    return redirect("surveys:dashboard", slug=slug)
                # Validate font_css_url: only allow http:// and https:// protocols
                # to prevent javascript: / data: URI injection via <link href="...">
                if key == "font_css_url" and not val.lower().startswith(
                    ("http://", "https://")
                ):
                    messages.error(
                        request,
                        "Font stylesheet URL must start with https:// or http://.",
                    )
                    return redirect("surveys:dashboard", slug=slug)
                # Validate icon_url: only allow http://, https://, and relative
                # paths starting with `/`.  Rejects javascript:, data:, file:,
                # vbscript: and any other scheme that could be rendered in a
                # src/href attribute (security-review F13).  Django's
                # auto-escaping does not neutralise these schemes.
                if key == "icon_url" and not val.lower().startswith(
                    ("http://", "https://", "/")
                ):
                    messages.error(
                        request,
                        "Icon URL must start with https://, http://, or be a relative path.",
                    )
                    return redirect("surveys:dashboard", slug=slug)
                style[key] = val
            elif key in style:
                # allow clearing by leaving blank
                style.pop(key)

    # Handle NHS styling toggle (can be standalone or part of full form)
    if "nhs_styling" in request.POST:
        nhs_styling_val = request.POST.get("nhs_styling", "").strip().lower()
        if nhs_styling_val == "true":
            style["nhs_styling"] = True
        elif nhs_styling_val == "false":
            style["nhs_styling"] = False
        elif nhs_styling_val:  # Handle checkbox being checked (value="on" or "1")
            style["nhs_styling"] = True
        else:  # Checkbox unchecked means field not in POST
            style["nhs_styling"] = False

    # Handle NHS logo checkbox (only relevant when NHS styling is enabled)
    if "nhs_show_logo" in request.POST:
        nhs_show_logo_val = request.POST.get("nhs_show_logo", "").strip().lower()
        if nhs_show_logo_val == "true":
            style["nhs_show_logo"] = True
        elif nhs_show_logo_val:  # Handle checkbox being checked
            style["nhs_show_logo"] = True
        else:
            style["nhs_show_logo"] = False
    else:
        # Keep existing logo preference if not explicitly posted
        style["nhs_show_logo"] = style.get("nhs_show_logo", False)

    survey.style = style
    survey.save(update_fields=["style"])
    messages.success(request, "Style updated.")
    return redirect("surveys:dashboard", slug=slug)


"""
Deprecated Collections SSR views were removed. Repeats are created and managed
from the Groups UI and bulk upload. Collections remain as backend entities only.
"""


def _sync_section_menu_items(menu: SectionMenu, survey: Survey) -> None:
    """Ensure one SectionMenuItem per survey group, preserving existing rows.

    New groups get a default pickable row at the end of the order. Groups
    that have been removed from the survey are cascade-deleted via the FK.
    Order follows the Organise page's resolved group order.
    """
    order_ids = _resolved_group_order_ids(survey)
    existing = {item.group_id: item for item in menu.items.all()}
    seen: set[int] = set()
    for idx, gid in enumerate(order_ids, start=1):
        seen.add(gid)
        if gid in existing:
            item = existing[gid]
            if item.order != idx:
                item.order = idx
                item.save(update_fields=["order"])
        else:
            SectionMenuItem.objects.create(
                menu=menu, group_id=gid, is_pickable=True, order=idx
            )
    # Drop items whose group is no longer in the survey.
    menu.items.exclude(group_id__in=seen).delete()


def _ensure_randomised_menu(survey: Survey) -> RandomisedMenu:
    """Get or create a RandomisedMenu for ``survey``.

    A freshly-switched RCT survey has no menu yet. We create a default with
    two empty arms ("Intervention", "Control") so the survey is at least
    runnable; the author configures real arms on the Organise page.
    """
    menu, created = RandomisedMenu.objects.get_or_create(survey=survey)
    if created:
        RandomisedArm.objects.create(menu=menu, name="Intervention", order=1)
        RandomisedArm.objects.create(menu=menu, name="Control", order=2)
    return menu


def _assign_arm_for_progress(
    progress: SurveyProgress, menu: RandomisedMenu
) -> RandomisedArm:
    """Assign and persist an RCT arm for ``progress``, returning the arm.

    Idempotent: if ``progress.assigned_arm`` is already set, returns it.
    Sets ``randomisation_seed`` on first call if absent (system-generated
    unless ``menu.seed`` is set, in which case the menu seed salts the
    allocation for reproducible dry-runs).

    Kept as a standalone pluggable function so a future Delphi
    ``_assign_round_for_progress`` can sit next to it without touching RCT
    (see docs/survey-layouts-technical.md §Delphi compatibility).
    """
    if progress.assigned_arm_id is not None:
        return progress.assigned_arm
    arms = list(menu.arms.order_by("order", "id"))
    if not arms:
        # No arms configured — the take view should have blocked this.
        # As a last resort, return without assigning; the caller handles
        # the empty case.
        raise ValueError("No arms configured for RandomisedMenu")
    ratios = [arm.allocation_ratio for arm in arms]
    # Seed: menu.seed (if set) salts every allocation for reproducibility;
    # otherwise the per-participant randomisation_seed drives the draw.
    if progress.randomisation_seed is None:
        if menu.seed is not None:
            progress.randomisation_seed = menu.seed
        else:
            progress.randomisation_seed = random.randint(0, MAX_SEED)
        progress.save(update_fields=["randomisation_seed"])
    effective_seed = menu.seed if menu.seed is not None else progress.randomisation_seed
    allocation_count = SurveyProgress.objects.filter(
        survey=progress.survey_id, assigned_arm__in=arms
    ).count()
    chosen = pick_arm(
        arms,
        ratios,
        menu.allocation_strategy,
        effective_seed,
        allocation_count,
    )
    progress.assigned_arm = chosen
    progress.save(update_fields=["assigned_arm"])
    return chosen


def _resolve_categories_for_progress(
    progress: SurveyProgress,
    *,
    simulated_values: dict[str, str] | None = None,
) -> dict[str, str]:
    """Resolve and persist respondent category values for ``progress``.

    Returns a ``{dimension_name: value}`` map for the dimensions defined on
    ``progress.survey``. Idempotent: dimensions already resolved (i.e. with
    an existing ``RespondentAssignment`` row) are returned without
    re-resolving, so resume preserves the participant's values — same
    lifecycle as ``assigned_arm`` (RCT) and ``delphi_round`` (Delphi).

    Resolution sources, tried in priority order per dimension:

    1. **Invite token** — if ``progress.access_token`` is set and its
       ``category_values`` contains the dimension, use that value. This is
       the 360 rater-invite pattern: each token batch carries the role for
       that batch.
    2. **Self-select question** — if the dimension's ``source_question`` is
       set, read the participant's answer to that question from
       ``progress.partial_answers``. Works for public/unlisted visibility
       where there is no token.
    3. **System assignment** — reuses the RCT seed allocator
       (``pick_arm`` over ``allowed_values`` as the "arms", ratio 1 each,
       balanced strategy). The dimension is marked ``system`` in
       ``resolution_source``. The per-participant
       ``SurveyProgress.randomisation_seed`` drives the draw (set on first
       access if absent, same as RCT).
    4. **Profile field** — if ``profile_field`` is set, read it from
       ``progress.user.userprofile`` (or org membership). Useful for
       authenticated-visibility surveys.

    If no source resolves a value, the dimension is left unset (absent from
    the returned map). ``required_categories`` rules referencing an
    unresolved dimension evaluate to "not shown" — a section requiring
    ``rater_role=peer`` is hidden if ``rater_role`` is unresolved.

    ``simulated_values`` (preview path) overrides resolution: when provided,
    the simulated values are used directly and nothing is persisted. This is
    the ``?simulate_category=<dim>:<value>,...`` preview path.

    See docs/respondent-categories-implementation-plan.md §Resolution.
    """
    survey = progress.survey
    categories = list(survey.respondent_categories.order_by("order", "id"))
    if not categories:
        return {}

    # Preview path: use simulated values, do not persist.
    if simulated_values is not None:
        return {
            cat.name: simulated_values[cat.name]
            for cat in categories
            if cat.name in simulated_values
        }

    # Idempotent: return already-resolved dimensions without re-resolving.
    existing = {
        a.category.name: a.value
        for a in progress.category_assignments.select_related("category")
    }
    resolved: dict[str, str] = dict(existing)

    # Token-borne values (source 1).
    token_values: dict[str, str] = {}
    if progress.access_token_id is not None:
        token = progress.access_token
        if token is not None and token.category_values:
            token_values = dict(token.category_values)

    for cat in categories:
        if cat.name in resolved:
            continue

        value: str | None = None

        # 1. Invite token.
        if (
            cat.resolution_source == RespondentCategory.ResolutionSource.TOKEN
            and cat.name in token_values
        ):
            value = token_values[cat.name]

        # 2. Self-select question.
        elif (
            cat.resolution_source == RespondentCategory.ResolutionSource.SELF_SELECT
            and cat.source_question_id is not None
        ):
            answers = progress.partial_answers or {}
            raw = answers.get(str(cat.source_question_id))
            if isinstance(raw, str) and raw:
                value = raw

        # 3. System assignment (RCT allocator over allowed_values).
        elif cat.resolution_source == RespondentCategory.ResolutionSource.SYSTEM:
            allowed = list(cat.allowed_values or [])
            if allowed:
                if progress.randomisation_seed is None:
                    progress.randomisation_seed = random.randint(0, MAX_SEED)
                    progress.save(update_fields=["randomisation_seed"])
                # Reuse pick_arm with ratio 1 per value, balanced strategy.
                # allocation_count is the number of already-resolved
                # participants for this category — same shape as RCT, with
                # the same known race window (see §Resolved decisions 3).
                allocation_count = (
                    RespondentAssignment.objects.filter(
                        category=cat,
                    )
                    .exclude(progress=progress)
                    .count()
                )
                value = pick_arm(
                    allowed,
                    [1] * len(allowed),
                    "balanced",
                    progress.randomisation_seed,
                    allocation_count,
                )

        # 4. Profile field.
        elif (
            cat.resolution_source == RespondentCategory.ResolutionSource.PROFILE
            and cat.profile_field
            and progress.user_id is not None
        ):
            # Read from the user's profile/org membership. Only UserProfile
            # fields are supported in this release; org-membership-based
            # resolution is a follow-up.
            profile = getattr(progress.user, "userprofile", None)
            if profile is not None:
                raw = getattr(profile, cat.profile_field, None)
                if isinstance(raw, str) and raw:
                    value = raw

        if value is not None:
            resolved[cat.name] = value
            RespondentAssignment.objects.update_or_create(
                progress=progress,
                category=cat,
                defaults={"value": value},
            )

    return resolved


def _category_visible_group_ids(
    survey: Survey, resolved: dict[str, str]
) -> set[int] | None:
    """Return the set of group IDs visible under ``resolved`` category values.

    A group is visible if, for every dimension in its ``required_categories``,
    the resolved value for that dimension is in the dimension's allowed-values
    list. If a dimension in ``required_categories`` is unresolved (absent from
    ``resolved``), the group is **not** visible — a section requiring
    ``rater_role=peer`` is hidden if ``rater_role`` is unresolved.

    Returns ``None`` when the survey has no categories (or no group has
    ``required_categories``), signalling "all groups visible" so the caller
    can skip the intersection. Otherwise returns the set of visible group IDs.

    Group-level only in this release (see docs/respondent-categories-
    implementation-plan.md Resolved decisions 4). Question-level
    ``required_categories`` exists on the model but is not enforced here.
    """
    if not resolved and not survey.respondent_categories.exists():
        return None
    visible: set[int] = set()
    any_rules = False
    for group in survey.question_groups.all():
        rules = group.required_categories or {}
        if not rules:
            # No rules — visible to all.
            visible.add(group.id)
            continue
        any_rules = True
        keep = True
        for dim, allowed in rules.items():
            value = resolved.get(dim)
            if value is None or value not in (allowed or []):
                keep = False
                break
        if keep:
            visible.add(group.id)
    if not any_rules:
        return None
    return visible


@login_required
def survey_groups(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    can_edit = can_edit_survey(request.user, survey)

    # Layout tier gating: free tier can only use linear; all paid tiers
    # get every layout (see tier_limits.py allowed_layouts).
    from checktick_app.core.tier_limits import (
        check_layout_permission,
        get_allowed_layouts,
    )

    # Layout switching (see docs/survey-layouts.md step 3). Only the layout
    # field itself is changed here; the SectionMenu configuration card is
    # wired up in step 4. Switching back to "linear" leaves any existing
    # SectionMenu rows in place (they are simply unused) so the author can
    # flip back without losing their configuration.
    if request.method == "POST" and request.POST.get("action") == "set_layout":
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        chosen = request.POST.get("layout", "")
        if chosen not in {choice[0] for choice in Survey.Layout.choices}:
            messages.error(request, _("Unknown layout."))
            return redirect("surveys:groups", slug=slug)
        # Tier gate: free tier can only use linear. All paid tiers get
        # every layout (see tier_limits.py allowed_layouts). Project tier
        # accounts may use non-linear layouts on their premium survey only.
        can_use, reason = check_layout_permission(request.user, chosen, survey=survey)
        if not can_use:
            messages.error(request, reason)
            return redirect("surveys:groups", slug=slug)
        # Single-section guard: a section menu with < 2 sections is pointless.
        # We do not block the switch (the author may be mid-build) but we warn.
        if chosen == Survey.Layout.SECTION_MENU:
            section_count = survey.question_groups.count()
            if section_count < 2:
                messages.warning(
                    request,
                    _(
                        "Section menu needs at least 2 sections to be useful. "
                        "Add more sections first."
                    ),
                )
        # Same guard for RCT — a trial with < 2 sections is degenerate.
        if chosen == Survey.Layout.RCT:
            section_count = survey.question_groups.count()
            if section_count < 2:
                messages.warning(
                    request,
                    _(
                        "Randomised trials need at least 2 sections to be "
                        "useful. Add more sections first."
                    ),
                )
        # Same guard for staged — a longitudinal survey with < 2 sections
        # has nothing to phase.
        if chosen == Survey.Layout.STAGED:
            section_count = survey.question_groups.count()
            if section_count < 2:
                messages.warning(
                    request,
                    _(
                        "Staged surveys need at least 2 sections to be "
                        "useful. Add more sections first."
                    ),
                )
        # Same guard for matrix — a free-navigation survey with < 2
        # sections is just a single card.
        if chosen == Survey.Layout.MATRIX:
            section_count = survey.question_groups.count()
            if section_count < 2:
                messages.warning(
                    request,
                    _(
                        "Matrix surveys need at least 2 sections to be "
                        "useful. Add more sections first."
                    ),
                )
        # Same guard for delphi — a consensus-round survey with < 2
        # sections is degenerate.
        if chosen == Survey.Layout.DELPHI:
            section_count = survey.question_groups.count()
            if section_count < 2:
                messages.warning(
                    request,
                    _(
                        "Delphi surveys need at least 2 sections to be "
                        "useful. Add more sections first."
                    ),
                )
        survey.layout = chosen
        survey.save(update_fields=["layout"])
        messages.success(
            request,
            _("Layout set to %(layout)s.") % {"layout": survey.get_layout_display()},
        )
        return redirect("surveys:groups", slug=slug)

    # Section menu configuration save (step 4). Only meaningful when the
    # survey is in section_menu layout. The handler creates/syncs the
    # SectionMenu + items row-by-row from the form.
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_section_menu"
        and survey.layout == Survey.Layout.SECTION_MENU
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = SectionMenu.objects.get_or_create(survey=survey)
        menu.prompt_text = (
            request.POST.get("prompt_text", "")
            or "Which sections would you like to complete?"
        )[:255]
        # min_selected: must be a non-negative integer.
        try:
            min_selected = int(request.POST.get("min_selected", "1"))
        except ValueError:
            min_selected = 1
        menu.min_selected = max(0, min_selected)
        # max_selected: blank = no cap (null).
        max_raw = (request.POST.get("max_selected", "") or "").strip()
        if max_raw:
            try:
                menu.max_selected = max(0, int(max_raw)) or None
            except ValueError:
                menu.max_selected = None
        else:
            menu.max_selected = None
        order_mode = request.POST.get("order_mode", SectionMenu.OrderMode.AUTHORED)
        if order_mode in {choice[0] for choice in SectionMenu.OrderMode.choices}:
            menu.order_mode = order_mode
        menu.show_select_all = bool(request.POST.get("show_select_all"))
        menu.show_estimated_time = bool(request.POST.get("show_estimated_time"))
        menu.intro_content = _parse_intro_content_form(request.POST)
        menu.save()

        # Sync items (create new, update order) before applying per-row edits.
        _sync_section_menu_items(menu, survey)

        # Per-row: is_pickable + estimated_minutes. mandatory_group_ids is a
        # list of group IDs the author marked as mandatory (checkbox).
        mandatory_ids = {
            int(x)
            for x in request.POST.getlist("mandatory_group_ids")
            if str(x).isdigit()
        }
        est_raw = request.POST.getlist("estimated_minutes_group_ids")
        est_map: dict[int, int | None] = {}
        for gid_str in est_raw:
            if not gid_str.isdigit():
                continue
            gid = int(gid_str)
            val_raw = (request.POST.get(f"estimated_minutes_{gid}", "") or "").strip()
            if val_raw:
                try:
                    est_map[gid] = max(1, int(val_raw))
                except ValueError:
                    est_map[gid] = None
            else:
                est_map[gid] = None

        for item in menu.items.all():
            item.is_pickable = item.group_id not in mandatory_ids
            if item.group_id in est_map:
                item.estimated_minutes = est_map[item.group_id]
            item.save(update_fields=["is_pickable", "estimated_minutes"])

        # Empty-selection guard: at least one section must be mandatory OR
        # min_selected >= 1. Warn (do not block) — the author may be mid-edit.
        has_mandatory = menu.items.filter(is_pickable=False).exists()
        if not has_mandatory and menu.min_selected < 1:
            messages.warning(
                request,
                _(
                    "With no mandatory sections and min_selected = 0, a "
                    "participant could end up with an empty survey. Set at "
                    "least one section as mandatory or raise min_selected."
                ),
            )
        messages.success(request, _("Section menu configuration saved."))
        return redirect("surveys:groups", slug=slug)

    # RCT configuration save (step 5). Only meaningful when the survey is
    # in rct layout. Saves allocation strategy + optional seed, and per-arm
    # name / allocation_ratio / group membership.
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_randomised_menu"
        and survey.layout == Survey.Layout.RCT
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = RandomisedMenu.objects.get_or_create(survey=survey)
        strategy = request.POST.get(
            "allocation_strategy", RandomisedMenu.AllocationStrategy.BALANCED
        )
        if strategy in {
            choice[0] for choice in RandomisedMenu.AllocationStrategy.choices
        }:
            menu.allocation_strategy = strategy
        seed_raw = (request.POST.get("seed", "") or "").strip()
        if seed_raw:
            try:
                menu.seed = int(seed_raw)
            except ValueError:
                menu.seed = None
        else:
            menu.seed = None
        menu.save()
        # Per-arm: name, ratio, groups. arm_ids is the list of existing
        # arm IDs submitted from the form.
        arm_ids = [int(x) for x in request.POST.getlist("arm_ids") if str(x).isdigit()]
        for arm_id in arm_ids:
            try:
                arm = menu.arms.get(id=arm_id)
            except RandomisedArm.DoesNotExist:
                continue
            arm.name = (request.POST.get(f"arm_name_{arm_id}", arm.name) or arm.name)[
                :100
            ]
            try:
                arm.allocation_ratio = max(
                    1, int(request.POST.get(f"arm_ratio_{arm_id}", 1))
                )
            except ValueError:
                arm.allocation_ratio = 1
            arm.save(update_fields=["name", "allocation_ratio"])
            group_ids = [
                int(x)
                for x in request.POST.getlist(f"arm_groups_{arm_id}")
                if str(x).isdigit()
            ]
            arm.groups.set(group_ids)
        messages.success(request, _("RCT configuration saved."))
        return redirect("surveys:groups", slug=slug)

    # Add arm (step 5). Creates a new empty arm at the end of the order.
    if (
        request.method == "POST"
        and request.POST.get("action") == "add_arm"
        and survey.layout == Survey.Layout.RCT
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = RandomisedMenu.objects.get_or_create(survey=survey)
        next_order = (menu.arms.aggregate(m=models.Max("order"))["m"] or 0) + 1
        RandomisedArm.objects.create(
            menu=menu, name=f"Arm {next_order}", order=next_order
        )
        messages.success(request, _("Arm added."))
        return redirect("surveys:groups", slug=slug)

    # Remove arm (step 5). Deletes the arm; enrolled participants keep
    # their stored selected_group_ids (SET_NULL on the FK).
    if (
        request.method == "POST"
        and request.POST.get("action") == "remove_arm"
        and survey.layout == Survey.Layout.RCT
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        arm_id_raw = request.POST.get("arm_id", "")
        if arm_id_raw.isdigit():
            menu = getattr(survey, "randomised_menu", None)
            if menu is not None:
                menu.arms.filter(id=int(arm_id_raw)).delete()
                messages.success(request, _("Arm removed."))
        return redirect("surveys:groups", slug=slug)

    # Staged configuration save (step 4). Only meaningful when the survey
    # is in staged layout. Saves the anchor and per-phase name /
    # start_offset_days / end_offset_days / group membership.
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_staged_menu"
        and survey.layout == Survey.Layout.STAGED
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = StagedMenu.objects.get_or_create(survey=survey)
        anchor = request.POST.get("anchor", StagedMenu.Anchor.ENROLMENT)
        if anchor in {choice[0] for choice in StagedMenu.Anchor.choices}:
            menu.anchor = anchor
        menu.save()
        # Per-phase: name, start, end, groups. phase_ids is the list of
        # existing phase IDs submitted from the form.
        phase_ids = [
            int(x) for x in request.POST.getlist("phase_ids") if str(x).isdigit()
        ]
        for phase_id in phase_ids:
            try:
                phase = menu.phases.get(id=phase_id)
            except StagedPhase.DoesNotExist:
                continue
            phase.name = (
                request.POST.get(f"phase_name_{phase_id}", phase.name) or phase.name
            )[:100]
            try:
                phase.start_offset_days = max(
                    0, int(request.POST.get(f"phase_start_{phase_id}", 0))
                )
            except ValueError:
                phase.start_offset_days = 0
            end_raw = (request.POST.get(f"phase_end_{phase_id}", "") or "").strip()
            if end_raw:
                try:
                    phase.end_offset_days = max(1, int(end_raw))
                except ValueError:
                    phase.end_offset_days = None
            else:
                phase.end_offset_days = None
            phase.save(
                update_fields=[
                    "name",
                    "start_offset_days",
                    "end_offset_days",
                ]
            )
            group_ids = [
                int(x)
                for x in request.POST.getlist(f"phase_groups_{phase_id}")
                if str(x).isdigit()
            ]
            phase.groups.set(group_ids)
        messages.success(request, _("Staged configuration saved."))
        return redirect("surveys:groups", slug=slug)

    # Add phase (step 4). Creates a new empty phase at the end of the order.
    if (
        request.method == "POST"
        and request.POST.get("action") == "add_phase"
        and survey.layout == Survey.Layout.STAGED
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = StagedMenu.objects.get_or_create(survey=survey)
        next_order = (menu.phases.aggregate(m=models.Max("order"))["m"] or 0) + 1
        StagedPhase.objects.create(
            menu=menu, name=f"Phase {next_order}", order=next_order
        )
        messages.success(request, _("Phase added."))
        return redirect("surveys:groups", slug=slug)

    # Remove phase (step 4). Deletes the phase. Participants keep their
    # stored selected_group_ids (recomputed on next access anyway).
    if (
        request.method == "POST"
        and request.POST.get("action") == "remove_phase"
        and survey.layout == Survey.Layout.STAGED
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        phase_id_raw = request.POST.get("phase_id", "")
        if phase_id_raw.isdigit():
            menu = getattr(survey, "staged_menu", None)
            if menu is not None:
                menu.phases.filter(id=int(phase_id_raw)).delete()
                messages.success(request, _("Phase removed."))
        return redirect("surveys:groups", slug=slug)

    # Matrix configuration save. Only meaningful when the survey is in
    # matrix layout. Saves the landing-page prompt, order mode, and
    # allow_revisit toggle.
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_matrix_menu"
        and survey.layout == Survey.Layout.MATRIX
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = MatrixMenu.objects.get_or_create(survey=survey)
        menu.prompt_text = (
            request.POST.get("prompt_text", "")
            or "Click a section to begin. You can complete them in any order."
        )[:255]
        order_mode = request.POST.get("order_mode", MatrixMenu.OrderMode.AUTHORED)
        if order_mode in {choice[0] for choice in MatrixMenu.OrderMode.choices}:
            menu.order_mode = order_mode
        menu.allow_revisit = bool(request.POST.get("allow_revisit"))
        menu.save()
        messages.success(request, _("Matrix configuration saved."))
        return redirect("surveys:groups", slug=slug)

    # Delphi configuration save. Only meaningful when the survey is in
    # delphi layout. Saves the anchor, min/max rounds, show_progress,
    # allow_revision, and per-round name / start_offset_days /
    # end_offset_days / group membership.
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_delphi_menu"
        and survey.layout == Survey.Layout.DELPHI
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = DelphiMenu.objects.get_or_create(survey=survey)
        anchor = request.POST.get("anchor", DelphiMenu.Anchor.ENROLMENT)
        if anchor in {choice[0] for choice in DelphiMenu.Anchor.choices}:
            menu.anchor = anchor
        try:
            menu.min_rounds = max(1, int(request.POST.get("min_rounds", 2)))
        except ValueError:
            menu.min_rounds = 2
        try:
            menu.max_rounds = max(
                menu.min_rounds, int(request.POST.get("max_rounds", 3))
            )
        except ValueError:
            menu.max_rounds = 3
        menu.show_progress = bool(request.POST.get("show_progress"))
        menu.allow_revision = bool(request.POST.get("allow_revision"))
        menu.save()
        # Per-round: name, start, end, groups. round_ids is the list of
        # existing round IDs submitted from the form.
        round_ids = [
            int(x) for x in request.POST.getlist("round_ids") if str(x).isdigit()
        ]
        for round_id in round_ids:
            try:
                rnd = menu.rounds.get(id=round_id)
            except DelphiRound.DoesNotExist:
                continue
            rnd.name = (
                request.POST.get(f"round_name_{round_id}", rnd.name) or rnd.name
            )[:100]
            try:
                rnd.start_offset_days = max(
                    0, int(request.POST.get(f"round_start_{round_id}", 0))
                )
            except ValueError:
                rnd.start_offset_days = 0
            end_raw = (request.POST.get(f"round_end_{round_id}", "") or "").strip()
            if end_raw:
                try:
                    rnd.end_offset_days = max(1, int(end_raw))
                except ValueError:
                    rnd.end_offset_days = None
            else:
                rnd.end_offset_days = None
            rnd.save(
                update_fields=[
                    "name",
                    "start_offset_days",
                    "end_offset_days",
                ]
            )
            group_ids = [
                int(x)
                for x in request.POST.getlist(f"round_groups_{round_id}")
                if str(x).isdigit()
            ]
            rnd.groups.set(group_ids)
        messages.success(request, _("Delphi configuration saved."))
        return redirect("surveys:groups", slug=slug)

    # Add round. Creates a new empty round at the end of the order.
    if (
        request.method == "POST"
        and request.POST.get("action") == "add_round"
        and survey.layout == Survey.Layout.DELPHI
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = DelphiMenu.objects.get_or_create(survey=survey)
        next_order = (menu.rounds.aggregate(m=models.Max("order"))["m"] or 0) + 1
        DelphiRound.objects.create(
            menu=menu, name=f"Round {next_order}", order=next_order
        )
        messages.success(request, _("Round added."))
        return redirect("surveys:groups", slug=slug)

    # Remove round. Deletes the round. Participants keep their
    # delphi_round FK (SET_NULL) and selected_group_ids (recomputed on
    # next access anyway).
    if (
        request.method == "POST"
        and request.POST.get("action") == "remove_round"
        and survey.layout == Survey.Layout.DELPHI
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        round_id_raw = request.POST.get("round_id", "")
        if round_id_raw.isdigit():
            menu = getattr(survey, "delphi_menu", None)
            if menu is not None:
                menu.rounds.filter(id=int(round_id_raw)).delete()
                messages.success(request, _("Round removed."))
        return redirect("surveys:groups", slug=slug)

    # Save diary menu configuration.
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_diary_menu"
        and survey.layout == Survey.Layout.DIARY
    ):
        if not can_edit:
            messages.error(
                request, _("You do not have permission to edit this survey.")
            )
            return redirect("surveys:groups", slug=slug)
        menu, _created = DiaryMenu.objects.get_or_create(survey=survey)
        schedule_type = request.POST.get(
            "schedule_type", DiaryMenu.ScheduleType.FIXED_INTERVAL
        )
        if schedule_type in {c[0] for c in DiaryMenu.ScheduleType.choices}:
            menu.schedule_type = schedule_type
        anchor = request.POST.get("anchor", DiaryMenu.Anchor.ENROLMENT)
        if anchor in {c[0] for c in DiaryMenu.Anchor.choices}:
            menu.anchor = anchor
        try:
            menu.interval_hours = int(request.POST.get("interval_hours") or 0) or None
        except ValueError:
            menu.interval_hours = None
        try:
            menu.burst_on_days = int(request.POST.get("burst_on_days") or 0) or None
        except ValueError:
            menu.burst_on_days = None
        try:
            menu.burst_off_days = int(request.POST.get("burst_off_days") or 0) or None
        except ValueError:
            menu.burst_off_days = None
        try:
            menu.compliance_threshold_pct = max(
                1, min(100, int(request.POST.get("compliance_threshold_pct", 80)))
            )
        except ValueError:
            menu.compliance_threshold_pct = 80
        try:
            menu.grace_minutes = max(0, int(request.POST.get("grace_minutes", 30)))
        except ValueError:
            menu.grace_minutes = 30
        menu.show_progress = bool(request.POST.get("show_progress"))
        menu.intro_content = _parse_intro_content_form(request.POST)
        menu.save()
        messages.success(request, _("Diary configuration saved."))
        return redirect("surveys:groups", slug=slug)

    # Respondent categories — add dimension (cross-cutting feature, not a
    # layout). Creates a new RespondentCategory for this survey.
    if (
        request.method == "POST"
        and request.POST.get("action") == "add_respondent_category"
        and can_edit
    ):
        name = (request.POST.get("category_name", "") or "").strip()[:50]
        if not name:
            messages.error(request, _("Please provide a category name."))
            return redirect("surveys:groups", slug=slug)
        # Slugify the name for the dimension key. Do not rebind ``slug`` —
        # it is the survey slug from the URL and every redirect below
        # needs it; shadowing it with the dimension key sends the author to
        # /surveys/<dimension-key>/groups/ and 404s.
        dim_key = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_")
        if not dim_key:
            dim_key = "dimension"
        # Ensure uniqueness within the survey.
        existing = set(survey.respondent_categories.values_list("name", flat=True))
        base = dim_key
        i = 2
        while dim_key in existing:
            dim_key = f"{base}_{i}"
            i += 1
        next_order = (
            survey.respondent_categories.aggregate(m=models.Max("order"))["m"] or 0
        ) + 1
        RespondentCategory.objects.create(
            survey=survey,
            name=dim_key,
            label=name,
            allowed_values=[],
            order=next_order,
        )
        messages.success(request, _("Category added."))
        return redirect("surveys:groups", slug=slug)

    # Respondent categories — save dimension (name, label, allowed_values,
    # resolution_source, source_question, profile_field).
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_respondent_category"
        and can_edit
    ):
        cat_id_raw = request.POST.get("category_id", "")
        if cat_id_raw.isdigit():
            try:
                cat = survey.respondent_categories.get(id=int(cat_id_raw))
            except RespondentCategory.DoesNotExist:
                messages.error(request, _("Category not found."))
                return redirect("surveys:groups", slug=slug)
            label = (request.POST.get(f"label_{cat.id}", "") or "").strip()[:100]
            cat.label = label
            # allowed_values: comma-separated free-text.
            values_raw = (
                request.POST.get(f"allowed_values_{cat.id}", "") or ""
            ).strip()
            cat.allowed_values = (
                [v.strip() for v in values_raw.split(",") if v.strip()]
                if values_raw
                else []
            )
            # resolution_source.
            source = request.POST.get(
                f"resolution_source_{cat.id}",
                RespondentCategory.ResolutionSource.TOKEN,
            )
            if source in {c[0] for c in RespondentCategory.ResolutionSource.choices}:
                cat.resolution_source = source
            # source_question (for self_select). Must belong to this survey —
            # an id from another survey is silently ignored rather than
            # stored, so a crafted POST cannot link a foreign question.
            sq_raw = (request.POST.get(f"source_question_{cat.id}", "") or "").strip()
            if sq_raw.isdigit() and survey.questions.filter(id=int(sq_raw)).exists():
                cat.source_question_id = int(sq_raw)
            else:
                cat.source_question_id = None
            # profile_field (for profile).
            cat.profile_field = (
                request.POST.get(f"profile_field_{cat.id}", "") or ""
            ).strip()[:100]
            # free_text (issue #353): opt out of the roster — token batches
            # type the value instead of picking from allowed_values. Checkboxes
            # submit "on" when ticked and nothing when unticked.
            cat.free_text = request.POST.get(f"free_text_{cat.id}", "") == "on"
            cat.save()
            messages.success(request, _("Category saved."))
        return redirect("surveys:groups", slug=slug)

    # Respondent categories — remove dimension.
    if (
        request.method == "POST"
        and request.POST.get("action") == "remove_respondent_category"
        and can_edit
    ):
        cat_id_raw = request.POST.get("category_id", "")
        if cat_id_raw.isdigit():
            survey.respondent_categories.filter(id=int(cat_id_raw)).delete()
            messages.success(request, _("Category removed."))
        return redirect("surveys:groups", slug=slug)

    # Respondent categories — save group required_categories (the
    # "Visible to" control on each section). Saves required_categories on
    # each group from the form.
    if (
        request.method == "POST"
        and request.POST.get("action") == "save_group_categories"
        and can_edit
    ):
        for g in survey.question_groups.all():
            rules: dict[str, list[str]] = {}
            for cat in survey.respondent_categories.all():
                checked = request.POST.getlist(f"group_{g.id}_cat_{cat.id}")
                if checked:
                    rules[cat.name] = [v for v in checked if v]
            g.required_categories = rules
            g.save(update_fields=["required_categories"])
        messages.success(request, _("Section visibility saved."))
        return redirect("surveys:groups", slug=slug)

    groups_qs = survey.question_groups.annotate(
        q_count=models.Count(
            "surveyquestion", filter=models.Q(surveyquestion__survey=survey)
        )
    )
    # Apply saved order with same fallback semantics used in runtime rendering
    order_ids = _resolved_group_order_ids(survey)
    groups_map = {g.id: g for g in groups_qs}
    ordered = [groups_map[g_id] for g_id in order_ids if g_id in groups_map]
    remaining = [g for g in groups_qs if g.id not in order_ids]
    groups = ordered + sorted(remaining, key=lambda g: ((g.name or "").lower(), g.id))
    # Apply style overrides so navigation reflects survey branding while managing groups
    style = survey.style or {}
    brand_overrides = _sanitise_brand_overrides(
        {
            "title": style.get("title"),
            "icon_url": style.get("icon_url"),
            "theme_name": style.get("theme_name"),
            "font_heading": style.get("font_heading"),
            "font_body": style.get("font_body"),
            "primary_hex": style.get("primary_color"),
            "font_css_url": style.get("font_css_url"),
        }
    )
    # Repeat info — shared helper used by both the builder rail and organiser.
    repeat_info = _build_repeat_info(survey, groups)

    existing_repeats = list(
        CollectionDefinition.objects.filter(survey=survey).order_by("name")
    )

    # Check if survey is in readonly mode due to tier downgrade
    patient_data_readonly = survey.is_patient_data_readonly()
    if patient_data_readonly:
        # Override can_edit for patient data surveys owned by downgraded users
        can_edit = False
        messages.warning(
            request,
            _(
                "This survey contains patient data and is currently read-only. "
                "Your account tier does not include patient data collection. "
                "Upgrade to Pro or higher to edit this survey."
            ),
        )

    # Content block warnings (all layouts). Non-blocking — surfaced on the
    # Organise page. A SHOW/HIDE condition targeting a content block is odd
    # (content blocks have no answer and can't trigger conditions), so warn
    # the author. JUMP_TO a content block is fine (just renders the block).
    content_block_warnings: list[str] = []
    content_block_ids = set(
        survey.questions.filter(type=SurveyQuestion.Types.CONTENT_BLOCK).values_list(
            "id", flat=True
        )
    )
    if content_block_ids:
        show_hide_on_content_blocks = SurveyQuestionCondition.objects.filter(
            target_question_id__in=content_block_ids,
            action__in=[
                SurveyQuestionCondition.Action.SHOW,
                SurveyQuestionCondition.Action.HIDE,
            ],
        ).select_related("question", "target_question")
        for cond in show_hide_on_content_blocks:
            action_label = (
                "show" if cond.action == SurveyQuestionCondition.Action.SHOW else "hide"
            )
            content_block_warnings.append(
                _(
                    "Branching condition on '%(source)s' uses %(action)s on "
                    "the content block '%(target)s'. Content blocks have no "
                    "answer — consider using jump_to instead."
                )
                % {
                    "source": cond.question.text[:50],
                    "action": action_label,
                    "target": cond.target_question.text[:50],
                }
            )

    # Section menu configuration (only for section_menu layout). Sync items
    # so the config card shows one row per current survey group.
    section_menu = None
    section_menu_items_by_group: dict[int, SectionMenuItem] = {}
    section_menu_warnings: list[str] = []
    if survey.layout == Survey.Layout.SECTION_MENU:
        section_menu, _created = SectionMenu.objects.get_or_create(survey=survey)
        _sync_section_menu_items(section_menu, survey)
        section_menu_items_by_group = {
            item.group_id: item for item in section_menu.items.all()
        }
        # Warning: branching conditions that target pickable sections
        # (dead branches if the participant doesn't pick that section).
        # Check both target_group (section jumps) and target_question
        # (question jumps into a pickable section).
        pickable_group_ids = set(
            section_menu.items.filter(is_pickable=True).values_list(
                "group_id", flat=True
            )
        )
        if pickable_group_ids:
            dead_branches = (
                SurveyQuestionCondition.objects.filter(
                    action=SurveyQuestionCondition.Action.JUMP_TO,
                )
                .filter(
                    Q(target_group_id__in=pickable_group_ids)
                    | Q(target_question__group_id__in=pickable_group_ids)
                )
                .select_related("target_group", "question", "target_question__group")
            )
            for cond in dead_branches:
                target_name = (
                    cond.target_group.name
                    if cond.target_group
                    else (
                        cond.target_question.group.name
                        if cond.target_question and cond.target_question.group
                        else "unknown"
                    )
                )
                section_menu_warnings.append(
                    _(
                        "Branching condition on '%(question)s' targets "
                        "the pickable section '%(section)s' — it will be "
                        "skipped if the participant doesn't pick it."
                    )
                    % {
                        "question": cond.question.text[:50],
                        "section": target_name,
                    }
                )

    # RCT configuration (only for rct layout). Ensure the menu has at
    # least two default arms so a freshly-switched survey is configurable.
    randomised_menu = None
    randomised_arms: list[RandomisedArm] = []
    randomised_strategy_choices = RandomisedMenu.AllocationStrategy.choices
    if survey.layout == Survey.Layout.RCT:
        randomised_menu, _created = RandomisedMenu.objects.get_or_create(survey=survey)
        if randomised_menu.arms.count() == 0:
            RandomisedArm.objects.create(
                menu=randomised_menu, name="Intervention", order=1
            )
            RandomisedArm.objects.create(menu=randomised_menu, name="Control", order=2)
        randomised_arms = list(
            randomised_menu.arms.order_by("order", "id").prefetch_related("groups")
        )
    # Precompute arm → set of group IDs for the template's checkbox
    # membership check (Django templates can't call values_list directly).
    arm_group_ids: dict[int, set[int]] = {
        arm.id: set(arm.groups.values_list("id", flat=True)) for arm in randomised_arms
    }
    # RCT warnings (step 7). Non-blocking — surfaced on the Organise page
    # configuration card so the author can fix the configuration before
    # publishing.
    randomised_warnings: list[str] = []
    if survey.layout == Survey.Layout.RCT and randomised_menu is not None:
        arms = randomised_arms
        all_group_ids = {g.id for g in groups}
        if len(arms) == 1:
            randomised_warnings.append(
                _(
                    "Only one arm is configured. A randomised trial with a "
                    "single arm is degenerate — add a second arm."
                )
            )
        # Allocation ratio sum zero.
        if arms and all(a.allocation_ratio == 0 for a in arms):
            randomised_warnings.append(
                _(
                    "Every arm has allocation ratio 0. Set at least one arm's "
                    "ratio to 1 or higher."
                )
            )
        # Unreachable sections: groups not in any arm.
        if arms:
            reachable = set()
            for a in arms:
                reachable.update(a.groups.values_list("id", flat=True))
            unreachable = all_group_ids - reachable
            if unreachable:
                unreachable_names = sorted(
                    g.name for g in groups if g.id in unreachable
                )
                for name in unreachable_names:
                    randomised_warnings.append(
                        _(
                            "Section '%(section)s' is not in any arm — no "
                            "participant will see it."
                        )
                        % {"section": name}
                    )
        # All arms share the same group set → structurally identical to linear.
        if len(arms) >= 2:
            group_sets = [set(a.groups.values_list("id", flat=True)) for a in arms]
            if all(gs == group_sets[0] for gs in group_sets):
                randomised_warnings.append(
                    _(
                        "All arms share the same sections — this RCT is "
                        "structurally identical to a linear survey."
                    )
                )
        # Branching targets an arm-exclusive section (dead branch).
        if arms:
            # Build a map group_id → arms that contain it.
            group_to_arms: dict[int, set[int]] = {}
            for a in arms:
                for gid in a.groups.values_list("id", flat=True):
                    group_to_arms.setdefault(gid, set()).add(a.id)
            arm_exclusive_group_ids = {
                gid for gid, arms_with in group_to_arms.items() if len(arms_with) == 1
            }
            if arm_exclusive_group_ids:
                dead_branches = (
                    SurveyQuestionCondition.objects.filter(
                        action=SurveyQuestionCondition.Action.JUMP_TO,
                    )
                    .filter(
                        Q(target_group_id__in=arm_exclusive_group_ids)
                        | Q(target_question__group_id__in=arm_exclusive_group_ids)
                    )
                    .select_related(
                        "target_group", "question", "target_question__group"
                    )
                )
                for cond in dead_branches:
                    target_name = (
                        cond.target_group.name
                        if cond.target_group
                        else (
                            cond.target_question.group.name
                            if cond.target_question and cond.target_question.group
                            else "unknown"
                        )
                    )
                    randomised_warnings.append(
                        _(
                            "Branching condition on '%(question)s' targets "
                            "the arm-exclusive section '%(section)s' — it will "
                            "be a dead branch for participants in other arms."
                        )
                        % {
                            "question": cond.question.text[:50],
                            "section": target_name,
                        }
                    )

    # Staged configuration (only for staged layout). Ensure the menu exists
    # so a freshly-switched survey is configurable.
    staged_menu = None
    staged_phases: list[StagedPhase] = []
    staged_anchor_choices = StagedMenu.Anchor.choices
    if survey.layout == Survey.Layout.STAGED:
        staged_menu, _created = StagedMenu.objects.get_or_create(survey=survey)
        staged_phases = list(
            staged_menu.phases.order_by("order", "id").prefetch_related("groups")
        )
    # Precompute phase → set of group IDs for the template's checkbox
    # membership check (Django templates can't call values_list directly).
    staged_phase_group_ids: dict[int, set[int]] = {
        phase.id: set(phase.groups.values_list("id", flat=True))
        for phase in staged_phases
    }
    # Staged warnings (step 5). Non-blocking — surfaced on the Organise
    # page configuration card so the author can fix the configuration
    # before publishing.
    staged_warnings: list[str] = []
    if survey.layout == Survey.Layout.STAGED and staged_menu is not None:
        phases = staged_phases
        all_group_ids = {g.id for g in groups}
        # No phases configured.
        if not phases:
            staged_warnings.append(
                _(
                    "No phases are configured. Add at least one phase and "
                    "assign sections to it."
                )
            )
        # Single phase — a longitudinal survey with one phase is
        # degenerate (structurally identical to linear).
        if len(phases) == 1:
            staged_warnings.append(
                _(
                    "Only one phase is configured. A staged survey with a "
                    "single phase is structurally identical to a linear "
                    "survey — add a second phase."
                )
            )
        # survey_open anchor with no Survey.start_at: anchor is None, so
        # nothing ever opens.
        if (
            staged_menu.anchor == StagedMenu.Anchor.SURVEY_OPEN
            and survey.start_at is None
        ):
            staged_warnings.append(
                _(
                    "Phase windows are measured from the survey open date, "
                    "but this survey has no start date. Set a start date or "
                    "switch the anchor to 'From participant enrolment'."
                )
            )
        # Unreachable sections: groups not in any phase.
        if phases:
            reachable: set[int] = set()
            for p in phases:
                reachable.update(p.groups.values_list("id", flat=True))
            unreachable = all_group_ids - reachable
            if unreachable:
                unreachable_names = sorted(
                    g.name for g in groups if g.id in unreachable
                )
                for name in unreachable_names:
                    staged_warnings.append(
                        _(
                            "Section '%(section)s' is not in any phase — no "
                            "participant will see it."
                        )
                        % {"section": name}
                    )
        # Overlapping phase windows for the same group: a group in two
        # phases whose windows overlap is ambiguous (the runtime unions
        # them, so it stays open across both — usually fine, but worth
        # flagging so the author knows the windows overlap).
        if len(phases) >= 2:
            # Build group → list of (phase, start, end) for overlap checks.
            group_phases: dict[int, list[tuple[StagedPhase, int, int | None]]] = {}
            for p in phases:
                for gid in p.groups.values_list("id", flat=True):
                    group_phases.setdefault(gid, []).append(
                        (p, p.start_offset_days, p.end_offset_days)
                    )
            for gid, entries in group_phases.items():
                if len(entries) < 2:
                    continue
                # Check pairwise overlap of [start, end) windows. end=None
                # is treated as infinity.
                for i in range(len(entries)):
                    for j in range(i + 1, len(entries)):
                        _pa, s1, e1 = entries[i]
                        _pb, s2, e2 = entries[j]
                        # Overlap unless one ends before the other starts.
                        e1_eff = e1 if e1 is not None else float("inf")
                        e2_eff = e2 if e2 is not None else float("inf")
                        if s1 < e2_eff and s2 < e1_eff:
                            group_name = next(
                                (g.name for g in groups if g.id == gid),
                                "unknown",
                            )
                            staged_warnings.append(
                                _(
                                    "Section '%(section)s' is in two phases "
                                    "whose windows overlap — it will stay "
                                    "open across both. Merge the phases or "
                                    "adjust the windows if this is "
                                    "unintended."
                                )
                                % {"section": group_name}
                            )
                            break
                    else:
                        continue
                    break
        # Branching targets a section that is only in a phase that isn't
        # currently open (a dead branch at this moment). We flag jumps into
        # any phased section — the runtime will skip them when the phase
        # is closed. Non-blocking; links to Survey Map for review.
        if phases:
            phased_group_ids: set[int] = set()
            for p in phases:
                phased_group_ids.update(p.groups.values_list("id", flat=True))
            if phased_group_ids:
                dead_branches = (
                    SurveyQuestionCondition.objects.filter(
                        action=SurveyQuestionCondition.Action.JUMP_TO,
                    )
                    .filter(
                        Q(target_group_id__in=phased_group_ids)
                        | Q(target_question__group_id__in=phased_group_ids)
                    )
                    .select_related(
                        "target_group", "question", "target_question__group"
                    )
                )
                for cond in dead_branches:
                    target_name = (
                        cond.target_group.name
                        if cond.target_group
                        else (
                            cond.target_question.group.name
                            if cond.target_question and cond.target_question.group
                            else "unknown"
                        )
                    )
                    staged_warnings.append(
                        _(
                            "Branching condition on '%(question)s' targets "
                            "the phased section '%(section)s' — it will be "
                            "skipped when that phase is closed."
                        )
                        % {
                            "question": cond.question.text[:50],
                            "section": target_name,
                        }
                    )

    # Matrix configuration (only for matrix layout). Ensure the menu exists
    # so a freshly-switched survey is configurable.
    matrix_menu = None
    matrix_order_mode_choices = MatrixMenu.OrderMode.choices
    if survey.layout == Survey.Layout.MATRIX:
        matrix_menu, _created = MatrixMenu.objects.get_or_create(survey=survey)
    # Matrix warnings. Non-blocking — surfaced on the Organise page
    # configuration card.
    matrix_warnings: list[str] = []
    if survey.layout == Survey.Layout.MATRIX and matrix_menu is not None:
        # Single-section guard: matrix with < 2 sections is pointless.
        if survey.question_groups.count() < 2:
            matrix_warnings.append(
                _(
                    "Matrix layout needs at least 2 sections to be useful. "
                    "Add more sections first."
                )
            )
        # Cross-section branching: a jump_to that targets a question in a
        # different section is meaningless in matrix (the participant
        # navigates via the landing page, not linearly). Same-section jumps
        # work normally. Non-blocking; links to Survey Map for review.
        all_group_ids = {g.id for g in groups}
        if all_group_ids:
            dead_branches = (
                SurveyQuestionCondition.objects.filter(
                    action=SurveyQuestionCondition.Action.JUMP_TO,
                )
                .exclude(question__group_id=models.F("target_group_id"))
                .select_related(
                    "target_group",
                    "question",
                    "question__group",
                    "target_question",
                    "target_question__group",
                )
            )
            for cond in dead_branches:
                target_name = (
                    cond.target_group.name
                    if cond.target_group
                    else (
                        cond.target_question.group.name
                        if cond.target_question and cond.target_question.group
                        else "unknown"
                    )
                )
                matrix_warnings.append(
                    _(
                        "Branching condition on '%(question)s' targets a "
                        "different section ('%(section)s'). In matrix layout, "
                        "participants navigate freely between sections — cross-"
                        "section jumps are ignored."
                    )
                    % {
                        "question": cond.question.text[:50],
                        "section": target_name,
                    }
                )

    # Delphi configuration (only for delphi layout). Ensure the menu exists
    # so a freshly-switched survey is configurable.
    delphi_menu = None
    delphi_rounds: list[DelphiRound] = []
    delphi_anchor_choices = DelphiMenu.Anchor.choices
    if survey.layout == Survey.Layout.DELPHI:
        delphi_menu, _created = DelphiMenu.objects.get_or_create(survey=survey)
        delphi_rounds = list(
            delphi_menu.rounds.order_by("order", "id").prefetch_related("groups")
        )
    # Precompute round → set of group IDs for the template's checkbox
    # membership check.
    delphi_round_group_ids: dict[int, set[int]] = {
        rnd.id: set(rnd.groups.values_list("id", flat=True)) for rnd in delphi_rounds
    }
    # Delphi warnings. Non-blocking — surfaced on the Organise page
    # configuration card.
    delphi_warnings: list[str] = []
    if survey.layout == Survey.Layout.DELPHI and delphi_menu is not None:
        rounds = delphi_rounds
        all_group_ids = {g.id for g in groups}
        # No rounds configured.
        if not rounds:
            delphi_warnings.append(
                _(
                    "No rounds are configured. Add at least one round and "
                    "assign sections to it."
                )
            )
        # Single round — a Delphi survey with one round is degenerate
        # (structurally identical to linear).
        if len(rounds) == 1:
            delphi_warnings.append(
                _(
                    "Only one round is configured. A Delphi survey with a "
                    "single round is structurally identical to a linear "
                    "survey — add a second round."
                )
            )
        # survey_open anchor with no Survey.start_at.
        if (
            delphi_menu.anchor == DelphiMenu.Anchor.SURVEY_OPEN
            and survey.start_at is None
        ):
            delphi_warnings.append(
                _(
                    "Round windows are measured from the survey open date, "
                    "but this survey has no start date. Set a start date or "
                    "switch the anchor to 'From participant enrolment'."
                )
            )
        # Unreachable sections: groups not in any round.
        if rounds:
            reachable: set[int] = set()
            for r in rounds:
                reachable.update(r.groups.values_list("id", flat=True))
            unreachable = all_group_ids - reachable
            if unreachable:
                unreachable_names = sorted(
                    g.name for g in groups if g.id in unreachable
                )
                for name in unreachable_names:
                    delphi_warnings.append(
                        _(
                            "Section '%(section)s' is not in any round — no "
                            "participant will see it."
                        )
                        % {"section": name}
                    )
        # Overlapping round windows for the same group.
        if len(rounds) >= 2:
            group_rounds: dict[int, list[tuple[DelphiRound, int, int | None]]] = {}
            for r in rounds:
                for gid in r.groups.values_list("id", flat=True):
                    group_rounds.setdefault(gid, []).append(
                        (r, r.start_offset_days, r.end_offset_days)
                    )
            for gid, entries in group_rounds.items():
                if len(entries) < 2:
                    continue
                for i in range(len(entries)):
                    for j in range(i + 1, len(entries)):
                        _ra, s1, e1 = entries[i]
                        _rb, s2, e2 = entries[j]
                        e1_eff = e1 if e1 is not None else float("inf")
                        e2_eff = e2 if e2 is not None else float("inf")
                        if s1 < e2_eff and s2 < e1_eff:
                            group_name = next(
                                (g.name for g in groups if g.id == gid),
                                "unknown",
                            )
                            delphi_warnings.append(
                                _(
                                    "Section '%(section)s' is in two rounds "
                                    "whose windows overlap — it will stay "
                                    "open across both. Merge the rounds or "
                                    "adjust the windows if this is "
                                    "unintended."
                                )
                                % {"section": group_name}
                            )
                            break
                    else:
                        continue
                    break
        # Branching targets a section that is only in a round that isn't
        # currently open (a dead branch at this moment).
        if rounds:
            rounded_group_ids: set[int] = set()
            for r in rounds:
                rounded_group_ids.update(r.groups.values_list("id", flat=True))
            if rounded_group_ids:
                dead_branches = (
                    SurveyQuestionCondition.objects.filter(
                        action=SurveyQuestionCondition.Action.JUMP_TO,
                    )
                    .filter(
                        Q(target_group_id__in=rounded_group_ids)
                        | Q(target_question__group_id__in=rounded_group_ids)
                    )
                    .select_related(
                        "target_group", "question", "target_question__group"
                    )
                )
                for cond in dead_branches:
                    target_name = (
                        cond.target_group.name
                        if cond.target_group
                        else (
                            cond.target_question.group.name
                            if cond.target_question and cond.target_question.group
                            else "unknown"
                        )
                    )
                    delphi_warnings.append(
                        _(
                            "Branching condition on '%(question)s' targets "
                            "the round section '%(section)s' — it will be "
                            "skipped when that round is closed."
                        )
                        % {
                            "question": cond.question.text[:50],
                            "section": target_name,
                        }
                    )

    # Diary configuration (only for diary layout). Ensure the menu exists
    # so a freshly-switched survey is configurable.
    diary_menu = None
    diary_schedule_choices = DiaryMenu.ScheduleType.choices
    diary_anchor_choices = DiaryMenu.Anchor.choices
    if survey.layout == Survey.Layout.DIARY:
        diary_menu, _created = DiaryMenu.objects.get_or_create(survey=survey)
    # Diary warnings. Non-blocking — surfaced on the Organise page
    # configuration card.
    diary_warnings: list[str] = []
    if survey.layout == Survey.Layout.DIARY and diary_menu is not None:
        # fixed_interval with no interval_hours.
        if (
            diary_menu.schedule_type == DiaryMenu.ScheduleType.FIXED_INTERVAL
            and not diary_menu.interval_hours
        ):
            diary_warnings.append(
                _(
                    "Fixed interval schedule has no interval set. Enter the "
                    "hours between windows (e.g. 6 for 4×/day)."
                )
            )
        # burst with no on_days.
        if (
            diary_menu.schedule_type == DiaryMenu.ScheduleType.BURST
            and not diary_menu.burst_on_days
        ):
            diary_warnings.append(
                _(
                    "Burst schedule has no on-days set. Enter the number of "
                    "on-days in each cycle (e.g. 7)."
                )
            )
        # survey_open anchor with no Survey.start_at.
        if (
            diary_menu.anchor == DiaryMenu.Anchor.SURVEY_OPEN
            and survey.start_at is None
        ):
            diary_warnings.append(
                _(
                    "Window times are measured from the survey open date, "
                    "but this survey has no start date. Set a start date or "
                    "switch the anchor to 'From participant enrolment'."
                )
            )
        # Branching targets a diary section (meaningless across entries).
        diary_group_ids = {g.id for g in groups}
        if diary_group_ids:
            dead_branches = (
                SurveyQuestionCondition.objects.filter(
                    action=SurveyQuestionCondition.Action.JUMP_TO,
                )
                .filter(
                    Q(target_group_id__in=diary_group_ids)
                    | Q(target_question__group_id__in=diary_group_ids)
                )
                .select_related("target_group", "question", "target_question__group")
            )
            for cond in dead_branches:
                target_name = (
                    cond.target_group.name
                    if cond.target_group
                    else (
                        cond.target_question.group.name
                        if cond.target_question and cond.target_question.group
                        else "unknown"
                    )
                )
                diary_warnings.append(
                    _(
                        "Branching condition on '%(question)s' targets "
                        "section '%(section)s' — branching across diary "
                        "entries has no effect."
                    )
                    % {
                        "question": cond.question.text[:50],
                        "section": target_name,
                    }
                )

    ctx = {
        "survey": survey,
        "groups": groups,
        "can_edit": can_edit,
        "repeat_info": repeat_info,
        "existing_repeats": existing_repeats,
        "patient_data_readonly": patient_data_readonly,
        # Layout (see docs/survey-layouts.md). The Organise page is the home
        # for survey-shape decisions, so the layout picker lives here.
        "layout_choices": Survey.Layout.choices,
        "section_count": survey.question_groups.count(),
        # Section menu config (step 4). None for linear surveys.
        "section_menu": section_menu,
        "section_menu_items_by_group": section_menu_items_by_group,
        "section_menu_order_modes": SectionMenu.OrderMode.choices,
        "section_menu_warnings": section_menu_warnings,
        "content_block_warnings": content_block_warnings,
        # RCT config (step 5). None for non-RCT surveys.
        "randomised_menu": randomised_menu,
        "randomised_arms": randomised_arms,
        "randomised_strategy_choices": randomised_strategy_choices,
        "arm_group_ids": arm_group_ids,
        "randomised_warnings": randomised_warnings,
        # Staged config (step 4). None for non-staged surveys.
        "staged_menu": staged_menu,
        "staged_phases": staged_phases,
        "staged_anchor_choices": staged_anchor_choices,
        "staged_phase_group_ids": staged_phase_group_ids,
        "staged_warnings": staged_warnings,
        # Matrix config. None for non-matrix surveys.
        "matrix_menu": matrix_menu,
        "matrix_order_mode_choices": matrix_order_mode_choices,
        "matrix_warnings": matrix_warnings,
        # Delphi config. None for non-delphi surveys.
        "delphi_menu": delphi_menu,
        "delphi_rounds": delphi_rounds,
        "delphi_anchor_choices": delphi_anchor_choices,
        "delphi_round_group_ids": delphi_round_group_ids,
        "delphi_warnings": delphi_warnings,
        # Diary config. None for non-diary surveys.
        "diary_menu": diary_menu,
        "diary_schedule_choices": diary_schedule_choices,
        "diary_anchor_choices": diary_anchor_choices,
        "diary_warnings": diary_warnings,
        # Respondent categories (cross-cutting feature, not a layout).
        # Available for any layout; empty list for surveys with no
        # RespondentCategory rows.
        "respondent_categories": list(
            survey.respondent_categories.order_by("order", "id")
        ),
        # The Organise page select only offers the three workable sources.
        # PROFILE is hidden until profile-based resolution has meaningful
        # fields to offer — UserProfile currently holds billing/tier fields
        # only, and org-membership resolution is the documented follow-up.
        # Existing profile-source dimensions (outline import) still render
        # their option via the template so saving does not silently flip
        # them to another source.
        "respondent_category_resolution_choices": [
            choice
            for choice in RespondentCategory.ResolutionSource.choices
            if choice[0] != RespondentCategory.ResolutionSource.PROFILE
        ],
        # Choice-type questions eligible as self-select sources: the
        # participant's answer becomes the dimension value, so it must be a
        # single discrete choice (multi-select and free-text answers cannot).
        "respondent_category_questions": list(
            survey.questions.filter(
                type__in=[
                    SurveyQuestion.Types.MULTIPLE_CHOICE_SINGLE,
                    SurveyQuestion.Types.LIKERT,
                    SurveyQuestion.Types.YESNO,
                    SurveyQuestion.Types.DROPDOWN,
                    SurveyQuestion.Types.IMAGE_CHOICE,
                ]
            ).order_by("order", "id")
        ),
        # Layout tier gating (see tier_limits.py allowed_layouts). The
        # survey context lets Project passes see their premium-survey set.
        "allowed_layouts": get_allowed_layouts(request.user, survey=survey),
    }
    if any(
        v for k, v in brand_overrides.items() if k != "primary_hex"
    ) or brand_overrides.get("primary_hex"):
        # Management pages always use platform fonts (heading/body/font CSS).
        # Only non-font branding (title, icon, theme, primary colour) may be
        # overridden per-survey; survey fonts apply on respondent-facing pages.
        base_brand = platform_branding(request)["brand"]
        ctx["brand"] = {
            **base_brand,
            "title": brand_overrides.get("title") or base_brand["title"],
            "icon_url": brand_overrides.get("icon_url") or base_brand["icon_url"],
            "theme_name": brand_overrides.get("theme_name") or base_brand["theme_name"],
            "primary": hex_to_oklch(brand_overrides.get("primary_hex") or ""),
        }
    return render(request, "surveys/groups.html", ctx)


@login_required
@require_http_methods(["POST"])
def survey_groups_repeat_create(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Create a repeat (CollectionDefinition) from selected groups.
    Optional parent_id nests this repeat one level under an existing repeat.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    name = (request.POST.get("name") or "").strip()
    next_url = request.POST.get("next") or ""
    redirect_url = (
        next_url
        if next_url
        and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}
        )
        else reverse("surveys:groups", kwargs={"slug": slug})
    )
    if not name:
        messages.error(request, "Please provide a name for the repeat.")
        return redirect(redirect_url)
    min_count = request.POST.get("min_count") or "0"
    max_count_raw = (request.POST.get("max_count") or "").strip().lower()
    max_count: int | None
    if max_count_raw in ("", "unlimited", "-1"):
        max_count = None
    else:
        try:
            max_count = int(max_count_raw)
            if max_count < 1:
                max_count = None
        except Exception:
            max_count = None
    # Cardinality: one iff max_count == 1
    cardinality = (
        CollectionDefinition.Cardinality.ONE
        if (max_count == 1)
        else CollectionDefinition.Cardinality.MANY
    )

    # Parse group ids
    gids_csv = request.POST.get("group_ids", "")
    gid_list = [int(x) for x in gids_csv.split(",") if x.isdigit()]
    # Keep only those attached to this survey
    valid_ids = set(
        survey.question_groups.filter(id__in=gid_list).values_list("id", flat=True)
    )
    gid_list = [g for g in gid_list if g in valid_ids]
    if not gid_list:
        messages.error(request, "Select at least one group to include in the repeat.")
        return redirect(redirect_url)

    # Ensure unique key per survey
    def _unique_key(base: str) -> str:
        k = slugify(base)
        if not k:
            k = "repeat"
        cand = k
        i = 2
        while CollectionDefinition.objects.filter(survey=survey, key=cand).exists():
            cand = f"{k}-{i}"
            i += 1
        return cand

    cd = CollectionDefinition(
        survey=survey,
        key=_unique_key(name),
        name=name,
        cardinality=cardinality,
        min_count=int(min_count) if str(min_count).isdigit() else 0,
        max_count=max_count,
    )
    # Optional parent
    parent_id = request.POST.get("parent_id")
    if parent_id and str(parent_id).isdigit():
        parent = CollectionDefinition.objects.filter(
            id=int(parent_id), survey=survey
        ).first()
        if parent:
            cd.parent = parent
    try:
        cd.full_clean()
    except Exception as e:
        messages.error(request, f"Invalid repeat configuration: {e}")
        return redirect(redirect_url)
    cd.save()

    # Create items in the order provided
    # Keep current ordering of groups in the survey where possible
    order_index = 0
    for gid in gid_list:
        grp = survey.question_groups.filter(id=gid).first()
        if not grp:
            continue
        CollectionItem.objects.create(
            collection=cd,
            item_type=CollectionItem.ItemType.GROUP,
            group=grp,
            order=order_index,
        )
        order_index += 1

    # If we set a parent, add this as a child item under the parent
    if cd.parent_id:
        max_item_order = (
            CollectionItem.objects.filter(collection=cd.parent)
            .order_by("-order")
            .values_list("order", flat=True)
            .first()
        )
        next_idx = (max_item_order + 1) if max_item_order is not None else 0
        CollectionItem.objects.create(
            collection=cd.parent,
            item_type=CollectionItem.ItemType.COLLECTION,
            child_collection=cd,
            order=next_idx,
        )

    messages.success(request, "Repeat created and groups added.")
    next_url = request.POST.get("next") or ""
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}
    ):
        return redirect(next_url)
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["POST"])
def survey_group_repeat_remove(
    request: HttpRequest, slug: str, gid: int
) -> HttpResponse:
    """Remove the given group from any repeats (collections) in this survey.

    If a collection becomes empty after removal, delete it as well. This provides
    a simple toggle-like UX from the Groups page to undo a repeat association.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid)
    # Only allow removing if the group is attached to this survey
    if not survey.question_groups.filter(id=group.id).exists():
        return HttpResponse(status=404)

    # Remove items linking this group within this survey's collections
    items_qs = CollectionItem.objects.filter(
        collection__survey=survey, item_type=CollectionItem.ItemType.GROUP, group=group
    )
    affected_collections = set(items_qs.values_list("collection_id", flat=True))
    deleted, _ = items_qs.delete()

    # Re-number remaining items per affected collection and delete empties
    for cid in affected_collections:
        col = CollectionDefinition.objects.filter(id=cid, survey=survey).first()
        if not col:
            continue
        remaining = list(col.items.order_by("order", "id"))
        if not remaining:
            # If this collection is a child of a parent collection, remove its link too
            CollectionItem.objects.filter(child_collection=col).delete()
            col.delete()
            continue
        # Compact orders
        for idx, it in enumerate(remaining):
            if it.order != idx:
                it.order = idx
                it.save(update_fields=["order"])

    if deleted:
        messages.success(request, "Group removed from repeat.")
    else:
        messages.info(request, "This group was not part of a repeat.")
    next_url = request.POST.get("next") or ""
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}
    ):
        return redirect(next_url)
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["POST"])
def survey_groups_repeat_remove(request: HttpRequest, slug: str) -> HttpResponse:
    """Remove multiple groups from their repeats (collections) in this survey.

    Accepts a comma-separated list of group IDs in POST data.
    If a collection becomes empty after removal, delete it as well.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    group_ids_raw = request.POST.get("group_ids", "")
    group_ids = [int(i) for i in group_ids_raw.split(",") if i.isdigit()]

    if not group_ids:
        messages.info(request, "No groups selected.")
        return redirect("surveys:groups", slug=slug)

    # Filter to groups that belong to this survey
    valid_groups = survey.question_groups.filter(id__in=group_ids)
    valid_ids = set(valid_groups.values_list("id", flat=True))

    if not valid_ids:
        messages.info(request, "Selected groups not found in this survey.")
        return redirect("surveys:groups", slug=slug)

    # Remove items linking these groups within this survey's collections
    items_qs = CollectionItem.objects.filter(
        collection__survey=survey,
        item_type=CollectionItem.ItemType.GROUP,
        group_id__in=valid_ids,
    )
    affected_collections = set(items_qs.values_list("collection_id", flat=True))
    deleted, _ = items_qs.delete()

    # Re-number remaining items per affected collection and delete empties
    for cid in affected_collections:
        col = CollectionDefinition.objects.filter(id=cid, survey=survey).first()
        if not col:
            continue
        remaining = list(col.items.order_by("order", "id"))
        if not remaining:
            # If this collection is a child of a parent collection, remove its link too
            CollectionItem.objects.filter(child_collection=col).delete()
            col.delete()
            continue
        # Compact orders
        for idx, it in enumerate(remaining):
            if it.order != idx:
                it.order = idx
                it.save(update_fields=["order"])

    if deleted:
        count = len(valid_ids)
        if count == 1:
            messages.success(request, "Group removed from repeat.")
        else:
            messages.success(request, f"{count} groups removed from their repeats.")
    else:
        messages.info(request, "Selected groups were not part of any repeats.")
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["POST"])
def survey_groups_repeat_edit(request: HttpRequest, slug: str) -> HttpResponse:
    """Edit an existing repeat (collection) settings: name, min/max counts."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    collection_id = request.POST.get("collection_id")
    if not collection_id:
        messages.error(request, "No repeat specified.")
        return redirect("surveys:groups", slug=slug)

    try:
        collection_id = int(collection_id)
    except ValueError:
        messages.error(request, "Invalid repeat ID.")
        return redirect("surveys:groups", slug=slug)

    collection = CollectionDefinition.objects.filter(
        id=collection_id, survey=survey
    ).first()
    if not collection:
        messages.error(request, "Repeat not found.")
        return redirect("surveys:groups", slug=slug)

    # Update fields
    name = request.POST.get("name", "").strip()
    if name:
        collection.name = name

    min_count_raw = request.POST.get("min_count", "0")
    try:
        collection.min_count = int(min_count_raw) if min_count_raw else 0
    except ValueError:
        collection.min_count = 0

    max_count_raw = request.POST.get("max_count", "")
    if max_count_raw:
        try:
            collection.max_count = int(max_count_raw)
        except ValueError:
            collection.max_count = None
    else:
        collection.max_count = None

    collection.save(update_fields=["name", "min_count", "max_count"])
    messages.success(request, f"Repeat '{collection.name}' updated.")
    next_url = request.POST.get("next") or ""
    if next_url and url_has_allowed_host_and_scheme(
        next_url, allowed_hosts={request.get_host()}
    ):
        return redirect(next_url)
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["POST"])
def survey_groups_reorder(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    order_csv = request.POST.get("order", "")
    ids = [int(i) for i in order_csv.split(",") if i.isdigit()]
    # Filter to ids that belong to this survey
    # Only allow reordering groups that belong to this survey (owner may differ; permission handled above)
    valid_ids = set(
        survey.question_groups.filter(id__in=ids).values_list("id", flat=True)
    )
    ids = [i for i in ids if i in valid_ids]
    style = survey.style or {}
    style["group_order"] = ids
    survey.style = style
    survey.save(update_fields=["style"])
    messages.success(request, "Group order updated.")
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["GET", "POST"])
def org_users(request: HttpRequest, org_id: int) -> HttpResponse:
    User = get_user_model()
    org = get_object_or_404(Organization, id=org_id)
    if not can_manage_org_users(request.user, org):
        raise Http404
    # Admin can list and edit memberships (promote/demote within org, but not self-promote to superuser etc.)
    if request.method == "POST":
        action = request.POST.get("action")
        user_id = request.POST.get("user_id")
        email = (request.POST.get("email") or "").strip().lower()
        target_user = None
        if email:
            target_user = User.objects.filter(email__iexact=email).first()
        if not target_user and user_id:
            target_user = get_object_or_404(User, id=user_id)
        role = request.POST.get("role")
        if action == "add" and not target_user:
            # Surface an explicit error rather than silently doing nothing.
            # A silent no-op would leak account existence: success → user exists,
            # silence → user does not exist.
            messages.error(
                request,
                "No user found with that email address. "
                "Ask them to create an account first or send an invitation from the user management hub.",
            )
            return redirect("surveys:org_users", org_id=org.id)
        if action == "add" and target_user:
            mem, created = OrganizationMembership.objects.update_or_create(
                organization=org,
                user=target_user,
                defaults={"role": role or OrganizationMembership.Role.VIEWER},
            )
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.ORGANIZATION,
                organization=org,
                action=AuditLog.Action.ADD if created else AuditLog.Action.UPDATE,
                target_user=target_user,
                metadata={"role": mem.role},
            )
            messages.success(request, "User added/updated in organization.")
        elif action == "update":
            mem = get_object_or_404(
                OrganizationMembership, organization=org, user=target_user
            )
            # Prevent self-demotion lockout: allow but warn (optional). For simplicity, allow update.
            if role in dict(OrganizationMembership.Role.choices):
                mem.role = role
                mem.save(update_fields=["role"])
                AuditLog.objects.create(
                    actor=request.user,
                    scope=AuditLog.Scope.ORGANIZATION,
                    organization=org,
                    action=AuditLog.Action.UPDATE,
                    target_user=mem.user,
                    metadata={"role": mem.role},
                )
                messages.success(request, "Membership updated.")
        elif action == "remove":
            mem = get_object_or_404(
                OrganizationMembership, organization=org, user=target_user
            )
            # Prevent self-removal if this is the last admin
            if (
                mem.user_id == request.user.id
                and mem.role == OrganizationMembership.Role.ADMIN
            ):
                messages.error(
                    request, "You cannot remove yourself as an organization admin."
                )
                return redirect("surveys:org_users", org_id=org.id)
            mem.delete()
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.ORGANIZATION,
                organization=org,
                action=AuditLog.Action.REMOVE,
                target_user=mem.user,
                metadata={"role": mem.role},
            )
            messages.success(request, "User removed from organization.")
        return redirect("surveys:org_users", org_id=org.id)

    members = (
        OrganizationMembership.objects.select_related("user")
        .filter(organization=org)
        .order_by("user__username")
    )
    return render(request, "surveys/org_users.html", {"org": org, "members": members})


@login_required
@require_http_methods(["GET", "POST"])
def survey_users(request: HttpRequest, slug: str) -> HttpResponse:
    User = get_user_model()
    survey = get_object_or_404(Survey, slug=slug)
    # Only users who can manage survey users should access this view
    can_manage = can_manage_survey_users(request.user, survey)
    if not can_manage:
        raise Http404

    if request.method == "POST":
        if not can_manage:
            return HttpResponse(status=403)
        action = request.POST.get("action")
        user_id = request.POST.get("user_id")
        email = (request.POST.get("email") or "").strip().lower()
        target_user = None
        if email:
            target_user = User.objects.filter(email__iexact=email).first()
        if not target_user and user_id:
            target_user = get_object_or_404(User, id=user_id)
        role = request.POST.get("role")
        if role and role not in dict(SurveyMembership.Role.choices):
            return HttpResponse(status=400)

        if action == "add" and not target_user:
            # Explicit error rather than silent no-op (see org_users for rationale).
            messages.error(
                request,
                "No user found with that email address. "
                "Ask them to create an account first or send an invitation from the user management hub.",
            )
            return redirect("surveys:survey_users", slug=survey.slug)

        # Check tier limits for collaboration
        if action == "add" and target_user:
            from checktick_app.core.tier_limits import (
                check_collaboration_limit,
                check_collaborators_per_survey_limit,
            )

            # Determine collaboration type from role
            collaboration_type = (
                "editor"
                if role in [SurveyMembership.Role.CREATOR, SurveyMembership.Role.EDITOR]
                else "viewer"
            )
            can_add, limit_reason = check_collaboration_limit(
                request.user, collaboration_type
            )
            if not can_add:
                messages.error(request, limit_reason)
                return redirect("surveys:survey_users", slug=survey.slug)

            # Check per-survey collaborator limit
            can_add_to_survey, survey_reason = check_collaborators_per_survey_limit(
                survey
            )
            if not can_add_to_survey:
                messages.error(request, survey_reason)
                return redirect("surveys:survey_users", slug=survey.slug)

        if action == "add" and target_user:
            smem, created = SurveyMembership.objects.update_or_create(
                survey=survey,
                user=target_user,
                defaults={"role": role or SurveyMembership.Role.VIEWER},
            )
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                survey=survey,
                action=AuditLog.Action.ADD if created else AuditLog.Action.UPDATE,
                target_user=target_user,
                metadata={"role": smem.role},
            )
            messages.success(request, "User added to survey.")
        elif action == "update":
            mem = get_object_or_404(SurveyMembership, survey=survey, user=target_user)
            # creators cannot promote to org admin here; only role is creator/viewer at survey level
            mem.role = role or SurveyMembership.Role.VIEWER
            mem.save(update_fields=["role"])
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                survey=survey,
                action=AuditLog.Action.UPDATE,
                target_user=mem.user,
                metadata={"role": mem.role},
            )
            messages.success(request, "Membership updated.")
        elif action == "remove":
            mem = get_object_or_404(SurveyMembership, survey=survey, user=target_user)
            mem.delete()
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                survey=survey,
                action=AuditLog.Action.REMOVE,
                target_user=mem.user,
                metadata={"role": mem.role},
            )
            messages.success(request, "User removed from survey.")
        elif action == "toggle_style_perm":
            # Admins can grant/revoke the per-member style-editing permission.
            # Requires the requesting user to have manage-users capability.
            mem = get_object_or_404(SurveyMembership, survey=survey, user=target_user)
            mem.can_change_survey_style = not mem.can_change_survey_style
            mem.save(update_fields=["can_change_survey_style"])
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                survey=survey,
                action=AuditLog.Action.UPDATE,
                target_user=mem.user,
                metadata={
                    "can_change_survey_style": mem.can_change_survey_style,
                },
            )
            messages.success(request, "Style permission updated.")
        return redirect("surveys:survey_users", slug=survey.slug)

    memberships = (
        SurveyMembership.objects.select_related("user")
        .filter(survey=survey)
        .order_by("user__username")
    )
    return render(
        request,
        "surveys/survey_users.html",
        {"survey": survey, "memberships": memberships, "can_manage": can_manage},
    )


@login_required
@ratelimit(key="user", rate="60/h", block=True, method="POST")
def user_management_hub(request: HttpRequest) -> HttpResponse:
    from checktick_app.core.email_utils import (
        send_org_invitation_email,
        send_team_invitation_email,
    )

    from .models import OrgInvitation, TeamInvitation

    # Single organisation model: pick the organisation where user is ADMIN (or None)
    org = (
        Organization.objects.filter(
            memberships__user=request.user,
            memberships__role=OrganizationMembership.Role.ADMIN,
        )
        .select_related("owner")
        .first()
    )

    # Get org membership for non-admin users (to show org context)
    user_org_membership = (
        OrganizationMembership.objects.filter(user=request.user)
        .select_related("organization")
        .first()
    )

    # Get teams where user is ADMIN
    managed_teams_qs = Team.objects.filter(
        memberships__user=request.user, memberships__role=TeamMembership.Role.ADMIN
    ).select_related("owner", "organization")

    # Get teams where user is a member (non-admin) for read-only display
    member_teams_qs = (
        Team.objects.filter(memberships__user=request.user)
        .exclude(
            memberships__user=request.user, memberships__role=TeamMembership.Role.ADMIN
        )
        .select_related("owner", "organization")
    )

    if request.method == "POST":
        # HTMX quick add flows
        # nosemgrep: python.django.security.injection.reflected-data-httpresponse.reflected-data-httpresponse
        scope = request.POST.get("scope")
        email = (request.POST.get("email") or "").strip().lower()
        role = request.POST.get("role")
        User = get_user_model()

        # Handle team creation (org admins only)
        if scope == "create_team":
            if not org or not can_manage_org_users(request.user, org):
                return HttpResponse("Not authorized to create teams", status=403)
            team_name = (request.POST.get("team_name") or "").strip()
            team_size = request.POST.get("team_size", Team.Size.SMALL)
            if not team_name:
                return HttpResponse("Team name is required", status=400)
            if team_size not in dict(Team.Size.choices):
                team_size = Team.Size.SMALL
            # Create team under this org
            new_team = Team.objects.create(
                name=team_name,
                owner=request.user,
                organization=org,
                size=team_size,
            )
            # Add creator as team admin
            TeamMembership.objects.create(
                team=new_team,
                user=request.user,
                role=TeamMembership.Role.ADMIN,
            )
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.ORGANIZATION,
                organization=org,
                action=AuditLog.Action.CREATE,
                metadata={
                    "team_id": new_team.id,
                    "team_name": new_team.name,
                    "team_size": new_team.size,
                },
            )
            response = HttpResponse(f"Team '{team_name}' created", status=200)
            response["HX-Refresh"] = "true"
            return response

        # Survey member action operations (toggle style permission or remove)
        # These use user_id rather than email, so must be handled before the
        # email-required guard below.
        if scope == "survey" and request.POST.get("action") in (
            "toggle_style_perm",
            "remove",
        ):
            slug = request.POST.get("slug") or ""
            survey = get_object_or_404(Survey, slug=slug)
            if not can_manage_survey_users(request.user, survey):
                return HttpResponse(status=403)
            action = request.POST.get("action")
            _User = get_user_model()
            target_user = get_object_or_404(_User, id=request.POST.get("user_id"))
            if action == "toggle_style_perm":
                mem = get_object_or_404(
                    SurveyMembership, survey=survey, user=target_user
                )
                mem.can_change_survey_style = not mem.can_change_survey_style
                mem.save(update_fields=["can_change_survey_style"])
                AuditLog.objects.create(
                    actor=request.user,
                    scope=AuditLog.Scope.SURVEY,
                    survey=survey,
                    action=AuditLog.Action.UPDATE,
                    target_user=target_user,
                    metadata={"can_change_survey_style": mem.can_change_survey_style},
                )
                # Return a minimal HTML fragment so HTMX can swap just the <td>
                if request.headers.get("HX-Request"):
                    from django.template.loader import render_to_string

                    on = mem.can_change_survey_style
                    html = render_to_string(
                        "surveys/fragments/style_toggle_cell.html",
                        {
                            "cell_id": f"style-toggle-{survey.id}-{target_user.id}",
                            "hub_url": reverse("surveys:user_management_hub"),
                            "survey_slug": survey.slug,
                            "user_id": target_user.id,
                            "btn_class": (
                                "btn btn-xs btn-success"
                                if on
                                else "btn btn-xs btn-ghost"
                            ),
                            "title": (
                                "Revoke style permission"
                                if on
                                else "Grant style permission"
                            ),
                            "label": "On" if on else "Off",
                        },
                        request=request,
                    )
                    return HttpResponse(html, content_type="text/html")
                messages.success(request, "Style permission updated.")
            elif action == "remove":
                mem = SurveyMembership.objects.filter(
                    survey=survey, user=target_user
                ).first()
                if mem:
                    AuditLog.objects.create(
                        actor=request.user,
                        scope=AuditLog.Scope.SURVEY,
                        survey=survey,
                        action=AuditLog.Action.REMOVE,
                        target_user=target_user,
                        metadata={"role": mem.role},
                    )
                    mem.delete()
                messages.success(request, "User removed from survey.")
            return redirect("surveys:user_management_hub")

        # Validate email for user management operations
        if not email:
            return HttpResponse("Email is required", status=400)

        # Basic email format validation
        import re

        if not re.match(r"^[^@]+@[^@]+\.[^@]+$", email):
            return HttpResponse("Invalid email format", status=400)

        # Try to find user by email
        user = User.objects.filter(email__iexact=email).first()

        if scope == "org":
            if not org or not can_manage_org_users(request.user, org):
                return HttpResponse(status=403)

            if user:
                # User exists - add directly
                mem, created = OrganizationMembership.objects.update_or_create(
                    organization=org,
                    user=user,
                    defaults={"role": role or OrganizationMembership.Role.VIEWER},
                )
                AuditLog.objects.create(
                    actor=request.user,
                    scope=AuditLog.Scope.ORGANIZATION,
                    organization=org,
                    action=AuditLog.Action.ADD if created else AuditLog.Action.UPDATE,
                    target_user=user,
                    metadata={"role": mem.role},
                )
                response = HttpResponse(
                    f"{user.username} added to organisation", status=200
                )
                response["HX-Refresh"] = "true"
                return response
            else:
                # User doesn't exist - send invitation
                invite, created = OrgInvitation.objects.update_or_create(
                    organization=org,
                    email=email,
                    defaults={
                        "role": role or OrganizationMembership.Role.VIEWER,
                        "invited_by": request.user,
                        "token": OrgInvitation.generate_token(),
                    },
                )
                # Send invitation email
                send_org_invitation_email(
                    to_email=email,
                    organization=org,
                    role=invite.role,
                    invited_by=request.user,
                )
                AuditLog.objects.create(
                    actor=request.user,
                    scope=AuditLog.Scope.ORGANIZATION,
                    organization=org,
                    action=AuditLog.Action.INVITE,
                    metadata={"email": email, "role": invite.role},
                )
                response = HttpResponse(f"Invitation sent to {email}", status=200)
                response["HX-Refresh"] = "true"
                return response

        elif scope == "team":
            team_id = request.POST.get("team_id")
            if not team_id:
                return HttpResponse("Team ID required", status=400)
            team = get_object_or_404(Team, id=team_id)

            # Check if user can manage this team
            is_team_admin = TeamMembership.objects.filter(
                team=team, user=request.user, role=TeamMembership.Role.ADMIN
            ).exists()
            is_org_admin = (
                team.organization
                and OrganizationMembership.objects.filter(
                    organization=team.organization,
                    user=request.user,
                    role=OrganizationMembership.Role.ADMIN,
                ).exists()
            )

            if not (is_team_admin or is_org_admin):
                return HttpResponse(status=403)

            # Check team capacity (including pending invitations)
            current_count = team.memberships.count()
            pending_count = team.pending_invitations.filter(
                accepted_at__isnull=True
            ).count()
            total_count = current_count + pending_count

            if total_count >= team.max_members:
                return HttpResponse(
                    f"Team is at maximum capacity ({team.max_members} members including pending invites)",
                    status=400,
                )

            if user:
                # User exists - add directly
                mem, created = TeamMembership.objects.update_or_create(
                    team=team,
                    user=user,
                    defaults={"role": role or TeamMembership.Role.VIEWER},
                )
                AuditLog.objects.create(
                    actor=request.user,
                    scope=AuditLog.Scope.ORGANIZATION,
                    organization=team.organization,
                    action=AuditLog.Action.ADD if created else AuditLog.Action.UPDATE,
                    target_user=user,
                    metadata={
                        "role": mem.role,
                        "team_id": team.id,
                        "team_name": team.name,
                    },
                )
                response = HttpResponse(f"{user.username} added to team", status=200)
                response["HX-Refresh"] = "true"
                return response
            else:
                # User doesn't exist - send invitation
                invite, created = TeamInvitation.objects.update_or_create(
                    team=team,
                    email=email,
                    defaults={
                        "role": role or TeamMembership.Role.VIEWER,
                        "invited_by": request.user,
                        "token": TeamInvitation.generate_token(),
                    },
                )
                # Send invitation email
                send_team_invitation_email(
                    to_email=email,
                    team=team,
                    role=invite.role,
                    invited_by=request.user,
                )
                AuditLog.objects.create(
                    actor=request.user,
                    scope=AuditLog.Scope.ORGANIZATION,
                    organization=team.organization,
                    action=AuditLog.Action.INVITE,
                    metadata={
                        "email": email,
                        "role": invite.role,
                        "team_id": team.id,
                        "team_name": team.name,
                    },
                )
                response = HttpResponse(f"Invitation sent to {email}", status=200)
                response["HX-Refresh"] = "true"
                return response

        elif scope == "survey":
            slug = request.POST.get("slug") or ""
            survey = get_object_or_404(Survey, slug=slug)
            if not can_manage_survey_users(request.user, survey):
                return HttpResponse(status=403)
            if not user:
                return HttpResponse(
                    "User not found - survey invites require existing accounts",
                    status=400,
                )
            can_style = request.POST.get("can_change_survey_style") in (
                "1",
                "true",
                "on",
            )
            smem, created = SurveyMembership.objects.update_or_create(
                survey=survey,
                user=user,
                defaults={
                    "role": role or SurveyMembership.Role.VIEWER,
                    "can_change_survey_style": can_style,
                },
            )
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                survey=survey,
                action=AuditLog.Action.ADD if created else AuditLog.Action.UPDATE,
                target_user=user,
                metadata={
                    "role": smem.role,
                    "can_change_survey_style": smem.can_change_survey_style,
                },
            )
            response = HttpResponse(f"{user.username} added to survey", status=200)
            response["HX-Refresh"] = "true"
            return response

        # Unknown scope - should not reach here
        return HttpResponse(f"Unknown scope: {scope}", status=400)

    # Build users grouped by surveys for this organisation
    grouped = []
    manageable_surveys = Survey.objects.none()
    members = OrganizationMembership.objects.none()
    org_teams = []

    if org:
        members = (
            OrganizationMembership.objects.select_related("user")
            .filter(organization=org)
            .order_by("user__username")
        )
        # Include surveys explicitly linked to the org AND surveys owned by the
        # org owner that were created before the auto-assign logic existed.
        manageable_surveys = (
            Survey.objects.filter(
                models.Q(organization=org) | models.Q(owner=org.owner)
            )
            .distinct()
            .select_related("organization")
            .order_by("name")
        )
        for sv in manageable_surveys:
            sv_members = (
                SurveyMembership.objects.select_related("user")
                .filter(survey=sv)
                .order_by("user__username")
            )
            grouped.append({"survey": sv, "members": sv_members})

        # Get teams within this organisation
        org_teams_qs = Team.objects.filter(organization=org).prefetch_related(
            "memberships__user", "pending_invitations"
        )
        for team in org_teams_qs:
            team_members = team.memberships.select_related("user").order_by(
                "user__username"
            )
            pending_invites = team.pending_invitations.filter(
                accepted_at__isnull=True
            ).order_by("-created_at")
            org_teams.append(
                {
                    "team": team,
                    "members": team_members,
                    "pending_invitations": pending_invites,
                }
            )

        # Get org pending invitations
        org_pending_invitations = OrgInvitation.objects.filter(
            organization=org, accepted_at__isnull=True
        ).order_by("-created_at")
    else:
        org_pending_invitations = OrgInvitation.objects.none()

    # Build data for teams user manages (not within their org)
    managed_teams = []
    for team in managed_teams_qs:
        team_members = team.memberships.select_related("user").order_by(
            "user__username"
        )
        pending_invites = team.pending_invitations.filter(
            accepted_at__isnull=True
        ).order_by("-created_at")
        managed_teams.append(
            {
                "team": team,
                "members": team_members,
                "pending_invitations": pending_invites,
            }
        )

    # Build data for teams user is a member of (read-only view)
    member_teams = []
    for team in member_teams_qs:
        user_membership = team.memberships.filter(user=request.user).first()
        team_members = team.memberships.select_related("user").order_by(
            "user__username"
        )
        member_teams.append(
            {
                "team": team,
                "members": team_members,
                "user_role": user_membership.role if user_membership else None,
            }
        )

    return render(
        request,
        "surveys/user_management_hub.html",
        {
            "org": org,
            "user_org_membership": user_org_membership,
            "members": members,
            "grouped": grouped,
            "org_teams": org_teams,
            "managed_teams": managed_teams,
            "member_teams": member_teams,
            "org_pending_invitations": org_pending_invitations,
        },
    )


@login_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="20/h", block=True)
def resend_invitation(request: HttpRequest) -> HttpResponse:
    """Resend a pending team or org invitation email."""
    from checktick_app.core.email_utils import (
        send_org_invitation_email,
        send_team_invitation_email,
    )

    from .models import OrgInvitation, TeamInvitation

    invitation_type = request.POST.get("type")  # "team" or "org"
    invitation_id = request.POST.get("invitation_id")

    if not invitation_type or not invitation_id:
        return HttpResponse("Missing invitation type or ID", status=400)

    if invitation_type == "team":
        invite = get_object_or_404(TeamInvitation, id=invitation_id)

        # Check if user can manage this team
        is_team_admin = TeamMembership.objects.filter(
            team=invite.team, user=request.user, role=TeamMembership.Role.ADMIN
        ).exists()
        is_org_admin = (
            invite.team.organization
            and OrganizationMembership.objects.filter(
                organization=invite.team.organization,
                user=request.user,
                role=OrganizationMembership.Role.ADMIN,
            ).exists()
        )

        if not (is_team_admin or is_org_admin):
            return HttpResponse("Not authorized", status=403)

        if invite.accepted_at:
            return HttpResponse("Invitation already accepted", status=400)

        # Resend email
        send_team_invitation_email(
            to_email=invite.email,
            team=invite.team,
            role=invite.role,
            invited_by=request.user,
        )
        return HttpResponse(f"Invitation resent to {invite.email}", status=200)

    elif invitation_type == "org":
        invite = get_object_or_404(OrgInvitation, id=invitation_id)

        # Check if user can manage this org
        if not OrganizationMembership.objects.filter(
            organization=invite.organization,
            user=request.user,
            role=OrganizationMembership.Role.ADMIN,
        ).exists():
            return HttpResponse("Not authorized", status=403)

        if invite.accepted_at:
            return HttpResponse("Invitation already accepted", status=400)

        # Resend email
        send_org_invitation_email(
            to_email=invite.email,
            organization=invite.organization,
            role=invite.role,
            invited_by=request.user,
        )
        return HttpResponse(f"Invitation resent to {invite.email}", status=200)

    return HttpResponse("Invalid invitation type", status=400)


@login_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="30/h", block=True)
def cancel_invitation(request: HttpRequest) -> HttpResponse:
    """Cancel a pending team or org invitation."""
    from .models import OrgInvitation, TeamInvitation

    invitation_type = request.POST.get("type")  # "team" or "org"
    invitation_id = request.POST.get("invitation_id")

    if not invitation_type or not invitation_id:
        return HttpResponse("Missing invitation type or ID", status=400)

    if invitation_type == "team":
        invite = get_object_or_404(TeamInvitation, id=invitation_id)

        # Check if user can manage this team
        is_team_admin = TeamMembership.objects.filter(
            team=invite.team, user=request.user, role=TeamMembership.Role.ADMIN
        ).exists()
        is_org_admin = (
            invite.team.organization
            and OrganizationMembership.objects.filter(
                organization=invite.team.organization,
                user=request.user,
                role=OrganizationMembership.Role.ADMIN,
            ).exists()
        )

        if not (is_team_admin or is_org_admin):
            return HttpResponse("Not authorized", status=403)

        email = invite.email
        invite.delete()
        return HttpResponse(f"Invitation for {email} cancelled", status=200)

    elif invitation_type == "org":
        invite = get_object_or_404(OrgInvitation, id=invitation_id)

        # Check if user can manage this org
        if not OrganizationMembership.objects.filter(
            organization=invite.organization,
            user=request.user,
            role=OrganizationMembership.Role.ADMIN,
        ).exists():
            return HttpResponse("Not authorized", status=403)

        email = invite.email
        invite.delete()
        return HttpResponse(f"Invitation for {email} cancelled", status=200)

    return HttpResponse("Invalid invitation type", status=400)


@login_required
@require_http_methods(["POST"])
def survey_group_create(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    name = request.POST.get("name", "").strip() or "New Group"
    # Strip HTML tags to prevent stored XSS via group names
    from django.utils.html import strip_tags

    name = strip_tags(name).strip() or "New Group"
    g = QuestionGroup.objects.create(name=name, owner=request.user)
    survey.question_groups.add(g)
    messages.success(request, "Group created.")
    # Respect a ?next= param so the builder's "Add section" can stay on the builder
    next_url = _safe_next_url(
        request, request.POST.get("next") or request.GET.get("next")
    )
    if next_url:
        return redirect(next_url + f"?gid={g.id}")
    # After creating, return to Groups view so the new group appears immediately
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["POST"])
def survey_group_edit(request: HttpRequest, slug: str, gid: int) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    from django.utils.html import strip_tags

    raw_name = request.POST.get("name", group.name)
    group.name = strip_tags(raw_name).strip() or group.name
    raw_desc = request.POST.get("description", group.description)
    group.description = strip_tags(raw_desc).strip() if raw_desc else group.description
    group.save(update_fields=["name", "description"])
    messages.success(request, "Section updated.")
    next_url = _safe_next_url(request, request.POST.get("next"))
    if next_url:
        return redirect(next_url)
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["POST"])
def survey_group_delete(request: HttpRequest, slug: str, gid: int) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    # Reject deletion of the last remaining section — a survey must always
    # have at least one group so the builder has somewhere to put questions.
    if survey.question_groups.count() <= 1:
        messages.error(request, "Cannot delete the last remaining section.")
        next_url = _safe_next_url(request, request.POST.get("next"))
        if next_url:
            return redirect(next_url)
        return redirect("surveys:groups", slug=slug)
    # Delete the SurveyQuestion records belonging to this group on this survey
    survey.questions.filter(group=group).delete()
    # Detach from this survey; optionally delete the group if not used elsewhere
    survey.question_groups.remove(group)
    if not group.surveys.exists():
        group.delete()
    messages.success(request, "Group deleted.")
    next_url = _safe_next_url(request, request.POST.get("next"))
    if next_url:
        return redirect(next_url)
    return redirect("surveys:groups", slug=slug)


@login_required
@require_http_methods(["POST"])
def survey_group_create_from_template(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    template = request.POST.get("template")
    if template == "patient_details_encrypted":
        g = QuestionGroup.objects.create(
            name="Patient details (encrypted)",
            description="Optional demographics captured securely.",
            owner=request.user,
            schema={
                "template": "patient_details_encrypted",
                # default initial selection per spec
                "fields": PATIENT_TEMPLATE_DEFAULT_FIELDS.copy(),
            },
        )
        survey.question_groups.add(g)
        messages.success(
            request,
            "Patient details group created. These fields will appear at the bottom of the participant form.",
        )
    elif template == "professional_details":
        g = QuestionGroup.objects.create(
            name="Professional details",
            description="Information about the professional.",
            owner=request.user,
            schema={
                "template": "professional_details",
                "fields": PROFESSIONAL_TEMPLATE_DEFAULT_FIELDS.copy(),
                # ODS toggles per field
                "ods": PROFESSIONAL_TEMPLATE_DEFAULT_ODS.copy(),
            },
        )
        survey.question_groups.add(g)
        messages.success(request, "Professional details group created.")
    else:
        messages.error(request, "Unknown template.")
    return redirect("surveys:groups", slug=slug)


def _submission_key_for_survey(survey: Survey, key: bytes | None) -> bytes | None:
    """Resolve the decryption key for a survey after an unlock.

    Setup-flow keypair surveys store the wrapped private key directly in
    encrypted_kek_*, so the unlocked key IS the private key. Migrated
    surveys keep the wrapped KEK there and hold the private key encrypted
    under the KEK (enc_submission_private_key), so one more unwrap step is
    needed. Legacy non-keypair surveys return the KEK unchanged.
    """
    if key is None or not survey.has_submission_keypair():
        return key
    private_key = survey.get_submission_private_key(key)
    return private_key if private_key is not None else key


def get_survey_key_from_session(request: HttpRequest, survey_slug: str) -> bytes | None:
    """
    Option 4: Re-derive KEK from stored credentials on each request.
    This provides forward secrecy - no key material persists in sessions.
    Credentials are encrypted with session-specific key.
    Returns None if session expired (>30 min) or credentials invalid.
    """
    import base64
    from datetime import timedelta

    from django.utils import timezone

    from .utils import decrypt_sensitive

    # Check if unlock is valid
    if not request.session.get("unlock_credentials"):
        return None

    # Check timestamp (30 minute timeout)
    verified_at_str = request.session.get("unlock_verified_at")
    if not verified_at_str:
        return None

    verified_at = timezone.datetime.fromisoformat(verified_at_str)
    # Ensure timezone-aware comparison
    if timezone.is_naive(verified_at):
        verified_at = timezone.make_aware(verified_at)

    if timezone.now() - verified_at > timedelta(minutes=30):
        # Session expired - clear credentials
        request.session.pop("unlock_credentials", None)
        request.session.pop("unlock_method", None)
        request.session.pop("unlock_verified_at", None)
        request.session.pop("unlock_survey_slug", None)
        return None

    # Check survey matches
    if request.session.get("unlock_survey_slug") != survey_slug:
        return None

    # Decrypt credentials
    try:
        session_key = request.session.session_key
        if not session_key:
            return None

        encrypted_creds_b64 = request.session.get("unlock_credentials")
        encrypted_creds = base64.b64decode(encrypted_creds_b64)
        creds = decrypt_sensitive(session_key.encode("utf-8"), encrypted_creds)

        # Re-derive KEK based on method
        unlock_method = request.session.get("unlock_method")
        survey = Survey.objects.get(slug=survey_slug)

        if unlock_method == "password":
            password = creds.get("password")
            if password:
                key = survey.unlock_with_password(password)
                return _submission_key_for_survey(survey, key)
        elif unlock_method == "recovery":
            recovery_phrase = creds.get("recovery_phrase")
            if recovery_phrase:
                key = survey.unlock_with_recovery(recovery_phrase)
                return _submission_key_for_survey(survey, key)
        elif unlock_method == "oidc":
            oidc_provider = creds.get("oidc_provider")
            oidc_subject = creds.get("oidc_subject")
            if oidc_provider and oidc_subject:
                key = survey.unlock_with_oidc(request.user)
                return _submission_key_for_survey(survey, key)
        elif unlock_method == "organization_recovery":
            organization_id = creds.get("organization_id")
            if organization_id:
                org = Organization.objects.get(id=organization_id)
                key = survey.unlock_with_org_key(org)
                return _submission_key_for_survey(survey, key)
        elif unlock_method == "legacy":
            legacy_key_b64 = creds.get("legacy_key")
            if legacy_key_b64:
                return base64.b64decode(legacy_key_b64)

        return None
    except Exception:
        # If anything fails, clear session and return None
        request.session.pop("unlock_credentials", None)
        request.session.pop("unlock_method", None)
        request.session.pop("unlock_verified_at", None)
        request.session.pop("unlock_survey_slug", None)
        return None


def _get_or_create_progress(
    request: HttpRequest, survey: Survey, token_obj: SurveyAccessToken | None
):
    """
    Get or create progress record for current user/session.
    Returns tuple of (SurveyProgress | None, created: bool).

    Returns (None, False) when server-side progress tracking is disabled:
    - survey.allow_resume is False (creator disabled resume), OR
    - public/unlisted surveys with no participant credential (no token, no
      user). These surveys have no way to identify the participant on
      return, so auto-saving to a session cookie is a weak protection and a
      PHI retention liability on shared computers. Crash recovery for these
      surveys uses client-side localStorage instead (see
      docs/survey-progress-tracking.md §Public Surveys).

    Authenticated and token surveys always get a progress row: the user FK
    or the access token is the credential for resume.
    """
    from datetime import timedelta

    # Creator disabled resume entirely
    if not survey.allow_resume:
        return None, False

    # Public/unlisted surveys with no credential: no auto-save.
    # Token surveys have a token_obj and are NOT anonymous, so they proceed.
    is_anonymous_public = (
        not request.user.is_authenticated
        and token_obj is None
        and survey.visibility in (Survey.Visibility.PUBLIC, Survey.Visibility.UNLISTED)
    )
    if is_anonymous_public:
        return None, False

    total_questions = survey.questions.count()
    expires_at = timezone.now() + timedelta(days=30)

    if request.user.is_authenticated:
        # Authenticated user
        progress, created = SurveyProgress.objects.get_or_create(
            survey=survey,
            user=request.user,
            defaults={
                "total_questions": total_questions,
                "expires_at": expires_at,
                "access_token": token_obj,
            },
        )
    else:
        # Anonymous user - use session
        if not request.session.session_key:
            request.session.create()

        progress, created = SurveyProgress.objects.get_or_create(
            survey=survey,
            session_key=request.session.session_key,
            defaults={
                "total_questions": total_questions,
                "expires_at": expires_at,
                "access_token": token_obj,
            },
        )

    if not created:
        # Update expiry on access and total questions if survey changed
        progress.expires_at = expires_at
        progress.total_questions = total_questions
        progress.save(update_fields=["expires_at", "total_questions"])

    return progress, created


@login_required
@require_http_methods(["GET", "POST"])
def survey_unlock(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Survey unlock page for encrypted surveys.

    Supports:
    1. OIDC automatic unlock (for SSO users)
    2. Dual encryption (password/recovery phrase)
    3. Legacy key verification (backward compatibility)
    """
    survey = get_object_or_404(Survey, slug=slug, owner=request.user)

    # Ensure we have fresh data from database
    survey.refresh_from_db()

    # Try OIDC automatic unlock first (if available and not already unlocked)
    if (
        survey.has_oidc_encryption()
        and survey.can_user_unlock_automatically(request.user)
        and request.session.get("unlock_survey_slug") != slug
    ):
        kek = survey.unlock_with_oidc(request.user)
        if kek:
            # Log OIDC automatic unlock
            from .models import AuditLog

            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                action=AuditLog.Action.UPDATE,
                survey=survey,
                target_user=request.user,
                metadata={"unlock_method": "oidc_automatic"},
            )

            # Store OIDC unlock credentials for session
            import base64

            from django.utils import timezone

            from .utils import encrypt_sensitive

            session_key = request.session.session_key or request.session.create()

            # Store OIDC identity for re-derivation
            oidc_record = request.user.oidc
            encrypted_creds = encrypt_sensitive(
                session_key.encode("utf-8"),
                {
                    "oidc_provider": oidc_record.provider,
                    "oidc_subject": oidc_record.subject,
                    "survey_slug": slug,
                },
            )
            request.session["unlock_credentials"] = base64.b64encode(
                encrypted_creds
            ).decode("ascii")
            request.session["unlock_method"] = "oidc"
            request.session["unlock_verified_at"] = timezone.now().isoformat()
            request.session["unlock_survey_slug"] = slug

            messages.success(
                request,
                f"Survey automatically unlocked with your {oidc_record.provider.title()} account.",
            )
            return redirect("surveys:dashboard", slug=slug)

    # Determine unlock method based on form data
    unlock_method = request.POST.get(
        "unlock_method", "password"
    )  # 'password' or 'recovery'

    if request.method == "POST":
        kek = None

        # Try Option 2 dual encryption first (if available)
        if survey.has_dual_encryption():
            if unlock_method == "password":
                password = request.POST.get("password", "").strip()
                if password:
                    kek = survey.unlock_with_password(password)
                    if kek:
                        # Log successful password unlock
                        from .models import AuditLog

                        AuditLog.objects.create(
                            actor=request.user,
                            scope=AuditLog.Scope.SURVEY,
                            action=AuditLog.Action.UPDATE,
                            survey=survey,
                            target_user=request.user,
                            metadata={"unlock_method": "password"},
                        )
                        # Option 4: Store credentials for re-derivation, not the KEK itself
                        # Encrypt password with session-specific key for forward secrecy
                        import base64

                        from django.utils import timezone

                        session_key = (
                            request.session.session_key or request.session.create()
                        )
                        from .utils import encrypt_sensitive

                        encrypted_creds = encrypt_sensitive(
                            session_key.encode("utf-8"),
                            {"password": password, "survey_slug": slug},
                        )
                        request.session["unlock_credentials"] = base64.b64encode(
                            encrypted_creds
                        ).decode("ascii")
                        request.session["unlock_method"] = "password"
                        request.session["unlock_verified_at"] = (
                            timezone.now().isoformat()
                        )
                        request.session["unlock_survey_slug"] = slug
                        messages.success(request, "Survey unlocked with password.")
                        return redirect("surveys:dashboard", slug=slug)
                    else:
                        messages.error(request, "Invalid password.")

            elif unlock_method == "recovery":
                recovery_phrase = request.POST.get("recovery_phrase", "").strip()
                if recovery_phrase:
                    kek = survey.unlock_with_recovery(recovery_phrase)
                    if kek:
                        # Log recovery phrase unlock (important for audit trail)
                        from .models import AuditLog

                        AuditLog.objects.create(
                            actor=request.user,
                            scope=AuditLog.Scope.SURVEY,
                            action=AuditLog.Action.UPDATE,
                            survey=survey,
                            target_user=request.user,
                            metadata={"unlock_method": "recovery_phrase"},
                        )
                        # Option 4: Store credentials for re-derivation, not the KEK itself
                        # Encrypt recovery phrase with session-specific key for forward secrecy
                        import base64

                        from django.utils import timezone

                        session_key = (
                            request.session.session_key or request.session.create()
                        )
                        from .utils import encrypt_sensitive

                        encrypted_creds = encrypt_sensitive(
                            session_key.encode("utf-8"),
                            {"recovery_phrase": recovery_phrase, "survey_slug": slug},
                        )
                        request.session["unlock_credentials"] = base64.b64encode(
                            encrypted_creds
                        ).decode("ascii")
                        request.session["unlock_method"] = "recovery"
                        request.session["unlock_verified_at"] = (
                            timezone.now().isoformat()
                        )
                        request.session["unlock_survey_slug"] = slug
                        messages.success(
                            request, "Survey unlocked with recovery phrase."
                        )
                        return redirect("surveys:dashboard", slug=slug)
                    else:
                        messages.error(request, "Invalid recovery phrase.")

        # Fallback to legacy key verification (old surveys)
        else:
            key = request.POST.get("key", "").encode("utf-8")
            if survey.key_hash and survey.key_salt:
                # Convert memoryview to bytes if needed (PostgreSQL BinaryField)
                key_hash = (
                    bytes(survey.key_hash)
                    if isinstance(survey.key_hash, memoryview)
                    else survey.key_hash
                )
                key_salt = (
                    bytes(survey.key_salt)
                    if isinstance(survey.key_salt, memoryview)
                    else survey.key_salt
                )

                if verify_key(key, key_hash, key_salt):
                    # Option 4: Store credentials for re-derivation (legacy path)
                    # For legacy, we store the raw key encrypted with session key
                    import base64

                    from django.utils import timezone

                    session_key = (
                        request.session.session_key or request.session.create()
                    )
                    from .utils import encrypt_sensitive

                    encrypted_creds = encrypt_sensitive(
                        session_key.encode("utf-8"),
                        {
                            "legacy_key": base64.b64encode(key).decode("ascii"),
                            "survey_slug": slug,
                        },
                    )
                    request.session["unlock_credentials"] = base64.b64encode(
                        encrypted_creds
                    ).decode("ascii")
                    request.session["unlock_method"] = "legacy"
                    request.session["unlock_verified_at"] = timezone.now().isoformat()
                    request.session["unlock_survey_slug"] = slug
                    messages.success(request, "Survey unlocked for this session.")
                    return redirect("surveys:dashboard", slug=slug)
            messages.error(request, "Invalid key.")

    context = {
        "survey": survey,
        "has_dual_encryption": survey.has_dual_encryption(),
        "has_oidc_encryption": survey.has_oidc_encryption(),
        "can_auto_unlock": survey.can_user_unlock_automatically(request.user),
        "recovery_hint": (
            survey.recovery_code_hint if survey.has_dual_encryption() else None
        ),
    }
    return render(request, "surveys/unlock.html", context)


@login_required
@require_http_methods(["GET", "POST"])
def organization_key_recovery(request: HttpRequest, slug: str) -> HttpResponse:
    """
    Organization key recovery view.

    Allows organization owners and admins to unlock surveys created by their members
    using the organization master key (Option 1: Key Escrow).

    This is for administrative recovery scenarios only and all access is audited.
    """
    survey = get_object_or_404(Survey, slug=slug)

    # Check if survey belongs to an organization
    if not survey.organization:
        messages.error(request, "This survey does not belong to an organization.")
        return redirect("surveys:dashboard", slug=slug)

    # Check if survey has organization encryption
    if not survey.has_org_encryption():
        messages.error(
            request, "This survey does not have organization-level encryption enabled."
        )
        return redirect("surveys:dashboard", slug=slug)

    # Check if user is owner or admin of the organization
    org = survey.organization
    is_org_owner = org.owner == request.user
    is_org_admin = OrganizationMembership.objects.filter(
        organization=org, user=request.user, role=OrganizationMembership.Role.ADMIN
    ).exists()

    if not (is_org_owner or is_org_admin):
        messages.error(
            request,
            "Only organization owners and admins can perform key recovery.",
        )
        return redirect("surveys:dashboard", slug=slug)

    # Don't allow recovery if user is the survey owner (they should use their own unlock methods)
    if survey.owner == request.user:
        messages.info(
            request,
            "You are the owner of this survey. Please use the regular unlock page instead.",
        )
        return redirect("surveys:unlock", slug=slug)

    if request.method == "POST":
        # Confirm the recovery action - requires EXACT "recover" (case-sensitive for security)
        confirm = request.POST.get("confirm", "").strip()
        if confirm != "recover":
            messages.error(
                request,
                'Please type "recover" to confirm this administrative key recovery action.',
            )
            # Re-render the page with the error message
            context = {
                "survey": survey,
                "organization": org,
                "is_org_owner": is_org_owner,
                "is_org_admin": is_org_admin,
                "survey_owner": survey.owner,
            }
            return render(request, "surveys/organization_key_recovery.html", context)

        # Attempt to unlock with organization key
        kek = survey.unlock_with_org_key(org)

        if kek:
            # Create audit log entry for key recovery
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                action=AuditLog.Action.KEY_RECOVERY,
                survey=survey,
                organization=org,
                target_user=survey.owner,
                metadata={
                    "recovery_method": "organization_master_key",
                    "survey_owner": survey.owner.username,
                    "org_role": "owner" if is_org_owner else "admin",
                },
            )

            # Store organization key recovery credentials in session
            import base64

            from .utils import encrypt_sensitive

            session_key = request.session.session_key or request.session.create()

            # Store organization ID for re-derivation (don't store the master key itself)
            encrypted_creds = encrypt_sensitive(
                session_key.encode("utf-8"),
                {
                    "organization_id": org.id,
                    "survey_slug": slug,
                    "recovery_type": "organization",
                },
            )
            request.session["unlock_credentials"] = base64.b64encode(
                encrypted_creds
            ).decode("ascii")
            request.session["unlock_method"] = "organization_recovery"
            request.session["unlock_verified_at"] = timezone.now().isoformat()
            request.session["unlock_survey_slug"] = slug

            logger.warning(
                f"Organization key recovery performed by {request.user.username} "
                f"for survey {slug} owned by {survey.owner.username} "
                f"(organization: {org.name})"
            )

            messages.success(
                request,
                f"Survey unlocked using organization key recovery. This action has been logged. "
                f"Survey owner: {survey.owner.username}",
            )
            return redirect("surveys:dashboard", slug=slug)
        else:
            logger.error(
                f"Organization key recovery failed for survey {slug} by {request.user.username}"
            )
            messages.error(
                request,
                "Failed to unlock survey with organization key. Please contact technical support.",
            )

    context = {
        "survey": survey,
        "organization": org,
        "is_org_owner": is_org_owner,
        "is_org_admin": is_org_admin,
        "survey_owner": survey.owner,
    }
    return render(request, "surveys/organization_key_recovery.html", context)


def _sanitize_csv_value(value: str) -> str:
    """
    Prevent CSV formula injection (spreadsheet injection).

    Values beginning with =, @, +, or - are treated as formulas by Excel and
    LibreOffice.  Prefix them with a single-quote so spreadsheet applications
    render them as plain text rather than executing them.
    """
    if value and value[0] in ("=", "@", "+", "-"):
        return "'" + value
    return value


def _format_answer_for_export(
    answer: Any, question_type: str, is_repeatable: bool = False
) -> str:
    """
    Format an answer value for CSV export based on question type.

    Args:
        answer: The raw answer value (string, list, dict, etc.)
        question_type: The question type (text, mc_single, mc_multi, etc.)
        is_repeatable: When True, the answer is a list of per-instance values
            for a repeatable question; each instance is joined into the cell.

    Returns:
        Formatted string suitable for CSV export
    """
    if answer is None or answer == "":
        return ""

    # Repeatable questions store a list of per-instance values. Each instance
    # may itself be a scalar (text/single-select) or a list (mc_multi/orderable).
    # Render one instance per line so analysts can see each repeat entry.
    if is_repeatable:
        if not isinstance(answer, list):
            answer = [answer]
        parts = []
        for instance in answer:
            parts.append(_format_answer_for_export(instance, question_type, False))
        return " | ".join(p for p in parts if p)

    # Handle template questions (patient/professional details)
    if question_type in ("template_patient", "template_professional"):
        if isinstance(answer, dict):
            # Return comma-separated list of fields that were filled
            fields = answer.get("fields", [])
            return ", ".join(fields) if fields else ""
        return str(answer)

    # Handle multi-select and orderable questions (lists)
    if question_type in ("mc_multi", "orderable"):
        if isinstance(answer, list):
            return "; ".join(_sanitize_csv_value(str(item)) for item in answer)
        return _sanitize_csv_value(str(answer))

    # Handle single value questions
    if isinstance(answer, list):
        # Shouldn't happen for single-select, but handle gracefully
        return "; ".join(_sanitize_csv_value(str(item)) for item in answer)
    if isinstance(answer, dict):
        # Complex answer structure - serialize
        return json.dumps(answer)

    return _sanitize_csv_value(str(answer))


@login_required
@ratelimit(key="user", rate="30/h", block=True)
def survey_export_csv(
    request: HttpRequest, slug: str
) -> Union[HttpResponse, StreamingHttpResponse]:
    """
    Export survey responses to CSV with structured columns.

    Exports:
    - Response metadata (id, timestamp, submitter)
    - Demographics fields (if configured, decrypted)
    - IMD data (if enabled)
    - Professional details (if configured)
    - Individual columns for each question with readable headers
    """
    survey = get_object_or_404(Survey, slug=slug, owner=request.user)
    # Option 4: Re-derive KEK from stored credentials
    survey_key = get_survey_key_from_session(request, slug)
    if not survey_key:
        messages.error(request, "Unlock survey first.")
        return redirect("surveys:unlock", slug=slug)

    # Get patient group configuration
    patient_group, demographics_fields = _get_patient_group_and_fields(survey)
    include_imd = (
        bool((patient_group.schema or {}).get("include_imd"))
        if patient_group
        else False
    )

    # Get professional group configuration
    prof_group, professional_fields, _ = _get_professional_group_and_fields(survey)

    # Get all questions ordered by group position (from survey.style) then by question order
    all_questions = list(survey.questions.select_related("group", "dataset").all())
    questions = _order_questions_by_group(survey, all_questions)

    # Identify repeatable questions so the exporter can render per-instance values.
    repeat_config = _build_repeat_config(survey)
    repeatable_qids = _repeatable_question_ids(survey, repeat_config)

    # Pre-build per-question SCTID → preferred term lookup for SNOMED dropdown questions.
    # This avoids repeated snomed.db queries inside the streaming generator.
    snomed_term_lookup: dict[int, dict[str, str]] = {}
    try:
        from .snomed_resolver import (
            SnomedUnavailableError,
            get_options as snomed_get_options,
            options_as_dict,
        )

        for q in questions:
            ds = getattr(q, "dataset", None)
            if ds is None or ds.category != "snomed":
                continue
            try:
                raw = snomed_get_options(ds)
                snomed_term_lookup[q.id] = options_as_dict(raw)
            except SnomedUnavailableError:
                pass
    except ImportError:
        pass

    def generate():
        import csv
        from io import StringIO

        # Build header row
        header = ["Response ID", "Submitted At", "Submitted By"]

        # Add demographics fields with readable labels
        demo_fields_for_export = []
        if demographics_fields:
            for field in demographics_fields:
                label = DEMOGRAPHIC_FIELD_DEFS.get(field, field)
                header.append(f"Patient: {label}")
                demo_fields_for_export.append(field)

        # Add IMD fields if enabled
        if include_imd:
            header.append("Patient: IMD Decile")
            header.append("Patient: IMD Rank")
            demo_fields_for_export.extend(["imd_decile", "imd_rank"])

        # Add professional fields with readable labels
        prof_fields_for_export = []
        if professional_fields:
            for field in professional_fields:
                label = PROFESSIONAL_FIELD_DEFS.get(field, field)
                header.append(f"Professional: {label}")
                prof_fields_for_export.append(field)

        # Add question columns (skip template questions, they're handled above)
        question_columns = []
        for q in questions:
            if q.type in ("template_patient", "template_professional"):
                continue
            # Content blocks have no answer — skip them in CSV export.
            if q.type == "content_block":
                continue
            # Grid stems have no answer either — their rows are real
            # questions and export as their own columns below.
            if q.type == "grid":
                continue
            # Use question text as header, truncated if too long
            q_header = q.text[:100] + "..." if len(q.text) > 100 else q.text
            # Clean up for CSV header (remove newlines)
            q_header = " ".join(q_header.split())
            header.append(q_header)
            question_columns.append(q)

        # Respondent categories: one column per dimension (from the
        # response's access_token.category_values). See docs/respondent-
        # categories-implementation-plan.md §Reporting.
        cats = list(survey.respondent_categories.order_by("order", "id"))
        for cat in cats:
            header.append(f"Category: {cat.label or cat.name}")

        s = StringIO()
        writer = csv.writer(s)
        writer.writerow(header)
        yield s.getvalue()
        s.seek(0)
        s.truncate(0)

        for r in survey.responses.iterator():
            row = [
                r.id,
                r.submitted_at.strftime("%Y-%m-%d %H:%M:%S") if r.submitted_at else "",
                r.submitted_by.username if r.submitted_by else "Anonymous",
            ]

            # Decrypt demographics if present
            demographics = {}
            if r.enc_demographics and survey_key:
                try:
                    demographics = r.load_demographics(survey_key)
                except Exception:
                    pass  # Continue without demographics if decryption fails

            # Whole-response encryption (submission keypair or legacy KEK):
            # decrypt the payload for answers and demographics. Fail safe by
            # continuing with whatever is readable rather than raising.
            answers_dict = r.answers or {}
            if r.enc_answers and survey_key:
                try:
                    full_response = r.load_complete_response(survey_key)
                    answers_dict = full_response.get("answers", {})
                    demographics = full_response.get("demographics") or demographics
                except Exception:
                    logger.warning(
                        f"Failed to decrypt response {r.id} during CSV export "
                        f"of survey {survey.slug}; exporting without it"
                    )
                    answers_dict = {}

            # Add demographics fields
            for field in demo_fields_for_export:
                row.append(demographics.get(field, ""))

            # Get professional details from answers
            professional_data = answers_dict.get("professional", {})

            # Add professional fields
            for field in prof_fields_for_export:
                row.append(professional_data.get(field, ""))

            # Add question answers
            for q in question_columns:
                answer = answers_dict.get(str(q.id), "")
                # Resolve SCTID to preferred term when a SNOMED lookup is available.
                if q.type == "dropdown" and q.id in snomed_term_lookup and answer:
                    if isinstance(answer, str) and answer.isdigit():
                        answer = snomed_term_lookup[q.id].get(answer, answer)
                formatted = _format_answer_for_export(
                    answer, q.type, is_repeatable=q.id in repeatable_qids
                )
                row.append(formatted)

            # Add category values from the response's access token.
            cv = {}
            if r.access_token_id is not None:
                at = r.access_token
                if at is not None and at.category_values:
                    cv = dict(at.category_values)
            for cat in cats:
                row.append(cv.get(cat.name, ""))

            writer.writerow(row)
            yield s.getvalue()
            s.seek(0)
            s.truncate(0)

    resp = StreamingHttpResponse(generate(), content_type="text/csv")
    resp["Content-Disposition"] = f"attachment; filename={slug}-responses.csv"
    return resp


# -------------------- Builder (HTMX/SSR) --------------------


@login_required
def _build_question_pane_context(
    request: HttpRequest, survey: Survey, group: QuestionGroup
) -> dict:
    """Build the shared context for the question pane (used by both
    group_builder and survey_builder).

    This avoids duplicating the ~60 lines of patient/professional template
    detection, SNOMED availability, dataset picker, and branding setup.
    """
    questions_qs = survey.questions.select_related("group").filter(group=group)
    questions = _prepare_question_rendering(survey, questions_qs)
    patient_group, demographics_fields = _get_patient_group_and_fields(survey)
    show_patient_details = patient_group is not None
    include_imd = (
        bool((patient_group.schema or {}).get("include_imd"))
        if patient_group
        else False
    )
    prof_group, professional_fields, professional_ods = (
        _get_professional_group_and_fields(survey)
    )
    show_professional_details = prof_group is not None
    professional_ods_on = [k for k, v in (professional_ods or {}).items() if v]
    professional_ods_pairs = [
        {"key": k, "label": PROFESSIONAL_FIELD_DEFS[k], "on": bool(v)}
        for k, v in (professional_ods or {}).items()
    ]
    style = survey.style or {}
    brand_overrides = _sanitise_brand_overrides(
        {
            "title": style.get("title"),
            "icon_url": style.get("icon_url"),
            "theme_name": style.get("theme_name"),
            "font_heading": style.get("font_heading"),
            "font_body": style.get("font_body"),
            "primary": style.get("primary_color"),
        }
    )
    can_edit = can_edit_survey(request.user, survey)

    from checktick_app.core.tier_limits import check_patient_data_permission

    can_collect_patient_data, _ = check_patient_data_permission(
        request.user, survey=survey
    )

    snomed_available = True
    snomed_datasets_meta: dict[str, dict] = {}
    try:
        from .snomed_resolver import _get_db_path

        _get_db_path()
    except Exception:
        snomed_available = False

    if snomed_available:
        from .models import DataSet as _DataSet

        for ds in _DataSet.objects.filter(category="snomed", is_active=True):
            snomed_datasets_meta[ds.key] = {
                "member_count": ds.snomed_member_count or 0,
            }

    ctx = {
        "survey": survey,
        "group": group,
        "questions": questions,
        "can_edit": can_edit,
        "can_collect_patient_data": can_collect_patient_data,
        "show_patient_details": show_patient_details,
        "demographics_fields": demographics_fields,
        "demographic_defs": DEMOGRAPHIC_FIELD_DEFS,
        "demographics_fields_with_labels": [
            (k, DEMOGRAPHIC_FIELD_DEFS[k]) for k in demographics_fields
        ],
        "include_imd": include_imd,
        "show_professional_details": show_professional_details,
        "professional_fields": professional_fields,
        "professional_defs": PROFESSIONAL_FIELD_DEFS,
        "professional_ods": professional_ods,
        "professional_ods_on": professional_ods_on,
        "professional_ods_pairs": professional_ods_pairs,
        "professional_field_datasets": PROFESSIONAL_FIELD_TO_DATASET,
        "available_datasets": get_available_datasets(
            organization=survey.organization,
            team=survey.team,
            user=request.user,
        ),
        "snomed_available": snomed_available,
        "snomed_datasets_meta": snomed_datasets_meta,
    }
    if any(brand_overrides.values()):
        base_brand = platform_branding(request)["brand"]
        ctx["brand"] = {
            **base_brand,
            "title": brand_overrides.get("title") or base_brand["title"],
            "icon_url": brand_overrides.get("icon_url") or base_brand["icon_url"],
            "theme_name": brand_overrides.get("theme_name") or base_brand["theme_name"],
            "primary": brand_overrides.get("primary"),
        }
    return ctx


def _build_repeat_info(survey: Survey, groups: list[QuestionGroup]) -> dict[int, dict]:
    """Build per-group repeat display info for the builder rail and organiser.

    Returns ``{group_id: {is_repeated, is_multi_section, tooltip, ...}}``.
    ``is_multi_section`` is True when the group's collection contains more
    than one group item (i.e. multiple sections repeat together as a block).
    """
    group_repeat_map: dict[int, list[CollectionDefinition]] = {}
    # Track how many group items each collection has, to distinguish
    # single-section repeats from multi-section repeats.
    collection_group_counts: dict[int, int] = {}
    for item in CollectionItem.objects.select_related("collection", "group").filter(
        collection__survey=survey, group__isnull=False
    ):
        group_repeat_map.setdefault(item.group_id, []).append(item.collection)
        collection_group_counts[item.collection_id] = (
            collection_group_counts.get(item.collection_id, 0) + 1
        )

    repeat_info: dict[int, dict] = {}
    for g in groups:
        cols = group_repeat_map.get(g.id, [])
        if cols:
            first_col = cols[0]
            info_list = []
            for c in cols:
                cap = (
                    "Unlimited"
                    if (c.max_count is None or int(c.max_count) <= 0)
                    else str(c.max_count)
                )
                parent_note = f" (child of {c.parent.name})" if c.parent_id else ""
                info_list.append(f"{c.name} — max {cap}{parent_note}")
            repeat_info[g.id] = {
                "is_repeated": True,
                "is_multi_section": collection_group_counts.get(first_col.id, 1) > 1,
                "tooltip": "; ".join(info_list),
                "collection_id": first_col.id,
                "collection_name": first_col.name,
                "min_count": first_col.min_count or 0,
                "max_count": first_col.max_count,
            }
        else:
            repeat_info[g.id] = {
                "is_repeated": False,
                "is_multi_section": False,
                "tooltip": "",
            }
    return repeat_info


@login_required
def survey_builder(request: HttpRequest, slug: str) -> HttpResponse:
    """Unified survey builder — master-detail with a section rail.

    Left rail (desktop) / dropdown (mobile): lists sections in order.
    Main area: the shared question pane (same as group_builder).
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    # Get ordered groups for the rail
    order_ids = _resolved_group_order_ids(survey)
    groups_qs = survey.question_groups.annotate(
        q_count=models.Count(
            "surveyquestion", filter=models.Q(surveyquestion__survey=survey)
        )
    )
    groups_map = {g.id: g for g in groups_qs}
    groups = [groups_map[gid] for gid in order_ids if gid in groups_map]

    # Determine the active group
    gid_param = request.GET.get("gid")
    if gid_param:
        try:
            active_group = groups_map.get(int(gid_param)) or groups[0]
        except (ValueError, IndexError):
            active_group = groups[0] if groups else None
    else:
        active_group = groups[0] if groups else None

    if not active_group:
        # No groups — redirect to the Groups page (legacy edge case)
        return redirect("surveys:groups", slug=slug)

    ctx = _build_question_pane_context(request, survey, active_group)
    ctx["groups"] = groups
    ctx["active_group"] = active_group
    # The rail always renders when the survey has at least one group.
    # A visually-hidden heading preserves the section context for assistive
    # tech when there is only one section (per the design doc's a11y rule).
    ctx["single_section"] = len(groups) <= 1
    ctx["has_questions"] = survey.questions.exists()

    # Repeat info for the rail — same computation as survey_groups.
    # Lets the rail show a "Repeats" badge on repeated sections and a
    # "Make repeatable" button on non-repeated ones.
    repeat_info = _build_repeat_info(survey, groups)
    ctx["repeat_info"] = repeat_info
    ctx["existing_repeats"] = list(
        CollectionDefinition.objects.filter(survey=survey).order_by("name")
    )

    # HTMX section-switch requests return just the main-area partial.
    # The mobile dropdown and desktop rail both hit this URL with ?gid=<id>.
    if request.headers.get("HX-Request") and gid_param:
        return render(request, "surveys/partials/builder_section_swap.html", ctx)

    return render(request, "surveys/survey_builder.html", ctx)


@login_required
@require_http_methods(["GET"])
def survey_map(request: HttpRequest, slug: str) -> HttpResponse:
    """Survey Map — a standalone route for the branching visualiser.

    The visualiser was previously embedded at the bottom of the Organise page.
    Extracting it to its own route (``/<slug>/survey-map/``) gives it dedicated
    space and lets the Organise page focus on bulk reorder, repeats, and
    publishing. The visualiser itself is unchanged: it reuses the
    ``branching_visualizer.html`` partial and fetches its data from the existing
    read-only ``branching_data_api``.

    Security: ``@login_required`` + ``require_can_edit`` (the Survey Map is a
    builder tool; viewers don't need it) + GET-only (no write path here — the
    data API is read-only and the visualiser posts nothing).
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    # Section menu info for pickable badges (step 9).
    section_menu_info = None
    if survey.layout == Survey.Layout.SECTION_MENU:
        menu = getattr(survey, "section_menu", None)
        if menu is None:
            menu = SectionMenu.objects.create(survey=survey)
        _sync_section_menu_items(menu, survey)
        section_menu_info = {
            "menu": menu,
            "items": list(menu.items.select_related("group").order_by("order", "id")),
        }

    # RCT info for arm badges (step 9). Lists each arm and its sections so
    # the Survey Map can show which sections are arm-exclusive.
    rct_info = None
    if survey.layout == Survey.Layout.RCT:
        rmenu = getattr(survey, "randomised_menu", None)
        if rmenu is None:
            rmenu = RandomisedMenu.objects.create(survey=survey)
        rct_info = {
            "menu": rmenu,
            "arms": list(rmenu.arms.order_by("order", "id").prefetch_related("groups")),
        }

    # Staged info for phase badges (step 6). Lists each phase, its window,
    # and its sections so the Survey Map can show which sections belong to
    # which phase.
    staged_info = None
    if survey.layout == Survey.Layout.STAGED:
        smenu = getattr(survey, "staged_menu", None)
        if smenu is None:
            smenu = StagedMenu.objects.create(survey=survey)
        staged_info = {
            "menu": smenu,
            "phases": list(
                smenu.phases.order_by("order", "id").prefetch_related("groups")
            ),
        }

    # Matrix info for the Survey Map. Shows the landing-page prompt and
    # order mode so the author can see the matrix configuration at a glance.
    matrix_info = None
    if survey.layout == Survey.Layout.MATRIX:
        mmenu = getattr(survey, "matrix_menu", None)
        if mmenu is None:
            mmenu = MatrixMenu.objects.create(survey=survey)
        matrix_info = {"menu": mmenu}

    # Delphi info for round badges. Lists each round, its window, and
    # its sections so the Survey Map can show which sections belong to which
    # round. Also shows whether inter-round feedback has been generated.
    delphi_info = None
    if survey.layout == Survey.Layout.DELPHI:
        dmenu = getattr(survey, "delphi_menu", None)
        if dmenu is None:
            dmenu = DelphiMenu.objects.create(survey=survey)
        delphi_info = {
            "menu": dmenu,
            "rounds": list(
                dmenu.rounds.order_by("order", "id").prefetch_related("groups")
            ),
        }

    # Respondent categories info for the Survey Map. Lists each dimension
    # and its allowed values so the Survey Map can show which sections are
    # gated by which category values. Available for any layout when the
    # survey has RespondentCategory rows.
    category_info = None
    if survey.respondent_categories.exists():
        category_info = {
            "categories": list(survey.respondent_categories.order_by("order", "id")),
        }

    ctx = {
        "survey": survey,
        "has_questions": survey.questions.exists(),
        "section_menu_info": section_menu_info,
        "rct_info": rct_info,
        "staged_info": staged_info,
        "matrix_info": matrix_info,
        "delphi_info": delphi_info,
        "category_info": category_info,
    }
    return render(request, "surveys/survey_map.html", ctx)


def group_builder(request: HttpRequest, slug: str, gid: int) -> HttpResponse:
    """Deprecated: use `survey_builder` instead.

    This route is kept for bookmarked URLs. It renders the same shared
    question pane as the unified builder but without the section rail.
    New links should point at `/<slug>/builder/?gid=<gid>`.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    ctx = _build_question_pane_context(request, survey, group)
    return render(
        request,
        "surveys/group_builder.html",
        ctx,
    )


@login_required
@require_http_methods(["POST"])
def builder_demographics_update(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = survey.question_groups.filter(
        schema__template="patient_details_encrypted"
    ).first()
    if not group:
        raise Http404
    selected = request.POST.getlist("fields")
    allowed = [k for k in selected if k in DEMOGRAPHIC_FIELD_DEFS]
    schema = group.schema or {}
    schema["fields"] = allowed
    # include_imd only applies when post_code is selected
    include_imd_flag = request.POST.get("include_imd") in ("on", "true", "1")
    if "post_code" in allowed:
        schema["include_imd"] = bool(include_imd_flag)
    else:
        schema["include_imd"] = False
    group.schema = schema
    group.save(update_fields=["schema"])

    # Re-render the partial for the builder preview
    _, demographics_fields = _get_patient_group_and_fields(survey)
    include_imd = bool((group.schema or {}).get("include_imd"))
    return render(
        request,
        "surveys/partials/demographics_builder.html",
        {
            "survey": survey,
            "show_patient_details": True,
            "demographics_fields": demographics_fields,
            "demographic_defs": DEMOGRAPHIC_FIELD_DEFS,
            "include_imd": include_imd,
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_professional_update(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = survey.question_groups.filter(
        schema__template="professional_details"
    ).first()
    if not group:
        raise Http404
    selected = request.POST.getlist("fields")
    allowed = [k for k in selected if k in PROFESSIONAL_FIELD_DEFS]
    schema = group.schema or {}
    schema["fields"] = allowed
    # ODS toggles per field
    new_ods: dict[str, bool] = {}
    for k in PROFESSIONAL_ODS_FIELDS:
        if k in allowed:
            new_ods[k] = request.POST.get(f"ods_{k}") in ("on", "true", "1")
        else:
            new_ods[k] = False
    schema["ods"] = new_ods
    group.schema = schema
    group.save(update_fields=["schema"])

    # Re-render the partial for the builder preview
    _, professional_fields, professional_ods = _get_professional_group_and_fields(
        survey
    )
    professional_ods_on = [k for k, v in (professional_ods or {}).items() if v]
    professional_ods_pairs = [
        {"key": k, "label": PROFESSIONAL_FIELD_DEFS[k], "on": bool(v)}
        for k, v in (professional_ods or {}).items()
    ]
    return render(
        request,
        "surveys/partials/professional_builder.html",
        {
            "survey": survey,
            "show_professional_details": True,
            "professional_fields": professional_fields,
            "professional_defs": PROFESSIONAL_FIELD_DEFS,
            "professional_ods": professional_ods,
            "professional_ods_on": professional_ods_on,
            "professional_ods_pairs": professional_ods_pairs,
            "professional_field_datasets": PROFESSIONAL_FIELD_TO_DATASET,
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_question_create(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    form_data = _parse_builder_question_form(request.POST)
    text = form_data["text"]
    qtype = form_data["type"]
    required = form_data["required"]
    options = form_data["options"]
    dataset_key = form_data.get("dataset_key")
    group_id = request.POST.get("group_id")
    group = (
        QuestionGroup.objects.filter(id=group_id, owner=request.user).first()
        if group_id
        else None
    )
    order = (survey.questions.aggregate(models.Max("order")).get("order__max") or 0) + 1

    # Look up dataset if provided (with access control)
    dataset = None
    if dataset_key:
        from .models import DataSet
        from .permissions import survey_dataset_scope_q

        dataset = DataSet.objects.filter(
            survey_dataset_scope_q(survey, user=request.user),
            key=dataset_key,
            is_active=True,
        ).first()

    if qtype == SurveyQuestion.Types.GRID:
        # Grid: create the stem plus one child question per row. The stem
        # carries the shared scale; rows copy it into their own options so
        # every flat consumer (rendering, analytics, exports) works unchanged.
        # required lives on the rows — the stem has no answer (clean()
        # rejects a required grid parent).
        scale = _grid_scale(options)
        with transaction.atomic():
            parent = SurveyQuestion.objects.create(
                survey=survey,
                group=group,
                text=text or "Untitled",
                type=SurveyQuestion.Types.GRID,
                options=options,
                required=False,
                hidden_by_default=form_data["hidden_by_default"],
                order=order,
                dataset=dataset,
            )
            for idx, row_text in enumerate(form_data["grid_new_rows"]):
                SurveyQuestion.objects.create(
                    survey=survey,
                    group=group,
                    parent=parent,
                    text=row_text,
                    type=SurveyQuestion.Types.LIKERT,
                    options=[deepcopy(scale)],
                    required=required,
                    hidden_by_default=form_data["hidden_by_default"],
                    order=order + 1 + idx,
                )
    else:
        SurveyQuestion.objects.create(
            survey=survey,
            group=group,
            text=text or "Untitled",
            type=qtype,
            options=options,
            required=required,
            hidden_by_default=form_data["hidden_by_default"],
            order=order,
            dataset=dataset,
        )
    questions_qs = survey.questions.select_related("group").all()
    questions = _prepare_question_rendering(survey, questions_qs)
    groups = survey.question_groups.filter(owner=request.user)
    return render(
        request,
        "surveys/partials/questions_list.html",
        {
            "survey": survey,
            "questions": questions,
            "groups": groups,
            "message": "Question created.",
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_question_copy(request: HttpRequest, slug: str, qid: int) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(SurveyQuestion, id=qid, survey=survey)
    _duplicate_question(question)
    questions_qs = survey.questions.select_related("group").all()
    questions = _prepare_question_rendering(survey, questions_qs)
    groups = survey.question_groups.filter(owner=request.user)
    return render(
        request,
        "surveys/partials/questions_list.html",
        {
            "survey": survey,
            "questions": questions,
            "groups": groups,
            "message": "Question copied.",
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_question_condition_create(
    request: HttpRequest, slug: str, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(SurveyQuestion, id=qid, survey=survey)
    try:
        payload = _build_condition_payload(survey, question, request.POST)
    except ValidationError as exc:
        return JsonResponse({"errors": exc.message_dict}, status=400)

    condition = SurveyQuestionCondition(question=question, **payload)
    try:
        condition.full_clean()
    except ValidationError as exc:
        return JsonResponse({"errors": exc.message_dict}, status=400)
    condition.save()
    context_group_id = _safe_int(request.POST.get("context_group_id"))
    group_context = (
        survey.question_groups.filter(id=context_group_id).first()
        if context_group_id
        else None
    )
    return _render_template_question_row(
        request,
        survey,
        condition.question,
        group=group_context,
        message="Condition added.",
    )


@login_required
@require_http_methods(["POST"])
def builder_question_condition_update(
    request: HttpRequest, slug: str, qid: int, cid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(SurveyQuestion, id=qid, survey=survey)
    condition = get_object_or_404(SurveyQuestionCondition, id=cid, question=question)
    try:
        payload = _build_condition_payload(
            survey, question, request.POST, instance=condition
        )
    except ValidationError as exc:
        return JsonResponse({"errors": exc.message_dict}, status=400)

    for field, value in payload.items():
        setattr(condition, field, value)

    try:
        condition.full_clean()
    except ValidationError as exc:
        return JsonResponse({"errors": exc.message_dict}, status=400)

    condition.save(
        update_fields=[
            "operator",
            "action",
            "description",
            "value",
            "order",
            "target_question",
            "updated_at",
        ]
    )
    context_group_id = _safe_int(request.POST.get("context_group_id"))
    group_context = (
        survey.question_groups.filter(id=context_group_id).first()
        if context_group_id
        else None
    )
    return _render_template_question_row(
        request,
        survey,
        question,
        group=group_context,
        message="Condition updated.",
    )


@login_required
@require_http_methods(["POST"])
def builder_question_condition_delete(
    request: HttpRequest, slug: str, qid: int, cid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(SurveyQuestion, id=qid, survey=survey)
    condition = get_object_or_404(SurveyQuestionCondition, id=cid, question=question)
    condition.delete()
    context_group_id = _safe_int(request.POST.get("context_group_id"))
    group_context = (
        survey.question_groups.filter(id=context_group_id).first()
        if context_group_id
        else None
    )
    return _render_template_question_row(
        request,
        survey,
        question,
        group=group_context,
        message="Condition removed.",
    )


@login_required
@require_http_methods(["POST"])
def builder_group_question_create(
    request: HttpRequest, slug: str, gid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    form_data = _parse_builder_question_form(request.POST)
    text = form_data["text"]
    qtype = form_data["type"]
    required = form_data["required"]
    options = form_data["options"]
    dataset_key = form_data.get("dataset_key")
    order = (survey.questions.aggregate(models.Max("order")).get("order__max") or 0) + 1

    # Look up dataset if provided (with access control)
    dataset = None
    if dataset_key:
        from .models import DataSet
        from .permissions import survey_dataset_scope_q

        dataset = DataSet.objects.filter(
            survey_dataset_scope_q(survey, user=request.user),
            key=dataset_key,
            is_active=True,
        ).first()

    SurveyQuestion.objects.create(
        survey=survey,
        group=group,
        text=text or "Untitled",
        type=qtype,
        options=options,
        required=required,
        hidden_by_default=form_data["hidden_by_default"],
        order=order,
        dataset=dataset,
    )
    questions_qs = survey.questions.select_related("group").filter(group=group)
    questions = _prepare_question_rendering(survey, questions_qs)
    return render(
        request,
        "surveys/partials/questions_list_group.html",
        {
            "survey": survey,
            "group": group,
            "questions": questions,
            "message": "Question created.",
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_group_question_copy(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    question = get_object_or_404(SurveyQuestion, id=qid, survey=survey, group=group)
    _duplicate_question(question)
    questions_qs = survey.questions.select_related("group").filter(group=group)
    questions = _prepare_question_rendering(survey, questions_qs)
    return render(
        request,
        "surveys/partials/questions_list_group.html",
        {
            "survey": survey,
            "group": group,
            "questions": questions,
            "message": "Question copied.",
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_group_template_add(
    request: HttpRequest, slug: str, gid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    template_key = request.POST.get("template")
    required = request.POST.get("required") in ("on", "true", "1")
    message = "Template added."
    if template_key == "patient_details_encrypted":
        # Check if user can collect patient data (FREE tier cannot)
        from checktick_app.core.tier_limits import check_patient_data_permission

        can_collect, reason = check_patient_data_permission(request.user, survey=survey)
        if not can_collect:
            messages.error(request, reason)
            questions_qs = survey.questions.select_related("group").filter(group=group)
            questions = _prepare_question_rendering(survey, questions_qs)
            return render(
                request,
                "surveys/partials/questions_list_group.html",
                {
                    "survey": survey,
                    "group": group,
                    "questions": questions,
                    "message": reason,
                },
            )

        if survey.questions.filter(
            group=group, type=SurveyQuestion.Types.TEMPLATE_PATIENT
        ).exists():
            message = "Patient details template already exists in this group."
        else:
            order = (
                survey.questions.aggregate(models.Max("order")).get("order__max") or 0
            ) + 1
            default_options = _normalize_patient_template_options(
                {
                    "template": template_key,
                    "fields": [
                        {
                            "key": field,
                            "label": DEMOGRAPHIC_FIELD_DEFS.get(field, field),
                            "selected": True,
                        }
                        for field in PATIENT_TEMPLATE_DEFAULT_FIELDS
                    ],
                    "include_imd": False,
                }
            )
            SurveyQuestion.objects.create(
                survey=survey,
                group=group,
                text="Patient details (encrypted)",
                type=SurveyQuestion.Types.TEMPLATE_PATIENT,
                options=default_options,
                required=required,
                order=order,
            )
    elif template_key == "professional_details":
        if survey.questions.filter(
            group=group, type=SurveyQuestion.Types.TEMPLATE_PROFESSIONAL
        ).exists():
            message = "Professional details template already exists in this group."
        else:
            order = (
                survey.questions.aggregate(models.Max("order")).get("order__max") or 0
            ) + 1
            default_options = _normalize_professional_template_options(
                {
                    "template": template_key,
                    "fields": [
                        {
                            "key": field,
                            "label": PROFESSIONAL_FIELD_DEFS.get(field, field),
                            "selected": True,
                            "ods_enabled": bool(
                                PROFESSIONAL_TEMPLATE_DEFAULT_ODS.get(field)
                            ),
                        }
                        for field in PROFESSIONAL_TEMPLATE_DEFAULT_FIELDS
                    ],
                }
            )
            SurveyQuestion.objects.create(
                survey=survey,
                group=group,
                text="Professional details",
                type=SurveyQuestion.Types.TEMPLATE_PROFESSIONAL,
                options=default_options,
                required=required,
                order=order,
            )
    elif template_key == "content_block":
        order = (
            survey.questions.aggregate(models.Max("order")).get("order__max") or 0
        ) + 1
        SurveyQuestion.objects.create(
            survey=survey,
            group=group,
            text="Content block",
            type=SurveyQuestion.Types.CONTENT_BLOCK,
            options={
                "heading": "",
                "subtitle": "",
                "body_md": "",
                "image_id": None,
                "links": [],
                "consent": None,
                "render_once": True,
            },
            required=False,
            order=order,
        )
        message = "Content block added."
    else:
        message = "Unknown template."
        messages.error(request, "Unknown template.")
    questions_qs = survey.questions.select_related("group").filter(group=group)
    questions = _prepare_question_rendering(survey, questions_qs)
    return render(
        request,
        "surveys/partials/questions_list_group.html",
        {
            "survey": survey,
            "group": group,
            "questions": questions,
            "message": message,
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_question_template_patient_update(
    request: HttpRequest, slug: str, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(
        SurveyQuestion,
        id=qid,
        survey=survey,
        type=SurveyQuestion.Types.TEMPLATE_PATIENT,
    )

    normalized = _normalize_patient_template_options(question.options)
    selected = {
        key for key in request.POST.getlist("fields") if key in DEMOGRAPHIC_FIELD_DEFS
    }
    include_imd = request.POST.get("include_imd") in ("on", "true", "1")
    address_lookup = _resolve_address_lookup_flag(request, survey)

    updated_fields: list[dict[str, Any]] = []
    for field in normalized.get("fields", []):
        key = field.get("key")
        if not key:
            continue
        updated_fields.append(
            {
                "key": key,
                "label": field.get("label") or DEMOGRAPHIC_FIELD_DEFS.get(key, key),
                "selected": key in selected,
            }
        )

    question.options = _normalize_patient_template_options(
        {
            **normalized,
            "fields": updated_fields,
            "include_imd": include_imd,
            "address_lookup": address_lookup,
        }
    )
    question.save(update_fields=["options"])

    return _render_template_question_row(request, survey, question, keep_open=True)


@login_required
@require_http_methods(["POST"])
def builder_group_question_template_patient_update(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    question = get_object_or_404(
        SurveyQuestion,
        id=qid,
        survey=survey,
        group=group,
        type=SurveyQuestion.Types.TEMPLATE_PATIENT,
    )

    normalized = _normalize_patient_template_options(question.options)
    selected = {
        key for key in request.POST.getlist("fields") if key in DEMOGRAPHIC_FIELD_DEFS
    }
    include_imd = request.POST.get("include_imd") in ("on", "true", "1")
    address_lookup = _resolve_address_lookup_flag(request, survey)

    updated_fields: list[dict[str, Any]] = []
    for field in normalized.get("fields", []):
        key = field.get("key")
        if not key:
            continue
        updated_fields.append(
            {
                "key": key,
                "label": field.get("label") or DEMOGRAPHIC_FIELD_DEFS.get(key, key),
                "selected": key in selected,
            }
        )

    question.options = _normalize_patient_template_options(
        {
            **normalized,
            "fields": updated_fields,
            "include_imd": include_imd,
            "address_lookup": address_lookup,
        }
    )
    question.save(update_fields=["options"])

    return _render_template_question_row(
        request, survey, question, group=group, keep_open=True
    )


def _resolve_address_lookup_flag(request: HttpRequest, survey: Survey) -> bool:
    """Honour the address_lookup checkbox only when the owner's tier allows it.

    Address lookup uses the charged OS Places API, so it is gated to paid
    tiers (Project: premium survey only). When not permitted the flag is
    forced off and a message explains why — respondents can always enter
    addresses manually.
    """
    from checktick_app.core.tier_limits import check_address_lookup_permission

    requested = request.POST.get("address_lookup") in ("on", "true", "1")
    if not requested:
        return False
    allowed, reason = check_address_lookup_permission(request.user, survey=survey)
    if not allowed:
        messages.error(request, reason)
        return False
    return True


@login_required
@require_http_methods(["POST"])
def builder_question_template_professional_update(
    request: HttpRequest, slug: str, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(
        SurveyQuestion,
        id=qid,
        survey=survey,
        type=SurveyQuestion.Types.TEMPLATE_PROFESSIONAL,
    )

    normalized = _normalize_professional_template_options(question.options)
    selected = {
        key for key in request.POST.getlist("fields") if key in PROFESSIONAL_FIELD_DEFS
    }
    ods_flags = {
        key: request.POST.get(f"ods_{key}") in ("on", "true", "1")
        for key in PROFESSIONAL_ODS_FIELDS
    }
    address_lookup = _resolve_address_lookup_flag(request, survey)

    updated_fields: list[dict[str, Any]] = []
    for field in normalized.get("fields", []):
        key = field.get("key")
        if not key:
            continue
        allow_ods = bool(field.get("allow_ods")) or key in PROFESSIONAL_ODS_FIELDS
        ods_enabled = allow_ods and ods_flags.get(key, False)
        if key not in selected:
            ods_enabled = False
        updated_fields.append(
            {
                "key": key,
                "label": field.get("label") or PROFESSIONAL_FIELD_DEFS.get(key, key),
                "selected": key in selected,
                "allow_ods": allow_ods,
                "ods_enabled": ods_enabled,
            }
        )

    question.options = _normalize_professional_template_options(
        {**normalized, "fields": updated_fields, "address_lookup": address_lookup}
    )
    question.save(update_fields=["options"])

    return _render_template_question_row(request, survey, question, keep_open=True)


@login_required
@require_http_methods(["POST"])
def builder_group_question_template_professional_update(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    question = get_object_or_404(
        SurveyQuestion,
        id=qid,
        survey=survey,
        group=group,
        type=SurveyQuestion.Types.TEMPLATE_PROFESSIONAL,
    )

    normalized = _normalize_professional_template_options(question.options)
    selected = {
        key for key in request.POST.getlist("fields") if key in PROFESSIONAL_FIELD_DEFS
    }
    ods_flags = {
        key: request.POST.get(f"ods_{key}") in ("on", "true", "1")
        for key in PROFESSIONAL_ODS_FIELDS
    }
    address_lookup = _resolve_address_lookup_flag(request, survey)

    updated_fields: list[dict[str, Any]] = []
    for field in normalized.get("fields", []):
        key = field.get("key")
        if not key:
            continue
        allow_ods = bool(field.get("allow_ods")) or key in PROFESSIONAL_ODS_FIELDS
        ods_enabled = allow_ods and ods_flags.get(key, False)
        if key not in selected:
            ods_enabled = False
        updated_fields.append(
            {
                "key": key,
                "label": field.get("label") or PROFESSIONAL_FIELD_DEFS.get(key, key),
                "selected": key in selected,
                "allow_ods": allow_ods,
                "ods_enabled": ods_enabled,
            }
        )

    question.options = _normalize_professional_template_options(
        {**normalized, "fields": updated_fields, "address_lookup": address_lookup}
    )
    question.save(update_fields=["options"])

    return _render_template_question_row(
        request, survey, question, group=group, keep_open=True
    )


def _parse_content_block_form(request: HttpRequest, question: SurveyQuestion) -> None:
    """Parse the content block configure form and update ``question.options``.

    Shared by the group-scoped and survey-scoped update views. Reads:
    - ``heading``: rendered heading (optional)
    - ``subtitle``: rendered subtitle (optional)
    - ``body_md``: Markdown body (optional)
    - ``content_block_image``: uploaded image file (optional, multipart). The
      uploaded image replaces the previously referenced one (its
      QuestionImage row is deleted so storage does not accumulate
      unreachable files).
    - ``remove_image``: clear the image (deletes the referenced
      QuestionImage row)
    - ``link_label[]`` / ``link_url[]``: parallel lists of link pairs
    - ``consent_statement``: consent statement text (optional)
    - ``consent_required``: if on, participant must agree to progress
    - ``render_once``: render once toggle
    - ``is_delphi_feedback``: mark this content block as Delphi inter-round
      feedback (body is substituted from the previous round's aggregate
      feedback at view time; only relevant for Delphi layout surveys)

    When consent is configured, a linked ``yesno`` question is created (or
    updated) in the same group, hidden from the builder list via a marker in
    its ``options``. The answer is stored on the yesno question for a clean
    audit trail.

    Returns an error message string if an uploaded image failed validation
    (the rest of the form is still saved, and the existing image is kept),
    otherwise ``None``.
    """
    from checktick_app.core.markdown_safety import sanitise_link_url

    heading = (request.POST.get("heading") or "").strip()
    subtitle = (request.POST.get("subtitle") or "").strip()
    body_md = (request.POST.get("body_md") or "").strip()
    render_once = (request.POST.get("render_once") or "").lower() not in {
        "",
        "false",
        "no",
        "off",
        "0",
    }
    is_delphi_feedback = request.POST.get("is_delphi_feedback") in {
        "on",
        "true",
        "1",
        "yes",
    }
    labels = request.POST.getlist("link_label")
    urls = request.POST.getlist("link_url")
    links = []
    for i in range(max(len(labels), len(urls))):
        label = (labels[i] if i < len(labels) else "").strip()
        url = (urls[i] if i < len(urls) else "").strip()
        url = sanitise_link_url(url)
        if label and url:
            links.append({"label": label, "url": url})

    # Image: upload is part of this form (multipart) — the old separate
    # endpoint was POST-only JSON with no UI, so the builder's "Upload
    # Image" link 405'd. A new file replaces the referenced image (old row
    # deleted); remove_image clears it. On a validation failure the rest of
    # the form still saves and the existing image is kept.
    from .models import QuestionImage

    existing_opts = question.options if isinstance(question.options, dict) else {}
    image_id = existing_opts.get("image_id")
    image_error: str | None = None

    if request.POST.get("remove_image") in {"on", "true", "1", "yes"}:
        if image_id:
            QuestionImage.objects.filter(id=image_id, question_id=question.id).delete()
        image_id = None

    uploaded_image = request.FILES.get("content_block_image")
    if uploaded_image is not None:
        success, error = _validate_and_process_image(uploaded_image)
        if success:
            if image_id:
                QuestionImage.objects.filter(
                    id=image_id, question_id=question.id
                ).delete()
            max_order = (
                question.images.aggregate(models.Max("order")).get("order__max") or 0
            )
            image = QuestionImage.objects.create(
                question=question,
                image=uploaded_image,
                label="",
                order=max_order + 1,
            )
            image_id = image.id
        else:
            image_error = error

    # Consent: if a consent statement is provided, create or update a linked
    # yesno question. If the statement is cleared, delete the linked question.
    consent_statement = (request.POST.get("consent_statement") or "").strip()
    consent_required = request.POST.get("consent_required") in {
        "on",
        "true",
        "1",
        "yes",
    }
    consent = existing_opts.get("consent")
    linked_qid = consent.get("question_id") if isinstance(consent, dict) else None

    if consent_statement:
        # Create or update the linked yesno question.
        if linked_qid:
            linked_q = SurveyQuestion.objects.filter(
                id=linked_qid, survey=question.survey
            ).first()
        else:
            linked_q = None

        if linked_q is None:
            # Create a new yesno question in the same group.
            order = (
                question.survey.questions.aggregate(models.Max("order")).get(
                    "order__max"
                )
                or 0
            ) + 1
            linked_q = SurveyQuestion.objects.create(
                survey=question.survey,
                group=question.group,
                text=f"Consent (content block: {question.text[:50]})",
                type=SurveyQuestion.Types.YESNO,
                options=[
                    {"label": "I agree", "value": "yes"},
                    {"label": "I do not agree", "value": "no"},
                ],
                required=consent_required,
                order=order,
            )
            # Mark it as hidden from the builder list (linked to this content block).
            linked_q.options = [
                {"label": "I agree", "value": "yes"},
                {"label": "I do not agree", "value": "no"},
                {"_content_block_parent": question.id},
            ]
            linked_q.save(update_fields=["options", "required"])
        else:
            # Update the existing linked question.
            linked_q.required = consent_required
            linked_q.save(update_fields=["required"])

        consent = {
            "question_id": linked_q.id,
            "statement": consent_statement,
            "required": consent_required,
        }
    else:
        # No consent statement — delete the linked question if it exists.
        if linked_qid:
            SurveyQuestion.objects.filter(
                id=linked_qid, survey=question.survey
            ).delete()
        consent = None

    question.options = {
        "heading": heading,
        "subtitle": subtitle,
        "body_md": body_md,
        "image_id": image_id,
        "links": links,
        "consent": consent,
        "render_once": render_once,
        "is_delphi_feedback": is_delphi_feedback,
    }
    question.save(update_fields=["options"])
    return image_error


@login_required
@require_http_methods(["POST"])
def builder_question_content_block_update(
    request: HttpRequest, slug: str, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(
        SurveyQuestion,
        id=qid,
        survey=survey,
        type=SurveyQuestion.Types.CONTENT_BLOCK,
    )
    image_error = _parse_content_block_form(request, question)
    return _render_template_question_row(
        request, survey, question, keep_open=True, error_message=image_error
    )


@login_required
@require_http_methods(["POST"])
def builder_group_question_content_block_update(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    question = get_object_or_404(
        SurveyQuestion,
        id=qid,
        survey=survey,
        group=group,
        type=SurveyQuestion.Types.CONTENT_BLOCK,
    )
    image_error = _parse_content_block_form(request, question)
    return _render_template_question_row(
        request,
        survey,
        question,
        group=group,
        keep_open=True,
        error_message=image_error,
    )


def _sync_grid_rows(q: SurveyQuestion, form_data: dict[str, Any], post) -> None:
    """Sync a grid's rows from the edit form.

    Existing rows post as ``grid_row_id_<id>`` inputs — text is updated in
    place so row identity (and with it any existing answers) survives a
    rename. Rows whose input is missing from the POST were removed in the
    browser and are deleted — their answers cascade with them. New rows
    from the ``grid_new_rows`` textarea are appended, then all rows are
    renumbered relative to the parent so their sort stays tidy.

    The shared scale and the stem's required/hidden flags are re-applied to
    every row so a scale edit or required toggle reaches the whole grid.
    """
    scale = _grid_scale(form_data["options"])
    rows_required = form_data["required"]
    rows_hidden = form_data["hidden_by_default"]
    existing = list(q.subquestions.order_by("order", "id"))
    kept: list[SurveyQuestion] = []
    for row in existing:
        val = (post.get(f"grid_row_id_{row.id}") or "").strip()
        if not val:
            # Removed in the browser — delete the row (answers cascade).
            row.delete()
            continue
        row.text = val
        row.options = [deepcopy(scale)]
        row.required = rows_required
        row.hidden_by_default = rows_hidden
        row.save()
        kept.append(row)
    base = q.order
    for idx, row_text in enumerate(form_data["grid_new_rows"]):
        kept.append(
            SurveyQuestion.objects.create(
                survey=q.survey,
                group=q.group,
                parent=q,
                text=row_text,
                type=SurveyQuestion.Types.LIKERT,
                options=[deepcopy(scale)],
                required=rows_required,
                hidden_by_default=rows_hidden,
                order=base + 1 + idx,
            )
        )
    # Renumber rows sequentially under the parent (relative order kept) —
    # create may have appended past stale orders left by earlier edits.
    for idx, row in enumerate(kept):
        want = base + 1 + idx
        if row.order != want:
            row.order = want
            row.save(update_fields=["order"])


@login_required
@require_http_methods(["POST"])
def builder_question_edit(request: HttpRequest, slug: str, qid: int) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    q = get_object_or_404(SurveyQuestion, id=qid, survey=survey)
    form_data = _parse_builder_question_form(request.POST)
    old_type = q.type
    q.text = form_data["text"] or "Untitled"
    q.type = form_data["type"]
    # Grid stems have no answer of their own — required on the stem applies
    # to every row instead (clean() rejects a required grid parent).
    q.required = (
        False
        if form_data["type"] == SurveyQuestion.Types.GRID
        else form_data["required"]
    )
    q.hidden_by_default = form_data["hidden_by_default"]
    q.options = form_data["options"]
    dataset_key = form_data.get("dataset_key")
    group_id = request.POST.get("group_id")
    q.group = (
        QuestionGroup.objects.filter(id=group_id, owner=request.user).first()
        if group_id
        else None
    )

    # Look up dataset if provided (with access control)
    if dataset_key:
        from .models import DataSet
        from .permissions import survey_dataset_scope_q

        q.dataset = DataSet.objects.filter(
            survey_dataset_scope_q(survey, user=request.user),
            key=dataset_key,
            is_active=True,
        ).first()
    else:
        q.dataset = None

    with transaction.atomic():
        q.save()
        if q.type == SurveyQuestion.Types.GRID:
            _sync_grid_rows(q, form_data, request.POST)
        elif old_type == SurveyQuestion.Types.GRID:
            # Switched away from grid: rows would render nowhere — delete
            # them (answers cascade; a grid row cannot stand alone).
            q.subquestions.all().delete()
    return _render_template_question_row(
        request,
        survey,
        q,
        message="Question updated.",
    )


@login_required
@require_http_methods(["POST"])
def builder_group_question_edit(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    q = get_object_or_404(SurveyQuestion, id=qid, survey=survey, group=group)
    form_data = _parse_builder_question_form(request.POST)
    old_type = q.type
    q.text = form_data["text"] or "Untitled"
    q.type = form_data["type"]
    # Grid stems have no answer of their own — required on the stem applies
    # to every row instead (clean() rejects a required grid parent).
    q.required = (
        False
        if form_data["type"] == SurveyQuestion.Types.GRID
        else form_data["required"]
    )
    q.hidden_by_default = form_data["hidden_by_default"]
    q.options = form_data["options"]
    dataset_key = form_data.get("dataset_key")

    # Look up dataset if provided (with access control)
    if dataset_key:
        from .models import DataSet
        from .permissions import survey_dataset_scope_q

        q.dataset = DataSet.objects.filter(
            survey_dataset_scope_q(survey, user=request.user),
            key=dataset_key,
            is_active=True,
        ).first()
    else:
        q.dataset = None

    with transaction.atomic():
        q.save()
        if q.type == SurveyQuestion.Types.GRID:
            _sync_grid_rows(q, form_data, request.POST)
        elif old_type == SurveyQuestion.Types.GRID:
            # Switched away from grid: rows would render nowhere — delete
            # them (answers cascade; a grid row cannot stand alone).
            q.subquestions.all().delete()
    return _render_template_question_row(
        request,
        survey,
        q,
        group=group,
        message="Question updated.",
    )


@login_required
@require_http_methods(["POST"])
def builder_question_delete(request: HttpRequest, slug: str, qid: int) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    q = get_object_or_404(SurveyQuestion, id=qid, survey=survey)
    q.delete()
    questions_qs = survey.questions.select_related("group").all()
    questions = _prepare_question_rendering(survey, questions_qs)
    groups = survey.question_groups.filter(owner=request.user)
    return render(
        request,
        "surveys/partials/questions_list.html",
        {
            "survey": survey,
            "questions": questions,
            "groups": groups,
            "message": "Question deleted.",
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_group_question_delete(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    q = get_object_or_404(SurveyQuestion, id=qid, survey=survey, group=group)
    q.delete()
    questions_qs = survey.questions.select_related("group").filter(group=group)
    questions = _prepare_question_rendering(survey, questions_qs)
    return render(
        request,
        "surveys/partials/questions_list_group.html",
        {
            "survey": survey,
            "group": group,
            "questions": questions,
            "message": "Question deleted.",
        },
    )


def _builder_move_rail_context(request: HttpRequest, survey: Survey) -> dict:
    """Context for an OOB rail swap after a question move (counts change)."""
    order_ids = _resolved_group_order_ids(survey)
    groups_qs = survey.question_groups.annotate(
        q_count=models.Count(
            "surveyquestion", filter=models.Q(surveyquestion__survey=survey)
        )
    )
    groups_map = {g.id: g for g in groups_qs}
    groups = [groups_map[gid] for gid in order_ids if gid in groups_map]
    return {
        "survey": survey,
        "groups": groups,
        "active_group": groups[0] if groups else None,
        "repeat_info": _build_repeat_info(survey, groups),
        "can_edit": can_edit_survey(request.user, survey),
        "rail_oob": 1,
    }


def _perform_builder_question_move(
    request: HttpRequest,
    survey: Survey,
    q: SurveyQuestion,
    source_group: QuestionGroup | None,
) -> HttpResponse:
    """Shared implementation for the two move routes.

    Moves the question (plus grid rows as a block) to the end of the target
    section. Appending at the end is deliberate: jump_to rules that target a
    section resolve to its first question at config-build time, so a move can
    never accidentally re-anchor the *destination* section's jumps.
    """
    target_gid_raw = request.POST.get("target_gid", "")
    if not target_gid_raw.isdigit():
        message = "Choose a section to move the question to."
    else:
        target = QuestionGroup.objects.filter(
            id=int(target_gid_raw), surveys=survey
        ).first()
        if target is None:
            message = "That section no longer exists."
        elif source_group is not None and target.id == source_group.id:
            message = "The question is already in that section."
        else:
            rows = (
                list(SurveyQuestion.objects.filter(parent=q))
                if q.type == SurveyQuestion.Types.GRID
                else []
            )
            max_order = (
                survey.questions.filter(group=target)
                .aggregate(models.Max("order"))
                .get("order__max")
            )
            q.group = target
            q.order = (max_order or 0) + 1
            q.save(update_fields=["group", "order"])
            for row in rows:
                row.group = target
                row.save(update_fields=["group"])
            if rows:
                message = f'Grid and its {len(rows)} row(s) moved to "{target.name}".'
            else:
                message = f'Question moved to "{target.name}".'

    questions_qs = survey.questions.select_related("group")
    if source_group is not None:
        questions_qs = questions_qs.filter(group=source_group)
        template_name = "surveys/partials/questions_list_group.html"
        ctx = {
            "survey": survey,
            "group": source_group,
            "questions": _prepare_question_rendering(survey, questions_qs),
            "message": message,
        }
    else:
        questions_qs = questions_qs.filter(group__isnull=True)
        template_name = "surveys/partials/questions_list.html"
        ctx = {
            "survey": survey,
            "questions": _prepare_question_rendering(survey, questions_qs),
            "groups": survey.question_groups.filter(owner=request.user),
            "message": message,
        }
    ctx.update(_builder_move_rail_context(request, survey))
    return render(request, template_name, ctx)


@login_required
@require_http_methods(["POST"])
def builder_question_move(request: HttpRequest, slug: str, qid: int) -> HttpResponse:
    """Move an ungrouped builder question into a section (POST target_gid)."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    q = get_object_or_404(
        SurveyQuestion, id=qid, survey=survey, group__isnull=True, parent__isnull=True
    )
    return _perform_builder_question_move(request, survey, q, source_group=None)


@login_required
@require_http_methods(["POST"])
def builder_group_question_move(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    """Move a builder question from one section to another (POST target_gid)."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    q = get_object_or_404(
        SurveyQuestion, id=qid, survey=survey, group=group, parent__isnull=True
    )
    return _perform_builder_question_move(request, survey, q, source_group=group)


@login_required
@require_http_methods(["POST"])
def builder_questions_reorder(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    order_csv = request.POST.get("order", "")  # expects comma-separated ids
    ids = [int(i) for i in order_csv.split(",") if i.isdigit()]
    for idx, qid in enumerate(ids):
        SurveyQuestion.objects.filter(id=qid, survey=survey).update(order=idx)
    questions_qs = survey.questions.select_related("group").all()
    questions = _prepare_question_rendering(survey, questions_qs)
    groups = survey.question_groups.filter(owner=request.user)
    return render(
        request,
        "surveys/partials/questions_list.html",
        {
            "survey": survey,
            "questions": questions,
            "groups": groups,
            "message": "Order updated.",
        },
    )


@login_required
@require_http_methods(["POST"])
def builder_group_questions_reorder(
    request: HttpRequest, slug: str, gid: int
) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    order_csv = request.POST.get("order", "")
    ids = [int(i) for i in order_csv.split(",") if i.isdigit()]
    for idx, qid in enumerate(ids):
        SurveyQuestion.objects.filter(id=qid, survey=survey, group=group).update(
            order=idx
        )
    questions_qs = survey.questions.select_related("group").filter(group=group)
    questions = _prepare_question_rendering(survey, questions_qs)
    return render(
        request,
        "surveys/partials/questions_list_group.html",
        {
            "survey": survey,
            "group": group,
            "questions": questions,
            "message": "Order updated.",
        },
    )


# Maximum file size for uploaded images (1MB)
MAX_IMAGE_SIZE = 1 * 1024 * 1024  # 1MB
# Maximum image dimensions
MAX_IMAGE_DIMENSION = 800
# Allowed raster image formats (extensions)
ALLOWED_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
# Allowed raster image MIME types
ALLOWED_IMAGE_MIMES = {
    "image/png",
    "image/jpeg",
    "image/webp",
}


def _validate_and_process_image(uploaded_file) -> tuple[bool, str]:
    """
    Validate and optionally resize an uploaded image.

    Returns:
        (success, error_message) - if success is False, error_message contains
        the reason
    """
    import os

    from PIL import Image

    # Check file size
    if uploaded_file.size > MAX_IMAGE_SIZE:
        return False, _("Image file is too large. Maximum size is 1MB.")

    # Check extension
    _base, ext = os.path.splitext(uploaded_file.name.lower())
    if ext not in ALLOWED_IMAGE_EXTENSIONS:
        return False, _("Invalid image format. Allowed formats: PNG, JPG, WebP.")

    # Check MIME type
    content_type = uploaded_file.content_type
    if content_type not in ALLOWED_IMAGE_MIMES:
        return False, _("Invalid image type. Allowed types: PNG, JPG, WebP.")

    # Validate the image can be opened and check dimensions
    try:
        img = Image.open(uploaded_file)
        img.verify()  # Verify it's a valid image

        # Re-open after verify (verify closes the file)
        uploaded_file.seek(0)
        img = Image.open(uploaded_file)

        if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1:
            return False, _("Animated images are not supported.")

        # Resize if too large
        if img.width > MAX_IMAGE_DIMENSION or img.height > MAX_IMAGE_DIMENSION:
            img.thumbnail(
                (MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION), Image.Resampling.LANCZOS
            )

            # Save the resized image back to the file
            from io import BytesIO

            buffer = BytesIO()
            img_format = (
                "PNG"
                if ext == ".png"
                else "JPEG" if ext in (".jpg", ".jpeg") else "WEBP"
            )
            img.save(buffer, format=img_format, quality=85)
            buffer.seek(0)

            # Update the file content
            uploaded_file.file = buffer
            uploaded_file.size = buffer.getbuffer().nbytes

        uploaded_file.seek(0)
        return True, ""

    except Exception as e:
        return False, _("Invalid or corrupted image file: %(error)s") % {
            "error": str(e)
        }


@login_required
@require_http_methods(["POST"])
def builder_question_image_upload(
    request: HttpRequest, slug: str, qid: int
) -> HttpResponse:
    """Upload an image for an image choice question (no group)."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(
        SurveyQuestion, id=qid, survey=survey, group__isnull=True
    )
    return _handle_image_upload(request, survey, question)


@login_required
@require_http_methods(["POST"])
def builder_group_question_image_upload(
    request: HttpRequest, slug: str, gid: int, qid: int
) -> HttpResponse:
    """Upload an image for an image choice question (with group)."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    question = get_object_or_404(SurveyQuestion, id=qid, survey=survey, group=group)
    return _handle_image_upload(request, survey, question)


def _handle_image_upload(
    request: HttpRequest, survey: Survey, question: SurveyQuestion
) -> HttpResponse:
    """Common handler for image uploads."""
    from .models import QuestionImage

    if question.type not in (
        SurveyQuestion.Types.IMAGE_CHOICE,
        SurveyQuestion.Types.CONTENT_BLOCK,
    ):
        return JsonResponse(
            {"success": False, "error": _("Question does not support image upload.")},
            status=400,
        )

    uploaded_file = request.FILES.get("image")
    if not uploaded_file:
        return JsonResponse(
            {"success": False, "error": _("No image file provided.")},
            status=400,
        )

    # Validate and process the image
    success, error = _validate_and_process_image(uploaded_file)
    if not success:
        return JsonResponse({"success": False, "error": error}, status=400)

    # Get the label from the request
    label = request.POST.get("label", "").strip()

    # Calculate the order for the new image
    max_order = question.images.aggregate(models.Max("order")).get("order__max") or 0

    # Create the QuestionImage
    image = QuestionImage.objects.create(
        question=question,
        image=uploaded_file,
        label=label,
        order=max_order + 1,
    )

    return JsonResponse(
        {
            "success": True,
            "image": {
                "id": image.id,
                "url": image.url,
                "label": image.label,
                "order": image.order,
            },
            "message": _("Image uploaded successfully."),
        }
    )


@login_required
@require_http_methods(["POST", "DELETE"])
def builder_question_image_delete(
    request: HttpRequest, slug: str, qid: int, img_id: int
) -> HttpResponse:
    """Delete an image from an image choice question (no group)."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    question = get_object_or_404(
        SurveyQuestion, id=qid, survey=survey, group__isnull=True
    )
    return _handle_image_delete(request, survey, question, img_id)


@login_required
@require_http_methods(["POST", "DELETE"])
def builder_group_question_image_delete(
    request: HttpRequest, slug: str, gid: int, qid: int, img_id: int
) -> HttpResponse:
    """Delete an image from an image choice question (with group)."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    group = get_object_or_404(QuestionGroup, id=gid, surveys=survey)
    question = get_object_or_404(SurveyQuestion, id=qid, survey=survey, group=group)
    return _handle_image_delete(request, survey, question, img_id)


def _handle_image_delete(
    request: HttpRequest, survey: Survey, question: SurveyQuestion, img_id: int
) -> HttpResponse:
    """Common handler for image deletion."""
    from .models import QuestionImage

    image = get_object_or_404(QuestionImage, id=img_id, question=question)

    # Delete the file from storage
    if image.image:
        image.image.delete(save=False)

    # Delete the model instance
    image.delete()

    return JsonResponse(
        {
            "success": True,
            "message": _("Image deleted successfully."),
        }
    )


@login_required
@require_http_methods(["POST"])
def section_menu_intro_image_upload(request: HttpRequest, slug: str) -> HttpResponse:
    """Upload an image for the Section menu intro/landing content block.

    Stores the image under ``intro_images/{slug}/`` and returns the URL.
    The URL is stored in ``SectionMenu.intro_content['image_url']`` by the
    caller (the Organise page form saves it as a hidden field).
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    if survey.layout != Survey.Layout.SECTION_MENU:
        return JsonResponse(
            {"success": False, "error": _("Not a section menu survey.")},
            status=400,
        )
    return _handle_intro_image_upload(request, survey, "section_menu")


@login_required
@require_http_methods(["POST"])
def diary_intro_image_upload(request: HttpRequest, slug: str) -> HttpResponse:
    """Upload an image for the Diary intro/landing content block."""
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    if survey.layout != Survey.Layout.DIARY:
        return JsonResponse(
            {"success": False, "error": _("Not a diary survey.")},
            status=400,
        )
    return _handle_intro_image_upload(request, survey, "diary")


def _handle_intro_image_upload(
    request: HttpRequest, survey: Survey, layout_key: str
) -> HttpResponse:
    """Shared handler for intro image uploads.

    Stores the file in ``intro_images/{slug}/{uuid}.{ext}`` and returns
    the URL + alt text. The caller stores these in the menu's
    ``intro_content`` JSON dict via hidden form fields.
    """
    import os
    import uuid

    from django.core.files.storage import default_storage

    uploaded_file = request.FILES.get("image")
    if not uploaded_file:
        return JsonResponse(
            {"success": False, "error": _("No image file provided.")},
            status=400,
        )

    success, error = _validate_and_process_image(uploaded_file)
    if not success:
        return JsonResponse({"success": False, "error": error}, status=400)

    ext = os.path.splitext(uploaded_file.name.lower())[1]
    filename = f"{uuid.uuid4().hex}{ext}"
    path = f"intro_images/{survey.slug}/{filename}"
    saved_name = default_storage.save(path, uploaded_file)
    url = default_storage.url(saved_name)

    alt = request.POST.get("alt", "").strip()

    return JsonResponse(
        {
            "success": True,
            "image_url": url,
            "alt": alt,
            "message": _("Image uploaded successfully."),
        }
    )


@login_required
@require_http_methods(["POST"])
def builder_group_create(request: HttpRequest, slug: str) -> HttpResponse:
    from django.utils.html import strip_tags as _strip_tags_group

    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)
    name = _strip_tags_group(request.POST.get("name", "").strip()) or "New Group"
    g = QuestionGroup.objects.create(name=name, owner=request.user)
    questions_qs = survey.questions.select_related("group").all()
    questions = _prepare_question_rendering(survey, questions_qs)
    survey.question_groups.add(g)
    groups = survey.question_groups.filter(owner=request.user)
    return render(
        request,
        "surveys/partials/questions_list.html",
        {"survey": survey, "questions": questions, "groups": groups},
    )


def _clear_existing_bulk_import_content(survey: Survey) -> dict[str, int]:
    """Remove existing groups, questions, and collections before an import."""

    removed_questions = survey.questions.count()
    removed_collections = survey.collections.count()

    existing_groups = list(survey.question_groups.prefetch_related("surveys").all())
    groups_detached = len(existing_groups)

    shared_or_external_ids: set[int] = set()
    for group in existing_groups:
        if group.shared or any(s.id != survey.id for s in group.surveys.all()):
            shared_or_external_ids.add(group.id)

    # Remove dependent structures first to satisfy FK constraints
    survey.collections.all().delete()
    survey.questions.all().delete()

    # Detach all question groups from the survey, then delete the ones that are
    # unshared and no longer referenced elsewhere.
    survey.question_groups.clear()
    deletable_group_ids = [
        group.id for group in existing_groups if group.id not in shared_or_external_ids
    ]
    if deletable_group_ids:
        QuestionGroup.objects.filter(id__in=deletable_group_ids).delete()

    return {
        "questions": removed_questions,
        "collections": removed_collections,
        "detached_groups": groups_detached,
        "deleted_groups": len(deletable_group_ids),
    }


def _inject_datasets_context(session: "LLMConversationSession", survey: Survey) -> None:
    """Inject available dataset keys as an initial system message in a new LLM session.

    This gives the AI knowledge of the user's accessible datasets so it can emit
    correct `dataset: <key>` lines when generating dropdown questions.
    """
    available = get_available_datasets(
        organization=survey.organization,
        team=survey.team,
        user=survey.owner,
    )
    if not available:
        return
    lines = [f"  - {key}: {name}" for key, name in sorted(available.items())]
    context_msg = (
        "AVAILABLE DATASETS FOR THIS SURVEY:\n"
        "When generating dropdown questions, reference a dataset by adding "
        "`dataset: <key>` immediately after the `(dropdown)` line instead of listing manual options.\n"
        "Available dataset keys:\n" + "\n".join(lines)
    )
    session.add_message("system", context_msg)


def _handle_llm_new_session(request: HttpRequest, survey: Survey) -> JsonResponse:
    """
    Handle LLM new session creation (AJAX only).
    Security: Only authenticated users with edit permission can create sessions.
    """
    if not settings.LLM_ENABLED:
        return JsonResponse(
            {"status": "error", "message": "AI generation not available"}, status=400
        )

    # Deactivate any existing session
    LLMConversationSession.objects.filter(
        survey=survey, user=request.user, is_active=True
    ).update(is_active=False)

    # Create new session
    session = LLMConversationSession.objects.create(survey=survey, user=request.user)

    # Inject available datasets so the AI can reference correct keys in dropdown questions
    _inject_datasets_context(session, survey)

    # Audit log
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.SURVEY,
        survey=survey,
        action=AuditLog.Action.ADD,
        target_user=request.user,
        metadata={"action": "llm_session_started", "session_id": str(session.id)},
    )

    return JsonResponse(
        {
            "status": "success",
            "session_id": str(session.id),
            "message": "New conversation started",
        }
    )


def _handle_llm_send_message(request: HttpRequest, survey: Survey) -> JsonResponse:
    """
    Handle LLM message sending (AJAX only).
    Security: Session must belong to requesting user, no survey modification occurs here.
    """
    if not settings.LLM_ENABLED:
        return JsonResponse(
            {"status": "error", "message": "AI generation not available"}, status=400
        )

    # Get user's active session
    session = LLMConversationSession.objects.filter(
        survey=survey, user=request.user, is_active=True
    ).first()

    if not session:
        return JsonResponse(
            {"status": "error", "message": "No active session"}, status=400
        )

    user_message = request.POST.get("message", "").strip()
    if not user_message:
        return JsonResponse(
            {"status": "error", "message": "Message cannot be empty"}, status=400
        )

    # Add user message to history
    session.add_message("user", user_message)

    try:
        # Get LLM response
        llm_client = ConversationalSurveyLLM()
        llm_response = llm_client.chat(session.get_conversation_for_llm())

        if not llm_response:
            return JsonResponse(
                {"status": "error", "message": "Failed to get response from AI"},
                status=500,
            )

        # Add assistant response to history
        session.add_message("assistant", llm_response)

        # Try to extract and validate markdown
        markdown = llm_client.extract_markdown(llm_response)
        markdown_valid = False
        validation_errors = []

        if markdown:
            # Sanitize
            markdown = llm_client.sanitize_markdown(markdown)

            # Validate against parser (but don't create anything yet!)
            try:
                parse_bulk_markdown_with_collections(markdown)
                markdown_valid = True

                # Update session with valid markdown
                session.current_markdown = markdown
                session.save()

            except BulkParseError as e:
                validation_errors.append(str(e))

        # Audit log for message
        AuditLog.objects.create(
            actor=request.user,
            scope=AuditLog.Scope.SURVEY,
            survey=survey,
            action=AuditLog.Action.UPDATE,
            target_user=request.user,
            metadata={
                "action": "llm_message_sent",
                "session_id": str(session.id),
                "markdown_valid": markdown_valid,
            },
        )

        phase = "implementation" if markdown else "planning"
        return JsonResponse(
            {
                "status": "success",
                "assistant_message": llm_response,
                "markdown": markdown if markdown else session.current_markdown,
                "markdown_valid": markdown_valid,
                "validation_errors": validation_errors,
                "timestamp": timezone.now().isoformat(),
                "phase": phase,
                "llm_phase": phase,
            }
        )

    except ValueError as e:
        logger.error(f"LLM configuration error: {e}")
        return JsonResponse(
            {"status": "error", "message": "AI generation not properly configured"},
            status=500,
        )
    except Exception as e:
        logger.error(f"LLM chat error: {e}", exc_info=True)
        return JsonResponse(
            {"status": "error", "message": "Unexpected error occurred"}, status=500
        )


@login_required
def _handle_llm_ai_chat(
    request: HttpRequest, survey: Survey, data: dict
) -> StreamingHttpResponse:
    """Handle JSON AJAX request for AI chat with streaming - modern interface."""
    if not settings.LLM_ENABLED:
        return JsonResponse({"error": "AI generation is not available"}, status=400)

    user_message = data.get("message", "").strip()
    if not user_message:
        return JsonResponse({"error": "Message cannot be empty"}, status=400)

    session_id = data.get("session_id")

    # Get or create session
    if session_id:
        try:
            session = LLMConversationSession.objects.get(
                id=session_id, survey=survey, user=request.user, is_active=True
            )
            # Refresh from database to ensure we have latest conversation history
            session.refresh_from_db()
        except LLMConversationSession.DoesNotExist:
            session = None
    else:
        session = None

    if not session:
        # Deactivate any existing active sessions
        LLMConversationSession.objects.filter(
            survey=survey, user=request.user, is_active=True
        ).update(is_active=False)

        # Create new session
        session = LLMConversationSession.objects.create(
            survey=survey, user=request.user
        )

        # Inject available datasets so the AI can reference correct keys in dropdown questions
        _inject_datasets_context(session, survey)

        # Log audit
        AuditLog.objects.create(
            actor=request.user,
            scope=AuditLog.Scope.SURVEY,
            survey=survey,
            action=AuditLog.Action.ADD,
            target_user=request.user,
            metadata={"action": "llm_session_started", "session_id": str(session.id)},
        )

    # Add user message to history
    session.add_message("user", user_message)

    def stream_response():
        """Generator function for streaming LLM response."""
        import json

        try:
            # Log conversation context for debugging
            try:
                convo = session.get_conversation_for_llm()
            except Exception:
                convo = session.conversation_history
            logger.info(
                "LLM stream start: session_id=%s messages=%d",
                session.id,
                len(convo) if convo is not None else 0,
            )

            # Send session_id first and indicate we're in planning phase
            yield f"data: {json.dumps({'session_id': str(session.id), 'phase': 'planning', 'llm_phase': 'planning'})}\n\n"

            # Get LLM response stream
            llm_client = ConversationalSurveyLLM()
            full_response = ""

            # Log the system prompt length and model
            logger.info(
                "Invoking LLM.chat_stream: endpoint=%s model=%s system_prompt_len=%d",
                llm_client.endpoint,
                settings.LLM_MODEL,
                len(llm_client.system_prompt or ""),
            )

            for chunk in llm_client.chat_stream(session.get_conversation_for_llm()):
                # Log each chunk for debugging (truncated)
                try:
                    preview = (chunk or "")[:200]
                except Exception:
                    preview = "<unprintable>"
                logger.info(
                    "LLM chunk (session=%s): %s",
                    session.id,
                    preview,
                )

                if chunk:
                    full_response += chunk
                    # Send each chunk as SSE (still planning)
                    yield f"data: {json.dumps({'chunk': chunk, 'phase': 'planning', 'llm_phase': 'planning'})}\n\n"

            if not full_response:
                # LLM returned no content; send a friendly done message instead of an error
                msg = "The AI did not return content. Please try again."
                # persist assistant message so session history shows it
                session.add_message("assistant", msg)
                final_phase = "planning"
                logger.warning(
                    "LLM returned empty response (session=%s). Persisted assistant_message.",
                    session.id,
                )
                yield f"data: {json.dumps({'done': True, 'assistant_message': msg, 'markdown': None, 'phase': final_phase, 'llm_phase': final_phase})}\n\n"
                return

            # Add complete assistant response to history
            session.add_message("assistant", full_response)

            # Try to extract markdown
            markdown = llm_client.extract_markdown(full_response)
            logger.debug(
                "LLM full_response length=%d markdown_found=%s",
                len(full_response or ""),
                bool(markdown),
            )

            if markdown:
                # Sanitize
                markdown = llm_client.sanitize_markdown(markdown)

                # Validate against parser
                try:
                    parse_bulk_markdown_with_collections(markdown)
                    # Update session with valid markdown
                    session.current_markdown = markdown
                    session.save()
                    logger.info(
                        "Valid markdown saved to session %s (len=%d)",
                        session.id,
                        len(markdown),
                    )
                except BulkParseError as e:
                    # Markdown extraction found but invalid - include in response anyway
                    logger.warning(
                        "Extracted markdown failed parser for session %s: %s",
                        session.id,
                        str(e),
                    )

            # Log audit
            AuditLog.objects.create(
                actor=request.user,
                scope=AuditLog.Scope.SURVEY,
                survey=survey,
                action=AuditLog.Action.UPDATE,
                target_user=request.user,
                metadata={
                    "action": "llm_message_sent",
                    "session_id": str(session.id),
                    "has_markdown": bool(markdown),
                },
            )

            # Send final metadata; set phase to 'implementation' when markdown is present
            final_phase = "implementation" if markdown else "planning"
            yield f"data: {json.dumps({'done': True, 'markdown': markdown, 'phase': final_phase, 'llm_phase': final_phase})}\n\n"

        except Exception as e:
            logger.exception("Error in LLM chat stream: %s", e)
            yield f"data: {json.dumps({'error': 'An error occurred processing your request'})}\n\n"

    response = StreamingHttpResponse(
        stream_response(), content_type="text/event-stream"
    )
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


def _handle_llm_get_sessions(request: HttpRequest, survey: Survey) -> JsonResponse:
    """Get list of all LLM conversation sessions for the current survey and user."""
    try:
        sessions = (
            LLMConversationSession.objects.filter(survey=survey, user=request.user)
            .order_by("-updated_at")
            .values(
                "id",
                "created_at",
                "updated_at",
                "is_active",
                "conversation_history",
                "current_markdown",
            )
        )

        session_list = []
        for session in sessions:
            # Get message count and last message preview
            history = session.get("conversation_history", [])
            message_count = len(history)
            last_message = ""
            if history:
                # Get last user message for preview
                for msg in reversed(history):
                    if msg.get("role") == "user":
                        last_message = msg.get("content", "")[:100]
                        break

            session_list.append(
                {
                    "id": str(session["id"]),
                    "created_at": session["created_at"].isoformat(),
                    "updated_at": session["updated_at"].isoformat(),
                    "is_active": session["is_active"],
                    "message_count": message_count,
                    "last_message_preview": last_message,
                    "has_markdown": bool(session.get("current_markdown")),
                }
            )

        return JsonResponse({"sessions": session_list})

    except Exception as e:
        logger.exception("Error fetching LLM sessions: %s", e)
        return JsonResponse(
            {"error": "An error occurred fetching sessions"}, status=500
        )


def _handle_llm_get_session_details(
    request: HttpRequest, survey: Survey, data: dict
) -> JsonResponse:
    """Get full details of a specific LLM conversation session."""
    try:
        session_id = data.get("session_id")
        if not session_id:
            return JsonResponse({"error": "session_id is required"}, status=400)

        try:
            session = LLMConversationSession.objects.get(
                id=session_id, survey=survey, user=request.user
            )
        except LLMConversationSession.DoesNotExist:
            return JsonResponse({"error": "Session not found"}, status=404)

        return JsonResponse(
            {
                "id": str(session.id),
                "created_at": session.created_at.isoformat(),
                "updated_at": session.updated_at.isoformat(),
                "is_active": session.is_active,
                "conversation_history": session.conversation_history,
                "current_markdown": session.current_markdown,
            }
        )

    except Exception as e:
        logger.exception("Error fetching LLM session details: %s", e)
        return JsonResponse(
            {"error": "An error occurred fetching session details"}, status=500
        )


# Keyword heuristics for suggesting Question Bank templates after a
# document conversion. Only two templates ship today (professional /
# patient details), so a small keyword map is more predictable than a
# content-overlap model. Gated on import permission at query time.
TEMPLATE_HINT_KEYWORDS = {
    "professional": [
        "job title",
        "where do you work",
        "place of work",
        "employing trust",
        "workplace",
        "employer",
        "gmc number",
        "professional details",
    ],
    "patient": [
        "date of birth",
        "nhs number",
        "address",
        "postcode",
        "post code",
        "gp practice",
        "gp surgery",
        "hospital number",
    ],
}


def _suggest_matching_templates(user, markdown: str) -> list[str]:
    """Suggest Question Bank templates whose theme matches the converted
    outline. Passive only — we point the user at the Question Bank rather
    than splicing template content into the import (which would raise
    permission and attribution issues)."""
    from .permissions import can_import_published_template

    md = markdown.lower()
    suggestions: list[str] = []
    for template in PublishedQuestionGroup.objects.filter(
        status=PublishedQuestionGroup.Status.ACTIVE
    ):
        name = template.name.lower()
        keywords = next(
            (words for theme, words in TEMPLATE_HINT_KEYWORDS.items() if theme in name),
            None,
        )
        if not keywords:
            continue
        if sum(1 for kw in keywords if kw in md) >= 2 and (
            can_import_published_template(user, template)
        ):
            suggestions.append(template.name)
    return suggestions


def _strip_unavailable_datasets(
    markdown: str, available_keys: set[str]
) -> tuple[str, list[str]]:
    """Remove ``dataset:`` lines referencing datasets the user cannot access.

    The LLM only sees an allowlist, but this is the enforcement: an emitted
    key outside it is stripped (leaving a plain dropdown question) rather
    than imported. Returns (markdown, removed_keys).
    """
    kept: list[str] = []
    removed: list[str] = []
    for line in markdown.splitlines():
        stripped = line.strip()
        if stripped.startswith("dataset:"):
            key = stripped.split(":", 1)[1].strip()
            if key not in available_keys:
                removed.append(key)
                continue
        kept.append(line)
    return "\n".join(kept), removed


def _llm_output_is_looping(text: str) -> bool:
    """Detect degenerate repetition in LLM output (reasoning loops).

    Reasoning models sometimes get stuck repeating a line until the token
    budget is exhausted. Heuristic: any substantial line (40+ chars)
    appearing 4+ times in the tail of the response is treated as a loop.
    """
    from collections import Counter

    tail = text[-2000:]
    lines = [ln.strip() for ln in tail.splitlines() if len(ln.strip()) >= 40]
    if not lines:
        return False
    return max(Counter(lines).values()) >= 4


def _handle_doc_import(request: HttpRequest, survey: Survey) -> HttpResponse:
    """Convert an uploaded document or pasted text into outline markdown.

    Part of the "Import from document" tab on the Outline page. Validation
    failures return JSON errors; a successful pre-flight returns an SSE
    stream so the user sees the model working (including any reasoning
    output) while the conversion runs. The result is returned to the
    browser for review in the Outline textarea; nothing is imported here.
    Document content is never logged or persisted — audit metadata only
    (see AGENTS.md logging rules).
    """
    if not settings.LLM_ENABLED:
        return JsonResponse(
            {"error": "AI document conversion is not available"}, status=400
        )

    if is_ratelimited(
        request,
        group="doc_import",
        key="user",
        rate="20/h",
        method="POST",
        increment=True,
    ):
        return JsonResponse(
            {"error": "Too many conversions. Please try again later."}, status=429
        )

    # Backend-specific reasoning control; empty string omits the field.
    reasoning_effort = str(
        getattr(settings, "LLM_DOC_IMPORT_REASONING_EFFORT", "none")
    ).strip()
    extra_payload = {"reasoning_effort": reasoning_effort} if reasoning_effort else None

    # Dataset allowlist for dropdown inference: the LLM may only reference
    # datasets accessible to this survey, and emitted keys are verified
    # against this set before the outline is returned.
    available_datasets = get_available_datasets(
        organization=survey.organization, team=survey.team, user=survey.owner
    )

    upload = request.FILES.get("document")
    pasted = (request.POST.get("text") or "").strip()
    warnings: list[str] = []

    if upload:
        max_bytes = int(getattr(settings, "LLM_DOC_IMPORT_MAX_BYTES", 2 * 1024 * 1024))
        if upload.size > max_bytes:
            return JsonResponse(
                {
                    "error": "File is too large. The maximum upload size is "
                    f"{max_bytes // (1024 * 1024)} MB."
                },
                status=413,
            )
        try:
            text = extract_text(upload.name, upload.read())
        except DocImportError as e:
            # Static text keyed by error code — never reflect exception
            # content into the response.
            return JsonResponse(
                {
                    "error": MESSAGE_BY_CODE.get(
                        e.code, "The document could not be processed."
                    )
                },
                status=400,
            )
        source = "upload"
        file_ext = (upload.name or "").rsplit(".", 1)[-1].lower()
        file_bytes = upload.size
    elif pasted:
        text = pasted
        source = "paste"
        file_ext = "txt"
        file_bytes = len(pasted.encode("utf-8"))
    else:
        return JsonResponse(
            {"error": "No document uploaded and no text pasted"}, status=400
        )

    text, truncated = truncate_for_llm(text)
    if truncated:
        warnings.append(
            "The document was truncated for conversion. Only the first part "
            "was processed — check the outline covers everything you need."
        )

    success = False
    markdown = None
    raw_text = None
    suggestions: list[str] = []

    import json
    import uuid

    user_content = (
        "Convert this document into CheckTick outline "
        "markdown.\n\n<document>\n"
        f"{text}\n</document>"
    )
    if available_datasets:
        dataset_lines = "\n".join(
            f"  - {key}: {name}" for key, name in sorted(available_datasets.items())
        )
        user_content += (
            "\n\nAVAILABLE DATASETS FOR THIS SURVEY (when a dropdown question's "
            "options match one of these, use (dropdown) plus a `dataset: <key>` "
            "line instead of listing manual options):\n" + dataset_lines
        )

    def stream():
        nonlocal success, markdown, raw_text, suggestions
        full_response = ""
        try:
            llm = ConversationalSurveyLLM()
            for chunk in llm.chat_stream(
                [
                    {
                        "role": "user",
                        "content": user_content,
                    }
                ],
                system_prompt=load_doc_import_prompt_from_docs(),
                max_tokens=8000,
                # With streaming this is an idle timeout between chunks, so
                # long conversions are fine; it only fires if the model
                # stalls.
                timeout=float(getattr(settings, "LLM_DOC_IMPORT_TIMEOUT", 120)),
                # Reasoning models (qwen3.5) otherwise spend 30-90s and most
                # of the token budget thinking — and can loop. Honoured by
                # the hosted Ollama backend; harmless if ignored.
                extra_payload=extra_payload,
            ):
                if chunk:
                    full_response += chunk
                    # Progress tick only — the model's output text is never
                    # reflected into the response (it reaches the browser via
                    # the cache-backed page reload on completion).
                    yield f"data: {json.dumps({'phase': 'working'})}\n\n"
                    if _llm_output_is_looping(full_response):
                        logger.warning(
                            "LLM output repetition detected; aborting stream "
                            "(survey=%s)",
                            survey.slug,
                        )
                        warnings.append(
                            "The AI got stuck repeating itself and was stopped "
                            "early. Please try again."
                        )
                        break

            if full_response:
                extracted = llm.extract_markdown(full_response)
                if extracted:
                    markdown = llm.sanitize_markdown(extracted)
                    # Enforce the dataset allowlist before validation so the
                    # returned outline is exactly what was checked.
                    if available_datasets:
                        markdown, removed_keys = _strip_unavailable_datasets(
                            markdown, set(available_datasets)
                        )
                        if removed_keys:
                            logger.warning(
                                "Doc import removed unavailable dataset keys %s "
                                "(survey=%s)",
                                sorted(set(removed_keys)),
                                survey.slug,
                            )
                            warnings.append(
                                "Some dataset references in the converted "
                                "outline were removed because they are not "
                                "available to you; those dropdown questions "
                                "were kept without preset options."
                            )
                    try:
                        parse_bulk_markdown_with_collections(markdown)
                        success = True
                        suggestions = _suggest_matching_templates(
                            request.user, markdown
                        )
                    except BulkParseError as e:
                        logger.warning(
                            "Doc import outline failed parser (survey=%s): %s",
                            survey.slug,
                            e,
                        )
                        markdown = None
                        raw_text = text
                        warnings.append(
                            "The AI's outline could not be parsed as valid "
                            "survey structure. Edit the extracted text below "
                            "into the outline format, or try again."
                        )
                else:
                    raw_text = text
                    warnings.append(
                        "The AI did not return an outline. The extracted "
                        "document text is provided below — you can edit it "
                        "into the outline format yourself."
                    )
            else:
                raw_text = text
                warnings.append(
                    "The AI service did not respond. The extracted document "
                    "text is provided below — you can edit it into the "
                    "outline format yourself."
                )
        except Exception:
            logger.exception(
                "Document import conversion failed (survey=%s)", survey.slug
            )
            raw_text = text
            warnings.append(
                "Document conversion failed. The extracted document text is "
                "provided below — you can edit it into the outline format "
                "yourself."
            )

        AuditLog.objects.create(
            actor=request.user,
            scope=AuditLog.Scope.SURVEY,
            survey=survey,
            action=AuditLog.Action.UPDATE,
            target_user=request.user,
            metadata={
                "action": "doc_import_converted",
                "source": source,
                "file_ext": file_ext,
                "file_bytes": file_bytes,
                "text_chars": len(text),
                "truncated": truncated,
                "success": success,
            },
        )

        # Hand the result to the browser without reflecting user- or
        # LLM-derived content through the response body: the payload is
        # cached server-side (bound to the user) and displayed after a page
        # reload through the autoescaped template and messages framework.
        from django.core.cache import cache

        result_id = uuid.uuid4().hex
        cache.set(
            f"doc_import_result:{request.user.id}:{result_id}",
            {
                "display_markdown": markdown if markdown else (raw_text or ""),
                "warnings": warnings,
                "suggestions": suggestions,
            },
            timeout=600,
        )
        yield f"data: {json.dumps({'done': True, 'success': success, 'next_url': f'?tab=manual&doc_import={result_id}'})}\n\n"

    return StreamingHttpResponse(stream(), content_type="text/event-stream")


def bulk_upload(request: HttpRequest, slug: str) -> HttpResponse:
    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    # Check if LLM is enabled for context
    llm_enabled = settings.LLM_ENABLED

    # Multipart document conversion ("Import from document" tab). Checked
    # before the JSON-AJAX branch because file uploads are multipart.
    if request.method == "POST" and (
        request.FILES.get("document") or request.POST.get("action") == "import_document"
    ):
        return _handle_doc_import(request, survey)

    # Handle JSON AJAX requests for LLM functionality
    if request.content_type == "application/json":
        try:
            import json

            data = json.loads(request.body)
            action = data.get("action")

            if action == "ai_chat":
                return _handle_llm_ai_chat(request, survey, data)
            elif action == "get_sessions":
                return _handle_llm_get_sessions(request, survey)
            elif action == "get_session_details":
                return _handle_llm_get_session_details(request, survey, data)
        except json.JSONDecodeError:
            return JsonResponse({"error": "Invalid JSON"}, status=400)

    # Handle legacy AJAX requests for LLM functionality
    if (
        request.method == "POST"
        and request.headers.get("X-Requested-With") == "XMLHttpRequest"
    ):
        action = request.POST.get("action")

        if action == "new_session":
            return _handle_llm_new_session(request, survey)
        elif action == "send_message":
            return _handle_llm_send_message(request, survey)

    # Original bulk upload logic continues
    # Get tab parameter from URL to pre-select a tab
    initial_tab = request.GET.get("tab", "manual")  # default to manual
    if initial_tab not in ["manual", "ai", "doc", "history"]:
        initial_tab = "manual"

    # Check if survey has existing questions and export to markdown
    has_questions = survey.question_groups.filter(
        surveyquestion__survey=survey
    ).exists()

    existing_markdown = ""
    if has_questions:
        existing_markdown = _export_survey_to_markdown(survey)

    context = {
        "survey": survey,
        "example": _bulk_upload_example_md(),
        "llm_enabled": llm_enabled,
        "initial_tab": initial_tab,
        "markdown": existing_markdown,  # Pre-populate with existing questions
    }

    # Hand back a completed document conversion, if any. Results live in
    # the cache bound to the user for one read and are displayed through
    # the autoescaped template and messages framework (never reflected
    # through a raw response body).
    doc_import_id = request.GET.get("doc_import")
    if doc_import_id:
        from django.core.cache import cache

        cache_key = f"doc_import_result:{request.user.id}:{doc_import_id}"
        payload = cache.get(cache_key)
        if payload:
            cache.delete(cache_key)
            if payload.get("display_markdown"):
                context["markdown"] = payload["display_markdown"]
            for warning in payload.get("warnings", []):
                messages.warning(request, warning)
            for template_name in payload.get("suggestions", []):
                messages.info(
                    request,
                    "This document looks similar to the "
                    f"{template_name} template — you can import it from "
                    "the Question Bank instead (see the Question Builder).",
                )

    # Get or create LLM session if LLM is enabled
    if llm_enabled:
        llm_session = LLMConversationSession.objects.filter(
            survey=survey, user=request.user, is_active=True
        ).first()
        if llm_session:
            context["llm_session"] = llm_session
            context["conversation_history"] = llm_session.conversation_history
            context["current_markdown"] = llm_session.current_markdown

    if request.method == "POST":
        md = request.POST.get("markdown", "")
        try:
            parsed = parse_bulk_markdown_with_collections(md)
        except BulkParseError as e:
            context["error"] = str(e)
            context["markdown"] = md
            return render(request, "surveys/bulk_upload.html", context)
        repeats = parsed.get("repeats") or []
        created_collections = 0
        created_items = 0

        removal_stats: dict[str, int] = {}

        try:
            with transaction.atomic():
                removal_stats = _clear_existing_bulk_import_content(survey)

                next_order = 0
                created_groups_in_order: list[QuestionGroup] = []
                group_ref_map: dict[str, QuestionGroup] = {}
                question_ref_map: dict[str, SurveyQuestion] = {}
                pending_branch_payloads: list[dict[str, Any]] = []

                for g in parsed["groups"]:
                    grp = QuestionGroup.objects.create(
                        name=g["name"],
                        description=g.get("description", ""),
                        owner=request.user,
                    )
                    survey.question_groups.add(grp)
                    created_groups_in_order.append(grp)
                    if g.get("ref"):
                        group_ref_map[g["ref"]] = grp
                    for q in g["questions"]:
                        if q["final_type"] == "template_patient":
                            # Mirror the builder UI's FREE-tier restriction on
                            # collecting patient data.
                            from checktick_app.core.tier_limits import (
                                check_patient_data_permission,
                            )

                            can_collect, reason = check_patient_data_permission(
                                request.user
                            )
                            if not can_collect:
                                raise BulkParseError(reason)

                        # Look up dataset if specified in markdown (with access control)
                        dataset = None
                        dataset_key = q.get("dataset_key")
                        if dataset_key:
                            from .models import DataSet
                            from .permissions import (
                                survey_dataset_scope_q as _scope_q,
                            )

                            dataset = DataSet.objects.filter(
                                _scope_q(survey, user=request.user),
                                key=dataset_key,
                                is_active=True,
                            ).first()

                        question = SurveyQuestion.objects.create(
                            survey=survey,
                            group=grp,
                            text=q["title"],
                            type=q["final_type"],
                            options=q["final_options"],
                            required=q.get("required", False),
                            hidden_by_default=q.get("hidden_by_default", False),
                            order=next_order,
                            dataset=dataset,
                        )
                        next_order += 1
                        # Grid: create the rows from the ### headings (see
                        # docs/import.md). Rows copy the shared scale into
                        # their own options so flat consumers need no changes.
                        if q["final_type"] == "grid":
                            grid_scale = (
                                (q.get("final_options") or {}).get("scale")
                            ) or {}
                            for row in q.get("grid_rows", []):
                                SurveyQuestion.objects.create(
                                    survey=survey,
                                    group=grp,
                                    parent=question,
                                    text=row["title"],
                                    type="likert",
                                    options=[deepcopy(grid_scale)],
                                    required=bool(row.get("required", False)),
                                    hidden_by_default=q.get("hidden_by_default", False),
                                    order=next_order,
                                )
                                next_order += 1
                        # Content block with consent config (issue #358): create
                        # the linked yesno question that stores the consent
                        # answer, mirroring the builder's configure panel
                        # (_parse_content_block_form) — same text convention,
                        # same ``_content_block_parent`` marker, ordered after
                        # the content block. The parsed consent dict carries
                        # ``question_id: None``; patch it with the real id so
                        # the block's options reference the linked question.
                        if q["final_type"] == "content_block":
                            consent = (q.get("final_options") or {}).get("consent")
                            if isinstance(consent, dict) and consent.get("statement"):
                                consent_required = bool(consent.get("required", False))
                                linked_q = SurveyQuestion.objects.create(
                                    survey=survey,
                                    group=grp,
                                    text=(
                                        f"Consent (content block: {question.text[:50]})"
                                    ),
                                    type=SurveyQuestion.Types.YESNO,
                                    options=[
                                        {"label": "I agree", "value": "yes"},
                                        {"label": "I do not agree", "value": "no"},
                                        {"_content_block_parent": question.id},
                                    ],
                                    required=consent_required,
                                    order=next_order,
                                )
                                next_order += 1
                                question.options = {
                                    **q["final_options"],
                                    "consent": {
                                        "question_id": linked_q.id,
                                        "statement": consent.get("statement", ""),
                                        "required": consent_required,
                                    },
                                }
                                question.save(update_fields=["options"])
                        if q.get("ref"):
                            question_ref_map[q["ref"]] = question
                        if q.get("branches"):
                            pending_branch_payloads.append(
                                {
                                    "question": question,
                                    "branches": q["branches"],
                                }
                            )

                for payload in pending_branch_payloads:
                    question = payload["question"]
                    branches = payload.get("branches") or []
                    for branch in branches:
                        action = branch.get(
                            "action", SurveyQuestionCondition.Action.JUMP_TO
                        )
                        target_question = None
                        target_ref = branch.get("target_ref")
                        target_type = branch.get("target_type")

                        # END_SURVEY has no target.
                        if action == SurveyQuestionCondition.Action.END_SURVEY:
                            SurveyQuestionCondition.objects.create(
                                question=question,
                                operator=branch.get("operator"),
                                value=branch.get("value", ""),
                                target_question=None,
                                action=action,
                                order=branch.get("order", 0),
                                description=branch.get("description", ""),
                            )
                            continue

                        if target_type == "question":
                            target_question = question_ref_map.get(target_ref)
                        elif target_type == "group":
                            # Section target: resolve to the first question in the
                            # group (by order, then id). Full target_group wiring
                            # arrives in item 5; for now resolve at import time.
                            target_group = group_ref_map.get(target_ref)
                            if target_group is not None:
                                target_question = (
                                    SurveyQuestion.objects.filter(
                                        survey=survey, group=target_group
                                    )
                                    .order_by("order", "id")
                                    .first()
                                )

                        if not target_question:
                            raise BulkParseError(
                                f"Unable to resolve branch target '{target_ref}' for question '{question.text}'"
                            )

                        SurveyQuestionCondition.objects.create(
                            question=question,
                            operator=branch.get("operator"),
                            value=branch.get("value", ""),
                            target_question=target_question,
                            action=action,
                            order=branch.get("order", 0),
                            description=branch.get("description", ""),
                        )

                def _unique_key(base: str) -> str:
                    k = slugify(base)
                    if not k:
                        k = "collection"
                    candidate = k
                    i = 2
                    while CollectionDefinition.objects.filter(
                        survey=survey, key=candidate
                    ).exists():
                        candidate = f"{k}-{i}"
                        i += 1
                    return candidate

                defs_by_group_index: dict[int, CollectionDefinition] = {}
                for rep in repeats:
                    gi = int(rep.get("group_index"))
                    max_count = rep.get("max_count")
                    name = (
                        created_groups_in_order[gi].name
                        if gi < len(created_groups_in_order)
                        else parsed["groups"][gi]["name"]
                    )
                    key = _unique_key(name)
                    cardinality = (
                        CollectionDefinition.Cardinality.ONE
                        if (isinstance(max_count, int) and max_count == 1)
                        else CollectionDefinition.Cardinality.MANY
                    )
                    cd = CollectionDefinition.objects.create(
                        survey=survey,
                        key=key,
                        name=name,
                        cardinality=cardinality,
                        max_count=max_count,
                    )
                    defs_by_group_index[gi] = cd
                    created_collections += 1

                for rep in repeats:
                    gi = int(rep.get("group_index"))
                    parent_index = rep.get("parent_index")
                    if parent_index is not None:
                        child_cd = defs_by_group_index.get(gi)
                        parent_cd = defs_by_group_index.get(int(parent_index))
                        if (
                            child_cd
                            and parent_cd
                            and child_cd.parent_id != parent_cd.id
                        ):
                            child_cd.parent = parent_cd
                            child_cd.full_clean()
                            child_cd.save(update_fields=["parent"])

                for gi, cd in defs_by_group_index.items():
                    order = 0
                    if gi < len(created_groups_in_order):
                        grp = created_groups_in_order[gi]
                        CollectionItem.objects.create(
                            collection=cd,
                            item_type=CollectionItem.ItemType.GROUP,
                            group=grp,
                            order=order,
                        )
                        created_items += 1
                        order += 1
                    for rep in repeats:
                        if rep.get("parent_index") == gi:
                            child_cd = defs_by_group_index.get(int(rep["group_index"]))
                            if child_cd:
                                if child_cd.parent_id != cd.id:
                                    child_cd.parent = cd
                                    child_cd.full_clean()
                                    child_cd.save(update_fields=["parent"])
                                CollectionItem.objects.create(
                                    collection=cd,
                                    item_type=CollectionItem.ItemType.COLLECTION,
                                    child_collection=child_cd,
                                    order=order,
                                )
                                created_items += 1
                                order += 1

        except BulkParseError as e:
            context["error"] = str(e)
            context["markdown"] = md
            return render(request, "surveys/bulk_upload.html", context)
        except ValidationError as e:
            messages_list = getattr(e, "messages", None)
            context["error"] = ", ".join(messages_list) if messages_list else str(e)
            context["markdown"] = md
            return render(request, "surveys/bulk_upload.html", context)

        summary_parts = [
            f"Bulk upload successful: added {len(parsed['groups'])} group(s) and questions."
        ]
        if repeats:
            summary_parts.append(
                f" Also created {created_collections} collection(s) and {created_items} item(s)."
            )
        if (
            removal_stats.get("detached_groups")
            or removal_stats.get("questions")
            or removal_stats.get("collections")
        ):
            summary_parts.append(" Previous survey content was replaced.")

        # Tier gate for layout-specific outline blocks: free tier can only
        # use linear. Import once here so all layout blocks below can use it.
        # The survey context lets Project passes apply layouts to their
        # premium survey (auto-designated on first use).
        from checktick_app.core.tier_limits import check_layout_permission

        # Apply SECTION_MENU config from the outline (step 7).
        section_menu_cfg = parsed.get("section_menu")
        if section_menu_cfg:
            # Tier gate: free tier cannot use non-linear layouts.
            can_use, reason = check_layout_permission(
                request.user, Survey.Layout.SECTION_MENU, survey=survey
            )
            if not can_use:
                messages.error(request, reason)
            else:
                survey.layout = Survey.Layout.SECTION_MENU
                survey.save(update_fields=["layout"])
                menu, _created = SectionMenu.objects.get_or_create(survey=survey)
                menu.prompt_text = section_menu_cfg.get(
                    "prompt_text", "Which sections would you like to complete?"
                )
                menu.min_selected = section_menu_cfg.get("min_selected", 1)
                menu.max_selected = section_menu_cfg.get("max_selected")
                menu.order_mode = section_menu_cfg.get("order_mode", "authored")
                menu.show_select_all = section_menu_cfg.get("show_select_all", False)
                menu.show_estimated_time = section_menu_cfg.get(
                    "show_estimated_time", False
                )
                menu.save()
                # Sync items and apply per-group flags from the parsed outline.
                _sync_section_menu_items(menu, survey)
                for g in parsed["groups"]:
                    grp = group_ref_map.get(g.get("ref"))  # may be None if no ref
                    if grp is None:
                        # Fall back to name match
                        grp = next(
                            (
                                gg
                                for gg in created_groups_in_order
                                if gg.name == g["name"]
                            ),
                            None,
                        )
                    if grp is None:
                        continue
                    item = menu.items.filter(group=grp).first()
                    if item:
                        item.is_pickable = g.get("section_menu_pickable", True)
                        item.estimated_minutes = g.get("section_menu_estimated_minutes")
                        item.save(update_fields=["is_pickable", "estimated_minutes"])
                summary_parts.append(" Section menu layout applied.")

        # Apply RANDOMISED config from the outline (step 6).
        randomised_cfg = parsed.get("randomised")
        if randomised_cfg:
            can_use, reason = check_layout_permission(
                request.user, Survey.Layout.RCT, survey=survey
            )
            if not can_use:
                messages.error(request, reason)
            else:
                survey.layout = Survey.Layout.RCT
                survey.save(update_fields=["layout"])
                menu, _created = RandomisedMenu.objects.get_or_create(survey=survey)
                menu.allocation_strategy = randomised_cfg.get(
                    "allocation_strategy", RandomisedMenu.AllocationStrategy.BALANCED
                )
                if randomised_cfg.get("seed") is not None:
                    menu.seed = randomised_cfg["seed"]
                else:
                    menu.seed = None
                menu.save()
                # Create arms by name (ordered by first appearance in the outline).
                arm_order = randomised_cfg.get("arm_order", [])
                arms_by_name: dict[str, RandomisedArm] = {}
                for idx, arm_name in enumerate(arm_order, start=1):
                    arm, _ = RandomisedArm.objects.get_or_create(
                        menu=menu,
                        name=arm_name,
                        defaults={"order": idx, "allocation_ratio": 1},
                    )
                    if arm.order != idx:
                        arm.order = idx
                        arm.save(update_fields=["order"])
                    arms_by_name[arm_name] = arm
                # Drop arms that are no longer in the outline.
                menu.arms.exclude(name__in=arm_order).delete()
                # Assign groups to arms by name.
                for g in parsed["groups"]:
                    grp = group_ref_map.get(g.get("ref"))
                    if grp is None:
                        grp = next(
                            (
                                gg
                                for gg in created_groups_in_order
                                if gg.name == g["name"]
                            ),
                            None,
                        )
                    if grp is None:
                        continue
                    arm_names_for_group = g.get("randomised_arms", [])
                    if arm_names_for_group:
                        # Specific arms
                        for an in arm_names_for_group:
                            arm = arms_by_name.get(an)
                            if arm is not None:
                                arm.groups.add(grp)
                    else:
                        # No ~ arm: suffix → reachable by all arms
                        for arm in arms_by_name.values():
                            arm.groups.add(grp)
                summary_parts.append(" Randomised (RCT) layout applied.")

        # Apply STAGED config from the outline (step 7).
        staged_cfg = parsed.get("staged")
        if staged_cfg:
            can_use, reason = check_layout_permission(
                request.user, Survey.Layout.STAGED, survey=survey
            )
            if not can_use:
                messages.error(request, reason)
            else:
                survey.layout = Survey.Layout.STAGED
                survey.save(update_fields=["layout"])
                menu, _created = StagedMenu.objects.get_or_create(survey=survey)
                anchor = staged_cfg.get("anchor", StagedMenu.Anchor.ENROLMENT)
                if anchor in {choice[0] for choice in StagedMenu.Anchor.choices}:
                    menu.anchor = anchor
                menu.save()
                # Create phases by name (ordered by first appearance in the
                # outline). Phase windows come from the ``phase <name>:`` config
                # lines; phases referenced only via ``~ phase:`` suffixes (no
                # config line) default to start=0, end=None.
                phase_order = staged_cfg.get("phase_order", [])
                phase_windows = staged_cfg.get("phase_windows", {})
                phases_by_name: dict[str, StagedPhase] = {}
                for idx, phase_name in enumerate(phase_order, start=1):
                    window = phase_windows.get(phase_name, {})
                    phase, _ = StagedPhase.objects.get_or_create(
                        menu=menu,
                        name=phase_name,
                        defaults={
                            "order": idx,
                            "start_offset_days": window.get("start_offset_days", 0),
                            "end_offset_days": window.get("end_offset_days"),
                        },
                    )
                    if phase.order != idx:
                        phase.order = idx
                        phase.save(update_fields=["order"])
                    # Apply window from config if present.
                    if window:
                        phase.start_offset_days = window.get("start_offset_days", 0)
                        phase.end_offset_days = window.get("end_offset_days")
                        phase.save(
                            update_fields=["start_offset_days", "end_offset_days"]
                        )
                    phases_by_name[phase_name] = phase
                # Drop phases that are no longer in the outline.
                menu.phases.exclude(name__in=phase_order).delete()
                # Assign groups to phases by name.
                for g in parsed["groups"]:
                    grp = group_ref_map.get(g.get("ref"))
                    if grp is None:
                        grp = next(
                            (
                                gg
                                for gg in created_groups_in_order
                                if gg.name == g["name"]
                            ),
                            None,
                        )
                    if grp is None:
                        continue
                    phase_names_for_group = g.get("staged_phases", [])
                    for pn in phase_names_for_group:
                        phase = phases_by_name.get(pn)
                        if phase is not None:
                            phase.groups.add(grp)
                    # No ~ phase: suffix → not in any phase (unreachable; warned).
                summary_parts.append(" Staged (longitudinal) layout applied.")

        # Apply MATRIX config from the outline (see docs/survey-layouts-
        # technical.md §Matrix (free navigation) layout §Outline grammar).
        # No ``~`` suffixes — every section is in the matrix by default.
        matrix_cfg = parsed.get("matrix")
        if matrix_cfg:
            can_use, reason = check_layout_permission(
                request.user, Survey.Layout.MATRIX, survey=survey
            )
            if not can_use:
                messages.error(request, reason)
            else:
                survey.layout = Survey.Layout.MATRIX
                survey.save(update_fields=["layout"])
                menu, _created = MatrixMenu.objects.get_or_create(survey=survey)
                menu.prompt_text = matrix_cfg.get(
                    "prompt_text",
                    "Click a section to begin. You can complete them in any order.",
                )[:255]
                order_mode = matrix_cfg.get("order_mode", MatrixMenu.OrderMode.AUTHORED)
                if order_mode in {choice[0] for choice in MatrixMenu.OrderMode.choices}:
                    menu.order_mode = order_mode
                menu.allow_revisit = bool(matrix_cfg.get("allow_revisit", True))
                menu.save()
                summary_parts.append(" Matrix (free navigation) layout applied.")

        # Apply DELPHI config from the outline (see docs/survey-layouts-
        # technical.md §Delphi (consensus rounds) §Outline grammar).
        delphi_cfg = parsed.get("delphi")
        if delphi_cfg:
            can_use, reason = check_layout_permission(
                request.user, Survey.Layout.DELPHI, survey=survey
            )
            if not can_use:
                messages.error(request, reason)
            else:
                survey.layout = Survey.Layout.DELPHI
                survey.save(update_fields=["layout"])
                menu, _created = DelphiMenu.objects.get_or_create(survey=survey)
                anchor = delphi_cfg.get("anchor", DelphiMenu.Anchor.ENROLMENT)
                if anchor in {choice[0] for choice in DelphiMenu.Anchor.choices}:
                    menu.anchor = anchor
                menu.min_rounds = int(delphi_cfg.get("min_rounds", 2))
                menu.max_rounds = int(delphi_cfg.get("max_rounds", 3))
                menu.show_progress = bool(delphi_cfg.get("show_progress", True))
                menu.allow_revision = bool(delphi_cfg.get("allow_revision", True))
                menu.save()
                # Create rounds by name (ordered by first appearance in the
                # outline). Round windows come from the ``round <name>:`` config
                # lines; rounds referenced only via ``~ round:`` suffixes (no
                # config line) default to start=0, end=None.
                round_order = delphi_cfg.get("round_order", [])
                round_windows = delphi_cfg.get("round_windows", {})
                rounds_by_name: dict[str, DelphiRound] = {}
                for idx, round_name in enumerate(round_order, start=0):
                    window = round_windows.get(round_name, {})
                    rnd, _ = DelphiRound.objects.get_or_create(
                        menu=menu,
                        order=idx,
                        defaults={
                            "name": round_name,
                            "start_offset_days": window.get("start_offset_days", 0),
                            "end_offset_days": window.get("end_offset_days"),
                        },
                    )
                    if rnd.name != round_name:
                        rnd.name = round_name
                        rnd.save(update_fields=["name"])
                    # Apply window from config if present.
                    if window:
                        rnd.start_offset_days = window.get("start_offset_days", 0)
                        rnd.end_offset_days = window.get("end_offset_days")
                        rnd.save(update_fields=["start_offset_days", "end_offset_days"])
                    rounds_by_name[round_name] = rnd
                # Drop rounds that are no longer in the outline.
                menu.rounds.exclude(order__in=range(len(round_order))).delete()
                # Assign groups to rounds by name.
                for g in parsed["groups"]:
                    grp = group_ref_map.get(g.get("ref"))
                    if grp is None:
                        grp = next(
                            (
                                gg
                                for gg in created_groups_in_order
                                if gg.name == g["name"]
                            ),
                            None,
                        )
                    if grp is None:
                        continue
                    round_names_for_group = g.get("delphi_rounds", [])
                    for rn in round_names_for_group:
                        rnd = rounds_by_name.get(rn)
                        if rnd is not None:
                            rnd.groups.add(grp)
                    # No ~ round: suffix → not in any round (unreachable; warned).
                summary_parts.append(" Delphi (consensus rounds) layout applied.")

        # Apply DIARY config from the outline (see docs/diary-ema-
        # implementation-plan.md §6 Outline grammar).
        diary_cfg = parsed.get("diary")
        if diary_cfg:
            can_use, reason = check_layout_permission(
                request.user, Survey.Layout.DIARY, survey=survey
            )
            if not can_use:
                messages.error(request, reason)
            else:
                survey.layout = Survey.Layout.DIARY
                survey.save(update_fields=["layout"])
                menu, _created = DiaryMenu.objects.get_or_create(survey=survey)
                schedule_type = diary_cfg.get(
                    "schedule_type", DiaryMenu.ScheduleType.FIXED_INTERVAL
                )
                if schedule_type in {c[0] for c in DiaryMenu.ScheduleType.choices}:
                    menu.schedule_type = schedule_type
                anchor = diary_cfg.get("anchor", DiaryMenu.Anchor.ENROLMENT)
                if anchor in {c[0] for c in DiaryMenu.Anchor.choices}:
                    menu.anchor = anchor
                menu.interval_hours = diary_cfg.get("interval_hours")
                menu.burst_on_days = diary_cfg.get("burst_on_days")
                menu.burst_off_days = diary_cfg.get("burst_off_days")
                menu.compliance_threshold_pct = int(
                    diary_cfg.get("compliance_threshold_pct", 80)
                )
                menu.grace_minutes = int(diary_cfg.get("grace_minutes", 30))
                menu.show_progress = bool(diary_cfg.get("show_progress", True))
                menu.save()
                summary_parts.append(" Diary (EMA) layout applied.")

        # Apply CATEGORIES config from the outline (see docs/
        # respondent-categories-implementation-plan.md §Outline grammar).
        # A cross-cutting feature, not a layout — available for any
        # layout. Creates RespondentCategory dimensions and applies
        # required_categories to groups from ``~ cat:`` suffixes.
        categories_cfg = parsed.get("categories")
        categories_group_rules = parsed.get("categories_group_rules", {})
        if categories_cfg and categories_cfg.get("dimensions"):
            # Clear existing categories for this survey (the bulk upload
            # replaces all content, matching the layout-block contract).
            survey.respondent_categories.all().delete()
            dims_by_name: dict[str, RespondentCategory] = {}
            for i, dim in enumerate(categories_cfg["dimensions"]):
                cat = RespondentCategory.objects.create(
                    survey=survey,
                    name=dim["name"],
                    label=dim.get("label", ""),
                    allowed_values=dim.get("allowed_values", []),
                    free_text=bool(dim.get("free_text", False)),
                    resolution_source=dim.get(
                        "resolution_source",
                        RespondentCategory.ResolutionSource.TOKEN,
                    ),
                    profile_field=dim.get("profile_field", ""),
                    order=i + 1,
                )
                # source_question: resolve by ref ID if provided.
                sq_ref = dim.get("source_question")
                if sq_ref:
                    sq = group_ref_map.get(sq_ref) or question_ref_map.get(sq_ref)
                    if sq is not None and isinstance(sq, SurveyQuestion):
                        cat.source_question = sq
                        cat.save(update_fields=["source_question"])
                dims_by_name[cat.name] = cat
            # Apply required_categories to groups from ``~ cat:`` suffixes.
            for g in created_groups_in_order:
                rules_list = categories_group_rules.get(g.name, [])
                if rules_list:
                    rules: dict[str, list[str]] = {}
                    for dim_name, val in rules_list:
                        rules.setdefault(dim_name, []).append(val)
                    g.required_categories = rules
                    g.save(update_fields=["required_categories"])
            summary_parts.append(" Respondent categories applied.")

        messages.success(request, "".join(summary_parts))
        return redirect("surveys:dashboard", slug=survey.slug)
    return render(request, "surveys/bulk_upload.html", context)


def _option_followup_label(option: Any) -> str | None:
    """Return the follow-up label for a question option, if configured.

    Options store follow-ups as ``followup_text: {enabled, label, type}``
    (the shape written by both the builder form and the outline importer;
    ``type`` is "text" by default or "yesno" for a typed Yes/No
    follow-up). Legacy rows used ``has_followup_text`` /
    ``followup_text_label`` — both shapes are read so existing surveys
    export their follow-ups to the outline.
    """
    if not isinstance(option, dict):
        return None
    fu = option.get("followup_text")
    if isinstance(fu, dict) and fu.get("enabled") and fu.get("label"):
        label = str(fu["label"])
        # Typed/required follow-ups round-trip through the outline: the
        # markers are appended so import restores the configuration.
        markers = []
        if fu.get("type") == "yesno":
            markers.append("yesno")
        if fu.get("required"):
            markers.append("required")
        if markers:
            label = f"{label} ({', '.join(markers)})"
        return label
    if option.get("has_followup_text"):
        return str(option.get("followup_text_label") or "Please specify")
    return None


def _question_followup_kv_line(question: Any) -> str | None:
    """Return the ``followup: <label>`` outline line for a question-level follow-up.

    The marker lives inside ``question.options`` as
    ``{type: question_followup, enabled, label}`` (see
    ``survey_extras.QUESTION_FOLLOWUP_TYPE``); it is emitted as a kv line so
    export → import round-trips keep the single follow-up box.
    """
    if not isinstance(question.options, list):
        return None
    for option in question.options:
        if (
            isinstance(option, dict)
            and option.get("type") == "question_followup"
            and option.get("enabled")
        ):
            return str(option.get("label") or "Please specify")
    return None


def _export_survey_to_markdown(survey: Survey) -> str:
    """Export existing survey questions to markdown format."""
    from collections import defaultdict

    # Get all collections for this survey
    collections = (
        CollectionDefinition.objects.filter(survey=survey)
        .select_related("parent")
        .prefetch_related("items")
    )

    # Build collection hierarchy
    parent_collections = {}
    child_collections = defaultdict(list)

    for coll in collections:
        if coll.parent is None:
            parent_collections[coll.id] = coll
        else:
            child_collections[coll.parent_id].append(coll)

    # Get all question groups for this survey
    groups = list(
        survey.question_groups.all()
        .prefetch_related(
            models.Prefetch(
                "surveyquestion_set",
                queryset=SurveyQuestion.objects.filter(survey=survey).order_by("order"),
            )
        )
        .order_by("id")
    )

    # Build markdown
    lines = []

    # Dropdown dataset links round-trip as a ``dataset: <key>`` kv line
    # (see docs/import.md). One query for the whole survey — ``dataset_id``
    # is on the question row so the prefetch above already loaded it.
    dataset_keys_by_id: dict[int, str] = {}
    _dataset_ids = {
        q.dataset_id for g in groups for q in g.surveyquestion_set.all() if q.dataset_id
    }
    if _dataset_ids:
        from .models import DataSet

        dataset_keys_by_id = {
            d.id: d.key for d in DataSet.objects.filter(id__in=_dataset_ids)
        }

    # SECTION_MENU block (see docs/survey-layouts.md §Outline syntax).
    # Emitted at the top when the survey uses the section_menu layout.
    # Only config lines are emitted here; the ``~ pickable`` suffix is
    # placed on the actual content group headings below.
    section_menu_items_by_group: dict = {}
    if survey.layout == Survey.Layout.SECTION_MENU:
        menu = getattr(survey, "section_menu", None)
        if menu is not None:
            lines.append("SECTION_MENU")
            lines.append(f'  prompt: "{menu.prompt_text}"')
            lines.append(f"  min: {menu.min_selected}")
            if menu.max_selected is not None:
                lines.append(f"  max: {menu.max_selected}")
            lines.append(f"  order: {menu.order_mode}")
            if menu.show_select_all:
                lines.append("  select_all: true")
            if menu.show_estimated_time:
                lines.append("  estimated_time: true")
            lines.append("")
            # Build a lookup for per-group item flags
            section_menu_items_by_group = {
                item.group_id: item for item in menu.items.all()
            }

    # RANDOMISED block (see docs/survey-layouts-technical.md §Randomised
    # (RCT) layout §Outline grammar). Emitted at the top when the survey
    # uses the rct layout. The ``~ arm:<name>`` suffix is placed on the
    # actual content group headings below.
    randomised_arms_by_group: dict[int, list[str]] = {}
    if survey.layout == Survey.Layout.RCT:
        rmenu = getattr(survey, "randomised_menu", None)
        if rmenu is not None:
            lines.append("RANDOMISED")
            lines.append(f"  strategy: {rmenu.allocation_strategy}")
            if rmenu.seed is not None:
                lines.append(f"  seed: {rmenu.seed}")
            lines.append("")
            # Build a lookup: group_id → list of arm names.
            for arm in rmenu.arms.order_by("order", "id").prefetch_related("groups"):
                for grp in arm.groups.all():
                    randomised_arms_by_group.setdefault(grp.id, []).append(arm.name)

    # STAGED block (see docs/survey-layouts-technical.md §Staged (longitudinal)
    # layout §Outline grammar). Emitted at the top when the survey uses the
    # staged layout. The ``~ phase:<name>`` suffix is placed on the actual
    # content group headings below.
    staged_phases_by_group: dict[int, list[str]] = {}
    if survey.layout == Survey.Layout.STAGED:
        smenu = getattr(survey, "staged_menu", None)
        if smenu is not None:
            lines.append("STAGED")
            lines.append(f"  anchor: {smenu.anchor}")
            # Emit phase window config lines (``phase <name>: <start> [.. <end>]``).
            for phase in smenu.phases.order_by("order", "id"):
                if phase.end_offset_days is not None:
                    lines.append(
                        f"  phase {phase.name}: {phase.start_offset_days} .. {phase.end_offset_days}"
                    )
                else:
                    lines.append(f"  phase {phase.name}: {phase.start_offset_days}")
            lines.append("")
            # Build a lookup: group_id → list of phase names.
            for phase in smenu.phases.order_by("order", "id").prefetch_related(
                "groups"
            ):
                for grp in phase.groups.all():
                    staged_phases_by_group.setdefault(grp.id, []).append(phase.name)

    # MATRIX block (see docs/survey-layouts-technical.md §Matrix (free
    # navigation) layout §Outline grammar). No ``~`` suffixes — every
    # section is in the matrix by default. The block only carries config
    # lines (prompt, order_mode, allow_revisit).
    if survey.layout == Survey.Layout.MATRIX:
        mmenu = getattr(survey, "matrix_menu", None)
        if mmenu is None:
            mmenu = MatrixMenu.objects.create(survey=survey)
        lines.append("MATRIX")
        lines.append(f'  prompt: "{mmenu.prompt_text}"')
        lines.append(f"  order: {mmenu.order_mode}")
        lines.append(f"  allow_revisit: {'true' if mmenu.allow_revisit else 'false'}")
        lines.append("")

    # DELPHI block (see docs/survey-layouts-technical.md §Delphi (consensus
    # rounds) §Outline grammar). Emitted at the top when the survey uses the
    # delphi layout. The ``~ round:<name>`` suffix is placed on the actual
    # content group headings below.
    delphi_rounds_by_group: dict[int, list[str]] = {}
    if survey.layout == Survey.Layout.DELPHI:
        dmenu = getattr(survey, "delphi_menu", None)
        if dmenu is not None:
            lines.append("DELPHI")
            lines.append(f"  anchor: {dmenu.anchor}")
            lines.append(f"  min_rounds: {dmenu.min_rounds}")
            lines.append(f"  max_rounds: {dmenu.max_rounds}")
            lines.append(
                f"  show_progress: {'true' if dmenu.show_progress else 'false'}"
            )
            lines.append(
                f"  allow_revision: {'true' if dmenu.allow_revision else 'false'}"
            )
            # Emit round window config lines (``round <name>: <start> [.. <end>]``).
            for rnd in dmenu.rounds.order_by("order", "id"):
                if rnd.end_offset_days is not None:
                    lines.append(
                        f"  round {rnd.name}: {rnd.start_offset_days} .. {rnd.end_offset_days}"
                    )
                else:
                    lines.append(f"  round {rnd.name}: {rnd.start_offset_days}")
            lines.append("")
            # Build a lookup: group_id → list of round names.
            for rnd in dmenu.rounds.order_by("order", "id").prefetch_related("groups"):
                for grp in rnd.groups.all():
                    delphi_rounds_by_group.setdefault(grp.id, []).append(rnd.name)

    # DIARY block (see docs/diary-ema-implementation-plan.md §6 Outline
    # grammar). Emitted at the top when the survey uses the diary layout.
    # No ``~`` suffixes — a diary entry uses the full group set.
    if survey.layout == Survey.Layout.DIARY:
        dmenu = getattr(survey, "diary_menu", None)
        if dmenu is not None:
            lines.append("DIARY")
            lines.append(f"  schedule: {dmenu.schedule_type}")
            if dmenu.interval_hours is not None:
                lines.append(f"  interval_hours: {dmenu.interval_hours}")
            if dmenu.burst_on_days is not None:
                lines.append(f"  burst_on_days: {dmenu.burst_on_days}")
            if dmenu.burst_off_days is not None:
                lines.append(f"  burst_off_days: {dmenu.burst_off_days}")
            lines.append(f"  anchor: {dmenu.anchor}")
            lines.append(f"  compliance_threshold: {dmenu.compliance_threshold_pct}")
            lines.append(f"  grace_minutes: {dmenu.grace_minutes}")
            lines.append(
                f"  show_progress: {'true' if dmenu.show_progress else 'false'}"
            )
            lines.append("")

    # CATEGORIES block (see docs/respondent-categories-implementation-
    # plan.md §Outline grammar). Emitted at the top when the survey has
    # RespondentCategory rows. A cross-cutting feature, not a layout —
    # available for any layout. The ``~ cat:<dim>:<value>`` suffix is
    # placed on the actual content group headings below.
    categories_group_rules_by_id: dict[int, list[tuple[str, str]]] = {}
    if survey.respondent_categories.exists():
        lines.append("CATEGORIES")
        for cat in survey.respondent_categories.order_by("order", "id"):
            lines.append(f"  {cat.name}:")
            if cat.label:
                lines.append(f"    label: {cat.label}")
            if cat.allowed_values:
                lines.append(f"    values: {', '.join(cat.allowed_values)}")
            if cat.free_text:
                lines.append("    free_text: true")
            lines.append(f"    source: {cat.resolution_source}")
            if cat.source_question_id is not None:
                sq_ref = (
                    cat.source_question.text.lower()[:30].replace(" ", "-").strip("-")
                )
                lines.append(f"    question: {{{sq_ref}}}")
            if cat.profile_field:
                lines.append(f"    profile_field: {cat.profile_field}")
        lines.append("")
        # Build a lookup: group_id → list of (dim, value) pairs from
        # each group's required_categories.
        for group in groups:
            rules = group.required_categories or {}
            pairs: list[tuple[str, str]] = []
            for dim, vals in rules.items():
                for val in vals:
                    pairs.append((dim, val))
            if pairs:
                categories_group_rules_by_id[group.id] = pairs

    for group in groups:
        # Check if this group is part of a collection
        parent_coll_item = (
            CollectionItem.objects.filter(group=group, collection__parent__isnull=True)
            .select_related("collection")
            .first()
        )

        child_coll_item = (
            CollectionItem.objects.filter(group=group, collection__parent__isnull=False)
            .select_related("collection")
            .first()
        )

        indent = ""

        # If this is a child collection group
        if child_coll_item:
            indent = "> "
            # Add REPEAT marker for child collection (only once per collection)
            first_item = (
                CollectionItem.objects.filter(collection=child_coll_item.collection)
                .order_by("order")
                .first()
            )
            if first_item and first_item.group_id == group.id:
                max_count = child_coll_item.collection.max_count or 0
                if max_count > 0:
                    lines.append(f"{indent}REPEAT-{max_count}")
                else:
                    lines.append(f"{indent}REPEAT")

        # If this is a parent collection group
        elif parent_coll_item:
            # Add REPEAT marker for parent collection (only once per collection)
            first_item = (
                CollectionItem.objects.filter(collection=parent_coll_item.collection)
                .order_by("order")
                .first()
            )
            if first_item and first_item.group_id == group.id:
                max_count = parent_coll_item.collection.max_count or 0
                if max_count > 0:
                    lines.append(f"REPEAT-{max_count}")
                else:
                    lines.append("REPEAT")

        # Add group heading
        group_ref = group.name.lower().replace(" ", "-")
        heading = f"{indent}# {group.name} {{{group_ref}}}"
        # Collect all ``~`` suffix parts (layout-specific + categories).
        # They are combined into a single ``~`` suffix on the heading so
        # the parser can extract them in one pass.
        suffix_parts: list[str] = []
        # ``~ pickable`` suffix for section_menu layout
        sm_item = section_menu_items_by_group.get(group.id)
        if sm_item and sm_item.is_pickable:
            pickable_suffix = "pickable"
            if sm_item.estimated_minutes:
                pickable_suffix += f", {sm_item.estimated_minutes} min"
            suffix_parts.append(pickable_suffix)
        # ``~ arm:<name>`` suffixes for RCT layout
        rct_arms = randomised_arms_by_group.get(group.id)
        if rct_arms:
            suffix_parts.extend(f"arm:{name}" for name in rct_arms)
        # ``~ phase:<name>`` suffixes for staged layout
        staged_phases = staged_phases_by_group.get(group.id)
        if staged_phases:
            suffix_parts.extend(f"phase:{name}" for name in staged_phases)
        # ``~ round:<name>`` suffixes for delphi layout
        delphi_rounds = delphi_rounds_by_group.get(group.id)
        if delphi_rounds:
            suffix_parts.extend(f"round:{name}" for name in delphi_rounds)
        # ``~ cat:<dim>:<value>`` suffixes for respondent categories
        cat_rules = categories_group_rules_by_id.get(group.id)
        if cat_rules:
            suffix_parts.extend(f"cat:{dim}:{val}" for dim, val in cat_rules)
        if suffix_parts:
            heading = f"{heading}    ~ {', '.join(suffix_parts)}"
        lines.append(heading)
        if group.description:
            lines.append(f"{indent}{group.description}")
        lines.append("")

        # Add questions
        for question in group.surveyquestion_set.all():
            # Grid rows export as ### lines under their parent grid —
            # never as top-level questions.
            if question.parent_id is not None:
                continue
            # Linked consent yesno questions are an implementation detail
            # of their parent content block (created by the builder's
            # configure panel). They round-trip through the block's
            # ``consent:`` config line instead of as stray questions.
            if _is_linked_consent_question(question):
                continue
            required = "*" if question.required else ""
            question_ref = question.text.lower()[:30].replace(" ", "-").strip("-")
            lines.append(f"{indent}## {question.text}{required} {{{question_ref}}}")

            # Determine the export type name
            export_type = question.type

            # Handle special cases where DB type differs from markdown type
            if question.type == "text" and question.options:
                # Check if it's text number/date/time
                if isinstance(question.options, list) and len(question.options) > 0:
                    first_option = question.options[0]
                    if (
                        isinstance(first_option, dict)
                        and first_option.get("type") == "text"
                    ):
                        fmt = first_option.get("format")
                        export_type = {
                            "number": "text number",
                            "date": "text date",
                            "time": "text time",
                            "datetime": "text datetime",
                        }.get(fmt, export_type)
            elif question.type == "likert" and question.options:
                # Check if it's categories or number
                if isinstance(question.options, list) and len(question.options) > 0:
                    first_option = question.options[0]
                    if (
                        isinstance(first_option, dict)
                        and first_option.get("type") == "categories"
                    ):
                        export_type = "likert categories"
                    elif isinstance(first_option, dict) and first_option.get(
                        "type"
                    ) in ["number", "number-scale"]:
                        export_type = "likert number"
                    elif isinstance(first_option, str):
                        # The builder stores slider-mode category labels as a
                        # plain string list — that is still `likert categories`
                        # (emitting a bare `(likert)` would re-import as a
                        # number scale and lose the labels).
                        export_type = "likert categories"
            elif question.type == "grid" and isinstance(question.options, dict):
                # Grid: export the full scale so the round-trip keeps it.
                grid_scale = (question.options or {}).get("scale") or {}
                export_type = (
                    "grid likert categories"
                    if grid_scale.get("type") == "categories"
                    else "grid likert number"
                )

            # Question type
            lines.append(f"{indent}({export_type})")

            # Dropdown dataset link: round-trips as a `dataset: <key>` line
            # (see docs/import.md) so the re-import re-attaches the dataset.
            if (
                question.type == "dropdown"
                and question.dataset_id
                and question.dataset_id in dataset_keys_by_id
            ):
                lines.append(
                    f"{indent}dataset: {dataset_keys_by_id[question.dataset_id]}"
                )

            # Professional details template: the address lookup toggle
            # round-trips as an `address_lookup: true` line.
            if (
                question.type == "template_professional"
                and isinstance(question.options, dict)
                and question.options.get("address_lookup")
            ):
                lines.append(f"{indent}address_lookup: true")

            # Optional min/max range for date/time/datetime text questions
            if (
                question.type == "text"
                and isinstance(question.options, list)
                and question.options
            ):
                first_option = question.options[0]
                if isinstance(first_option, dict) and first_option.get("format") in (
                    "date",
                    "time",
                    "datetime",
                ):
                    if first_option.get("min"):
                        lines.append(f"{indent}min: {first_option['min']}")
                    if first_option.get("max"):
                        lines.append(f"{indent}max: {first_option['max']}")

            # HIDDEN flag
            if question.hidden_by_default:
                lines.append(f"{indent}HIDDEN")

            # Content block: emit heading/subtitle/render_once/consent config,
            # links, then body. The body is multiline Markdown; a blank line
            # separates config from body.
            if question.type == "content_block" and isinstance(question.options, dict):
                opts = question.options or {}
                heading = opts.get("heading", "")
                if heading:
                    lines.append(f"{indent}heading: {heading}")
                subtitle = opts.get("subtitle", "")
                if subtitle:
                    lines.append(f"{indent}subtitle: {subtitle}")
                render_once = opts.get("render_once", True)
                if render_once is False:
                    lines.append(f"{indent}render_once: false")
                # Consent config (issue #358): the statement round-trips as a
                # config line so the linked yesno question can be rebuilt on
                # import. ``consent_required`` is only emitted when set — the
                # importer defaults to not-required.
                consent = opts.get("consent")
                if isinstance(consent, dict) and consent.get("statement"):
                    lines.append(f"{indent}consent: {consent['statement']}")
                    if consent.get("required"):
                        lines.append(f"{indent}consent_required: true")
                for link in opts.get("links", []):
                    label = link.get("label", "")
                    url = link.get("url", "")
                    if label and url:
                        lines.append(f"{indent}link: {label}|{url}")
                    elif url:
                        lines.append(f"{indent}link: {url}")
                body = opts.get("body_md", "")
                if body:
                    lines.append("")  # blank line starts the body
                    lines.extend(body.splitlines())

            # Handle likert type (which can be categories or number)
            if question.type == "likert" and question.options:
                # Check if it's categories or number type
                if isinstance(question.options, list) and len(question.options) > 0:
                    first_option = question.options[0]
                    if (
                        isinstance(first_option, dict)
                        and first_option.get("type") == "categories"
                        and "labels" in first_option
                    ):
                        # Likert categories - export as list
                        for label in first_option["labels"]:
                            lines.append(f"{indent}- {label}")
                        render_val = first_option.get("render")
                        if render_val:
                            lines.append(f"{indent}render: {render_val}")
                    elif isinstance(first_option, dict) and first_option.get(
                        "type"
                    ) in ["number", "number-scale"]:
                        # Likert number - export min/max/labels
                        min_val = first_option.get("min")
                        max_val = first_option.get("max")
                        left_label = first_option.get(
                            "left_label", ""
                        ) or first_option.get("left", "")
                        right_label = first_option.get(
                            "right_label", ""
                        ) or first_option.get("right", "")
                        if min_val is not None:
                            lines.append(f"{indent}min: {min_val}")
                        if max_val is not None:
                            lines.append(f"{indent}max: {max_val}")
                        if left_label:
                            lines.append(f"{indent}left: {left_label}")
                        if right_label:
                            lines.append(f"{indent}right: {right_label}")
                        render_val = first_option.get("render")
                        if render_val:
                            lines.append(f"{indent}render: {render_val}")
                    elif isinstance(first_option, str):
                        # Builder slider-mode shape: a plain list of category
                        # labels. Emit them as `-` lines so the outline keeps
                        # `likert categories` on re-import.
                        for label in question.options:
                            lines.append(f"{indent}- {label}")

            # Options for question types that need them
            elif question.type in [
                "mc_single",
                "mc_multi",
                "dropdown",
                "orderable",
                "yesno",
                "image",
                "likert categories",
            ]:
                if question.options:
                    for option in question.options:
                        if (
                            isinstance(option, dict)
                            and option.get("type") == "question_followup"
                        ):
                            # Question-level follow-up marker; not an option
                            continue
                        if (
                            isinstance(option, dict)
                            and option.get("type") == "option_group"
                        ):
                            # Grouped single-choice heading — emits as a
                            # [bracketed] line so export → import round-trips.
                            lines.append(f"{indent}- [{option.get('label', '')}]")
                            continue
                        if isinstance(option, dict):
                            # Options can have 'text', 'label', or 'value' keys
                            option_text = (
                                option.get("text")
                                or option.get("label")
                                or option.get("value", "")
                            )
                        else:
                            # Option is a plain string
                            option_text = str(option)
                        lines.append(f"{indent}- {option_text}")
                        # Per-option follow-up text (both stored shapes — see
                        # _option_followup_label).
                        followup_label = _option_followup_label(option)
                        if followup_label:
                            lines.append(f"{indent}  + {followup_label}")
                    # Question-level follow-up: a single text box offered after
                    # all options (dataset-backed dropdowns). Emits as a
                    # `followup:` kv line so export → import round-trips.
                    if question.type in {"mc_single", "mc_multi", "dropdown"}:
                        qfu_label = _question_followup_kv_line(question)
                        if qfu_label:
                            lines.append(f"{indent}followup: {qfu_label}")
                    # Grouped single-choice display mode: emit the kv line so
                    # export → import round-trips (absence = expanded default).
                    if question.type == "mc_single" and isinstance(
                        question.options, list
                    ):
                        for opt in question.options:
                            if (
                                isinstance(opt, dict)
                                and opt.get("type") == "option_group_render"
                                and opt.get("mode") in ("cascading", "cascading_radios")
                            ):
                                lines.append(f"{indent}render: {opt.get('mode')}")
                                break

            # Likert number settings
            elif question.type == "likert number":
                if question.options and isinstance(question.options, dict):
                    min_val = question.options.get("min")
                    max_val = question.options.get("max")
                    left_label = question.options.get("left_label", "")
                    right_label = question.options.get("right_label", "")

                    if min_val is not None:
                        lines.append(f"{indent}min: {min_val}")
                    if max_val is not None:
                        lines.append(f"{indent}max: {max_val}")
                    if left_label:
                        lines.append(f"{indent}left: {left_label}")
                    if right_label:
                        lines.append(f"{indent}right: {right_label}")
                    render_val = question.options.get("render")
                    if render_val:
                        lines.append(f"{indent}render: {render_val}")

            # Grid of sub-questions: emit the shared scale, then the rows
            # as ### headings (see docs/import.md §Grid of sub-questions).
            if question.type == "grid" and isinstance(question.options, dict):
                grid_scale = (question.options or {}).get("scale") or {}
                if grid_scale.get("type") == "categories":
                    for label in grid_scale.get("labels", []):
                        lines.append(f"{indent}- {label}")
                elif grid_scale.get("type") == "number-scale":
                    if grid_scale.get("min") is not None:
                        lines.append(f"{indent}min: {grid_scale['min']}")
                    if grid_scale.get("max") is not None:
                        lines.append(f"{indent}max: {grid_scale['max']}")
                    if grid_scale.get("left"):
                        lines.append(f"{indent}left: {grid_scale['left']}")
                    if grid_scale.get("right"):
                        lines.append(f"{indent}right: {grid_scale['right']}")
                if grid_scale.get("na_label"):
                    lines.append(f"{indent}na: {grid_scale['na_label']}")
                for row in question.subquestions.order_by("order", "id"):
                    row_required = "*" if row.required else ""
                    lines.append(f"{indent}### {row.text}{row_required}")

            # Branching rules
            conditions = SurveyQuestionCondition.objects.filter(
                question=question
            ).select_related("target_question", "target_group")
            for condition in conditions:
                operator = condition.operator
                value = condition.value or ""
                action_keyword = ""
                if condition.action == SurveyQuestionCondition.Action.SHOW:
                    action_keyword = "show "
                elif condition.action == SurveyQuestionCondition.Action.HIDE:
                    action_keyword = "hide "
                elif condition.action == SurveyQuestionCondition.Action.END_SURVEY:
                    action_keyword = "end "

                if condition.action == SurveyQuestionCondition.Action.END_SURVEY:
                    lines.append(f"{indent}? {action_keyword}when {operator} {value}")
                elif condition.target_group_id is not None:
                    # Section target: emit #section-name
                    group_ref = condition.target_group.name.lower().replace(" ", "-")
                    lines.append(
                        f"{indent}? {action_keyword}when {operator} {value} -> #{group_ref}"
                    )
                elif condition.target_question:
                    target_ref = (
                        condition.target_question.text.lower()[:30]
                        .replace(" ", "-")
                        .strip("-")
                    )
                    lines.append(
                        f"{indent}? {action_keyword}when {operator} {value} -> {{{target_ref}}}"
                    )

            lines.append("")

    return "\n".join(lines)


def _bulk_upload_example_md() -> str:
    return (
        "REPEAT-5\n"
        "# Patient {patient}\n"
        "Basic info about respondents\n\n"
        "## Age* {patient-age}\n"
        "Age in years\n"
        "(text number)\n\n"
        "? when greater_than 17 -> {follow-up-overall}\n\n"
        "## Gender* {patient-gender}\n"
        "Self-described gender\n"
        "(mc_single)\n"
        "- Female\n"
        "- Male\n"
        "- Non-binary\n"
        "  + Please specify\n"
        "- Prefer not to say\n\n"
        "> REPEAT\n"
        "> # Visit {visit}\n"
        "> Details about each visit\n\n"
        "> ## Date of visit* {visit-date}\n"
        "> (text)\n\n"
        "> ## Reason for visit {visit-reason}\n"
        "> (mc_multi)\n"
        "> - Routine check-up\n"
        "> - Acute illness\n"
        ">   + Please describe symptoms\n"
        "> - Follow-up appointment\n"
        "> - Other\n"
        ">   + Please specify\n\n"
        "# Follow up {follow-up}\n"
        "Post-visit questions\n\n"
        "## Overall satisfaction* {follow-up-overall}\n"
        "Rate from 1 to 5\n"
        "(likert number)\n"
        "min: 1\n"
        "max: 5\n"
        "left: Very poor\n"
        "right: Excellent\n\n"
        "## Recommend to a friend {follow-up-recommend}\n"
        "Likelihood to recommend\n"
        "(likert categories)\n"
        "- Very unlikely\n"
        "- Unlikely\n"
        "- Neutral\n"
        "- Likely\n"
        "- Very likely\n"
    )


# ============================================================================
# Email Notification Helpers
# ============================================================================


def _send_survey_closure_notification(survey: Survey, user: User) -> None:
    """
    Send email notification to survey owner when survey is closed.

    Confirms closure and reminds about retention timeline.
    """
    from django.conf import settings
    from django.template.loader import render_to_string

    from checktick_app.core.email_utils import get_platform_branding, send_branded_email

    subject = f"Survey Closed: {survey.name}"

    closed_time = survey.closed_at.strftime("%B %d, %Y at %I:%M %p")
    deletion_date = survey.deletion_date.strftime("%B %d, %Y")

    branding = get_platform_branding()

    markdown_content = render_to_string(
        "emails/data_governance/survey_closed.md",
        {
            "survey": survey,
            "closed_by": user,
            "closed_time": closed_time,
            "response_count": survey.responses.count(),
            "deletion_date": deletion_date,
            "warning_schedule": "30 days, 7 days, and 1 day before deletion",
            "brand_title": branding["title"],
            "site_url": getattr(settings, "SITE_URL", "http://localhost:8000"),
        },
    )

    send_branded_email(
        to_email=survey.owner.email,
        subject=subject,
        markdown_content=markdown_content,
        branding=branding,
    )


# ==============================================================================
# Dataset Management Views
# ==============================================================================


@login_required
def dataset_list(request: HttpRequest) -> HttpResponse:
    """List all datasets available to the user (global + their org datasets)."""
    from django.core.paginator import Paginator

    from .snomed_resolver import SnomedUnavailableError, _get_db_path

    user = request.user

    # Build base queryset: global + org + team + personal datasets
    from .permissions import dataset_visibility_q

    base_datasets = (
        DataSet.objects.filter(
            dataset_visibility_q(user),
            is_active=True,
        )
        .select_related("organization", "team", "created_by", "parent")
        .distinct()
    )

    # Detect SNOMED availability once for the whole page
    snomed_available = True
    try:
        _get_db_path()
    except SnomedUnavailableError:
        snomed_available = False

    # Show a banner only when SNOMED datasets exist but snomed.db is absent
    snomed_unavailable_warning = (
        not snomed_available and base_datasets.filter(category="snomed").exists()
    )

    # Get all unique tags from base datasets (before filtering) for facets
    all_tags = {}
    for dataset in base_datasets:
        for tag in dataset.tags:
            all_tags[tag] = all_tags.get(tag, 0) + 1

    # Sort tags by count (descending) then alphabetically
    available_tags = sorted(
        [(tag, count) for tag, count in all_tags.items()],
        key=lambda x: (-x[1], x[0]),
    )

    # Now apply filters
    datasets = base_datasets

    # Apply category filter if provided
    category_filter = request.GET.get("category")
    if category_filter:
        datasets = datasets.filter(category=category_filter)

    # Apply tag filter if provided (AND logic for multiple tags)
    tag_filter = request.GET.get("tags")
    selected_tags = []
    if tag_filter:
        selected_tags = [t.strip() for t in tag_filter.split(",") if t.strip()]
        for tag in selected_tags:
            datasets = datasets.filter(tags__contains=[tag])

    # Apply name search filter
    search_query = request.GET.get("q", "").strip()
    if search_query:
        datasets = datasets.filter(name__icontains=search_query)

    # For SNOMED datasets: show only featured (curated) by default.
    # "show_all" query param lets admins see the full registry.
    show_all_snomed = request.GET.get("show_all_snomed") == "1"
    if not show_all_snomed and (not category_filter or category_filter == "snomed"):
        # Exclude non-featured SNOMED datasets unless explicitly requested
        datasets = datasets.exclude(category="snomed", is_featured=False)

    # Alphabetical order by name
    datasets = datasets.order_by("name")

    # Pagination (20 per page)
    paginator = Paginator(datasets, 20)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    # Get user's organizations for create permission check
    can_create = can_create_datasets(user)

    # Get unique categories for filter dropdown
    categories = DataSet.CATEGORY_CHOICES

    return render(
        request,
        "surveys/dataset_list.html",
        {
            "page_obj": page_obj,
            "can_create": can_create,
            "categories": categories,
            "available_tags": available_tags,
            "selected_category": category_filter,
            "selected_tags": selected_tags,
            "search_query": search_query,
            "show_all_snomed": show_all_snomed,
            "snomed_available": snomed_available,
            "snomed_unavailable_warning": snomed_unavailable_warning,
        },
    )


@login_required
def dataset_detail(request: HttpRequest, dataset_id: int) -> HttpResponse:
    """View details of a specific dataset."""
    import logging

    from .snomed_resolver import (
        SnomedUnavailableError,
        get_options as snomed_get_options,
        parse_option_pairs,
    )

    logger_detail = logging.getLogger(__name__)
    user = request.user

    from .permissions import can_delete_dataset, dataset_visibility_q

    # Get dataset and check access
    dataset = get_object_or_404(
        DataSet.objects.filter(
            dataset_visibility_q(user),
            is_active=True,
        )
        .select_related("organization", "team", "created_by", "parent")
        .distinct(),
        id=dataset_id,
    )

    # Check if user can edit this dataset
    user_can_edit = can_edit_dataset(user, dataset)

    # Deletion is allowed for creators even when tier-frozen (downgraded)
    user_can_delete = can_delete_dataset(user, dataset)

    # Whether the user may create datasets (gates snapshot/clone buttons)
    user_can_create = can_create_datasets(user)

    # Get questions using this dataset
    questions_using = SurveyQuestion.objects.filter(dataset=dataset).select_related(
        "survey", "group"
    )

    # Handle SNOMED CT datasets: fetch live options from snomed.db.
    # Only curated refsets are seeded, so option counts are always manageable.
    snomed_options: list[tuple[str, str]] | None = None
    snomed_unavailable = False
    snomed_error: str | None = None

    if dataset.category == "snomed":
        try:
            raw_options = snomed_get_options(dataset)
            snomed_options = parse_option_pairs(raw_options)
        except SnomedUnavailableError as exc:
            snomed_unavailable = True
            snomed_error = str(exc)
            logger_detail.warning(
                "SNOMED CT unavailable for dataset '%s': %s", dataset.key, exc
            )
        except (ValueError, NotImplementedError) as exc:
            snomed_unavailable = True
            snomed_error = str(exc)
            logger_detail.error(
                "SNOMED options error for dataset '%s': %s", dataset.key, exc
            )

    return render(
        request,
        "surveys/dataset_detail.html",
        {
            "dataset": dataset,
            "can_edit": user_can_edit,
            "can_delete": user_can_delete,
            "can_create": user_can_create,
            "questions_using": questions_using,
            "snomed_options": snomed_options,
            "snomed_unavailable": snomed_unavailable,
            "snomed_error": snomed_error,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def dataset_create(request: HttpRequest) -> HttpResponse:
    """Create a new dataset."""
    from .permissions import get_dataset_shareable_teams

    require_can_create_datasets(request.user)

    # Get organizations where user is ADMIN or CREATOR
    user_orgs = Organization.objects.filter(
        memberships__user=request.user,
        memberships__role__in=[
            OrganizationMembership.Role.ADMIN,
            OrganizationMembership.Role.CREATOR,
        ],
    )

    # Teams the user may share a dataset with (ADMIN/CREATOR role)
    user_teams = get_dataset_shareable_teams(request.user)

    if request.method == "POST":
        # Extract form data
        key = request.POST.get("key", "").strip()
        name = request.POST.get("name", "").strip()
        description = request.POST.get("description", "").strip()
        tags_text = request.POST.get("tags", "").strip()
        # Single "share with" choice: '', 'org:<id>' or 'team:<id>'
        # (legacy 'organization' field still accepted for API/backwards compat)
        share_with = request.POST.get("share_with", "").strip()
        organization_id = request.POST.get("organization", "").strip()
        team_id = ""
        if share_with.startswith("org:"):
            organization_id = share_with[4:]
        elif share_with.startswith("team:"):
            team_id = share_with[5:]
            organization_id = ""
        options_text = request.POST.get("options", "").strip()

        # All user-created datasets have these defaults
        category = "user_created"
        source_type = "manual"

        # Validate
        errors = []

        if not name:
            errors.append("Name is required")

        # Parse tags
        tags = []
        if tags_text:
            tags = [tag.strip() for tag in tags_text.split(",") if tag.strip()]

        # Auto-generate key from name if not provided or invalid
        if not key:
            # Generate key from name
            key = (
                name.lower()
                .strip()
                .replace(" ", "_")
                # Replace any non-alphanumeric chars with underscore
                .translate(
                    str.maketrans({c: "_" for c in "!@#$%^&*()+=[]{}|\\:;\"'<>,.?/"})
                )
            )
            key = re.sub(r"_+", "_", key)  # Collapse multiple underscores
            key = key.strip("_")  # Remove leading/trailing underscores

        if not re.match(r"^[a-z0-9_-]+$", key):
            errors.append(
                "Generated key is invalid. Please use a simpler name with only letters, numbers, and spaces."
            )

        # Check for duplicate keys and make unique if needed
        if DataSet.objects.filter(key=key).exists():
            # For individual users, append user ID; for org users, append timestamp
            if not organization_id:
                key = f"{key}_u{request.user.id}"
                # If still duplicate, add timestamp
                if DataSet.objects.filter(key=key).exists():
                    import time

                    key = f"{key}_{int(time.time())}"
            else:
                import time

                key = f"{key}_{int(time.time())}"

        # Handle organization - optional for individual users
        org = None
        if organization_id:
            try:
                org = Organization.objects.get(id=organization_id)
                # Verify user has permission in this org
                if not user_orgs.filter(id=org.id).exists():
                    errors.append(
                        "You don't have permission in the selected organization"
                    )
            except Organization.DoesNotExist:
                errors.append("Invalid organization selected")

        # Handle team sharing - only teams where user is ADMIN/CREATOR
        team = None
        if team_id:
            try:
                team = Team.objects.get(id=team_id)
                if not user_teams.filter(id=team.id).exists():
                    errors.append("You don't have permission in the selected team")
            except (Team.DoesNotExist, ValueError):
                errors.append("Invalid team selected")

        # Parse options intelligently
        options = []
        options_dict = {}
        has_keyed_options = False
        line_errors = []

        if options_text:
            lines = [line.strip() for line in options_text.split("\n") if line.strip()]

            for idx, line in enumerate(lines, 1):
                # Check if line contains " - " separator (key-value format)
                if " - " in line:
                    has_keyed_options = True
                    parts = line.split(" - ", 1)
                    if len(parts) == 2:
                        option_key = parts[0].strip()
                        option_value = parts[1].strip()
                        if option_key and option_value:
                            options_dict[option_key] = option_value
                        else:
                            line_errors.append(f"Line {idx}: Empty key or value")
                    else:
                        line_errors.append(f"Line {idx}: Invalid format")
                else:
                    # Simple option - store for auto-key generation
                    options.append(line)

            # Convert to dict format (always use dict for consistency)
            if has_keyed_options:
                if options:
                    # Mixed format detected
                    errors.append(
                        "Mixed format detected. Use either simple format (one value per line) "
                        "OR key-value format (key - value) for all options, not both."
                    )
                elif not options_dict:
                    errors.append(
                        "Key-value format detected but no valid entries found. "
                        "Ensure format is 'key - value' with space-dash-space separator."
                    )
                else:
                    # Use the manually entered key-value pairs
                    options = options_dict
            elif options:
                # Auto-generate keys for simple list format
                # Use sequential numbers as keys for simplicity and reliability
                options_dict = {}
                for idx, value in enumerate(options, 1):
                    # Use zero-padded numbers as keys (e.g., "001", "002")
                    auto_key = f"{idx:03d}"
                    options_dict[auto_key] = value
                options = options_dict
            else:
                errors.append("At least one option is required")

        if line_errors:
            errors.extend(line_errors)

        if not options:
            errors.append("At least one option is required")

        if errors:
            messages.error(request, " | ".join(errors))
            return render(
                request,
                "surveys/dataset_form.html",
                {
                    "organizations": user_orgs,
                    "teams": user_teams,
                    "form_data": request.POST,
                    "is_create": True,
                },
            )

        # Create dataset
        dataset = DataSet.objects.create(
            key=key,
            name=name,
            description=description,
            category=category,
            source_type=source_type,
            organization=org,  # Can be None for individual users
            team=team,  # Optional team sharing (mutually exclusive with org)
            is_global=False,  # Regular users cannot create global datasets
            options=options,
            tags=tags,
            created_by=request.user,
        )

        messages.success(request, f"Dataset '{dataset.name}' created successfully")
        return redirect("surveys:dataset_detail", dataset_id=dataset.id)

    # Check if cloning from existing dataset
    clone_from_id = request.GET.get("clone_from")
    clone_source = None
    initial_data = {}

    if clone_from_id:
        try:
            # Get the source dataset to clone from (any dataset visible to the user)
            from .permissions import dataset_visibility_q

            clone_source = (
                DataSet.objects.filter(
                    dataset_visibility_q(request.user),
                    is_active=True,
                    id=clone_from_id,
                )
                .distinct()
                .first()
            )

            if clone_source:
                # Pre-fill form with source dataset data
                options_text = "\n".join(
                    [f"{key} - {value}" for key, value in clone_source.options.items()]
                )
                tags_text = ", ".join(clone_source.tags) if clone_source.tags else ""

                initial_data = {
                    "name": f"{clone_source.name} (Custom)",
                    "description": clone_source.description,
                    "options": options_text,
                    "tags": tags_text,
                }
        except (ValueError, DataSet.DoesNotExist):
            pass

    return render(
        request,
        "surveys/dataset_form.html",
        {
            "organizations": user_orgs,
            "teams": user_teams,
            "is_create": True,
            "clone_source": clone_source,
            "form_data": initial_data,
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def dataset_edit(request: HttpRequest, dataset_id: int) -> HttpResponse:
    """Edit an existing dataset."""
    user = request.user

    # Get user's organizations
    user_orgs = Organization.objects.filter(
        memberships__user=user,
        memberships__role__in=[
            OrganizationMembership.Role.ADMIN,
            OrganizationMembership.Role.CREATOR,
        ],
    )

    # Get dataset - check if accessible first
    from .permissions import dataset_visibility_q

    dataset = get_object_or_404(
        DataSet.objects.filter(
            dataset_visibility_q(user),
            is_active=True,
        ).distinct(),
        id=dataset_id,
    )

    require_can_edit_dataset(user, dataset)

    if request.method == "POST":
        # Extract form data
        name = request.POST.get("name", "").strip()
        description = request.POST.get("description", "").strip()
        tags_text = request.POST.get("tags", "").strip()
        options_text = request.POST.get("options", "").strip()

        # Validate
        errors = []

        if not name:
            errors.append("Name is required")

        # Parse tags
        tags = []
        if tags_text:
            tags = [tag.strip() for tag in tags_text.split(",") if tag.strip()]

        # Parse options intelligently (same logic as create)
        options = []
        options_dict = {}
        has_keyed_options = False
        line_errors = []

        if options_text:
            lines = [line.strip() for line in options_text.split("\n") if line.strip()]

            for idx, line in enumerate(lines, 1):
                # Check if line contains " - " separator (key-value format)
                if " - " in line:
                    has_keyed_options = True
                    parts = line.split(" - ", 1)
                    if len(parts) == 2:
                        option_key = parts[0].strip()
                        option_value = parts[1].strip()
                        if option_key and option_value:
                            options_dict[option_key] = option_value
                        else:
                            line_errors.append(f"Line {idx}: Empty key or value")
                    else:
                        line_errors.append(f"Line {idx}: Invalid format")
                else:
                    # Simple option - store for auto-key generation
                    options.append(line)

            # Convert to dict format (always use dict for consistency)
            if has_keyed_options:
                if options:
                    # Mixed format detected
                    errors.append(
                        "Mixed format detected. Use either simple format (one value per line) "
                        "OR key-value format (key - value) for all options, not both."
                    )
                elif not options_dict:
                    errors.append(
                        "Key-value format detected but no valid entries found. "
                        "Ensure format is 'key - value' with space-dash-space separator."
                    )
                else:
                    # Use the manually entered key-value pairs
                    options = options_dict
            elif options:
                # Auto-generate keys for simple list format
                options_dict = {}
                for idx, value in enumerate(options, 1):
                    auto_key = f"{idx:03d}"
                    options_dict[auto_key] = value
                options = options_dict
            else:
                errors.append("At least one option is required")

        if line_errors:
            errors.extend(line_errors)

        if not options:
            errors.append("At least one option is required")

        if errors:
            messages.error(request, " | ".join(errors))
            return render(
                request,
                "surveys/dataset_form.html",
                {
                    "dataset": dataset,
                    "organizations": user_orgs,
                    "form_data": request.POST,
                    "is_create": False,
                },
            )

        # Update dataset
        dataset.name = name
        dataset.description = description
        dataset.options = options
        dataset.tags = tags
        dataset.increment_version()
        dataset.save()

        messages.success(request, f"Dataset '{dataset.name}' updated successfully")
        return redirect("surveys:dataset_detail", dataset_id=dataset.id)

    # Prepare initial form data
    # Convert options dict to text format for textarea (all datasets use dict now)
    options_text = "\n".join(
        [f"{key} - {value}" for key, value in dataset.options.items()]
    )

    # Convert tags list to comma-separated string
    tags_text = ", ".join(dataset.tags) if dataset.tags else ""

    form_data = {
        "key": dataset.key,
        "name": dataset.name,
        "description": dataset.description,
        "category": dataset.category,
        "source_type": dataset.source_type,
        "organization": dataset.organization_id,
        "options": options_text,
        "tags": tags_text,
    }

    return render(
        request,
        "surveys/dataset_form.html",
        {
            "dataset": dataset,
            "organizations": user_orgs,
            "form_data": form_data,
            "is_create": False,
        },
    )


@login_required
@require_http_methods(["POST"])
def dataset_delete(request: HttpRequest, dataset_id: int) -> HttpResponse:
    """Soft delete a dataset (set is_active=False)."""
    from .permissions import dataset_visibility_q, require_can_delete_dataset

    user = request.user

    # Get dataset - check if accessible first
    dataset = get_object_or_404(
        DataSet.objects.filter(
            dataset_visibility_q(user),
            is_active=True,
        ).distinct(),
        id=dataset_id,
    )

    # Deletion uses its own permission: creators keep delete rights even when
    # tier-frozen (downgraded), unlike editing.
    require_can_delete_dataset(user, dataset)

    # Soft delete
    dataset.is_active = False
    dataset.save(update_fields=["is_active"])

    messages.success(request, f"Dataset '{dataset.name}' deleted successfully")
    return redirect("surveys:dataset_list")


@login_required
@require_http_methods(["GET"])
def snomed_search(request: HttpRequest) -> JsonResponse:
    """
    Typeahead search across all active SNOMED CT concepts.

    Used for datasets with snomed_member_count > 2000 where a plain dropdown
    is unsuitable. Returns JSON suitable for a select2 / combobox widget.

    GET /surveys/datasets/snomed/search/?q=<query>[&limit=<n>]

    Response:
        {"results": [{"id": "SCTID", "text": "Preferred term"}, ...]}
    """
    from .snomed_resolver import (
        SnomedUnavailableError,
        parse_option_pairs,
        search as snomed_search_fn,
    )

    query = request.GET.get("q", "").strip()
    try:
        limit = min(int(request.GET.get("limit", 50)), 200)
    except (TypeError, ValueError):
        limit = 50

    if len(query) < 2:
        return JsonResponse({"results": []})

    try:
        raw = snomed_search_fn(query, limit=limit)
    except SnomedUnavailableError:
        logger.warning("SNOMED search unavailable for query=%r", query, exc_info=True)
        return JsonResponse(
            {"error": _("SNOMED search is temporarily unavailable."), "results": []},
            status=503,
        )

    results = [{"id": sctid, "text": term} for sctid, term in parse_option_pairs(raw)]

    return JsonResponse({"results": results})


@login_required
@require_http_methods(["POST"])
def dataset_snomed_snapshot(request: HttpRequest, dataset_id: int) -> HttpResponse:
    """
    Snapshot a SNOMED CT dataset into a Postgres-backed user_created dataset.

    Creates a new DataSet with category='user_created', source_type='manual',
    and options populated from the live snomed.db at the time of the request.
    The snapshot is linked as a child of the original SNOMED dataset via parent.
    """
    import uuid

    from .permissions import dataset_visibility_q, get_dataset_shareable_teams
    from .snomed_resolver import (
        SnomedUnavailableError,
        get_options as snomed_get_options,
        options_as_dict,
    )

    user = request.user
    # Snapshotting creates a new dataset, so it requires the same permission
    # as dataset_create (org VIEWERs / DATA_CUSTODIANs and FREE-tier
    # individual users cannot create datasets).
    require_can_create_datasets(user)

    dataset = get_object_or_404(
        DataSet.objects.filter(
            dataset_visibility_q(user),
            is_active=True,
            category="snomed",
        ).distinct(),
        id=dataset_id,
    )

    try:
        raw_options = snomed_get_options(dataset)
    except SnomedUnavailableError as exc:
        messages.error(
            request,
            f"Cannot snapshot — SNOMED CT database is unavailable: {exc}",
        )
        return redirect("surveys:dataset_detail", dataset_id=dataset_id)
    except (ValueError, NotImplementedError) as exc:
        messages.error(request, f"Cannot snapshot — {exc}")
        return redirect("surveys:dataset_detail", dataset_id=dataset_id)

    # Convert live SNOMED options to stable key/value mapping for the snapshot.
    options_dict: dict[str, str] = options_as_dict(raw_options)

    # Determine scope for the snapshot, mirroring dataset_create:
    # prefer an org where the user is ADMIN/CREATOR, then a team where the
    # user is ADMIN/CREATOR, otherwise a personal dataset.
    org = Organization.objects.filter(
        memberships__user=user,
        memberships__role__in=[
            OrganizationMembership.Role.ADMIN,
            OrganizationMembership.Role.CREATOR,
        ],
    ).first()
    team = None if org else get_dataset_shareable_teams(user).first()

    snapshot_key = f"snomed_snapshot_{dataset.key}_{uuid.uuid4().hex[:8]}"
    snapshot = DataSet.objects.create(
        key=snapshot_key,
        name=f"{dataset.name} (snapshot)",
        description=(
            f"Snapshot of SNOMED CT dataset '{dataset.name}' "
            f"taken on {dataset.snomed_release_date or 'unknown release date'}. "
            "Options are frozen at snapshot time."
        ),
        category="user_created",
        source_type="manual",
        options=options_dict,
        tags=dataset.tags or [],
        parent=dataset,
        organization=org,
        team=team,
        created_by=user,
        is_global=False,
        is_active=True,
    )

    messages.success(
        request,
        f"Snapshot created: '{snapshot.name}' with {len(options_dict)} concepts.",
    )
    return redirect("surveys:dataset_detail", dataset_id=snapshot.id)


# Published Question Group Templates


@login_required
def published_templates_list(request):
    """Browse published question group templates."""
    from django.core.paginator import Paginator

    user = request.user

    # Get user's organizations
    user_org_ids = list(
        OrganizationMembership.objects.filter(user=user).values_list(
            "organization_id", flat=True
        )
    )

    # Base queryset: active templates
    templates = PublishedQuestionGroup.objects.filter(
        status=PublishedQuestionGroup.Status.ACTIVE
    ).select_related("publisher", "organization")

    # Filter by visibility:
    # - Individual users (not in any org): only global templates
    # - Organization users: global templates + their org's templates
    if user_org_ids:
        # User is in at least one organization - show global and their org templates
        templates = templates.filter(
            Q(publication_level=PublishedQuestionGroup.PublicationLevel.GLOBAL)
            | Q(
                publication_level=PublishedQuestionGroup.PublicationLevel.ORGANIZATION,
                organization_id__in=user_org_ids,
            )
        )
    else:
        # Individual user not in any organization - only global templates
        templates = templates.filter(
            publication_level=PublishedQuestionGroup.PublicationLevel.GLOBAL
        )

    # Search filter
    search = request.GET.get("search", "").strip()
    if search:
        templates = templates.filter(
            Q(name__icontains=search)
            | Q(description__icontains=search)
            | Q(tags__icontains=search)
        )

    # Level filter
    level = request.GET.get("level", "").strip()
    if level in ["global", "organization"]:
        templates = templates.filter(publication_level=level)

    # Tag filter
    tag = request.GET.get("tag", "").strip()
    if tag:
        templates = templates.filter(tags__contains=[tag])

    # Language filter
    language = request.GET.get("language", "").strip()
    if language:
        templates = templates.filter(language=language)

    # Ordering
    order = request.GET.get("order", "-created_at")
    if order in ["name", "-name", "-created_at", "-import_count"]:
        templates = templates.order_by(order)

    # Get all tags for filter dropdown
    all_tags = set()
    for template in PublishedQuestionGroup.objects.filter(
        status=PublishedQuestionGroup.Status.ACTIVE
    ):
        all_tags.update(template.tags or [])

    # Pagination
    paginator = Paginator(templates, 20)  # 20 templates per page
    page_number = request.GET.get("page", 1)
    page_obj = paginator.get_page(page_number)

    # Get user's surveys for import dropdown
    user_surveys = Survey.objects.filter(owner=request.user).order_by("-created_at")[
        :20
    ]

    return render(
        request,
        "surveys/published_templates_list.html",
        {
            "page_obj": page_obj,
            "search_query": search,
            "selected_level": level,
            "selected_language": language,
            "selected_order": order,
            "all_tags": sorted(all_tags),
            "user_surveys": user_surveys,
        },
    )


@login_required
def published_template_detail(request, template_id):
    """View details of a published template."""
    from .permissions import can_import_published_template

    template = get_object_or_404(PublishedQuestionGroup, pk=template_id)

    # Check access
    if not can_import_published_template(request.user, template):
        raise PermissionDenied("You do not have access to this template.")

    # Get user's surveys for import dropdown
    user_surveys = Survey.objects.filter(owner=request.user).order_by("-created_at")[
        :20
    ]

    # Check if user can delete this template
    can_delete = template.publisher == request.user

    return render(
        request,
        "surveys/published_template_detail.html",
        {
            "template": template,
            "user_surveys": user_surveys,
            "can_delete": can_delete,
        },
    )


@login_required
def published_template_preview(request, template_id):
    """Preview markdown for a published template."""
    from .permissions import can_import_published_template

    template = get_object_or_404(PublishedQuestionGroup, pk=template_id)

    # Check access
    if not can_import_published_template(request.user, template):
        raise PermissionDenied("You do not have access to this template.")

    return render(
        request,
        "surveys/published_template_preview.html",
        {
            "template": template,
            "markdown": template.markdown,
        },
    )


@login_required
@ratelimit(key="user", rate="10/d", block=True)
def question_group_publish(request, slug, gid):
    """Publish a QuestionGroup as a template."""
    from .forms import PublishQuestionGroupForm
    from .permissions import require_can_edit

    survey = get_object_or_404(Survey, slug=slug)
    require_can_edit(request.user, survey)

    group = get_object_or_404(QuestionGroup, pk=gid, owner=request.user)

    # Prevent publishing of imported question groups
    if group.imported_from:
        messages.error(
            request,
            "Cannot publish question groups that were imported from templates to prevent copyright issues.",
        )
        return redirect("surveys:group_builder", slug=slug, gid=gid)

    # Check if group has questions
    questions = SurveyQuestion.objects.filter(survey=survey, group=group)

    # Publishing is organisation-level only (global templates are curated —
    # see docs/question-group-template-library.md). Non-org surveys have
    # nothing to publish to, so show guidance instead of the form.
    if not survey.organization:
        return render(
            request,
            "surveys/question_group_publish.html",
            {
                "survey": survey,
                "group": group,
                "form": None,
                "questions": questions,
                "can_publish": False,
            },
        )

    if not questions.exists():
        messages.error(request, "Cannot publish an empty question group.")
        return redirect("surveys:group_builder", slug=slug, gid=gid)

    if request.method == "POST":
        form = PublishQuestionGroupForm(
            request.POST, user=request.user, question_group=group, survey=survey
        )
        if form.is_valid():
            # Generate markdown from group
            markdown = _export_question_group_to_markdown(group, survey)

            # Create publication
            publication = form.save(commit=False)
            publication.source_group = group
            publication.publisher = request.user
            publication.markdown = markdown

            # Set organization if org-level
            if (
                publication.publication_level
                == PublishedQuestionGroup.PublicationLevel.ORGANIZATION
            ):
                # Get organization from survey
                if not survey.organization:
                    messages.error(
                        request,
                        "Organisation-level publishing requires the survey to be associated with an organisation.",
                    )
                    return redirect("surveys:group_builder", slug=slug, gid=gid)
                publication.organization = survey.organization

            publication.save()

            messages.success(
                request,
                f"Question group '{publication.name}' published successfully!",
            )
            return redirect(
                "surveys:published_template_detail", template_id=publication.pk
            )
    else:
        form = PublishQuestionGroupForm(
            user=request.user, question_group=group, survey=survey
        )

    return render(
        request,
        "surveys/question_group_publish.html",
        {
            "survey": survey,
            "group": group,
            "form": form,
            "questions": questions,
            "can_publish": True,
        },
    )


@login_required
@ratelimit(key="user", rate="50/h", block=True)
def published_template_import(request, template_id, slug):
    """Import a published template into a survey."""
    from .permissions import require_can_edit, require_can_import_published_template

    template = get_object_or_404(PublishedQuestionGroup, pk=template_id)
    survey = get_object_or_404(Survey, slug=slug)

    require_can_edit(request.user, survey)
    require_can_import_published_template(request.user, template)

    if request.method == "POST":
        try:
            # Parse markdown with collections so CATEGORIES blocks and
            # ``~ cat:`` suffixes are honoured (GMC 360 instruments are
            # multi-population templates — the plain parser would leave
            # the cat suffix in the group name and drop the rules).
            from .markdown_import import parse_bulk_markdown_with_collections

            parsed = parse_bulk_markdown_with_collections(template.markdown)
            groups = parsed["groups"]

            if not groups:
                messages.error(request, "Template has no valid groups to import.")
                return redirect("surveys:published_templates_list")

            # Import first group (templates typically have one group)
            group_data = groups[0]

            # Create QuestionGroup
            new_group = QuestionGroup.objects.create(
                name=group_data.get("name", template.name),
                description=group_data.get("description", ""),
                owner=request.user,
                imported_from=template,
            )

            # Add to survey
            survey.question_groups.add(new_group)

            # Create questions
            for idx, q_data in enumerate(group_data.get("questions", []), start=1):
                question = SurveyQuestion.objects.create(
                    survey=survey,
                    group=new_group,
                    text=q_data.get("title", ""),
                    type=q_data.get("final_type", "text"),
                    options=q_data.get("final_options", []),
                    required=q_data.get("required", False),
                    order=idx,
                )
                # Grid: create the rows from the ### headings (see
                # docs/import.md). Rows copy the shared scale into their
                # own options so flat consumers need no changes.
                if q_data.get("final_type") == "grid":
                    grid_scale = (
                        (q_data.get("final_options") or {}).get("scale")
                    ) or {}
                    for row_idx, row in enumerate(q_data.get("grid_rows", []), start=1):
                        SurveyQuestion.objects.create(
                            survey=survey,
                            group=new_group,
                            parent=question,
                            text=row.get("title", ""),
                            type="likert",
                            options=[deepcopy(grid_scale)],
                            required=bool(row.get("required", False)),
                            order=idx + row_idx,
                        )

            # Apply CATEGORIES config: create the dimensions (additively —
            # unlike bulk upload, an import never wipes existing ones) and
            # apply the ``~ cat:`` rules to the imported group.
            categories_cfg = parsed.get("categories")
            categories_group_rules = parsed.get("categories_group_rules", {})
            if categories_cfg and categories_cfg.get("dimensions"):
                existing_dims = set(
                    survey.respondent_categories.values_list("name", flat=True)
                )
                for i, dim in enumerate(categories_cfg["dimensions"]):
                    if dim["name"] in existing_dims:
                        continue
                    RespondentCategory.objects.create(
                        survey=survey,
                        name=dim["name"],
                        label=dim.get("label", ""),
                        allowed_values=dim.get("allowed_values", []),
                        free_text=bool(dim.get("free_text", False)),
                        resolution_source=dim.get(
                            "resolution_source",
                            RespondentCategory.ResolutionSource.TOKEN,
                        ),
                        profile_field=dim.get("profile_field", ""),
                        order=i + 1,
                    )
                rules_list = categories_group_rules.get(new_group.name, [])
                if rules_list:
                    rules: dict[str, list[str]] = {}
                    for dim_name, val in rules_list:
                        rules.setdefault(dim_name, []).append(val)
                    new_group.required_categories = rules
                    new_group.save(update_fields=["required_categories"])

            # Increment import count
            template.increment_import_count()

            messages.success(
                request,
                f"Template '{template.name}' imported successfully!",
            )
            return redirect("surveys:group_builder", slug=slug, gid=new_group.pk)

        except Exception as e:
            messages.error(request, f"Error importing template: {str(e)}")
            return redirect(
                "surveys:published_template_detail", template_id=template_id
            )

    return render(
        request,
        "surveys/published_template_import.html",
        {
            "template": template,
            "survey": survey,
        },
    )


@login_required
def published_template_delete(request, template_id):
    """Soft delete a published template."""
    from .permissions import require_can_delete_published_template

    template = get_object_or_404(PublishedQuestionGroup, pk=template_id)
    require_can_delete_published_template(request.user, template)

    if request.method == "POST":
        # Soft delete
        template.status = PublishedQuestionGroup.Status.DELETED
        template.save(update_fields=["status"])

        messages.success(request, f"Template '{template.name}' deleted successfully.")
        return redirect("surveys:published_templates_list")

    return render(
        request,
        "surveys/published_template_delete.html",
        {
            "template": template,
        },
    )


def _export_question_group_to_markdown(group: QuestionGroup, survey: Survey) -> str:
    """Export a single QuestionGroup to markdown format with attribution."""
    lines = []

    # Add attribution as HTML comment if it exists
    if hasattr(group, "attribution") and group.attribution:
        import json

        attribution = group.attribution
        # Human-readable line
        parts = []
        if "authors" in attribution and attribution["authors"]:
            authors = attribution["authors"]
            if len(authors) == 1:
                parts.append(authors[0].get("name", ""))
            elif len(authors) > 1:
                parts.append(f"{authors[0].get('name', '')} et al.")
        if "year" in attribution:
            parts.append(f"({attribution['year']})")
        if "pmid" in attribution:
            parts.append(f"PMID: {attribution['pmid']}")

        human_line = ", ".join(p for p in parts if p)

        # Add comment
        if human_line:
            lines.append(f"<!-- Attribution: {human_line}")
            lines.append(f"     {json.dumps(attribution)} -->")
            lines.append("")

    # Add group heading
    group_ref = group.name.lower().replace(" ", "-")
    lines.append(f"# {group.name} {{{group_ref}}}")
    if group.description:
        lines.append(group.description)
    lines.append("")

    # Get questions for this group
    questions = SurveyQuestion.objects.filter(survey=survey, group=group).order_by(
        "order"
    )

    # Add questions
    for question in questions:
        # Grid rows export as ### lines under their parent grid — never
        # as top-level questions.
        if question.parent_id is not None:
            continue
        required = "*" if question.required else ""
        question_ref = question.text.lower()[:30].replace(" ", "-").strip("-")
        lines.append(f"## {question.text}{required} {{{question_ref}}}")

        # Determine the export type name
        export_type = question.type

        # Handle special cases where DB type differs from markdown type
        if question.type == "text" and question.options:
            # Check if it's text number/date/time
            if isinstance(question.options, list) and len(question.options) > 0:
                first_option = question.options[0]
                if (
                    isinstance(first_option, dict)
                    and first_option.get("type") == "text"
                ):
                    fmt = first_option.get("format")
                    export_type = {
                        "number": "text number",
                        "date": "text date",
                        "time": "text time",
                        "datetime": "text datetime",
                    }.get(fmt, export_type)
        elif question.type == "likert" and question.options:
            # Check if it's categories or number
            if isinstance(question.options, list) and len(question.options) > 0:
                first_option = question.options[0]
                if isinstance(first_option, str):
                    # Builder slider-mode shape: plain category labels.
                    export_type = "likert categories"
                elif first_option.get("type") == "categories":
                    export_type = "likert categories"
                elif first_option.get("type") in ["number", "number-scale"]:
                    export_type = "likert number"
        elif question.type == "grid" and isinstance(question.options, dict):
            # Grid: export the full scale so the round-trip keeps it.
            grid_scale = (question.options or {}).get("scale") or {}
            export_type = (
                "grid likert categories"
                if grid_scale.get("type") == "categories"
                else "grid likert number"
            )

        # Question type
        lines.append(f"({export_type})")

        # Optional min/max range for date/time/datetime text questions
        if (
            question.type == "text"
            and isinstance(question.options, list)
            and question.options
        ):
            first_option = question.options[0]
            if isinstance(first_option, dict) and first_option.get("format") in (
                "date",
                "time",
                "datetime",
            ):
                if first_option.get("min"):
                    lines.append(f"min: {first_option['min']}")
                if first_option.get("max"):
                    lines.append(f"max: {first_option['max']}")

        # Content block: emit heading/subtitle/render_once config, links, then body.
        # The body is multiline Markdown; a blank line separates config from body.
        if question.type == "content_block" and isinstance(question.options, dict):
            opts = question.options or {}
            heading = opts.get("heading", "")
            if heading:
                lines.append(f"heading: {heading}")
            subtitle = opts.get("subtitle", "")
            if subtitle:
                lines.append(f"subtitle: {subtitle}")
            render_once = opts.get("render_once", True)
            if render_once is False:
                lines.append("render_once: false")
            for link in opts.get("links", []):
                label = link.get("label", "")
                url = link.get("url", "")
                if label and url:
                    lines.append(f"link: {label}|{url}")
                elif url:
                    lines.append(f"link: {url}")
            body = opts.get("body_md", "")
            if body:
                lines.append("")  # blank line starts the body
                lines.extend(body.splitlines())

        # Handle likert type (which can be categories or number)
        if question.type == "likert" and question.options:
            # Check if it's categories or number type
            if isinstance(question.options, list) and len(question.options) > 0:
                first_option = question.options[0]
                if isinstance(first_option, str):
                    # Builder slider-mode shape: a plain list of category
                    # labels. Emit them as `-` lines so the outline keeps
                    # `likert categories` on re-import.
                    for label in question.options:
                        lines.append(f"- {label}")
                elif (
                    first_option.get("type") == "categories"
                    and "labels" in first_option
                ):
                    # Likert categories - export as list
                    for label in first_option["labels"]:
                        lines.append(f"- {label}")
                    render_val = first_option.get("render")
                    if render_val:
                        lines.append(f"render: {render_val}")
                elif first_option.get("type") in ["number", "number-scale"]:
                    # Likert number - export min/max/labels
                    min_val = first_option.get("min")
                    max_val = first_option.get("max")
                    left_label = first_option.get("left_label", "") or first_option.get(
                        "left", ""
                    )
                    right_label = first_option.get(
                        "right_label", ""
                    ) or first_option.get("right", "")
                    if min_val is not None:
                        lines.append(f"min: {min_val}")
                    if max_val is not None:
                        lines.append(f"max: {max_val}")
                    if left_label:
                        lines.append(f"left: {left_label}")
                    if right_label:
                        lines.append(f"right: {right_label}")
                    render_val = first_option.get("render")
                    if render_val:
                        lines.append(f"render: {render_val}")

        # Options for question types that need them
        elif question.type in [
            "mc_single",
            "mc_multi",
            "dropdown",
            "orderable",
            "yesno",
            "image",
            "likert categories",
        ]:
            if question.options:
                for option in question.options:
                    if (
                        isinstance(option, dict)
                        and option.get("type") == "question_followup"
                    ):
                        # Question-level follow-up marker; not an option
                        continue
                    # Options can have 'text', 'label', or 'value' keys
                    if isinstance(option, dict):
                        option_text = (
                            option.get("text")
                            or option.get("label")
                            or option.get("value", "")
                        )
                    else:
                        # Option is a plain string
                        option_text = str(option)
                    lines.append(f"- {option_text}")
                    # Check for follow-up text (both stored shapes — see
                    # _option_followup_label).
                    followup_label = _option_followup_label(option)
                    if followup_label:
                        lines.append(f"  + {followup_label}")

        # Likert number settings
        elif question.type == "likert number":
            if question.options:
                min_val = question.options.get("min")
                max_val = question.options.get("max")
                left_label = question.options.get("left_label", "")
                right_label = question.options.get("right_label", "")

                if min_val is not None:
                    lines.append(f"min: {min_val}")
                if max_val is not None:
                    lines.append(f"max: {max_val}")
                if left_label:
                    lines.append(f"left: {left_label}")
                if right_label:
                    lines.append(f"right: {right_label}")
                render_val = question.options.get("render")
                if render_val:
                    lines.append(f"render: {render_val}")

        # Grid of sub-questions: emit the shared scale, then the rows as
        # ### headings (see docs/import.md §Grid of sub-questions).
        if question.type == "grid" and isinstance(question.options, dict):
            grid_scale = (question.options or {}).get("scale") or {}
            if grid_scale.get("type") == "categories":
                for label in grid_scale.get("labels", []):
                    lines.append(f"- {label}")
            elif grid_scale.get("type") == "number-scale":
                if grid_scale.get("min") is not None:
                    lines.append(f"min: {grid_scale['min']}")
                if grid_scale.get("max") is not None:
                    lines.append(f"max: {grid_scale['max']}")
                if grid_scale.get("left"):
                    lines.append(f"left: {grid_scale['left']}")
                if grid_scale.get("right"):
                    lines.append(f"right: {grid_scale['right']}")
            if grid_scale.get("na_label"):
                lines.append(f"na: {grid_scale['na_label']}")
            for row in question.subquestions.order_by("order", "id"):
                row_required = "*" if row.required else ""
                lines.append(f"### {row.text}{row_required}")

        # Branching rules
        conditions = SurveyQuestionCondition.objects.filter(question=question)
        for condition in conditions:
            operator = condition.operator
            value = condition.value or ""
            if condition.target_question:
                target_ref = (
                    condition.target_question.text.lower()[:30]
                    .replace(" ", "-")
                    .strip("-")
                )
                lines.append(f"? when {operator} {value} -> {{{target_ref}}}")

        lines.append("")

    return "\n".join(lines)


@login_required
def branching_data_api(request: HttpRequest, slug: str) -> JsonResponse:
    """
    API endpoint to provide branching visualization data.
    Returns all questions and their conditions for the survey.
    """
    survey = get_object_or_404(Survey, slug=slug)
    require_can_view(request.user, survey)

    # Get all questions ordered properly
    questions_qs = survey.questions.select_related("group").prefetch_related(
        "conditions", "conditions__target_question", "conditions__target_group"
    )
    ordered_questions = _order_questions_by_group(survey, list(questions_qs))

    # Get repeat information for groups
    group_repeat_map: dict[int, list[CollectionDefinition]] = {}
    for item in CollectionItem.objects.select_related("collection", "group").filter(
        collection__survey=survey, group__isnull=False
    ):
        group_repeat_map.setdefault(item.group_id, []).append(item.collection)

    # Build group repeat info with max counts
    group_repeats: dict[str, dict] = {}
    for group_id, collections in group_repeat_map.items():
        max_counts = []
        for c in collections:
            if c.max_count and int(c.max_count) > 0:
                max_counts.append(int(c.max_count))

        if max_counts:
            # Use the first max_count if there are multiple collections
            group_repeats[str(group_id)] = {"is_repeated": True, "count": max_counts[0]}
        else:
            group_repeats[str(group_id)] = {
                "is_repeated": True,
                "count": None,  # Unlimited
            }

    questions_data = []
    conditions_data = {}

    for index, q in enumerate(ordered_questions):
        # Truncate text for display, but keep full text for tooltips
        display_text = q.text
        if len(display_text) > 50:
            display_text = display_text[:47] + "..."

        question_data = {
            "id": str(q.id),
            "text": display_text,
            "full_text": q.text,  # Full question text for hover tooltip
            "type": q.type,
            "order": index,
            "group_name": q.group.name if q.group else None,
            "group_id": str(q.group.id) if q.group else None,
        }
        questions_data.append(question_data)

        # Get conditions for this question
        conditions = list(q.conditions.all())
        if conditions:
            conditions_data[str(q.id)] = []
            for cond in conditions:
                # Build human-readable summary of condition using plain words
                summary_parts = []
                if cond.operator and cond.value:
                    op_display = {
                        "eq": "equals",
                        "neq": "not equal to",
                        "gt": "greater than",
                        "gte": "at least",
                        "lt": "less than",
                        "lte": "at most",
                        "contains": "contains",
                        "not_contains": "does not contain",
                        "exists": "has a value",
                        "not_exists": "is empty",
                    }.get(cond.operator, cond.operator)
                    summary_parts.append(f"{op_display} {cond.value}")
                elif cond.operator in ("exists", "not_exists"):
                    # These operators don't need a value
                    op_display = (
                        "has a value" if cond.operator == "exists" else "is empty"
                    )
                    summary_parts.append(op_display)
                elif cond.description:
                    summary_parts.append(cond.description)

                summary = " ".join(summary_parts) if summary_parts else ""

                cond_data = {
                    "operator": cond.operator,
                    "value": cond.value or "",
                    "action": cond.action,
                    "target_question": (
                        str(cond.target_question.id) if cond.target_question else None
                    ),
                    "target_group": (
                        str(cond.target_group.id) if cond.target_group else None
                    ),
                    "target_group_name": (
                        cond.target_group.name if cond.target_group else None
                    ),
                    "description": cond.description or "",
                    "summary": summary,  # Human-readable condition for branch label
                }
                # Resolve section target to its first question for the
                # visualiser (same as _build_branching_config).
                if cond.target_group_id is not None and not cond.target_question_id:
                    resolved = _resolve_section_target_question(
                        survey, cond.target_group
                    )
                    if resolved is not None:
                        cond_data["target_question"] = str(resolved.id)
                conditions_data[str(q.id)].append(cond_data)

    return JsonResponse(
        {
            "questions": questions_data,
            "conditions": conditions_data,
            "group_repeats": group_repeats,
        }
    )


# ============================================================================
# SUPERUSER RECOVERY DASHBOARD VIEWS
# Platform-level key recovery console for superusers only.
# Rate limited: 5 actions/hour for sensitive operations.
# ============================================================================


def superuser_required(view_func):
    """
    Decorator that requires the user to be a superuser.
    Returns 403 Forbidden for non-superusers.
    """
    from functools import wraps

    @wraps(view_func)
    def _wrapped_view(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("account_login")
        if not request.user.is_superuser:
            raise PermissionDenied("This page is restricted to platform superusers.")
        return view_func(request, *args, **kwargs)

    return _wrapped_view


@login_required
@superuser_required
@ratelimit(key="user", rate="30/h", block=True)
def recovery_dashboard(request: HttpRequest) -> HttpResponse:
    """
    Platform Recovery Console for superusers.

    Shows ALL recovery requests across ALL organizations.
    Superusers can:
    - View all pending recovery requests
    - Approve/reject requests (as emergency override)
    - Execute recoveries
    - Enter keys/passphrases for emergency recovery

    Rate limited: 30 views/hour to prevent abuse.
    """
    # Superuser sees ALL recovery requests
    recovery_requests = RecoveryRequest.objects.select_related(
        "user",
        "survey",
        "survey__organization",
        "primary_approver",
        "secondary_approver",
    ).order_by("-submitted_at")

    # Apply filter
    filter_param = request.GET.get("filter", "all")
    if filter_param == "pending":
        recovery_requests = recovery_requests.filter(
            status__in=[
                RecoveryRequest.Status.PENDING_VERIFICATION,
                RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
            ]
        )
    elif filter_param == "approval":
        recovery_requests = recovery_requests.filter(
            status__in=[
                RecoveryRequest.Status.AWAITING_PRIMARY,
                RecoveryRequest.Status.AWAITING_SECONDARY,
            ]
        )
    elif filter_param == "delay":
        recovery_requests = recovery_requests.filter(
            status=RecoveryRequest.Status.IN_TIME_DELAY
        )
    elif filter_param == "ready":
        recovery_requests = recovery_requests.filter(
            status=RecoveryRequest.Status.READY_FOR_EXECUTION
        )
    elif filter_param == "completed":
        recovery_requests = recovery_requests.filter(
            status__in=[
                RecoveryRequest.Status.COMPLETED,
                RecoveryRequest.Status.REJECTED,
                RecoveryRequest.Status.CANCELLED,
            ]
        )

    # Calculate stats across ALL requests
    all_requests = RecoveryRequest.objects.all()
    stats = {
        "total": all_requests.count(),
        "pending": all_requests.filter(
            status__in=[
                RecoveryRequest.Status.PENDING_VERIFICATION,
                RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
            ]
        ).count(),
        "awaiting_approval": all_requests.filter(
            status__in=[
                RecoveryRequest.Status.AWAITING_PRIMARY,
                RecoveryRequest.Status.AWAITING_SECONDARY,
            ]
        ).count(),
        "in_delay": all_requests.filter(
            status=RecoveryRequest.Status.IN_TIME_DELAY
        ).count(),
        "ready": all_requests.filter(
            status=RecoveryRequest.Status.READY_FOR_EXECUTION
        ).count(),
        "completed": all_requests.filter(
            status=RecoveryRequest.Status.COMPLETED
        ).count(),
    }

    # Statuses that can be rejected
    rejectable_statuses = [
        RecoveryRequest.Status.PENDING_VERIFICATION,
        RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
        RecoveryRequest.Status.AWAITING_PRIMARY,
        RecoveryRequest.Status.AWAITING_SECONDARY,
    ]

    context = {
        "is_superuser": True,
        "recovery_requests": recovery_requests,
        "stats": stats,
        "filter": filter_param,
        "can_approve_primary": True,  # Superusers can do anything
        "can_approve_secondary": True,
        "can_emergency_override": True,  # Superuser special
        "rejectable_statuses": rejectable_statuses,
        "user": request.user,
    }
    return render(request, "surveys/recovery_dashboard.html", context)


@login_required
@superuser_required
@ratelimit(key="user", rate="30/h", block=True)
def recovery_detail(request: HttpRequest, request_id: str) -> HttpResponse:
    """
    Detailed view of a single recovery request for superusers.
    """
    recovery_request = get_object_or_404(
        RecoveryRequest.objects.select_related(
            "user",
            "survey",
            "survey__organization",
            "primary_approver",
            "secondary_approver",
            "rejected_by",
            "cancelled_by",
            "executed_by",
        ),
        id=request_id,
    )

    # Get identity verifications
    identity_verifications = recovery_request.identity_verifications.all().order_by(
        "verification_type"
    )

    # Get audit entries
    audit_entries = recovery_request.audit_entries.all().order_by("-timestamp")[:50]

    # Statuses that can be rejected
    rejectable_statuses = [
        RecoveryRequest.Status.PENDING_VERIFICATION,
        RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
        RecoveryRequest.Status.AWAITING_PRIMARY,
        RecoveryRequest.Status.AWAITING_SECONDARY,
    ]

    context = {
        "recovery_request": recovery_request,
        "identity_verifications": identity_verifications,
        "audit_entries": audit_entries,
        "can_approve_primary": True,
        "can_approve_secondary": True,
        "can_emergency_override": True,
        "rejectable_statuses": rejectable_statuses,
        "user": request.user,
        "is_superuser": True,
    }
    return render(request, "surveys/recovery_detail.html", context)


@login_required
@superuser_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def recovery_approve_primary(request: HttpRequest, request_id: str) -> HttpResponse:
    """
    Approve a recovery request as primary approver (superuser override).

    Rate limited: 5 approvals/hour.
    """
    recovery_request = get_object_or_404(RecoveryRequest, id=request_id)

    # Cannot approve your own request
    if recovery_request.user == request.user:
        messages.error(request, "You cannot approve your own recovery request.")
        return redirect("surveys:recovery_detail", request_id=request_id)

    # Check status
    if recovery_request.status != RecoveryRequest.Status.AWAITING_PRIMARY:
        messages.error(request, "This request is not awaiting primary approval.")
        return redirect("surveys:recovery_detail", request_id=request_id)

    try:
        recovery_request.approve_primary(
            admin=request.user,
            reason=f"Superuser override approval via Platform Recovery Console by {request.user.email}",
        )

        # Log superuser action
        logger.warning(
            f"SUPERUSER ACTION: {request.user.email} approved primary for recovery request "
            f"{recovery_request.request_code} (survey: {recovery_request.survey.slug})"
        )

        messages.success(
            request, "Primary approval granted successfully (superuser override)."
        )
    except Exception as e:
        messages.error(request, f"Error approving request: {e}")

    return redirect("surveys:recovery_detail", request_id=request_id)


@login_required
@superuser_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def recovery_approve_secondary(request: HttpRequest, request_id: str) -> HttpResponse:
    """
    Approve a recovery request as secondary approver (superuser override).

    Rate limited: 5 approvals/hour.
    """
    recovery_request = get_object_or_404(RecoveryRequest, id=request_id)

    # Cannot approve your own request
    if recovery_request.user == request.user:
        messages.error(request, "You cannot approve your own recovery request.")
        return redirect("surveys:recovery_detail", request_id=request_id)

    # Note: superusers CAN be both primary and secondary in emergency scenarios
    # This is intentional - sometimes there's only one superuser available

    # Check status
    if recovery_request.status != RecoveryRequest.Status.AWAITING_SECONDARY:
        messages.error(request, "This request is not awaiting secondary approval.")
        return redirect("surveys:recovery_detail", request_id=request_id)

    try:
        recovery_request.approve_secondary(
            admin=request.user,
            reason=f"Superuser override approval via Platform Recovery Console by {request.user.email}",
        )

        # Log superuser action
        logger.warning(
            f"SUPERUSER ACTION: {request.user.email} approved secondary for recovery request "
            f"{recovery_request.request_code} (survey: {recovery_request.survey.slug})"
        )

        messages.success(
            request,
            f"Secondary approval granted (superuser override). Time delay of {recovery_request.time_delay_hours} hours has started.",
        )
    except Exception as e:
        messages.error(request, f"Error approving request: {e}")

    return redirect("surveys:recovery_detail", request_id=request_id)


@login_required
@superuser_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def recovery_reject(request: HttpRequest, request_id: str) -> HttpResponse:
    """
    Reject a recovery request (superuser).

    Rate limited: 5 rejections/hour.
    """
    recovery_request = get_object_or_404(RecoveryRequest, id=request_id)

    # Check status
    rejectable_statuses = [
        RecoveryRequest.Status.PENDING_VERIFICATION,
        RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
        RecoveryRequest.Status.AWAITING_PRIMARY,
        RecoveryRequest.Status.AWAITING_SECONDARY,
    ]

    if recovery_request.status not in rejectable_statuses:
        messages.error(request, "This request cannot be rejected in its current state.")
        return redirect("surveys:recovery_detail", request_id=request_id)

    reason = request.POST.get(
        "reason", "Rejected via Platform Recovery Console (superuser)"
    )

    try:
        recovery_request.reject(admin=request.user, reason=reason)

        # Log superuser action
        logger.warning(
            f"SUPERUSER ACTION: {request.user.email} rejected recovery request "
            f"{recovery_request.request_code} (survey: {recovery_request.survey.slug}). Reason: {reason}"
        )

        messages.success(request, "Recovery request has been rejected.")
    except Exception as e:
        messages.error(request, f"Error rejecting request: {e}")

    return redirect("surveys:recovery_detail", request_id=request_id)


# =============================================================================
# ADMIN RECOVERY DASHBOARD (Organization/Team Admins)
# =============================================================================


def get_admin_context(request: HttpRequest) -> dict:
    """
    Determine the admin context (org or team) from request parameters.

    Returns context dict with:
    - context_type: 'organization' or 'team'
    - organization/team: the relevant object
    - dashboard_title: appropriate title
    - tier_display/tier_badge_class: for UI display
    - can_approve_primary/secondary, can_reject: permission flags
    """
    from checktick_app.surveys.models import (
        Organization,
        OrganizationMembership,
        Team,
        TeamMembership,
    )

    org_id = request.GET.get("org")
    team_id = request.GET.get("team")

    context = {
        "context_type": None,
        "organization": None,
        "team": None,
        "dashboard_title": "Recovery Dashboard",
        "tier_display": "Admin",
        "tier_badge_class": "badge-primary",
        "can_approve_primary": False,
        "can_approve_secondary": False,
        "can_reject": False,
        "is_admin": False,
    }

    if org_id:
        try:
            org = Organization.objects.get(id=org_id)
            # Check if user is org owner or admin
            is_owner = org.owner == request.user
            is_admin = OrganizationMembership.objects.filter(
                organization=org,
                user=request.user,
                role__in=[
                    OrganizationMembership.Role.ADMIN,
                    OrganizationMembership.Role.DATA_CUSTODIAN,
                ],
            ).exists()

            if is_owner or is_admin:
                context.update(
                    {
                        "context_type": "organization",
                        "organization": org,
                        "dashboard_title": f"{org.name} Recovery Dashboard",
                        "tier_display": "Organisation Admin",
                        "tier_badge_class": "badge-secondary",
                        "can_approve_primary": True,
                        "can_approve_secondary": True,
                        "can_reject": True,
                        "is_admin": True,
                    }
                )
        except Organization.DoesNotExist:
            pass

    elif team_id:
        try:
            team = Team.objects.get(id=team_id)
            # Check if user is team owner or admin
            is_owner = team.owner == request.user
            is_admin = TeamMembership.objects.filter(
                team=team,
                user=request.user,
                role=TeamMembership.Role.ADMIN,
            ).exists()

            if is_owner or is_admin:
                # Determine if this is a standalone team or org-hosted
                if team.organization:
                    tier_display = "Team Admin"
                    tier_badge_class = "badge-accent"
                else:
                    tier_display = "Team Owner"
                    tier_badge_class = "badge-primary"

                context.update(
                    {
                        "context_type": "team",
                        "team": team,
                        "dashboard_title": f"{team.name} Recovery Dashboard",
                        "tier_display": tier_display,
                        "tier_badge_class": tier_badge_class,
                        "can_approve_primary": True,
                        "can_approve_secondary": True,
                        "can_reject": True,
                        "is_admin": True,
                    }
                )
        except Team.DoesNotExist:
            pass

    return context


def get_scoped_recovery_requests(context: dict):
    """Get recovery requests scoped to the admin's org/team."""
    from checktick_app.surveys.models import RecoveryRequest

    if context["context_type"] == "organization":
        org = context["organization"]
        # Get all surveys belonging to this org
        return RecoveryRequest.objects.filter(survey__organization=org).select_related(
            "user", "survey", "primary_approver", "secondary_approver"
        )

    elif context["context_type"] == "team":
        team = context["team"]
        # Get all surveys belonging to this team
        return RecoveryRequest.objects.filter(survey__team=team).select_related(
            "user", "survey", "primary_approver", "secondary_approver"
        )

    return RecoveryRequest.objects.none()


@login_required
@ratelimit(key="user", rate="20/h", block=True)
def admin_recovery_dashboard(request: HttpRequest) -> HttpResponse:
    """
    Recovery dashboard for organization/team admins.

    Scopes requests to the admin's org or team.
    Rate limited: 20 requests/hour.
    """
    context = get_admin_context(request)

    if not context["is_admin"]:
        messages.error(
            request, "You do not have permission to access recovery management."
        )
        return redirect("surveys:list")

    # Get scoped requests
    requests_qs = get_scoped_recovery_requests(context)

    # Calculate stats
    stats = {
        "total": requests_qs.count(),
        "pending": requests_qs.filter(
            status__in=[
                RecoveryRequest.Status.PENDING_VERIFICATION,
                RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
                RecoveryRequest.Status.AWAITING_PRIMARY,
                RecoveryRequest.Status.AWAITING_SECONDARY,
            ]
        ).count(),
        "in_delay": requests_qs.filter(
            status=RecoveryRequest.Status.IN_TIME_DELAY
        ).count(),
        "completed": requests_qs.filter(
            status=RecoveryRequest.Status.COMPLETED
        ).count(),
        "rejected": requests_qs.filter(status=RecoveryRequest.Status.REJECTED).count(),
    }

    # Apply filter
    filter_param = request.GET.get("filter", "all")
    if filter_param == "pending":
        requests_qs = requests_qs.filter(
            status__in=[
                RecoveryRequest.Status.PENDING_VERIFICATION,
                RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
                RecoveryRequest.Status.AWAITING_PRIMARY,
                RecoveryRequest.Status.AWAITING_SECONDARY,
            ]
        )
    elif filter_param == "approved":
        requests_qs = requests_qs.filter(
            status__in=[
                RecoveryRequest.Status.IN_TIME_DELAY,
                RecoveryRequest.Status.READY_FOR_EXECUTION,
            ]
        )
    elif filter_param == "completed":
        requests_qs = requests_qs.filter(status=RecoveryRequest.Status.COMPLETED)
    elif filter_param == "rejected":
        requests_qs = requests_qs.filter(
            status__in=[
                RecoveryRequest.Status.REJECTED,
                RecoveryRequest.Status.CANCELLED,
            ]
        )

    requests_qs = requests_qs.order_by("-submitted_at")

    context.update(
        {
            "requests": requests_qs,
            "stats": stats,
            "filter": filter_param,
            "user": request.user,
        }
    )

    return render(request, "surveys/admin_recovery_dashboard.html", context)


@login_required
@ratelimit(key="user", rate="20/h", block=True)
def admin_recovery_detail(request: HttpRequest, request_id: str) -> HttpResponse:
    """
    Recovery request detail view for organization/team admins.

    Rate limited: 20 requests/hour.
    """
    context = get_admin_context(request)

    if not context["is_admin"]:
        messages.error(request, "You do not have permission to view this request.")
        return redirect("surveys:list")

    recovery_request = get_object_or_404(RecoveryRequest, id=request_id)

    # Verify the request belongs to admin's scope
    scoped_requests = get_scoped_recovery_requests(context)
    if not scoped_requests.filter(id=request_id).exists():
        messages.error(
            request, "This recovery request is not within your administrative scope."
        )
        return redirect("surveys:admin_recovery_dashboard")

    # Get verifications and audit entries
    verifications = recovery_request.identity_verifications.all()
    audit_entries = recovery_request.audit_entries.order_by("-timestamp")[:20]

    # Determine if user can take action
    can_take_action = recovery_request.status in [
        RecoveryRequest.Status.AWAITING_PRIMARY,
        RecoveryRequest.Status.AWAITING_SECONDARY,
        RecoveryRequest.Status.PENDING_VERIFICATION,
        RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
    ]

    context.update(
        {
            "request_obj": recovery_request,
            "verifications": verifications,
            "audit_entries": audit_entries,
            "can_take_action": can_take_action,
            "user": request.user,
        }
    )

    return render(request, "surveys/admin_recovery_detail.html", context)


@login_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def admin_recovery_approve_primary(
    request: HttpRequest, request_id: str
) -> HttpResponse:
    """
    Approve a recovery request as primary approver (org/team admin).

    Rate limited: 5 approvals/hour.
    """
    context = get_admin_context(request)

    if not context["is_admin"] or not context["can_approve_primary"]:
        return HttpResponseForbidden("Permission denied")

    recovery_request = get_object_or_404(RecoveryRequest, id=request_id)

    # Verify scope
    scoped_requests = get_scoped_recovery_requests(context)
    if not scoped_requests.filter(id=request_id).exists():
        return HttpResponseForbidden("Request not in your scope")

    # Cannot approve your own request
    if recovery_request.user == request.user:
        messages.error(request, "You cannot approve your own recovery request.")
        return redirect("surveys:admin_recovery_detail", request_id=request_id)

    if recovery_request.status != RecoveryRequest.Status.AWAITING_PRIMARY:
        messages.error(request, "This request is not awaiting primary approval.")
        return redirect("surveys:admin_recovery_detail", request_id=request_id)

    try:
        context_type = context["context_type"]
        context_name = (
            context["organization"].name
            if context_type == "organization"
            else context["team"].name
        )

        recovery_request.approve_primary(
            admin=request.user,
            reason=f"Approved via {context_type.title()} Recovery Dashboard ({context_name}) by {request.user.email}",
        )

        logger.info(
            f"ADMIN ACTION: {request.user.email} approved primary for recovery request "
            f"{recovery_request.request_code} ({context_type}: {context_name})"
        )

        messages.success(
            request,
            "Primary approval granted. Awaiting secondary approval from another administrator.",
        )
    except Exception as e:
        messages.error(request, f"Error approving request: {e}")

    # Redirect with context preserved
    redirect_url = reverse(
        "surveys:admin_recovery_detail", kwargs={"request_id": request_id}
    )
    if context["context_type"] == "organization":
        redirect_url += f"?org={context['organization'].id}"
    elif context["context_type"] == "team":
        redirect_url += f"?team={context['team'].id}"

    return redirect(redirect_url)


@login_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def admin_recovery_approve_secondary(
    request: HttpRequest, request_id: str
) -> HttpResponse:
    """
    Approve a recovery request as secondary approver (org/team admin).

    Rate limited: 5 approvals/hour.
    """
    context = get_admin_context(request)

    if not context["is_admin"] or not context["can_approve_secondary"]:
        return HttpResponseForbidden("Permission denied")

    recovery_request = get_object_or_404(RecoveryRequest, id=request_id)

    # Verify scope
    scoped_requests = get_scoped_recovery_requests(context)
    if not scoped_requests.filter(id=request_id).exists():
        return HttpResponseForbidden("Request not in your scope")

    # Cannot approve your own request
    if recovery_request.user == request.user:
        messages.error(request, "You cannot approve your own recovery request.")
        return redirect("surveys:admin_recovery_detail", request_id=request_id)

    # Cannot be same person as primary approver
    if recovery_request.primary_approver == request.user:
        messages.error(
            request, "Secondary approver must be different from primary approver."
        )
        return redirect("surveys:admin_recovery_detail", request_id=request_id)

    if recovery_request.status != RecoveryRequest.Status.AWAITING_SECONDARY:
        messages.error(request, "This request is not awaiting secondary approval.")
        return redirect("surveys:admin_recovery_detail", request_id=request_id)

    try:
        context_type = context["context_type"]
        context_name = (
            context["organization"].name
            if context_type == "organization"
            else context["team"].name
        )

        recovery_request.approve_secondary(
            admin=request.user,
            reason=f"Approved via {context_type.title()} Recovery Dashboard ({context_name}) by {request.user.email}",
        )

        logger.info(
            f"ADMIN ACTION: {request.user.email} approved secondary for recovery request "
            f"{recovery_request.request_code} ({context_type}: {context_name})"
        )

        messages.success(
            request,
            f"Secondary approval granted. Time delay of {recovery_request.time_delay_hours} hours has started.",
        )
    except Exception as e:
        messages.error(request, f"Error approving request: {e}")

    # Redirect with context preserved
    redirect_url = reverse(
        "surveys:admin_recovery_detail", kwargs={"request_id": request_id}
    )
    if context["context_type"] == "organization":
        redirect_url += f"?org={context['organization'].id}"
    elif context["context_type"] == "team":
        redirect_url += f"?team={context['team'].id}"

    return redirect(redirect_url)


@login_required
@require_http_methods(["POST"])
@ratelimit(key="user", rate="5/h", block=True)
def admin_recovery_reject(request: HttpRequest, request_id: str) -> HttpResponse:
    """
    Reject a recovery request (org/team admin).

    Rate limited: 5 rejections/hour.
    """
    context = get_admin_context(request)

    if not context["is_admin"] or not context["can_reject"]:
        return HttpResponseForbidden("Permission denied")

    recovery_request = get_object_or_404(RecoveryRequest, id=request_id)

    # Verify scope
    scoped_requests = get_scoped_recovery_requests(context)
    if not scoped_requests.filter(id=request_id).exists():
        return HttpResponseForbidden("Request not in your scope")

    rejectable_statuses = [
        RecoveryRequest.Status.PENDING_VERIFICATION,
        RecoveryRequest.Status.VERIFICATION_IN_PROGRESS,
        RecoveryRequest.Status.AWAITING_PRIMARY,
        RecoveryRequest.Status.AWAITING_SECONDARY,
    ]

    if recovery_request.status not in rejectable_statuses:
        messages.error(request, "This request cannot be rejected in its current state.")
        return redirect("surveys:admin_recovery_detail", request_id=request_id)

    reason = request.POST.get("reason", "Rejected by administrator")

    try:
        context_type = context["context_type"]
        context_name = (
            context["organization"].name
            if context_type == "organization"
            else context["team"].name
        )

        recovery_request.reject(admin=request.user, reason=reason)

        logger.info(
            f"ADMIN ACTION: {request.user.email} rejected recovery request "
            f"{recovery_request.request_code} ({context_type}: {context_name}). Reason: {reason}"
        )

        messages.success(request, "Recovery request has been rejected.")
    except Exception as e:
        messages.error(request, f"Error rejecting request: {e}")

    # Redirect to dashboard with context
    redirect_url = reverse("surveys:admin_recovery_dashboard")
    if context["context_type"] == "organization":
        redirect_url += f"?org={context['organization'].id}"
    elif context["context_type"] == "team":
        redirect_url += f"?team={context['team'].id}"

    return redirect(redirect_url)


@require_http_methods(["POST"])
@ratelimit(key="ip", rate="30/m", block=True)
def validate_nhs_number(request: HttpRequest) -> HttpResponse:
    """
    HTMX endpoint to validate and format an NHS number.
    Returns the formatted number with validation status.
    Rate limited to 30 requests per minute per IP.
    """
    from nhs_number import is_valid, standardise_format

    value = request.POST.get("nhs_number", "").strip()

    # Remove any existing spaces/formatting
    digits_only = "".join(c for c in value if c.isdigit())

    if not digits_only:
        # Empty input - return empty input field
        return HttpResponse(
            '<label class="input input-bordered input-sm flex items-center gap-1.5">'
            '<span class="sr-only">NHS number</span>'
            '<input type="text" name="nhs_number" '
            'class="grow min-w-0 bg-transparent outline-none border-0" '
            'placeholder="NHS number" '
            'aria-label="NHS number" '
            'hx-post="/surveys/validate/nhs-number/" '
            'hx-trigger="blur, keyup changed delay:500ms" '
            'hx-target="closest label" '
            'hx-swap="outerHTML" />'
            '<svg class="w-4 h-4 opacity-50 shrink-0" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            '<g stroke-linejoin="round" stroke-linecap="round" stroke-width="2.5" fill="none" stroke="currentColor">'
            '<path d="M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z"></path>'
            '<circle cx="16.5" cy="7.5" r=".5" fill="currentColor"></circle>'
            "</g></svg>"
            "</label>"
        )

    # Validate using the nhs-number package
    try:
        normalised = standardise_format(digits_only)
        valid = is_valid(normalised)
    except Exception:
        valid = False

    # Format as 3 3 4 pattern
    if len(digits_only) == 10:
        formatted = f"{digits_only[:3]} {digits_only[3:6]} {digits_only[6:]}"
    else:
        formatted = digits_only

    if valid:
        # Valid NHS number - green border, checkmark
        return HttpResponse(
            f'<label class="input input-bordered input-sm flex items-center gap-1.5 input-success">'
            f'<span class="sr-only">NHS number - valid</span>'
            f'<input type="text" name="nhs_number" value="{formatted}" '
            f'class="grow min-w-0 bg-transparent outline-none border-0" '
            f'placeholder="NHS number" '
            f'aria-label="NHS number, valid" '
            f'aria-invalid="false" '
            f'hx-post="/surveys/validate/nhs-number/" '
            f'hx-trigger="blur, keyup changed delay:500ms" '
            f'hx-target="closest label" '
            f'hx-swap="outerHTML" />'
            f'<svg class="w-4 h-4 text-success" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" '
            f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
            f'<polyline points="20 6 9 17 4 12"></polyline></svg>'
            f'<span role="status" class="sr-only">NHS number is valid</span>'
            f"</label>"
        )
    else:
        # Invalid NHS number - red border, X icon
        return HttpResponse(
            f'<label class="input input-bordered input-sm flex items-center gap-1.5 input-error">'
            f'<span class="sr-only">NHS number - invalid</span>'
            f'<input type="text" name="nhs_number" value="{formatted}" '
            f'class="grow min-w-0 bg-transparent outline-none border-0" '
            f'placeholder="NHS number" '
            f'aria-label="NHS number, invalid" '
            f'aria-invalid="true" '
            f'aria-describedby="nhs-error" '
            f'hx-post="/surveys/validate/nhs-number/" '
            f'hx-trigger="blur, keyup changed delay:500ms" '
            f'hx-target="closest label" '
            f'hx-swap="outerHTML" />'
            f'<svg class="w-4 h-4 text-error" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" '
            f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
            f'<line x1="18" y1="6" x2="6" y2="18"></line>'
            f'<line x1="6" y1="6" x2="18" y2="18"></line></svg>'
            f'<span id="nhs-error" role="alert" class="sr-only">Invalid NHS number. Please check and try again.</span>'
            f"</label>"
        )


def _address_lookup_context(
    prefix: str, post: QueryDict | None = None, lookup_allowed: bool = True
) -> dict[str, Any]:
    """Build template context for the address-lookup partial.

    Without ``post``, returns the pristine widget. With ``post`` (an HTMX
    "Find address" / address-select submission), runs the lookup against the
    postcode in the form and applies ``{prefix}_address_index`` to prefill the
    chosen address (a select change re-runs the same postcode lookup).

    ``lookup_allowed`` is False when the survey owner's tier does not include
    the charged OS Places lookup (free tier, or a Project pass used on a
    non-premium survey). The widget then shows the manual-entry hint; the
    address fields themselves are always editable.
    """
    prefix = (prefix or "").strip()
    if not prefix or len(prefix) > 64 or not re.fullmatch(r"[A-Za-z0-9_\-]+", prefix):
        prefix = "address"

    ctx: dict[str, Any] = {
        # The partial names inputs q_{{ qid }}_*; accept either "12" or "q_12"
        "qid": prefix[2:] if prefix.startswith("q_") else prefix,
        "configured": AddressLookupService.is_configured() and lookup_allowed,
        "addresses": [],
        "label": "Address",
    }
    if not lookup_allowed:
        ctx["lookup_unavailable_reason"] = (
            "Address lookup is not included in this survey's plan — "
            "please enter the address manually below."
        )
    if post is None:
        return ctx

    postcode = (post.get(f"{prefix}_post_code") or "").strip().upper()
    ctx["postcode_value"] = postcode

    if not ctx["configured"]:
        # Widget shows the manual-entry hint; no lookup or error needed.
        return ctx

    if not postcode:
        ctx["error"] = "Enter a postcode to find the address."
        return ctx

    result = AddressLookupService.lookup(postcode)
    if result.is_valid:
        ctx["addresses"] = result.addresses
        selected_raw = post.get(f"{prefix}_address_index", "")
        try:
            selected_index = int(selected_raw) if selected_raw != "" else None
        except (TypeError, ValueError):
            selected_index = None
        if selected_index is not None and 0 <= selected_index < len(result.addresses):
            ctx["selected_index"] = selected_index
            ctx["selected_address"] = result.addresses[selected_index]
        elif len(result.addresses) == 1:
            ctx["selected_address"] = result.addresses[0]
    else:
        ctx["error"] = result.error
    return ctx


@require_http_methods(["POST"])
@ratelimit(key="ip", rate="30/m", block=True)
def address_lookup(request: HttpRequest) -> HttpResponse:
    """HTMX endpoint: UK postcode → address prefill.

    Expects a ``prefix`` field identifying which widget submitted, so the same
    endpoint serves any number of address questions/templates on a page.
    Returns the address-lookup partial. Never logs the postcode (personal data).

    The lookup is charged per call (OS Places API), so it is gated on the
    survey owner's tier via the ``survey_slug`` hidden field the widget
    submits. Fail-closed: without an identifiable, permitted survey the
    widget falls back to manual entry.
    """
    from checktick_app.core.tier_limits import check_address_lookup_permission

    prefix = request.POST.get("prefix", "")
    lookup_allowed = False
    survey_slug = (request.POST.get("survey_slug") or "").strip()
    if survey_slug:
        survey = Survey.objects.filter(slug=survey_slug).select_related("owner").first()
        if survey is not None:
            lookup_allowed, _reason = check_address_lookup_permission(
                survey.owner, survey=survey
            )
    ctx = _address_lookup_context(prefix, request.POST, lookup_allowed=lookup_allowed)
    return render(request, "surveys/partials/address_lookup.html", ctx)


@require_http_methods(["POST"])
@ratelimit(key="ip", rate="30/m", block=True)
def validate_postcode(request: HttpRequest) -> HttpResponse:
    """
    HTMX endpoint to validate a UK postcode using the RCPCH API.
    Returns the formatted postcode with validation status.
    Rate limited to 30 requests per minute per IP.
    """
    import requests

    value = request.POST.get("post_code", "").strip().upper()

    # Remove extra spaces and normalise
    postcode = " ".join(value.split())
    # Escape for safe HTML embedding
    postcode_html = escape(postcode)

    if not postcode:
        # Empty input - return empty input field
        return HttpResponse(
            '<label class="input input-bordered input-sm flex items-center gap-1.5">'
            '<span class="sr-only">Post code</span>'
            '<input type="text" name="post_code" '
            'class="grow min-w-0 bg-transparent outline-none border-0" '
            'placeholder="Post code" '
            'aria-label="Post code" '
            'hx-post="/surveys/validate/postcode/" '
            'hx-trigger="blur, keyup changed delay:500ms" '
            'hx-target="closest label" '
            'hx-swap="outerHTML" />'
            '<svg class="w-4 h-4 opacity-50 shrink-0" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            '<g stroke-linejoin="round" stroke-linecap="round" stroke-width="2.5" fill="none" stroke="currentColor">'
            '<path d="M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z"></path>'
            '<circle cx="16.5" cy="7.5" r=".5" fill="currentColor"></circle>'
            "</g></svg>"
            "</label>"
        )

    # Check if API is configured
    api_url = settings.POSTCODES_API_URL
    api_key = settings.POSTCODES_API_KEY

    if not api_url or not api_key:
        # API not configured - return input without validation styling
        return HttpResponse(
            f'<label class="input input-bordered input-sm flex items-center gap-1.5">'
            f'<span class="sr-only">Post code</span>'
            f'<input type="text" name="post_code" value="{postcode_html}" '
            f'class="grow min-w-0 bg-transparent outline-none border-0" '
            f'placeholder="Post code" '
            f'aria-label="Post code" '
            f'hx-post="/surveys/validate/postcode/" '
            f'hx-trigger="blur, keyup changed delay:500ms" '
            f'hx-target="closest label" '
            f'hx-swap="outerHTML" />'
            f'<svg class="w-4 h-4 opacity-50 shrink-0" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            f'<g stroke-linejoin="round" stroke-linecap="round" stroke-width="2.5" fill="none" stroke="currentColor">'
            f'<path d="M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z"></path>'
            f'<circle cx="16.5" cy="7.5" r=".5" fill="currentColor"></circle>'
            f"</g></svg>"
            f"</label>"
        )

    # Validate using RCPCH Postcodes API
    try:
        # URL encode the postcode (remove spaces for API call)
        postcode_for_api = postcode.replace(" ", "")
        response = requests.get(
            f"{api_url}{postcode_for_api}/validate",
            headers={"Ocp-Apim-Subscription-Key": api_key},
            timeout=5,
        )
        if response.status_code == 200:
            data = response.json()
            valid = data.get("valid", False)
        else:
            valid = False
    except Exception:
        # API error - don't show error to user, just no validation styling
        return HttpResponse(
            f'<label class="input input-bordered input-sm flex items-center gap-1.5">'
            f'<span class="sr-only">Post code</span>'
            f'<input type="text" name="post_code" value="{postcode_html}" '
            f'class="grow min-w-0 bg-transparent outline-none border-0" '
            f'placeholder="Post code" '
            f'aria-label="Post code" '
            f'hx-post="/surveys/validate/postcode/" '
            f'hx-trigger="blur, keyup changed delay:500ms" '
            f'hx-target="closest label" '
            f'hx-swap="outerHTML" />'
            f'<svg class="w-4 h-4 opacity-50 shrink-0" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
            f'<g stroke-linejoin="round" stroke-linecap="round" stroke-width="2.5" fill="none" stroke="currentColor">'
            f'<path d="M2.586 17.414A2 2 0 0 0 2 18.828V21a1 1 0 0 0 1 1h3a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h1a1 1 0 0 0 1-1v-1a1 1 0 0 1 1-1h.172a2 2 0 0 0 1.414-.586l.814-.814a6.5 6.5 0 1 0-4-4z"></path>'
            f'<circle cx="16.5" cy="7.5" r=".5" fill="currentColor"></circle>'
            f"</g></svg>"
            f"</label>"
        )

    if valid:
        # Valid postcode - green border, checkmark
        return HttpResponse(
            f'<label class="input input-bordered input-sm flex items-center gap-1.5 input-success">'
            f'<span class="sr-only">Post code - valid</span>'
            f'<input type="text" name="post_code" value="{postcode_html}" '
            f'class="grow min-w-0 bg-transparent outline-none border-0" '
            f'placeholder="Post code" '
            f'aria-label="Post code, valid" '
            f'aria-invalid="false" '
            f'hx-post="/surveys/validate/postcode/" '
            f'hx-trigger="blur, keyup changed delay:500ms" '
            f'hx-target="closest label" '
            f'hx-swap="outerHTML" />'
            f'<svg class="w-4 h-4 text-success" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" '
            f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
            f'<polyline points="20 6 9 17 4 12"></polyline></svg>'
            f'<span role="status" class="sr-only">Post code is valid</span>'
            f"</label>"
        )
    else:
        # Invalid postcode - red border, X icon
        return HttpResponse(
            f'<label class="input input-bordered input-sm flex items-center gap-1.5 input-error">'
            f'<span class="sr-only">Post code - invalid</span>'
            f'<input type="text" name="post_code" value="{postcode_html}" '
            f'class="grow min-w-0 bg-transparent outline-none border-0" '
            f'placeholder="Post code" '
            f'aria-label="Post code, invalid" '
            f'aria-invalid="true" '
            f'aria-describedby="postcode-error" '
            f'hx-post="/surveys/validate/postcode/" '
            f'hx-trigger="blur, keyup changed delay:500ms" '
            f'hx-target="closest label" '
            f'hx-swap="outerHTML" />'
            f'<svg class="w-4 h-4 text-error" aria-hidden="true" xmlns="http://www.w3.org/2000/svg" '
            f'viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
            f'<line x1="18" y1="6" x2="6" y2="18"></line>'
            f'<line x1="6" y1="6" x2="18" y2="18"></line></svg>'
            f'<span id="postcode-error" role="alert" class="sr-only">Invalid UK post code. Please check and try again.</span>'
            f"</label>"
        )


# ---------------------------------------------------------------------------
# API key management
# ---------------------------------------------------------------------------

_API_KEY_ALLOWED_TIERS = {
    "pro",
    "team_small",
    "team_medium",
    "team_large",
    "organization",
    "enterprise",
}

_API_KEY_LIMITS: dict[str, int | None] = {
    "pro": 5,
    "team_small": 10,
    "team_medium": 10,
    "team_large": 10,
    "organization": 20,
    "enterprise": None,  # unlimited
}


@login_required
@require_http_methods(["GET"])
def api_key_list(request):
    from checktick_app.core.models import UserAPIKey

    tier = request.user.profile.account_tier
    can_use_api = tier in _API_KEY_ALLOWED_TIERS
    keys = (
        UserAPIKey.objects.filter(user=request.user)
        if can_use_api
        else UserAPIKey.objects.none()
    )
    limit = _API_KEY_LIMITS.get(tier)
    active_count = keys.filter(revoked=False).count()
    mfa_verified = request.user.is_verified()
    can_create = (
        can_use_api and mfa_verified and (limit is None or active_count < limit)
    )
    new_raw_key = request.session.pop("new_api_key", None)
    new_key_name = request.session.pop("new_api_key_name", None)
    return render(
        request,
        "surveys/api_keys.html",
        {
            "keys": keys,
            "can_use_api": can_use_api,
            "can_create": can_create,
            "mfa_verified": mfa_verified,
            "active_count": active_count,
            "limit": limit,
            "new_raw_key": new_raw_key,
            "new_key_name": new_key_name,
            "now": timezone.now(),
        },
    )


@login_required
@require_http_methods(["POST"])
def api_key_create(request):
    from datetime import timedelta

    from checktick_app.core.models import UserAPIKey

    tier = request.user.profile.account_tier
    if tier not in _API_KEY_ALLOWED_TIERS:
        messages.error(request, _("API key access requires a paid account tier."))
        return redirect("surveys:api_key_list")
    if not request.user.is_verified():
        messages.error(
            request,
            _("Please complete two-factor authentication to generate an API key."),
        )
        return redirect("surveys:api_key_list")
    limit = _API_KEY_LIMITS.get(tier)
    active_count = UserAPIKey.objects.filter(user=request.user, revoked=False).count()
    if limit is not None and active_count >= limit:
        messages.error(
            request,
            _("You have reached the limit of %(limit)s active API keys for your plan.")
            % {"limit": limit},
        )
        return redirect("surveys:api_key_list")
    name = request.POST.get("name", "").strip()
    if not name:
        messages.error(request, _("Please provide a name for the API key."))
        return redirect("surveys:api_key_list")
    expires_at = None
    expires_days_raw = request.POST.get("expires_days", "").strip()
    if expires_days_raw:
        try:
            days = int(expires_days_raw)
            if days > 0:
                expires_at = timezone.now() + timedelta(days=days)
        except (ValueError, TypeError):
            pass
    api_key, raw_key = UserAPIKey.generate(
        user=request.user, name=name, expires_at=expires_at
    )
    request.session["new_api_key"] = raw_key
    request.session["new_api_key_name"] = name
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.ACCOUNT,
        action=AuditLog.Action.CREATE,
        metadata={
            "key_name": name,
            "key_prefix": api_key.prefix,
            "expires_at": expires_at.isoformat() if expires_at else None,
        },
        severity=AuditLog.Severity.INFO,
        ip_address=request.META.get("REMOTE_ADDR"),
        message=f"API key '{name}' created",
    )
    return redirect("surveys:api_key_list")


@login_required
@require_http_methods(["POST"])
def api_key_revoke(request, key_id):
    from checktick_app.core.models import UserAPIKey

    api_key = get_object_or_404(UserAPIKey, id=key_id, user=request.user)
    if api_key.revoked:
        messages.info(request, _("This key has already been revoked."))
        return redirect("surveys:api_key_list")
    api_key.revoked = True
    api_key.revoked_at = timezone.now()
    api_key.revoked_by = request.user
    api_key.save(update_fields=["revoked", "revoked_at", "revoked_by"])
    AuditLog.objects.create(
        actor=request.user,
        scope=AuditLog.Scope.ACCOUNT,
        action=AuditLog.Action.REMOVE,
        metadata={"key_name": api_key.name, "key_prefix": api_key.prefix},
        severity=AuditLog.Severity.WARNING,
        ip_address=request.META.get("REMOTE_ADDR"),
        message=f"API key '{api_key.name}' revoked",
    )
    messages.success(
        request, _("API key '%(name)s' has been revoked.") % {"name": api_key.name}
    )
    return redirect("surveys:api_key_list")
