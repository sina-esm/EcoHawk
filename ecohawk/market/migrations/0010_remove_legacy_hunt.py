from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("market", "0009_multi_asset_hunt")]

    operations = [
        migrations.RemoveField(model_name="scansubscription", name="hunt_instrument"),
        migrations.RemoveField(model_name="scansubscription", name="hunt_since"),
    ]
