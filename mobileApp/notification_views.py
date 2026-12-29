"""Compose general announcements and manage the current device's subscription."""
import json
from time import sleep

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods, require_POST

from .authorization import is_administrator
from .cloud_projects import CloudUnavailable
from .company_brand import brand_context
from .device_push import _active_session_keys, format_summary_body, public_key, push_worker_wakeup, validate_subscription
from .maintenance_alerts import account_name, prune_expired_notifications, touch_inboxes
from .models import DevicePushDelivery, DevicePushSubscription, MaintenanceNotification
from .notification_recipients import recipient_catalog
from .pwa import asset_version
from .tenant_runtime import workspace, workspace_user


class AnnouncementForm(forms.Form):
    title = forms.CharField(label='Título', max_length=120, widget=forms.TextInput(attrs={'class': 'form-control'}))
    message = forms.CharField(label='Mensaje', max_length=2000,
                              widget=forms.Textarea(attrs={'class': 'form-control', 'rows': 5}))
    all_users = forms.BooleanField(label='Todos los usuarios', required=False,
                                   widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}))
    recipients = forms.MultipleChoiceField(label='Usuarios', required=False, widget=forms.CheckboxSelectMultiple)

    def __init__(self, recipients, data=None):
        super().__init__(data)
        self.fields['recipients'].choices = [(key, label) for key, (_, label) in recipients.items()]

    def clean(self):
        values = super().clean()
        if 'recipients' in values and not (values['all_users'] or values['recipients']):
            self.add_error('recipients', 'Selecciona uno o más usuarios o marca «Todos los usuarios».')
        return values


@require_http_methods(['GET', 'POST'])
@never_cache
def compose_announcement(request):
    if not is_administrator(request.user):
        return HttpResponse('Solo los administradores pueden crear notificaciones.', status=403)
    company = workspace.get()
    try:
        catalog = recipient_catalog(company, include_rut=True, refresh_shared=True)
    except (CloudUnavailable, ValidationError):
        return HttpResponse('No se pudo consultar la lista de usuarios. Intenta de nuevo.', status=503)
    form = AnnouncementForm(catalog, request.POST if request.method == 'POST' else None)
    if request.method == 'POST' and form.is_valid():
        selection = catalog if form.cleaned_data['all_users'] else form.cleaned_data['recipients']
        if not selection:
            form.add_error('recipients', 'No hay usuarios activos para notificar.')
        else:
            with transaction.atomic():
                recipients = [catalog[key][0] for key in selection]
                if company:
                    recipients = [workspace_user(account) for account in recipients]
                recipient_ids = sorted({user.pk for user in recipients})
                try:
                    items = MaintenanceNotification.objects.bulk_create([
                        MaintenanceNotification(recipient_id=recipient_id, kind=MaintenanceNotification.Kind.GENERAL,
                                                day=timezone.localdate(), sender_name=account_name(request.user),
                                                title=form.cleaned_data['title'], message=form.cleaned_data['message'])
                        for recipient_id in recipient_ids
                    ], batch_size=500)
                except IntegrityError:
                    form.add_error('recipients', 'Uno de los destinatarios ya no existe. Recarga la página e intenta nuevamente.')
                    items = None
                else:
                    touch_inboxes(recipient_ids)
                    transaction.on_commit(push_worker_wakeup.set)
            if items is not None:
                count = len(items)
                messages.success(request, 'Notificación enviada a 1 usuario.' if count == 1
                                 else f'Notificación enviada a {count} usuarios.')
                return redirect('compose_announcement')
    return render(request, 'mobileApp/compose_announcement.html', {
        'form': form, 'asset_version': asset_version(),
        **(company.brand if company else brand_context()),
    }, status=400 if form.errors else 200)


@transaction.atomic
def _dismiss_notification(user, notification_id):
    from .accounts import is_primary_administrator
    from .maintenance_reports import button_users, published_button
    from .models import PdfMarker
    item = get_object_or_404(MaintenanceNotification.objects.select_for_update(),
                            pk=notification_id, recipient=user)
    dismissible = item.can_dismiss
    if not dismissible and item.kind == MaintenanceNotification.Kind.DEFECT and not item.button_deleted:
        if not is_administrator(user):
            dismissible = True
        elif not is_primary_administrator(user):
            button = published_button(item.maintenance_key) if item.maintenance_key else PdfMarker.objects.filter(
                plan__draft_of__isnull=True, plan__name=item.plan_name, label=item.button_name,
            ).select_related('plan').first()
            if button is not None and user not in button_users(button, sync=True)[1]:
                dismissible = True
    if not dismissible:
        return False
    item.delete()
    touch_inboxes([user.pk])
    return True


