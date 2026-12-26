from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("reservations", "0053_admin_guest_kind")]

    operations = [
        migrations.AddField(
            model_name="websitemessagerelay",
            name="next_forward_at",
            field=models.DateTimeField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name="websitemessagerelay",
            name="forward_deferrals",
            field=models.PositiveSmallIntegerField(db_default=0, default=0, editable=False),
        ),
    ]
