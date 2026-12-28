from copy import copy
from datetime import date, timedelta
from io import BytesIO
import json
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from PIL import Image

from .cloud_projects import open_cloud_project
from .device_push import deliver_push_notifications, public_key
from .maintenance import next_date
from .maintenance_alerts import generate_alerts
from .maintenance_reports import cleanup_reports, restore_pending_review_notices
from .maintenance_storage import EvidenceUnavailable
from .models import (
    ButtonCategory, DefectRepair, LatestMaintenance, MaintenanceNotification, MaintenanceSubmission,
    PdfMarker, SavedPiece, UserProfile, WorkbookDocument,
)
from .motor_service import template_bytes
from .project_service import import_project
from .test_pdf import pdf_upload
from .tests import plan_fixture


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class MaintenanceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user('plan-owner', first_name='Dueño')
        cls.creator = users.create_user('button-creator', first_name='María', last_name='Soto')
        UserProfile.objects.create(user=cls.creator, rut='11111111-1', role=UserProfile.Role.WORKER)
        cls.admin = users.create_superuser('admin', first_name='Ana', last_name='Rojas')
        cls.other_admin = users.create_superuser('other-admin')
        cls.category = ButtonCategory.objects.create(name='Bombas')
        cls.optional = ButtonCategory.objects.create(name='Sensores', maintenance_required=False)
        cls.schedule = {'last_date': '2026-09-26', 'interval': 2, 'unit': 'months'}

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=directory))
        self.today = self.enterContext(patch('django.utils.timezone.localdate', return_value=date(2026, 11, 26)))
        self.client.force_login(self.owner)

    def post(self, url, data=None, client=None):
        return (client or self.client).post(url, data or {}, content_type='application/json')

    def plan(self, kind='pdf'):
        response = plan_fixture(self.client, kind, pdf_upload())
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def button_payload(self, kind='pdf', maintenance=None, category=None):
        return {'page': 1, 'x': .25, 'y': .35, 'label': 'Bomba de agua',
                'origin': 'blank', 'category_id': str((category or self.category).pk),
                'maintenance': maintenance}

    def add_button(self, kind, plan, client=None, maintenance=None, category=None):
        response = self.post(plan['markers_url'], self.button_payload(kind, maintenance, category), client=client)
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['marker']

    def test_daily_alerts_for_the_actual_button_creator_and_legacy_replies(self):
        plan = self.plan('pdf')
        self.assertEqual(self.post(plan['permissions_url'], {'grants': [{'user_id': self.creator.pk, 'level': 'add'}]}).status_code, 200)
        creator_client = Client()
        creator_client.force_login(self.creator)
        draft = self.post(plan['draft_url'], client=creator_client).json()['plan']
        marker = self.add_button('pdf', draft, creator_client, self.schedule)
        self.assertEqual(marker['maintenance']['next_date'], '2026-11-26')
        self.assertEqual(creator_client.get(marker['details_url']).json()['maintenance'], marker['maintenance'])

        # Mandatory auto-save writes live immediately on the published plan.
        self.assertEqual(self.post(draft['save_project_url'], client=creator_client).status_code, 200)
        call_command('generate_maintenance_alerts')
        self.assertFalse(MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.ALERT).exists())
        self.today.return_value = date(2026, 11, 27)
        self.assertTrue(creator_client.get(marker['details_url']).json()['maintenance']['overdue'])
        call_command('generate_maintenance_alerts')
        alerts = MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.ALERT).order_by('day', 'id')
        ids = set(alerts.values_list('pk', flat=True))
        self.assertEqual(alerts.count(), 1)
        self.assertFalse(alerts.exclude(day=date(2026, 11, 27)).exists())
        self.today.return_value = date(2026, 11, 28)
        call_command('generate_maintenance_alerts')
        call_command('generate_maintenance_alerts')
        self.assertEqual(set(alerts.values_list('pk', flat=True)), ids)
        self.assertEqual(alerts.get(recipient=self.creator).day, date(2026, 11, 28))
        self.assertFalse(alerts.filter(recipient=self.owner).exists())

        inbox = reverse('notifications')
        admin_client = Client(enforce_csrf_checks=True)
        admin_client.force_login(self.admin)
        page = admin_client.get(inbox)
        self.assertNotContains(page, 'Bomba de agua')
        worker_page = creator_client.get(inbox)
        for value in ('Bomba de agua', 'Bombas', plan['name'], 'María Soto'):
            self.assertContains(worker_page, value)
        original_alert = alerts.get()
        alert = self.legacy_notice(original_alert, self.admin)
        reply = reverse('reply_to_notification', args=[alert.pk])
        self.assertEqual(creator_client.post(reply, {'message': 'Intento'}).status_code, 403)
        self.assertEqual(admin_client.post(reply, {'message': 'Falta token'}).status_code, 403)
        admin_client.get(reverse('index'))
        token = admin_client.cookies['csrftoken'].value
        other_alert = self.legacy_notice(original_alert, self.other_admin)
        self.assertEqual(admin_client.post(reverse('reply_to_notification', args=[other_alert.pk]),
                                          {'message': 'Privado', 'csrfmiddlewaretoken': token}).status_code, 404)
        message = 'Confirma la revisión de la bomba, por favor.'
        self.assertRedirects(admin_client.post(reply, {'message': message, 'csrfmiddlewaretoken': token}), inbox)
        self.assertContains(creator_client.get(inbox), message)
        self.assertNotContains(self.client.get(inbox), message)
        self.assertContains(creator_client.get(inbox), 'Ana Rojas')
        self.today.return_value = date(2026, 11, 29)
        page = creator_client.get(inbox)
        self.assertContains(page, 'Mantención vencida', count=1)
        self.assertContains(page, 'datetime="2026-11-29"')
        self.assertContains(page, message)
        self.assertEqual(MaintenanceNotification.objects.get(kind=MaintenanceNotification.Kind.REPLY).reply_to_id, alert.pk)

    @staticmethod
    def legacy_notice(original, recipient):
        original = copy(original)
        original.pk = None
        original.recipient = recipient
        original.save(force_insert=True)
        return original

    def test_monthly_reminder_appears_two_days_before_due_for_responsible(self):
        self.today.return_value = date(2026, 11, 25)
        plan = self.plan('pdf')
        draft = self.post(plan['draft_url']).json()['plan']
        self.add_button('pdf', draft, maintenance={'last_date': '2026-10-28', 'interval': 1, 'unit': 'months'})
        reminder_day = date(2026, 11, 26)
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)
        inbox = reverse('notifications')
        self.assertContains(self.client.get(inbox), 'Aún no tienes notificaciones.')

        self.today.return_value = reminder_day
        page = self.client.get(inbox)
        self.assertContains(page, 'Mantención próxima')
        self.assertContains(page, 'Bomba de agua')
        self.assertContains(page, plan['name'])
        self.assertContains(page, '28-11-2026')
        self.assertNotContains(page, 'Mantención vencida')
        reminders = MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.REMINDER)
        self.assertEqual(set(reminders.values_list('recipient_id', flat=True)),
                         {self.owner.pk})
        admin = Client()
        admin.force_login(self.admin)
        self.assertNotContains(admin.get(inbox), 'Mantención próxima')
        other_user = Client()
        other_user.force_login(self.creator)
        self.assertContains(other_user.get(inbox), 'Aún no tienes notificaciones.')

        for day in (26, 27, 28, 29, 30):
            generate_alerts(today=date(2026, 11, day))
        self.assertEqual(reminders.count(), 1)
        self.assertFalse(reminders.exclude(day=reminder_day, due_date=date(2026, 11, 28)).exists())
        for recipient in (self.owner,):
            alert = MaintenanceNotification.objects.get(kind=MaintenanceNotification.Kind.ALERT, recipient=recipient)
            self.assertEqual(alert.day, date(2026, 11, 30))

    def test_publishing_maintenance_clears_only_the_overdue_alert_and_restarts_the_cycle(self):
        plan = self.plan('pdf')
        draft = self.post(plan['draft_url']).json()['plan']
        marker = self.add_button('pdf', draft, maintenance=self.schedule)
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)
        self.today.return_value = date(2026, 11, 28)
        generate_alerts()
        alerts = MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.ALERT)
        self.assertEqual(alerts.count(), 1)
        admin = Client()
        admin.force_login(self.admin)
        reply_url = reverse('reply_to_notification', args=[self.legacy_notice(alerts.get(), self.admin).pk])
        message = 'Se requiere revisar el motor.'
        self.assertRedirects(admin.post(reply_url, {'message': message}), reverse('notifications'))
        change = self.post(marker['details_url'], {
            'maintenance': {'last_date': '2026-11-28', 'interval': 2, 'unit': 'months'},
        })
        self.assertEqual(change.status_code, 200, change.content)
        self.assertEqual(change.json()['maintenance']['next_date'], '2027-01-28')
        # Live schedule update immediately clears overdue alerts while preserving administrator reply history.
        self.assertFalse(alerts.exists())
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)
        self.assertFalse(alerts.exists())
        page = self.client.get(reverse('notifications'))
        self.assertContains(page, message)
        self.assertNotContains(page, 'Mantención vencida')
        generate_alerts(today=date(2027, 1, 28))
        self.assertFalse(alerts.exists())
        generate_alerts(today=date(2027, 1, 29))
        self.assertEqual(alerts.count(), 1)
        self.assertFalse(alerts.exclude(day=date(2027, 1, 29), due_date=date(2027, 1, 28)).exists())

    def test_validation_and_calendar_frequencies(self):
        self.assertEqual(next_date(date(2026, 1, 31), 1, 'months'), date(2026, 2, 28))
        self.assertEqual(next_date(date(2024, 2, 29), 1, 'years'), date(2025, 2, 28))
        self.assertEqual(next_date(date(2026, 11, 26), 1, 'weeks'), date(2026, 12, 3))
        self.assertEqual(next_date(date(2026, 11, 26), 2, 'days'), date(2026, 11, 28))
        plan = self.plan('pdf')
        marker = self.add_button('pdf', plan, category=self.optional)
        for changes in ({'interval': 0}, {'last_date': '2026-11-27'}, {'interval': True}, {'unit': 'hours'}):
            response = self.post(marker['details_url'], {'maintenance': {**self.schedule, **changes}})
            self.assertEqual(response.status_code, 400, response.content)
        self.assertIsNone(PdfMarker.objects.get(pk=marker['id']).next_maintenance)
        self.assertEqual(self.post(marker['details_url'], {'maintenance': self.schedule}).status_code, 200)
        self.assertIsNone(self.post(marker['details_url'], {'maintenance': None}).json()['maintenance'])

    def test_published_defects_notify_the_selected_user_and_escalate_above_seven(self):
        UserProfile.objects.create(user=self.admin, rut='22222222-2', role=UserProfile.Role.ADMINISTRATOR,
                                   is_primary_administrator=True)
        reader = get_user_model().objects.create_user('defect-reader')
        UserProfile.objects.create(user=reader, rut='33333333-3', role=UserProfile.Role.VIEWER)
        clients = {user.pk: Client() for user in (reader, self.admin)}
        for user in (reader, self.admin):
            client = clients[user.pk]
            client.force_login(user)
            registered = self.post(reverse('push_subscription'), {
                'endpoint': f'https://fcm.googleapis.com/fcm/send/defect-{user.pk}',
                'keys': {'p256dh': public_key(), 'auth': 'AAAAAAAAAAAAAAAAAAAAAA'},
            }, client=client)
            self.assertEqual(registered.status_code, 204)

        plan = self.plan('pdf')
        draft = self.post(plan['draft_url']).json()['plan']
        marker = self.add_button('pdf', draft, category=self.optional)
        defects = [
            {'key': 'Sello', 'value': 'Hay una fuga', 'urgency': 7.0, 'recipient': str(reader.pk)},
            {'key': 'Eje', 'value': 'La pieza vibra', 'urgency': 7.01, 'recipient': str(self.admin.pk)},
            {'key': 'Rotor', 'value': 'Aspa doblada', 'urgency': 8, 'recipient': str(reader.pk)},
            {'key': 'Carcasa', 'value': 'Pintura rayada', 'urgency': 1, 'recipient': ''},
        ]
        result = self.post(marker['details_url'], {'maintenance_defects': defects})
        self.assertEqual(result.status_code, 200, result.content)
        self.assertTrue(result.json()['button']['has_maintenance_defects'])
        self.assertEqual(MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.DEFECT).count(), 4)

        published = self.post(draft['save_project_url'])
        self.assertEqual(published.status_code, 200, published.content)
        published_marker = self.client.get(plan['detail_url']).json()['markers'][0]
        read_client = clients[reader.pk]
        details = read_client.get(published_marker['details_url']).json()
        self.assertEqual([row['key'] for row in details['maintenance_defects']], ['Sello', 'Eje', 'Rotor', 'Carcasa'])
        self.assertNotIn('recipient', details['maintenance_defects'][0])
        self.assertNotIn('defect_recipient_options', details)
        self.assertEqual(self.post(published_marker['details_url'], {'maintenance_defects': []}, client=read_client).status_code, 403)
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)
        self.assertEqual(MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.DEFECT).count(), 4)
        for user, visible, absent in ((reader, 'Hay una fuga', 'La pieza vibra'),
                                      (self.admin, 'La pieza vibra', 'Hay una fuga')):
            inbox = clients[user.pk].get(reverse('notifications'))
            self.assertContains(inbox, visible)
            self.assertContains(inbox, 'Aspa doblada')
            self.assertNotContains(inbox, absent)
            self.assertNotContains(inbox, 'Pintura rayada')
        with patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            deliver_push_notifications()
        self.assertCountEqual([call.args[0].notification.recipient_id for call in send.call_args_list],
                              [reader.pk, reader.pk, self.admin.pk, self.admin.pk])

    def test_defect_validation_and_updates_on_a_button(self):
        plan = self.plan('pdf')
        marker = self.add_button('pdf', plan, category=self.optional)
        url = marker['details_url']
        defect = {'key': 'Sello', 'value': 'Fuga', 'urgency': 7, 'recipient': str(self.creator.pk)}
        for rows in ([{**defect, 'urgency': 0}], [{**defect, 'urgency': 10.1}], [{**defect, 'urgency': float('inf')}],
                     [{**defect, 'urgency': True}], [{**defect, 'recipient': '99999'}],
                     [defect, {**defect, 'key': ' sello '}]):
            self.assertEqual(self.post(url, {'maintenance_defects': rows}).status_code, 400)
        self.assertFalse(MaintenanceNotification.objects.exists())
        self.assertEqual(self.post(url, {'maintenance_defects': [defect]}).status_code, 200)
        self.assertEqual(self.post(url, {'maintenance_defects': [defect]}).status_code, 200)
        self.assertEqual(MaintenanceNotification.objects.get().recipient, self.creator)
        edited = self.post(url, {'maintenance_defects': []})
        self.assertFalse(edited.json()['button']['has_maintenance_defects'])
        self.assertEqual(self.client.get(url).json()['maintenance_defects'], [])

    def test_repair_assignments_and_independent_review_decisions(self):
        from .maintenance_defects import restore_defects
        from .repair_evidence import cleanup_repair_evidence

        drive = self.enterContext(patch('mobileApp.repair_evidence.EvidenceDrive')).return_value
        drive.reserve.side_effect = lambda count: [uuid4().hex for _ in range(count)]
        self.enterContext(patch('mobileApp.repair_views.EvidenceDrive', return_value=drive))
        drive.download.return_value = b'private-jpeg'

        plan = self.plan('pdf')
        admin, worker, other = Client(), Client(), Client()
        admin.force_login(self.admin)
        worker.force_login(self.creator)
        other.force_login(self.other_admin)
        for fixed, maintained in ((False, False), (True, False), (False, True), (True, True)):
            with self.subTest(fixed=fixed, maintained=maintained):
                marker = self.add_button('pdf', plan, maintenance=self.schedule)
                row = {'key': 'Eje', 'value': 'Ruido', 'urgency': 7, 'recipient': str(self.creator.pk), 'assign_repair': True}
                self.assertEqual(self.post(marker['details_url'], {'maintenance_defects': [row]}).status_code, 403)
                changed = self.post(marker['details_url'], {'maintenance_defects': [row]}, admin)
                self.assertEqual(changed.status_code, 200, changed.content)
                snapshot = changed.json()['maintenance_defects']
                task = DefectRepair.objects.get(pk=snapshot[0]['repair_id'])
                pinned = task.notices.get()
                submit = reverse('submit_repair', args=[task.pk])
                review = reverse('review_repair', args=[task.pk])
                self.assertContains(worker.get(reverse('notifications')), submit)
                self.assertEqual(worker.post(reverse('dismiss_notification', args=[pinned.pk])).status_code, 403)
                self.assertEqual(worker.post(reverse('decline_repair', args=[task.pk])).status_code, 403)
                self.assertEqual(self.post(marker['details_url'], {'maintenance_defects': []}, admin).status_code, 400)
                self.assertEqual(other.post(submit).status_code, 404)
                LatestMaintenance.objects.create(pk=task.maintenance_key, title='Anterior', performed_on=date(2026, 9, 26))
                report = {'attempt': 0, 'title': 'Eje reparado', 'description': 'Se cambió el eje', 'full_maintenance': 'on',
                          'maintenance_title': 'Revisión general', 'maintenance_description': 'Se inspeccionó el motor'}
                worker.post(submit, {**report, 'images': self.evidence(), 'maintenance_images': self.evidence()})
                self.assertEqual(task.photos.count(), 2)
                page = admin.get(reverse('notifications'))
                self.assertContains(page, review)
                photo = reverse('repair_image', args=[task.photos.first().pk])
                self.assertContains(page, photo)
                self.assertEqual(admin.get(photo).status_code, 200)
                self.assertEqual(other.get(photo).status_code, 404)
                self.assertEqual(other.post(review).status_code, 404)
                decisions = {'attempt': 1, 'repair_decision': 'accept' if fixed else 'reject',
                             'maintenance_decision': 'accept' if maintained else 'reject',
                             'repair_feedback': 'Revisar eje', 'maintenance_feedback': 'Falta lubricar'}
                self.assertRedirects(admin.post(review, decisions), reverse('notifications'))
                task.refresh_from_db()
                self.assertEqual(task.status, 'done' if fixed else 'open')
                self.assertEqual(task.maintenance_result, 'accepted' if maintained else 'rejected')
                self.assertFalse(task.photos.exists())
                cleanup_repair_evidence()
                self.assertTrue(drive.delete.called)
                if fixed:
                    self.assertFalse(task.notices.exists())
                else:
                    self.assertEqual(task.notices.get().pk, pinned.pk)
                button = admin.get(marker['details_url']).json()
                self.assertEqual(bool(button['maintenance_defects']), not fixed)
                self.assertEqual(button['latest_maintenance']['title'], 'Revisión general' if maintained else 'Anterior')
                history = reverse('repair_history')
                delete = reverse('delete_repair_history', args=[task.pk])
                if fixed:
                    self.assertContains(admin.get(history), delete)
                    self.assertNotContains(worker.get(history), delete)
                    self.assertEqual(worker.post(delete, {'confirm': 'yes'}).status_code, 403)
                    self.assertEqual(admin.post(delete).status_code, 400)
                    self.assertRedirects(admin.post(delete, {'confirm': 'yes'}), history)
                    self.assertEqual(restore_defects(snapshot, restore=True), [])
                else:
                    inbox = worker.get(reverse('notifications'))
                    self.assertContains(inbox, 'Revisar eje')
                    if not maintained:
                        self.assertContains(inbox, 'Falta lubricar')
                    worker.post(submit, {'attempt': 1, 'title': 'Corregido', 'description': 'Comprobado'})
                    self.assertContains(admin.get(reverse('notifications')), review)
                    admin.post(review, decisions)
                    task.refresh_from_db()
                    self.assertEqual(task.status, 'review')
                    admin.post(review, {'attempt': 2, 'repair_decision': 'accept'})
                    task.refresh_from_db()
                    self.assertEqual(task.status, 'done')

    def test_admin_recipient_can_decline_published_draft_assignment(self):
        plan = self.plan('pdf')
        self.client.force_login(self.admin)
        draft = self.post(plan['draft_url']).json()['plan']
        marker = self.add_button('pdf', draft, category=self.optional)
        row = {'key': 'Fusible', 'value': 'Quemado', 'urgency': 5, 'recipient': str(self.other_admin.pk)}
        self.post(marker['details_url'], {'maintenance_defects': [row]})
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)
        row['assign_repair'] = True
        self.assertEqual(self.post(marker['details_url'], {'maintenance_defects': [row]}).status_code, 200)
        # Mandatory auto-save assigns repair immediately on the live button.
        self.assertTrue(DefectRepair.objects.exists())
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)
        task = DefectRepair.objects.get()
        decline = reverse('decline_repair', args=[task.pk])
        self.assertEqual(self.client.post(decline).status_code, 404)
        self.client.force_login(self.other_admin)
        self.assertContains(self.client.get(reverse('notifications')), decline)
        self.assertRedirects(self.client.post(decline), reverse('notifications'))
        self.assertFalse(DefectRepair.objects.exists())
        self.client.force_login(self.admin)
        defect = self.client.get(marker['details_url']).json()['maintenance_defects'][0]
        self.assertNotIn('repair_id', defect)
        self.assertContains(self.client.get(reverse('notifications')), 'declinó el arreglo')

    def test_unscheduled_repair_recovers_from_photo_failure_and_confirms_general_maintenance(self):
        from .models import RepairEvidence
        from .repair_evidence import cleanup_repair_evidence

        self.client.force_login(self.admin)
        plan = self.plan('pdf')
        marker = self.add_button('pdf', plan, category=self.optional)
        result = self.post(marker['details_url'], {'maintenance_defects': [
            {'key': 'Motor', 'value': 'Desgaste', 'urgency': 3, 'recipient': str(self.creator.pk), 'assign_repair': True}]})
        self.assertEqual(result.status_code, 200, result.content)
        task = DefectRepair.objects.get()
        self.client.force_login(self.creator)
        submit = reverse('submit_repair', args=[task.pk])
        report = {'attempt': 0, 'title': 'Cambio', 'description': 'Pieza instalada', 'performed_on': '2026-11-25', 'full_maintenance': 'on',
                  'maintenance_title': 'Limpieza', 'maintenance_description': 'Equipo completo'}
        with patch('mobileApp.repair_evidence.EvidenceDrive') as drive:
            drive.return_value.reserve.return_value = ['file-id-photo']
            drive.return_value.upload.side_effect = EvidenceUnavailable('Carga incompleta')
            self.assertContains(self.client.post(submit, {**report, 'images': self.evidence()}, follow=True), 'Carga incompleta')
            self.assertFalse(task.notices.filter(kind='inspect').exists())
            cleanup_repair_evidence()
            drive.return_value.delete.assert_called_once_with('file-id-photo')
            self.assertFalse(RepairEvidence.objects.exists())
        self.client.post(submit, report)
        self.client.force_login(self.admin)
        self.client.post(reverse('review_repair', args=[task.pk]),
                         {'attempt': 1, 'repair_decision': 'accept', 'maintenance_decision': 'accept'})
        details = self.client.get(marker['details_url']).json()
        self.assertEqual(details['maintenance_defects'], [])
        self.assertIsNone(details['maintenance'])
        self.assertEqual(details['latest_maintenance']['title'], 'Limpieza')
        self.assertEqual(details['latest_maintenance']['performed_on'], '2026-11-25')
        self.assertTrue(self.client.get(plan['detail_url']).json()['markers'][0]['has_unscheduled_maintenance_result'])

    def test_backdated_monthly_schedule_shows_overdue_and_keeps_actual_due_date_for_inbox(self):
        today, due = date(2026, 11, 26), date(2026, 8, 26)
        plan = self.plan('pdf')
        marker = self.add_button('pdf', plan, maintenance={'last_date': '2026-07-26', 'interval': 1, 'unit': 'months'})
        self.assertEqual(marker['maintenance'], {
            'last_date': '2026-07-26', 'interval': 1, 'unit': 'months', 'overdue': True, 'next_date': None,
        })
        self.assertEqual(PdfMarker.objects.get(pk=marker['id']).next_maintenance, due)
        generate_alerts()
        for recipient in (self.owner,):
            alert = MaintenanceNotification.objects.get(recipient=recipient)
            self.assertEqual((alert.day, alert.due_date), (today, due))
        self.today.return_value = today + timedelta(days=7)
        page = self.client.get(reverse('notifications'))
        self.assertContains(page, 'Mantención vencida', count=1)
        self.assertContains(page, '26-08-2026')
        self.assertContains(page, 'datetime="2026-12-03"')
        self.assertEqual(MaintenanceNotification.objects.count(), 1)

    def test_admin_controls_category_requirement_and_buttons_enforce_it(self):
        admin_client = Client()
        admin_client.force_login(self.admin)
        url = reverse('manage_category')
        self.assertTrue(self.post(url, {'name': 'Compresores'}, admin_client).json()['maintenance_required'])
        result = self.post(url, {'id': str(self.optional.pk), 'name': self.optional.name, 'maintenance_required': False},
                           admin_client)
        self.assertIs(result.json()['maintenance_required'], False)
        result = self.post(url, {'name': 'Regla inválida', 'maintenance_required': 'false'}, admin_client)
        self.assertEqual(result.status_code, 400)
        plan = self.plan('pdf')
        self.assertEqual(self.post(plan['markers_url'], self.button_payload('pdf')).status_code, 400)
        marker = self.add_button('pdf', plan, category=self.optional)
        self.assertFalse(marker['maintenance_required'])
        self.assertIsNone(marker['maintenance'])
        category = {'action': 'set_category', 'category_id': str(self.category.pk)}
        self.assertEqual(self.post(marker['assign_url'], category).status_code, 400)
        self.assertEqual(self.post(marker['assign_url'], {**category, 'maintenance': self.schedule}).status_code, 200)
        details = self.client.get(marker['details_url']).json()
        self.assertTrue(details['maintenance_required'])
        self.assertEqual(details['maintenance']['next_date'], '2026-11-26')
        self.assertEqual(self.post(marker['details_url'], {'maintenance': None}).status_code, 400)

        copy = {**self.button_payload('pdf'), 'origin': 'copy', 'copy_button_id': marker['id']}
        self.assertEqual(self.post(plan['markers_url'], copy).status_code, 400)
        result = self.post(plan['markers_url'], {**copy, 'maintenance': self.schedule})
        self.assertEqual(result.status_code, 201, result.content)
        self.assertEqual(result.json()['marker']['maintenance']['next_date'], '2026-11-26')

    def test_publication_enforces_the_latest_category_policy_for_new_assignments(self):
        plan = self.plan('pdf')
        legacy = self.add_button('pdf', plan, category=self.optional)
        ButtonCategory.objects.filter(pk=self.optional.pk).update(maintenance_required=True)
        # With mandatory live auto-save, creating a new unscheduled button under the updated category is rejected immediately.
        self.assertEqual(self.post(plan['markers_url'], self.button_payload('pdf', category=self.optional)).status_code, 400)
        marker = self.add_button('pdf', plan, category=self.optional, maintenance=self.schedule)
        self.assertEqual(self.post(marker['details_url'], {'maintenance': None}).status_code, 400)
        self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
        existing = self.client.get(legacy['details_url']).json()
        self.assertTrue(existing['maintenance_required'])
        self.assertIsNone(existing['maintenance'])

    def test_category_inherited_from_a_saved_piece_also_requires_maintenance(self):
        def piece(name, category):
            workbook = WorkbookDocument.objects.create(name=name + '.xlsx', content=template_bytes())
            return SavedPiece.objects.create(name=name, name_key=name, fingerprint=name, category=category, workbook=workbook)

        optional_piece = piece('Sensor', self.optional)
        required_piece = piece('Bomba', self.category)
        plan = self.plan('pdf')
        payload = self.button_payload('pdf', category=self.optional)
        self.assertEqual(self.post(plan['markers_url'], {**payload, 'origin': 'piece',
                                                         'saved_piece_id': required_piece.pk}).status_code, 400)
        marker = self.add_button('pdf', plan, category=self.optional)
        self.assertEqual(self.post(marker['assign_url'], {'saved_piece_id': required_piece.pk}).status_code, 400)
        self.assertEqual(self.post(marker['assign_url'], {'saved_piece_id': optional_piece.pk}).status_code, 200)
        record = PdfMarker.objects.get(pk=marker['id'])
        source = record.source_workbook
        sheet = next(name for name, info in source.source_pieces.items() if info['id'] == str(required_piece.uuid))
        selection = {'action': 'select_source', 'source_sheet': sheet, 'source_workbook_id': source.pk}
        self.assertEqual(self.post(marker['assign_url'], selection).status_code, 400)
        self.assertEqual(self.post(marker['details_url'], {'maintenance': self.schedule}).status_code, 200)
        self.assertEqual(self.post(marker['assign_url'], selection).status_code, 200)
        record.refresh_from_db()
        self.assertEqual(record.category_id, self.category.pk)

    def test_cloud_restore_preserves_responsibility_but_independent_import_gets_its_own_schedule(self):
        plan = self.plan('pdf')
        marker = self.add_button('pdf', plan, maintenance=self.schedule)
        result = self.client.get(plan['export_project_url'])
        self.assertEqual(result.status_code, 200)
        content = b''.join(result.streaming_content)
        with ZipFile(BytesIO(content)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            source = archive.read('plan/source.pdf')
            workbook = archive.read('workbooks/w1.xlsx')
        project = {'name': 'Plano.pdf', 'excelId': 'cloud-workbook', 'excelName': 'Plano.xlsx', 'date': '2026-11-26'}
        metadata = {'name': manifest['name'], 'markers': manifest['markers']}
        with patch('mobileApp.cloud_projects.read_cloud_snapshot',
                   return_value=(project, source, workbook, metadata, manifest, '')):
            restored, _ = open_cloud_project('cloud-plan', self.admin)
        original = PdfMarker.objects.get(pk=marker['id'])
        from_cloud = restored.markers.get()
        self.assertEqual(from_cloud.next_maintenance, original.next_maintenance)
        self.assertEqual(from_cloud.maintenance_key, original.maintenance_key)
        self.assertEqual(from_cloud.button_creator, self.owner.username)
        generate_alerts(today=date(2026, 11, 27))
        self.assertEqual(MaintenanceNotification.objects.filter(kind='alert').count(), 1)

        _, copy = import_project(SimpleUploadedFile('copia.planproj', content), self.creator)
        independent = copy.markers.get()
        self.assertEqual(independent.next_maintenance, original.next_maintenance)
        self.assertNotEqual(independent.maintenance_key, original.maintenance_key)
        self.assertEqual(independent.button_creator, self.creator.username)

    def report_fixture(self):
        plan = self.plan('pdf')
        marker = self.add_button('pdf', plan, maintenance=self.schedule)
        button = PdfMarker.objects.get(pk=marker['id'])
        button.button_creator = self.creator.username
        button.save(update_fields=['button_creator'])
        self.today.return_value = date(2026, 11, 27)
        generate_alerts()
        inbox = reverse('notifications')
        notice = MaintenanceNotification.objects.get(recipient=self.creator)
        worker = Client()
        worker.force_login(self.creator)
        admin = Client()
        admin.force_login(self.admin)
        return plan, marker, button, inbox, notice, worker, admin

    @staticmethod
    def evidence():
        buffer = BytesIO()
        Image.new('RGB', (24, 24), 'blue').save(buffer, format='PNG')
        return SimpleUploadedFile('evidencia.png', buffer.getvalue(), content_type='image/png')

    def test_report_review_rejection_resubmission_and_latest_approval(self):
        plan, marker, button, inbox, notice, worker, admin = self.report_fixture()
        old_draft = self.post(plan['draft_url']).json()['plan']
        LatestMaintenance.objects.create(maintenance_key=button.maintenance_key, title='Previo',
                                         description='Trabajo anterior', performed_on=button.last_maintenance)
        submit = reverse('submit_maintenance', args=[notice.pk])
        photos = ['evidencia_1', 'evidencia_2', 'evidencia_3']
        self.assertContains(worker.get(inbox), 'Informar mantención realizada', count=1)
        self.assertEqual(self.client.post(submit, {'title': 'Ajeno'}).status_code, 404)
        with patch('mobileApp.maintenance_reports.EvidenceDrive') as storage:
            drive = storage.return_value
            drive.reserve.return_value = photos
            self.assertRedirects(worker.post(submit, {'title': 'Inspección', 'description': 'Primer informe',
                                                      'images': [self.evidence() for _ in photos]}), inbox)
            pending = MaintenanceSubmission.objects.get()
            drive.reserve.assert_called_once_with(3)
            self.assertEqual([call.args[0] for call in drive.upload.call_args_list], photos)
            self.assertTrue(all(call.args[1].startswith(b'\xff\xd8') for call in drive.upload.call_args_list))
            self.assertContains(worker.get(inbox), 'Reporte en espera de revisión.')
            self.assertNotContains(worker.get(inbox), 'Informar mantención realizada')
            self.assertContains(admin.get(inbox), 'Inspección')
            self.assertContains(admin.get(inbox), 'Primer informe')
            self.assertContains(admin.get(inbox), 'alt="Ver imagen', count=3)
            self.assertRedirects(worker.post(submit, {'title': 'Duplicado'}), inbox)
            self.assertEqual(MaintenanceSubmission.objects.count(), 1)
            image = reverse('maintenance_image', args=[pending.pk, 1])
            decision = reverse('decide_maintenance', args=[pending.pk])
            self.assertEqual(worker.get(image).status_code, 403)
            self.assertEqual(worker.post(decision, {'decision': 'accept'}).status_code, 403)
            with patch('mobileApp.maintenance_views.EvidenceDrive', return_value=drive):
                drive.download.return_value = b'image'
                response = admin.get(image)
                self.assertEqual(response.content, b'image')
                self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertRedirects(admin.post(decision, {'decision': 'reject'}), inbox)
            self.assertEqual([call.args[0] for call in drive.delete.call_args_list], photos)
            self.assertEqual(admin.get(image).status_code, 404)
        self.assertFalse(MaintenanceSubmission.objects.exists())
        self.assertEqual(LatestMaintenance.objects.get().title, 'Previo')
        retry = MaintenanceNotification.objects.get(recipient=self.creator, kind='retry')
        self.assertContains(worker.get(inbox), 'Volver a enviar mantención', count=1)
        self.assertRedirects(worker.post(reverse('submit_maintenance', args=[retry.pk]),
                                         {'title': 'Inspección terminada'}), inbox)
        pending = MaintenanceSubmission.objects.get()
        self.assertRedirects(admin.post(reverse('decide_maintenance', args=[pending.pk]), {'decision': 'accept'}), inbox)
        latest = LatestMaintenance.objects.get()
        self.assertEqual((latest.title, latest.description, latest.performed_on),
                         ('Inspección terminada', '', date(2026, 11, 27)))
        self.assertEqual(MaintenanceNotification.objects.get(recipient=self.creator).kind, 'confirmed')
        self.assertEqual(self.post(old_draft['save_project_url']).status_code, 200)
        button.refresh_from_db()
        self.assertEqual(button.next_maintenance, date(2027, 1, 27))
        self.assertEqual(worker.get(marker['details_url']).json()['latest_maintenance']['title'], latest.title)

    def test_report_validates_evidence_and_retries_drive_cleanup_after_approval(self):
        _, _, button, inbox, notice, worker, admin = self.report_fixture()
        submit = reverse('submit_maintenance', args=[notice.pk])
        invalid = [
            {'title': ' '},
            {'title': 'Exceso', 'images': [self.evidence() for _ in range(4)]},
            {'title': 'Engaño', 'images': [SimpleUploadedFile('fake.png', b'not an image')]},
        ]
        with patch('mobileApp.maintenance_reports.EvidenceDrive') as storage:
            for payload in invalid:
                self.assertRedirects(worker.post(submit, payload), inbox)
            self.assertFalse(MaintenanceSubmission.objects.exists())
            storage.assert_not_called()
            drive = storage.return_value
            drive.reserve.return_value = ['evidencia_1']
            drive.delete.side_effect = EvidenceUnavailable('Fallo transitorio')
            self.assertRedirects(worker.post(submit, {'title': 'Trabajo', 'description': 'Listo',
                                                      'images': [self.evidence()]}), inbox)
            report = MaintenanceSubmission.objects.get()
            decision = reverse('decide_maintenance', args=[report.pk])
            self.assertRedirects(admin.post(decision, {'decision': 'accept'}), inbox)
            replay = admin.post(decision, {'decision': 'accept'}, follow=True)
            self.assertRedirects(replay, inbox)
            self.assertContains(replay, 'Esta mantención ya fue revisada o ya no está disponible.')
            self.assertEqual(LatestMaintenance.objects.get(pk=button.maintenance_key).description, 'Listo')
            report.refresh_from_db()
            self.assertEqual((report.status, report.title, report.drive_images), ('cleanup', '', ['evidencia_1']))
            drive.delete.side_effect = None
            cleanup_reports()
            self.assertFalse(MaintenanceSubmission.objects.exists())

    def check_approval_notifications(self, *, with_photo):
        _, _, button, inbox, notice, worker, admin = self.report_fixture()
        for client, name in ((admin, 'supervisor'), (worker, 'worker')):
            result = client.post(reverse('push_subscription'), {
                'endpoint': f'https://fcm.googleapis.com/fcm/send/{name}',
                'keys': {'p256dh': public_key(), 'auth': 'AAAAAAAAAAAAAAAAAAAAAA'},
            }, content_type='application/json')
            self.assertEqual(result.status_code, 204)

        payload = {'title': 'Bomba revisada', 'description': 'Trabajo completado.'}
        if with_photo:
            payload['images'] = [self.evidence()]
        with patch('mobileApp.maintenance_reports.EvidenceDrive') as storage:
            storage.return_value.reserve.return_value = ['evidencia_1']
            self.assertRedirects(worker.post(reverse('submit_maintenance', args=[notice.pk]), payload), inbox)
            self.assertEqual(storage.return_value.upload.call_count, int(with_photo))
            report = MaintenanceSubmission.objects.get(status=MaintenanceSubmission.Status.PENDING)
            review = MaintenanceNotification.objects.get(review_report=report)
            self.assertEqual((review.kind, review.recipient_id), (MaintenanceNotification.Kind.REVIEW, self.admin.pk))
            self.assertFalse(review.can_dismiss)
            supervisor_inbox = admin.get(inbox)
            self.assertContains(supervisor_inbox, 'Mantención realizada')
            self.assertContains(supervisor_inbox, 'Bomba revisada')
            self.assertContains(supervisor_inbox, 'alt="Ver imagen', count=int(with_photo))
            unrelated = Client()
            unrelated.force_login(self.other_admin)
            self.assertNotContains(unrelated.get(inbox), 'Bomba revisada')
            with patch('mobileApp.device_push._send') as send:
                deliver_push_notifications()
                review_deliveries = [call.args[0] for call in send.call_args_list
                                     if call.args[0].notification.kind == MaintenanceNotification.Kind.REVIEW]
                self.assertEqual([delivery.subscription.recipient_id for delivery in review_deliveries], [self.admin.pk])

            if with_photo:
                # Approval still reaches the original sender after a reassignment.
                button.maintenance_responsibles = [self.owner.username]
                button.save(update_fields=['maintenance_responsibles'])
            decision = reverse('decide_maintenance', args=[report.pk])
            self.assertRedirects(admin.post(decision, {'decision': 'accept'}), inbox)
            self.assertEqual(storage.return_value.delete.call_count, int(with_photo))
        self.assertFalse(MaintenanceNotification.objects.filter(pk=review.pk).exists())
        self.assertContains(worker.get(inbox), 'Tu mantención fue aceptada con éxito.')
        self.assertNotContains(admin.get(inbox), 'Aceptar mantención')
        self.assertRedirects(admin.post(decision, {'decision': 'accept'}), inbox)
        worker_confirmation = MaintenanceNotification.objects.get(recipient=self.creator, kind='confirmed')
        with patch('mobileApp.device_push._send') as send:
            deliver_push_notifications()
            worker_deliveries = [call.args[0].notification_id for call in send.call_args_list
                                 if call.args[0].subscription.recipient_id == self.creator.pk]
            self.assertEqual(worker_deliveries, [worker_confirmation.pk])

    def test_review_and_confirmation_are_sent_without_photo(self):
        self.check_approval_notifications(with_photo=False)

    def test_review_and_confirmation_are_sent_with_photo_and_reassignment(self):
        self.check_approval_notifications(with_photo=True)

    def test_existing_pending_report_receives_a_review_notice_once(self):
        _, _, _, inbox, notice, worker, _ = self.report_fixture()
        self.assertRedirects(worker.post(reverse('submit_maintenance', args=[notice.pk]), {'title': 'Reporte previo'}), inbox)
        report = MaintenanceSubmission.objects.get()
        MaintenanceNotification.objects.filter(review_report=report).delete()
        restore_pending_review_notices()
        item = MaintenanceNotification.objects.get(review_report=report, recipient=self.admin)
        restore_pending_review_notices()
        self.assertEqual(list(MaintenanceNotification.objects.filter(review_report=report)), [item])

    def test_explicit_roles_self_approval_history_and_inbox_revision(self):
        primary = get_user_model().objects.create_superuser('principal')
        UserProfile.objects.create(user=primary, rut='12345678-5', role='administrator', is_primary_administrator=True)
        plan = self.plan('pdf')
        admin, supervisor, unrelated, worker = [Client() for _ in range(4)]
        for client, user in zip((admin, supervisor, unrelated, worker), (self.admin, primary, self.other_admin, self.creator)):
            client.force_login(user)
        options = supervisor.get(reverse('maintenance_assignment_options')).json()
        self.assertNotIn(primary.username, {item['value'] for item in options['responsible_options']})
        self.assertIn(primary.username, {item['value'] for item in options['supervisor_options']})
        draft = self.post(plan['draft_url'], client=admin).json()['plan']
        payload = self.button_payload('pdf', {'last_date': '2026-11-26', 'interval': 1, 'unit': 'days'})
        roles = {'responsibles': [self.admin.username, self.creator.username],
                 'supervisors': [self.admin.username, primary.username]}
        for invalid in ({**roles, 'responsibles': [primary.username]},
                        {**roles, 'supervisors': [*roles['supervisors'], self.other_admin.username]},
                        {**roles, 'supervisors': [self.creator.username]}):
            self.assertEqual(self.post(draft['markers_url'], {**payload, 'maintenance_assignment': invalid},
                                       client=admin).status_code, 400)
        added = self.post(draft['markers_url'], {**payload, 'maintenance_assignment': roles}, client=admin)
        self.assertEqual(added.status_code, 201, added.content)
        self.assertEqual(self.post(draft['save_project_url'], client=admin).status_code, 200)
        button = PdfMarker.objects.get(plan_id=plan['id'])
        self.assertEqual(button.maintenance_responsibles, roles['responsibles'])
        self.assertEqual(button.maintenance_supervisors, roles['supervisors'])
        inbox, changes = reverse('notifications'), reverse('notification_changes')
        before = supervisor.get(inbox)
        revision = before.context['inbox_revision']
        self.assertNotContains(before, 'Informar mantención realizada')
        self.assertEqual(supervisor.get(changes, {'revision': revision}).json(), {'changed': False})
        notice = MaintenanceNotification.objects.get(recipient=self.admin)
        self.assertTrue(MaintenanceNotification.objects.filter(recipient=self.creator, kind='reminder').exists())
        report_text = {'title': 'Bomba probada', 'description': 'Sin fugas después del ajuste.'}
        self.assertRedirects(admin.post(reverse('submit_maintenance', args=[notice.pk]), report_text), inbox)
        report = MaintenanceSubmission.objects.get()
        self.assertEqual(supervisor.get(changes, {'revision': revision}).json(), {'changed': True})
        self.assertContains(supervisor.get(inbox), report_text['title'])
        self.assertNotContains(unrelated.get(inbox), report_text['title'])
        self.assertNotContains(worker.get(inbox), report_text['title'])
        decide = reverse('decide_maintenance', args=[report.pk])
        self.assertEqual(unrelated.post(decide, {'decision': 'accept'}).status_code, 403)
        self.assertRedirects(admin.post(decide, {'decision': 'accept'}), inbox)
        self.assertFalse(MaintenanceSubmission.objects.exists())
        self.assertFalse(MaintenanceNotification.objects.filter(kind__in=('alert', 'reminder', 'retry')).exists())
        details = admin.get(reverse('button_details', args=['pdf', button.pk])).json()
        self.assertEqual(details['latest_maintenance'], {**report_text, 'performed_on': '2026-11-26'})
        self.assertContains(admin.get(inbox), report_text['title'])

        self.assertEqual(self.post(plan['permissions_url'], {'user_ids': [self.creator.pk]}).status_code, 200)
        worker_draft = self.post(plan['draft_url'], client=worker).json()['plan']
        foreign = worker_draft['markers'][0]
        self.assertFalse(foreign['can_edit'])
        for url in (foreign['details_url'], foreign['update_url'], foreign['delete_url'], foreign['assign_url']):
            self.assertEqual(self.post(url, {'label': 'Ajeno'}, client=worker).status_code, 403)
        own = self.add_button('pdf', worker_draft, client=worker, maintenance=self.schedule)
        self.assertFalse(own['can_edit'])
        self.assertEqual(self.post(own['details_url'], {'name': 'Mi botón'}, client=worker).status_code, 403)

        admin_draft = self.post(plan['draft_url'], client=admin).json()['plan']
        self.assertEqual(self.post(admin_draft['markers_url'].replace('/markers/', f"/../markers/{admin_draft['markers'][0]['id']}/delete/")
                                   if False else admin_draft['markers'][0]['delete_url'], client=admin).status_code, 200)
        self.assertFalse(MaintenanceNotification.objects.filter(maintenance_key=button.maintenance_key).exists())
        self.assertFalse(LatestMaintenance.objects.filter(pk=button.maintenance_key).exists())
        self.assertNotContains(supervisor.get(inbox), 'Botón borrado')
        self.assertNotContains(admin.get(inbox), 'Botón borrado')

    def test_maintenance_confirmation_reaches_primary_and_chosen_supervisor_max_two(self):
        from http.client import HTTPException
        from .models import SparePart

        primary = get_user_model().objects.create_superuser('principal-mant', first_name='Carlos', last_name='Principal')
        UserProfile.objects.create(user=primary, rut='44444444-4', role='administrator', is_primary_administrator=True)
        plan = self.plan('pdf')
        primary_client, admin_client, unrelated_client, worker_client = [Client() for _ in range(4)]
        for client, user in zip(
            (primary_client, admin_client, unrelated_client, worker_client),
            (primary, self.admin, self.other_admin, self.creator),
        ):
            client.force_login(user)

        options = admin_client.get(reverse('maintenance_assignment_options')).json()
        self.assertEqual(options['primary_supervisor'], primary.username)
        self.assertEqual(options['supervisors'], [primary.username])

        # Choosing two non-primary administrators exceeds the 2-supervisor cap once primary is included.
        invalid = {
            **self.button_payload('pdf', self.schedule),
            'maintenance_assignment': {
                'responsibles': [self.creator.username],
                'supervisors': [self.admin.username, self.other_admin.username],
            },
        }
        self.assertEqual(self.post(plan['markers_url'], invalid, client=admin_client).status_code, 400)

        # Assigning only the secondary supervisor automatically includes the primary administrator (max 2).
        added = self.post(plan['markers_url'], {
            **self.button_payload('pdf', self.schedule),
            'maintenance_assignment': {
                'responsibles': [self.creator.username],
                'supervisors': [self.admin.username],
            },
        }, client=admin_client)
        self.assertEqual(added.status_code, 201, added.content)
        marker = added.json()['marker']
        button = PdfMarker.objects.get(pk=marker['id'])
        self.assertEqual(button.maintenance_supervisors, [primary.username, self.admin.username])

        # Even if a legacy button saved only the secondary admin, primary still supervises alongside them.
        button.maintenance_supervisors = [self.admin.username]
        button.save(update_fields=['maintenance_supervisors'])

        part = SparePart.objects.create(
            name='Sello B-1', is_mandatory=True, stock=4, min_stock=1, alert_enabled=True, category=self.category,
        )
        self.today.return_value = date(2026, 11, 27)
        generate_alerts()
        notice = MaintenanceNotification.objects.get(recipient=self.creator, kind=MaintenanceNotification.Kind.ALERT)
        inbox = reverse('notifications')
        submit = reverse('submit_maintenance', args=[notice.pk])

        # Drive HTTPException and IntegrityError are reported cleanly without HTTP 500.
        with patch('mobileApp.maintenance_storage.urlopen', side_effect=HTTPException('timeout')):
            failed = worker_client.post(submit, {
                'title': 'Fallo temporal',
                'images': [self.evidence()],
                'used_parts': json.dumps([{'spare_part_id': part.pk, 'quantity': 1}]),
            }, follow=True)
            self.assertRedirects(failed, inbox)
            self.assertFalse(MaintenanceSubmission.objects.exists())
            part.refresh_from_db()
            self.assertEqual(part.stock, 4)

        with patch('mobileApp.maintenance_reports.MaintenanceSubmission.objects.create', side_effect=IntegrityError('race')):
            raced = worker_client.post(submit, {'title': 'Carrera'}, follow=True)
            self.assertRedirects(raced, inbox)
            self.assertContains(raced, 'Ya hay un reporte de esta mantención en revisión.')

        # Successful submission notifies BOTH primary and chosen supervisor, not unrelated 3rd admin.
        with patch('mobileApp.maintenance_reports.EvidenceDrive') as storage:
            drive = storage.return_value
            drive.reserve.return_value = ['evid-1']
            drive.download.return_value = b'jpeg-bytes'
            self.assertRedirects(worker_client.post(submit, {
                'title': 'Mantención bomba norte',
                'description': 'Cambio de sello y prueba',
                'images': [self.evidence()],
                'used_parts': json.dumps([{'spare_part_id': part.pk, 'quantity': 1}]),
            }), inbox)
            report = MaintenanceSubmission.objects.get()
            self.assertSetEqual(
                set(MaintenanceNotification.objects.filter(review_report=report).values_list('recipient_id', flat=True)),
                {primary.pk, self.admin.pk},
            )
            primary_inbox = primary_client.get(inbox)
            admin_inbox = admin_client.get(inbox)
            self.assertContains(primary_inbox, 'Mantención bomba norte')
            self.assertContains(primary_inbox, 'data-evidence-preview')
            self.assertContains(admin_inbox, 'Mantención bomba norte')
            self.assertContains(admin_inbox, 'data-evidence-preview')
            self.assertNotContains(unrelated_client.get(inbox), 'Mantención bomba norte')

            image_url = reverse('maintenance_image', args=[report.pk, 1])
            with patch('mobileApp.maintenance_views.EvidenceDrive', return_value=drive):
                self.assertEqual(primary_client.get(image_url).status_code, 200)
                self.assertEqual(admin_client.get(image_url).status_code, 200)
                self.assertEqual(unrelated_client.get(image_url).status_code, 404)

            decide_url = reverse('decide_maintenance', args=[report.pk])
            self.assertEqual(unrelated_client.post(decide_url, {'decision': 'accept'}).status_code, 403)

            # Seed an archived retry row so reject verifies update_or_create prevents IntegrityError 500.
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.RETRY,
                maintenance_key=button.maintenance_key,
                recipient=self.creator,
                responsible=self.creator,
                responsible_name='María Soto',
                day=date(2026, 11, 20),
                plan_name=plan['name'],
                button_name='Bomba de agua',
                button_deleted=True,
            )
            self.assertRedirects(admin_client.post(decide_url, {'decision': 'reject'}), inbox)
            part.refresh_from_db()
            self.assertEqual(part.stock, 3)
            self.assertFalse(MaintenanceSubmission.objects.exists())
            self.assertNotContains(primary_client.get(inbox), 'Mantención bomba norte')
            self.assertNotContains(admin_client.get(inbox), 'Mantención bomba norte')

        retry = MaintenanceNotification.objects.get(recipient=self.creator, kind=MaintenanceNotification.Kind.RETRY)
        self.assertFalse(retry.button_deleted)
        self.assertRedirects(worker_client.post(reverse('submit_maintenance', args=[retry.pk]), {
            'title': 'Mantención bomba aprobable',
            'used_parts': json.dumps([{'spare_part_id': part.pk, 'quantity': 2}]),
        }), inbox)
        pending = MaintenanceSubmission.objects.get()
        decide_url = reverse('decide_maintenance', args=[pending.pk])
        self.assertRedirects(primary_client.post(decide_url, {'decision': 'accept'}), inbox)
        for supervisor_client in (admin_client, primary_client):
            page = supervisor_client.get(inbox)
            self.assertNotContains(page, 'Aceptar mantención')
            self.assertContains(page, 'Mantención confirmada')
            self.assertContains(page, 'Mantención bomba aprobable')
        # Second supervisor clicking after decision gets a clean inbox message, not HTTP 500.
        stale = admin_client.post(decide_url, {'decision': 'accept'}, follow=True)
        self.assertRedirects(stale, inbox)
        self.assertContains(stale, 'Esta mantención ya fue revisada o ya no está disponible.')
        part.refresh_from_db()
        self.assertEqual(part.stock, 1)

    def test_repair_confirmation_reaches_primary_and_chosen_supervisor_max_two(self):
        primary = get_user_model().objects.create_superuser('principal-arr', first_name='Carlos', last_name='Principal')
        UserProfile.objects.create(user=primary, rut='55555555-5', role='administrator', is_primary_administrator=True)
        primary_client, admin_client, unrelated_client, worker_client = [Client() for _ in range(4)]
        for client, user in zip(
            (primary_client, admin_client, unrelated_client, worker_client),
            (primary, self.admin, self.other_admin, self.creator),
        ):
            client.force_login(user)

        plan = self.plan('pdf')
        added = self.post(plan['markers_url'], {
            **self.button_payload('pdf', self.schedule),
            'maintenance_assignment': {
                'responsibles': [self.creator.username],
                'supervisors': [primary.username, self.admin.username],
            },
        }, client=primary_client).json()['marker']
        row = {
            'key': 'Rodamiento', 'value': 'Ruido intenso', 'urgency': 6,
            'recipient': str(self.creator.pk), 'assign_repair': True,
        }
        updated = self.post(added['details_url'], {'maintenance_defects': [row]}, client=primary_client)
        self.assertEqual(updated.status_code, 200, updated.content)
        task = DefectRepair.objects.get(pk=updated.json()['maintenance_defects'][0]['repair_id'])

        drive = self.enterContext(patch('mobileApp.repair_evidence.EvidenceDrive')).return_value
        drive.reserve.side_effect = lambda count: [uuid4().hex for _ in range(count)]
        self.enterContext(patch('mobileApp.repair_views.EvidenceDrive', return_value=drive))
        drive.download.return_value = b'repair-jpeg'

        inbox = reverse('notifications')
        submit = reverse('submit_repair', args=[task.pk])
        review = reverse('review_repair', args=[task.pk])
        self.assertRedirects(worker_client.post(submit, {
            'attempt': '0',
            'title': 'Cambio rodamiento',
            'performed_on': '2026-11-26',
            'description': 'Instalado nuevo rodamiento',
            'images': self.evidence(),
        }), inbox)
        task.refresh_from_db()
        inspect_recipients = set(
            task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).values_list('recipient_id', flat=True)
        )
        self.assertSetEqual(inspect_recipients, {primary.pk, self.admin.pk})

        photo_url = reverse('repair_image', args=[task.photos.first().pk])
        for client in (primary_client, admin_client):
            page = client.get(inbox)
            self.assertContains(page, review)
            self.assertContains(page, 'Revisar reporte')
            self.assertContains(page, 'data-evidence-preview')
            self.assertEqual(client.get(photo_url).status_code, 200)
        self.assertNotContains(unrelated_client.get(inbox), review)
        self.assertEqual(unrelated_client.get(photo_url).status_code, 404)
        self.assertEqual(unrelated_client.post(review, {'attempt': '1', 'repair_decision': 'accept'}).status_code, 404)

        # Chosen supervisor (not primary assigner) rejects -> clears INSPECT cards for BOTH supervisors.
        self.assertRedirects(admin_client.post(review, {
            'attempt': '1', 'repair_decision': 'reject', 'repair_feedback': 'Ajustar holgura',
        }), inbox)
        self.assertFalse(task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).exists())
        for client in (primary_client, admin_client):
            self.assertNotContains(client.get(inbox), 'Revisar reporte')
        worker_inbox = worker_client.get(inbox)
        self.assertContains(worker_inbox, 'Ajustar holgura')
        self.assertContains(worker_inbox, 'Ana Rojas')

        # Resubmit and let primary administrator accept -> clears both inboxes and detaches defect.
        self.assertRedirects(worker_client.post(submit, {
            'attempt': '1', 'title': 'Rodamiento recalibrado', 'performed_on': '2026-11-26', 'description': 'Listo',
        }), inbox)
        self.assertSetEqual(
            set(task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).values_list('recipient_id', flat=True)),
            {primary.pk, self.admin.pk},
        )
        self.assertRedirects(primary_client.post(review, {'attempt': '2', 'repair_decision': 'accept'}), inbox)
        task.refresh_from_db()
        self.assertEqual(task.status, DefectRepair.Status.DONE)
        self.assertFalse(task.notices.filter(kind=MaintenanceNotification.Kind.INSPECT).exists())
        for client in (primary_client, admin_client):
            self.assertNotContains(client.get(inbox), 'Revisar reporte')
        self.assertContains(worker_client.get(inbox), 'confirmado por Carlos Principal')

    def test_repair_decline_and_assignment_permissions(self):
        primary = get_user_model().objects.create_superuser('rep-primary', first_name='Carlos', last_name='Principal')
        UserProfile.objects.create(user=primary, rut='55555555-5', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        plan = self.plan('pdf')
        primary_c, admin_c, other_c, worker_c = [Client() for _ in range(4)]
        for client, user in ((primary_c, primary), (admin_c, self.admin), (other_c, self.other_admin), (worker_c, self.creator)):
            client.force_login(user)
        inbox = reverse('notifications')

        def assign(assigner_c, target_user, piece):
            marker = self.add_button('pdf', plan, maintenance=self.schedule)
            row = {'key': piece, 'value': 'Falla', 'urgency': 5, 'recipient': str(target_user.pk), 'assign_repair': True}
            resp = self.post(marker['details_url'], {'maintenance_defects': [row]}, client=assigner_c)
            return resp, marker

        # Worker cannot assign a repair to primary admin, regular admin, or worker.
        for target in (primary, self.admin, self.creator):
            resp, _ = assign(worker_c, target, f'PiezaW{target.pk}')
            self.assertEqual(resp.status_code, 403)
            self.assertIn('error', resp.json())

        # Primary admin -> regular admin: recipient CANNOT decline (button hidden + HTTP 403).
        resp, _ = assign(primary_c, self.admin, 'EjePrimario')
        self.assertEqual(resp.status_code, 200, resp.content)
        task_p2a = DefectRepair.objects.get(pk=resp.json()['maintenance_defects'][0]['repair_id'])
        self.assertNotContains(admin_c.get(inbox), reverse('decline_repair', args=[task_p2a.pk]))
        self.assertEqual(admin_c.post(reverse('decline_repair', args=[task_p2a.pk])).status_code, 403)
        self.assertTrue(DefectRepair.objects.filter(pk=task_p2a.pk).exists())

        # Regular admin A -> regular admin B: recipient CAN decline (button visible + 302 deletes task).
        resp, _ = assign(admin_c, self.other_admin, 'SelloMismoNivel')
        self.assertEqual(resp.status_code, 200, resp.content)
        task_a2b = DefectRepair.objects.get(pk=resp.json()['maintenance_defects'][0]['repair_id'])
        decline_a2b = reverse('decline_repair', args=[task_a2b.pk])
        self.assertContains(other_c.get(inbox), decline_a2b)
        self.assertRedirects(other_c.post(decline_a2b), inbox)
        self.assertFalse(DefectRepair.objects.filter(pk=task_a2b.pk).exists())

        # Regular admin -> primary admin: primary admin CAN decline.
        resp, _ = assign(admin_c, primary, 'ValvulaAP')
        self.assertEqual(resp.status_code, 200, resp.content)
        task_a2p = DefectRepair.objects.get(pk=resp.json()['maintenance_defects'][0]['repair_id'])
        decline_a2p = reverse('decline_repair', args=[task_a2p.pk])
        self.assertContains(primary_c.get(inbox), decline_a2p)
        self.assertRedirects(primary_c.post(decline_a2p), inbox)
        self.assertFalse(DefectRepair.objects.filter(pk=task_a2p.pk).exists())

        # Any admin -> worker: worker CANNOT decline (button hidden + HTTP 403).
        resp, _ = assign(admin_c, self.creator, 'CorreaWorker')
        self.assertEqual(resp.status_code, 200, resp.content)
        task_a2w = DefectRepair.objects.get(pk=resp.json()['maintenance_defects'][0]['repair_id'])
        self.assertNotContains(worker_c.get(inbox), reverse('decline_repair', args=[task_a2w.pk]))
        self.assertEqual(worker_c.post(reverse('decline_repair', args=[task_a2w.pk])).status_code, 403)
        self.assertTrue(DefectRepair.objects.filter(pk=task_a2w.pk).exists())

    def test_deleting_button_removes_all_maintenance_defect_and_repair_notifications(self):
        from django.utils import timezone
        from .models import MaintenancePartUsage, SparePart

        plan = self.plan('pdf')
        admin_c = Client()
        admin_c.force_login(self.admin)
        marker = self.add_button('pdf', plan, maintenance=self.schedule)
        button = PdfMarker.objects.get(pk=marker['id'])
        button.label = 'Motor Borrable'
        button.save(update_fields=['label'])
        mkey = button.maintenance_key
        today = timezone.localdate()

        part = SparePart.objects.create(
            name='Rodamiento Borrar', code='ROD-B', is_mandatory=True, stock=7, min_stock=2, alert_enabled=True,
        )
        repair = DefectRepair.objects.create(
            id=uuid4(), maintenance_key=mkey, plan_key=plan['cloud_key'], plan_name=button.plan.name,
            button_name=button.label, piece='Eje', defect='Juego',
            assigned_by=self.admin, assignee=self.creator, assigner_name='Ana', assignee_name='María',
            status=DefectRepair.Status.REVIEW,
        )
        button.maintenance_defects = [{'key': 'Eje', 'value': 'Juego', 'urgency': 8, 'recipient': '', 'repair_id': str(repair.pk)}]
        button.save(update_fields=['maintenance_defects'])
        MaintenancePartUsage.objects.create(
            spare_part=part, part_name=part.name, part_code=part.code, quantity=2, stock_deducted=True,
            repair=repair, maintenance_key=mkey, status=MaintenancePartUsage.Status.RESERVED,
        )
        sub = MaintenanceSubmission.objects.create(
            maintenance_key=mkey, submitted_by=self.creator, status=MaintenanceSubmission.Status.PENDING,
            last_maintenance=today - timedelta(days=10), due_date=today - timedelta(days=2),
            plan_name=button.plan.name, button_name=button.label, responsible_name='María', title='Pendiente',
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.ALERT, recipient=self.creator, responsible=self.creator,
            maintenance_key=mkey, day=today, plan_name=button.plan.name, button_name=button.label,
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REVIEW, recipient=self.admin, review_report=sub,
            maintenance_key=mkey, day=today, plan_name=button.plan.name, button_name=button.label,
        )
        # APK-style defect/repair/inspect notices with maintenance_key=None.
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.DEFECT, recipient=self.admin,
            maintenance_key=None, day=today, plan_name=button.plan.name, button_name=button.label,
            message=f'Urgencia 8,0/10 · Eje · {button.label}', description='Juego',
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REPAIR, recipient=self.creator, repair=repair,
            maintenance_key=None, day=today, plan_name=button.plan.name, button_name=button.label,
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.INSPECT, recipient=self.admin, repair=repair,
            maintenance_key=None, day=today, plan_name=button.plan.name, button_name=button.label,
        )

        # Button WITHOUT maintenance_key that still has a DEFECT alert.
        optional_cat = ButtonCategory.objects.create(name='GeneralSinMant', maintenance_required=False)
        no_sched = self.add_button('pdf', plan, category=optional_cat)
        no_sched_btn = PdfMarker.objects.get(pk=no_sched['id'])
        self.assertIsNone(no_sched_btn.maintenance_key)
        no_sched_btn.label = 'Interruptor Sin Mant'
        no_sched_btn.save(update_fields=['label'])
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.DEFECT, recipient=self.admin,
            maintenance_key=None, day=today, plan_name=no_sched_btn.plan.name, button_name=no_sched_btn.label,
            message=f'Urgencia 8,0/10 · Tapa · {no_sched_btn.label}', description='Rota',
        )

        self.assertEqual(self.post(marker['delete_url'], client=admin_c).status_code, 200)
        self.assertFalse(MaintenanceNotification.objects.filter(button_name=button.label).exists())
        self.assertFalse(DefectRepair.objects.filter(pk=repair.pk).exists())
        self.assertFalse(MaintenanceSubmission.objects.filter(pk=sub.pk).exists())
        part.refresh_from_db()
        self.assertEqual(part.stock, 7)

        self.assertEqual(self.post(no_sched['delete_url'], client=admin_c).status_code, 200)
        self.assertFalse(MaintenanceNotification.objects.filter(button_name=no_sched_btn.label).exists())

    def test_apk_style_maintenance_schedule_and_pending_review_appear_in_pwa(self):
        from django.utils import timezone
        from .models import PdfPlan

        primary = get_user_model().objects.create_superuser('apk-primary', first_name='Carlos', last_name='Principal')
        UserProfile.objects.create(user=primary, rut='66666666-6', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        plan = self.plan('pdf')
        plan_obj = PdfPlan.objects.get(pk=plan['id'])
        changes_url = reverse('notification_changes')
        inbox_url = reverse('notifications')
        primary_c, sup_c, worker_c = [Client() for _ in range(3)]
        for client, user in ((primary_c, primary), (sup_c, self.admin), (worker_c, self.creator)):
            client.force_login(user)

        # Capture initial revision before APK writes directly to Postgres (no MaintenanceInboxState update).
        initial_worker_rev = worker_c.get(inbox_url).context['inbox_revision']
        initial_primary_rev = primary_c.get(inbox_url).context['inbox_revision']
        initial_sup_rev = sup_c.get(inbox_url).context['inbox_revision']

        # 1) Simulate APK syncPublishedProject inserting an overdue scheduled button without creating alerts.
        apk_mkey = uuid4()
        today = timezone.localdate()
        PdfMarker.objects.create(
            plan=plan_obj, page=1, x=0.2, y=0.3, label='Compresor APK',
            button_creator=self.creator.username, maintenance_key=apk_mkey,
            last_maintenance=today - timedelta(days=20), maintenance_interval=10, maintenance_unit='days',
            next_maintenance=today - timedelta(days=10),
            maintenance_responsibles=[self.creator.username],
            maintenance_supervisors=[primary.username, self.admin.username],
        )
        self.assertEqual(worker_c.get(changes_url, {'revision': initial_worker_rev}).json(), {'changed': True})
        self.assertContains(worker_c.get(inbox_url), 'Compresor APK')

        # 2) Simulate APK inbox.mjs:confirm inserting pending MaintenanceSubmission + review notice without touching inbox state.
        report = MaintenanceSubmission.objects.create(
            maintenance_key=apk_mkey, submitted_by=self.creator, status=MaintenanceSubmission.Status.PENDING,
            last_maintenance=today - timedelta(days=20), due_date=today - timedelta(days=10),
            plan_name=plan_obj.name, button_name='Compresor APK', responsible_name='María Soto',
            title='Mantención hecha en APK', description='Listo desde celular',
        )
        MaintenanceNotification.objects.bulk_create([
            MaintenanceNotification(
                kind=MaintenanceNotification.Kind.REVIEW, recipient=recipient, review_report=report,
                maintenance_key=apk_mkey, day=today, plan_name=plan_obj.name, button_name='Compresor APK',
            ) for recipient in (primary, self.admin)
        ])
        self.assertEqual(primary_c.get(changes_url, {'revision': initial_primary_rev}).json(), {'changed': True})
        self.assertEqual(sup_c.get(changes_url, {'revision': initial_sup_rev}).json(), {'changed': True})
        for client in (primary_c, sup_c):
            page = client.get(inbox_url)
            self.assertContains(page, 'Mantención hecha en APK')
            self.assertContains(page, 'data-inbox-empty hidden')
            self.assertContains(page, 'data-inbox-sync-indicator')
            self.assertContains(page, 'data-action-progress-label="Confirmando mantención…"')
            self.assertContains(page, 'data-action-progress-label="Rechazando mantención…"')


class OverdueNotificationMigrationTests(TransactionTestCase):
    def test_migration_consolidates_existing_alerts_and_preserves_replies_and_reminders(self):
        previous = [('mobileApp', '0045_maintenance_reminders')]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        executor.migrate(previous)
        apps = executor.loader.project_state(previous).apps
        old = apps.get_model('mobileApp', 'MaintenanceNotification')
        users = apps.get_model('auth', 'User').objects
        creator = users.create(username='creator')
        admin = users.create(username='admin')
        data = {
            'maintenance_key': uuid4(), 'responsible_id': creator.pk, 'responsible_name': 'Creador',
            'last_maintenance': date(2026, 9, 26), 'due_date': date(2026, 10, 26),
            'plan_name': 'Plano', 'button_name': 'Motor',
        }
        reminder = old.objects.create(kind='reminder', recipient_id=creator.pk, day=date(2026, 10, 24), **data)
        for recipient in (creator, admin):
            old.objects.bulk_create([
                old(kind='alert', recipient_id=recipient.pk, day=date(2026, 10, day), **data)
                for day in range(27, 32)
            ])
        latest_creator = old.objects.filter(kind='alert', recipient_id=creator.pk).first()
        old_admin = old.objects.filter(kind='alert', recipient_id=admin.pk).last()
        latest_admin = old.objects.filter(kind='alert', recipient_id=admin.pk).first()
        reply = old.objects.create(kind='reply', recipient_id=creator.pk, day=date(2026, 10, 29),
                                   reply_to=old_admin, message='Coordina la revisión.', **data)
        other_button = old.objects.create(kind='alert', recipient_id=creator.pk, day=date(2026, 10, 27),
                                          **{**data, 'maintenance_key': uuid4()})

        MigrationExecutor(connection).migrate(latest)
        alerts = MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.ALERT)
        self.assertEqual(set(alerts.values_list('pk', flat=True)), {latest_creator.pk, latest_admin.pk, other_button.pk})
        self.assertEqual(MaintenanceNotification.objects.get(pk=reply.pk).reply_to_id, latest_admin.pk)
        self.assertEqual(MaintenanceNotification.objects.get(pk=reply.pk).message, 'Coordina la revisión.')
        self.assertTrue(MaintenanceNotification.objects.filter(pk=reminder.pk, kind=MaintenanceNotification.Kind.REMINDER).exists())
        with self.assertRaises(IntegrityError), transaction.atomic():
            MaintenanceNotification.objects.create(
                kind=MaintenanceNotification.Kind.ALERT, recipient_id=creator.pk, day=date(2026, 11, 1), **data,
            )
