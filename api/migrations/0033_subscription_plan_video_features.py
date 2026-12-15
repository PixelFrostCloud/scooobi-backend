from django.db import migrations


def add_video_features(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    SubscriptionPlan.objects.filter(code="duo").update(
        features=["2 Premium accounts", "Duo Mix playlist", "Music videos", "Cancel anytime"]
    )
    SubscriptionPlan.objects.filter(code="family").update(
        features=["Up to 6 accounts", "Family Mix playlist", "Music videos", "Parental controls"]
    )


def remove_video_features(apps, schema_editor):
    SubscriptionPlan = apps.get_model("api", "SubscriptionPlan")
    SubscriptionPlan.objects.filter(code="duo").update(
        features=["2 Premium accounts", "Duo Mix playlist", "Cancel anytime"]
    )
    SubscriptionPlan.objects.filter(code="family").update(
        features=["Up to 6 accounts", "Family Mix playlist", "Parental controls"]
    )


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0032_creator_professional_profile_and_record_label"),
    ]

    operations = [
        migrations.RunPython(add_video_features, remove_video_features),
    ]
