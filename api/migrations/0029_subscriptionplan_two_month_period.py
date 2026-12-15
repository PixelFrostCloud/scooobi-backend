from django.db import migrations


def set_two_month_period(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    SubscriptionPlan.objects.filter(period_days=30).update(period_days=60)


def restore_one_month_period(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    SubscriptionPlan.objects.filter(period_days=60).update(period_days=30)


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0028_studiosong_master_owner"),
    ]

    operations = [
        migrations.RunPython(set_two_month_period, restore_one_month_period),
    ]
