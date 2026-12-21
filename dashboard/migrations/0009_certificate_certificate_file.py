from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("dashboard", "0008_assessment_total_marks"),
    ]

    operations = [
        migrations.AddField(
            model_name="certificate",
            name="certificate_file",
            field=models.FileField(
                blank=True,
                help_text="The certificate PDF uploaded by the student's college.",
                null=True,
                upload_to="certificates/%Y/%m/",
            ),
        ),
    ]
