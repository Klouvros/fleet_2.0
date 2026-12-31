# Generated manually for ATIC Policy Importer & Multi-Carrier Isolation

from decimal import Decimal

import apps.insurance.models
from django.db import DatabaseError, migrations, models, transaction

ATIC_PREFIXES = ("MED", "FPT", "C", "B")
ATIC_ONLY_STATUSES = frozenset({"INFORCE", "UNDER NOTICE", "TERMINATED"})


def backfill_liability_policy_carriers(apps, schema_editor):
    """
    Backfill LiabilityPolicy.carrier cleanly across existing rows:
      1. PCA* or rows with non-blank Hereford statuses -> 'HEREFORD'
      2. Rows matching ATIC prefixes (C*, MED*, B*, FPT*) or linked to PosMedallion
         with ins_company containing 'AMERICAN TRANSIT' -> 'ATIC'
         (ensures MED004533/6L36 and MED004651/8B71 backfill to 'ATIC' even when
          Bekman's ins_company is mistyped as HEREFORD)
      3. Remaining -> 'OTHER'
    """
    LiabilityPolicy = apps.get_model("insurance", "LiabilityPolicy")

    # Best-effort read of pos_mirror.pos_medallions AMERICAN TRANSIT links inside a savepoint
    # so fresh/unit-test databases without pos_mirror tables migrate cleanly.
    atic_meds: set[str] = set()
    atic_pols: set[str] = set()
    try:
        with transaction.atomic(using=schema_editor.connection.alias):
            with schema_editor.connection.cursor() as cur:
                cur.execute(
                    """
                    SELECT UPPER(TRIM(COALESCE(medallion_no, ''))),
                           UPPER(TRIM(COALESCE(ins_policy, '')))
                    FROM pos_mirror.pos_medallions
                    WHERE UPPER(COALESCE(ins_company, '')) LIKE %s
                    """,
                    ("%AMERICAN TRANSIT%",),
                )
                for med_u, pol_u in cur.fetchall():
                    if med_u:
                        atic_meds.add(med_u)
                    if pol_u:
                        atic_pols.add(pol_u)
                        atic_pols.add(pol_u[:10])
    except DatabaseError:
        pass

    to_update = []
    for obj in LiabilityPolicy.objects.all().order_by("id"):
        pno = (obj.policy_number or "").strip().upper()
        dpol = (obj.derived_policy or "").strip().upper()
        med = (obj.medallion_no or "").strip().upper()
        status_u = " ".join((obj.status or "").strip().upper().split())

        if pno.startswith("PCA") or dpol.startswith("PCA"):
            carrier = "HEREFORD"
        elif status_u and status_u not in ATIC_ONLY_STATUSES:
            carrier = "HEREFORD"
        elif (
            status_u in ATIC_ONLY_STATUSES
            or (pno and pno.startswith(ATIC_PREFIXES))
            or (dpol and dpol.startswith(ATIC_PREFIXES))
            or (med and med in atic_meds)
            or (pno and pno in atic_pols)
            or (dpol and dpol in atic_pols)
        ):
            carrier = "ATIC"
        else:
            carrier = "OTHER"

        if obj.carrier != carrier:
            obj.carrier = carrier
            to_update.append(obj)

    if to_update:
        LiabilityPolicy.objects.bulk_update(to_update, fields=["carrier"], batch_size=2000)


class Migration(migrations.Migration):

    dependencies = [
        ("insurance", "0012_hereford_tiered_status_rules"),
    ]

    operations = [
        migrations.CreateModel(
            name="AticImportRun",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("imported_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("filename", models.CharField(blank=True, default="", max_length=255)),
                ("rows_read", models.PositiveIntegerField(default=0)),
                ("created", models.PositiveIntegerField(default=0)),
                ("updated", models.PositiveIntegerField(default=0)),
                ("in_force_count", models.PositiveIntegerField(default=0)),
                (
                    "total_in_force_premium",
                    models.DecimalField(
                        decimal_places=2,
                        default=Decimal("0.00"),
                        max_digits=14,
                    ),
                ),
                ("matched_medallions_count", models.PositiveIntegerField(default=0)),
                ("unmatched_in_force_count", models.PositiveIntegerField(default=0)),
                ("unrecognized_statuses", models.JSONField(blank=True, default=list)),
                ("source", models.CharField(default="API_BEARER", max_length=32)),
            ],
            options={
                "verbose_name": "ATIC Import Run",
                "verbose_name_plural": "ATIC Import Runs",
                "ordering": ["-imported_at", "-id"],
            },
        ),
        migrations.AddField(
            model_name="insurancesettings",
            name="atic_tier1_statuses",
            field=models.JSONField(
                blank=True,
                default=apps.insurance.models.default_atic_tier1_statuses,
            ),
        ),
        migrations.AddField(
            model_name="insurancesettings",
            name="atic_tier2_statuses",
            field=models.JSONField(
                blank=True,
                default=apps.insurance.models.default_atic_tier2_statuses,
            ),
        ),
        migrations.AddField(
            model_name="liabilitypolicy",
            name="carrier",
            field=models.CharField(
                choices=[
                    ("HEREFORD", "Hereford"),
                    ("ATIC", "American Transit (ATIC)"),
                    ("OTHER", "Other"),
                ],
                db_index=True,
                default="OTHER",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="liabilitypolicy",
            name="expiration_date",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.RunPython(
            backfill_liability_policy_carriers,
            migrations.RunPython.noop,
        ),
    ]
