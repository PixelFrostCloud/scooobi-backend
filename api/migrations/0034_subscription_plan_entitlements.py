from django.db import migrations, models


ENTITLEMENTS = {
    "individual": {
        "adFree": True,
        "offlineDownloads": True,
        "videos": False,
        "accounts": 1,
        "duoMix": False,
        "familyMix": False,
        "parentalControls": False,
    },
    "duo": {
        "adFree": False,
        "offlineDownloads": False,
        "videos": True,
        "accounts": 2,
        "duoMix": True,
        "familyMix": False,
        "parentalControls": False,
    },
    "family": {
        "adFree": False,
        "offlineDownloads": False,
        "videos": True,
        "accounts": 6,
        "duoMix": False,
        "familyMix": True,
        "parentalControls": True,
    },
    "student": {
        "adFree": True,
        "offlineDownloads": True,
        "videos": False,
        "accounts": 1,
        "duoMix": False,
        "familyMix": False,
        "parentalControls": False,
    },
}


def populate_entitlements(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    for code, entitlements in ENTITLEMENTS.items():
        SubscriptionPlan.objects.filter(code=code).update(entitlements=entitlements)


def clear_entitlements(apps, schema_editor):
    apps.get_model("api", "SubscriptionPlan").objects.update(entitlements={})


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0033_subscription_plan_video_features"),
    ]

    operations = [
        migrations.AddField(
            model_name="subscriptionplan",
            name="entitlements",
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.RunPython(populate_entitlements, clear_entitlements),
    ]
