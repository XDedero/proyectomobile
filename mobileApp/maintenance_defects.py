"""Validate reported defects and send alerts when those changes are published."""
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .accounts import is_primary_administrator
from .device_push import push_worker_wakeup
from .maintenance_alerts import account_name, button_name, touch_inboxes
from .models import CompanyAdminSetup, MaintenanceNotification
from .notification_recipients import recipient_catalog
from .tenant_runtime import workspace, workspace_user


def clean_defects(rows, *, keep_recipients=True):
    if not isinstance(rows, list):
        raise ValidationError('La lista de desperfectos no es válida.')
    result, keys = [], set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValidationError('El desperfecto no es válido.')
        key, value = row.get('key'), row.get('value')
        if not isinstance(key, str) or not 1 <= len(key.strip()) <= 100:
            raise ValidationError('Ingresa el nombre de la pieza (hasta 100 caracteres).')
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= 2000:
            raise ValidationError('Describe el desperfecto (hasta 2.000 caracteres).')
        key = key.strip()
        if key.casefold() in keys:
            raise ValidationError('Registra cada pieza una sola vez.')
        keys.add(key.casefold())
        urgency = row.get('urgency')
        if type(urgency) not in (int, float) or not 1 <= urgency <= 10:
            raise ValidationError('Indica una urgencia entre 1 y 10.')
        recipient = row.get('recipient', '') if keep_recipients else ''
        if not isinstance(recipient, str) or len(recipient) > 64:
            raise ValidationError('El usuario elegido para la alerta no es válido.')
        result.append({'key': key, 'value': value.strip(), 'urgency': urgency, 'recipient': recipient})
    return result


def notify_defects(changes, sender, *, catalog=None):
    pending = []
    for button, before in changes:
        previous = {row['key'].casefold(): row for row in before}
        for row in button.maintenance_defects:
            old = previous.get(row['key'].casefold(), {})
            updated = any(row[field] != old.get(field) for field in ('key', 'value', 'urgency'))
            primary = updated and row['urgency'] > 7
            selected = row['recipient'] if updated or row['recipient'] != old.get('recipient') else ''
            if primary or selected:
                pending.append((button, row, primary, selected))
    if not pending:
        return

    company = workspace.get()
    if catalog is None:
        catalog = recipient_catalog(company)
    primary_key = next((key for key, (account, _) in catalog.items()
                        if (isinstance(account, CompanyAdminSetup) if company else is_primary_administrator(account))), None)
    if primary_key is None and any(primary for _, _, primary, _ in pending):
        raise ValidationError('Se necesita un administrador principal activo para enviar la alerta de urgencia.')
    if any(selected and selected not in catalog for _, _, _, selected in pending):
        raise ValidationError('El usuario elegido ya no está disponible. Selecciona otra cuenta para la alerta.')
    sender_name = account_name(sender)
    day = timezone.localdate()
    recipients, names, notices = {}, {}, []
    for button, row, primary, selected in pending:
        recipient_keys = {key for key in (selected, primary_key if primary else None) if key}
        if button.pk not in names:
            names[button.pk] = button_name(button)
        name = names[button.pk]
        urgency = str(float(row['urgency'])).replace('.', ',')
        for key in sorted(recipient_keys):
            if key not in recipients:
                account = catalog[key][0]
                recipients[key] = workspace_user(account).pk if company else account.pk
            notices.append(MaintenanceNotification(
                kind=MaintenanceNotification.Kind.DEFECT, recipient_id=recipients[key], day=day,
                sender_name=sender_name, plan_name=button.plan.name, button_name=name,
                message=f"Urgencia {urgency}/10 · {row['key']} · {name}", description=row['value'],
            ))
    MaintenanceNotification.objects.bulk_create(notices, batch_size=500)
    touch_inboxes(recipients.values())
    transaction.on_commit(push_worker_wakeup.set)
