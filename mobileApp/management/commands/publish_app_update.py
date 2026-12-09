from django.conf import settings
from django.core.management.base import BaseCommand

from mobileApp.app_updates import publish_release
from mobileApp.company_access import usable_companies
from mobileApp.models import Company, CompanyAccount, CompanyAdminSetup, RELONCAVI_COMPANY_ID
from mobileApp.tenant_runtime import schema_name, using_schema, workspace_is_ready


class Command(BaseCommand):
    help = 'Notify active users about the deployed application and database version.'

    def handle(self, *args, **options):
        archived = settings.PLANOS_CLOUD_MODE and Company.objects.filter(
            pk=RELONCAVI_COMPANY_ID, status=Company.Status.ARCHIVED,
        ).exists()
        count = 0 if archived else publish_release()
        if settings.PLANOS_CLOUD_MODE:
            companies = usable_companies().exclude(pk=RELONCAVI_COMPANY_ID)
            for company_id in companies.values_list('pk', flat=True):
                schema = schema_name(company_id)
                if not workspace_is_ready(schema):
                    continue
                accounts = [
                    *CompanyAdminSetup.objects.filter(company_id=company_id),
                    *CompanyAccount.objects.filter(company_id=company_id),
                ]
                with using_schema(schema):
                    count += publish_release(company_accounts=accounts)
        self.stdout.write(f'Notificaciones de actualización creadas: {count}.')
