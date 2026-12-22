"""Plan deletion permission delegation, permanent deletion, and clean re-import tests."""
from datetime import date, timedelta
import json
import tempfile
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import cloud_projects
from .models import (
    DefectRepair, DeletedPlanRecord, LatestMaintenance, LivePlanState, MaintenanceNotification,
    PdfMarker, PdfPlan, PlanEditGrant, PlanWorkbookSheet, ProjectSyncReceipt, SavedProject,
    UserProfile, WorkbookDocument,
)
from .test_pdf import pdf_upload
from .tests import plan_fixture


@override_settings(PASSWORD_HASHERS=['django.contrib.auth.hashers.MD5PasswordHasher'])
class DeletePlanPermissionsAndPermanentDeletionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.primary = User.objects.create_superuser('dp_primary', password='Test-password!')
        cls.admin = User.objects.create_superuser('dp_admin', password='Test-password!')
        cls.worker = User.objects.create_user('dp_worker', password='Test-password!')
        cls.viewer = User.objects.create_user('dp_viewer', password='Test-password!')
        UserProfile.objects.create(user=cls.primary, rut='12345678-5', role='administrator', is_primary_administrator=True)
        UserProfile.objects.create(user=cls.admin, rut='11111111-1', role='administrator')
        UserProfile.objects.create(user=cls.worker, rut='22222222-2', role='worker')
        UserProfile.objects.create(user=cls.viewer, rut='33333333-3', role='viewer')

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix='delete-perms-')
        self.addCleanup(directory.cleanup)
        setting = override_settings(MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)

    def post(self, client, url, data=None):
        return client.post(url, json.dumps(data or {}), content_type='application/json')

    def as_user(self, user):
        client = Client()
        client.force_login(user)
        return client

    def create_plan(self, user):
        client = self.as_user(user)
        response = plan_fixture(client, 'pdf', pdf_upload())
        self.assertEqual(response.status_code, 201, response.content[:400])
        return client, response.json()

    def test_only_primary_admin_can_delete_by_default_and_delegate_toggle(self):
        primary_c, primary_plan = self.create_plan(self.primary)
        admin_c, admin_plan = self.create_plan(self.admin)
        worker_c, worker_plan = self.create_plan(self.worker)
        viewer_c = self.as_user(self.viewer)

        # Default state: regular admin, worker, and viewer cannot delete ANY plan (not even their own).
        for actor_c, plans in (
            (admin_c, (primary_plan, admin_plan, worker_plan)),
            (worker_c, (primary_plan, admin_plan, worker_plan)),
            (viewer_c, (primary_plan, admin_plan, worker_plan)),
        ):
            self.assertFalse(actor_c.get(reverse('saved_projects')).json()['can_delete_plans'])
            for target in plans:
                detail = actor_c.get(target['detail_url'])
                if detail.status_code == 200:
                    self.assertFalse(detail.json()['permissions']['can_delete_plan'])
                    self.assertFalse(detail.json()['permissions']['can_delete_pdf_plan'])
                self.assertEqual(self.post(actor_c, target['delete_url']).status_code, 403)

        # Cloud deletion is also denied by default for regular admin and worker.
        pair = {'id': 'cloud_perm_pdf', 'excelId': 'cloud_perm_xlsx', 'name': 'Cloud.pdf', 'projectKey': primary_plan['cloud_key']}
        with patch.object(cloud_projects, 'list_cloud_projects', return_value=[pair]), patch.object(cloud_projects, 'drive_command') as drive:
            self.assertEqual(self.post(admin_c, reverse('delete_cloud_project', args=['cloud_perm_pdf'])).status_code, 403)
            self.assertEqual(self.post(worker_c, reverse('delete_cloud_project', args=['cloud_perm_pdf'])).status_code, 403)
            drive.assert_not_called()

        # Regular admin cannot grant can_delete_plans to self or anyone else.
        manage_url = reverse('manage_user')
        self.assertEqual(self.post(admin_c, manage_url, {'id': self.admin.pk, 'can_delete_plans': True}).status_code, 403)
        self.assertEqual(self.post(admin_c, manage_url, {'id': self.worker.pk, 'can_delete_plans': True}).status_code, 403)

        # Primary admin cannot revoke their own delete permission.
        self.assertEqual(self.post(primary_c, manage_url, {'id': self.primary.pk, 'can_delete_plans': False}).status_code, 400)

        # Primary admin grants can_delete_plans to worker (without requiring re-login).
        granted = self.post(primary_c, manage_url, {'id': self.worker.pk, 'can_delete_plans': True})
        self.assertEqual(granted.status_code, 200, granted.content)
        self.assertFalse(granted.json()['requires_login'])
        self.assertTrue(granted.json()['user']['can_delete_plans'])
        self.assertTrue(worker_c.get(reverse('saved_projects')).json()['can_delete_plans'])
        self.assertTrue(worker_c.get(admin_plan['detail_url']).json()['permissions']['can_delete_plan'])

        # Worker can now delete even a plan owned by primary admin.
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.post(worker_c, primary_plan['delete_url']).status_code, 200)
        self.assertFalse(PdfPlan.objects.filter(pk=primary_plan['id']).exists())

        # Granting regular admin enables cloud and local delete; revoking immediately blocks again.
        self.assertEqual(self.post(primary_c, manage_url, {'id': self.admin.pk, 'can_delete_plans': True}).status_code, 200)
        self.assertTrue(admin_c.get(reverse('saved_projects')).json()['can_delete_plans'])
        with (
            patch.object(cloud_projects, 'list_cloud_projects', return_value=[{**pair, 'projectKey': admin_plan['cloud_key']}]),
            patch.object(cloud_projects, 'drive_command') as drive,
            patch.object(cloud_projects, 'supabase_query', return_value={'rows': []}),
        ):
            self.assertEqual(self.post(admin_c, reverse('delete_cloud_project', args=['cloud_perm_pdf'])).status_code, 200)
            drive.assert_called_once_with('--delete-project', '--drive-id', 'cloud_perm_pdf', '--excel-id', 'cloud_perm_xlsx')

        self.assertEqual(self.post(primary_c, manage_url, {'id': self.admin.pk, 'can_delete_plans': False}).status_code, 200)
        self.assertFalse(admin_c.get(reverse('saved_projects')).json()['can_delete_plans'])
        self.assertEqual(self.post(admin_c, worker_plan['delete_url']).status_code, 403)

    def test_permanent_deletion_leaves_no_records_or_files_and_reimport_succeeds(self):
        primary_c, plan = self.create_plan(self.primary)
        sector_id = str(uuid4())
        sector = {
            'id': sector_id, 'name': 'Zona A', 'page': 1, 'shape': 'rectangle',
            'color': '#22c55e', 'x': 120, 'y': 120, 'width': 80, 'height': 60, 'rotation': 0,
        }
        self.assertEqual(self.post(primary_c, plan['sectors_url'], {'action': 'save', 'sector': sector}).status_code, 200)
        marker_resp = self.post(primary_c, plan['markers_url'], {
            'page': 1, 'x': 0.3, 'y': 0.4, 'label': 'Motor Principal',
            'maintenance': {'last_date': (date.today() - timedelta(days=10)).isoformat(), 'interval': 5, 'unit': 'days'},
        })
        self.assertEqual(marker_resp.status_code, 201, marker_resp.content)
        self.assertEqual(self.post(primary_c, plan['permissions_url'], {
            'grants': [{'user_id': self.worker.pk, 'level': 'full'}],
        }).status_code, 200)
        self.assertEqual(self.post(primary_c, plan['save_project_url']).status_code, 200)

        plan_obj = PdfPlan.objects.get(pk=plan['id'])
        marker_obj = plan_obj.markers.get()
        wb_id = plan_obj.workbook_id
        wb_ref = WorkbookDocument.objects.filter(pk=wb_id).values_list('content', flat=True).first()
        saved_ref = SavedProject.objects.filter(pdf_plan=plan_obj).values_list('content', flat=True).first()
        source_name = plan_obj.source.name
        source_storage = plan_obj.source.storage
        cloud_key = plan_obj.cloud_key
        mkey = marker_obj.maintenance_key

        ProjectSyncReceipt.objects.create(user=self.primary, token=uuid4(), kind='pdf', plan_id=plan_obj.pk)
        LatestMaintenance.objects.create(maintenance_key=mkey, title='Anterior', performed_on=timezone.localdate())
        repair = DefectRepair.objects.create(
            id=uuid4(), maintenance_key=mkey, plan_key=cloud_key, plan_name=plan_obj.name,
            button_name='Motor Principal', piece='Sello', defect='Fuga',
            assigned_by=self.primary, assignee=self.worker, assigner_name='Primary', assignee_name='Worker',
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.ALERT, recipient=self.worker, responsible=self.worker,
            maintenance_key=mkey, day=timezone.localdate(), plan_name=plan_obj.name, button_name='Motor Principal',
        )
        MaintenanceNotification.objects.create(
            kind=MaintenanceNotification.Kind.REPAIR, recipient=self.worker, repair=repair,
            maintenance_key=mkey, day=timezone.localdate(), plan_name=plan_obj.name, button_name='Motor Principal',
        )

        # Export .planproj BEFORE deleting.
        exported_resp = primary_c.get(plan['export_project_url'])
        self.assertEqual(exported_resp.status_code, 200)
        exported_bytes = b''.join(exported_resp.streaming_content)

        # Delete permanently.
        with self.captureOnCommitCallbacks(execute=True):
            deleted = self.post(primary_c, plan['delete_url'])
        self.assertEqual(deleted.status_code, 200, deleted.content)

        self.assertFalse(PdfPlan.objects.filter(pk=plan['id']).exists())
        self.assertFalse(PdfMarker.objects.filter(pk=marker_obj.pk).exists())
        self.assertFalse(SavedProject.objects.filter(pdf_plan_id=plan['id']).exists())
        self.assertFalse(LivePlanState.objects.filter(pdf_plan_id=plan['id']).exists())
        self.assertFalse(PlanEditGrant.objects.filter(cloud_key=cloud_key).exists())
        self.assertFalse(ProjectSyncReceipt.objects.filter(kind='pdf', plan_id=plan['id']).exists())
        self.assertFalse(DeletedPlanRecord.objects.exists())
        self.assertFalse(WorkbookDocument.objects.filter(pk=wb_id).exists())
        self.assertFalse(PlanWorkbookSheet.objects.filter(workbook_id=wb_id).exists())
        self.assertFalse(LatestMaintenance.objects.filter(pk=mkey).exists())
        self.assertFalse(DefectRepair.objects.filter(pk=repair.pk).exists())
        self.assertFalse(MaintenanceNotification.objects.filter(maintenance_key=mkey).exists())
        self.assertFalse(source_storage.exists(source_name))
        if saved_ref:
            self.assertFalse(default_storage.exists(saved_ref))
        if wb_ref:
            self.assertFalse(default_storage.exists(wb_ref))

        # Re-importing BOTH the exported .planproj and a raw .pdf succeeds cleanly with new cloud_keys.
        reimported_proj = primary_c.post(reverse('upload_project'), {
            'file': SimpleUploadedFile('exportado.planproj', exported_bytes),
        })
        self.assertEqual(reimported_proj.status_code, 201, reimported_proj.content[:400])
        new_proj = reimported_proj.json()['plan']
        self.assertNotEqual(new_proj['cloud_key'], cloud_key)
        self.assertEqual(len(new_proj['sectors']), 1)
        self.assertEqual(new_proj['markers'][0]['label'], 'Motor Principal')

        reimported_pdf = plan_fixture(primary_c, 'pdf', pdf_upload())
        self.assertEqual(reimported_pdf.status_code, 201, reimported_pdf.content[:400])
        self.assertNotEqual(reimported_pdf.json()['cloud_key'], cloud_key)
