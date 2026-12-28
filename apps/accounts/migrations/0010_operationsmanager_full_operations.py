from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("accounts", "0009_phonechallenge_workgroup_authority")]
    operations = [
        migrations.AddField(
            model_name="operationsmanager",
            name="full_operations",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
