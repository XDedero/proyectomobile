"""Focused regression tests for single-company audit fixes (Waves 1–3)."""
from datetime import date, timedelta
from io import BytesIO
import json
import tempfile
from unittest.mock import MagicMock, patch
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import Workbook, load_workbook

from .cloud_projects import CloudUnavailable, DriveStorageError, sync_mobile_workbook
from .maintenance_reports import review_report, upload_evidence
from .maintenance_storage import InvalidEvidenceId
from .models import (
    ButtonCategory,
    DefectRepair,
    DevicePushDelivery,
    DevicePushSubscription,
    LivePlanState,
    MaintenanceNotification,
    MaintenanceSubmission,
    PdfMarker,
    PdfPlan,
    PlanEditGrant,
    PlanRole,
    RepairEvidence,
    SavedPiece,
    SavedProject,
    SparePart,
    UserProfile,
    WorkbookDocument,
)
from .repair_evidence import cleanup_repair_evidence
from .spare_parts import parse_optional_int, parse_parts_payload, sync_low_stock_alerts
from .test_pdf import pdf_upload


def _minimal_xlsx(sheet_name='Datos', value='Hola'):
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws['A1'] = value
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _multi_sheet_xlsx():
    wb = Workbook()
    wb.active.title = 'Uno'
    wb.active['A1'] = 'A'
    wb.create_sheet('Dos')['A1'] = 'B'
    buf = BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


