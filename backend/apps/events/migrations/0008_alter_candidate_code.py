from django.db import migrations, models


class Migration(migrations.Migration):
    """Help-text only (4-char -> 6-char). No schema change, no SQL on Postgres."""

    dependencies = [
        ('events', '0007_candidate_full_name_candidate_phone_and_more'),
    ]

    operations = [
        migrations.AlterField(
            model_name='candidate',
            name='code',
            field=models.CharField(
                blank=True,
                help_text='Auto-generated 6-char unique vote code e.g. AB3X9K',
                max_length=6,
                unique=True,
            ),
        ),
    ]
