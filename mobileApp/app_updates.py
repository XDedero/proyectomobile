"""Record and broadcast distinct releases after the application migrations run."""
from functools import lru_cache
from hashlib import sha256

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

from .maintenance_alerts import touch_inboxes
from .models import AppUpdateRelease, MaintenanceNotification


@lru_cache(maxsize=1)
def code_fingerprint():
    """Use deployment contents so a restart and a docs-only commit keep the same version."""
    base = settings.BASE_DIR
    paths = [
        base / 'manage.py', base / 'requirements.txt', base / 'start.sh',
        base / 'build.sh', base / 'gunicorn.conf.py', base / 'schema.sql',
        base / 'init_admin.py', base / 'scripts' / 'prepare_runtime.py',
    ]
    for directory in ('mobileApp', 'proyectomobile', 'supabase/migrations'):
        paths.extend(path for path in (base / directory).rglob('*')
                     if path.is_file() and path.suffix not in ('.pyc', '.pyo')
                     and '__pycache__' not in path.parts and not path.name.startswith('test'))
    signature = sha256()
    for path in sorted(paths):
        signature.update(path.relative_to(base).as_posix().encode())
        signature.update(b'\0')
        signature.update(sha256(path.read_bytes()).digest())
    return signature.hexdigest()


def release_fingerprint():
    migrations = MigrationRecorder(connection).migration_qs.order_by('app', 'name').values_list('app', 'name')
    labels = [f'{app}.{name}' for app, name in migrations]
    return sha256('\n'.join([code_fingerprint(), *labels]).encode()).hexdigest()


@transaction.atomic
def publish_release(*, company_accounts=None):
    from .tenant_runtime import workspace_user

    _, created = AppUpdateRelease.objects.get_or_create(fingerprint=release_fingerprint())
    if not created:
        return 0
    if company_accounts is None:
        users = get_user_model().objects.filter(is_active=True).values_list('pk', flat=True)
    else:
        users = [user.pk for account in company_accounts if (user := workspace_user(account)).is_active]
    recipients = sorted(set(users))
    day = timezone.localdate()
    MaintenanceNotification.objects.bulk_create([
        MaintenanceNotification(
            recipient_id=recipient, kind=MaintenanceNotification.Kind.UPDATE, day=day, sender_name='planimetry cl',
            message='Hay una nueva versión de planimetry cl. Pulsa Actualizar para cargarla en este dispositivo.',
        ) for recipient in recipients
    ], batch_size=500)
    touch_inboxes(recipients)
    return len(recipients)
