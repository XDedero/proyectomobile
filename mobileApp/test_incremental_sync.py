"""Verification of incremental cloud saves and reduced storage/middleware work."""
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.db import connection
from openpyxl import load_workbook

from .drive_storage import GoogleDriveStorage
from .models import ButtonCategory, LatestMaintenance, PdfMarker, PdfPlan, SavedProject, UserProfile, WorkbookDocument
from .pdf_views import pdf_data
from .plan_workbook import _SHEET_ORDER_CACHE, _cached_sheet_names
from .shared_accounts import SharedAccountMiddleware
from .test_pdf import excel_upload, pdf_upload
from .tests import plan_fixture


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class IncrementalSyncAndPerfTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user('inc-owner', password='pw')
        cls.admin = get_user_model().objects.create_superuser('inc-admin', password='pw')
        cls.category = ButtonCategory.objects.create(name='Libre Inc', maintenance_required=False)

    def setUp(self):
        directory = TemporaryDirectory(prefix='inc-sync-')
        self.addCleanup(directory.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=directory.name))
        self.client.force_login(self.owner)

    def post(self, url, data=None):
        return self.client.post(url, json.dumps(data or {}), content_type='application/json')

    def create_plan(self):
        response = plan_fixture(self.client, 'pdf', pdf_upload())
        self.assertEqual(response.status_code, 201, response.content[:300])
        return response.json()

    def test_small_edits_send_only_incremental_sql_with_zero_drive_uploads(self):
        from . import cloud_projects, terminal_monitor as monitor

        plan = self.create_plan()
        uploaded_exc = self.client.post(plan['workbook_url'], {'file': excel_upload()})
        self.assertEqual(uploaded_exc.status_code, 200)
        sheet = uploaded_exc.json()['sheet_options'][0]['name']
        m1_resp = self.post(plan['markers_url'], {'page': 1, 'x': .2, 'y': .2, 'origin': 'sheet', 'sheet': sheet, 'category_id': str(self.category.pk)})
        self.assertEqual(m1_resp.status_code, 201, m1_resp.content[:300])
        m1 = m1_resp.json()['marker']
        m2_resp = self.post(plan['markers_url'], {'page': 1, 'x': .4, 'y': .4, 'origin': 'sheet', 'sheet': sheet, 'category_id': str(self.category.pk)})
        self.assertEqual(m2_resp.status_code, 201, m2_resp.content[:300])
        m2 = m2_resp.json()['marker']

        sql_statements = []
        next_remote_id = [100]

        def fake_supabase_query(sql, *, read_only=False):
            sql_statements.append(sql)
            # Only emulate INSERT count for remote marker id tracking.
            if 'SELECT m.id FROM public.pdf_markers' in sql:
                # Count how many remote rows currently exist in the emulated DB.
                if 'DELETE FROM public.pdf_markers WHERE plan_id IN' in sql:
                    count = PdfPlan.objects.get(pk=plan['id']).markers.count()
                    base = next_remote_id[0]
                    next_remote_id[0] += count
                    return {'rows': [{'id': base + i} for i in range(count)]}
                count = PdfPlan.objects.get(pk=plan['id']).markers.count()
                plan_obj = PdfPlan.objects.get(pk=plan['id'])
                synced = (plan_obj.cloud_base_state or {}).get('synced_cloud') or {}
                known = dict(synced.get('remote_marker_ids') or {})
                # Keep surviving ids, assign new ids for newly added pks.
                current_pks = {str(pk) for pk in plan_obj.markers.values_list('pk', flat=True)}
                surviving = sorted(v for k, v in known.items() if k in current_pks)
                added = count - len(surviving)
                new_ids = []
                for _ in range(max(0, added)):
                    new_ids.append(next_remote_id[0])
                    next_remote_id[0] += 1
                return {'rows': [{'id': rid} for rid in sorted([*surviving, *new_ids])]}
            return {'rows': [{'saved': True}]}

        def flush_sync():
            queue.call_args.args[0]()

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task') as queue,
            patch.object(cloud_projects, 'shared_publish_target') as target_mock,
            patch.object(cloud_projects, 'supabase_query', side_effect=fake_supabase_query),
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={
                'drive_file_id': 'pdf-drive-1', 'modified_time': '2026-12-14T10:00:00Z',
                'drive_version': '1', 'sha256_checksum': 'a' * 64,
            }) as pdf_worker,
            patch.object(monitor, '_sync_workbook_worker', return_value={
                'drive_file_id': 'xls-drive-1', 'modified_time': '2026-12-14T10:00:01Z',
                'drive_version': '1', 'sha256_checksum': 'b' * 64,
            }) as excel_worker,
        ):
            # 1) Initial publication uploads PDF + Excel and records remote_marker_ids.
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
            flush_sync()
            self.assertEqual(pdf_worker.call_count, 1)
            self.assertEqual(excel_worker.call_count, 1)
            plan_obj = PdfPlan.objects.get(pk=plan['id'])
            remote_ids = plan_obj.cloud_base_state['synced_cloud']['remote_marker_ids']
            self.assertEqual(set(remote_ids.keys()), {str(m1['id']), str(m2['id'])})
            rid1, rid2 = remote_ids[str(m1['id'])], remote_ids[str(m2['id'])]

            # 2) Move 1 button -> 0 Drive calls, 0 snapshot DELETEs, 1 targeted UPDATE.
            pdf_worker.reset_mock()
            excel_worker.reset_mock()
            target_mock.reset_mock()
            sql_statements.clear()
            self.assertEqual(self.post(m1['update_url'], {'x': .75, 'y': .65}).status_code, 200)
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
            flush_sync()
            pdf_worker.assert_not_called()
            excel_worker.assert_not_called()
            target_mock.assert_not_called()
            self.assertEqual(len(sql_statements), 1)
            self.assertNotIn('DELETE FROM public.pdf_markers', sql_statements[0])
            self.assertIn(f'WHERE id = {rid1} AND plan_id =', sql_statements[0])
            self.assertNotIn(f'WHERE id = {rid2} AND plan_id =', sql_statements[0])

            # 3) Add 1 button sharing the existing sheet -> 0 Drive calls, INSERT only, new id tracked.
            sql_statements.clear()
            current_sheet = PdfMarker.objects.get(pk=m1['id']).sheet_name
            m3_resp = self.post(plan['markers_url'], {'page': 1, 'x': .6, 'y': .2, 'origin': 'sheet', 'sheet': current_sheet, 'category_id': str(self.category.pk)})
            self.assertEqual(m3_resp.status_code, 201, m3_resp.content[:300])
            m3 = m3_resp.json()['marker']
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
            flush_sync()
            pdf_worker.assert_not_called()
            excel_worker.assert_not_called()
            target_mock.assert_not_called()
            self.assertEqual(len(sql_statements), 1)
            self.assertNotIn('DELETE FROM public.pdf_markers', sql_statements[0])
            self.assertIn('INSERT INTO public.pdf_markers', sql_statements[0])
            self.assertNotIn('UPDATE public.pdf_markers', sql_statements[0])
            plan_obj.refresh_from_db()
            rid3 = plan_obj.cloud_base_state['synced_cloud']['remote_marker_ids'][str(m3['id'])]
            self.assertIsInstance(rid3, int)

            # 4) Delete 1 button (sheet still used by m1 & m2) -> 0 Drive calls, targeted DELETE for rid3 only.
            sql_statements.clear()
            self.assertEqual(self.post(m3['delete_url']).status_code, 200)
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
            flush_sync()
            pdf_worker.assert_not_called()
            excel_worker.assert_not_called()
            target_mock.assert_not_called()
            self.assertEqual(len(sql_statements), 1)
            self.assertIn(f'AND id IN ({rid3})', sql_statements[0])
            self.assertNotIn('DELETE FROM public.pdf_markers WHERE plan_id IN', sql_statements[0])

            # 5) Edit button_scale only via display_url -> 0 Drive calls, targeted marker UPDATE only.
            sql_statements.clear()
            self.assertEqual(self.post(plan['display_url'], {'button_id': m1['id'], 'button_scale': .5}).status_code, 200)
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
            flush_sync()
            pdf_worker.assert_not_called()
            excel_worker.assert_not_called()
            self.assertEqual(len(sql_statements), 1)
            self.assertIn(f'WHERE id = {rid1} AND plan_id =', sql_statements[0])
            self.assertNotIn(f'WHERE id = {rid2} AND plan_id =', sql_statements[0])
            self.assertNotIn('DELETE FROM public.pdf_markers', sql_statements[0])

            # 6) Save again with zero changes -> 0 Drive calls AND 0 SQL calls.
            sql_statements.clear()
            queue.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
            flush_sync()
            pdf_worker.assert_not_called()
            excel_worker.assert_not_called()
            self.assertEqual(sql_statements, [])

            # 7) Edit Excel cell only -> 0 PDF upload calls, 1 Excel upload call, 0 marker DELETEs.
            sql_statements.clear()
            target_mock.return_value = {
                'id': 'pdf-drive-1', 'name': plan['name'], 'projectKey': plan['cloud_key'],
                'pdfVersion': '2026-12-14T10:00:00Z', 'pdfChecksum': plan_obj.cloud_base_state['source'],
                'excelId': 'xls-drive-1', 'date': '2026-12-14T10:00:01Z',
            }
            doc = WorkbookDocument.objects.get(pk=uploaded_exc.json()['workbook']['id'])
            meta = self.client.get(reverse('workbook_metadata', args=[doc.pk])).json()
            self.assertEqual(self.post(meta['save_url'], {
                'revision': meta['revision'],
                'edits': [{'sheet': current_sheet, 'row': 3, 'col': 1, 'value': 'Editado incremental'}],
            }).status_code, 200)
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
            flush_sync()
            pdf_worker.assert_not_called()
            self.assertEqual(excel_worker.call_count, 1)
            self.assertNotIn('DELETE FROM public.pdf_markers', sql_statements[0])
            self.assertNotIn('UPDATE public.pdf_markers', sql_statements[0])

    def test_cloud_mode_and_live_save_leave_saved_project_content_empty_and_retry_works(self):
        from . import live_plans, terminal_monitor as monitor

        plan = self.create_plan()
        live = self.post(plan['auto_save_url'], {'auto_save': True}).json()['plan']
        self.assertEqual(self.post(live['markers_url'], {'page': 1, 'x': .25, 'y': .35}).status_code, 201)
        state = live['id']
        live_state_id = PdfPlan.objects.get(pk=state).live_state.pk
        with patch.object(monitor, 'is_monitor_enabled', return_value=False):
            live_plans.backup(live_state_id)
        saved = SavedProject.objects.get(pdf_plan_id=state)
        self.assertEqual(saved.__dict__['content'], '')
        exported = self.client.get(reverse('download_saved_project', args=[saved.pk]))
        self.assertEqual(exported.status_code, 200)
        body = b''.join(exported.streaming_content)
        exported.close()
        with ZipFile(BytesIO(body)) as archive:
            self.assertIn('manifest.json', archive.namelist())
            self.assertIn('plan/source.pdf', archive.namelist())

        SavedProject.objects.filter(pk=saved.pk).update(
            cloud_status='pending',
            saved_at=timezone.now() - timezone.timedelta(seconds=180),
        )
        monitor._REGISTRATION_RETRIES.clear()
        monitor._ACTIVE_PUBLISH_KEYS.clear()
        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, 'queue_saved_project_sync') as requeue,
        ):
            monitor.retry_cloud_registrations([saved.pk])
        requeue.assert_called_once()
        self.assertEqual(requeue.call_args.kwargs['content_reference'], '')

    def test_signals_never_download_file_content(self):
        from . import terminal_monitor as monitor

        plan = self.create_plan()
        doc = PdfPlan.objects.get(pk=plan['id']).workbook
        saved = SavedProject.objects.create(pdf_plan_id=plan['id'], name='Test', content='')
        with (
            patch.object(monitor, 'is_terminal_debug_enabled', return_value=True),
            patch.object(monitor, 'print_live_event'),
            patch.object(default_storage, 'open', side_effect=AssertionError('signal read content')),
        ):
            monitor.on_workbook_saved(WorkbookDocument, doc, created=False)
            monitor.on_project_saved(SavedProject, saved, created=False)

    def test_drive_exists_uses_cache_and_cached_sheet_names_skips_stat_in_cloud(self):
        storage = GoogleDriveStorage()
        name = 'gdrive/cacheid123/test.xlsx'
        cache_path = storage._cache_path(name)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(b'cached-bytes')
        with patch.object(storage, 'command', side_effect=AssertionError('called --stat')) as cmd:
            self.assertTrue(storage.exists(name))
            cmd.assert_not_called()

        plan = self.create_plan()
        doc = PdfPlan.objects.get(pk=plan['id']).workbook
        _SHEET_ORDER_CACHE.clear()
        first_names = _cached_sheet_names(doc)
        self.assertTrue(first_names)
        with (
            override_settings(PLANOS_CLOUD_MODE=True),
            patch.object(default_storage, 'exists', side_effect=AssertionError('exists called on cloud cache hit')),
        ):
            self.assertEqual(_cached_sheet_names(doc), first_names)

    def test_shared_account_middleware_skips_transaction_when_revision_matches(self):
        user = get_user_model().objects.create_user('shared_inc', password='pw')
        cloud_uuid = uuid4()
        UserProfile.objects.create(user=user, rut='11111111-1', role='worker', cloud_id=cloud_uuid, cloud_revision=5)

        called = []
        middleware = SharedAccountMiddleware(lambda req: 'OK')
        request = type('Req', (), {'user': user})()
        account_row = {'id': str(cloud_uuid), 'revision': 5, 'is_active': True, 'rut': '11111111-1',
                       'first_name': '', 'last_name': '', 'password_hash': user.password,
                       'role': 'worker', 'username': user.username}
        with (
            override_settings(APP_SHARED_ACCOUNTS=True),
            patch('mobileApp.shared_accounts.query', return_value=[account_row]),
            patch('mobileApp.shared_accounts.apply_account', side_effect=lambda data: called.append(data) or (user, False)),
        ):
            self.assertEqual(middleware(request), 'OK')
            self.assertEqual(called, [])

    def test_pdf_data_avoids_n_plus_one_on_latest_maintenance(self):
        plan = self.create_plan()
        plan_obj = PdfPlan.objects.get(pk=plan['id'])
        markers = [PdfMarker.objects.create(plan=plan_obj, page=1, x=.1 * (i + 1), y=.2) for i in range(5)]
        for marker in markers:
            key = uuid4()
            marker.maintenance_key = key
            marker.save(update_fields=['maintenance_key'])
            LatestMaintenance.objects.create(pk=key, title='Listo', performed_on=timezone.localdate())

        with CaptureQueriesContext(connection) as queries:
            data = pdf_data(plan_obj)
        self.assertEqual(len(data['markers']), 5)
        latest_queries = [q for q in queries if 'mobileApp_latestmaintenance' in q['sql']]
        self.assertLessEqual(len(latest_queries), 1)
