from datetime import timedelta
from io import StringIO
import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.db.migrations.recorder import MigrationRecorder
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from requests import Response

from .device_push import _queue_pending_notifications, deliver_push_notifications, public_key
from .maintenance_alerts import generate_alerts
from .models import AppUpdateRelease, DevicePushDelivery, DevicePushSubscription, MaintenanceNotification, PdfMarker, PdfPlan


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class DeviceNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        accounts = get_user_model().objects
        cls.admin = accounts.create_superuser('admin', first_name='Ana')
        cls.worker = accounts.create_user('worker')
        cls.viewer = accounts.create_user('viewer')
        cls.inactive = accounts.create_user('inactive', is_active=False)

    def setUp(self):
        self.client.force_login(self.admin)
        self.worker_client = Client(enforce_csrf_checks=True)
        self.worker_client.force_login(self.worker)
        self.inbox = reverse('notifications')
        self.compose = reverse('compose_announcement')
        self.subscription = reverse('push_subscription')
        self.worker_client.get(self.inbox)

    def enable(self, client, suffix='worker-device', host='fcm.googleapis.com'):
        return client.post(self.subscription, {
            'endpoint': f'https://{host}/fcm/send/{suffix}',
            'keys': {'p256dh': public_key(), 'auth': 'AAAAAAAAAAAAAAAAAAAAAA'},
        }, content_type='application/json', HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)

    def announce(self, **recipients):
        return self.client.post(self.compose, {'title': 'Corte eléctrico', 'message': 'Aviso de prueba', **recipients})

    def test_app_update_notifications_are_disabled_and_purged(self):
        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        MaintenanceNotification.objects.create(
            recipient=self.worker, kind=MaintenanceNotification.Kind.UPDATE, day=timezone.localdate(),
            sender_name='planimetry cl', message='Versión anterior',
        )
        call_command('publish_app_update', stdout=StringIO())
        self.assertFalse(MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.UPDATE).exists())
        self.assertNotContains(self.worker_client.get(self.inbox), 'Nueva actualización disponible')
        self.assertNotContains(self.worker_client.get(self.inbox), 'href="/?actualizar=1"')
        # Even if a legacy UPDATE row is inserted directly, inbox and push never surface or send it.
        MaintenanceNotification.objects.create(
            recipient=self.worker, kind=MaintenanceNotification.Kind.UPDATE, day=timezone.localdate(),
            sender_name='planimetry cl', message='Versión residual',
        )
        with patch('mobileApp.device_push.webpush') as push:
            deliver_push_notifications()
            push.assert_not_called()
        self.assertFalse(MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.UPDATE).exists())
        self.assertEqual(AppUpdateRelease.objects.count(), 0)

    def test_notification_ttl_24h_and_exemptions_until_confirmed(self):
        from .models import DefectRepair, MaintenanceSubmission, UserProfile
        UserProfile.objects.create(user=self.admin, rut='12345678-5', role='administrator', is_primary_administrator=True)
        supervisor = get_user_model().objects.create_superuser('ttl_sup', password='test')
        UserProfile.objects.create(user=supervisor, rut='11111111-1', role='administrator')
        other_admin = get_user_model().objects.create_superuser('ttl_other_admin', password='test')
        UserProfile.objects.create(user=other_admin, rut='22222222-2', role='administrator')
        sup_client = Client()
        sup_client.force_login(supervisor)
        other_admin_client = Client()
        other_admin_client.force_login(other_admin)

        now = timezone.now()
        old_time = now - timedelta(hours=25)
        fresh_time = now - timedelta(hours=23)
        today = timezone.localdate()

        expirable_old = [
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.GENERAL, recipient=self.worker, day=today,
                title='General vencida', message='Expirada', created_at=old_time,
            ),
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.REPLY, recipient=self.worker, day=today,
                message='Respuesta vencida', created_at=old_time,
            ),
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.CONFIRMED, recipient=self.worker, day=today,
                maintenance_key=uuid4(), message='Confirmada vencida', created_at=old_time,
            ),
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.LOW_STOCK, recipient=self.worker, day=today,
                title='Stock vencido', message='Viejo', created_at=old_time,
            ),
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.REMINDER, recipient=self.worker, responsible=self.worker,
                maintenance_key=uuid4(), day=today, plan_name='P', button_name='B', created_at=old_time,
            ),
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.DEFECT, recipient=self.worker, day=today,
                title='Borrado', message='Viejo', button_deleted=True, created_at=old_time,
            ),
        ]
        fresh_general = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.GENERAL, recipient=self.worker, day=today,
            title='General vigente', message='Activa', created_at=fresh_time,
        )
        fresh_stock = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.LOW_STOCK, recipient=self.worker, day=today,
            title='Stock vigente', message='Activo', created_at=fresh_time,
        )

        # Exempt >24h notices.
        plan = PdfPlan.objects.create(name='Planta TTL', size=0)
        mkey = uuid4()
        PdfMarker.objects.create(
            plan=plan, label='Bomba TTL', page=1, x=0.5, y=0.5, maintenance_key=mkey,
            last_maintenance=today - timedelta(days=10), next_maintenance=today - timedelta(days=1),
            maintenance_responsibles=[self.worker.username],
            maintenance_supervisors=[self.admin.username, supervisor.username],
        )
        overdue = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.ALERT, recipient=self.worker, responsible=self.worker,
            maintenance_key=mkey, last_maintenance=today - timedelta(days=10), due_date=today - timedelta(days=1),
            day=today, plan_name=plan.name, button_name='Bomba TTL', created_at=old_time,
        )
        retry = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.RETRY, recipient=self.admin, responsible=self.admin,
            maintenance_key=uuid4(), day=today, plan_name=plan.name, button_name='Retry TTL', created_at=old_time,
        )
        submission = MaintenanceSubmission.objects.create(
            maintenance_key=mkey, submitted_by=self.worker, status=MaintenanceSubmission.Status.PENDING,
            last_maintenance=today - timedelta(days=10), due_date=today - timedelta(days=1),
            plan_name=plan.name, button_name='Bomba TTL', responsible_name='Worker', title='Mantención lista',
        )
        review = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REVIEW, recipient=self.admin, review_report=submission,
            maintenance_key=mkey, day=today, plan_name=plan.name, button_name='Bomba TTL', created_at=old_time,
        )
        defect_key = uuid4()
        PdfMarker.objects.create(
            plan=plan, label='Motor TTL', page=1, x=0.2, y=0.2, maintenance_key=defect_key,
            maintenance_responsibles=[self.worker.username],
            maintenance_supervisors=[self.admin.username, supervisor.username],
        )
        defect_primary = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.DEFECT, recipient=self.admin, day=today,
            maintenance_key=defect_key, title='Eje', sender_name='Worker', plan_name=plan.name,
            button_name='Motor TTL', message='Urgencia 9/10 · Eje · Motor TTL', description='Vibración',
            created_at=old_time,
        )
        defect_sup = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.DEFECT, recipient=supervisor, day=today,
            maintenance_key=defect_key, title='Eje', sender_name='Worker', plan_name=plan.name,
            button_name='Motor TTL', message='Urgencia 9/10 · Eje · Motor TTL', description='Vibración',
            created_at=old_time,
        )
        repair_task = DefectRepair.objects.create(
            id=uuid4(), maintenance_key=defect_key, plan_key=plan.cloud_key, plan_name=plan.name,
            button_name='Motor TTL', piece='Rodamiento', defect='Ruido',
            assigned_by=self.admin, assignee=self.worker, assigner_name='Ana', assignee_name='Worker',
            status=DefectRepair.Status.REVIEW, attempt=1, performed_on=today,
            title='Cambio', description='Listo',
        )
        repair_notice = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REPAIR, recipient=self.worker, repair=repair_task,
            maintenance_key=defect_key, day=today, plan_name=plan.name, button_name='Motor TTL',
            message='Enviado a revisión', created_at=old_time,
        )
        inspect_notice = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.INSPECT, recipient=self.admin, repair=repair_task,
            maintenance_key=defect_key, day=today, plan_name=plan.name, button_name='Motor TTL',
            message='Validar arreglo', created_at=old_time,
        )

        # Trigger pruning via inbox, notification_changes, and deliver_push_notifications.
        self.worker_client.get(self.inbox)
        self.client.get(self.inbox)
        self.client.get(reverse('notification_changes'), {'revision': 'stale'})
        deliver_push_notifications()

        for old_notice in expirable_old:
            self.assertFalse(MaintenanceNotification.objects.filter(pk=old_notice.pk).exists(), old_notice.kind)
        self.assertTrue(MaintenanceNotification.objects.filter(pk=fresh_general.pk).exists())
        self.assertTrue(MaintenanceNotification.objects.filter(pk=fresh_stock.pk).exists())
        for kept in (overdue, retry, review, defect_primary, defect_sup, repair_notice, inspect_notice):
            self.assertTrue(MaintenanceNotification.objects.filter(pk=kept.pk).exists(), kept.kind)

        # Worker and unrelated admin cannot confirm defects; supervising admin clears both copies.
        confirm_url = reverse('confirm_defect_notification', args=[defect_sup.pk])
        self.assertEqual(self.worker_client.post(confirm_url, {'csrfmiddlewaretoken': self.worker_client.cookies['csrftoken'].value}).status_code, 403)
        self.assertEqual(other_admin_client.post(confirm_url).status_code, 403)
        self.assertRedirects(sup_client.post(confirm_url), self.inbox)
        self.assertFalse(MaintenanceNotification.objects.filter(pk__in=[defect_primary.pk, defect_sup.pk]).exists())

        # Accepting maintenance removes ALERT and REVIEW immediately.
        self.assertRedirects(self.client.post(reverse('decide_maintenance', args=[submission.pk]), {'decision': 'accept'}), self.inbox)
        self.assertFalse(MaintenanceNotification.objects.filter(pk__in=[overdue.pk, review.pk]).exists())

        # Accepting repair removes REPAIR, INSPECT, and companion DEFECT, leaving a 24h confirmation notice.
        companion_defect = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.DEFECT, recipient=self.admin, day=today,
            maintenance_key=defect_key, title='Rodamiento', sender_name='Worker', plan_name=plan.name,
            button_name='Motor TTL', message='Urgencia 9/10 · Rodamiento · Motor TTL', description='Ruido',
            created_at=old_time,
        )
        self.assertRedirects(self.client.post(reverse('review_repair', args=[repair_task.pk]), {
            'attempt': '1', 'repair_decision': 'accept',
        }), self.inbox)
        self.assertFalse(MaintenanceNotification.objects.filter(pk__in=[repair_notice.pk, inspect_notice.pk, companion_defect.pk]).exists())
        confirmation = MaintenanceNotification.objects.get(
            recipient=self.worker, kind=MaintenanceNotification.Kind.GENERAL, title='Arreglo confirmado',
        )
        MaintenanceNotification.objects.filter(pk=confirmation.pk).update(created_at=old_time)
        self.worker_client.get(self.inbox)
        self.assertFalse(MaintenanceNotification.objects.filter(pk=confirmation.pk).exists())

    def test_announcements_are_admin_only_and_selectable_or_broadcast(self):
        self.assertContains(self.client.get(reverse('management_panel')), self.compose)
        self.assertEqual(self.worker_client.get(self.compose).status_code, 403)
        self.assertContains(self.announce(), 'Selecciona uno o más usuarios', status_code=400)
        self.assertEqual(self.announce(recipients=[self.inactive.pk]).status_code, 400)
        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        self.assertTrue(self.worker_client.get(self.subscription).json()['registered'])

        self.assertRedirects(self.announce(recipients=[self.worker.pk]), self.compose)
        _queue_pending_notifications()
        only_worker = MaintenanceNotification.objects.get()
        self.assertEqual(only_worker.recipient, self.worker)
        self.assertEqual(DevicePushDelivery.objects.get().notification, only_worker)
        self.assertContains(self.worker_client.get(self.inbox), 'Corte eléctrico')
        self.assertNotContains(self.client.get(self.inbox), 'Corte eléctrico')

        self.assertRedirects(self.announce(all_users='on'), self.compose)
        _queue_pending_notifications()
        self.assertSetEqual(set(MaintenanceNotification.objects.exclude(pk=only_worker.pk).values_list(
            'recipient_id', flat=True)), {self.admin.pk, self.worker.pk, self.viewer.pk})
        self.assertEqual(DevicePushDelivery.objects.count(), 2)

    def test_dismissal_is_per_recipient_and_requires_a_confirmed_maintenance(self):
        self.announce(all_users='on')
        notice = MaintenanceNotification.objects.get(recipient=self.worker)
        dismiss = reverse('dismiss_notification', args=[notice.pk])
        self.assertContains(self.worker_client.get(self.inbox), dismiss)
        self.assertEqual(self.client.post(dismiss).status_code, 404)
        self.assertEqual(self.worker_client.get(dismiss).status_code, 405)
        self.assertEqual(self.worker_client.post(dismiss).status_code, 403)

        token = self.worker_client.cookies['csrftoken'].value
        self.assertRedirects(self.worker_client.post(dismiss, {'csrfmiddlewaretoken': token}), self.inbox)
        self.assertTrue(MaintenanceNotification.objects.filter(recipient=self.viewer).exists())
        self.assertFalse(MaintenanceNotification.objects.filter(recipient=self.worker).exists())

        maintenance = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.ALERT, recipient=self.worker, responsible=self.worker,
            maintenance_key=uuid4(), last_maintenance=timezone.localdate() - timedelta(days=10),
            due_date=timezone.localdate() - timedelta(days=1), day=timezone.localdate(),
        )
        dismiss = reverse('dismiss_notification', args=[maintenance.pk])
        self.assertNotContains(self.worker_client.get(self.inbox), dismiss)
        self.assertEqual(self.worker_client.post(dismiss, {'csrfmiddlewaretoken': token}).status_code, 403)
        for kind in [MaintenanceNotification.Kind.REMINDER, MaintenanceNotification.Kind.RETRY]:
            maintenance.kind = kind
            maintenance.save(update_fields=['kind'])
            self.assertEqual(self.worker_client.post(dismiss, {'csrfmiddlewaretoken': token}).status_code, 403)
        maintenance.kind = MaintenanceNotification.Kind.CONFIRMED
        maintenance.save(update_fields=['kind'])
        self.assertContains(self.worker_client.get(self.inbox), dismiss)
        self.assertRedirects(self.worker_client.post(dismiss, {'csrfmiddlewaretoken': token}), self.inbox)

        reply = MaintenanceNotification.objects.create(kind=MaintenanceNotification.Kind.REPLY, recipient=self.worker,
                                                       day=timezone.localdate(), message='Mensaje de Ana')
        dismiss = reverse('dismiss_notification', args=[reply.pk])
        self.assertContains(self.worker_client.get(self.inbox), dismiss)
        self.assertRedirects(self.worker_client.post(dismiss, {'csrfmiddlewaretoken': token}), self.inbox)

    def test_inbox_fragment_and_async_dismissal_preserve_permissions_and_revision(self):
        self.announce(recipients=[self.worker.pk])
        notice = MaintenanceNotification.objects.get(recipient=self.worker)
        dismiss = reverse('dismiss_notification', args=[notice.pk])
        fragment = self.inbox + '?partial=1'
        self.assertEqual(Client().get(fragment).status_code, 401)
        self.assertNotContains(self.client.get(fragment), 'Corte eléctrico')
        page = self.worker_client.get(fragment)
        self.assertContains(page, 'Corte eléctrico')
        self.assertNotContains(page, '<html')
        self.assertIn('no-store', page.headers['Cache-Control'])
        revision = page.context['inbox_revision']
        self.assertEqual(self.client.post(dismiss, HTTP_ACCEPT='application/json').status_code, 404)
        token = self.worker_client.cookies['csrftoken'].value
        response = self.worker_client.post(dismiss, HTTP_ACCEPT='application/json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 204)
        self.assertNotContains(self.worker_client.get(fragment), 'Corte eléctrico')
        self.assertEqual(self.worker_client.get(reverse('notification_changes'), {'revision': revision}).json(),
                         {'changed': True})

    def test_activation_sends_inbox_backlog_once_and_reactivation_only_sends_missed_items(self):
        self.announce(all_users='on')
        old_notice = MaintenanceNotification.objects.get(recipient=self.worker)
        old_notice.push_state = MaintenanceNotification.PushState.QUEUED
        old_notice.save(update_fields=['push_state'])
        self.announce(recipients=[self.worker.pk])
        pending_notice = MaintenanceNotification.objects.filter(recipient=self.worker).first()
        self.announce(recipients=[self.worker.pk])
        removed_notice = MaintenanceNotification.objects.filter(recipient=self.worker).first()
        token = self.worker_client.cookies['csrftoken'].value
        with patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            send.assert_not_called()
        self.assertContains(self.worker_client.get(self.inbox), 'Corte eléctrico', count=3)
        self.worker_client.post(reverse('dismiss_notification', args=[removed_notice.pk]), {'csrfmiddlewaretoken': token})

        with patch('mobileApp.notification_views.push_worker_wakeup.set') as wake, \
                self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.enable(self.worker_client).status_code, 204)
        wake.assert_called_once_with()

        with patch('mobileApp.device_push._send_summary') as send_summary, \
                patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            send.assert_not_called()
            send_summary.assert_called_once()
            self.assertEqual(send_summary.call_args.args[1], 'Notificaciones activadas')
            self.assertIn('Tienes 2 avisos pendientes en el buzón', send_summary.call_args.args[2])
            self.assertIn('2 anuncios', send_summary.call_args.args[2])
        self.assertEqual(MaintenanceNotification.objects.filter(
            recipient=self.worker, push_state=MaintenanceNotification.PushState.SENT,
        ).count(), 2)
        self.assertFalse(DevicePushDelivery.objects.exists())

        self.assertEqual(self.worker_client.delete(self.subscription, HTTP_X_CSRFTOKEN=token).status_code, 204)
        self.announce(recipients=[self.worker.pk])
        latest = MaintenanceNotification.objects.filter(recipient=self.worker).first()
        self.assertEqual(self.enable(self.worker_client, suffix='re-enabled-device').status_code, 204)
        self.assertEqual(self.enable(self.worker_client, suffix='re-enabled-device').status_code, 204)
        with patch('mobileApp.device_push._send') as send, \
                patch('mobileApp.device_push._send_summary') as send_summary:
            deliver_push_notifications()
            deliver_push_notifications()
            send_summary.assert_not_called()
            self.assertEqual([call.args[0].notification_id for call in send.call_args_list], [latest.pk])
        self.assertEqual(MaintenanceNotification.objects.get(recipient=self.viewer).push_state,
                         MaintenanceNotification.PushState.PENDING)

    def test_first_activation_summarizes_large_backlog_and_skips_hidden_notices(self):
        today = timezone.localdate()
        for idx in range(8):
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.ALERT, recipient=self.worker, responsible=self.worker,
                maintenance_key=uuid4(), day=today - timedelta(days=idx), plan_name='Planta', button_name=f'B{idx}',
            )
        for idx in range(3):
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.GENERAL, recipient=self.worker,
                day=today - timedelta(days=idx), title=f'Anuncio {idx}', message='Msg',
            )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.LOW_STOCK, recipient=self.worker,
            day=today, title='Stock bajo', message='Pernos',
        )
        hidden = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.ALERT, recipient=self.worker, responsible=self.admin,
            maintenance_key=uuid4(), day=today, plan_name='Planta', button_name='Oculto',
        )

        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        self.assertFalse(DevicePushDelivery.objects.exists())
        hidden.refresh_from_db()
        self.assertEqual(hidden.push_state, MaintenanceNotification.PushState.PENDING)
        self.assertEqual(MaintenanceNotification.objects.filter(
            recipient=self.worker, push_state=MaintenanceNotification.PushState.SENT,
        ).count(), 12)
        with patch('mobileApp.device_push._send_payload') as send_payload, \
                patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            send.assert_not_called()
            send_payload.assert_called_once()
            payload = send_payload.call_args.args[1]
            self.assertEqual(payload['title'], 'Notificaciones activadas')
            self.assertIn('Tienes 12 avisos pendientes en el buzón', payload['body'])
            self.assertIn('8 mantenciones', payload['body'])
            self.assertIn('3 anuncios', payload['body'])
            self.assertIn('1 repuesto', payload['body'])

        sub = DevicePushSubscription.objects.get(recipient=self.worker)
        self.assertEqual(sub.pending_summary, '')
        self.assertIsNone(sub.summary_available_at)
        self.announce(recipients=[self.worker.pk])
        new_notice = MaintenanceNotification.objects.filter(recipient=self.worker, title='Corte eléctrico').get()
        with patch('mobileApp.device_push._send') as send, \
                patch('mobileApp.device_push._send_digest') as send_digest:
            deliver_push_notifications()
            send_digest.assert_not_called()
            self.assertEqual([c.args[0].notification_id for c in send.call_args_list], [new_notice.pk])

    def test_activation_with_empty_backlog_sends_nothing_and_does_not_wake(self):
        with patch('mobileApp.notification_views.push_worker_wakeup.set') as wake, \
                self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.enable(self.worker_client).status_code, 204)
        wake.assert_not_called()
        sub = DevicePushSubscription.objects.get(recipient=self.worker)
        self.assertEqual(sub.pending_summary, '')
        self.assertIsNone(sub.summary_available_at)
        with patch('mobileApp.device_push._send_payload') as send_payload:
            deliver_push_notifications()
            send_payload.assert_not_called()

    def test_activation_summary_retries_on_429_clears_on_201_and_cleans_logged_out_device(self):
        self.announce(recipients=[self.worker.pk])
        self.announce(recipients=[self.worker.pk])
        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        sub = DevicePushSubscription.objects.get(recipient=self.worker)
        retry_resp = Response()
        retry_resp.status_code = 429
        retry_resp._content = b''
        with patch('mobileApp.device_push._PushSession.post', return_value=retry_resp) as post:
            deliver_push_notifications()
            self.assertEqual(post.call_count, 1)
            sub.refresh_from_db()
            self.assertTrue(sub.pending_summary)
            self.assertGreater(sub.summary_available_at, timezone.now())
            deliver_push_notifications()
            self.assertEqual(post.call_count, 1)

        ok_resp = Response()
        ok_resp.status_code = 201
        ok_resp._content = b''
        DevicePushSubscription.objects.filter(pk=sub.pk).update(summary_available_at=timezone.now())
        with patch('mobileApp.device_push._PushSession.post', return_value=ok_resp) as post:
            deliver_push_notifications()
            self.assertEqual(post.call_count, 1)
        sub.refresh_from_db()
        self.assertEqual(sub.pending_summary, '')
        self.assertIsNone(sub.summary_available_at)

        self.worker_client.delete(self.subscription, HTTP_X_CSRFTOKEN=self.worker_client.cookies['csrftoken'].value)
        self.announce(recipients=[self.worker.pk])
        self.announce(recipients=[self.worker.pk])
        self.assertEqual(self.enable(self.worker_client, suffix='logout-dev').status_code, 204)
        self.worker_client.logout()
        with patch('mobileApp.device_push._PushSession.post') as post:
            deliver_push_notifications()
            post.assert_not_called()
        self.assertFalse(DevicePushSubscription.objects.filter(recipient=self.worker).exists())

    def test_second_device_preserves_first_queue_and_key_rotation_does_not_reset_backlog(self):
        self.assertEqual(self.enable(self.worker_client, suffix='device-1').status_code, 204)
        self.announce(recipients=[self.worker.pk])
        self.announce(recipients=[self.worker.pk])
        _queue_pending_notifications()
        sub1 = DevicePushSubscription.objects.get(recipient=self.worker)
        self.assertEqual(DevicePushDelivery.objects.filter(subscription=sub1).count(), 2)

        # Key/endpoint rotation on the same active session must not wipe queue or emit summary.
        self.assertEqual(self.enable(self.worker_client, suffix='device-1-rotated').status_code, 204)
        sub1_rotated = DevicePushSubscription.objects.get(recipient=self.worker)
        self.assertEqual(sub1_rotated.pending_summary, '')
        self.assertEqual(MaintenanceNotification.objects.filter(
            recipient=self.worker, push_state=MaintenanceNotification.PushState.QUEUED,
        ).count(), 2)

        # A second device enabling while device 1 is active keeps device 1's queued rows intact.
        second_client = Client(enforce_csrf_checks=True)
        second_client.force_login(self.worker)
        second_client.get(self.inbox)
        self.assertEqual(self.enable(second_client, suffix='device-2').status_code, 204)
        sub2 = DevicePushSubscription.objects.get(recipient=self.worker, endpoint__endswith='device-2')
        self.assertIn('Tienes 2 avisos pendientes en el buzón', sub2.pending_summary)
        self.assertEqual(MaintenanceNotification.objects.filter(
            recipient=self.worker, push_state=MaintenanceNotification.PushState.QUEUED,
        ).count(), 2)

    def test_digest_groups_over_threshold_and_handles_over_40_same_day_alerts(self):
        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        today = timezone.localdate()
        for idx in range(45):
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.ALERT, recipient=self.worker, responsible=self.worker,
                maintenance_key=uuid4(), day=today, plan_name='Sala', button_name=f'Equipo {idx}',
            )
        retry_resp = Response()
        retry_resp.status_code = 429
        retry_resp._content = b''
        with patch('mobileApp.device_push._PushSession.post', return_value=retry_resp) as post:
            deliver_push_notifications()
            self.assertEqual(post.call_count, 1)
            self.assertEqual(DevicePushDelivery.objects.count(), 45)
            deliver_push_notifications()
            self.assertEqual(post.call_count, 1)

        DevicePushDelivery.objects.update(available_at=timezone.now())
        with patch('mobileApp.device_push._send_payload') as send_payload, \
                patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            send.assert_not_called()
            send_payload.assert_called_once()
            payload = send_payload.call_args.args[1]
            self.assertEqual(payload['title'], 'Tienes 45 avisos en el buzón')
            self.assertIn('45 mantenciones', payload['body'])
        self.assertFalse(DevicePushDelivery.objects.exists())
        self.assertEqual(MaintenanceNotification.objects.filter(
            recipient=self.worker, push_state=MaintenanceNotification.PushState.SENT,
        ).count(), 45)

    def test_individual_delivery_orders_newest_first_and_respects_threshold(self):
        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        today = timezone.localdate()
        oldest = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.GENERAL, recipient=self.worker,
            day=today - timedelta(days=5), title='Viejo', message='1',
        )
        middle = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.GENERAL, recipient=self.worker,
            day=today - timedelta(days=1), title='Medio', message='2',
        )
        newest = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.GENERAL, recipient=self.worker,
            day=today, title='Nuevo', message='3',
        )
        with patch('mobileApp.device_push._send') as send, \
                patch('mobileApp.device_push._send_digest') as send_digest:
            deliver_push_notifications()
            send_digest.assert_not_called()
            self.assertEqual([c.args[0].notification_id for c in send.call_args_list], [newest.pk, middle.pk, oldest.pk])

        # Exactly 4 simultaneous notices must collapse into 1 digest.
        for idx in range(4):
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.GENERAL, recipient=self.worker,
                day=today, title=f'Ráfaga {idx}', message='Msg',
            )
        with patch('mobileApp.device_push._send') as send, \
                patch('mobileApp.device_push._send_digest') as send_digest:
            deliver_push_notifications()
            send.assert_not_called()
            send_digest.assert_called_once()
            self.assertEqual(len(send_digest.call_args.args[1]), 4)

    def test_device_push_select_for_update_avoids_nullable_joins(self):
        from pathlib import Path

        source = (Path(__file__).resolve().parent / 'device_push.py').read_text(encoding='utf-8')
        for line in source.splitlines():
            if 'select_for_update' in line and 'select_related' in line:
                self.fail(f'Unexpected select_for_update + select_related on same query: {line}')

    def test_web_push_encryption_transient_retry_and_logged_out_device(self):
        self.assertEqual(self.enable(self.worker_client, host='fcm.googleapis.com.example.org').status_code, 400)
        self.assertEqual(self.worker_client.post(self.subscription, {}, content_type='application/json').status_code, 403)
        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        self.announce(recipients=[self.worker.pk])
        response = Response()
        response.status_code = 429
        response._content = b''
        with patch('mobileApp.device_push._PushSession.post', return_value=response) as post:
            deliver_push_notifications()
            sent = post.call_args.kwargs
            self.assertIn('k=' + public_key(), sent['headers']['Authorization'])
            self.assertEqual(sent['headers']['content-encoding'], 'aes128gcm')
            self.assertNotIn(b'Aviso de prueba', sent['data'])
            self.assertGreater(DevicePushDelivery.objects.get().available_at, timezone.now())
            deliver_push_notifications()
            self.assertEqual(post.call_count, 1)

        response.status_code = 201
        DevicePushDelivery.objects.update(available_at=timezone.now())
        with patch('mobileApp.device_push._PushSession.post', return_value=response) as post:
            deliver_push_notifications()
            self.assertEqual(post.call_count, 1)
        self.assertFalse(DevicePushDelivery.objects.exists())

        self.announce(recipients=[self.worker.pk])
        self.worker_client.logout()
        with patch('mobileApp.device_push._PushSession.post') as post:
            deliver_push_notifications()
            post.assert_not_called()
        self.assertFalse(DevicePushSubscription.objects.exists())

    def test_maintenance_queues_only_new_reminders_and_overdue_events(self):
        self.assertEqual(self.enable(self.worker_client).status_code, 204)
        today = timezone.localdate()
        plan = PdfPlan.objects.create(name='Sala de bombas', size=0)
        PdfMarker.objects.create(
            plan=plan, label='Bomba', page=1, x=0.5, y=0.5, maintenance_key=uuid4(),
            last_maintenance=today - timedelta(days=15), next_maintenance=today,
            maintenance_responsibles=[self.worker.username], maintenance_supervisors=[self.admin.username],
        )
        generate_alerts(today=today)
        with patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            self.assertEqual(send.call_args.args[0].notification.kind, MaintenanceNotification.Kind.REMINDER)

        generate_alerts(today=today + timedelta(days=1))
        with patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            self.assertEqual(send.call_args.args[0].notification.kind, MaintenanceNotification.Kind.ALERT)

        generate_alerts(today=today + timedelta(days=2))
        with patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            send.assert_not_called()

    def test_notification_producers_wake_push_worker_and_intervals_are_low_latency(self):
        from . import device_push, maintenance_alerts

        self.assertLessEqual(maintenance_alerts.PUSH_POLL_INTERVAL, 15)
        self.assertLessEqual(maintenance_alerts.MAINTENANCE_CHECK_INTERVAL, 60)
        self.assertLessEqual(device_push.RETRY_DELAY, timedelta(seconds=60))

        today = timezone.localdate()
        plan = PdfPlan.objects.create(name='Compresores', size=0)
        PdfMarker.objects.create(
            plan=plan, label='Compresor 1', page=1, x=0.25, y=0.25, maintenance_key=uuid4(),
            last_maintenance=today - timedelta(days=15), next_maintenance=today - timedelta(days=1),
            maintenance_responsibles=[self.worker.username], maintenance_supervisors=[self.admin.username],
        )

        with patch('mobileApp.maintenance_alerts.push_worker_wakeup.set') as wake, \
                self.captureOnCommitCallbacks(execute=True):
            generate_alerts(today=today)
        wake.assert_called()

        alert = MaintenanceNotification.objects.get(
            recipient=self.admin, kind=MaintenanceNotification.Kind.ALERT,
        ) if MaintenanceNotification.objects.filter(
            recipient=self.admin, kind=MaintenanceNotification.Kind.ALERT,
        ).exists() else MaintenanceNotification.objects.create(
            recipient=self.admin, kind=MaintenanceNotification.Kind.ALERT,
            responsible=self.worker, responsible_name='worker',
            maintenance_key=plan.markers.first().maintenance_key,
            last_maintenance=today - timedelta(days=15), due_date=today - timedelta(days=1),
            plan_name=plan.name, button_name='Compresor 1', day=today,
        )
        with patch('mobileApp.maintenance_views.push_worker_wakeup.set') as wake, \
                self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(reverse('reply_to_notification', args=[alert.pk]), {'message': 'Revisar hoy'})
        self.assertEqual(resp.status_code, 302)
        wake.assert_called()

        with patch('mobileApp.notification_views.push_worker_wakeup.set') as wake, \
                self.captureOnCommitCallbacks(execute=True):
            resp = self.announce(recipients=[self.worker.pk])
        self.assertEqual(resp.status_code, 302)
        wake.assert_called()

    def test_generate_all_workspaces_delivers_push_before_cleanup_and_can_skip_cleanup(self):
        from . import maintenance_alerts

        order = []
        with (
            patch('mobileApp.maintenance_alerts.prune_expired_notifications'),
            patch('mobileApp.maintenance_alerts.generate_alerts'),
            patch('mobileApp.maintenance_reports.restore_pending_review_notices'),
            patch('mobileApp.maintenance_alerts.deliver_push_notifications', side_effect=lambda **kw: order.append('push')),
            patch('mobileApp.maintenance_reports.cleanup_reports', side_effect=lambda: order.append('cleanup')),
        ):
            maintenance_alerts.generate_all_workspaces(check_maintenance=True)
        self.assertEqual(order, ['push', 'cleanup'])

        order.clear()
        with (
            patch('mobileApp.maintenance_alerts.prune_expired_notifications'),
            patch('mobileApp.maintenance_alerts.generate_alerts'),
            patch('mobileApp.maintenance_reports.restore_pending_review_notices'),
            patch('mobileApp.maintenance_alerts.deliver_push_notifications', side_effect=lambda **kw: order.append('push')),
            patch('mobileApp.maintenance_reports.cleanup_reports', side_effect=lambda: order.append('cleanup')),
        ):
            maintenance_alerts.generate_all_workspaces(check_maintenance=True, run_cleanup=False)
        self.assertEqual(order, ['push'])
