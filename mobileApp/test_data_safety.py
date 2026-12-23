"""Regression tests ensuring plans, buttons, sheets, workbooks and cloud files never self-delete."""
import hashlib
from io import BytesIO
import json
from pathlib import Path
import tempfile
from unittest.mock import patch
from uuid import UUID, uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook

from . import cloud_projects, cloud_save, terminal_monitor as monitor
from .models import (
    LivePlanState,
    PdfMarker,
    PdfPlan,
    PlanEditGrant,
    PlanRole,
    SavedProject,
    UserProfile,
    WorkbookDocument,
)
from .plan_workbook import empty_workbook
from .project_views import _cleanup_replaced_content, clear_plan_files
from .test_pdf import pdf_upload
from .tests import plan_fixture
from .xlsx_package import sheet_names


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class DataSafetyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.admin = user_model.objects.create_superuser('safety_admin', password='test')
        UserProfile.objects.create(
            user=cls.admin, rut='66666666-6',
            role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True,
        )
        cls.owner = user_model.objects.create_user('safety_owner', password='test')
        UserProfile.objects.create(user=cls.owner, rut='77777777-7', role=UserProfile.Role.WORKER)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='data-safety-')
        self.addCleanup(directory.cleanup)
        setting = override_settings(MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.client.force_login(self.admin)

    def post(self, url, data=None):
        return self.client.post(url, json.dumps(data or {}), content_type='application/json')

    def create_plan(self, *, saved=True):
        response = plan_fixture(self.client, 'pdf', pdf_upload())
        self.assertEqual(response.status_code, 201, response.content[:400])
        plan = response.json()
        if saved:
            self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
        return plan

    def _workbook_bytes(self, title, value):
        wb = Workbook()
        wb.active.title = title
        wb.active['A1'] = value
        out = BytesIO()
        wb.save(out)
        wb.close()
        return out.getvalue()

    def test_accidental_pdfplan_delete_never_deletes_cloud_drive_or_supabase(self):
        data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=data['id'])
        plan.cloud_origin = 'acc_pdf_1'
        plan.cloud_snapshot = None
        plan.save(update_fields=['cloud_origin', 'cloud_snapshot'])

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, '_delete_drive_copy') as mock_del_copy,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                plan.delete()
        mock_del_copy.assert_not_called()

        data2 = self.create_plan(saved=True)
        plan2 = PdfPlan.objects.get(pk=data2['id'])
        plan2.cloud_origin = 'acc_pdf_2'
        plan2.cloud_snapshot = None
        plan2.save(update_fields=['cloud_origin', 'cloud_snapshot'])
        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, '_delete_drive_copy') as mock_del_copy,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.post(reverse('delete_pdf_plan', args=[plan2.pk]))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(mock_del_copy.call_count, 2)

    def test_on_plan_deleted_skips_cloud_delete_when_sibling_row_shares_cloud_identity(self):
        first_data = self.create_plan(saved=False)
        first = PdfPlan.objects.get(pk=first_data['id'])
        first.cloud_origin = 'shared_orig_1'
        first.save(update_fields=['cloud_origin'])
        PdfPlan.objects.create(
            name='Sibling.pdf', size=100, imported_by=self.admin,
            cloud_origin='shared_orig_1', cloud_key='project_sibling_keep',
        )
        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, '_delete_drive_copy') as mock_del_copy,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                first._force_cloud_delete = True
                first.delete()
        mock_del_copy.assert_not_called()

    def test_replace_cached_plan_and_open_cloud_refuse_to_wipe_unsynced_live_edits(self):
        data = self.create_plan(saved=True)
        cached = PdfPlan.objects.get(pk=data['id'])
        cached.cloud_origin = 'toctou_pdf'
        cached.cloud_workbook_version = 'old_wb:1'
        cached.cloud_snapshot = 'a' * 64
        cached.save(update_fields=['cloud_origin', 'cloud_workbook_version', 'cloud_snapshot'])
        SavedProject.objects.filter(pdf_plan=cached).update(cloud_status='synced')
        LivePlanState.objects.update_or_create(pdf_plan=cached, defaults={'revision': 1, 'archived_revision': 1})

        other_data = self.create_plan(saved=False)
        other = PdfPlan.objects.get(pk=other_data['id'])
        bundle = self.client.get(data['export_project_url']).getvalue()
        with ZipFile(BytesIO(bundle)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            source = archive.read('plan/source.pdf')
            workbook = archive.read('workbooks/w1.xlsx')

        def read_with_concurrent_edit(pdf_id):
            LivePlanState.objects.filter(pdf_plan=cached).update(revision=2, archived_revision=1)
            PdfMarker.objects.create(plan=cached, page=1, x=0.4, y=0.4, label='Vivo durante descarga')
            project = {
                'id': pdf_id, 'excelId': 'new_wb', 'projectKey': cached.cloud_key,
                'name': 'Plano.pdf', 'excelName': 'Plano.xlsx',
                'date': '2026-12-22T12:00:00Z', 'pdfVersion': 'v2',
                'pdfRevision': '2', 'excelRevision': '2',
                'pdfChecksum': hashlib.sha256(source).hexdigest(),
                'excelChecksum': hashlib.sha256(workbook).hexdigest(),
            }
            return project, source, workbook, cloud_projects.manifest_metadata(manifest), manifest, ''

        with (
            patch.object(cloud_projects, 'cloud_project_reference', return_value=None),
            patch.object(cloud_projects, 'read_cloud_snapshot', side_effect=read_with_concurrent_edit),
        ):
            result, warning = cloud_projects.open_cloud_project('toctou_pdf', self.admin, replace_plan=cached)
        self.assertEqual(result.pk, cached.pk)
        self.assertEqual(warning, '')
        self.assertTrue(PdfMarker.objects.filter(plan=cached, label='Vivo durante descarga').exists())
        self.assertFalse(cloud_projects._replace_cached_plan(cached, other))
        self.assertTrue(PdfPlan.objects.filter(pk=cached.pk).exists())

    def test_merge_duplicate_local_plans_preserves_local_only_and_dirty_drafts(self):
        canon_data = self.create_plan(saved=False)
        canonical = PdfPlan.objects.get(pk=canon_data['id'])
        canonical.cloud_origin = 'merge_pdf'
        canonical.cloud_key = 'project_merge_canon'
        canonical.save(update_fields=['cloud_origin', 'cloud_key'])

        dirty_copy = PdfPlan.objects.create(
            name='DirtyDraft.pdf', size=100, imported_by=self.admin,
            cloud_origin='merge_pdf', cloud_key='project_merge_dirty',
        )
        SavedProject.objects.create(pdf_plan=dirty_copy, name='DirtyDraft.pdf', cloud_status='synced')
        PdfPlan.objects.create(
            name='Draft.pdf', size=100, imported_by=self.admin,
            draft_of=dirty_copy, draft_user=self.admin, draft_dirty=True,
        )

        local_only = PdfPlan.objects.create(
            name='LocalOnly.pdf', size=100, imported_by=self.admin,
            cloud_origin='', cloud_key='project_merge_local_only',
        )
        SavedProject.objects.create(pdf_plan=local_only, name='LocalOnly.pdf', cloud_status='local')

        synced_copy = PdfPlan.objects.create(
            name='Synced.pdf', size=100, imported_by=self.admin,
            cloud_origin='merge_pdf', cloud_key='project_merge_synced',
        )
        SavedProject.objects.create(pdf_plan=synced_copy, name='Synced.pdf', cloud_status='synced')

        cloud_projects._merge_duplicate_local_plans(canonical, self.admin, 'merge_pdf', 'project_merge_local_only')

        self.assertTrue(PdfPlan.objects.filter(pk=canonical.pk).exists())
        self.assertTrue(PdfPlan.objects.filter(pk=dirty_copy.pk).exists())
        self.assertTrue(PdfPlan.objects.filter(pk=local_only.pk).exists())
        self.assertFalse(PdfPlan.objects.filter(pk=synced_copy.pk).exists())

    def test_sync_mobile_workbook_never_overwrites_pending_web_edits(self):
        data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=data['id'])
        plan.cloud_origin = 'mob_pdf_guard'
        plan.cloud_base_state = {'mobile_workbook': {'excel_id': 'wb1', 'sha256': 'a' * 64, 'version': 'wb1:v2'}}
        plan.save(update_fields=['cloud_origin', 'cloud_base_state'])
        SavedProject.objects.filter(pdf_plan=plan).update(cloud_status='synced')
        LivePlanState.objects.update_or_create(pdf_plan=plan, defaults={'revision': 3, 'archived_revision': 2})

        with patch.object(cloud_projects, 'drive_command') as mock_drive:
            self.assertFalse(cloud_projects.sync_mobile_workbook(plan, self.admin))
        mock_drive.assert_not_called()

        LivePlanState.objects.filter(pdf_plan=plan).update(revision=3, archived_revision=3)
        SavedProject.objects.filter(pdf_plan=plan).update(cloud_status='pending')
        with patch.object(cloud_projects, 'drive_command') as mock_drive:
            self.assertFalse(cloud_projects.sync_mobile_workbook(plan, self.admin))
        mock_drive.assert_not_called()

    def test_live_edit_syncs_pending_mobile_workbook_before_mutating(self):
        data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=data['id'])
        apk_wb = self._workbook_bytes('DesdeAPK', 'Valor móvil')
        apk_sha = hashlib.sha256(apk_wb).hexdigest()
        PdfPlan.objects.filter(pk=plan.pk).update(
            cloud_origin='mob_live_pdf',
            auto_save=True,
            cloud_base_state={'mobile_workbook': {'excel_id': 'wb1', 'sha256': apk_sha, 'version': 'wb1:v2'}},
        )
        SavedProject.objects.filter(pdf_plan=plan).update(cloud_status='synced')
        LivePlanState.objects.update_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})

        def fake_drive(*args):
            self.assertEqual(args[0], '--read-workbook')
            out_dir = Path(args[args.index('--output') + 1])
            (out_dir / 'project.xlsx').write_bytes(apk_wb)
            return {
                'ok': True,
                'project': {
                    'id': 'mob_live_pdf', 'projectKey': plan.cloud_key,
                    'excelId': 'wb1', 'excelName': 'Plano.xlsx',
                    'date': '2026-12-22T12:00:00Z', 'excelRevision': '5',
                    'excelChecksum': apk_sha,
                },
            }

        with patch.object(cloud_projects, 'drive_command', side_effect=fake_drive) as mock_drive:
            resp = self.post(data['markers_url'], {'page': 1, 'x': 0.5, 'y': 0.5, 'label': 'Web'})
        self.assertEqual(resp.status_code, 201, resp.content[:300])
        mock_drive.assert_called_once()
        plan.refresh_from_db()
        self.assertIn('DesdeAPK', sheet_names(plan.workbook.content))
        self.assertNotIn('mobile_workbook', plan.cloud_base_state or {})

    def test_delete_button_source_and_clear_plan_files_preserve_shared_source_workbook(self):
        data = self.create_plan(saved=False)
        plan = PdfPlan.objects.get(pk=data['id'])
        shared_src = WorkbookDocument.objects.create(name='SharedSrc.xlsx', content=empty_workbook(), plan_mode='source')
        m1 = PdfMarker.objects.create(plan=plan, page=1, x=0.2, y=0.2, source_workbook=shared_src)
        m2 = PdfMarker.objects.create(plan=plan, page=1, x=0.6, y=0.6, source_workbook=shared_src)

        with self.captureOnCommitCallbacks(execute=True):
            m1.delete()
        self.assertTrue(WorkbookDocument.objects.filter(pk=shared_src.pk).exists())

        other_plan = PdfPlan.objects.create(name='Other.pdf', size=100, imported_by=self.admin, workbook=shared_src)
        with self.captureOnCommitCallbacks(execute=True):
            clear_plan_files('pdf', other_plan)
        self.assertTrue(WorkbookDocument.objects.filter(pk=shared_src.pk).exists())

        with self.captureOnCommitCallbacks(execute=True):
            m2.delete()
        self.assertFalse(WorkbookDocument.objects.filter(pk=shared_src.pk).exists())

    def test_pinned_content_ref_survives_cleanup_until_publish_finishes(self):
        document = WorkbookDocument.objects.create(name='Pinned.xlsx', content=b'pinned-bytes')
        ref = document.__dict__['content']
        self.assertTrue(default_storage.exists(ref))

        monitor._pin_content_refs((ref,))
        try:
            self.assertTrue(monitor.is_content_ref_pinned(ref))
            _cleanup_replaced_content(ref)
            self.assertTrue(default_storage.exists(ref))
            with self.captureOnCommitCallbacks(execute=True):
                document.delete()
            self.assertTrue(default_storage.exists(ref))
        finally:
            released = monitor._unpin_content_refs((ref,))
        self.assertEqual(released, [ref])
        self.assertFalse(monitor.is_content_ref_pinned(ref))
        _cleanup_replaced_content(ref)
        self.assertFalse(default_storage.exists(ref))

        plan_data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=plan_data['id'])
        wb_ref = WorkbookDocument.objects.values_list('content', flat=True).get(pk=plan.workbook_id)

        def check_pinned_during_upload(*args, **kwargs):
            self.assertTrue(monitor.is_content_ref_pinned(wb_ref))
            return {'drive_file_id': 'pin-wb', 'modified_time': 'v1'}

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={'drive_file_id': 'pin-pdf', 'modified_time': 'v1'}),
            patch.object(monitor, '_sync_workbook_worker', side_effect=check_pinned_during_upload),
            patch.object(monitor, 'run_supabase_sql_sync', return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            saved = SavedProject.objects.get(pdf_plan=plan)
            monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference=saved.__dict__['content'])
        self.assertFalse(monitor.is_content_ref_pinned(wb_ref))

    def test_superseded_publish_skips_stale_upload_and_sql(self):
        data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=data['id'])
        saved = SavedProject.objects.get(pdf_plan=plan)

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task') as queue,
            patch.object(monitor, '_sync_pdf_plan_worker') as pdf_worker,
            patch.object(monitor, '_sync_workbook_worker') as wb_worker,
            patch.object(monitor, 'run_supabase_sql_sync') as sql_sync,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved.saved_at, content_reference=saved.__dict__['content'])
            SavedProject.objects.filter(pk=saved.pk).delete()
            queue.call_args.args[0]()
        pdf_worker.assert_not_called()
        wb_worker.assert_not_called()
        sql_sync.assert_not_called()

        # Also test superseding after upload completes, before SQL registration.
        saved2 = SavedProject.objects.create(pdf_plan=plan, name=plan.name, saved_by=self.admin, content=b'')
        PdfPlan.objects.filter(pk=plan.pk).update(cloud_base_state={'marker': 'keep-old'})

        def supersede_during_upload(*args, **kwargs):
            SavedProject.objects.filter(pk=saved2.pk).delete()
            return {'drive_file_id': 'sup-wb', 'modified_time': 'v2'}

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task') as queue,
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={'drive_file_id': 'sup-pdf', 'modified_time': 'v2'}),
            patch.object(monitor, '_sync_workbook_worker', side_effect=supersede_during_upload),
            patch.object(monitor, 'run_supabase_sql_sync') as sql_sync,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', plan, None, saved2.saved_at, content_reference='')
            queue.call_args.args[0]()
        sql_sync.assert_not_called()
        plan.refresh_from_db()
        self.assertEqual(plan.cloud_base_state, {'marker': 'keep-old'})

    def test_delete_cloud_project_preserves_drive_on_supabase_error_and_local_on_drive_error(self):
        data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=data['id'])
        plan.cloud_origin = 'drv_fail_pdf'
        plan.save(update_fields=['cloud_origin'])
        pair = {'id': 'drv_fail_pdf', 'excelId': 'drv_fail_wb', 'name': 'A.pdf', 'projectKey': plan.cloud_key}

        def fail_supabase_write(sql, *, read_only):
            if read_only:
                return {'rows': [{'active_upload': False}]}
            raise cloud_projects.CloudUnavailable('Supabase caído')

        with (
            patch.object(cloud_projects, 'list_cloud_projects', return_value=[pair]),
            patch.object(cloud_projects, 'supabase_query', side_effect=fail_supabase_write),
            patch.object(cloud_projects, 'drive_command') as mock_drive,
        ):
            resp = self.post(
                reverse('delete_cloud_project', args=['drv_fail_pdf']),
                {'cloud_key': plan.cloud_key, 'excel_id': 'drv_fail_wb'},
            )
        self.assertEqual(resp.status_code, 503)
        mock_drive.assert_not_called()
        self.assertTrue(PdfPlan.objects.filter(pk=plan.pk).exists())
        self.assertTrue(SavedProject.objects.filter(pdf_plan=plan).exists())

        def succeed_supabase(sql, *, read_only):
            return {'rows': [{'active_upload': False}]} if read_only else {'rows': []}

        with (
            patch.object(cloud_projects, 'list_cloud_projects', return_value=[pair]),
            patch.object(cloud_projects, 'supabase_query', side_effect=succeed_supabase),
            patch.object(cloud_projects, 'drive_command', side_effect=cloud_projects.CloudUnavailable('Drive caído')),
        ):
            resp = self.post(
                reverse('delete_cloud_project', args=['drv_fail_pdf']),
                {'cloud_key': plan.cloud_key, 'excel_id': 'drv_fail_wb'},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertTrue(PdfPlan.objects.filter(pk=plan.pk).exists())
        self.assertTrue(SavedProject.objects.filter(pdf_plan=plan).exists())

    def test_clear_local_project_rejects_unsynced_plan_with_409(self):
        data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=data['id'])
        plan.cloud_origin = 'clr_unsynced_pdf'
        plan.save(update_fields=['cloud_origin'])
        SavedProject.objects.filter(pdf_plan=plan).update(cloud_status='error')

        with override_settings(PLANOS_CLOUD_MODE=False):
            resp = self.post(reverse('clear_local_project', args=['pdf', plan.pk]))
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(PdfPlan.objects.filter(pk=plan.pk).exists())

    def test_merge_only_additions_rolls_back_atomically_on_store_failure(self):
        from . import plan_workbook

        data = self.create_plan(saved=True)
        first = self.post(data['markers_url'], {'page': 1, 'x': 0.2, 'y': 0.2, 'label': 'Base'}).json()['marker']
        plan = PdfPlan.objects.get(pk=data['id'])
        plan.cloud_origin = 'merge_rb_pdf'
        plan.cloud_workbook_version = 'merge_rb_wb:v1'
        plan.cloud_base_state = cloud_save.capture_base_state(plan)
        plan.save(update_fields=['cloud_origin', 'cloud_workbook_version', 'cloud_base_state'])

        # Create second marker with its own new sheet in template mode so added_buttons matches.
        second = self.post(data['markers_url'], {'page': 1, 'x': 0.7, 'y': 0.7, 'label': 'Local nuevo'}).json()['marker']
        plan.refresh_from_db()

        remote_data = self.create_plan(saved=False)
        remote = PdfPlan.objects.get(pk=remote_data['id'])
        remote.cloud_origin = 'merge_rb_pdf'
        remote.cloud_workbook_version = 'merge_rb_wb:v2'
        remote.save(update_fields=['cloud_origin', 'cloud_workbook_version'])
        with plan.source.open('rb') as stream:
            remote.source.save('remote.pdf', stream, save=True)

        sheets_before = list(plan.workbook.plan_sheets.order_by('pk').values_list('name', flat=True))
        target = {
            'id': 'merge_rb_pdf', 'excelId': 'merge_rb_wb', 'date': 'v2',
            'projectKey': plan.cloud_key, 'pdfVersion': 'p1',
        }
        with (
            patch.object(cloud_projects, 'shared_publish_target', return_value=target),
            patch.object(cloud_projects, 'open_cloud_project', return_value=(remote, '')),
            patch.object(plan_workbook, 'store', side_effect=RuntimeError('disk full')),
        ):
            with self.assertRaises(RuntimeError):
                cloud_save.merge_only_additions(plan, self.admin)

        plan.refresh_from_db()
        self.assertEqual(set(plan.markers.values_list('label', flat=True)), {'Base', 'Local nuevo'})
        self.assertEqual(
            list(plan.workbook.plan_sheets.order_by('pk').values_list('name', flat=True)),
            sheets_before,
        )
        self.assertTrue(PdfMarker.objects.filter(pk=first['id']).exists())
        self.assertTrue(PdfMarker.objects.filter(pk=second['id']).exists())

    def test_apk_stub_without_source_is_replaced_on_open_cloud_and_serves_pdf(self):
        stub = PdfPlan.objects.create(
            name='APK Plan.pdf',
            size=0,
            pages=[{'number': 1, 'width': 612, 'height': 792}],
            imported_by=self.admin,
            source='',
            cloud_origin='',
            cloud_key='project_apk_test',
            cloud_base_state={
                'mobile_workbook': {
                    'excel_id': 'apk_xls_1',
                    'sha256': 'a' * 64,
                    'version': 'apk_xls_1:2026-12-23T00:00:00Z',
                },
            },
            cloud_workbook_version='apk_xls_1:2026-12-23T00:00:00Z',
        )
        old_stub_id = stub.pk
        role = PlanRole.objects.create(name='APK Viewers', can_view=True, all_plans=False)
        role.pdf_plans.add(stub)
        PlanEditGrant.objects.create(
            cloud_key='project_apk_test',
            user=self.owner,
            level=PlanEditGrant.Level.FULL,
        )

        self.assertFalse(SavedProject.objects.filter(pdf_plan=stub).exists())
        self.assertFalse(cloud_projects._plan_has_protected_local_data(stub))

        # Edge case: mobile bumps LivePlanState revision ahead of archived_revision on publish.
        LivePlanState.objects.create(pdf_plan=stub, revision=2, archived_revision=1)
        self.assertFalse(cloud_projects._plan_has_protected_local_data(stub))

        source = pdf_upload('apk.pdf').read()
        workbook = self._workbook_bytes('Motor 1', 'Datos APK')
        maintenance_key = str(uuid4())
        manifest = {
            'name': 'APK Plan.pdf',
            'workbook': 'w1',
            'workbook_mode': 'imported',
            'display_settings': {},
            'sectors': [],
            'sheets': [
                {'name': 'Motor 1', 'is_listing': False, 'is_primary': False, 'listing_order': 0},
            ],
            'markers': [
                {
                    'page': 1,
                    'x': 0.5,
                    'y': 0.5,
                    'label': 'Bomba APK',
                    'sheet': 'Motor 1',
                    'workbook': 'w1',
                    'has_area': False,
                    'maintenance_key': maintenance_key,
                },
            ],
        }
        project = {
            'id': 'apk-pdf-1',
            'excelId': 'apk_xls_1',
            'projectKey': 'project_apk_test',
            'name': 'APK Plan.pdf',
            'excelName': 'APK Plan.xlsx',
            'date': '2026-12-23T00:00:00Z',
            'pdfVersion': 'v1',
            'pdfRevision': '1',
            'excelRevision': '1',
            'pdfChecksum': hashlib.sha256(source).hexdigest(),
            'excelChecksum': hashlib.sha256(workbook).hexdigest(),
        }
        snapshot = (project, source, workbook, cloud_projects.manifest_metadata(manifest), manifest, '')

        with (
            patch.object(cloud_projects, 'cloud_project_reference', return_value=None),
            patch.object(cloud_projects, 'read_cloud_snapshot', return_value=snapshot) as mock_read,
        ):
            resp = self.post(reverse('open_cloud_project', args=['apk-pdf-1']) + '?cloud_key=project_apk_test')

        self.assertEqual(resp.status_code, 200, resp.content[:400])
        mock_read.assert_called_once_with('apk-pdf-1')
        new_id = resp.json()['plan']['id']
        self.assertNotEqual(new_id, old_stub_id)
        self.assertFalse(PdfPlan.objects.filter(pk=old_stub_id).exists())

        new_plan = PdfPlan.objects.get(pk=new_id)
        self.assertEqual(new_plan.cloud_key, 'project_apk_test')
        self.assertEqual(new_plan.cloud_origin, 'apk-pdf-1')
        self.assertTrue(bool(new_plan.source))
        self.assertTrue(role.pdf_plans.filter(pk=new_plan.pk).exists())
        self.assertTrue(
            PlanEditGrant.objects.filter(
                cloud_key='project_apk_test',
                user=self.owner,
                level=PlanEditGrant.Level.FULL,
            ).exists()
        )
        marker = PdfMarker.objects.get(plan=new_plan, label='Bomba APK')
        self.assertEqual(marker.maintenance_key, UUID(maintenance_key))

        pdf_resp = self.client.get(reverse('source_pdf', args=[new_plan.pk]))
        self.assertEqual(pdf_resp.status_code, 200)
        body = b''.join(pdf_resp.streaming_content)
        self.assertTrue(body.startswith(b'%PDF-'))

    def test_real_local_unsynced_plan_with_source_remains_protected(self):
        data = self.create_plan(saved=False)
        plan = PdfPlan.objects.get(pk=data['id'])
        self.assertTrue(bool(plan.source))
        self.assertFalse(plan.cloud_origin)
        self.assertTrue(cloud_projects._plan_has_protected_local_data(plan))

        source = pdf_upload('remote.pdf').read()
        workbook = self._workbook_bytes('Hoja 1', 'Remoto')
        manifest = {
            'name': 'Remote.pdf',
            'workbook': 'w1',
            'workbook_mode': 'imported',
            'display_settings': {},
            'sectors': [],
            'sheets': [
                {'name': 'Hoja 1', 'is_listing': False, 'is_primary': False, 'listing_order': 0},
            ],
            'markers': [],
        }
        project = {
            'id': 'remote-pdf-x',
            'excelId': 'remote_xls_x',
            'projectKey': 'project_remote_x',
            'name': 'Remote.pdf',
            'excelName': 'Remote.xlsx',
            'date': '2026-12-23T01:00:00Z',
            'pdfVersion': 'v1',
            'pdfRevision': '1',
            'excelRevision': '1',
            'pdfChecksum': hashlib.sha256(source).hexdigest(),
            'excelChecksum': hashlib.sha256(workbook).hexdigest(),
        }
        snapshot = (project, source, workbook, cloud_projects.manifest_metadata(manifest), manifest, '')

        with (
            patch.object(cloud_projects, 'cloud_project_reference', return_value=None),
            patch.object(cloud_projects, 'read_cloud_snapshot', return_value=snapshot),
        ):
            result, warning = cloud_projects.open_cloud_project('remote-pdf-x', self.admin, replace_plan=plan)

        self.assertEqual(result.pk, plan.pk)
        self.assertEqual(warning, '')
        self.assertTrue(PdfPlan.objects.filter(pk=plan.pk).exists())

        local_saved = PdfPlan.objects.create(
            name='LocalSavedOnly.pdf',
            size=0,
            imported_by=self.admin,
            source='',
            cloud_origin='',
            cloud_key='project_local_saved_only',
        )
        SavedProject.objects.create(pdf_plan=local_saved, name='LocalSavedOnly.pdf', cloud_status='local')
        self.assertTrue(cloud_projects._plan_has_protected_local_data(local_saved))
