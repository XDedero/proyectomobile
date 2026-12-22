"""Plan-owned sectors, portable persistence, authorization and atomic button setup."""
from io import BytesIO
import json
import tempfile
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile, ZIP_DEFLATED

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .models import ButtonCategory, PdfMarker, PdfPlan, PlanRole, UserProfile
from .project_service import export_project, import_project
from .sectors import clean_sectors
from .test_pdf import pdf_upload
from .tests import plan_fixture


class SectorTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.reader = get_user_model().objects.create_user('sector-creator')
        cls.admin = get_user_model().objects.create_superuser('sector-admin', password='test')
        UserProfile.objects.create(user=cls.admin, rut='33333333-3', role='administrator', is_primary_administrator=True)

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='sectors-')
        self.addCleanup(directory.cleanup)
        setting = override_settings(MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.client.force_login(self.reader)

    def post(self, url, data=None, client=None):
        return (client or self.client).post(url, json.dumps(data or {}), content_type='application/json')

    def import_plan(self, kind='pdf'):
        response = plan_fixture(self.client, kind, pdf_upload())
        self.assertEqual(response.status_code, 201, response.content[:300])
        return response.json()

    def sector(self, **values):
        return dict(id=str(uuid4()), name='Sala de bombas', shape='rectangle', color='#22c55e',
                    page=1, x=200, y=200, width=200, height=140, rotation=30, **values)

    def test_sector_persistence_edit_conflict_and_delete(self):
        plan = self.import_plan('pdf')
        self.assertEqual(plan['sectors'], [])
        url = plan['sectors_url']
        first = self.sector()
        response = self.post(url, {'action': 'save', 'sector': first})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.get(plan['detail_url']).json()['sectors'], [first])
        second = self.sector()
        self.assertEqual(self.post(url, {'action': 'save', 'sector': second}).status_code, 200)
        changed = dict(first, rotation=85, name='Zona ajustada')
        self.assertEqual(self.post(url, {'action': 'save', 'sector': changed, 'previous': first}).status_code, 200)
        self.assertEqual(self.post(url, {'action': 'save', 'sector': first, 'previous': first}).status_code, 409)
        self.assertEqual(self.post(url, {'action': 'delete', 'id': first['id'], 'previous': first}).status_code, 409)
        self.assertEqual(self.post(url, {'action': 'delete', 'id': first['id'], 'previous': changed}).status_code, 200)
        self.assertEqual(PdfPlan.objects.get(pk=plan['id']).sectors, [second])
        self.assertEqual(self.post(plan['delete_url']).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.post(plan['delete_url']).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_creators_without_extra_permissions_and_readers_with_plan_scope(self):
        plan = self.import_plan('pdf')
        sector = self.sector()
        self.assertEqual(self.post(plan['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
        other = get_user_model().objects.create_user('sector-other')
        client = Client()
        client.force_login(other)
        self.assertEqual(client.get(plan['sectors_url']).status_code, 200)
        self.assertEqual(self.post(plan['sectors_url'], {'action': 'delete', 'id': sector['id']}, client).status_code, 403)
        restricted = PlanRole.objects.create(name='Sin acceso', all_plans=False, can_create=True)
        restricted.users.add(other)
        self.assertEqual(client.get(plan['sectors_url']).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.post(plan['sectors_url'], {'action': 'delete', 'id': sector['id'], 'previous': sector}).status_code, 200)

    def test_worker_on_another_plan_and_viewer_cannot_move_or_delete_sectors(self):
        UserProfile.objects.create(user=self.reader, rut='12345678-5', role='worker')
        worker = get_user_model().objects.create_user('otro-trabajador')
        viewer = get_user_model().objects.create_user('sector-espectador')
        UserProfile.objects.create(user=worker, rut='11111111-1', role='worker')
        UserProfile.objects.create(user=viewer, rut='22222222-2', role='viewer')
        plan = self.import_plan('pdf')
        url = plan['sectors_url']
        sector = self.sector()
        self.assertEqual(self.post(url, {'action': 'save', 'sector': sector}).status_code, 200)
        self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
        moved = dict(sector, x=sector['x']+10)
        for user in (worker, viewer):
            with self.subTest(user=user.username):
                client = Client()
                client.force_login(user)
                detail = client.get(plan['detail_url']).json()
                self.assertFalse(detail['permissions']['can_assign'])
                self.assertEqual(client.get(url).json(), {'sectors': [sector], 'can_edit': False})
                self.assertEqual(self.post(url, {'action': 'save', 'sector': moved, 'previous': sector}, client).status_code, 403)
                self.assertEqual(self.post(url, {'action': 'delete', 'id': sector['id'], 'previous': sector}, client).status_code, 403)
        self.assertEqual(self.client.get(url).json(), {'sectors': [sector], 'can_edit': True})
        admin = Client()
        admin.force_login(self.admin)
        self.assertEqual(self.post(url, {'action': 'save', 'sector': moved, 'previous': sector}, admin).status_code, 200)

    def test_project_roundtrip_includes_sectors_and_accepts_older_projects(self):
        data = self.import_plan('pdf')
        plan = PdfPlan.objects.get(pk=data['id'])
        plan.sectors = [self.sector()]
        plan.save(update_fields=['sectors'])
        content = export_project('pdf', plan)
        _, restored = import_project(SimpleUploadedFile('zona.planproj', content), self.reader)
        self.assertEqual(restored.sectors, plan.sectors)
        output = BytesIO()
        with ZipFile(BytesIO(content)) as source, ZipFile(output, 'w', ZIP_DEFLATED) as dest:
            for name in source.namelist():
                payload = source.read(name)
                if name == 'manifest.json':
                    manifest = json.loads(payload)
                    manifest.pop('sectors')
                    payload = json.dumps(manifest).encode()
                dest.writestr(name, payload)
        _, old = import_project(SimpleUploadedFile('anterior.planproj', output.getvalue()), self.reader)
        self.assertEqual(old.sectors, [])

    def test_rejects_invalid_geometry_strokes_page_and_limits(self):
        for changes in [dict(x=float('nan')), dict(width=-1), dict(rotation=float('inf')),
                        dict(shape='unknown'), dict(color='javascript:bad'), dict(name=''),
                        dict(page=3), dict(strokes='bad', shape='brush')]:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                clean_sectors([dict(self.sector(), **changes)], pages=2)
        valid = dict(self.sector(), shape='brush', brush_size=.1, strokes=[[[-.5, 0], [.5, 0]]])
        self.assertEqual(clean_sectors([valid], pages=1), [valid])
        for strokes in [[[[float('nan'), 0]]], [[[0, 1]]], [[[0, 0]]] * 501]:
            with self.assertRaises(ValidationError):
                clean_sectors([dict(valid, strokes=strokes)])
        with self.assertRaises(ValidationError):
            clean_sectors([self.sector()] * 201)

    def test_figures_can_be_stretched_and_their_dimensions_survive_export(self):
        plan = self.import_plan('pdf')
        for shape in ('circle', 'square', 'rectangle', 'triangle'):
            sector = dict(self.sector(), shape=shape, width=240, height=80)
            result = self.post(plan['sectors_url'], {'action': 'save', 'sector': sector})
            self.assertEqual(result.status_code, 200, result.content)
        source = PdfPlan.objects.get(pk=plan['id'])
        content = export_project('pdf', source)
        _, restored = import_project(SimpleUploadedFile('figuras.planproj', content), self.reader)
        self.assertEqual(restored.sectors, source.sectors)

    def test_opacity_is_never_exposed_saved_exported_or_restored_as_plan_data(self):
        data = self.import_plan('pdf')
        plan = PdfPlan.objects.get(pk=data['id'])
        # Previously saved preferences are ignored even before migration.
        plan.display_settings = {'opacity': .15, 'legend': True, 'hover': True}
        plan.save(update_fields=['display_settings'])
        self.assertEqual(self.client.get(data['detail_url']).json()['display_settings'], {})
        content = export_project('pdf', plan)
        with ZipFile(BytesIO(content)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
        self.assertEqual(manifest['display_settings'], {})
        result = self.post(data['display_url'], {'display_settings': {'opacity': .3}})
        self.assertEqual(result.status_code, 200, result.content)
        plan.refresh_from_db()
        self.assertEqual(plan.display_settings, {})
        # Opening an archive from an older app cannot restore its opacity.
        output = BytesIO()
        with ZipFile(BytesIO(content)) as original, ZipFile(output, 'w', ZIP_DEFLATED) as archive:
            for name in original.namelist():
                payload = original.read(name)
                if name == 'manifest.json':
                    manifest['display_settings'] = {'opacity': 0, 'legend': True}
                    payload = json.dumps(manifest).encode()
                archive.writestr(name, payload)
        _, restored = import_project(SimpleUploadedFile('legado.planproj', output.getvalue()), self.reader)
        self.assertEqual(restored.display_settings, {})

    def test_new_button_saves_all_options_atomically(self):
        category = ButtonCategory.objects.create(name='Bombas de sector', maintenance_required=False)
        plan = self.import_plan('pdf')
        values = dict(category_id=str(category.pk), origin='blank', show_description=True,
                      button_color='#a855f7', descriptions=[{'key': 'Ubicación', 'value': 'Sala norte'}],
                      page=1, x=.3, y=.4, label='Bomba 1')
        response = self.post(plan['markers_url'], values)
        self.assertEqual(response.status_code, 201, response.content)
        result = response.json()['marker']
        button = PdfMarker.objects.get(pk=result['id'])
        self.assertEqual(button.button_color, '#a855f7')
        self.assertEqual(button.category, category)
        self.assertEqual(button.descriptions[0]['value'], 'Sala norte')
        count = PdfMarker.objects.count()
        invalid = dict(values, button_color='invalid')
        self.assertEqual(self.post(plan['markers_url'], invalid).status_code, 400)
        self.assertEqual(PdfMarker.objects.count(), count)
        # Selecting an existing worksheet shares its data with the new button.
        linked = self.post(plan['markers_url'], dict(values, origin='sheet', sheet=button.sheet_name))
        self.assertEqual(linked.status_code, 201, linked.content)
        self.assertEqual(PdfMarker.objects.get(pk=linked.json()['marker']['id']).sheet_name, button.sheet_name)

    def test_explicit_assignment_respects_geometry_and_survives_saving(self):
        vertices = [[-.5, -.5], [.5, -.5], [.5, -.1], [.25, -.1], [.25, 0], [0, 0], [0, .5], [-.5, .5]]
        original = self.import_plan('pdf')
        plan = self.post(original['draft_url']).json()['plan']
        workspace = PdfPlan.objects.get(pk=plan['id'])
        width, height = (workspace.pages[0][key] for key in ('width', 'height'))
        unit = max(width, height) / 1000
        cx, cy = width / unit / 2, height / unit / 2
        size = min(cx, cy) / 2
        parent = dict(self.sector(), x=cx, y=cy, width=size * 4, height=size * 4, rotation=0)
        child = dict(self.sector(), shape='polygon', points=vertices, name='Sector interior',
                     x=cx, y=cy, width=size, height=size, rotation=0)
        for sector in (parent, child):
            response = self.post(plan['sectors_url'], {'action': 'save', 'sector': sector})
            self.assertEqual(response.status_code, 200, response.content)
        def position(offset):
            return {'page': 1, 'x': (cx + offset) * unit / width, 'y': (cy + size / 4) * unit / height}
        inside, notch = position(-size / 4), position(size / 4)
        self.assertEqual(self.post(plan['markers_url'], dict(notch, sector_id=child['id'])).status_code, 400)
        self.assertEqual(self.post(plan['markers_url'], dict(inside, sector_id=str(uuid4()))).status_code, 400)
        response = self.post(plan['markers_url'], dict(inside, sector_id=child['id']))
        self.assertEqual(response.status_code, 201, response.content)
        button = response.json()['marker']
        self.assertEqual(button['sector_id'], child['id'])
        move_url = button['update_url']
        self.assertEqual(self.post(move_url, notch).status_code, 400)
        self.assertEqual(self.post(move_url, dict(notch, sector_id=child['id'])).status_code, 400)
        reassigned = self.post(move_url, dict(notch, sector_id=parent['id']))
        self.assertEqual(reassigned.status_code, 200, reassigned.content)
        self.assertEqual(reassigned.json()['marker']['sector_id'], parent['id'])
        self.assertEqual(self.post(move_url, {'sector_id': child['id']}).status_code, 400)
        self.assertEqual(self.post(move_url, dict(inside, sector_id=child['id'])).json()['marker']['sector_id'],
                         child['id'])
        self.assertEqual(self.post(plan['save_project_url']).status_code, 200)
        confirmed = PdfPlan.objects.get(pk=original['id'])
        self.assertTrue(PdfMarker.objects.filter(plan=confirmed, sector_id=child['id']).exists())
        content = export_project('pdf', confirmed)
        with ZipFile(BytesIO(content)) as archive:
            manifest = json.loads(archive.read('manifest.json'))
        self.assertIn(child['id'], {row.get('sector_id') for row in manifest['markers']})
        _, restored = import_project(SimpleUploadedFile('sectores.planproj', content), self.reader)
        self.assertEqual(restored.markers.get().sector_id, child['id'])
        self.assertEqual(restored.sectors, [parent, child])
        self.assertEqual(self.post(plan['sectors_url'], {'action': 'delete', 'id': child['id'], 'previous': child}).status_code, 200)
        self.assertTrue(PdfMarker.objects.filter(plan=workspace, sector_id='').exists())

    def test_polygon_requires_eight_simple_vertices_and_keeps_legacy_six(self):
        polygon = dict(self.sector(), shape='polygon',
                       points=[[-.5, -.5], [.5, -.5], [.5, -.1], [.25, -.1], [.25, 0], [0, 0], [0, .5], [-.5, .5]])
        self.assertEqual(clean_sectors([polygon], allow_legacy_polygons=False), [polygon])
        points = polygon['points']
        for invalid in (points[:6], points[:7], points[:-1] + points[:1],
                        [points[i] for i in (0, 2, 1, 4, 3, 6, 5, 7)], [[i / 10, 0] for i in range(8)]):
            with self.assertRaises(ValidationError):
                clean_sectors([dict(polygon, points=invalid)], allow_legacy_polygons=False)

        # New polygon creation via API rejects 6-point polygons and accepts 8-point polygons.
        legacy = dict(self.sector(), shape='polygon',
                      points=[[-.5, -.5], [.5, -.5], [.5, 0], [0, 0], [0, .5], [-.5, .5]])
        self.assertEqual(clean_sectors([legacy]), [legacy])
        plan = self.import_plan('pdf')
        self.assertEqual(self.post(plan['sectors_url'], {'action': 'save', 'sector': legacy}).status_code, 400)
        created = self.post(plan['sectors_url'], {'action': 'save', 'sector': polygon})
        self.assertEqual(created.status_code, 200, created.content)

        # An existing saved 6-point polygon remains readable and editable (name/color/position).
        obj = PdfPlan.objects.get(pk=plan['id'])
        obj.sectors = [legacy]
        obj.save(update_fields=['sectors'])
        renamed = dict(legacy, name='Legado 6 puntos')
        self.assertEqual(self.post(plan['sectors_url'], {
            'action': 'save', 'sector': renamed, 'previous': legacy,
        }).status_code, 200)

    def test_editing_single_vertex_of_eight_point_polygon_persists_exact_others_and_rejects_crossing(self):
        points = [[-.5, -.5], [.5, -.5], [.5, -.1], [.25, -.1], [.25, 0], [0, 0], [0, .5], [-.5, .5]]
        polygon = dict(self.sector(), shape='polygon', x=300, y=300, width=200, height=200, rotation=0, points=points)
        plan = self.import_plan('pdf')
        self.assertEqual(self.post(plan['sectors_url'], {'action': 'save', 'sector': polygon}).status_code, 200)

        def to_world(sector, pt):
            return (sector['x'] + pt[0] * sector['width'], sector['y'] + pt[1] * sector['height'])

        before_world = [to_world(polygon, pt) for pt in points]
        next_world = list(before_world)
        next_world[2] = (before_world[2][0] + 40, before_world[2][1] - 20)
        xs = [p[0] for p in next_world]
        ys = [p[1] for p in next_world]
        left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
        cx, cy = (left + right) / 2, (top + bottom) / 2
        w, h = right - left, bottom - top
        edited = dict(polygon, x=cx, y=cy, width=w, height=h, rotation=0,
                      points=[[(px - cx) / w, (py - cy) / h] for px, py in next_world])
        resp = self.post(plan['sectors_url'], {'action': 'save', 'sector': edited, 'previous': polygon})
        self.assertEqual(resp.status_code, 200, resp.content)
        saved = resp.json()['sectors'][0]
        after_world = [to_world(saved, pt) for pt in saved['points']]
        for idx, (exp, got) in enumerate(zip(next_world, after_world)):
            self.assertAlmostEqual(exp[0], got[0], places=6, msg=f'vertex {idx} x')
            self.assertAlmostEqual(exp[1], got[1], places=6, msg=f'vertex {idx} y')

        # Crossing edges must be rejected.
        crossed = dict(saved, points=[saved['points'][i] for i in (0, 2, 1, 4, 3, 6, 5, 7)])
        self.assertEqual(self.post(plan['sectors_url'], {
            'action': 'save', 'sector': crossed, 'previous': saved,
        }).status_code, 400)
