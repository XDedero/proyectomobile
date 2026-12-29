import json
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from django.conf import settings
from django.contrib.auth import login as django_login, logout as django_logout
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.shortcuts import render
from django.middleware.csrf import get_token
from django.urls import reverse
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .access import capabilities


@ensure_csrf_cookie
@never_cache
def index(request):
    # A fresh page must not load cached scripts from an older interface whose
    # controls differ from those expected by the current drawing workflows.
    from .pwa import asset_version
    from .company_brand import brand_context, product_brand
    from .tenant_runtime import workspace
    version = asset_version()
    product = product_brand(version)
    company = workspace.get()
    user = getattr(request, 'user', None)
    brand = (company.brand if company else brand_context()) if user and user.is_authenticated and user.is_active else product
    return render(request, 'mobileApp/index.html', {'asset_version': version, 'product_appearance': product, **brand})


def session_data(request):
    user = request.user
    from .accounts import application_role
    from .company_access import current_account
    from .tenant_runtime import offline_user_id, workspace
    from .company_brand import brand_context, product_brand
    from .pwa import asset_version
    company = workspace.get()
    signed_in = user.is_authenticated and user.is_active
    appearance = (company.brand if company else brand_context()) if signed_in else product_brand(asset_version())
    profile = getattr(user, 'app_profile', None) if signed_in else None
    return {
        'user': {
            'id': offline_user_id(request), 'username': user.get_username(),
            'display_name': user.get_full_name() or user.get_username(),
            'company_id': company.company_id if company else None,
            'appearance': appearance,
            'role': application_role(user),
            'primary_administrator': bool(profile and profile.is_primary_administrator),
            'rut': profile.rut if profile else '',
            'permissions': capabilities(user),
        } if signed_in else None,
        'csrf_token': get_token(request),
        'appearance': appearance,
        'company_url': reverse('company_home') if current_account(request) else None,
    }


@require_GET
@ensure_csrf_cookie
@never_cache
def auth_session(request):
    return JsonResponse(session_data(request))


@require_POST
@never_cache
def auth_login(request):
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeError):
        return JsonResponse({'error': 'Solicitud de acceso no válida.'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Ingrese su RUT y contraseña.'}, status=400)
    identifier = data.get('rut', data.get('username'))
    password = data.get('password')
    if not isinstance(identifier, str) or not identifier.strip() or not isinstance(password, str):
        return JsonResponse({'error': 'Ingrese su RUT y contraseña.'}, status=400)
    from .accounts import local_user_for_rut, normalize_rut
    from . import shared_accounts
    from .cloud_projects import CloudUnavailable
    try:
        rut = normalize_rut(identifier)
    except ValidationError:
        return JsonResponse({'error': 'Ingrese un RUT válido con su dígito verificador.'}, status=401)
    local_user = local_user_for_rut(rut)
    local_profile = getattr(local_user, 'app_profile', None)
    if local_user is None:
        from .company_access import sign_in
        if sign_in(request, rut, password):
            return JsonResponse(session_data(request))
    # Legacy accounts, including the primary admin, have local credentials.
    # Only shared or unknown identities need a cloud refresh before authentication.
    if shared_accounts.enabled() and (local_user is None or (local_profile and local_profile.cloud_id)):
        try:
            local_user = shared_accounts.sync_login(rut)
        except (CloudUnavailable, ValidationError) as exc:
            return JsonResponse({'error': str(exc)}, status=503)
    if local_user is None:
        return JsonResponse({'error': 'RUT o contraseña incorrectos, o cuenta inactiva.'}, status=401)
    form = AuthenticationForm(request, data={'username': local_user.username, 'password': password})
    if not form.is_valid():
        return JsonResponse({'error': 'RUT o contraseña incorrectos, o cuenta inactiva.'}, status=401)
    from .tenant_runtime import legacy_workspace_disabled
    if legacy_workspace_disabled():
        return JsonResponse({'error': 'La empresa asociada a esta cuenta ya no está disponible.'}, status=403)
    from .company_access import SESSION_KEY
    request.session.pop(SESSION_KEY, None)
    django_login(request, form.get_user())
    return JsonResponse(session_data(request))


@require_POST
@never_cache
def auth_logout(request):
    if request.session.session_key:
        from .models import DevicePushSubscription
        DevicePushSubscription.objects.filter(session_key=request.session.session_key).delete()
    django_logout(request)
    return JsonResponse(session_data(request))


def validate_excel(upload, *, max_bytes=None, fast=False):
    if Path(upload.name).suffix.lower() != '.xlsx':
        raise ValidationError('Solo se admiten archivos Excel .xlsx.')
    if not upload.size or upload.size > (max_bytes or settings.PLAN_UPLOAD_MAX_BYTES):
        raise ValidationError('El Excel debe tener contenido y pesar como máximo 20 MB.')
    try:
        with ZipFile(upload) as archive:
            entries = archive.infolist()
            if len(entries) > (50000 if max_bytes else 5000) or sum(item.file_size for item in entries) > (250 if max_bytes else 100) * 1024 * 1024:
                raise ValidationError('El contenido descomprimido del Excel es demasiado grande.')
            if any(item.filename.lower().endswith('vbaproject.bin') for item in entries):
                raise ValidationError('Seleccione un libro .xlsx sin macros.')
            root = ElementTree.fromstring(archive.read('xl/workbook.xml'))
            names = [item.get('name', '') for item in root.findall('{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheets/{http://schemas.openxmlformats.org/spreadsheetml/2006/main}sheet')]
            if not names or any(not name or len(name) > 31 for name in names) or len({name.casefold() for name in names}) != len(names):
                raise ValidationError('El Excel debe tener nombres de hoja únicos, de hasta 31 caracteres.')
            content_types = archive.read('[Content_Types].xml')
            if b'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml' not in content_types:
                raise ValidationError('El archivo debe ser un libro Excel .xlsx.')
            if fast:
                return names
        upload.seek(0)
        from .workbook_service import load_document
        workbook = load_document(upload.read(), read_only=True, data_only=True)
        try:
            sheets = workbook.sheetnames
            if not sheets:
                raise ValidationError('El Excel debe contener al menos una hoja.')
        finally:
            workbook.close()
        return sheets
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError('El archivo no es un libro Excel .xlsx válido.') from exc
    finally:
        upload.seek(0)
