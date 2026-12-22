from io import BytesIO
import json
import tempfile
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from .models import (
    ButtonCategory, LivePlanState, PdfMarker, PdfPlan, PlanEditGrant,
    ProjectSyncReceipt, SavedProject, UserProfile,
)
from .cloud_projects import CloudUnavailable
from .test_pdf import excel_upload, pdf_upload
from .tests import plan_fixture


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class PlanCollaborationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.owner = user_model.objects.create_user('dueño', password='test')
        cls.other = user_model.objects.create_user('equipo', password='test')
        cls.admin = user_model.objects.create_superuser('admin_col', password='test')
        cls.other_admin = user_model.objects.create_superuser('admin_sec', password='test')
        cls.viewer = user_model.objects.create_user('espectador_col', password='test')
        UserProfile.objects.create(user=cls.owner, rut='11111111-1', role=UserProfile.Role.WORKER)
        UserProfile.objects.create(user=cls.other, rut='22222222-2', role=UserProfile.Role.WORKER)
        UserProfile.objects.create(user=cls.admin, rut='33333333-3', role=UserProfile.Role.ADMINISTRATOR, is_primary_administrator=True)
        UserProfile.objects.create(user=cls.other_admin, rut='44444444-4', role=UserProfile.Role.ADMINISTRATOR)
        UserProfile.objects.create(user=cls.viewer, rut='55555555-5', role=UserProfile.Role.VIEWER)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='plan-collab-')
        self.addCleanup(directory.cleanup)
        setting = override_settings(MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.client.force_login(self.owner)
        self.other_client_login()

    def other_client_login(self):
        self.other_client = Client()
        self.other_client.force_login(self.other)
        self.other_http = self.other_client

    def post(self, url, data=None, client=None):
        return (client or self.client).post(url, json.dumps(data or {}), content_type='application/json')

    def original(self, kind='pdf', saved=True):
        response = plan_fixture(self.client, kind, pdf_upload())
        self.assertEqual(response.status_code, 201, response.content[:400])
        plan = response.json()
        if saved:
            self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
        return plan

    def grant(self, original, ids):
        return self.post(original['permissions_url'], {'user_ids': ids})

    def test_live_workbook_merges_distinct_cells_and_preserves_conflicts(self):
        plan = self.original('pdf', saved=False)
        self.assertTrue(plan['auto_save'])
        self.assertFalse(plan['permissions']['can_toggle_auto_save'])
        self.post(plan['permissions_url'], {'grants': [{'user_id': self.other.pk, 'level': 'full'}]})
        book = self.client.get(plan['workbook']['metadata_url']).json()
        sheet = book['sheets'][0]['name']

        def write_cell(client, col, value):
            return client.post(book['save_url'], {
                'revision': book['revision'], 'edits': [
                    {'sheet': sheet, 'row': 20, 'col': col, 'value': value, 'previous': None}],
            }, content_type='application/json', headers={
                'X-Live-Plan': 'pdf/' + plan['cloud_key'], 'X-Live-Token': str(uuid4())})

        self.assertEqual(write_cell(self.client, 1, 'Primera').status_code, 200)
        self.assertEqual(write_cell(self.other_http, 2, 'Segunda').status_code, 200)
        self.assertEqual(write_cell(self.other_http, 1, 'Conflicto').status_code, 409)
        content = PdfPlan.objects.get(pk=plan['id']).workbook.content
        with BytesIO(content) as stream:
            wb = load_workbook(stream)
            self.assertEqual([wb[sheet].cell(20, col).value for col in (1, 2)], ['Primera', 'Segunda'])
            wb.close()

    def test_live_edits_share_stable_ids_and_retry_once(self):
        from .live_plans import backup
        plan = self.original('pdf', saved=False)
        self.assertTrue(plan['auto_save'])
        self.post(plan['permissions_url'], {'grants': [{'user_id': self.other.pk, 'level': 'full'}]})
        clients = (self.client, self.other_http)
        marker_ids = []
        url = reverse('live_plan_changes', args=['pdf', plan['id']])
        for client in clients:
            headers = {'X-Live-Plan': 'pdf/' + plan['cloud_key'], 'X-Live-Token': str(uuid4())}
            point = {'x': .4, 'y': .6, 'page': 1}
            def add():
                return client.post(plan['markers_url'], point, content_type='application/json', headers=headers)
            result = add()
            self.assertEqual(result.status_code, 201, result.content)
            marker_ids.append(result.json()['marker']['id'])
            self.assertTrue(add().json()['already_applied'])
        shared = self.other_http.get(url).json()
        ids = {m['id'] for m in shared['plan']['markers']}
        self.assertTrue(set(marker_ids) <= ids)
        self.assertEqual(self.other_http.get(url, {'since': shared['revision']}).status_code, 204)
        state = LivePlanState.objects.get(pdf_plan_id=plan['id'])
        backup(state.pk)
        state.refresh_from_db()
        self.assertEqual(state.archived_revision, state.revision)
        self.assertTrue(SavedProject.objects.filter(pdf_plan_id=plan['id']).exists())

    def test_mandatory_auto_save_cannot_be_disabled_and_collaborates_directly(self):
        original = self.original('pdf', saved=False)
        self.assertTrue(original['auto_save'])
        self.assertFalse(original['is_draft'])
        self.assertFalse(original['permissions']['can_toggle_auto_save'])
        self.assertTrue(SavedProject.objects.filter(pdf_plan_id=original['id']).exists())
        self.assertTrue(LivePlanState.objects.filter(pdf_plan_id=original['id']).exists())

        # Owner, full worker, secondary admin, and viewer cannot turn auto_save off.
        self.assertEqual(self.post(original['auto_save_url'], {'auto_save': False}).status_code, 400)
        self.assertEqual(self.post(original['auto_save_url'], {'auto_save': True}).status_code, 200)
        self.post(original['permissions_url'], {'grants': [{'user_id': self.other.pk, 'level': 'full'}]})
        self.assertEqual(self.post(original['auto_save_url'], {'auto_save': False}, self.other_http).status_code, 403)
        viewer_client = Client()
        viewer_client.force_login(self.viewer)
        self.assertEqual(self.post(original['auto_save_url'], {'auto_save': False}, viewer_client).status_code, 403)

        # edit_plan_draft returns the published live plan without creating working drafts.
        live_ref = self.post(original['draft_url']).json()['plan']
        self.assertFalse(live_ref['is_draft'])
        self.assertEqual(live_ref['id'], original['id'])
        self.assertFalse(PdfPlan.objects.filter(draft_of_id=original['id']).exists())

        detail = self.client.get(original['detail_url']).json()
        width, height = detail['pages'][0]['width'], detail['pages'][0]['height']
        unit = max(width, height) / 1000
        cx, cy = width / unit / 2, height / unit / 2
        sector = {'id': str(uuid4()), 'name': 'Zona', 'page': 1, 'shape': 'rectangle',
                  'color': '#22c55e', 'x': cx, 'y': cy, 'width': 200, 'height': 200, 'rotation': 0}
        self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
        self.post(original['permissions_url'], {'grants': [{'user_id': self.other.pk, 'level': 'sector', 'sector_id': sector['id']}]})
        changes_url = reverse('live_plan_changes', args=['pdf', original['id']])
        v1 = self.other_http.get(changes_url).json()
        self.assertEqual(v1['plan']['permissions']['allowed_sector_id'], sector['id'])
        self.assertEqual(self.other_http.get(changes_url, {'since': v1['revision']}).status_code, 204)
        point = {'x': cx * unit / width, 'y': cy * unit / height, 'page': 1, 'label': 'En sector'}
        add_in_sector = self.post(original['markers_url'], {**point, 'sector_id': sector['id']}, self.other_http)
        self.assertEqual(add_in_sector.status_code, 201, add_in_sector.content[:400])

        # Live poll sees unarchived button immediately; permission change invalidates ETag for 200 refresh.
        v2 = self.client.get(changes_url, {'since': v1['revision']}).json()
        self.assertGreater(len(v2['plan']['markers']), len(original['markers']))
        self.post(original['permissions_url'], {'grants': [{'user_id': self.other.pk, 'level': 'full'}]})
        v3 = self.other_http.get(changes_url, {'since': v1['revision']})
        self.assertEqual(v3.status_code, 200)
        self.assertIsNone(v3.json()['plan']['permissions']['allowed_sector_id'])
        self.assertTrue(self.client.get(original['version_url']).json()['auto_save'])

    def test_live_button_and_excel_changes_persist_immediately(self):
        original = self.original('pdf')
        before = self.other_http.get(original['detail_url']).json()
        response = self.post(original['markers_url'], {'page': 1, 'x': .25, 'y': .35})
        self.assertEqual(response.status_code, 201, response.content[:500])
        workbook = self.client.get(original['detail_url']).json()['workbook']
        workbook = self.client.get(workbook['metadata_url']).json()
        sheet = workbook['sheets'][0]['name']
        response = self.post(workbook['save_url'], {'revision': workbook['revision'], 'edits': [
            {'sheet': sheet, 'row': 1, 'col': 1, 'value': 'Live change'}]})
        self.assertEqual(response.status_code, 200, response.content[:400])
        published = self.other_http.get(original['detail_url']).json()
        self.assertEqual(len(published['markers']), len(before['markers']) + 1)
        current = PdfPlan.objects.get(pk=original['id'])
        book = load_workbook(BytesIO(current.workbook.content))
        self.assertEqual(book[sheet]['A1'].value, 'Live change')
        book.close()

    def test_only_owner_and_primary_admin_can_delegate_and_revoke_access(self):
        original = self.original('pdf')
        self.assertFalse(self.other_http.get(original['detail_url']).json()['permissions']['can_assign'])
        self.assertEqual(self.grant(original, [self.other.pk]).status_code, 200)
        self.assertTrue(self.other_http.get(original['detail_url']).json()['permissions']['can_assign'])
        delegated = self.other_http.get(original['detail_url']).json()
        self.assertFalse(delegated['permissions']['can_manage_plan_permissions'])
        self.assertFalse(delegated['permissions']['can_delete_plan'])
        self.assertEqual(self.post(original['permissions_url'], {'user_ids': []}, self.other_http).status_code, 403)
        admin = Client()
        admin.force_login(self.other_admin)
        self.assertFalse(admin.get(original['detail_url']).json()['permissions']['can_manage_plan_permissions'])
        self.assertEqual(self.post(original['permissions_url'], {'user_ids': []}, admin).status_code, 403)
        admin.force_login(self.admin)
        self.assertTrue(admin.get(original['detail_url']).json()['permissions']['can_manage_plan_permissions'])
        self.assertEqual(self.post(original['permissions_url'], {'grants': [{'user_id': self.other.pk, 'level': 'full'}]}, admin).status_code, 200)
        for ids in ([self.viewer.pk], [True], [999999]):
            self.assertEqual(self.grant(original, ids).status_code, 400)
        self.assertEqual(self.grant(original, []).status_code, 200)
        self.assertFalse(self.other_http.get(original['detail_url']).json()['permissions']['can_assign'])
        self.assertEqual(self.post(original['markers_url'], {'page': 1, 'x': .2, 'y': .2}, client=self.other_http).status_code, 403)
        self.assertEqual(self.post(original['save_project_url'], client=self.other_http).status_code, 403)

    def test_add_only_and_full_permissions(self):
        position = {'page': 1, 'x': .3, 'y': .3}
        moved = {'x': .5}
        original = self.original('pdf')
        first = self.post(original['markers_url'], position).json()['marker']
        sector = {'id': str(uuid4()), 'name': 'Sector original', 'page': 1, 'shape': 'rectangle',
                  'color': '#22c55e', 'x': 100, 'y': 100, 'width': 50, 'height': 50, 'rotation': 0}
        self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
        permission_url = original['permissions_url']
        grants = [{'user_id': self.other.pk, 'level': 'add'}]
        self.assertEqual(self.post(permission_url, {'grants': grants}).status_code, 200)
        worker_view = self.other_http.get(original['detail_url']).json()
        self.assertTrue(worker_view['permissions']['can_assign'])
        self.assertFalse(worker_view['permissions']['can_edit_sectors'])
        self.assertFalse(worker_view['permissions']['can_change_plan'])
        self.assertFalse(worker_view['permissions']['can_change_excel'])
        button = worker_view['markers'][-1]
        self.assertFalse(button['can_edit'])
        self.assertEqual(self.post(button['update_url'], moved, self.other_http).status_code, 403)
        self.assertEqual(self.post(button['details_url'], {'name': 'Ajeno'}, self.other_http).status_code, 403)
        self.assertEqual(self.post(button['delete_url'], client=self.other_http).status_code, 403)
        self.assertEqual(self.post(worker_view['workbook_url'], {'action': 'template'}, self.other_http).status_code, 403)
        self.assertEqual(self.post(worker_view['sectors_url'], {'action': 'save', 'sector': dict(sector, name='Ajeno'),
                                                               'previous': sector}, self.other_http).status_code, 403)
        self.assertEqual(self.post(worker_view['sectors_url'], {'action': 'delete', 'id': sector['id'],
                                                               'previous': sector}, self.other_http).status_code, 403)
        added_sector = dict(sector, id=str(uuid4()), name='Sector agregado')
        self.assertEqual(self.post(worker_view['sectors_url'], {'action': 'save', 'sector': added_sector}, self.other_http).status_code, 200)
        self.assertEqual(self.post(worker_view['markers_url'], position, self.other_http).status_code, 201)
        published = self.client.get(original['detail_url']).json()
        self.assertEqual(published['sectors'], [sector, added_sector])
        self.assertEqual(len(published['markers']), len(worker_view['markers']) + 1)
        owner_button = next(row for row in published['markers'] if row['id'] == first['id'])
        self.assertEqual([owner_button[k] for k in position], list(position.values()))

        grants[0]['level'] = 'full'
        self.assertEqual(self.post(permission_url, {'grants': grants}).status_code, 200)
        full = self.other_http.get(original['detail_url']).json()
        self.assertTrue(full['permissions']['can_edit_sectors'])
        self.assertTrue(full['permissions']['can_change_plan'])
        self.assertFalse(full['permissions']['can_delete_plan'])
        self.assertTrue(all(row['can_edit'] for row in full['markers']))
        owner_index = next(i for i, row in enumerate(published['markers']) if row['id'] == first['id'])
        owner_copy = full['markers'][owner_index]
        self.assertEqual(self.post(owner_copy['update_url'], moved, self.other_http).status_code, 200)
        self.assertEqual(self.post(owner_copy['details_url'], {'name': 'Editado'}, self.other_http).status_code, 200)
        self.assertEqual(self.post(full['sectors_url'], {'action': 'save', 'sector': dict(sector, name='Editado'),
                                                        'previous': sector}, self.other_http).status_code, 200)
        metadata = self.other_http.get(full['workbook']['metadata_url']).json()
        self.assertTrue(metadata['can_edit'])
        sheet = metadata['sheets'][0]['name']
        self.assertEqual(self.post(metadata['save_url'], {'revision': metadata['revision'],
                                                          'edits': [{'sheet': sheet, 'row': 1, 'col': 1,
                                                                     'value': 'Editado'}]}, self.other_http).status_code, 200)
        listing = self.post(full['assign_listing_url'], {'action': 'add'}, self.other_http)
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(self.post(full['assign_listing_url'], {'action': 'delete',
                                                               'listing_id': listing.json()['listings'][-1]['id']},
                                   self.other_http).status_code, 200)
        self.assertEqual(self.post(permission_url, {'grants': []}, self.other_http).status_code, 403)
        published = self.client.get(original['detail_url']).json()
        self.assertIn('Editado', [row['name'] for row in published['sectors']])
        self.assertEqual(next(row for row in published['markers'] if row['id'] == first['id'])['label'], 'Editado')

    def test_reducing_a_grant_immediately_blocks_restricted_actions(self):
        original = self.original('pdf')
        marker = self.post(original['markers_url'], {'page': 1, 'x': .25, 'y': .5}).json()['marker']
        grant = {'user_id': self.other.pk, 'level': 'full'}
        self.assertEqual(self.post(original['permissions_url'], {'grants': [grant]}).status_code, 200)
        self.assertEqual(self.post(marker['update_url'], {'x': .75}, self.other_http).status_code, 200)
        grant['level'] = 'add'
        self.assertEqual(self.post(original['permissions_url'], {'grants': [grant]}).status_code, 200)
        self.assertEqual(self.post(marker['update_url'], {'x': .9}, self.other_http).status_code, 403)
        self.assertEqual(PdfPlan.objects.get(pk=original['id']).markers.get(pk=marker['id']).x, .75)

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
        self.assertTrue(plan.auto_save)
        self.assertEqual(plan.name, draft['name'])
        self.assertEqual(plan.sectors, draft['sectors'])
        self.assertEqual(plan.markers.get().label, draft['markers'][0]['label'])
        self.assertTrue(plan.markers.get().sheet_name)
        self.assertTrue(plan.workbook.plan_sheets.filter(is_listing=True).exists())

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

    def test_sector_grant_limits_secondary_admin_directly_on_live_plan(self):
        admin = Client()
        admin.force_login(self.other_admin)
        original = self.original('pdf')
        plan = PdfPlan.objects.get(pk=original['id'])
        width, height = plan.pages[0]['width'], plan.pages[0]['height']
        unit = max(width, height) / 1000
        sector = {'id': str(uuid4()), 'name': 'Sector autorizado', 'page': 1, 'shape': 'rectangle',
                  'color': '#22c55e', 'x': width / unit * .25, 'y': height / unit * .5,
                  'width': 60, 'height': 60, 'rotation': 0}
        other_sector = dict(sector, id=str(uuid4()), name='Otro sector', x=width / unit * .75)
        for item in (sector, other_sector):
            self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': item}).status_code, 200)
        inside = {'page': 1, 'x': .25, 'y': .5}
        outside = dict(inside, x=.75)
        existing = self.post(original['markers_url'], {**inside, 'sector_id': sector['id']}).json()['marker']
        grant = {'user_id': self.other_admin.pk, 'level': 'sector', 'sector_id': sector['id']}
        response = self.post(original['permissions_url'], {'grants': [grant]}, self.client)
        self.assertEqual(response.status_code, 200, response.content)
        admin_view = admin.get(original['detail_url']).json()
        self.assertEqual(admin_view['permissions']['allowed_sector_id'], sector['id'])
        self.assertFalse(admin_view['permissions']['can_change_plan'])
        self.assertFalse(admin_view['permissions']['can_delete_plan'])

        def create(position, **extra):
            return self.post(original['markers_url'], {**position, **extra}, admin)

        for invalid in ({}, {'sector_id': ''}, {'sector_id': None}, {'sector_id': other_sector['id']}):
            self.assertEqual(create(inside, **invalid).status_code, 403)
        self.assertEqual(create(outside, sector_id=sector['id']).status_code, 400)
        self.assertEqual(self.post(original['save_project_url'], client=admin).status_code, 403)
        self.assertEqual(self.post(original['delete_url'], client=admin).status_code, 403)

        added = create(inside, sector_id=sector['id'])
        self.assertEqual(added.status_code, 201, added.content)
        new_button = added.json()['marker']
        existing_view = next(button for button in admin_view['markers'] if button['id'] == existing['id'])
        for button in (existing_view, new_button):
            self.assertFalse(button['can_edit'])
            self.assertEqual(self.post(button['details_url'], {'name': 'No permitido'}, admin).status_code, 403)
            move_url = reverse('update_marker', args=[button['id']])
            for target in (sector['id'], other_sector['id'], None):
                self.assertEqual(self.post(move_url, {**outside, 'sector_id': target}, admin).status_code, 403)

        workbook = admin.get(original['detail_url']).json()['workbook']
        metadata = admin.get(workbook['metadata_url']).json()
        self.assertFalse(metadata['can_edit'])
        self.assertEqual(self.post(metadata['save_url'], client=admin).status_code, 403)
        cloud = {'id': 'test-pdf', 'projectKey': plan.cloud_key, 'name': plan.name}
        with patch('mobileApp.cloud_projects.list_cloud_projects', return_value=[cloud]), patch('mobileApp.cloud_projects.drive_command') as drive:
            self.assertEqual(self.post(reverse('delete_cloud_project', args=['test-pdf']), client=admin).status_code, 403)
            drive.assert_not_called()
        self.assertEqual(self.post(original['sectors_url'], {'action': 'delete', 'id': sector['id'], 'previous': sector}).status_code, 200)
        self.assertFalse(admin.get(original['detail_url']).json()['permissions']['can_assign'])

    def test_sector_permission_requires_sectors_and_restricts_worker_to_granted_sector(self):
        from .maintenance_alerts import button_name

        original = self.original('pdf')
        permission_url = original['permissions_url']

        # Cannot grant 'sector' permission before any sector exists on the plan.
        listing = self.client.get(permission_url).json()
        self.assertEqual(listing['sectors'], [])
        rejected = self.post(permission_url, {
            'grants': [{'user_id': self.other.pk, 'level': 'sector', 'sector_id': str(uuid4())}],
        })
        self.assertEqual(rejected.status_code, 400)

        detail = self.client.get(original['detail_url']).json()
        width, height = detail['pages'][0]['width'], detail['pages'][0]['height']
        unit = max(width, height) / 1000
        cx, cy = width / unit / 2, height / unit / 2
        sector_a = {'id': str(uuid4()), 'name': 'Sector A', 'page': 1, 'shape': 'rectangle',
                    'color': '#22c55e', 'x': cx - 80, 'y': cy, 'width': 80, 'height': 80, 'rotation': 0}
        sector_b = {'id': str(uuid4()), 'name': 'Sector B', 'page': 1, 'shape': 'rectangle',
                    'color': '#3b82f6', 'x': cx + 80, 'y': cy, 'width': 80, 'height': 80, 'rotation': 0}
        for sector in (sector_a, sector_b):
            self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)

        # Assign worker strictly to Sector A.
        assigned = self.post(permission_url, {
            'grants': [{'user_id': self.other.pk, 'level': 'sector', 'sector_id': sector_a['id']}],
        })
        self.assertEqual(assigned.status_code, 200, assigned.content[:400])
        worker_row = next(row for row in assigned.json()['users'] if row['username'] == self.other.username)
        self.assertEqual((worker_row['level'], worker_row['sector_id']), ('sector', sector_a['id']))

        worker_view = self.other_http.get(original['detail_url']).json()
        self.assertTrue(worker_view['permissions']['can_assign'])
        self.assertFalse(worker_view['permissions']['can_edit_sectors'])
        self.assertFalse(worker_view['permissions']['can_create_sectors'])
        self.assertFalse(worker_view['permissions']['can_change_plan'])
        self.assertEqual(worker_view['permissions']['allowed_sector_id'], sector_a['id'])

        # Worker cannot create, edit, or delete sectors.
        extra_sector = dict(sector_a, id=str(uuid4()), name='Sector no permitido')
        self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': extra_sector}, self.other_http).status_code, 403)
        self.assertEqual(self.post(original['sectors_url'], {'action': 'save', 'sector': dict(sector_a, name='Alterado'),
                                                            'previous': sector_a}, self.other_http).status_code, 403)
        self.assertEqual(self.post(original['sectors_url'], {'action': 'delete', 'id': sector_a['id'],
                                                            'previous': sector_a}, self.other_http).status_code, 403)

        def coords(px, py):
            return {'page': 1, 'x': px * unit / width, 'y': py * unit / height}

        in_a = coords(sector_a['x'], sector_a['y'])
        in_b = coords(sector_b['x'], sector_b['y'])

        # Cannot place button without sector or in Sector B.
        self.assertEqual(self.post(original['markers_url'], in_a, self.other_http).status_code, 403)
        self.assertEqual(self.post(original['markers_url'], {**in_b, 'sector_id': sector_b['id']}, self.other_http).status_code, 403)
        # Cannot place button outside geometry of Sector A even when claiming sector_a['id'].
        self.assertEqual(self.post(original['markers_url'], {**in_b, 'sector_id': sector_a['id']}, self.other_http).status_code, 400)

        # Adding an unnamed button inside Sector A succeeds and defaults name to '' (no forced number).
        created = self.post(original['markers_url'], {**in_a, 'sector_id': sector_a['id']}, self.other_http)
        self.assertEqual(created.status_code, 201, created.content[:400])
        created_btn = created.json()['marker']
        self.assertEqual(created_btn['label'], '')
        self.assertEqual(created_btn['sector_id'], sector_a['id'])
        stored_btn = PdfMarker.objects.get(pk=created_btn['id'])
        self.assertTrue(button_name(stored_btn).startswith('Botón '))

        # Switching worker to Sector B immediately blocks Sector A additions without a reload.
        self.assertEqual(self.post(permission_url, {
            'grants': [{'user_id': self.other.pk, 'level': 'sector', 'sector_id': sector_b['id']}],
        }).status_code, 200)
        self.assertEqual(self.post(original['markers_url'], {**in_a, 'sector_id': sector_a['id']}, self.other_http).status_code, 403)

        # Deleting the granted sector clears the sector grant immediately.
        self.assertEqual(self.post(original['sectors_url'], {'action': 'delete', 'id': sector_b['id'], 'previous': sector_b}).status_code, 200)
        self.assertFalse(self.other_http.get(original['detail_url']).json()['permissions']['can_assign'])

    def test_replaced_cloud_plan_resolves_seamlessly_for_live_viewers_and_deleted_plan_returns_404(self):
        from .cloud_projects import manifest_metadata, open_cloud_project
        from .project_service import export_project
        from zipfile import ZipFile

        plan = self.original('pdf', saved=True)
        old = PdfPlan.objects.get(pk=plan['id'])
        old.cloud_origin = 'live-cloud-pdf'
        old.cloud_workbook_version = 'live-cloud-excel:old'
        old.save(update_fields=['cloud_origin', 'cloud_workbook_version'])
        self.post(plan['permissions_url'], {'grants': [{'user_id': self.other.pk, 'level': 'full'}]})
        added = self.post(plan['markers_url'], {'page': 1, 'x': .25, 'y': .25, 'label': 'Botón previo'})
        self.assertEqual(added.status_code, 201)
        from django.db.models import F
        from .models import LivePlanState, SavedProject
        LivePlanState.objects.filter(pdf_plan=old).update(archived_revision=F('revision'))
        SavedProject.objects.filter(pdf_plan=old).update(cloud_status='synced')

        old_obj = PdfPlan.objects.get(pk=plan['id'])
        bundle = export_project('pdf', old_obj)
        with ZipFile(BytesIO(bundle)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
            source = archive.read('plan/source.pdf')
            workbook = archive.read('workbooks/w1.xlsx')
        manifest['markers'].append({
            'page': 1, 'x': .65, 'y': .55, 'label': 'Botón nuevo en la nube', 'sheet': '',
            'has_area': False, 'area_radius_x': None, 'area_radius_y': None,
            'area_color': 'rgba(59, 130, 246, 0.25)', 'area_shape': 'ellipse',
            'button_color': '#2563eb', 'show_description': False, 'piece_source': False,
            'button_scale': 1.0, 'category_id': None, 'category_name': '',
        })
        project = {
            'id': 'live-cloud-pdf', 'name': 'Plano vivo.pdf', 'projectKey': old_obj.cloud_key,
            'pdfVersion': '2026-12-20T12:00:00Z', 'excelId': 'live-cloud-excel',
            'excelName': 'Plano vivo.xlsx', 'date': '2026-12-20T12:00:01Z',
            'pdfRevision': '2', 'excelRevision': '3',
        }
        old_pk = old_obj.pk
        old_key = old_obj.cloud_key
        old_changes_url = reverse('live_plan_changes', args=['pdf', old_pk])
        before = self.other_http.get(old_changes_url, {
            'cloud_key': old_key, 'cloud_origin': old_obj.cloud_origin,
        }).json()

        with patch('mobileApp.cloud_projects.read_cloud_snapshot',
                   return_value=(project, source, workbook, manifest_metadata(manifest), manifest, '')):
            with self.captureOnCommitCallbacks(execute=True):
                new_plan, _ = open_cloud_project('live-cloud-pdf', self.owner, replace_plan=old_obj)

        self.assertNotEqual(new_plan.pk, old_pk)
        self.assertFalse(PdfPlan.objects.filter(pk=old_pk).exists())
        self.assertEqual(new_plan.cloud_key, old_key)

        # Polling the old plan id with cloud_key must return 200 with the replacement plan, never 404.
        by_key = self.other_http.get(old_changes_url, {
            'since': before['revision'], 'cloud_key': old_key,
        })
        self.assertEqual(by_key.status_code, 200)
        payload = by_key.json()
        self.assertEqual(payload['replaced_plan_id'], old_pk)
        self.assertEqual(payload['plan']['id'], new_plan.pk)
        self.assertIn('Botón nuevo en la nube', [m['label'] for m in payload['plan']['markers']])

        # Falling back by cloud_origin also resolves seamlessly when cloud_key changed.
        by_origin = self.other_http.get(old_changes_url, {
            'since': before['revision'], 'cloud_key': 'stale-key', 'cloud_origin': 'live-cloud-pdf',
        })
        self.assertEqual(by_origin.status_code, 200)
        self.assertEqual(by_origin.json()['plan']['id'], new_plan.pk)

        # saved_projects availability reports replaced_by instead of exists=False.
        status_resp = self.other_http.get(reverse('saved_projects'), {
            'status': '1', 'pdf': old_pk, 'pdf_key': old_key, 'pdf_origin': 'live-cloud-pdf',
        }).json()
        self.assertTrue(status_resp['availability']['pdf']['exists'])
        self.assertEqual(status_resp['availability']['pdf']['replaced_by'], new_plan.pk)
        self.assertEqual(status_resp['plans'][0]['plan_id'], new_plan.pk)

        # Legacy availability check without cloud_key preserves exact pk semantics.
        legacy_resp = self.other_http.get(reverse('saved_projects'), {'status': '1', 'pdf': old_pk}).json()
        self.assertFalse(legacy_resp['availability']['pdf']['exists'])

        # Genuine deletion by primary admin returns 404 on changes and exists=False on saved_projects.
        self.assertEqual(self.post(reverse('delete_pdf_plan', args=[new_plan.pk])).status_code, 403)
        admin = Client()
        admin.force_login(self.admin)
        self.assertEqual(self.post(reverse('delete_pdf_plan', args=[new_plan.pk]), client=admin).status_code, 200)
        self.assertEqual(self.other_http.get(old_changes_url, {
            'cloud_key': old_key, 'cloud_origin': 'live-cloud-pdf',
        }).status_code, 404)
        deleted_status = self.other_http.get(reverse('saved_projects'), {
            'status': '1', 'pdf': old_pk, 'pdf_key': old_key, 'pdf_origin': 'live-cloud-pdf',
        }).json()
        self.assertFalse(deleted_status['availability']['pdf']['exists'])

    def test_refresh_project_skips_replace_when_live_edit_is_unarchived(self):
        plan = self.original('pdf', saved=True)
        obj = PdfPlan.objects.get(pk=plan['id'])
        obj.cloud_origin = 'live-guard-pdf'
        obj.cloud_workbook_version = 'live-guard-excel:1'
        obj.save(update_fields=['cloud_origin', 'cloud_workbook_version'])
        SavedProject.objects.filter(pdf_plan=obj).update(cloud_status='synced')
        LivePlanState.objects.update_or_create(pdf_plan=obj, defaults={'revision': 5, 'archived_revision': 4})

        with patch('mobileApp.cloud_projects.open_cloud_project') as mock_restore:
            resp = self.post(plan['refresh_url'])
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()['plan']['id'], obj.pk)
        mock_restore.assert_not_called()

    def test_publish_and_retry_keep_drive_checksums_even_after_concurrent_save(self):
        from datetime import timedelta
        from . import terminal_monitor as monitor

        plan = self.original('pdf', saved=False)
        obj = PdfPlan.objects.get(pk=plan['id'])
        pdf_sha = 'A' * 64
        xls_sha = 'B' * 64
        saved_at = SavedProject.objects.get(pdf_plan=obj).saved_at

        def bump_saved_at(*args, **kwargs):
            SavedProject.objects.filter(pdf_plan=obj).update(saved_at=saved_at + timedelta(seconds=2))
            return True

        with (
            patch.object(monitor, 'is_monitor_enabled', return_value=True),
            patch.object(monitor, '_log_line'),
            patch.object(monitor, 'enqueue_sync_task') as queue,
            patch.object(monitor, '_sync_pdf_plan_worker', return_value={
                'drive_file_id': 'concurrent-pdf', 'modified_time': '2026-12-20T12:00:00Z',
                'drive_version': '2', 'sha256_checksum': pdf_sha, 'action': 'created',
            }),
            patch.object(monitor, '_sync_workbook_worker', return_value={
                'drive_file_id': 'concurrent-xlsx', 'modified_time': '2026-12-20T12:00:01Z',
                'drive_version': '3', 'sha256_checksum': xls_sha, 'action': 'created',
            }),
            patch.object(monitor, 'run_supabase_sql_sync', side_effect=bump_saved_at),
        ):
            with self.captureOnCommitCallbacks(execute=True):
                monitor.queue_saved_project_sync('pdf', obj, None, saved_at, live=True)
            queue.call_args.args[0]()

        obj.refresh_from_db()
        expected = [obj.cloud_key, 'concurrent-pdf', pdf_sha.lower(), 'concurrent-xlsx', xls_sha.lower()]
        self.assertEqual((obj.cloud_base_state or {}).get('drive_checksums'), expected)

        # retry_cloud_registrations also updates drive_checksums when saved_at advanced.
        saved = SavedProject.objects.get(pdf_plan=obj)
        new_checksums = [obj.cloud_key, 'concurrent-pdf', pdf_sha.lower(), 'concurrent-xlsx', 'c' * 64]
        saved.cloud_status = 'uploaded'
        saved.cloud_receipt = {
            'sql': 'SELECT 1;', 'pdf_pk': obj.pk,
            'workbook_version': obj.cloud_workbook_version,
            'drive_checksums': new_checksums, 'base_state': {'buttons': {}},
        }
        saved.save(update_fields=['cloud_status', 'cloud_receipt'])
        SavedProject.objects.filter(pk=saved.pk).update(saved_at=saved_at + timedelta(seconds=5))
        with patch.object(monitor, 'is_monitor_enabled', return_value=True), \
                patch.object(monitor, 'enqueue_sync_task', side_effect=lambda fn: fn()), \
                patch.object(monitor, 'run_supabase_sql_sync', return_value=True):
            monitor.retry_cloud_registrations([saved.pk])
        obj.refresh_from_db()
        self.assertEqual((obj.cloud_base_state or {}).get('drive_checksums'), new_checksums)
