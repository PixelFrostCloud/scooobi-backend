from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("api", "0011_listenerplaylist_cover"),
    ]

    operations = [
        migrations.AddField(
            model_name="countedstream",
            name="personalization_allowed",
            field=models.BooleanField(default=False),
        ),
    ]
