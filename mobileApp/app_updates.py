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
    """App update notifications are disabled; purge any legacy update notices."""
    stale = MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.UPDATE)
    recipients = sorted(set(stale.values_list('recipient_id', flat=True)))
    if recipients:
        stale.delete()
        touch_inboxes(recipients)
    return 0
