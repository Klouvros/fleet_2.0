import io
from datetime import date
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from django.contrib.auth.models import Group
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.urls import reverse
from storages.backends.s3 import S3Storage

from apps.contracts.models import ContractDocument, OwnerContract
from apps.core.models import StaffModuleAccess, User
from config.settings import (
    DEFAULT_DEV_SECRET_KEY,
    build_storages_config,
    validate_production_secret_key,
)


class InMemoryNoPathStorage(Storage):
    """Simulates S3/DigitalOcean Spaces storage: .open() works, .path() raises NotImplementedError."""

    def __init__(self, *, client_error_keys: set[str] | None = None):
        self.files: dict[str, bytes] = {}
        self.client_error_keys = client_error_keys or set()

    def _open(self, name, mode="rb"):
        if name in self.client_error_keys:
            raise ClientError(
                {"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."}},
                "GetObject",
            )
        if name not in self.files:
            raise FileNotFoundError(name)
        return io.BytesIO(self.files[name])

    def _save(self, name, content):
        content.seek(0)
        self.files[name] = content.read()
        return name

    def exists(self, name):
        return name in self.files

    def path(self, name):
        raise NotImplementedError("This backend doesn't support absolute paths.")


@pytest.mark.django_db
def test_healthz_returns_200_without_authentication(client):
    response = client.get("/healthz/")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}

    with patch("apps.core.views.connection.cursor", side_effect=OperationalError("DB down")):
        err_response = client.get("/healthz/")
    assert err_response.status_code == 503
    assert err_response.json() == {"status": "error"}


@pytest.mark.django_db
def test_stream_contract_pdf_works_with_s3_like_storage_raising_not_implemented_on_path(
    client, monkeypatch
):
    ops_user = User.objects.create_user(
        username="ops_spaces_pdf",
        password="testpassword123!",
        user_type=User.UserType.STAFF,
    )
    StaffModuleAccess.objects.get_or_create(user=ops_user, module_key="contracts")
    assert client.login(username=ops_user.username, password="testpassword123!")

    contract = OwnerContract.objects.create(
        pos_owner_id=601,
        status=OwnerContract.Status.EXECUTED,
        counterparty_name="Spaces Test Owner LLC",
        counterparty_email="spaces@example.com",
        effective_date=date(2026, 1, 1),
        expiration_date=date(2027, 1, 1),
        updated_by=ops_user,
    )

    pdf_field = ContractDocument._meta.get_field("pdf_file")
    fake_storage = InMemoryNoPathStorage(client_error_keys={"contracts/owner_601/missing_s3.pdf"})
    monkeypatch.setattr(pdf_field, "storage", fake_storage)

    pdf_bytes = b"%PDF-1.4\n% Remote Spaces PDF payload\n%%EOF\n"
    doc = ContractDocument.objects.create(
        contract=contract,
        version_number=1,
        doc_type=ContractDocument.DocType.NEW,
        pdf_file=ContentFile(pdf_bytes, name="spaces_contract.pdf"),
        file_sha256="a" * 64,
        effective_date=date(2026, 1, 1),
        expiration_date=date(2027, 1, 1),
        uploaded_by=ops_user,
    )

    # Confirm .path genuinely raises NotImplementedError (like S3Storage)
    with pytest.raises(NotImplementedError):
        _ = doc.pdf_file.path

    # Protected PDF streaming succeeds via .open("rb")
    url = reverse("contracts_document_pdf", kwargs={"doc_id": doc.id})
    resp = client.get(url)
    assert resp.status_code == 200
    assert resp["Content-Type"] == "application/pdf"
    assert resp["Content-Disposition"].startswith("inline;")
    assert b"".join(resp.streaming_content) == pdf_bytes

    # Missing blob raising S3 ClientError(NoSuchKey) returns 404 gracefully
    missing_doc = ContractDocument.objects.create(
        contract=contract,
        version_number=2,
        doc_type=ContractDocument.DocType.ADDENDUM,
        pdf_file="contracts/owner_601/missing_s3.pdf",
        file_sha256="b" * 64,
        effective_date=date(2026, 2, 1),
        expiration_date=date(2027, 1, 1),
        uploaded_by=ops_user,
    )
    missing_resp = client.get(
        reverse("contracts_document_pdf", kwargs={"doc_id": missing_doc.id})
    )
    assert missing_resp.status_code == 404


