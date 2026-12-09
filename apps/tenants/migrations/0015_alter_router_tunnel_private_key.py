# Widen tunnel_private_key: the Fernet-encrypted X25519 key is ~140 characters,
# which exceeded the old max_length=120 and broke Router.full_clean().
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('tenants', '0014_alter_routeraction_action'),
    ]

    operations = [
        migrations.AlterField(
            model_name='router',
            name='tunnel_private_key',
            field=models.CharField(blank=True, max_length=255),
        ),
    ]
