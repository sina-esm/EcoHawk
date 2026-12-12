from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("market", "0006_scansubscription_scannotification")]

    operations = [
        migrations.AddField(
            model_name="scansubscription",
            name="hunt_instrument",
            field=models.CharField(blank=True, default="", max_length=32),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="scansubscription",
            name="hunt_since",
            field=models.DateTimeField(null=True),
        ),
    ]
