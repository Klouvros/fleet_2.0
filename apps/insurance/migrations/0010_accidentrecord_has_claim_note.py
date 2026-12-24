import re

from django.db import migrations, models

_CLAIM_NOTE_NEGATED_RE = re.compile(
    r"\b(?:no|non|not\s+a|without)\s*-?\s*claims?\b",
    re.IGNORECASE,
)
_CLAIM_NOTE_WORD_RE = re.compile(r"\bclaims?\b", re.IGNORECASE)


def _note_indicates_claim(text: str | None) -> bool:
    raw = (text or "").strip()
    if not raw:
        return False
    cleaned = _CLAIM_NOTE_NEGATED_RE.sub(" ", raw)
    return bool(_CLAIM_NOTE_WORD_RE.search(cleaned))


def backfill_has_claim_note(apps, schema_editor):
    AccidentRecord = apps.get_model("insurance", "AccidentRecord")
    to_update = []
    for rec in AccidentRecord.objects.exclude(secondary_note="").only("id", "secondary_note", "has_claim_note").iterator(chunk_size=500):
        flagged = _note_indicates_claim(rec.secondary_note)
        if rec.has_claim_note != flagged:
            rec.has_claim_note = flagged
            to_update.append(rec)
            if len(to_update) >= 500:
                AccidentRecord.objects.bulk_update(to_update, ["has_claim_note"], batch_size=500)
                to_update.clear()
    if to_update:
        AccidentRecord.objects.bulk_update(to_update, ["has_claim_note"], batch_size=500)


class Migration(migrations.Migration):

    dependencies = [
        ("insurance", "0009_wc_deferred_batch_and_elenitsa_rule"),
    ]

    operations = [
        migrations.AddField(
            model_name="accidentrecord",
            name="has_claim_note",
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.RunPython(backfill_has_claim_note, migrations.RunPython.noop),
    ]
