# Split data cleanup from schema migration 0065 so PostgreSQL creates the
# deferred created_at index without pending trigger events on DELETE.
from django.db import migrations


def cleanup_legacy_records(apps, schema_editor):
    MaintenanceNotification = apps.get_model('mobileApp', 'MaintenanceNotification')
    DeletedPlanRecord = apps.get_model('mobileApp', 'DeletedPlanRecord')
    MaintenanceNotification.objects.filter(kind='update').delete()
    DeletedPlanRecord.objects.all().delete()


class Migration(migrations.Migration):

    dependencies = [
        ('mobileApp', '0065_delete_plan_permission_and_notification_ttl'),
    ]

    operations = [
        migrations.RunPython(cleanup_legacy_records, migrations.RunPython.noop),
    ]
