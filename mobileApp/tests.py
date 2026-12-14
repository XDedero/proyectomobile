import io
import tempfile

from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from openpyxl import Workbook


def plan_fixture(client, kind, upload):
    if kind != 'pdf':
        raise ValueError('Solo se admiten planos PDF.')
    return client.post(reverse('import_pdf'), {'file': upload})


def xlsx_file(name='mantenimiento.xlsx'):
    stream = io.BytesIO()
    workbook = Workbook()
    workbook.active.title = 'Motor'
    workbook.active.append(['Potencia (kW)', 'Fecha'])
    workbook.active.append([15, '2026-10-29'])
    workbook.save(stream)
    workbook.close()
    return SimpleUploadedFile(name, stream.getvalue())


class PlanWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser('test_admin', password='test-password')

    def setUp(self):
        self.client.force_login(self.user)
        directory = tempfile.TemporaryDirectory(prefix='pdf-test-')
        self.addCleanup(directory.cleanup)
        setting = override_settings(MEDIA_ROOT=directory.name)
        setting.enable()
        self.addCleanup(setting.disable)

    def test_dxf_upload_route_is_gone(self):
        response = self.client.post('/api/plans/import/', {'file': xlsx_file('plano.dxf')})
        self.assertEqual(response.status_code, 404)

    def test_plan_fixture_imports_pdf(self):
        from .test_pdf import pdf_upload

        response = plan_fixture(self.client, 'pdf', pdf_upload())
        self.assertEqual(response.status_code, 201, response.content[:500])

    def test_csrf_is_required_for_uploads(self):
        from .test_pdf import pdf_upload

        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        client.get(reverse('index'))
        self.assertEqual(client.post(reverse('import_pdf'), {'file': pdf_upload()}).status_code, 403)
        token = client.cookies['csrftoken'].value
        response = client.post(reverse('import_pdf'), {'file': pdf_upload()}, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 201)
