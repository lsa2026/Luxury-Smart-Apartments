from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0028_contact_translation_language")]
    operations = [
        migrations.AddField("contactaidraft", "provider", models.CharField(default="sma", max_length=12, db_index=True)),
        migrations.AddField("contactaidraft", "completed_at", models.DateTimeField(null=True, blank=True)),
        migrations.AddField("contactaidraft", "error_code", models.CharField(max_length=40, blank=True)),
    ]
