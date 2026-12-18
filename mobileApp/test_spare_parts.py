from datetime import date
import json
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .device_push import _queue_pending_notifications, _send, public_key
from .maintenance_alerts import generate_alerts
from .models import (
    ButtonCategory,
    DefectRepair,
    DevicePushDelivery,
    DevicePushSubscription,
    LatestMaintenance,
    MaintenanceNotification,
    MaintenancePartUsage,
    MaintenanceSubmission,
    PdfMarker,
    SparePart,
    SparePartMovement,
    UserProfile,
)
from .tenant_runtime import CompanyWorkspaceMiddleware
from .test_pdf import pdf_upload
from .tests import plan_fixture


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class SparePartsInventoryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_superuser('spare-admin', first_name='Ana', last_name='Admin')
        UserProfile.objects.create(user=cls.admin, rut='11111111-1', role=UserProfile.Role.ADMINISTRATOR)
        cls.worker = users.create_user('spare-worker', first_name='Luis', last_name='Tecnico')
        UserProfile.objects.create(user=cls.worker, rut='22222222-2', role=UserProfile.Role.WORKER)
        cls.viewer = users.create_user('spare-viewer', first_name='Sofia', last_name='Visor')
        UserProfile.objects.create(user=cls.viewer, rut='33333333-3', role=UserProfile.Role.VIEWER)

        cls.motors, _ = ButtonCategory.objects.get_or_create(name='Motores')
        cls.boards, _ = ButtonCategory.objects.get_or_create(name='Tablero')
        cls.controllers, _ = ButtonCategory.objects.get_or_create(name='Controlador')
        cls.schedule = {'last_date': '2026-09-26', 'interval': 2, 'unit': 'months'}

    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=directory))
        self.today = self.enterContext(patch('django.utils.timezone.localdate', return_value=date(2026, 11, 26)))
        self.admin_client = Client()
        self.admin_client.force_login(self.admin)
        self.worker_client = Client()
        self.worker_client.force_login(self.worker)
        self.viewer_client = Client()
        self.viewer_client.force_login(self.viewer)

    def post_json(self, url, payload, client=None):
        return (client or self.admin_client).post(url, payload, content_type='application/json')

    def create_part(self, **overrides):
        payload = {
            'action': 'create',
            'name': 'Rodamiento 6205',
            'code': 'ROD-6205',
            'is_mandatory': True,
            'stock': 10,
            'min_stock': 3,
            'alert_enabled': True,
            'category_id': str(self.motors.pk),
        }
        payload.update(overrides)
        return self.post_json(reverse('manage_spare_part'), payload)

    def overdue_button_fixture(self):
        response = plan_fixture(self.admin_client, 'pdf', pdf_upload())
        self.assertEqual(response.status_code, 201)
        plan = response.json()
        marker = self.post_json(plan['markers_url'], {
            'page': 1, 'x': .25, 'y': .35, 'label': 'Motor Principal',
            'origin': 'blank', 'category_id': str(self.motors.pk),
            'maintenance': self.schedule,
        }).json()['marker']
        button = PdfMarker.objects.get(pk=marker['id'])
        button.button_creator = self.worker.username
        button.save(update_fields=['button_creator'])
        self.today.return_value = date(2026, 11, 27)
        generate_alerts()
        notice = MaintenanceNotification.objects.get(recipient=self.worker, kind=MaintenanceNotification.Kind.ALERT)
        return plan, marker, button, notice

    def test_mandatory_and_optional_part_rules_and_permissions(self):
        list_url = reverse('spare_parts_list')
        manage_url = reverse('manage_spare_part')
        self.assertEqual(self.client.get(list_url).status_code, 401)
        self.assertEqual(self.viewer_client.get(list_url).status_code, 200)
        self.assertEqual(self.viewer_client.post(manage_url, {}, content_type='application/json').status_code, 403)
        self.assertEqual(self.worker_client.post(manage_url, {'name': 'X'}, content_type='application/json').status_code, 403)

        # Obligatory part validation errors: missing stock, missing min_stock, disabled alert
        self.assertEqual(self.create_part(stock=None).status_code, 400)
        self.assertEqual(self.create_part(min_stock=None).status_code, 400)
        self.assertEqual(self.create_part(alert_enabled=False).status_code, 400)

        res = self.create_part(name='Sello mecánico', stock=8, min_stock=2)
        self.assertEqual(res.status_code, 200)
        mandatory_part = res.json()['part']
        self.assertTrue(mandatory_part['is_mandatory'])
        self.assertTrue(mandatory_part['alert_enabled'])
        self.assertEqual(mandatory_part['stock'], 8)
        self.assertEqual(SparePartMovement.objects.filter(spare_part_id=mandatory_part['id']).count(), 1)

        # Case-insensitive duplicate rejection
        self.assertEqual(self.create_part(name='  SELLO  mecánico ').status_code, 400)

        # Non-obligatory without stock: valid with alert_enabled=False, invalid with alert_enabled=True
        self.assertEqual(self.create_part(
            name='Grasa multiuso', is_mandatory=False, stock=None, min_stock=None, alert_enabled=True,
        ).status_code, 400)
        opt_no_stock = self.create_part(
            name='Grasa multiuso', is_mandatory=False, stock=None, min_stock=None, alert_enabled=False, category_id=None,
        )
        self.assertEqual(opt_no_stock.status_code, 200)
        self.assertIsNone(opt_no_stock.json()['part']['stock'])
        self.assertEqual(opt_no_stock.json()['part']['stock_state'], 'none')

        # Non-obligatory with numeric stock and optional alert off or on
        opt_no_alert = self.create_part(
            name='Perno M8', is_mandatory=False, stock=12, min_stock=4, alert_enabled=False,
        )
        self.assertEqual(opt_no_alert.status_code, 200)
        self.assertFalse(opt_no_alert.json()['part']['alert_enabled'])

        opt_with_alert = self.create_part(
            name='Correa B42', is_mandatory=False, stock=6, min_stock=2, alert_enabled=True,
        )
        self.assertEqual(opt_with_alert.status_code, 200)
        self.assertTrue(opt_with_alert.json()['part']['alert_enabled'])

        # Worker cannot view movement kardex or adjust stock
        part_id = mandatory_part['id']
        self.assertEqual(self.worker_client.get(reverse('spare_part_movements', args=[part_id])).status_code, 403)
        self.assertEqual(self.post_json(
            reverse('adjust_spare_part_stock', args=[part_id]),
            {'mode': 'restock', 'amount': 2},
            client=self.worker_client,
        ).status_code, 403)

    def test_category_association_prioritizes_matching_parts_and_survives_category_delete(self):
        self.assertEqual(self.create_part(
            name='Amperímetro', code='AMP-1', category_id=str(self.boards.pk), stock=5, min_stock=1,
        ).status_code, 200)
        self.assertEqual(self.create_part(
            name='Abrazadera', code='ABR-1', category_id=None, is_mandatory=False, stock=None, min_stock=None, alert_enabled=False,
        ).status_code, 200)
        self.assertEqual(self.create_part(
            name='Ventilador Motor', code='VEN-1', category_id=str(self.motors.pk), stock=4, min_stock=1,
        ).status_code, 200)
        self.assertEqual(self.create_part(
            name='Zócalo Controlador', code='ZOC-1', category_id=str(self.controllers.pk), stock=3, min_stock=1,
        ).status_code, 200)
        self.assertEqual(self.create_part(
            name='Bobina Motor', code='BOB-1', category_id=str(self.motors.pk), stock=7, min_stock=2,
        ).status_code, 200)

        res = self.worker_client.get(reverse('spare_parts_list'), {'category_id': str(self.motors.pk)})
        self.assertEqual(res.status_code, 200)
        parts = res.json()['parts']
        self.assertEqual([p['name'] for p in parts[:2]], ['Bobina Motor', 'Ventilador Motor'])
        self.assertTrue(all(p['category_match'] for p in parts[:2]))
        self.assertFalse(any(p['category_match'] for p in parts[2:]))

        # Filtered text search still prioritizes category matches first
        filtered = self.worker_client.get(reverse('spare_parts_list'), {'category_id': str(self.motors.pk), 'q': 'or'}).json()['parts']
        self.assertEqual(filtered[0]['category_id'], str(self.motors.pk))

        # Deleting category preserves spare parts with category=None
        self.assertEqual(self.post_json(
            reverse('manage_category'), {'action': 'delete', 'id': str(self.motors.pk)},
        ).status_code, 200)
        bobina = SparePart.objects.get(name='Bobina Motor')
        self.assertIsNone(bobina.category_id)

    def test_maintenance_parts_deduction_rejection_reversal_alerts_and_button_details(self):
        _, marker, button, notice = self.overdue_button_fixture()
        mandatory = SparePart.objects.create(
            name='Rodamiento Principal', code='R-100', is_mandatory=True,
            stock=5, min_stock=2, alert_enabled=True, category=self.motors,
        )
        optional_no_stock = SparePart.objects.create(
            name='Teflón', is_mandatory=False, stock=None, min_stock=None, alert_enabled=False, category=self.motors,
        )
        optional_no_alert = SparePart.objects.create(
            name='Empaque', is_mandatory=False, stock=3, min_stock=1, alert_enabled=False, category=self.boards,
        )

        inbox_url = reverse('notifications')
        inbox_html = self.worker_client.get(inbox_url)
        self.assertContains(inbox_html, f'data-category-id="{self.motors.pk}"')
        self.assertContains(inbox_html, 'data-category-name="Motores"')

        submit_url = reverse('submit_maintenance', args=[notice.pk])

        # Exceeding available stock fails atomically
        self.worker_client.post(submit_url, {
            'title': 'Intento exceso',
            'used_parts': json.dumps([{'spare_part_id': mandatory.pk, 'quantity': 99}]),
        })
        mandatory.refresh_from_db()
        self.assertEqual(mandatory.stock, 5)
        self.assertFalse(MaintenanceSubmission.objects.exists())

        # Valid submission deducts immediately
        self.worker_client.post(submit_url, {
            'title': 'Cambio rodamientos',
            'description': 'Trabajo inicial',
            'used_parts': json.dumps([
                {'spare_part_id': mandatory.pk, 'quantity': 2},
                {'spare_part_id': optional_no_stock.pk, 'quantity': 4},
                {'spare_part_id': optional_no_alert.pk, 'quantity': 2},
            ]),
        })
        mandatory.refresh_from_db()
        optional_no_stock.refresh_from_db()
        optional_no_alert.refresh_from_db()
        self.assertEqual(mandatory.stock, 3)
        self.assertIsNone(optional_no_stock.stock)
        self.assertEqual(optional_no_alert.stock, 1)  # == min_stock, but alert_enabled=False!
        self.assertFalse(MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.LOW_STOCK).exists())

        # Pending review card in admin inbox lists declared parts
        admin_inbox = self.admin_client.get(inbox_url)
        self.assertContains(admin_inbox, 'Rodamiento Principal (R-100)')
        self.assertContains(admin_inbox, '×2')

        # Reject keeps physically consumed stock deducted (no reversal)
        pending = MaintenanceSubmission.objects.get()
        self.admin_client.post(reverse('decide_maintenance', args=[pending.pk]), {'decision': 'reject'})
        mandatory.refresh_from_db()
        optional_no_alert.refresh_from_db()
        self.assertEqual(mandatory.stock, 3)
        self.assertEqual(optional_no_alert.stock, 1)
        self.assertFalse(SparePartMovement.objects.filter(
            spare_part=mandatory, movement_type=SparePartMovement.MovementType.REVERSAL,
        ).exists())
        self.assertEqual(MaintenancePartUsage.objects.filter(
            maintenance_key=button.maintenance_key, status=MaintenancePartUsage.Status.APPLIED,
        ).count(), 3)

        # Resubmit consuming 1 more unit of mandatory -> drops to 2 (== min_stock=2) -> triggers low_stock alert for admins
        retry = MaintenanceNotification.objects.get(recipient=self.worker, kind=MaintenanceNotification.Kind.RETRY)
        self.worker_client.post(reverse('submit_maintenance', args=[retry.pk]), {
            'title': 'Mantención final',
            'used_parts': json.dumps([{'spare_part_id': mandatory.pk, 'quantity': 1}]),
        })
        mandatory.refresh_from_db()
        self.assertEqual(mandatory.stock, 2)
        self.assertTrue(mandatory.low_stock_alert_active)
        alerts = MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.LOW_STOCK)
        self.assertEqual(alerts.count(), 1)
        alert = alerts.get()
        self.assertEqual(alert.recipient_id, self.admin.pk)
        self.assertTrue(alert.can_dismiss)

        # Admin inbox displays low-stock alert card
        self.assertContains(self.admin_client.get(inbox_url), 'Stock bajo: Rodamiento Principal')

        # Accept sets APPLIED, saves LatestMaintenance.used_parts & button_details API returns it
        pending = MaintenanceSubmission.objects.get()
        self.admin_client.post(reverse('decide_maintenance', args=[pending.pk]), {'decision': 'accept'})
        latest = LatestMaintenance.objects.get(pk=button.maintenance_key)
        self.assertEqual(len(latest.used_parts), 1)
        self.assertEqual(latest.used_parts[0]['name'], 'Rodamiento Principal')
        self.assertEqual(latest.used_parts[0]['quantity'], 1)

        details = self.worker_client.get(marker['details_url']).json()
        self.assertEqual(details['latest_maintenance']['used_parts'][0]['name'], 'Rodamiento Principal')

        # Deleting spare part later preserves historical snapshot
        self.assertEqual(self.post_json(
            reverse('manage_spare_part'), {'action': 'delete', 'id': mandatory.pk},
        ).status_code, 200)
        latest.refresh_from_db()
        self.assertEqual(latest.used_parts[0]['name'], 'Rodamiento Principal')
        self.assertEqual(MaintenancePartUsage.objects.filter(
            maintenance_key=button.maintenance_key, status=MaintenancePartUsage.Status.APPLIED,
        ).count(), 4)

    def test_low_stock_alert_deduplication_and_rearm_on_restock(self):
        res = self.create_part(name='Filtro aceite', is_mandatory=False, stock=5, min_stock=2, alert_enabled=True)
        part_id = res.json()['part']['id']
        adjust_url = reverse('adjust_spare_part_stock', args=[part_id])

        # Drop to limit (2) -> 1 alert
        self.assertEqual(self.post_json(adjust_url, {'mode': 'set', 'amount': 2, 'note': 'Salida'}).status_code, 200)
        self.assertEqual(MaintenanceNotification.objects.filter(kind='low_stock', spare_part_id=part_id).count(), 1)

        # Drop lower (1) -> still 1 alert (no duplicate spam)
        self.assertEqual(self.post_json(adjust_url, {'mode': 'set', 'amount': 1, 'note': 'Otra salida'}).status_code, 200)
        self.assertEqual(MaintenanceNotification.objects.filter(kind='low_stock', spare_part_id=part_id).count(), 1)

        # Dismiss existing alert
        notice = MaintenanceNotification.objects.get(kind='low_stock', spare_part_id=part_id)
        self.assertEqual(
            self.admin_client.post(reverse('dismiss_notification', args=[notice.pk]), HTTP_ACCEPT='application/json').status_code,
            204,
        )
        self.assertFalse(MaintenanceNotification.objects.filter(pk=notice.pk).exists())

        # Restock above limit -> rearms alert flag
        self.assertEqual(self.post_json(adjust_url, {'mode': 'restock', 'amount': 5, 'note': 'Compra'}).status_code, 200)
        self.assertFalse(SparePart.objects.get(pk=part_id).low_stock_alert_active)

        # Drop back to limit -> triggers new alert
        self.assertEqual(self.post_json(adjust_url, {'mode': 'set', 'amount': 2}).status_code, 200)
        self.assertEqual(MaintenanceNotification.objects.filter(kind='low_stock', spare_part_id=part_id).count(), 1)

        movements = self.admin_client.get(reverse('spare_part_movements', args=[part_id])).json()['movements']
        self.assertGreaterEqual(len(movements), 4)

    def test_defect_repair_parts_submit_reject_confirm_and_decline(self):
        plan_resp = plan_fixture(self.admin_client, 'pdf', pdf_upload()).json()
        marker = self.post_json(plan_resp['markers_url'], {
            'page': 1, 'x': .4, 'y': .4, 'label': 'Motor Auxiliar',
            'origin': 'blank', 'category_id': str(self.motors.pk), 'maintenance': self.schedule,
        }).json()['marker']
        button = PdfMarker.objects.get(pk=marker['id'])
        part = SparePart.objects.create(
            name='Relay térmico', is_mandatory=True, stock=5, min_stock=1, alert_enabled=True, category=self.motors,
        )

        repair = DefectRepair.objects.create(
            id=uuid4(), maintenance_key=button.maintenance_key, plan_key=button.plan.cloud_key,
            plan_name=button.plan.name, button_name=button.label, piece='Relay',
            defect='Sobrecalentamiento', assigned_by=self.admin, assignee=self.worker,
            assigner_name='Ana Admin', assignee_name='Luis Tecnico',
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REPAIR, repair=repair, maintenance_key=button.maintenance_key,
            recipient=self.worker, day=date(2026, 11, 26), plan_name=button.plan.name, button_name=button.label,
            message='Arreglo asignado',
        )

        inbox_resp = self.worker_client.get(reverse('notifications'))
        self.assertContains(inbox_resp, f'data-category-id="{self.motors.pk}"')

        # Worker submits repair with full_maintenance & part usage
        self.worker_client.post(reverse('submit_repair', args=[repair.pk]), {
            'attempt': '0',
            'title': 'Cambio de relay',
            'performed_on': '2026-11-26',
            'description': 'Se cambió relay dañado',
            'full_maintenance': 'on',
            'maintenance_title': 'Mantención completa',
            'maintenance_description': 'Limpieza y pruebas',
            'used_parts': json.dumps([{'spare_part_id': part.pk, 'quantity': 2}]),
        })
        part.refresh_from_db()
        self.assertEqual(part.stock, 3)

        # Admin rejects repair -> stock stays deducted at 3 (no reversal)
        repair.refresh_from_db()
        self.admin_client.post(reverse('review_repair', args=[repair.pk]), {
            'attempt': str(repair.attempt),
            'repair_decision': 'reject',
            'maintenance_decision': 'reject',
        })
        part.refresh_from_db()
        self.assertEqual(part.stock, 3)
        self.assertFalse(SparePartMovement.objects.filter(
            spare_part=part, movement_type=SparePartMovement.MovementType.REVERSAL,
        ).exists())

        # Worker resubmits using 2 more and admin accepts -> confirms usage & populates LatestMaintenance and repair_history
        repair.refresh_from_db()
        self.worker_client.post(reverse('submit_repair', args=[repair.pk]), {
            'attempt': str(repair.attempt),
            'title': 'Cambio definitivo',
            'performed_on': '2026-11-26',
            'description': 'Ok',
            'full_maintenance': 'on',
            'maintenance_title': 'Mantención completa OK',
            'maintenance_description': 'Pruebas Ok',
            'used_parts': json.dumps([{'spare_part_id': part.pk, 'quantity': 2}]),
        })
        repair.refresh_from_db()
        self.admin_client.post(reverse('review_repair', args=[repair.pk]), {
            'attempt': str(repair.attempt),
            'repair_decision': 'accept',
            'maintenance_decision': 'accept',
        })
        part.refresh_from_db()
        self.assertEqual(part.stock, 1)  # == min_stock -> low_stock notification sent
        self.assertTrue(part.low_stock_alert_active)
        self.assertEqual(LatestMaintenance.objects.get(pk=button.maintenance_key).used_parts[0]['name'], 'Relay térmico')
        history_html = self.admin_client.get(reverse('repair_history'))
        self.assertContains(history_html, 'Relay térmico')
        self.assertContains(history_html, '×2')

        # Another repair submitted and declined returns stock before deletion
        repair2 = DefectRepair.objects.create(
            id=uuid4(), maintenance_key=button.maintenance_key, plan_key=button.plan.cloud_key,
            plan_name=button.plan.name, button_name=button.label, piece='Bornera',
            defect='Floja', assigned_by=self.admin, assignee=self.admin,
            assigner_name='Ana Admin', assignee_name='Ana Admin',
        )
        # Note: decline_repair is for assignee != assigned_by, so assign worker and have other_admin or worker submit -> admin declines
        other_admin = get_user_model().objects.create_superuser('spare-admin2', first_name='Beto')
        repair2.assignee = other_admin
        repair2.save(update_fields=['assignee'])
        other_client = Client()
        other_client.force_login(other_admin)
        other_client.post(reverse('submit_repair', args=[repair2.pk]), {
            'attempt': '0', 'title': 'Ajuste', 'performed_on': '2026-11-26', 'description': 'Desc',
            'used_parts': json.dumps([{'spare_part_id': part.pk, 'quantity': 1}]),
        })
        part.refresh_from_db()
        self.assertEqual(part.stock, 0)
        other_client.post(reverse('decline_repair', args=[repair2.pk]))
        part.refresh_from_db()
        self.assertEqual(part.stock, 1)

    def test_backward_compatibility_and_pwa_assets_rendered(self):
        _, marker, button, notice = self.overdue_button_fixture()
        self.worker_client.post(reverse('submit_maintenance', args=[notice.pk]), {'title': 'Sin repuestos'})
        pending = MaintenanceSubmission.objects.get()
        self.admin_client.post(reverse('decide_maintenance', args=[pending.pk]), {'decision': 'accept'})
        latest = LatestMaintenance.objects.get(pk=button.maintenance_key)
        self.assertEqual(latest.used_parts, [])
        details = self.worker_client.get(marker['details_url']).json()
        self.assertNotIn('used_parts', details['latest_maintenance'])

        home = self.admin_client.get(reverse('index'))
        self.assertEqual(home.status_code, 200)
        self.assertContains(home, 'spare-parts.js')
        self.assertContains(home, 'spare-part-picker.js')
        self.assertContains(home, 'spare-parts.css')
        self.assertContains(home, 'id="viewSpareInventory"')
        self.assertContains(home, 'id="btnSpareInventory"')
        self.assertNotIn('/api/spare-parts/', CompanyWorkspaceMiddleware.central_paths)
        self.assertNotIn('/api/spare-parts/manage/', CompanyWorkspaceMiddleware.central_paths)

        # Low-stock alert integrates cleanly with device push payload generation
        sub = DevicePushSubscription.objects.create(
            recipient=self.admin, session_key='admin-sess-1',
            endpoint='https://fcm.googleapis.com/fcm/send/admin-dev',
            public_key=public_key(), auth_secret='AAAAAAAAAAAAAAAAAAAAAA',
        )
        part = SparePart.objects.create(
            name='Contactor C1', is_mandatory=True, stock=3, min_stock=1, alert_enabled=True, category=self.boards,
        )
        self.assertEqual(self.post_json(
            reverse('adjust_spare_part_stock', args=[part.pk]), {'mode': 'set', 'amount': 1},
        ).status_code, 200)
        low_notice = MaintenanceNotification.objects.get(kind=MaintenanceNotification.Kind.LOW_STOCK, spare_part=part)
        self.assertTrue(low_notice.can_dismiss)
        self.assertEqual(low_notice.title, 'Stock bajo: Contactor C1')
        _queue_pending_notifications()
        delivery = DevicePushDelivery.objects.get(notification=low_notice, subscription=sub)
        with patch('mobileApp.device_push.webpush') as push_mock:
            _send(delivery, 60, '')
        push_payload = json.loads(push_mock.call_args.kwargs.get('data') or push_mock.call_args.args[1])
        self.assertEqual(push_payload['title'], 'Stock bajo: Contactor C1')
        self.assertIn('Contactor C1', push_payload['body'])

    def test_spare_part_select_for_update_locks_only_self_for_postgres(self):
        from pathlib import Path

        app_dir = Path(__file__).resolve().parent
        for filename in ('spare_parts.py', 'spare_part_views.py'):
            source = (app_dir / filename).read_text(encoding='utf-8')
            for line in source.splitlines():
                if 'SparePart.objects.select_for_update' in line and 'select_related' in line:
                    self.assertIn("of=('self',)", line, f'Falta of=(\'self\',) en {filename}: {line}')
        qs = SparePart.objects.select_for_update(of=('self',)).select_related('category').order_by('pk')
        self.assertEqual(qs.query.select_for_update_of, ('self',))

    def test_malformed_id_and_stock_overflow_return_400_not_500(self):
        from .spare_parts import MAX_PART_QUANTITY

        manage_url = reverse('manage_spare_part')
        for bad_id in ('abc', True, -1):
            for action in ('update', 'delete'):
                response = self.post_json(manage_url, {'action': action, 'id': bad_id, 'name': 'X'})
                self.assertEqual(response.status_code, 400)

        part = self.create_part(name='Perno overflow', stock=10, min_stock=1).json()['part']
        overflow = self.post_json(
            reverse('adjust_spare_part_stock', args=[part['id']]),
            {'mode': 'restock', 'amount': MAX_PART_QUANTITY * 10},
        )
        self.assertEqual(overflow.status_code, 400)
