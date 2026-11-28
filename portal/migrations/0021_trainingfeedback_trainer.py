import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0020_expand_collegeassessment_department"),
    ]

    operations = [
        migrations.AddField(
            model_name="trainingfeedback",
            name="trainer",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="training_feedback",
                to="portal.trainerprofile",
            ),
        ),
    ]
