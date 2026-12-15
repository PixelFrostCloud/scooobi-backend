from django.db import migrations


def enable_student_videos(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    plan = SubscriptionPlan.objects.filter(code="student").first()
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


def disable_student_videos(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    plan = SubscriptionPlan.objects.filter(code="student").first()
    if not plan:
        return
    entitlements = dict(plan.entitlements or {})
    entitlements["videos"] = False
    plan.entitlements = entitlements
    plan.features = [feature for feature in plan.features or [] if feature != "Music videos"]
    plan.save(update_fields=["entitlements", "features", "updated_at"])


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0034_subscription_plan_entitlements"),
    ]

    operations = [
        migrations.RunPython(enable_student_videos, disable_student_videos),
    ]