@pytest.mark.django_db
def test_seed_phase0_blocked_when_debug_false_and_init_roles_succeeds(settings):
    settings.DEBUG = False

    with pytest.raises(CommandError, match="DEBUG=False"):
        call_command("seed_phase0")

    # init_roles is production-safe, idempotent, and creates ONLY the 4 groups (no dev users)
    call_command("init_roles")
    call_command("init_roles")

    expected_groups = {"Admin", "Operations", "Customer Service", "Executive"}
    assert expected_groups.issubset(set(Group.objects.values_list("name", flat=True)))
    assert not User.objects.filter(username="admin_dev").exists()

    # Explicit --allow-prod override allows seed_phase0 if deliberately requested
    call_command("seed_phase0", "--allow-prod")
    assert User.objects.filter(username="admin_dev").exists()


def test_storages_config_resolves_s3_storage_when_use_spaces_true():
    local_cfg = build_storages_config({"USE_SPACES": "false"}, is_testing=False)
    assert local_cfg["default"]["BACKEND"] == "django.core.files.storage.FileSystemStorage"
    assert (
        local_cfg["staticfiles"]["BACKEND"]
        == "whitenoise.storage.CompressedManifestStaticFilesStorage"
    )

    spaces_cfg = build_storages_config(
        {
            "USE_SPACES": "true",
            "SPACES_BUCKET_NAME": "fleet2-contracts-prod",
            "SPACES_REGION_NAME": "nyc3",
            "SPACES_ENDPOINT_URL": "https://nyc3.digitaloceanspaces.com",
            "SPACES_ACCESS_KEY_ID": "DO00TESTACCESSKEY",
            "SPACES_SECRET_ACCESS_KEY": "test-secret-access-key",
        },
        is_testing=False,
    )
    default_cfg = spaces_cfg["default"]
    assert default_cfg["BACKEND"] == "storages.backends.s3.S3Storage"
    opts = default_cfg["OPTIONS"]
    assert opts["bucket_name"] == "fleet2-contracts-prod"
    assert opts["region_name"] == "nyc3"
    assert opts["endpoint_url"] == "https://nyc3.digitaloceanspaces.com"
    assert opts["access_key"] == "DO00TESTACCESSKEY"
    assert opts["secret_key"] == "test-secret-access-key"
    assert opts["default_acl"] == "private"
    assert opts["querystring_auth"] is True
    assert opts["file_overwrite"] is False
    assert opts["signature_version"] == "s3v4"
    assert opts["addressing_style"] == "virtual"

    # Instantiate S3Storage directly without making any network calls
    storage = S3Storage(**opts)
    assert storage.bucket_name == "fleet2-contracts-prod"
    assert storage.default_acl == "private"
    assert storage.querystring_auth is True
    assert storage.file_overwrite is False


def test_validate_production_secret_key_fails_fast_when_debug_false():
    with pytest.raises(ImproperlyConfigured):
        validate_production_secret_key(debug=False, secret_key="")
    with pytest.raises(ImproperlyConfigured):
        validate_production_secret_key(debug=False, secret_key=DEFAULT_DEV_SECRET_KEY)
    with pytest.raises(ImproperlyConfigured):
        validate_production_secret_key(debug=False, secret_key="short-key")

    # Strong production key passes
    validate_production_secret_key(
        debug=False,
        secret_key="x" * 48,
    )
    # Dev mode allows dev key
    validate_production_secret_key(debug=True, secret_key=DEFAULT_DEV_SECRET_KEY)
