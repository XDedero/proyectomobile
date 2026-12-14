import django.db.models.deletion
from django.db import migrations, models


def purge_dxf_records(apps, schema_editor):
    alias = schema_editor.connection.alias
    SavedProject = apps.get_model('mobileApp', 'SavedProject')
    LivePlanState = apps.get_model('mobileApp', 'LivePlanState')
    SavedProject.objects.using(alias).filter(pdf_plan_id__isnull=True).delete()
    LivePlanState.objects.using(alias).filter(pdf_plan_id__isnull=True).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('mobileApp', '0059_live_plan_state'),
    ]

    operations = [
        migrations.RunPython(purge_dxf_records, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name='savedproject',
            name='saved_project_exactly_one_plan',
        ),
        migrations.RemoveField(
            model_name='planrole',
            name='cad_plans',
        ),
        migrations.RemoveField(
            model_name='savedproject',
            name='cad_plan',
        ),
        migrations.RemoveField(
            model_name='liveplanstate',
            name='cad_plan',
        ),
        migrations.AlterField(
            model_name='savedproject',
            name='pdf_plan',
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='saved_project', to='mobileApp.pdfplan'),
        ),
        migrations.AlterField(
            model_name='liveplanstate',
            name='pdf_plan',
            field=models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='live_state', to='mobileApp.pdfplan'),
        ),
        migrations.DeleteModel(
            name='Motor',
        ),
        migrations.DeleteModel(
            name='Plan',
        ),
    ]
