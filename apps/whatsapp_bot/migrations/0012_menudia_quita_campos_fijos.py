from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("whatsapp_bot", "0011_migrar_menus_a_items"),
    ]

    operations = [
        migrations.RemoveField(model_name="menudia", name="menu_1_titulo"),
        migrations.RemoveField(model_name="menudia", name="menu_1_texto"),
        migrations.RemoveField(model_name="menudia", name="menu_1_precio"),
        migrations.RemoveField(model_name="menudia", name="menu_2_titulo"),
        migrations.RemoveField(model_name="menudia", name="menu_2_texto"),
        migrations.RemoveField(model_name="menudia", name="menu_2_precio"),
        migrations.RemoveField(model_name="menudia", name="sopa_titulo"),
        migrations.RemoveField(model_name="menudia", name="sopa_precio"),
    ]
