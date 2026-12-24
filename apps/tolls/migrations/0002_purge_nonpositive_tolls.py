from decimal import Decimal

from django.db import migrations


def purge_nonpositive_tolls(apps, schema_editor):
    TollReconciliation = apps.get_model("tolls", "TollReconciliation")
    TollReconciliation.objects.filter(toll_amount__lte=Decimal("0.00")).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("tolls", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(purge_nonpositive_tolls, migrations.RunPython.noop),
    ]
