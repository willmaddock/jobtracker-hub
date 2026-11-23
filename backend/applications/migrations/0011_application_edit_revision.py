from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("applications", "0010_retained_review_creation_result")]
    operations = [migrations.AddField(
        model_name="application", name="edit_revision",
        field=models.PositiveBigIntegerField(default=0, editable=False),
    )]
