"""Manual publication, private working copies and creator-managed editing."""
from io import BytesIO
import json
import tempfile
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .cloud_projects import CloudUnavailable
from .models import ButtonCategory, PdfPlan, Plan, ProjectSyncReceipt, SavedProject, UserProfile
from .test_pdf import excel_upload, pdf_upload
from .tests import dxf_file, plan_fixture


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class PlanCollaborationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.owner = users.objects.create_user('plan-owner')
        cls.worker = users.objects.create_user('plan-worker')
        cls.viewer = users.objects.create_user('plan-viewer')
        cls.admin = users.objects.create_superuser('plan-admin')
        cls.other_admin = users.objects.create_superuser('plan-secondary-admin')
        for user, rut, role in [(cls.owner, '11111111-1', 'worker'), (cls.worker, '22222222-2', 'worker'),
                                (cls.viewer, '12345678-5', 'viewer'), (cls.admin, '33333333-3', 'administrator')]:
            UserProfile.objects.create(user=user, rut=rut, role=role)
        UserProfile.objects.filter(user=cls.admin).update(is_primary_administrator=True)
        UserProfile.objects.create(user=cls.other_admin, rut='44444444-4', role='administrator')

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = override_settings(MEDIA_ROOT=directory.name)
        config.enable()
        self.addCleanup(config.disable)
        self.client.force_login(self.owner)
        self.other = Client()
        self.other.force_login(self.worker)

    def post(self, url, data=None, client=None):
        return (client or self.client).post(url, data or {}, content_type='application/json')

    def original(self, kind, saved=True):
        response = plan_fixture(self.client, kind, pdf_upload() if kind == 'pdf' else dxf_file())
        self.assertEqual(response.status_code, 201 if kind == 'pdf' else 200, response.content[:400])
        plan = response.json()
        if saved:
            self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
        return plan

    def draft(self, original, client=None):
        response = self.post(original['draft_url'], client=client)
        self.assertEqual(response.status_code, 200, response.content[:400])
        return response.json()['plan']

    def grant(self, original, ids):
        return self.post(original['permissions_url'], {'user_ids': ids})

    def test_live_workbook_merges_distinct_cells_and_preserves_conflicts(self):
        plan = self.original('pdf', saved=False)
        self.assertFalse(plan['auto_save'])
        book_before = self.client.get(plan['workbook']['metadata_url']).json()
        # With auto_save disabled, live headers are rejected.
        self.assertEqual(self.client.post(book_before['save_url'], {
            'revision': book_before['revision'], 'edits': [],
        }, content_type='application/json', headers={
            'X-Live-Plan': 'pdf/' + plan['cloud_key'], 'X-Live-Token': str(uuid4())}).status_code, 409)
        plan = self.post(plan['auto_save_url'], {'auto_save': True}).json()['plan']
        self.assertTrue(plan['auto_save'])
        self.post(plan['permissions_url'], {'grants': [{'user_id': self.worker.pk, 'level': 'full'}]})
        book = self.client.get(plan['workbook']['metadata_url']).json()
        sheet = book['sheets'][0]['name']

        def write_cell(client, col, value):
            return client.post(book['save_url'], {
                'revision': book['revision'], 'edits': [
                    {'sheet': sheet, 'row': 20, 'col': col, 'value': value, 'previous': None}],
            }, content_type='application/json', headers={
                'X-Live-Plan': 'pdf/' + plan['cloud_key'], 'X-Live-Token': str(uuid4())})

        self.assertEqual(write_cell(self.client, 1, 'Primera').status_code, 200)
        self.assertEqual(write_cell(self.other, 2, 'Segunda').status_code, 200)
        self.assertEqual(write_cell(self.other, 1, 'Conflicto').status_code, 409)
        content = PdfPlan.objects.get(pk=plan['id']).workbook.content
        with BytesIO(content) as stream:
            wb = load_workbook(stream)
            self.assertEqual([wb[sheet].cell(20, col).value for col in (1, 2)], ['Primera', 'Segunda'])
            wb.close()

    def test_live_edits_share_stable_ids_and_retry_once(self):
        from .live_plans import backup
        from .models import LivePlanState
        for kind in ('pdf', 'dxf'):
            with self.subTest(kind=kind):
                plan = self.original(kind, saved=False)
                self.assertFalse(plan['auto_save'])
                plan = self.post(plan['auto_save_url'], {'auto_save': True}).json()['plan']
                self.assertTrue(plan['auto_save'])
                self.post(plan['permissions_url'], {'grants': [{'user_id': self.worker.pk, 'level': 'full'}]})
                clients = (self.client, self.other)
                marker_ids = []
                url = reverse('live_plan_changes', args=[kind, plan['id']])
                for client in clients:
                    headers = {'X-Live-Plan': kind + '/' + plan['cloud_key'], 'X-Live-Token': str(uuid4())}
                    point = {'x': .4, 'y': .6, 'page': 1} if kind == 'pdf' else {'svg_x': 30, 'svg_y': 30}
                    def add():
                        return client.post(plan['markers_url'], point, content_type='application/json', headers=headers)
                    result = add()
                    self.assertEqual(result.status_code, 201, result.content)
                    marker_ids.append(result.json()['marker' if kind == 'pdf' else 'motor']['id'])
                    self.assertTrue(add().json()['already_applied'])
                shared = self.other.get(url).json()
                ids = {m['id'] for m in shared['plan']['markers' if kind == 'pdf' else 'motors']}
                self.assertTrue(set(marker_ids) <= ids)
                self.assertEqual(self.other.get(url, {'since': shared['revision']}).status_code, 204)
                state = LivePlanState.objects.get(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': plan['id']})
                backup(state.pk)
                state.refresh_from_db()
                self.assertEqual(state.archived_revision, state.revision)
                self.assertTrue(SavedProject.objects.filter(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': plan['id']}).exists())

    def test_auto_save_opt_in_permissions_draft_promotion_and_disable_flush(self):
        from .models import LivePlanState, PlanEditGrant
        for kind, model, related in [('pdf', PdfPlan, 'markers'), ('dxf', Plan, 'motors')]:
            with self.subTest(kind=kind):
                original = self.original(kind, saved=False)
                self.assertFalse(original['auto_save'])
                self.assertTrue(original['permissions']['can_toggle_auto_save'])
                self.assertFalse(SavedProject.objects.filter(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': original['id']}).exists())
                self.assertFalse(LivePlanState.objects.filter(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': original['id']}).exists())

                # Grant full to worker and confirm worker still cannot toggle auto_save, while secondary admin can.
                self.post(original['permissions_url'], {'grants': [{'user_id': self.worker.pk, 'level': 'full'}]})
                worker_view = self.other.get(original['detail_url']).json()
                self.assertFalse(worker_view['permissions']['can_toggle_auto_save'])
                self.assertEqual(self.post(original['auto_save_url'], {'auto_save': True}, self.other).status_code, 403)
                viewer_client = Client()
                viewer_client.force_login(self.viewer)
                self.assertEqual(self.post(original['auto_save_url'], {'auto_save': True}, viewer_client).status_code, 403)

                # Sector-restricted secondary admin also cannot toggle auto_save.
                if kind == 'pdf':
                    detail = self.client.get(original['detail_url']).json()
                    width, height = detail['pages'][0]['width'], detail['pages'][0]['height']
                    left, top = 0.0, 0.0
                else:
                    from xml.etree import ElementTree
                    left, top, width, height = map(float, ElementTree.fromstring(
                        Plan.objects.get(pk=original['id']).svg).get('viewBox').split())
                unit = max(width, height) / 1000
                cx, cy = width / unit / 2, height / unit / 2
                sector = {'id': str(uuid4()), 'name': 'Zona', 'page': 1, 'shape': 'rectangle',
                          'color': '#22c55e', 'x': cx, 'y': cy, 'width': 200, 'height': 200, 'rotation': 0}
                self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
                PlanEditGrant.objects.update_or_create(
                    cloud_key=original['cloud_key'], user=self.other_admin,
                    defaults={'level': 'sector', 'sector_id': sector['id']},
                )
                sec_admin = Client()
                sec_admin.force_login(self.other_admin)
                self.assertFalse(sec_admin.get(original['detail_url']).json()['permissions']['can_toggle_auto_save'])
                self.assertEqual(self.post(original['auto_save_url'], {'auto_save': True}, sec_admin).status_code, 403)

                # Dirty manual draft promotes cleanly when enabling auto_save=True.
                draft = self.draft(original)
                point = (
                    {'x': cx * unit / width, 'y': cy * unit / height, 'page': 1, 'label': 'Desde borrador'}
                    if kind == 'pdf' else {'svg_x': left + cx * unit, 'svg_y': top + cy * unit, 'name': 'Desde borrador'}
                )
                self.assertEqual(self.post(draft['markers_url'], point).status_code, 201)
                enabled = self.post(draft['auto_save_url'], {'auto_save': True})
                self.assertEqual(enabled.status_code, 200, enabled.content[:400])
                live_plan = enabled.json()['plan']
                self.assertTrue(live_plan['auto_save'])
                self.assertFalse(live_plan['is_draft'])
                self.assertEqual(len(live_plan[related]), len(original[related]) + 1)
                self.assertTrue(SavedProject.objects.filter(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': original['id']}).exists())
                # Draft was deleted cleanly for caller; edit_plan_draft returns published plan when auto_save=True.
                self.assertFalse(model.objects.filter(pk=draft['id']).exists())
                no_draft = self.post(live_plan['draft_url']).json()['plan']
                self.assertFalse(no_draft['is_draft'])
                self.assertEqual(no_draft['id'], original['id'])

                # Sector-restricted worker can add inside their sector directly on live auto_save=True plan.
                self.post(original['permissions_url'], {'grants': [{'user_id': self.worker.pk, 'level': 'sector', 'sector_id': sector['id']}]})
                changes_url = reverse('live_plan_changes', args=[kind, original['id']])
                v1 = self.other.get(changes_url).json()
                self.assertEqual(v1['plan']['permissions']['allowed_sector_id'], sector['id'])
                self.assertEqual(self.other.get(changes_url, {'since': v1['revision']}).status_code, 204)
                add_in_sector = self.post(live_plan['markers_url'], {**point, 'sector_id': sector['id']}, self.other)
                self.assertEqual(add_in_sector.status_code, 201, add_in_sector.content[:400])

                # Live poll sees unarchived button immediately; permission change invalidates ETag for 200 refresh.
                v2 = self.client.get(changes_url, {'since': v1['revision']}).json()
                self.assertGreater(len(v2['plan'][related]), len(live_plan[related]))
                self.post(original['permissions_url'], {'grants': [{'user_id': self.worker.pk, 'level': 'full'}]})
                v3 = self.other.get(changes_url, {'since': v1['revision']})
                self.assertEqual(v3.status_code, 200)
                self.assertIsNone(v3.json()['plan']['permissions']['allowed_sector_id'])

                # Disabling auto_save flushes pending backup synchronously, creates manual draft, and rejects X-Live-Plan.
                PlanEditGrant.objects.filter(cloud_key=original['cloud_key'], user=self.other_admin).delete()
                disabled = self.post(live_plan['auto_save_url'], {'auto_save': False}, sec_admin)
                self.assertEqual(disabled.status_code, 200, disabled.content[:400])
                payload = disabled.json()
                self.assertFalse(payload['auto_save'])
                self.assertTrue(payload['plan']['is_draft'])
                self.assertFalse(payload['published_plan']['auto_save'])
                state = LivePlanState.objects.get(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': original['id']})
                self.assertEqual(state.archived_revision, state.revision)
                self.assertEqual(
                    self.other.post(live_plan['markers_url'], point, content_type='application/json',
                                    headers={'X-Live-Plan': f'{kind}/{original["cloud_key"]}', 'X-Live-Token': str(uuid4())}).status_code,
                    409,
                )
                ver = self.client.get(live_plan['version_url']).json()
                self.assertFalse(ver['auto_save'])

    def test_add_button_and_excel_changes_are_private_until_explicit_save_in_both_formats(self):
        for kind, model, related in [('pdf', PdfPlan, 'markers'), ('dxf', Plan, 'motors')]:
            with self.subTest(kind=kind):
                original = self.original(kind)
                snapshot = SavedProject.objects.get(**{'pdf_plan_id' if kind == 'pdf' else 'cad_plan_id': original['id']})
                previous_archive, previous_time = snapshot.content, snapshot.saved_at
                before = self.other.get(original['detail_url']).json()
                draft = self.draft(original)
                self.assertNotEqual(original['id'], draft['id'])
                self.assertEqual(self.other.get(draft['detail_url']).status_code, 403)
                value = {'page': 1, 'x': .25, 'y': .35} if kind == 'pdf' else {'svg_x': 30, 'svg_y': 30, 'name': 'New motor'}
                response = self.post(draft['markers_url'], value)
                self.assertEqual(response.status_code, 201, response.content[:500])
                workbook = self.client.get(draft['detail_url']).json()['workbook']
                workbook = self.client.get(workbook['metadata_url']).json()
                sheet = workbook['sheets'][0]['name']
                response = self.post(workbook['save_url'], {'revision': workbook['revision'], 'edits': [
                    {'sheet': sheet, 'row': 1, 'col': 1, 'value': 'Private change'}]})
                self.assertEqual(response.status_code, 200, response.content[:400])
                self.assertEqual(self.other.get(original['detail_url']).json()[related], before[related])
                snapshot.refresh_from_db()
                self.assertEqual((snapshot.content, snapshot.saved_at), (previous_archive, previous_time))
                self.assertTrue(self.client.get(draft['detail_url']).json()['has_pending_changes'])
                response = self.post(draft['save_project_url'])
                self.assertEqual(response.status_code, 200, response.content[:500])
                published = self.other.get(original['detail_url']).json()
                self.assertEqual(len(published[related]), len(before[related]) + 1)
                current = model.objects.get(pk=original['id'])
                book = load_workbook(BytesIO(current.workbook.content))
                self.assertEqual(book[sheet]['A1'].value, 'Private change')
                book.close()
                self.assertFalse(response.json()['plan']['has_pending_changes'])
                # Continuing in the same draft must not modify the just-published workbook.
                private = model.objects.get(pk=draft['id'])
                self.assertNotEqual(private.workbook_id, current.workbook_id)

    def test_a_new_private_button_never_creates_a_saved_project(self):
        original = self.original('pdf', saved=False)
        draft = self.draft(original)
        self.assertEqual(self.post(draft['markers_url'], {'page': 1, 'x': .2, 'y': .4}).status_code, 201)
        self.assertFalse(SavedProject.objects.filter(pdf_plan_id=original['id']).exists())
        self.assertEqual(self.client.get(reverse('saved_projects')).json()['plans'], [])
        self.assertEqual(self.client.get(reverse('list_pdf_plans')).json()['plans'][0]['id'], original['id'])

    def test_worker_reopening_never_resumes_buttons_without_explicit_save(self):
        for kind, related in [('pdf', 'markers'), ('dxf', 'motors')]:
            with self.subTest(kind=kind):
                original = self.original(kind)
                self.assertFalse(self.other.get(original['detail_url']).json()['permissions']['can_save_plan'])
                self.grant(original, [self.worker.pk])
                first = self.draft(original, self.other)
                baseline = len(first[related])
                value = {'page': 1, 'x': .25, 'y': .35, 'label': 'Never saved'} if kind == 'pdf' else {'svg_x': 30, 'svg_y': 30, 'name': 'Never saved'}
                self.assertEqual(self.post(first['markers_url'], value, self.other).status_code, 201)
                # A new opening, even with the old private URL, must not resume it.
                second = self.draft(original, self.other)
                stale_url = reverse('edit_plan_draft', args=[kind, first['id']])
                third = self.post(stale_url, client=self.other).json()['plan']
                self.assertEqual(len(second[related]), baseline)
                self.assertEqual(len(third[related]), baseline)
                self.assertNotEqual(first['id'], second['id'])
                # A second tab must not delete the first tab's still-open session.
                self.assertEqual(len(self.other.get(first['detail_url']).json()[related]), baseline + 1)
                value['label' if kind == 'pdf' else 'name'] = 'Explicitly saved'
                self.assertEqual(self.post(second['markers_url'], value, self.other).status_code, 201)
                result = self.post(second['save_project_url'], client=self.other)
                self.assertEqual(result.status_code, 200, result.content[:500])
                published = result.json()['published_plan']
                self.assertFalse(published['is_draft'])
                self.assertEqual(published['id'], original['id'])
                latest = self.draft(original, self.other)
                names = [row.get('label', row.get('name')) for row in latest[related]]
                self.assertIn('Explicitly saved', names)
                self.assertNotIn('Never saved', names)
                self.assertEqual(self.post(first['save_project_url'], client=self.other).status_code, 409)
                self.grant(original, [])
                self.assertFalse(self.other.get(original['detail_url']).json()['permissions']['can_save_plan'])
                self.assertEqual(self.post(latest['save_project_url'], client=self.other).status_code, 403)

    def test_private_plan_and_workbook_responses_are_marked_as_transient(self):
        original = self.original('pdf')
        self.assertNotIn('X-Reloncavi-Transient', self.client.get(original['detail_url']))
        draft = self.draft(original)
        for url in (draft['detail_url'], draft['source_url'], draft['workbook']['metadata_url']):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response['X-Reloncavi-Transient'], '1')
            response.close()
        self.assertTrue(self.client.get(draft['workbook']['metadata_url']).json()['is_draft'])

    def test_draft_exports_do_not_publish_and_recover_a_missing_original(self):
        original = self.original('pdf')
        snapshot = SavedProject.objects.get(pdf_plan_id=original['id'])
        stamp = snapshot.saved_at
        PdfPlan.objects.get(pk=original['id']).source.delete(save=False)
        draft = self.draft(original)
        self.assertEqual(self.post(draft['markers_url'], {'page': 1, 'x': .2, 'y': .4}).status_code, 201)
        response = self.client.get(draft['export_project_url'])
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b''.join(response.streaming_content).startswith(b'PK'))
        response.close()
        snapshot.refresh_from_db()
        self.assertEqual(snapshot.saved_at, stamp)
        self.assertEqual(PdfPlan.objects.get(pk=original['id']).markers.count(), 0)
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)

    def test_new_offline_project_publishes_one_copy_with_its_changes_after_retry(self):
        url = reverse('sync_new_project')
        token = str(uuid4())
        sector_id = str(uuid4())
        draft = {
            'name': 'Plano desde dispositivo',
            'markers': [{'label': 'Equipo en terreno', 'page': 2, 'x': .5, 'y': .5, 'sector_id': sector_id}],
            'sectors': [{'id': sector_id, 'name': 'Zona', 'shape': 'rectangle', 'color': '#2563eb',
                         'page': 2, 'x': 500, 'y': 285, 'width': 100, 'height': 100, 'rotation': 0}],
        }
        invalid = self.client.post(url, {'format': 'pdf', 'sync_token': token})
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(ProjectSyncReceipt.objects.filter(token=token).exists())
        payload = {
            'format': 'pdf', 'sync_token': token, 'file': pdf_upload(), 'draft': json.dumps(draft),
            'listing': excel_upload('listado.xlsx'), 'marker_0': excel_upload('ficha.xlsx'),
        }
        result = self.client.post(url, payload)
        self.assertEqual(result.status_code, 200, result.content[:400])
        retry = self.client.post(url, {'sync_token': token})
        self.assertEqual(retry.json(), result.json())
        self.assertEqual(PdfPlan.objects.count(), 1)
        saved = SavedProject.objects.get(pdf_plan_id=result.json()['plan_id'])
        plan = saved.pdf_plan
        self.assertEqual(plan.name, draft['name'])
        self.assertEqual(plan.sectors, draft['sectors'])
        self.assertEqual(plan.markers.get().label, draft['markers'][0]['label'])
        self.assertTrue(plan.markers.get().sheet_name)
        self.assertTrue(plan.workbook.plan_sheets.filter(is_listing=True).exists())

    def test_retrying_queued_first_save_preserves_the_published_version(self):
        original = self.original('pdf', saved=False)
        draft = self.draft(original)
        token = str(uuid4())
        result = self.client.post(draft['save_project_url'], headers={'X-Project-Sync-Token': token})
        self.assertEqual(result.status_code, 200, result.content[:400])
        retry = self.client.post(draft['save_project_url'], headers={'X-Project-Sync-Token': token})
        self.assertEqual(retry.json(), {'kind': 'pdf', 'plan_id': original['id']})
        saved = SavedProject.objects.get(pdf_plan_id=original['id'])
        self.assertEqual(saved.saved_at.isoformat(), result.json()['saved_at'])

    def test_only_owner_and_primary_admin_can_delegate_and_revoke_access(self):
        for kind in ('pdf', 'dxf'):
            original = self.original(kind)
            self.assertFalse(self.other.get(original['detail_url']).json()['permissions']['can_assign'])
            self.assertEqual(self.grant(original, [self.worker.pk]).status_code, 200)
            self.assertTrue(self.other.get(original['detail_url']).json()['permissions']['can_assign'])
            draft = self.draft(original, self.other)
            self.assertFalse(draft['permissions']['can_manage_plan_permissions'])
            self.assertFalse(draft['permissions']['can_delete_plan'])
            self.assertEqual(self.post(original['permissions_url'], {'user_ids': []}, self.other).status_code, 403)
            admin = Client()
            admin.force_login(self.other_admin)
            self.assertFalse(admin.get(original['detail_url']).json()['permissions']['can_manage_plan_permissions'])
            self.assertEqual(self.post(original['permissions_url'], {'user_ids': []}, admin).status_code, 403)
            admin.force_login(self.admin)
            self.assertTrue(admin.get(original['detail_url']).json()['permissions']['can_manage_plan_permissions'])
            self.assertEqual(self.post(original['permissions_url'], {'grants': [{'user_id': self.worker.pk, 'level': 'full'}]}, admin).status_code, 200)
            for ids in ([self.viewer.pk], [True], [999999]):
                self.assertEqual(self.grant(original, ids).status_code, 400)
            self.assertEqual(self.grant(original, []).status_code, 200)
            self.assertEqual(self.other.get(draft['detail_url']).status_code, 403)
            self.assertEqual(self.post(draft['save_project_url'], client=self.other).status_code, 403)

    def test_add_only_and_full_permissions_in_both_formats(self):
        for kind in ('pdf', 'dxf'):
            with self.subTest(kind=kind):
                pdf = kind == 'pdf'
                related, key = ('markers', 'marker') if pdf else ('motors', 'motor')
                position = {'page': 1, 'x': .3, 'y': .3} if pdf else {'svg_x': 30, 'svg_y': 30}
                moved = {'x': .5} if pdf else {'svg_x': 40, 'svg_y': 40}
                original = self.original(kind)
                first = self.post(original['markers_url'], position).json()[key]
                sector = {'id': str(uuid4()), 'name': 'Sector original', 'page': 1, 'shape': 'rectangle',
                          'color': '#22c55e', 'x': 100, 'y': 100, 'width': 50, 'height': 50, 'rotation': 0}
                self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
                self.assertEqual(self.post(original['save_project_url']).status_code, 200)
                permission_url = original['permissions_url']
                grants = [{'user_id': self.worker.pk, 'level': 'add'}]
                self.assertEqual(self.post(permission_url, {'grants': grants}).status_code, 200)
                draft = self.draft(original, self.other)
                self.assertTrue(draft['permissions']['can_assign'])
                self.assertFalse(draft['permissions']['can_edit_sectors'])
                self.assertFalse(draft['permissions']['can_change_plan'])
                self.assertFalse(draft['permissions']['can_change_excel'])
                button = draft[related][-1]
                self.assertFalse(button['can_edit'])
                move_url = 'update_url' if pdf else 'move_url'
                self.assertEqual(self.post(button[move_url], moved, self.other).status_code, 403)
                self.assertEqual(self.post(button['details_url'], {'name': 'Ajeno'}, self.other).status_code, 403)
                self.assertEqual(self.post(button['delete_url'], client=self.other).status_code, 403)
                self.assertEqual(self.post(draft['workbook_url'], {'action': 'template'}, self.other).status_code, 403)
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'save', 'sector': dict(sector, name='Ajeno'),
                                                                 'previous': sector}, self.other).status_code, 403)
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'delete', 'id': sector['id'],
                                                                 'previous': sector}, self.other).status_code, 403)
                added_sector = dict(sector, id=str(uuid4()), name='Sector agregado')
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'save', 'sector': added_sector}, self.other).status_code, 200)
                self.assertEqual(self.post(draft['markers_url'], position, self.other).status_code, 201)
                self.assertEqual(self.post(draft['save_project_url'], client=self.other).status_code, 200)
                published = self.client.get(original['detail_url']).json()
                self.assertEqual(published['sectors'], [sector, added_sector])
                self.assertEqual(len(published[related]), len(draft[related]) + 1)
                owner_button = next(row for row in published[related] if row['id'] == first['id'])
                self.assertEqual([owner_button[key] for key in position], list(position.values()))

                grants[0]['level'] = 'full'
                self.assertEqual(self.post(permission_url, {'grants': grants}).status_code, 200)
                full = self.draft(original, self.other)
                self.assertTrue(full['permissions']['can_edit_sectors'])
                self.assertTrue(full['permissions']['can_change_plan'])
                self.assertFalse(full['permissions']['can_delete_plan'])
                self.assertTrue(all(row['can_edit'] for row in full[related]))
                owner_index = next(i for i, row in enumerate(published[related]) if row['id'] == first['id'])
                owner_copy = full[related][owner_index]
                self.assertEqual(self.post(owner_copy[move_url], moved, self.other).status_code, 200)
                self.assertEqual(self.post(owner_copy['details_url'], {'name': 'Editado'}, self.other).status_code, 200)
                self.assertEqual(self.post(full['sectors_url'], {'action': 'save', 'sector': dict(sector, name='Editado'),
                                                                'previous': sector}, self.other).status_code, 200)
                metadata = self.other.get(full['workbook']['metadata_url']).json()
                self.assertTrue(metadata['can_edit'])
                sheet = metadata['sheets'][0]['name']
                self.assertEqual(self.post(metadata['save_url'], {'revision': metadata['revision'],
                                                                  'edits': [{'sheet': sheet, 'row': 1, 'col': 1,
                                                                             'value': 'Editado'}]}, self.other).status_code, 200)
                listing = self.post(full['assign_listing_url'], {'action': 'add'}, self.other)
                self.assertEqual(listing.status_code, 200)
                self.assertEqual(self.post(full['assign_listing_url'], {'action': 'delete',
                                                                       'listing_id': listing.json()['listings'][-1]['id']},
                                            self.other).status_code, 200)
                self.assertEqual(self.post(permission_url, {'grants': []}, self.other).status_code, 403)
                self.assertEqual(self.post(full['save_project_url'], client=self.other).status_code, 200)
                published = self.client.get(original['detail_url']).json()
                self.assertIn('Editado', [row['name'] for row in published['sectors']])
                self.assertEqual(next(row for row in published[related] if row['id'] == first['id'])['label' if pdf else 'name'],
                                 'Editado')

    def test_reducing_a_grant_prevents_publishing_an_older_full_edit(self):
        original = self.original('pdf')
        marker = self.post(original['markers_url'], {'page': 1, 'x': .25, 'y': .5}).json()['marker']
        self.assertEqual(self.post(original['save_project_url']).status_code, 200)
        grant = {'user_id': self.worker.pk, 'level': 'full'}
        self.assertEqual(self.post(original['permissions_url'], {'grants': [grant]}).status_code, 200)
        draft = self.draft(original, self.other)
        self.assertEqual(self.post(draft['markers'][0]['update_url'], {'x': .75}, self.other).status_code, 200)
        grant['level'] = 'add'
        self.assertEqual(self.post(original['permissions_url'], {'grants': [grant]}).status_code, 200)
        self.assertEqual(self.post(draft['save_project_url'], client=self.other).status_code, 409)
        self.assertEqual(PdfPlan.objects.get(pk=original['id']).markers.get(pk=marker['id']).x, .25)

    def test_concurrent_private_drafts_cannot_overwrite_a_newer_saved_version(self):
        original = self.original('pdf')
        self.grant(original, [self.worker.pk])
        first, second = self.draft(original), self.draft(original, self.other)
        self.assertEqual(self.post(first['markers_url'], {'page': 1, 'x': .2, 'y': .4}).status_code, 201)
        self.assertEqual(self.post(first['save_project_url']).status_code, 200)
        response = self.post(second['save_project_url'], client=self.other)
        self.assertEqual(response.status_code, 409, response.content[:400])
        self.assertEqual(PdfPlan.objects.get(pk=original['id']).markers.count(), 1)

    def test_sector_permission_requires_sectors_and_restricts_worker_to_granted_sector(self):
        from .maintenance_alerts import button_name
        from .models import Motor, PdfMarker

        for kind in ('pdf', 'dxf'):
            with self.subTest(kind=kind):
                pdf = kind == 'pdf'
                related, key = ('markers', 'marker') if pdf else ('motors', 'motor')
                original = self.original(kind)
                permission_url = original['permissions_url']

                # Cannot grant 'sector' permission before any sector exists on the plan.
                listing = self.client.get(permission_url).json()
                self.assertEqual(listing['sectors'], [])
                rejected = self.post(permission_url, {
                    'grants': [{'user_id': self.worker.pk, 'level': 'sector', 'sector_id': str(uuid4())}],
                })
                self.assertEqual(rejected.status_code, 400)

                if pdf:
                    detail = self.client.get(original['detail_url']).json()
                    width, height = detail['pages'][0]['width'], detail['pages'][0]['height']
                else:
                    from xml.etree import ElementTree
                    left, top, width, height = map(float, ElementTree.fromstring(
                        Plan.objects.get(pk=original['id']).svg).get('viewBox').split())
                unit = max(width, height) / 1000
                cx, cy = width / unit / 2, height / unit / 2
                sector_a = {'id': str(uuid4()), 'name': 'Sector A', 'page': 1, 'shape': 'rectangle',
                            'color': '#22c55e', 'x': cx - 80, 'y': cy, 'width': 80, 'height': 80, 'rotation': 0}
                sector_b = {'id': str(uuid4()), 'name': 'Sector B', 'page': 1, 'shape': 'rectangle',
                            'color': '#3b82f6', 'x': cx + 80, 'y': cy, 'width': 80, 'height': 80, 'rotation': 0}
                for sector in (sector_a, sector_b):
                    self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
                self.assertEqual(self.post(original['save_project_url']).status_code, 200)

                # Assign worker strictly to Sector A.
                assigned = self.post(permission_url, {
                    'grants': [{'user_id': self.worker.pk, 'level': 'sector', 'sector_id': sector_a['id']}],
                })
                self.assertEqual(assigned.status_code, 200, assigned.content[:400])
                worker_row = next(row for row in assigned.json()['users'] if row['username'] == self.worker.username)
                self.assertEqual((worker_row['level'], worker_row['sector_id']), ('sector', sector_a['id']))

                draft = self.draft(original, self.other)
                self.assertTrue(draft['permissions']['can_assign'])
                self.assertTrue(draft['permissions']['can_save_plan'])
                self.assertFalse(draft['permissions']['can_edit_sectors'])
                self.assertFalse(draft['permissions']['can_create_sectors'])
                self.assertFalse(draft['permissions']['can_change_plan'])
                self.assertEqual(draft['permissions']['allowed_sector_id'], sector_a['id'])

                # Worker cannot create, edit, or delete sectors.
                extra_sector = dict(sector_a, id=str(uuid4()), name='Sector no permitido')
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'save', 'sector': extra_sector}, self.other).status_code, 403)
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'save', 'sector': dict(sector_a, name='Alterado'),
                                                                 'previous': sector_a}, self.other).status_code, 403)
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'delete', 'id': sector_a['id'],
                                                                 'previous': sector_a}, self.other).status_code, 403)

                def coords(px, py):
                    if pdf:
                        return {'page': 1, 'x': px * unit / width, 'y': py * unit / height}
                    return {'svg_x': left + px * unit, 'svg_y': top + py * unit}

                in_a = coords(sector_a['x'], sector_a['y'])
                in_b = coords(sector_b['x'], sector_b['y'])

                # Cannot place button without sector or in Sector B.
                self.assertEqual(self.post(draft['markers_url'], in_a, self.other).status_code, 403)
                self.assertEqual(self.post(draft['markers_url'], {**in_b, 'sector_id': sector_b['id']}, self.other).status_code, 403)
                # Cannot place button outside geometry of Sector A even when claiming sector_a['id'].
                self.assertEqual(self.post(draft['markers_url'], {**in_b, 'sector_id': sector_a['id']}, self.other).status_code, 400)

                # Adding an unnamed button inside Sector A succeeds and defaults name to '' (no forced number).
                created = self.post(draft['markers_url'], {**in_a, 'sector_id': sector_a['id']}, self.other)
                self.assertEqual(created.status_code, 201, created.content[:400])
                created_btn = created.json()[key]
                self.assertEqual(created_btn['label' if pdf else 'name'], '')
                self.assertEqual(created_btn['sector_id'], sector_a['id'])
                model = PdfMarker if pdf else Motor
                stored_btn = model.objects.get(pk=created_btn['id'])
                self.assertTrue(button_name(stored_btn).startswith('Botón '))

                # Publishing saves only the new button into the original plan without altering sectors.
                self.assertEqual(self.post(draft['save_project_url'], client=self.other).status_code, 200)
                published = self.client.get(original['detail_url']).json()
                self.assertEqual(published['sectors'], [sector_a, sector_b])
                self.assertEqual(published[related][-1]['sector_id'], sector_a['id'])

                # Switching worker to Sector B invalidates a previously opened draft for Sector A.
                old_draft = self.draft(original, self.other)
                self.assertEqual(self.post(old_draft['markers_url'], {**in_a, 'sector_id': sector_a['id']}, self.other).status_code, 201)
                self.assertEqual(self.post(permission_url, {
                    'grants': [{'user_id': self.worker.pk, 'level': 'sector', 'sector_id': sector_b['id']}],
                }).status_code, 200)
                self.assertEqual(self.post(old_draft['save_project_url'], client=self.other).status_code, 409)

                # Deleting the granted sector clears the sector grant immediately.
                self.assertEqual(self.post(original['sectors_url'], {'action': 'delete', 'id': sector_b['id'], 'previous': sector_b}).status_code, 200)
                self.assertFalse(self.other.get(original['detail_url']).json()['permissions']['can_assign'])
        fresh = self.post(original['draft_url'], {'discard': True}, self.other)
        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(len(fresh.json()['plan']['markers']), 1)

    def test_original_button_ids_survive_saving_a_private_copy(self):
        original = self.original('pdf')
        marker = self.post(original['markers_url'], {'page': 1, 'x': .2, 'y': .4}).json()['marker']
        self.post(original['save_project_url'])
        draft = self.draft(original)
        private = draft['markers'][0]
        self.assertEqual(self.post(private['update_url'], {'x': .8}).status_code, 200)
        self.assertEqual(self.post(draft['save_project_url']).status_code, 200)
        published = self.other.get(original['detail_url']).json()['markers'][0]
        self.assertEqual((published['id'], published['x']), (marker['id'], .8))

    def test_offline_sync_new_restores_button_details_maintenance_and_retries_after_storage_error(self):
        category = ButtonCategory.objects.create(name='Bomba offline', maintenance_required=True)
        url = reverse('sync_new_project')
        token = str(uuid4())
        today = timezone.localdate().isoformat()
        draft = {
            'name': 'Plano recuperado',
            'display_settings': {'opacity': 1, 'legend': False, 'hover': True},
            'markers': [{
                'page': 1, 'x': .35, 'y': .45, 'label': 'Bomba 1',
                'category_id': str(category.pk),
                'button_color': '#248852', 'button_scale': 1.25,
                'show_description': True,
                'descriptions': [{'key': 'Marca', 'value': 'Siemens'}],
                'has_area': True, 'area_shape': 'rectangle', 'area_radius_x': .12, 'area_radius_y': .08,
                'maintenance': {'last_date': today, 'interval': 30, 'unit': 'days'},
            }],
            'sectors': [],
        }
        for exc in (OSError('Almacenamiento temporalmente no disponible'), CloudUnavailable('Drive no disponible')):
            with patch('mobileApp.project_views.persist_project', side_effect=exc):
                failed = self.client.post(url, {
                    'format': 'pdf', 'sync_token': token, 'file': pdf_upload(), 'draft': json.dumps(draft),
                })
            self.assertEqual(failed.status_code, 503)
            self.assertFalse(ProjectSyncReceipt.objects.filter(token=token).exists())

        result = self.client.post(url, {
            'format': 'pdf', 'sync_token': token, 'file': pdf_upload(), 'draft': json.dumps(draft),
        })
        self.assertEqual(result.status_code, 200, result.content[:400])
        plan = PdfPlan.objects.get(pk=result.json()['plan_id'])
        marker = plan.markers.get()
        self.assertEqual((marker.label, marker.category_id, marker.button_color, marker.button_scale),
                         ('Bomba 1', category.pk, '#248852', 1.25))
        self.assertEqual(marker.descriptions[0]['key'], 'Marca')
        self.assertEqual((marker.has_area, marker.area_shape, marker.area_radius_x, marker.area_radius_y),
                         (True, 'rectangle', .12, .08))
        self.assertIsNotNone(marker.maintenance_key)
        self.assertTrue(SavedProject.objects.filter(pdf_plan=plan).exists())

    def test_queued_save_returns_503_on_transient_storage_failure_and_allows_subsequent_retry(self):
        original = self.original('pdf', saved=True)
        draft = self.draft(original)
        self.assertEqual(self.post(draft['markers_url'], {'page': 1, 'x': .25, 'y': .35}).status_code, 201)
        token = str(uuid4())
        with patch('mobileApp.project_views.persist_project', side_effect=OSError('Fallo temporal')):
            failed = self.client.post(draft['save_project_url'], headers={'X-Project-Sync-Token': token})
        self.assertEqual(failed.status_code, 503)
        self.assertFalse(ProjectSyncReceipt.objects.filter(token=token).exists())
        recovered = self.client.post(draft['save_project_url'], headers={'X-Project-Sync-Token': token})
        self.assertEqual(recovered.status_code, 200, recovered.content[:400])
        self.assertEqual(PdfPlan.objects.get(pk=original['id']).markers.count(), 1)

    def test_sector_grant_limits_secondary_admin_and_publishes_only_new_buttons(self):
        from xml.etree import ElementTree

        admin = Client()
        admin.force_login(self.other_admin)
        primary = Client()
        primary.force_login(self.admin)
        for kind, model, related, key in (('pdf', PdfPlan, 'markers', 'marker'), ('dxf', Plan, 'motors', 'motor')):
            with self.subTest(kind=kind):
                original = self.original(kind)
                plan = model.objects.get(pk=original['id'])
                if kind == 'pdf':
                    left, top, width, height = 0, 0, plan.pages[0]['width'], plan.pages[0]['height']
                else:
                    left, top, width, height = map(float, ElementTree.fromstring(plan.svg).attrib['viewBox'].split())
                unit = max(width, height) / 1000
                sector = {'id': str(uuid4()), 'name': 'Sector autorizado', 'page': 1, 'shape': 'rectangle',
                          'color': '#22c55e', 'x': width / unit * .25, 'y': height / unit * .5,
                          'width': 60, 'height': 60, 'rotation': 0}
                other_sector = dict(sector, id=str(uuid4()), name='Otro sector', x=width / unit * .75)
                for item in (sector, other_sector):
                    self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': item}).status_code, 200)
                inside = {'page': 1, 'x': .25, 'y': .5} if kind == 'pdf' else {'svg_x': left + width * .25, 'svg_y': top + height * .5}
                outside = dict(inside, **({'x': .75} if kind == 'pdf' else {'svg_x': left + width * .75}))
                existing = self.post(original['markers_url'], {**inside, 'sector_id': sector['id']}).json()[key]
                self.assertEqual(self.post(original['save_project_url']).status_code, 200)
                old_draft = self.draft(original, admin)
                self.assertTrue(old_draft['permissions']['can_change_plan'])
                grant = {'user_id': self.other_admin.pk, 'level': 'sector', 'sector_id': sector['id']}
                response = self.post(original['permissions_url'], {'grants': [grant]}, primary if kind == 'dxf' else self.client)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.post(old_draft['save_project_url'], client=admin).status_code, 409)
                draft = self.draft(original, admin)
                self.assertEqual(draft['permissions']['allowed_sector_id'], sector['id'])
                self.assertFalse(draft['permissions']['can_change_plan'])
                self.assertFalse(draft['permissions']['can_delete_plan'])

                def create(position, **extra):
                    return self.post(draft['markers_url'], {**position, **extra}, admin)

                for invalid in ({}, {'sector_id': ''}, {'sector_id': None}, {'sector_id': other_sector['id']}):
                    self.assertEqual(create(inside, **invalid).status_code, 403)
                self.assertEqual(create(outside, sector_id=sector['id']).status_code, 400)
                self.assertEqual(self.post(original['markers_url'], {**inside, 'sector_id': sector['id']}, admin).status_code, 403)
                self.assertEqual(self.post(original['save_project_url'], client=admin).status_code, 403)
                self.assertEqual(self.post(original['delete_url'], client=admin).status_code, 403)

                added = create(inside, sector_id=sector['id'])
                self.assertEqual(added.status_code, 201, added.content)
                new_button = added.json()[key]
                private_existing = next(button for button in draft[related] if button['sector_id'] == sector['id'])
                for button in (private_existing, new_button):
                    self.assertFalse(button['can_edit'])
                    self.assertEqual(self.post(button['details_url'], {'name': 'No permitido'}, admin).status_code, 403)
                    move_url = reverse('update_marker' if kind == 'pdf' else 'move_cad_marker', args=[button['id']])
                    for target in (sector['id'], other_sector['id'], None):
                        self.assertEqual(self.post(move_url, {**outside, 'sector_id': target}, admin).status_code, 403)

                private_buttons = getattr(model.objects.get(pk=draft['id']), related)
                position_field = 'x' if kind == 'pdf' else 'svg_x'
                private_buttons.filter(pk=new_button['id']).update(**{position_field: outside[position_field]})
                self.assertEqual(self.post(draft['save_project_url'], client=admin).status_code, 400)
                private_buttons.filter(pk=new_button['id']).update(**{position_field: inside[position_field]})
                name_field = 'label' if kind == 'pdf' else 'name'
                private_buttons.filter(pk=private_existing['id']).update(**{name_field: 'Cambio de un borrador anterior'})
                saved = self.post(draft['save_project_url'], client=admin)
                self.assertEqual(saved.status_code, 200, saved.content)
                plan.refresh_from_db()
                published = getattr(plan, related)
                self.assertEqual(getattr(published.get(pk=existing['id']), name_field), existing[name_field])
                new_published = published.filter(sector_id=sector['id']).exclude(pk=existing['id']).get()
                self.assertTrue(plan.workbook.plan_sheets.filter(name=new_published.sheet_name).exists())
                for current in (saved.json()['plan'], saved.json()['published_plan']):
                    workbook = admin.get(current['workbook']['metadata_url']).json()
                    self.assertFalse(workbook['can_edit'])
                    self.assertEqual(self.post(workbook['save_url'], client=admin).status_code, 403)
                if kind == 'pdf':
                    cloud = {'id': 'test-pdf', 'projectKey': plan.cloud_key, 'name': plan.name}
                    with patch('mobileApp.cloud_projects.list_cloud_projects', return_value=[cloud]), patch('mobileApp.cloud_projects.drive_command') as drive:
                        self.assertEqual(self.post(reverse('delete_cloud_project', args=['test-pdf']), client=admin).status_code, 403)
                        drive.assert_not_called()
                self.assertEqual(self.post(original['sectors_url'], {'action': 'delete', 'id': sector['id'], 'previous': sector}).status_code, 200)
                self.assertFalse(admin.get(original['detail_url']).json()['permissions']['can_assign'])

    def test_sector_permission_requires_sectors_and_restricts_worker_to_granted_sector(self):
        from .maintenance_alerts import button_name
        from .models import Motor, PdfMarker

        for kind in ('pdf', 'dxf'):
            with self.subTest(kind=kind):
                pdf = kind == 'pdf'
                related, key = ('markers', 'marker') if pdf else ('motors', 'motor')
                original = self.original(kind)
                permission_url = original['permissions_url']

                # Cannot grant 'sector' permission before any sector exists on the plan.
                listing = self.client.get(permission_url).json()
                self.assertEqual(listing['sectors'], [])
                rejected = self.post(permission_url, {
                    'grants': [{'user_id': self.worker.pk, 'level': 'sector', 'sector_id': str(uuid4())}],
                })
                self.assertEqual(rejected.status_code, 400)

                if pdf:
                    detail = self.client.get(original['detail_url']).json()
                    width, height = detail['pages'][0]['width'], detail['pages'][0]['height']
                else:
                    from xml.etree import ElementTree
                    left, top, width, height = map(float, ElementTree.fromstring(
                        Plan.objects.get(pk=original['id']).svg).get('viewBox').split())
                unit = max(width, height) / 1000
                cx, cy = width / unit / 2, height / unit / 2
                sector_a = {'id': str(uuid4()), 'name': 'Sector A', 'page': 1, 'shape': 'rectangle',
                            'color': '#22c55e', 'x': cx - 80, 'y': cy, 'width': 80, 'height': 80, 'rotation': 0}
                sector_b = {'id': str(uuid4()), 'name': 'Sector B', 'page': 1, 'shape': 'rectangle',
                            'color': '#3b82f6', 'x': cx + 80, 'y': cy, 'width': 80, 'height': 80, 'rotation': 0}
                for sector in (sector_a, sector_b):
                    self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
                self.assertEqual(self.post(original['save_project_url']).status_code, 200)

                # Assign worker strictly to Sector A.
                assigned = self.post(permission_url, {
                    'grants': [{'user_id': self.worker.pk, 'level': 'sector', 'sector_id': sector_a['id']}],
                })
                self.assertEqual(assigned.status_code, 200, assigned.content[:400])
                worker_row = next(row for row in assigned.json()['users'] if row['username'] == self.worker.username)
                self.assertEqual((worker_row['level'], worker_row['sector_id']), ('sector', sector_a['id']))

                draft = self.draft(original, self.other)
                self.assertTrue(draft['permissions']['can_assign'])
                self.assertTrue(draft['permissions']['can_save_plan'])
                self.assertFalse(draft['permissions']['can_edit_sectors'])
                self.assertFalse(draft['permissions']['can_create_sectors'])
                self.assertFalse(draft['permissions']['can_change_plan'])
                self.assertEqual(draft['permissions']['allowed_sector_id'], sector_a['id'])

                # Worker cannot create, edit, or delete sectors.
                extra_sector = dict(sector_a, id=str(uuid4()), name='Sector no permitido')
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'save', 'sector': extra_sector}, self.other).status_code, 403)
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'save', 'sector': dict(sector_a, name='Alterado'),
                                                                 'previous': sector_a}, self.other).status_code, 403)
                self.assertEqual(self.post(draft['sectors_url'], {'action': 'delete', 'id': sector_a['id'],
                                                                 'previous': sector_a}, self.other).status_code, 403)

                def coords(px, py):
                    if pdf:
                        return {'page': 1, 'x': px * unit / width, 'y': py * unit / height}
                    return {'svg_x': left + px * unit, 'svg_y': top + py * unit}

                in_a = coords(sector_a['x'], sector_a['y'])
                in_b = coords(sector_b['x'], sector_b['y'])

                # Cannot place button without sector or in Sector B.
                self.assertEqual(self.post(draft['markers_url'], in_a, self.other).status_code, 403)
                self.assertEqual(self.post(draft['markers_url'], {**in_b, 'sector_id': sector_b['id']}, self.other).status_code, 403)
                # Cannot place button outside geometry of Sector A even when claiming sector_a['id'].
                self.assertEqual(self.post(draft['markers_url'], {**in_b, 'sector_id': sector_a['id']}, self.other).status_code, 400)

                # Adding an unnamed button inside Sector A succeeds and defaults name to '' (no forced number).
                created = self.post(draft['markers_url'], {**in_a, 'sector_id': sector_a['id']}, self.other)
                self.assertEqual(created.status_code, 201, created.content[:400])
                created_btn = created.json()[key]
                self.assertEqual(created_btn['label' if pdf else 'name'], '')
                self.assertEqual(created_btn['sector_id'], sector_a['id'])
                model = PdfMarker if pdf else Motor
                stored_btn = model.objects.get(pk=created_btn['id'])
                self.assertTrue(button_name(stored_btn).startswith('Botón '))

                # Publishing saves only the new button into the original plan without altering sectors.
                self.assertEqual(self.post(draft['save_project_url'], client=self.other).status_code, 200)
                published = self.client.get(original['detail_url']).json()
                self.assertEqual(published['sectors'], [sector_a, sector_b])
                self.assertEqual(published[related][-1]['sector_id'], sector_a['id'])

                # Switching worker to Sector B invalidates a previously opened draft for Sector A.
                old_draft = self.draft(original, self.other)
                self.assertEqual(self.post(old_draft['markers_url'], {**in_a, 'sector_id': sector_a['id']}, self.other).status_code, 201)
                self.assertEqual(self.post(permission_url, {
                    'grants': [{'user_id': self.worker.pk, 'level': 'sector', 'sector_id': sector_b['id']}],
                }).status_code, 200)
                self.assertEqual(self.post(old_draft['save_project_url'], client=self.other).status_code, 409)

                # Deleting the granted sector clears the sector grant immediately.
                self.assertEqual(self.post(original['sectors_url'], {'action': 'delete', 'id': sector_b['id'], 'previous': sector_b}).status_code, 200)
                self.assertFalse(self.other.get(original['detail_url']).json()['permissions']['can_assign'])
