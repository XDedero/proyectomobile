from django.db import migrations, models


def enable_mandatory_auto_save(apps, schema_editor):
    PdfPlan = apps.get_model('mobileApp', 'PdfPlan')
    LivePlanState = apps.get_model('mobileApp', 'LivePlanState')
    SavedProject = apps.get_model('mobileApp', 'SavedProject')

    PdfPlan.objects.filter(draft_of__isnull=False).delete()
    PdfPlan.objects.filter(draft_of__isnull=True, auto_save=False).update(auto_save=True)

    published = list(PdfPlan.objects.filter(draft_of__isnull=True))
    existing_live = set(LivePlanState.objects.values_list('pdf_plan_id', flat=True))
    existing_saved = set(SavedProject.objects.values_list('pdf_plan_id', flat=True))

    missing_live = [
        LivePlanState(pdf_plan_id=plan.pk, revision=1, archived_revision=1)
        for plan in published if plan.pk not in existing_live
    ]
    if missing_live:
        LivePlanState.objects.bulk_create(missing_live, ignore_conflicts=True)

    missing_saved = [
        SavedProject(
            pdf_plan_id=plan.pk,
            name=plan.name,
            content='',
            saved_by_id=plan.imported_by_id,
            cloud_status='synced' if plan.cloud_origin else 'local',
        )
        for plan in published if plan.pk not in existing_saved
    ]
    if missing_saved:
        SavedProject.objects.bulk_create(missing_saved, ignore_conflicts=True)


class Migration(migrations.Migration):

    dependencies = [
        ('mobileApp', '0061_spare_parts_inventory'),
    ]

    operations = [
        migrations.AlterField(
            model_name='pdfplan',
            name='auto_save',
            field=models.BooleanField(default=True),
        ),
        migrations.RunPython(enable_mandatory_auto_save, migrations.RunPython.noop),
    ]
