from pathlib import Path

import pytest
from django.conf import settings
from django.contrib.auth.models import Group
from django.urls import reverse

from apps.core.models import StaffModuleAccess, User
from apps.core.modules import MODULE_REGISTRY
from apps.tif.models import TifEnrollment


def _make_staff_user(
    username: str,
    *,
    access_level: str = StaffModuleAccess.AccessLevel.EDIT,
    has_finance: bool = True,
) -> User:
    role = "Admin" if access_level == StaffModuleAccess.AccessLevel.EDIT else "Viewer"
    group, _ = Group.objects.get_or_create(name=role)
    user = User.objects.create_user(
        username=username,
        password="StrongPass#2026!",
        user_type=User.UserType.STAFF,
        is_active=True,
        is_staff=False,
        is_superuser=False,
        has_finance_access=has_finance,
    )
    user.groups.add(group)
    for mod in MODULE_REGISTRY:
        StaffModuleAccess.objects.update_or_create(
            user=user,
            module_key=mod["key"],
            defaults={"access_level": access_level},
        )
    return user


def test_compiled_tailwind_contains_autofield_classes():
    css_path = Path(settings.BASE_DIR) / "static" / "css" / "tailwind.min.css"
    css = css_path.read_text(encoding="utf-8")
    for cls in (".af-trigger", ".af-locked-lookup", ".af-locked-calc", ".af-override", ".af-pill"):
        assert cls in css, f"Missing compiled Tailwind class {cls}"

    js_path = Path(settings.BASE_DIR) / "static" / "js" / "autofield.js"
    assert js_path.exists()
    js_src = js_path.read_text(encoding="utf-8")
    assert "window.FleetAutoField" in js_src
    assert "if (el.disabled) return" in js_src


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("url_name", "expected_tokens"),
    [
        (
            "check_ins:new",
            [
                "static/js/autofield.js",
                "data-autofield-trigger=\"Bekman's Lookup\"",
                'data-autofield="lookup"',
                'data-autofield-group="checkin-hack"',
            ],
        ),
        (
            "garage_check_in:new",
            [
                "static/js/autofield.js",
                "data-autofield-trigger=\"Bekman's Lookup\"",
            ],
        ),
        (
            "crm:case_create",
            [
                'data-autofield-trigger="Bekman&#x27;s Lookup"',
                'data-autofield="lookup"',
                'data-autofield-group="crm-med"',
            ],
        ),
        (
            "crm:opportunity_create",
            [
                'data-autofield-trigger="Bekman&#x27;s + TLC"',
                'data-autofield-trigger="Medallion Fill"',
                'data-autofield-group="crm-opp-driver"',
                'data-autofield-group="crm-opp-med"',
            ],
        ),
        (
            "crm:contact_create",
            [
                'data-autofield-trigger="NYC TLC Lookup"',
                'data-autofield-group="crm-contact-tlc"',
            ],
        ),
        (
            "contracts_upload",
            [
                'data-autofield-trigger="Owner Prefill"',
                'data-autofield="lookup"',
                "Auto-Calc",
            ],
        ),
        (
            "driver_requests:new",
            [
                'data-autofield-trigger="Rate Card Lookup"',
                "data-autofield-trigger=\"Bekman's Lookup\"",
                'data-autofield="lookup"',
                'data-autofield="calc"',
            ],
        ),
        (
            "csuite:vehicle_loan_create",
            [
                'data-autofield-trigger="Bekman&#x27;s Lookup"',
                'data-autofield-group="csuite-vin"',
                'data-autofield="calc"',
                'data-autofield-formula="LTV × Price + Fee"',
            ],
        ),
        (
            "csuite:medallion_loan_create",
            [
                'data-autofield-trigger="Bekman&#x27;s Lookup"',
                'data-autofield-group="csuite-med"',
                'data-autofield="calc"',
            ],
        ),
        (
            "csuite:sba_loan_create",
            [
                'data-autofield="calc"',
                'data-autofield-formula="EDATE(Orig, Term)"',
            ],
        ),
        (
            "hack_ups:create",
            [
                'data-autofield="calc"',
                'data-autofield-source="Milestone"',
            ],
        ),
        (
            "tif:enrollment_create",
            [
                'data-autofield-trigger="Sets 4-Yr Clock"',
                'data-autofield="calc"',
                'data-autofield-formula="+1,462d if blank"',
            ],
        ),
        (
            "insurance:liability_policy_create",
            [
                'data-autofield-trigger="Derives Policy"',
                'data-autofield="calc"',
                'data-autofield-formula="First 10 chars"',
            ],
        ),
    ],
)
def test_forms_render_autofield_metadata(client, url_name, expected_tokens):
    user = _make_staff_user(f"af_edit_{url_name.replace(':', '_')}")
    client.force_login(user)

    resp = client.get(reverse(url_name))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    for token in expected_tokens:
        assert token in html, f"Expected {token!r} in {url_name}"


@pytest.mark.django_db
def test_readonly_user_keeps_disabled_inputs_on_tif_detail(client):
    ro_user = _make_staff_user(
        "af_ro_user",
        access_level=StaffModuleAccess.AccessLevel.READ_ONLY,
        has_finance=True,
    )
    enrollment = TifEnrollment.objects.create(medallion_no="8B71")
    client.force_login(ro_user)

    resp = client.get(reverse("tif:enrollment_detail", args=[enrollment.pk]))
    assert resp.status_code == 200
    html = resp.content.decode("utf-8")
    assert 'id="id_tif_detail_expiration_date"' in html
    assert "disabled" in html
