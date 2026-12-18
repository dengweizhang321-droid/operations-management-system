from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("inventory", "0017_tmall_warehouse")]

    operations = [
        migrations.AddField(
            model_name="inventoryoperatingsettings",
            name="guangdong_category_rules_json",
            field=models.JSONField(default=dict),
        ),
        migrations.AddField(
            model_name="inventoryoperatingsettings",
            name="guangdong_category_rules_updated_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="inventoryoperatingsettings",
            name="guangdong_category_rules_updated_by",
            field=models.CharField(default="", max_length=320),
        ),
    ]
