from datetime import timedelta
import json
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import OperationalError
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import cloud_projects, live_plans, terminal_monitor as monitor
from .models import DeletedPlanRecord, LivePlanState, PdfMarker, PdfPlan, SavedProject, UserProfile
from .project_views import clear_plan_files
from .test_pdf import pdf_upload
from .tests import plan_fixture


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class PlanIntegrityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.owner = user_model.objects.create_user('integridad_owner', password='test')
        UserProfile.objects.create(user=cls.owner, rut='77777777-7', role=UserProfile.Role.WORKER)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='plan-integrity-')
        self.addCleanup(directory.cleanup)
        setting = override_settings(MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.client.force_login(self.owner)

    def post(self, url, data=None):
        return self.client.post(url, json.dumps(data or {}), content_type='application/json')

    def create_plan(self, saved=True):
        response = plan_fixture(self.client, 'pdf', pdf_upload())
        self.assertEqual(response.status_code, 201, response.content[:400])
        plan = response.json()
        if saved:
            self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
        return plan

    def test_error_cloud_status_prevents_refresh_and_open_cloud_wipe(self):
        plan = self.create_plan(saved=True)
        obj = PdfPlan.objects.get(pk=plan['id'])
        obj.cloud_origin = 'err-guard-pdf'
        obj.cloud_workbook_version = 'err-guard-excel:1'
        obj.save(update_fields=['cloud_origin', 'cloud_workbook_version'])
        marker = PdfMarker.objects.create(plan=obj, page=1, x=0.25, y=0.25, label='Sin subir')
        SavedProject.objects.filter(pdf_plan=obj).update(cloud_status='error')
        LivePlanState.objects.update_or_create(pdf_plan=obj, defaults={'revision': 4, 'archived_revision': 4})

        saved_at = SavedProject.objects.get(pdf_plan=obj).saved_at.isoformat()
        with patch('mobileApp.cloud_projects.cloud_project_reference') as mock_ref:
            version_resp = self.client.get(plan['version_url'], {'version': saved_at}).json()
        self.assertFalse(version_resp['remote'])
        mock_ref.assert_not_called()

        with patch('mobileApp.cloud_projects.open_cloud_project') as mock_restore:
            refresh_resp = self.post(plan['refresh_url'])
            open_resp = self.post(reverse('open_cloud_project', args=['err-guard-pdf']))
        self.assertEqual(refresh_resp.status_code, 200)
        self.assertEqual(open_resp.status_code, 200)
        self.assertEqual(refresh_resp.json()['plan']['id'], obj.pk)
        self.assertEqual(open_resp.json()['id'], obj.pk) if 'id' in open_resp.json() else self.assertEqual(open_resp.json()['plan']['id'], obj.pk)
        mock_restore.assert_not_called()
        self.assertTrue(PdfMarker.objects.filter(pk=marker.pk).exists())

    def test_merge_duplicate_local_plans_preserves_error_and_unarchived(self):
        canonical_data = self.create_plan(saved=False)
        canonical = PdfPlan.objects.get(pk=canonical_data['id'])
        canonical.cloud_origin = 'dup-pdf'
        canonical.cloud_key = 'project_dup_1'
        canonical.save(update_fields=['cloud_origin', 'cloud_key'])
        err_copy = PdfPlan.objects.create(
            name='Error.pdf', size=100, imported_by=self.owner, cloud_origin='dup-pdf', cloud_key='project_dup_err',
        )
        SavedProject.objects.create(pdf_plan=err_copy, name='Error.pdf', cloud_status='error')

        live_copy = PdfPlan.objects.create(
            name='Unarchived.pdf', size=100, imported_by=self.owner, cloud_origin='dup-pdf', cloud_key='project_dup_live',
        )
        LivePlanState.objects.create(pdf_plan=live_copy, revision=3, archived_revision=2)

        synced_copy = PdfPlan.objects.create(
            name='Synced.pdf', size=100, imported_by=self.owner, cloud_origin='dup-pdf', cloud_key='project_dup_sync',
        )
        SavedProject.objects.create(pdf_plan=synced_copy, name='Synced.pdf', cloud_status='synced')

        cloud_projects._merge_duplicate_local_plans(canonical, self.owner, 'dup-pdf', 'project_dup_1')

        self.assertTrue(PdfPlan.objects.filter(pk=canonical.pk).exists())
        self.assertTrue(PdfPlan.objects.filter(pk=err_copy.pk).exists())
        self.assertTrue(PdfPlan.objects.filter(pk=live_copy.pk).exists())
        self.assertFalse(PdfPlan.objects.filter(pk=synced_copy.pk).exists())

    def test_clear_plan_files_and_delete_pdf_plan_keep_shared_source(self):
        admin = get_user_model().objects.create_superuser('integridad_admin_shared', password='test')
        UserProfile.objects.create(user=admin, rut='66666666-6', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        plan_data = self.create_plan(saved=False)
        first = PdfPlan.objects.get(pk=plan_data['id'])
        shared_name = first.source.name
        storage = first.source.storage
        self.assertTrue(storage.exists(shared_name))

        second = PdfPlan.objects.create(
            name='Copia compartida.pdf',
            size=first.size,
            pages=first.pages,
            imported_by=self.owner,
            owner_username=self.owner.get_username(),
            source=shared_name,
        )

        with self.captureOnCommitCallbacks(execute=True):
            clear_plan_files('pdf', first)
        self.assertFalse(PdfPlan.objects.filter(pk=first.pk).exists())
        self.assertTrue(PdfPlan.objects.filter(pk=second.pk).exists())
        self.assertTrue(storage.exists(shared_name))

        with self.captureOnCommitCallbacks(execute=True):
            denied = self.post(reverse('delete_pdf_plan', args=[second.pk]))
        self.assertEqual(denied.status_code, 403)
        self.assertTrue(PdfPlan.objects.filter(pk=second.pk).exists())

        self.client.force_login(admin)
        with self.captureOnCommitCallbacks(execute=True):
            del_resp = self.post(reverse('delete_pdf_plan', args=[second.pk]))
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(PdfPlan.objects.filter(pk=second.pk).exists())
        self.assertFalse(storage.exists(shared_name))

    def test_retry_cloud_registrations_recovers_missing_workbook_and_stale_local(self):
        old_time = timezone.now() - timedelta(seconds=120)
        no_wb = PdfPlan.objects.create(
            name='SinExcel.pdf', size=100, imported_by=self.owner, auto_save=True, workbook=None,
        )
        saved_no_wb = SavedProject.objects.create(
            pdf_plan=no_wb, name='SinExcel.pdf', saved_by=self.owner, cloud_status='error',
        )
        SavedProject.objects.filter(pk=saved_no_wb.pk).update(saved_at=old_time)

        local_plan_data = self.create_plan(saved=True)
        local_plan = PdfPlan.objects.get(pk=local_plan_data['id'])
        local_plan.auto_save = True
        local_plan.save(update_fields=['auto_save'])
        saved_local = SavedProject.objects.get(pdf_plan=local_plan)
        SavedProject.objects.filter(pk=saved_local.pk).update(cloud_status='local', saved_at=old_time)

        queued_ids = []
        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, 'queue_saved_project_sync', side_effect=lambda kind, p, *a, **kw: queued_ids.append(p.pk)),
        ):
            monitor._REGISTRATION_RETRIES.clear()
            monitor.retry_cloud_registrations([saved_no_wb.pk, saved_local.pk])

        no_wb.refresh_from_db()
        self.assertIsNotNone(no_wb.workbook_id)
        self.assertIn(no_wb.pk, queued_ids)
        self.assertIn(local_plan.pk, queued_ids)

    def test_live_backup_retries_transient_sqlite_lock(self):
        calls = []

        def flaky_backup(state_id):
            calls.append(state_id)
            if len(calls) == 1:
                raise OperationalError('database is locked')

        class _ImmediateExecutor:
            def submit(self, fn):
                fn()

        with (
            patch.object(live_plans, '_workers', _ImmediateExecutor()),
            patch.object(live_plans, 'backup', side_effect=flaky_backup),
            patch.object(live_plans, 'sleep') as mock_sleep,
        ):
            live_plans._submit_backup(('t', 99999), 99999)

        self.assertEqual(len(calls), 2)
        mock_sleep.assert_called_once()

    def test_delete_plan_a_never_affects_plan_b_with_same_title(self):
        admin = get_user_model().objects.create_superuser('integridad_admin_del', password='test')
        UserProfile.objects.create(user=admin, rut='88888888-8', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        self.client.force_login(admin)

        data_a = self.create_plan(saved=True)
        data_b = self.create_plan(saved=True)
        plan_a = PdfPlan.objects.get(pk=data_a['id'])
        plan_b = PdfPlan.objects.get(pk=data_b['id'])
        plan_a.name = 'MOTORES VTI'
        plan_a.cloud_origin = 'pdf_a'
        plan_a.save(update_fields=['name', 'cloud_origin'])
        plan_b.name = 'MOTORES VTI'
        plan_b.cloud_origin = 'pdf_b'
        plan_b.save(update_fields=['name', 'cloud_origin'])
        marker_b = PdfMarker.objects.create(plan=plan_b, page=1, x=0.5, y=0.5, label='Conservar B')
        source_b = plan_b.source.name
        storage_b = plan_b.source.storage

        pair_a = {'id': 'pdf_a', 'excelId': 'excel_a', 'name': 'MOTORES VTI.pdf', 'projectKey': plan_a.cloud_key}
        pair_b = {'id': 'pdf_b', 'excelId': 'excel_b', 'name': 'MOTORES VTI.pdf', 'projectKey': plan_b.cloud_key}
        sql_calls = []

        def fake_sql(sql, *, read_only):
            sql_calls.append((read_only, sql))
            return {'rows': [{'active_upload': False}]} if read_only else {'rows': []}

        with (
            patch.object(cloud_projects, 'list_cloud_projects', return_value=[pair_a, pair_b]),
            patch.object(cloud_projects, 'drive_command') as mock_drive,
            patch.object(cloud_projects, 'supabase_query', side_effect=fake_sql),
        ):
            resp = self.post(
                reverse('delete_cloud_project', args=['pdf_a']),
                {'cloud_key': plan_a.cloud_key, 'excel_id': 'excel_a'},
            )

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(mock_drive.call_args_list[0].args, ('--delete-project', '--drive-id', 'pdf_a', '--excel-id', 'excel_a'))
        self.assertEqual(len(sql_calls), 2)
        self.assertIn("drive_file_id = 'pdf_a'", sql_calls[1][1])
        self.assertIn("drive_file_id = 'excel_a'", sql_calls[1][1])
        self.assertNotIn('pdf_b', sql_calls[1][1])
        self.assertNotIn('excel_b', sql_calls[1][1])
        self.assertIn("to_regclass('app_mobile.projects')", sql_calls[1][1])
        self.assertIn('DELETE FROM app_mobile.projects', sql_calls[1][1])
        self.assertNotIn('SET deleted_at = now()', sql_calls[1][1])

        self.assertFalse(PdfPlan.objects.filter(pk=plan_a.pk).exists())
        self.assertTrue(PdfPlan.objects.filter(pk=plan_b.pk).exists())
        self.assertTrue(PdfMarker.objects.filter(pk=marker_b.pk).exists())
        self.assertTrue(SavedProject.objects.filter(pdf_plan=plan_b).exists())
        self.assertTrue(storage_b.exists(source_b))
        self.assertEqual(DeletedPlanRecord.objects.count(), 0)

    def test_delete_cloud_project_rejects_mismatched_identity_and_active_upload(self):
        admin = get_user_model().objects.create_superuser('integridad_admin_chk', password='test')
        UserProfile.objects.create(user=admin, rut='99999999-9', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        self.client.force_login(admin)

        data_a = self.create_plan(saved=True)
        plan_a = PdfPlan.objects.get(pk=data_a['id'])
        plan_a.cloud_origin = 'pdf_chk_a'
        plan_a.save(update_fields=['cloud_origin'])
        pair_a = {'id': 'pdf_chk_a', 'excelId': 'excel_chk_a', 'name': 'A.pdf', 'projectKey': plan_a.cloud_key}

        with (
            patch.object(cloud_projects, 'list_cloud_projects', return_value=[pair_a]),
            patch.object(cloud_projects, 'drive_command') as mock_drive,
            patch.object(cloud_projects, 'supabase_query') as mock_sql,
        ):
            mismatch_key = self.post(
                reverse('delete_cloud_project', args=['pdf_chk_a']),
                {'cloud_key': 'project_other_plan', 'excel_id': 'excel_chk_a'},
            )
            mismatch_excel = self.post(
                reverse('delete_cloud_project', args=['pdf_chk_a']),
                {'cloud_key': plan_a.cloud_key, 'excel_id': 'excel_stale'},
            )
        self.assertEqual(mismatch_key.status_code, 409)
        self.assertEqual(mismatch_excel.status_code, 409)
        mock_drive.assert_not_called()
        mock_sql.assert_not_called()
        self.assertTrue(PdfPlan.objects.filter(pk=plan_a.pk).exists())

        with (
            patch.object(cloud_projects, 'list_cloud_projects', return_value=[pair_a]),
            patch.object(cloud_projects, 'drive_command') as mock_drive,
            patch.object(cloud_projects, 'supabase_query', return_value={'rows': [{'active_upload': True}]}),
        ):
            blocked = self.post(
                reverse('delete_cloud_project', args=['pdf_chk_a']),
                {'cloud_key': plan_a.cloud_key, 'excel_id': 'excel_chk_a'},
            )
        self.assertEqual(blocked.status_code, 409)
        mock_drive.assert_not_called()
        self.assertTrue(PdfPlan.objects.filter(pk=plan_a.pk).exists())

    def test_delete_pdf_plan_with_cloud_snapshot_triggers_permanent_cloud_delete_without_tombstone(self):
        admin = get_user_model().objects.create_superuser('integridad_admin_snap', password='test')
        UserProfile.objects.create(user=admin, rut='55555555-5', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        data = self.create_plan(saved=True)
        plan = PdfPlan.objects.get(pk=data['id'])
        plan.cloud_origin = 'pdf_snap_1'
        plan.cloud_snapshot = 'a' * 64
        plan.save(update_fields=['cloud_origin', 'cloud_snapshot'])
        self.client.force_login(admin)

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()),
            patch.object(monitor, '_delete_drive_copy') as mock_del_copy,
        ):
            with self.captureOnCommitCallbacks(execute=True):
                resp = self.post(reverse('delete_pdf_plan', args=[plan.pk]))

        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(mock_del_copy.call_count, 2)
        self.assertEqual(DeletedPlanRecord.objects.count(), 0)

    def test_saved_projects_returns_no_tombstones_and_updates_catalog_revision(self):
        rev_initial = self.client.get(reverse('saved_projects')).json()['catalog_revision']
        err_data = self.create_plan(saved=True)
        err_plan = PdfPlan.objects.get(pk=err_data['id'])
        SavedProject.objects.filter(pdf_plan=err_plan).update(cloud_status='error')

        after_resp = self.client.get(reverse('saved_projects')).json()
        self.assertIn('cloud_mode', after_resp)
        rev_after_add = after_resp['catalog_revision']
        self.assertNotEqual(rev_initial, rev_after_add)

        SavedProject.objects.filter(pdf_plan=err_plan).update(cloud_status='synced')
        rev_after_synced = cloud_projects.catalog_revision_token()
        self.assertNotEqual(rev_after_add, rev_after_synced)

        PdfPlan.objects.filter(pk=err_plan.pk).update(cloud_origin='drv_origin_linked')
        rev_after_origin = cloud_projects.catalog_revision_token()
        self.assertNotEqual(rev_after_synced, rev_after_origin)

        self.assertIsNone(cloud_projects.record_plan_deletion(
            cloud_key='project_deleted_one',
            cloud_origin='drv_deleted_one',
            plan_name='Plano borrado',
            deleted_by=self.owner,
            scope='global',
        ))
        resp = self.client.get(reverse('saved_projects'), {
            'status': '1',
            'pdf': 999999,
            'pdf_key': 'project_deleted_one',
            'pdf_origin': 'drv_deleted_one',
        }).json()
        self.assertFalse(resp['availability']['pdf']['exists'])
        self.assertNotIn('tombstoned', resp['availability']['pdf'])
        self.assertEqual(resp['deleted'], [])
        self.assertEqual(DeletedPlanRecord.objects.count(), 0)
        self.assertTrue(PdfPlan.objects.filter(pk=err_plan.pk).exists())

    def test_delete_cloud_project_removes_all_matching_local_copies(self):
        admin = get_user_model().objects.create_superuser('integridad_admin_dups', password='test')
        UserProfile.objects.create(user=admin, rut='44444444-4', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        self.client.force_login(admin)

        data_a = self.create_plan(saved=True)
        plan_a = PdfPlan.objects.get(pk=data_a['id'])
        plan_a.cloud_origin = 'pdf_dup_del'
        plan_a.save(update_fields=['cloud_origin'])
        dup_copy = PdfPlan.objects.create(
            name='Copia duplicada.pdf', size=100, imported_by=admin,
            cloud_origin='pdf_dup_del', cloud_key='project_dup_other_key',
        )
        SavedProject.objects.create(pdf_plan=dup_copy, name='Copia duplicada.pdf', cloud_status='synced')
        pair = {'id': 'pdf_dup_del', 'excelId': 'excel_dup_del', 'name': 'Plano.pdf', 'projectKey': plan_a.cloud_key}

        def fake_sql(sql, *, read_only):
            return {'rows': [{'active_upload': False}]} if read_only else {'rows': []}

        with (
            patch.object(cloud_projects, 'list_cloud_projects', return_value=[pair]),
            patch.object(cloud_projects, 'drive_command'),
            patch.object(cloud_projects, 'supabase_query', side_effect=fake_sql),
        ):
            resp = self.post(
                reverse('delete_cloud_project', args=['pdf_dup_del']),
                {'cloud_key': plan_a.cloud_key, 'excel_id': 'excel_dup_del'},
            )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertFalse(PdfPlan.objects.filter(pk=plan_a.pk).exists())
        self.assertFalse(PdfPlan.objects.filter(pk=dup_copy.pk).exists())
