from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("reservations", "0047_s07_recipient_resource_presentations")]

    operations = [
        migrations.AddField(
            model_name="websitemessagerelay",
            name="direct_transport",
            field=models.JSONField(default=dict, db_default={}, editable=False),
        ),
    ]
