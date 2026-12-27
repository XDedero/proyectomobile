from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.test import TestCase
from PIL import Image, ImageChops, ImageStat

from .models import CompanyBrand, RELONCAVI_COMPANY_ID


class PwaResourcesTests(TestCase):
    def assert_same_artwork(self, expected, image):
        difference = ImageChops.difference(expected, image)
        self.assertLess(max(ImageStat.Stat(difference).mean), 1)

    def test_manifest_and_iphone_icon(self):
        response = self.client.get('/manifest.webmanifest')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/manifest+json')
        manifest = response.json()
        self.assertEqual(manifest['display'], 'standalone')
        self.assertEqual((manifest['name'], manifest['short_name']), ('planimetry cl', 'planimetry cl'))
        self.assertEqual(manifest['id'], '/')
        self.assertEqual(manifest['scope'], '/')
        self.assertEqual(manifest['start_url'], '/')
        root = Path(__file__).parent / 'static' / 'mobileApp' / 'img' / 'pwa'
        icons = [(Path(urlsplit(icon['src']).path).name, icon['sizes'], icon['purpose']) for icon in manifest['icons']]
        self.assertEqual(icons, [
            ('icon-192.png', '192x192', 'any'), ('icon-512.png', '512x512', 'any'),
            ('icon-512-maskable.png', '512x512', 'maskable'),
        ])
        with Image.open(root / 'logo_app.jpeg') as source:
            for name, size in [('apple-touch-icon', 180), ('icon-192', 192), ('icon-512', 512)]:
                with Image.open(root / f'{name}.png') as icon:
                    self.assertEqual(icon.size, (size, size))
                    self.assertEqual(icon.mode, 'RGB')
                    scaled = source.resize(icon.size, Image.Resampling.LANCZOS)
                    self.assert_same_artwork(scaled, icon)
            with Image.open(root / 'icon-512-maskable.png') as icon:
                self.assertEqual(icon.size, (512, 512))
                self.assertEqual(icon.mode, 'RGB')
                artwork = source.resize((328, 328), Image.Resampling.LANCZOS)
                self.assert_same_artwork(artwork, icon.crop((92, 92, 420, 420)))

    def test_worker_root_scope_and_cache_policy(self):
        response = self.client.get('/service-worker.js')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Service-Worker-Allowed'], '/')
        self.assertIn('no-store', response['Cache-Control'])
        self.assertIn('application/javascript', response['Content-Type'])
        self.assertNotIn(b'{{', response.content)
        self.assertContains(response, "url.pathname.startsWith('/static/mobileApp/')")
        self.assertNotContains(response, "action: 'update'")
        self.assertNotContains(response, 'app-update')

    def test_installation_icons_are_independent_of_the_company_logo(self):
        manifest = self.client.get('/manifest.webmanifest').json()
        logo = BytesIO()
        Image.new('RGBA', (40, 20), 'red').save(logo, format='PNG')
        CompanyBrand.objects.create(company_id=RELONCAVI_COMPANY_ID, base_color='#fedc00', logo_png=logo.getvalue())
        guest = self.client.get('/')
        self.assertContains(guest, 'name="apple-mobile-web-app-title" content="planimetry cl"')
        self.assertContains(guest, 'href="/static/mobileApp/img/pwa/apple-touch-icon.png?')
        self.assertContains(guest, 'data-product-brand')
        self.assertNotContains(guest, '/marca/logo.png')
        self.assertTrue(self.client.get('/api/auth/session/').json()['appearance']['is_product_brand'])

        self.client.force_login(get_user_model().objects.create_user(username='instalacion'))
        signed_in = self.client.get('/')
        self.assertContains(signed_in, 'name="apple-mobile-web-app-title" content="planimetry cl"')
        self.assertContains(signed_in, 'src="/marca/logo.png?v=1"')
        self.assertEqual(self.client.get('/manifest.webmanifest').json(), manifest)
        self.assertEqual(self.client.get('/marca/logo.png').content, logo.getvalue())
        logged_out = self.client.post('/api/auth/logout/').json()
        self.assertIsNone(logged_out['user'])
        self.assertTrue(logged_out['appearance']['is_product_brand'])

    def test_shell_declares_installation_resources(self):
        response = self.client.get('/')
        self.assertContains(response, 'rel="manifest"')
        self.assertContains(response, 'rel="apple-touch-icon"')
        self.assertContains(response, 'mobileApp/pwa-offline.js')
        self.assertContains(response, 'viewport-fit=cover')

    def test_anonymous_api_cannot_be_http_cached(self):
        response = self.client.get('/api/auth/session/')
        self.assertEqual(response['X-Reloncavi-User'], '')
        self.assertIn('no-store', response['Cache-Control'])

    def test_outbox_rejects_a_different_server_account(self):
        response = self.client.post('/api/projects/pdf/1/sectors/', {},
                                    HTTP_X_RELONCAVI_EXPECTED_USER='123')
        self.assertEqual(response.status_code, 409)

    def test_pwa_shell_does_not_include_apk_github_update(self):
        response = self.client.get('/')
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'APK_planos')
        self.assertNotContains(response, 'nativeUpdate')
        self.assertNotContains(response, 'app-version')

    def test_retry_cloud_registrations_requeues_stale_pending(self):
        from datetime import timedelta
        from io import BytesIO
        import tempfile
        from unittest.mock import patch
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from django.utils import timezone
        from openpyxl import Workbook
        from pypdf import PdfWriter
        from .models import PdfPlan, SavedProject, WorkbookDocument
        from .terminal_monitor import _ACTIVE_PUBLISH_KEYS, _REGISTRATION_RETRIES, retry_cloud_registrations

        with tempfile.TemporaryDirectory(prefix='pwa-retry-') as directory, override_settings(MEDIA_ROOT=directory):
            pdf_stream = BytesIO()
            writer = PdfWriter()
            writer.add_blank_page(width=600, height=400)
            writer.write(pdf_stream)
            wb = Workbook()
            wb_stream = BytesIO()
            wb.save(wb_stream)
            wb.close()
            doc = WorkbookDocument.objects.create(name='libro.xlsx', content=wb_stream.getvalue())
            plan = PdfPlan.objects.create(
                name='plano.pdf', size=len(pdf_stream.getvalue()), pages=[{'width': 600, 'height': 400}],
                source=SimpleUploadedFile('plano.pdf', pdf_stream.getvalue(), content_type='application/pdf'),
                workbook=doc,
            )
            saved = SavedProject.objects.create(pdf_plan=plan, name='plano.pdf', content=b'zip-data', cloud_status='pending')
            stale_time = timezone.now() - timedelta(seconds=120)
            SavedProject.objects.filter(pk=saved.pk).update(saved_at=stale_time)
            _REGISTRATION_RETRIES.clear()
            _ACTIVE_PUBLISH_KEYS.clear()
            with patch('mobileApp.terminal_monitor.is_monitor_enabled', return_value=True), \
                 patch('mobileApp.terminal_monitor.queue_saved_project_sync') as requeue:
                retry_cloud_registrations([saved.pk])
            requeue.assert_called_once()
            self.assertEqual(requeue.call_args[0][0], 'pdf')
            self.assertEqual(requeue.call_args[0][1].pk, plan.pk)

    def test_save_project_rejects_remote_conflict_and_preserves_draft(self):
        from io import BytesIO
        import json
        import tempfile
        from unittest.mock import patch
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from django.urls import reverse
        from pypdf import PdfWriter
        from .models import PdfMarker, PdfPlan
        from .plan_drafts import working_copy

        with tempfile.TemporaryDirectory(prefix='pwa-conflict-') as directory, override_settings(MEDIA_ROOT=directory):
            user = get_user_model().objects.create_user('editor_conflicto', password='clave')
            self.client.force_login(user)
            pdf_stream = BytesIO()
            writer = PdfWriter()
            writer.add_blank_page(width=600, height=400)
            writer.write(pdf_stream)
            plan = PdfPlan.objects.create(
                name='plano.pdf', size=len(pdf_stream.getvalue()), pages=[{'width': 600, 'height': 400}],
                source=SimpleUploadedFile('plano.pdf', pdf_stream.getvalue(), content_type='application/pdf'),
                imported_by=user,
            )
            draft = working_copy(plan, user)
            PdfMarker.objects.create(plan=draft, page=1, x=0.4, y=0.5, label='Botón borrador')
            with patch('mobileApp.terminal_monitor.is_monitor_enabled', return_value=True), \
                 patch('mobileApp.cloud_save.merge_only_additions', return_value=False), \
                 patch('mobileApp.cloud_save.remote_changed_since_base', return_value=True):
                response = self.client.post(reverse('save_project', args=['pdf', draft.pk]), json.dumps({}), content_type='application/json')
            self.assertEqual(response.status_code, 409)
            self.assertIn('Otro usuario', response.json()['error'])
            self.assertEqual(plan.markers.count(), 0)
            self.assertEqual(draft.markers.count(), 1)

    def test_button_details_uses_self_row_lock_for_postgresql_and_saves_maintenance_and_defects(self):
        import json
        from datetime import date
        from pathlib import Path
        import tempfile
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from django.urls import reverse
        from pypdf import PdfWriter
        from .models import ButtonCategory, PdfMarker, PdfPlan

        source_text = (Path(__file__).resolve().parent / 'button_views.py').read_text(encoding='utf-8')
        self.assertIn("PdfMarker.objects.select_for_update(of=('self',)).select_related('plan', 'category')", source_text)

        with tempfile.TemporaryDirectory(prefix='pwa-details-') as directory, override_settings(MEDIA_ROOT=directory):
            user = get_user_model().objects.create_superuser('pg_lock_admin', password='clave')
            self.client.force_login(user)
            pdf_stream = BytesIO()
            writer = PdfWriter()
            writer.add_blank_page(width=600, height=400)
            writer.write(pdf_stream)
            plan = PdfPlan.objects.create(
                name='plano.pdf', size=len(pdf_stream.getvalue()), pages=[{'width': 600, 'height': 400}],
                source=SimpleUploadedFile('plano.pdf', pdf_stream.getvalue(), content_type='application/pdf'),
                imported_by=user, auto_save=True,
            )
            cat = ButtonCategory.objects.create(name='Bombas PG', maintenance_required=False)
            marker = PdfMarker.objects.create(plan=plan, page=1, x=0.3, y=0.4, category=cat)
            today = date.today().isoformat()
            response = self.client.post(
                reverse('button_details', args=['pdf', marker.pk]),
                json.dumps({
                    'name': 'Bomba PG 01',
                    'maintenance': {'last_date': today, 'interval': 30, 'unit': 'days'},
                    'maintenance_defects': [{'key': 'Sello', 'value': 'Goteo', 'urgency': 5.0, 'recipient': ''}],
                }),
                content_type='application/json',
            )
            self.assertEqual(response.status_code, 200, response.content[:300])
            marker.refresh_from_db()
            self.assertEqual(marker.label, 'Bomba PG 01')
            self.assertEqual(marker.maintenance_interval, 30)
            self.assertEqual(len(marker.maintenance_defects), 1)

    def test_cloud_version_and_open_always_check_cloud_updates_with_mandatory_auto_save(self):
        from pathlib import Path
        import tempfile
        from unittest.mock import patch
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings
        from django.urls import reverse
        from pypdf import PdfWriter
        from .models import LivePlanState, PdfPlan, SavedProject

        with tempfile.TemporaryDirectory(prefix='pwa-cloud-check-') as directory, override_settings(MEDIA_ROOT=directory):
            user = get_user_model().objects.create_superuser('cloud_sync_admin', password='clave')
            self.client.force_login(user)
            pdf_stream = BytesIO()
            writer = PdfWriter()
            writer.add_blank_page(width=600, height=400)
            writer.write(pdf_stream)
            plan = PdfPlan.objects.create(
                name='nube.pdf', size=len(pdf_stream.getvalue()), pages=[{'width': 600, 'height': 400}],
                source=SimpleUploadedFile('nube.pdf', pdf_stream.getvalue(), content_type='application/pdf'),
                imported_by=user, cloud_origin='drive-pdf-1',
                cloud_workbook_version='drive-xls-1:2026-12-10T10:00:00Z',
                cloud_base_state={'drive_pair': ['k1', 'drive-pdf-1', '1', 'drive-xls-1', '2']},
                auto_save=True,
            )
            LivePlanState.objects.create(pdf_plan=plan, revision=1, archived_revision=1)
            SavedProject.objects.create(pdf_plan=plan, name='nube.pdf', content='', cloud_status='synced')
            remote_changed = {
                'id': 'drive-pdf-1', 'name': 'nube.pdf', 'date': '2026-12-10T11:00:00Z',
                'excelId': 'drive-xls-1', 'excelName': 'nube.xlsx', 'projectKey': 'k1',
                'pdfRevision': '1', 'excelRevision': '3',
            }
            with patch('mobileApp.cloud_projects.cloud_project_reference', return_value=remote_changed):
                ver = self.client.get(reverse('project_version', args=['pdf', plan.pk])).json()
                self.assertTrue(ver['remote'])
                self.assertTrue(ver['stale'])
                self.assertTrue(ver['auto_save'])
                self.assertIn('live_revision', ver)

            with (
                patch('mobileApp.cloud_projects.cloud_project_reference', return_value=remote_changed),
                patch('mobileApp.cloud_projects.open_cloud_project', return_value=(plan, '')) as mock_restore,
            ):
                opened = self.client.post(reverse('open_cloud_project', args=['drive-pdf-1']))
                self.assertEqual(opened.status_code, 200)
                mock_restore.assert_called_once()

    def test_frontend_removed_pending_sync_button_and_stale_modal_and_has_slow_banner(self):
        from pathlib import Path
        root = Path(__file__).resolve().parent
        index_html = (root / 'templates' / 'mobileApp' / 'index.html').read_text(encoding='utf-8')
        pwa_js = (root / 'static' / 'mobileApp' / 'pwa.js').read_text(encoding='utf-8')
        plan_versions_js = (root / 'static' / 'mobileApp' / 'plan-versions.js').read_text(encoding='utf-8')
        workflow_js = (root / 'static' / 'mobileApp' / 'project-workflow.js').read_text(encoding='utf-8')
        for forbidden in ('pwaSync', 'Sincronizar pendientes', 'btnPdfSavePlan', 'pdfAutoSaveWrap'):
            self.assertNotIn(forbidden, index_html)
            self.assertNotIn(forbidden, pwa_js)
        for forbidden in ('planUpdateDialog', 'Este plano está desactualizado', 'btnUpdateStalePlan'):
            self.assertNotIn(forbidden, plan_versions_js)
        for forbidden in ('fullscreenAutoSave', 'fullscreenSavePlan', 'fullscreenSaveMenu'):
            self.assertNotIn(forbidden, workflow_js)
        self.assertIn('Señal lenta: cargando plano de la nube', plan_versions_js)
        self.assertIn('Señal lenta: cargando plano de la nube', workflow_js)
