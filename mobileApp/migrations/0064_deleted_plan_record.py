from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('mobileApp', '0063_devicepushsubscription_pending_summary_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='DeletedPlanRecord',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('cloud_key', models.CharField(blank=True, db_index=True, default='', max_length=80)),
                ('cloud_origin', models.CharField(blank=True, db_index=True, default='', max_length=128)),
                ('excel_id', models.CharField(blank=True, default='', max_length=128)),
                ('plan_name', models.CharField(blank=True, default='', max_length=255)),
                ('scope', models.CharField(choices=[('global', 'Global'), ('local', 'Local')], default='global', max_length=16)),
                ('deleted_at', models.DateTimeField(auto_now_add=True, db_index=True)),
                ('deleted_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'ordering': ['-deleted_at', '-id'],
                'indexes': [models.Index(fields=['-deleted_at', '-id'], name='deleted_plan_recent_idx')],
            },
        ),
    ]
