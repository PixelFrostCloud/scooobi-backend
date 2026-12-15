import api.storage
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("api", "0030_artist_registration_fee_30000"),
    ]

    operations = [
        migrations.AddField(
            model_name="creatorpayment",
            name="artist_name",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name="creatorpayment",
            name="country",
            field=models.CharField(blank=True, max_length=80),
        ),
        migrations.AddField(
            model_name="creatorpayment",
            name="identity_document",
            field=models.FileField(
                blank=True,
                storage=api.storage.PrivateCreatorIdentityStorage(),
                upload_to="",
            ),
        ),
        migrations.AddField(
            model_name="creatorpayment",
            name="provider_request_id",
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name="creatorpayment",
            name="provider_transaction_id",
            field=models.CharField(blank=True, db_index=True, max_length=100),
        ),
        migrations.AddField(
            model_name="creatorpayment",
            name="checkout_url",
            field=models.URLField(blank=True),
        ),
        migrations.AddField(
            model_name="creatorpayment",
            name="provider_message",
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name="creatorpayment",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
        migrations.AlterField(
            model_name="creatorpayment",
            name="method",
            field=models.CharField(
                choices=[
                    ("mtn_momo", "MTN Mobile Money"),
                    ("airtel_money", "Airtel Money"),
                    ("card", "Card"),
                    ("card_demo", "Card (legacy demo)"),
                ],
                max_length=24,
            ),
        ),
        migrations.AlterField(
            model_name="creatorprofile",
            name="payout_method",
            field=models.CharField(
                choices=[
                    ("mtn_momo", "MTN Mobile Money"),
                    ("airtel_money", "Airtel Money"),
                    ("card", "Card"),
                    ("card_demo", "Card (legacy demo)"),
                ],
                default="mtn_momo",
                max_length=24,
            ),
        ),
        migrations.AlterField(
            model_name="creatorpayment",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("succeeded", "Succeeded"),
                    ("failed", "Failed"),
                    ("refunded", "Refunded"),
                ],
                default="succeeded",
                max_length=16,
            ),
        ),
    ]