@require_POST
@never_cache
def dismiss_notification(request, notification_id):
    if not request.user.is_authenticated or not request.user.is_active:
        return HttpResponse(status=403)
    for delay in (0, 0.025, 0.075):
        if delay:
            sleep(delay)
        try:
            dismissed = _dismiss_notification(request.user, notification_id)
            break
        except OperationalError as exc:
            # SQLite cannot upgrade a read transaction while another request writes.
            if connection.vendor != 'sqlite' or 'locked' not in str(exc).lower():
                raise
    else:
        return HttpResponse('No se pudo eliminar el aviso. Intenta nuevamente.', status=503)
    if not dismissed:
        return HttpResponse('La mantención debe confirmarse antes de retirar el aviso.', status=403)
    if request.headers.get('Accept') == 'application/json':
        return HttpResponse(status=204)
    return redirect('notifications')


@require_http_methods(['GET', 'POST', 'DELETE'])
@never_cache
def push_subscription(request):
    if not request.user.is_authenticated or not request.user.is_active or not request.session.session_key:
        return JsonResponse({'error': 'Inicia sesión para activar las notificaciones.'}, status=401)
    session_key = request.session.session_key
    subscriptions = DevicePushSubscription.objects.filter(recipient=request.user, session_key=session_key)
    if request.method == 'GET':
        return JsonResponse({'public_key': public_key(), 'registered': subscriptions.exists()})
    if request.method == 'DELETE':
        subscriptions.delete()
        return HttpResponse(status=204)
    try:
        if len(request.body) > 4096:
            raise ValueError('Subscription too large')
        data = validate_subscription(json.loads(request.body))
    except (ValueError, UnicodeError):
        return JsonResponse({'error': 'El navegador envió una suscripción no compatible.'}, status=400)
    try:
        with transaction.atomic():
            existing = subscriptions.select_for_update(no_key=True).first()
            if existing is None or any(getattr(existing, key) != value for key, value in data.items()):
                pending_summary = ''
                summary_available_at = None
                should_wake = False
                if existing is None:
                    prune_expired_notifications(recipient=request.user)
                    other_keys = set(
                        DevicePushSubscription.objects.filter(recipient=request.user)
                        .exclude(session_key=session_key)
                        .values_list('session_key', flat=True)
                    )
                    had_other_subscription = bool(other_keys and _active_session_keys(other_keys, None))
                    backlog = MaintenanceNotification.objects.filter(
                        recipient=request.user,
                    ).exclude(push_state=MaintenanceNotification.PushState.SENT)
                    visible_kinds = list(
                        backlog.filter(MaintenanceNotification.inbox_visibility())
                        .order_by('-day', '-pk')
                        .values_list('pk', 'kind')
                    )
                    if len(visible_kinds) >= 2:
                        pending_summary = format_summary_body(kind for _, kind in visible_kinds)
                        summary_available_at = timezone.now()
                        should_wake = True
                        if not had_other_subscription:
                            backlog_pks = [pk for pk, _ in visible_kinds]
                            for offset in range(0, len(backlog_pks), 500):
                                chunk = backlog_pks[offset:offset + 500]
                                DevicePushDelivery.objects.filter(notification_id__in=chunk).delete()
                                MaintenanceNotification.objects.filter(pk__in=chunk).update(
                                    push_state=MaintenanceNotification.PushState.SENT,
                                )
                    elif len(visible_kinds) == 1 and not had_other_subscription:
                        MaintenanceNotification.objects.filter(pk=visible_kinds[0][0]).update(
                            push_state=MaintenanceNotification.PushState.PENDING,
                        )
                        should_wake = True
                    DevicePushSubscription.objects.create(
                        recipient=request.user,
                        session_key=session_key,
                        pending_summary=pending_summary,
                        summary_available_at=summary_available_at,
                        **data,
                    )
                else:
                    # Update rotated subscription keys in place to avoid cascading delivery deletion.
                    for field, value in data.items():
                        setattr(existing, field, value)
                    existing.save(update_fields=list(data.keys()))
                if should_wake:
                    transaction.on_commit(push_worker_wakeup.set)
    except IntegrityError:
        return JsonResponse({'error': 'Vuelve a activar las notificaciones en este dispositivo.'}, status=409)
    return HttpResponse(status=204)
