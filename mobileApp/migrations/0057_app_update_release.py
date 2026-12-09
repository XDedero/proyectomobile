from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('mobileApp', '0056_project_sync_receipt')]

    operations = [
        migrations.CreateModel(
            name='AppUpdateRelease',
            fields=[('fingerprint', models.CharField(max_length=64, primary_key=True, serialize=False))],
        ),
        migrations.AlterField(
            model_name='maintenancenotification',
            name='kind',
            field=models.CharField(max_length=9, choices=[
                ('alert', 'Mantención vencida'), ('reminder', 'Mantención próxima'),
                ('reply', 'Mensaje de administración'), ('general', 'Notificación general'),
                ('retry', 'Mantención por completar'), ('confirmed', 'Mantención confirmada'),
                ('review', 'Mantención realizada'), ('defect', 'Desperfecto de mantención'),
                ('repair', 'Arreglo asignado'), ('inspect', 'Arreglo por validar'),
                ('update', 'Nueva actualización disponible'),
            ]),
        ),
    ]
