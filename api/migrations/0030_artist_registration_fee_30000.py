from django.db import migrations, models


def set_artist_fee_to_30000(apps, schema_editor):
    PlatformSettings = apps.get_model("api", "PlatformSettings")
    PlatformSettings.objects.filter(pk=1).update(registration_fee_ugx=30000)


def restore_artist_fee_to_50000(apps, schema_editor):
    PlatformSettings = apps.get_model("api", "PlatformSettings")
    PlatformSettings.objects.filter(pk=1, registration_fee_ugx=30000).update(
        registration_fee_ugx=50000
    )


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0029_subscriptionplan_two_month_period"),
    ]

    operations = [
        migrations.AlterField(
            model_name="platformsettings",
            name="registration_fee_ugx",
            field=models.PositiveIntegerField(default=30000),
        ),
        migrations.RunPython(set_artist_fee_to_30000, restore_artist_fee_to_50000),
    ]
