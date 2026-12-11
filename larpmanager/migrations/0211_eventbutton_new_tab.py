from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('larpmanager', '0210_ruleexp_per_unit'),
    ]

    operations = [
        migrations.AddField(
            model_name='eventbutton',
            name='new_tab',
            field=models.BooleanField(default=False, help_text='If checked, the link opens in a new browser tab', verbose_name='Open in new tab'),
        ),
    ]
