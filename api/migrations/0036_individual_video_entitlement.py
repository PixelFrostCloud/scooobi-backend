from django.db import migrations


def enable_individual_videos(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    plan = SubscriptionPlan.objects.filter(code="individual").first()
    if not plan:
        return
    entitlements = dict(plan.entitlements or {})
    entitlements["videos"] = True
    plan.entitlements = entitlements
    features = list(plan.features or [])
    if "Music videos" not in features:
        features.insert(3, "Music videos")
    plan.features = features
    plan.save(update_fields=["entitlements", "features", "updated_at"])


def disable_individual_videos(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    plan = SubscriptionPlan.objects.filter(code="individual").first()
    if not plan:
        return
    entitlements = dict(plan.entitlements or {})
    entitlements["videos"] = False
    plan.entitlements = entitlements
    plan.features = [feature for feature in plan.features or [] if feature != "Music videos"]
    plan.save(update_fields=["entitlements", "features", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0035_student_video_entitlement"),
    ]

    operations = [
        migrations.RunPython(enable_individual_videos, disable_individual_videos),
    ]