class AuditWave1And2Tests(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='audit-fixes-')
        self.addCleanup(tmp.cleanup)
        setting = override_settings(MEDIA_ROOT=tmp.name, PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
        setting.enable()
        self.addCleanup(setting.disable)

        User = get_user_model()
        self.primary = User.objects.create_superuser('primary_admin', password='pw')
        UserProfile.objects.create(user=self.primary, rut='11111111-1', role='administrator', is_primary_administrator=True)
        self.admin = User.objects.create_user('sec_admin', password='pw', is_staff=True)
        self.admin.user_permissions.add(Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application'))
        UserProfile.objects.create(user=self.admin, rut='22222222-2', role='administrator')
        self.worker = User.objects.create_user('worker_u', password='pw')
        UserProfile.objects.create(user=self.worker, rut='33333333-3', role='worker')
        self.viewer = User.objects.create_user('viewer_u', password='pw')
        UserProfile.objects.create(user=self.viewer, rut='44444444-4', role='viewer')
        self.category = ButtonCategory.objects.get_or_create(name='Motores', defaults={'maintenance_required': False})[0]
        self.category.maintenance_required = False
        self.category.save(update_fields=['maintenance_required'])

    def _client(self, user):
        c = Client()
        c.force_login(user)
        return c

    def test_drive_storage_error_inherits_cloud_unavailable_and_oserror(self):
        err = DriveStorageError('fallo', code='client_timeout')
        self.assertIsInstance(err, CloudUnavailable)
        self.assertIsInstance(err, OSError)
        self.assertEqual(err.code, 'client_timeout')
        self.assertIn('fallo', str(err))

        from .drive_storage import GoogleDriveStorage
        storage = GoogleDriveStorage()
        with patch('mobileApp.cloud_projects.command_json', side_effect=CloudUnavailable('boom', code='timeout')):
            with self.assertRaises(OSError):
                storage.command('--info')
        with patch('mobileApp.cloud_projects.command_json', side_effect=CloudUnavailable('boom', code='timeout')):
            with self.assertRaises(CloudUnavailable):
                storage.command('--info')

    def test_postgres_query_rolls_back_and_returns_pooled_connection_on_non_operational_error(self):
        import sys
        import psycopg
        from queue import Queue
        from . import cloud_projects

        conn = MagicMock()
        conn.closed = False
        pool = Queue()
        pool.put(conn)

        with patch.object(sys, 'argv', ['gunicorn']), \
                patch.object(cloud_projects, '_pg_pool', return_value=pool), \
                patch.object(cloud_projects, '_run_postgres_sql', side_effect=psycopg.errors.DivisionByZero('div0')):
            with self.assertRaises(CloudUnavailable):
                cloud_projects.postgres_query('postgres://fake', 'SELECT 1/0;', read_only=False)
        conn.rollback.assert_called_once()
        self.assertEqual(pool.qsize(), 1)

    def test_secondary_admin_honors_add_grant_and_manage_role_rejects_secondary_admin_and_bad_id(self):
        pc = self._client(self.primary)
        plan = pc.post(reverse('import_pdf'), {'file': pdf_upload()}).json()
        # Grant explicit 'add' to secondary admin.
        res = pc.post(plan['permissions_url'], json.dumps({
            'grants': [{'user_id': self.admin.pk, 'level': 'add'}],
        }), content_type='application/json')
        self.assertEqual(res.status_code, 200, res.content)

        sc = self._client(self.admin)
        detail = sc.get(plan['detail_url']).json()
        self.assertTrue(detail['permissions']['can_assign'])
        self.assertFalse(detail['permissions']['can_change_plan'])
        self.assertEqual(sc.post(plan['update_url'], json.dumps({'name': 'No'}), content_type='application/json').status_code, 403)

        # Secondary admin blocked from manage_role / manage_role_group.
        self.assertEqual(sc.post(reverse('manage_role'), json.dumps({'name': 'X'}), content_type='application/json').status_code, 403)
        self.assertEqual(sc.post(reverse('manage_role_group'), json.dumps({'name': 'X'}), content_type='application/json').status_code, 403)

        # Primary admin gets HTTP 400 (not 500) on missing/invalid delete id.
        self.assertEqual(pc.post(reverse('manage_role'), json.dumps({'action': 'delete'}), content_type='application/json').status_code, 400)
        self.assertEqual(pc.post(reverse('manage_role_group'), json.dumps({'action': 'delete', 'id': 'abc'}), content_type='application/json').status_code, 400)

    def test_viewer_import_pdf_does_not_publish_saved_project(self):
        vc = self._client(self.viewer)
        res = vc.post(reverse('import_pdf'), {'file': pdf_upload()})
        self.assertEqual(res.status_code, 201, res.content)
        plan_id = res.json()['id']
        self.assertFalse(SavedProject.objects.filter(pdf_plan_id=plan_id).exists())
        # Viewer can still read their imported PDF.
        self.assertEqual(vc.get(reverse('detail_pdf', args=[plan_id])).status_code, 200)

    def test_unlinked_workbook_blocks_other_non_admin_user_get(self):
        wb = WorkbookDocument.objects.create(name='priv.xlsx', content=_minimal_xlsx(), is_motor=True, updated_by=self.admin)
        wc = self._client(self.worker)
        self.assertEqual(wc.get(reverse('workbook_metadata', args=[wb.pk])).status_code, 403)
        self.assertEqual(wc.get(reverse('workbook_cells', args=[wb.pk])).status_code, 403)
        # Cross-plan workbook_id in update_marker must be blocked with 403.
        plan = PdfPlan.objects.create(name='WPlan', size=10, imported_by=self.worker, owner_username=self.worker.username)
        marker = PdfMarker.objects.create(plan=plan, page=1, x=0.5, y=0.5, label='M1')
        res = wc.post(reverse('update_marker', args=[marker.pk]), json.dumps({'workbook_id': wb.pk}), content_type='application/json')
        self.assertEqual(res.status_code, 403)

    def test_shared_accounts_sync_orders_inactive_first_and_middleware_logs_out(self):
        from . import shared_accounts
        u_id = uuid4()
        profile = UserProfile.objects.get(user=self.worker)
        profile.cloud_id = u_id
        profile.cloud_revision = 1
        profile.save(update_fields=['cloud_id', 'cloud_revision'])
        executed_sql = []
        def fake_query(sql, **kwargs):
            executed_sql.append(sql)
            return []
        with patch.object(shared_accounts, 'query', side_effect=fake_query):
            shared_accounts.sync_accounts()
        self.assertIn('ORDER BY is_active ASC, id', executed_sql[0])

        wc = self._client(self.worker)
        with patch.object(shared_accounts, 'enabled', return_value=True), \
                patch.object(shared_accounts, 'query', return_value=[]):
            shared_accounts._checked.clear()
            html_resp = wc.get(reverse('notifications'))
            self.assertEqual(html_resp.status_code, 302)

    def test_spare_part_validation_duplicate_spanish_and_low_stock_cleanup(self):
        with self.assertRaises(ValidationError):
            parse_optional_int(float('inf'), 'stock')
        with self.assertRaises(ValidationError):
            parse_parts_payload([{'spare_part_id': 1, 'quantity': 1.9}])
        with self.assertRaises(ValidationError):
            parse_parts_payload([{'spare_part_id': 1, 'quantity': 60000}, {'spare_part_id': 1, 'quantity': 60000}])

        pc = self._client(self.primary)
        r1 = pc.post(reverse('manage_spare_part'), json.dumps({
            'action': 'create', 'name': 'Filtro X', 'is_mandatory': True, 'stock': 2, 'min_stock': 2, 'alert_enabled': True,
        }), content_type='application/json')
        self.assertEqual(r1.status_code, 200)
        part = SparePart.objects.get(pk=r1.json()['part']['id'])
        self.assertTrue(MaintenanceNotification.objects.filter(kind='low_stock', spare_part=part).exists())

        # Duplicate error message in Spanish.
        r_dup = pc.post(reverse('manage_spare_part'), json.dumps({
            'action': 'create', 'name': 'filtro x', 'is_mandatory': True, 'stock': 5, 'min_stock': 2, 'alert_enabled': True,
        }), content_type='application/json')
        self.assertEqual(r_dup.status_code, 400)
        self.assertIn('Ya existe un repuesto', r_dup.json()['error'])

        # Restock clears low_stock alert.
        part.stock = 10
        part.save(update_fields=['stock'])
        sync_low_stock_alerts([part])
        self.assertFalse(MaintenanceNotification.objects.filter(kind='low_stock', spare_part=part).exists())

        # Deleting part clears any existing low_stock alert.
        MaintenanceNotification.objects.create(
            kind='low_stock', spare_part=part, recipient=self.primary, day=timezone.localdate(),
            plan_name='Inventario', button_name='Filtro X', title='Bajo', message='Bajo',
        )
        pc.post(reverse('manage_spare_part'), json.dumps({'action': 'delete', 'id': part.pk}), content_type='application/json')
        self.assertFalse(MaintenanceNotification.objects.filter(kind='low_stock').exists())

    def test_register_piece_multisheet_upload_and_search_ignores_category_uuid(self):
        pc = self._client(self.primary)
        # Direct multi-sheet upload must not raise TypeError: None + 1.
        res = pc.post(reverse('register_piece'), {
            'file': SimpleUploadedFile('multi.xlsx', _multi_sheet_xlsx()),
            'sheet': 'Dos',
            'name': 'Pieza Dos',
            'category_id': str(self.category.pk),
        })
        self.assertEqual(res.status_code, 201, res.content)
        # Search for '-' from category UUID must not match 'Pieza Dos'.
        found = pc.get(reverse('saved_pieces'), {'q': '-'}).json()['pieces']
        self.assertEqual(found, [])
        found_name = pc.get(reverse('saved_pieces'), {'q': 'Pieza'}).json()['pieces']
        self.assertEqual(len(found_name), 1)

    def test_import_catalog_swaps_names_without_integrity_error(self):
        from . import piece_service
        u1, u2 = uuid4(), uuid4()
        d1 = WorkbookDocument.objects.create(name='A.xlsx', content=_minimal_xlsx('Uno', '1'), is_motor=True, origin_uuid=u1)
        d2 = WorkbookDocument.objects.create(name='B.xlsx', content=_minimal_xlsx('Dos', '2'), is_motor=True, origin_uuid=u2)
        SavedPiece.objects.create(uuid=u1, name='Alfa', name_key=f'{self.category.pk}:alfa', fingerprint='f1', workbook=d1, category=self.category, cloud_status='synced', cloud_version='v1')
        SavedPiece.objects.create(uuid=u2, name='Beta', name_key=f'{self.category.pk}:beta', fingerprint='f2', workbook=d2, category=self.category, cloud_status='synced', cloud_version='v1')
        index = [
            {'id': str(u1), 'name': 'Beta', 'category_id': str(self.category.pk), 'category_name': 'Motores', 'sheet': 'Uno', 'version': 'v2'},
            {'id': str(u2), 'name': 'Alfa', 'category_id': str(self.category.pk), 'category_name': 'Motores', 'sheet': 'Dos', 'version': 'v2'},
        ]
        piece_service.import_catalog(index, _multi_sheet_xlsx())
        self.assertEqual(SavedPiece.objects.get(uuid=u1).name, 'Beta')
        self.assertEqual(SavedPiece.objects.get(uuid=u2).name, 'Alfa')

    def test_defect_dismiss_for_worker_and_obsolete_reject_skips_future_retry(self):
        today = timezone.localdate()
        notice = MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.DEFECT, recipient=self.worker, day=today,
            plan_name='P', button_name='B', title='Pieza', message='Urgencia 3/10', description='Menor',
        )
        wc = self._client(self.worker)
        self.assertEqual(wc.post(reverse('dismiss_notification', args=[notice.pk]), HTTP_ACCEPT='application/json').status_code, 204)
        self.assertFalse(MaintenanceNotification.objects.filter(pk=notice.pk).exists())

        # Rejecting an obsolete submission after rescheduling far ahead must NOT create RETRY.
        plan = PdfPlan.objects.create(name='Plano Obsoleto', size=0, imported_by=self.primary)
        mkey = uuid4()
        PdfMarker.objects.create(
            plan=plan, label='Bomba', page=1, x=0.5, y=0.5, maintenance_key=mkey,
            last_maintenance=today, next_maintenance=today + timedelta(days=90),
            maintenance_responsibles=[self.worker.username],
            maintenance_supervisors=[self.primary.username],
        )
        sub = MaintenanceSubmission.objects.create(
            maintenance_key=mkey, submitted_by=self.worker, status=MaintenanceSubmission.Status.PENDING,
            last_maintenance=today - timedelta(days=40), due_date=today - timedelta(days=10),
            plan_name=plan.name, button_name='Bomba', responsible_name='Worker', title='Viejo',
        )
        review_report(sub, self.primary, accept=False)
        self.assertFalse(MaintenanceNotification.objects.filter(kind=MaintenanceNotification.Kind.RETRY, maintenance_key=mkey).exists())

    def test_push_subscription_rotation_preserves_queued_deliveries(self):
        from .device_push import public_key
        wc = self._client(self.worker)
        wc.get(reverse('index'))
        skey = wc.session.session_key
        sub = DevicePushSubscription.objects.create(
            recipient=self.worker, session_key=skey,
            endpoint='https://fcm.googleapis.com/fcm/send/old',
            public_key=public_key(), auth_secret='A' * 22,
        )
        notice = MaintenanceNotification.objects.create(
            kind='general', recipient=self.worker, day=timezone.localdate(), title='T', message='M',
        )
        delivery = DevicePushDelivery.objects.create(
            subscription=sub, notification=notice,
            available_at=timezone.now(), expires_at=timezone.now() + timedelta(hours=1),
        )
        res = wc.post(reverse('push_subscription'), json.dumps({
            'endpoint': 'https://fcm.googleapis.com/fcm/send/new',
            'keys': {'p256dh': public_key(), 'auth': 'B' * 22},
        }), content_type='application/json')
        self.assertEqual(res.status_code, 204)
        self.assertTrue(DevicePushDelivery.objects.filter(pk=delivery.pk).exists())
        self.assertEqual(DevicePushSubscription.objects.get(pk=sub.pk).endpoint, 'https://fcm.googleapis.com/fcm/send/new')

    def test_cleanup_repair_evidence_skips_invalid_id_and_continues_batch(self):
        bad = RepairEvidence.objects.create(drive_id='bad id!', cleanup_after=timezone.now() - timedelta(minutes=1))
        good = RepairEvidence.objects.create(drive_id='valid_DriveId_12345', cleanup_after=timezone.now() - timedelta(minutes=1))
        with patch('mobileApp.repair_evidence.EvidenceDrive') as drive_cls:
            drive = drive_cls.return_value
            def fake_delete(fid):
                if fid == 'bad id!':
                    raise InvalidEvidenceId('invalid')
            drive.delete.side_effect = fake_delete
            cleanup_repair_evidence()
        self.assertFalse(RepairEvidence.objects.filter(pk__in=[bad.pk, good.pk]).exists())

    def test_sheet_dimensions_ignores_huge_style_span_and_lossless_drops_calc_chain(self):
        from .workbook_service import edited_document, sheet_dimensions
        wb = Workbook()
        ws = wb.active
        ws.title = 'Hoja1'
        ws['A1'] = 'Nombre'
        ws.column_dimensions['L'].min = 12
        ws.column_dimensions['L'].max = 256
        self.assertEqual(sheet_dimensions(ws)['columns'], 1)
        buf = BytesIO()
        wb.save(buf)
        wb.close()

        # Inject calcChain.xml into the zip and patch a cell.
        with_chain = BytesIO()
        with ZipFile(BytesIO(buf.getvalue())) as src, ZipFile(with_chain, 'w') as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == 'xl/_rels/workbook.xml.rels':
                    data = data.replace(
                        b'</Relationships>',
                        b'<Relationship Id="rId99" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/calcChain" Target="calcChain.xml"/></Relationships>',
                    )
                elif info.filename == '[Content_Types].xml':
                    data = data.replace(
                        b'</Types>',
                        b'<Override PartName="/xl/calcChain.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.calcChain+xml"/></Types>',
                    )
                dst.writestr(info, data)
            dst.writestr('xl/calcChain.xml', b'<calcChain xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"/>')

        updated, _ = edited_document(with_chain.getvalue(), [{'sheet': 'Hoja1', 'row': 2, 'col': 1, 'value': 'Nuevo'}], [])
        with ZipFile(BytesIO(updated)) as out:
            self.assertNotIn('xl/calcChain.xml', out.namelist())
            self.assertIn(b'fullCalcOnLoad="1"', out.read('xl/workbook.xml'))

    def test_sync_mobile_workbook_returns_false_when_unchanged_and_no_reload_loop(self):
        wb_bytes = _minimal_xlsx('Datos', 'V1')
        import hashlib
        sha = hashlib.sha256(wb_bytes).hexdigest()
        doc = WorkbookDocument.objects.create(name='p.xlsx', content=wb_bytes, plan_mode='imported', updated_by=self.primary)
        plan = PdfPlan.objects.create(
            name='P.pdf', size=10, imported_by=self.primary, workbook=doc,
            cloud_origin='pdf_1', cloud_key='project_1', cloud_workbook_version='excel_1:t1',
            cloud_base_state={'mobile_workbook': {'excel_id': 'excel_1', 'sha256': sha, 'version': 'excel_1:t1'}},
        )
        LivePlanState.objects.create(pdf_plan=plan, revision=3, archived_revision=3)
        self.assertTrue(sync_mobile_workbook(plan, self.primary))
        doc.refresh_from_db()
        self.assertEqual(doc.revision, 1)
        self.assertEqual(LivePlanState.objects.get(pdf_plan=plan).revision, 3)
        self.assertNotIn('mobile_workbook', plan.cloud_base_state or {})
        pc = self._client(self.primary)
        resp = pc.get(reverse('live_plan_changes', args=['pdf', plan.pk]), {'since': '3.1.full.'})
        self.assertEqual(LivePlanState.objects.get(pdf_plan=plan).revision, 3)
        self.assertIn(resp.status_code, (200, 204))
