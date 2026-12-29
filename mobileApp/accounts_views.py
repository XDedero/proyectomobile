"""Administrator-managed accounts and personal password changes."""
import re
from uuid import uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, update_session_auth_hash
from django.contrib.auth.hashers import make_password
from django.contrib.auth.models import Permission
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from .accounts import (application_role, can_edit_user, invalidate_sessions, invalidate_user_sessions, is_primary_administrator,
                       next_test_rut, normalize_rut, rut_in_use, user_data, validate_account_password, validate_name)
from .access import is_administrator
from .management_views import administrators_only
from .models import Company, CompanyAccount, CompanyAdminSetup, CompanyAudit, RELONCAVI_COMPANY_ID, UserProfile
from .pdf_views import error_response, json_body
from .cloud_projects import CloudUnavailable


def record_id(data):
    value = data.get('id')
    if type(value) is not int or value <= 0:
        raise ValidationError('Seleccione un registro válido.')
    return value


def account_input(data):
    can_delete_plans = data.get('can_delete_plans', False)
    if type(can_delete_plans) is not bool:
        raise ValidationError('El permiso para eliminar planos no es válido.')
    values = {
        'first_name': validate_name(data.get('first_name'), 'nombre'),
        'last_name': validate_name(data.get('last_name'), 'apellido'),
        'rut': normalize_rut(data.get('rut')),
        'role': data.get('role'),
        'can_delete_plans': can_delete_plans,
    }
    if values['role'] not in UserProfile.Role.values:
        raise ValidationError('Seleccione un rol válido para la cuenta.')
    validate_account_password(data.get('password'), rut=values['rut'],
                              first_name=values['first_name'], last_name=values['last_name'])
    return {**values, 'password_hash': make_password(data['password'])}


@transaction.atomic
def save_account(values, *, company_owner=None):
    from . import shared_accounts

    # Every company shares the RUT namespace, including the legacy workspace.
    Company.objects.select_for_update().get(pk=RELONCAVI_COMPANY_ID)
    rut = values['rut']
    if rut_in_use(rut):
        raise ValidationError('Ya existe un usuario con ese RUT.')
    if company_owner is not None:
        if not CompanyAdminSetup.objects.select_for_update().filter(pk=company_owner.pk).exists():
            raise ValidationError('El administrador principal de la empresa cambió.')
        if settings.APP_SHARED_ACCOUNTS and shared_accounts.account_rut_exists(rut):
            raise ValidationError('Ya existe un usuario con ese RUT.')
        account = CompanyAccount.objects.create(company_id=company_owner.company_id, **values)
        CompanyAudit.objects.create(company_id=company_owner.company_id, company_code=company_owner.company_id,
                                    actor=company_owner.rut, action='usuario_creado')
        from .company_access import company_user_data
        return company_user_data(account)
    if shared_accounts.enabled():
        account_values = dict(values)
        can_delete_plans = account_values.pop('can_delete_plans', False)
        user = shared_accounts.create_account(**account_values)
        if can_delete_plans:
            profile = user.app_profile
            profile.can_delete_plans = True
            profile.save(update_fields=['can_delete_plans'])
        return user_data(user)

    administrator = values['role'] == UserProfile.Role.ADMINISTRATOR
    user = get_user_model().objects.create(
        username=f'cuenta_{uuid4().hex}', first_name=values['first_name'], last_name=values['last_name'],
        password=values['password_hash'], is_staff=administrator,
    )
    UserProfile.objects.create(
        user=user, rut=rut, role=values['role'], can_delete_plans=values.get('can_delete_plans', False),
    )
    if administrator:
        user.user_permissions.add(Permission.objects.get(
            content_type__app_label='mobileApp', codename='administer_application',
        ))
    return user_data(user)


def create_user(request, data):
    if not is_primary_administrator(request.user):
        return error_response('Solo el administrador principal puede crear usuarios.', 403)
    company_account = getattr(request, 'company_account', None)
    values = account_input(data)
    if company_account is not None:
        if not isinstance(company_account, CompanyAdminSetup):
            return error_response('Solo el administrador principal puede crear usuarios.', 403)
        from .tenant_runtime import using_schema
        with using_schema(settings.PLANOS_DATABASE_SCHEMA):
            account = save_account(values, company_owner=company_account)
    else:
        account = save_account(values)
    return JsonResponse({'user': account, 'message': 'Usuario creado. Ya puede iniciar sesión con su RUT.'}, status=201)


def ensure_other_administrator(user):
    """Lock account rows so two administrators cannot remove each other concurrently."""
    others = get_user_model().objects.select_for_update().filter(is_active=True).exclude(pk=user.pk)
    if not any(is_administrator(other) for other in others):
        raise ValidationError('Debe conservarse al menos un administrador activo.')


@transaction.atomic
def manage_company_member(request, owner, action, data):
    from . import shared_accounts
    from .company_access import SESSION_KEY, company_user_data
    from .tenant_runtime import using_schema, workspace_user

    if not isinstance(owner, CompanyAdminSetup) or not is_primary_administrator(request.user):
        return error_response('Solo el administrador principal puede modificar o eliminar a otros usuarios.', 403)
    value = data.get('id')
    identifier = re.fullmatch(r'member:([1-9][0-9]{0,18})', value) if isinstance(value, str) else None
    if identifier is None:
        raise ValidationError('Seleccione un empleado válido de su empresa.')
    with using_schema(settings.PLANOS_DATABASE_SCHEMA), transaction.atomic():
        Company.objects.select_for_update().get(pk=RELONCAVI_COMPANY_ID)
        owner = get_object_or_404(CompanyAdminSetup.objects.select_for_update(), pk=owner.pk)
        member = get_object_or_404(
            CompanyAccount.objects.select_for_update(), pk=int(identifier[1]), company_id=owner.company_id,
        )
        member_pk = member.pk
        if action == 'delete':
            member.delete()
        else:
            for field, label in (('first_name', 'nombre'), ('last_name', 'apellido')):
                if field in data and data[field] != getattr(member, field):
                    setattr(member, field, validate_name(data[field], label))
            rut = normalize_rut(data.get('rut', member.rut))
            if rut != member.rut and (rut_in_use(rut) or (settings.APP_SHARED_ACCOUNTS and shared_accounts.account_rut_exists(rut))):
                raise ValidationError('Ya existe un usuario con ese RUT.')
            role = data.get('role', member.role)
            if role not in UserProfile.Role.values:
                raise ValidationError('Seleccione un rol válido para la cuenta.')
            if 'can_delete_plans' in data:
                if type(data['can_delete_plans']) is not bool:
                    raise ValidationError('El permiso para eliminar planos no es válido.')
                member.can_delete_plans = data['can_delete_plans']
            requires_login = role != member.role or rut != member.rut or 'password' in data
            member.rut, member.role = rut, role
            if 'password' in data:
                validate_account_password(data['password'], rut=rut, first_name=member.first_name, last_name=member.last_name)
                member.password_hash = make_password(data['password'])
            member.save(update_fields=['first_name', 'last_name', 'rut', 'role', 'password_hash', 'can_delete_plans'])
            if requires_login:
                def member_session(session):
                    entry = session.get(SESSION_KEY, {})
                    return not entry.get('administrator') and entry.get('id') == str(member_pk)
                invalidate_sessions(member_session)
        CompanyAudit.objects.create(company_id=owner.company_id, company_code=owner.company_id, actor=owner.rut,
                                    action='usuario_eliminado' if action == 'delete' else 'usuario_actualizado')

    mirror = get_user_model().objects.filter(username=f'company_member_{member_pk}')
    if action == 'delete':
        # Keep the workspace user ID for existing plans and release the RUT for future accounts.
        UserProfile.objects.filter(user__in=mirror).delete()
        mirror.update(is_active=False)
        return JsonResponse({'deleted': True})
    if mirror.exists():
        workspace_user(member)
        UserProfile.objects.filter(user__in=mirror).update(can_delete_plans=member.can_delete_plans)
    return JsonResponse({
        'user': company_user_data(member, can_manage_members=True),
        'requires_login': requires_login,
        'message': 'Cambios guardados. El usuario debe volver a iniciar sesión.' if requires_login else 'Usuario actualizado.',
    })


@require_POST
@administrators_only
def manage_user(request):
    try:
        data = json_body(request)
        action = data.get('action', 'update')
        if action == 'create':
            return create_user(request, data)
        if action not in ('update', 'delete'):
            raise ValidationError('La acción de usuario no es válida.')
        company_account = getattr(request, 'company_account', None)
        if company_account is not None:
            return manage_company_member(request, company_account, action, data)
        with transaction.atomic():
            user = get_object_or_404(get_user_model().objects.select_for_update(), pk=record_id(data))
            if not can_edit_user(request.user, user):
                return error_response('Solo el administrador principal puede modificar o eliminar a otros usuarios.', 403)
            previous_role = application_role(user)
            if action == 'delete':
                if user.pk == request.user.pk:
                    raise ValidationError('No puede eliminar su propia cuenta.')
                if previous_role == 'administrator':
                    ensure_other_administrator(user)
                from . import shared_accounts
                profile = getattr(user, 'app_profile', None)
                if shared_accounts.enabled() and profile and profile.cloud_id:
                    shared_accounts.update_account(user, profile, delete=True)
                invalidate_user_sessions(user.pk)
                user.delete()
                return JsonResponse({'deleted': True})
            if not user.is_active:
                raise ValidationError('Esta cuenta está desactivada y no se puede editar.')
            profile = getattr(user, 'app_profile', None)
            if profile is None:
                profile = UserProfile(user=user, rut=next_test_rut(), rut_is_test=True, role=previous_role)
            first_name, last_name = user.first_name, user.last_name
            if 'first_name' in data and data['first_name'] != first_name:
                first_name = validate_name(data['first_name'], 'nombre')
            if 'last_name' in data and data['last_name'] != last_name:
                last_name = validate_name(data['last_name'], 'apellido')
            rut = normalize_rut(data.get('rut', profile.rut))
            role = data.get('role', profile.role)
            if role not in UserProfile.Role.values:
                raise ValidationError('Seleccione un rol válido.')
            if profile.is_primary_administrator and role != 'administrator':
                raise ValidationError('El administrador principal debe conservar su rol de administrador.')
            if 'can_delete_plans' in data:
                if not is_primary_administrator(request.user):
                    return error_response('Solo el administrador principal puede otorgar o quitar el permiso para eliminar planos.', 403)
                if type(data['can_delete_plans']) is not bool:
                    raise ValidationError('El permiso para eliminar planos no es válido.')
                if profile.is_primary_administrator and not data['can_delete_plans']:
                    raise ValidationError('El administrador principal siempre conserva el permiso para eliminar planos.')
                profile.can_delete_plans = data['can_delete_plans']
            if rut_in_use(rut, exclude_user=user.pk):
                raise ValidationError('Ya existe un usuario con ese RUT.')
            from . import shared_accounts
            if rut != profile.rut and shared_accounts.enabled() and shared_accounts.account_rut_exists(rut):
                raise ValidationError('Ya existe un usuario con ese RUT.')
            if previous_role == 'administrator' and role != 'administrator':
                ensure_other_administrator(user)
            user.first_name, user.last_name = first_name, last_name
            # Ownership in saved and cloud plans uses this stable username.
            # The public login resolves the editable RUT through the profile.
            if rut != profile.rut:
                profile.rut_is_test = False
            profile.rut, profile.role = rut, role
            changed_role = previous_role != role
            if changed_role:
                user.is_staff = role == 'administrator'
                if role != 'administrator':
                    user.is_superuser = False
            password = data.get('password')
            if password is not None:
                if not isinstance(password, str) or len(password) > 256:
                    raise ValidationError('Ingrese una contraseña válida de hasta 256 caracteres.')
                validate_password(password, user=user)
                user.set_password(password)
            user.save()
            profile.full_clean()
            if shared_accounts.enabled() and profile.cloud_id:
                shared_accounts.update_account(user, profile)
            profile.save()
            if changed_role:
                permission = Permission.objects.get(content_type__app_label='mobileApp', codename='administer_application')
                if role == 'administrator':
                    user.user_permissions.add(permission)
                else:
                    user.user_permissions.remove(permission)
                if role == 'viewer':
                    from .maintenance_alerts import ACTION_KINDS, touch_inboxes
                    from .models import MaintenanceNotification
                    MaintenanceNotification.objects.filter(
                        recipient=user, kind__in=ACTION_KINDS, button_deleted=False,
                    ).delete()
                    touch_inboxes([user.pk])
            if changed_role or password is not None:
                invalidate_user_sessions(user.pk)
        return JsonResponse({'user': user_data(user), 'requires_login': changed_role or password is not None,
                             'message': 'Cambios guardados. El usuario debe volver a iniciar sesión.' if changed_role or password is not None else 'Usuario actualizado.'})
    except CloudUnavailable as exc:
        return error_response(exc, 503)
    except (ValidationError, IntegrityError) as exc:
        return error_response(exc if isinstance(exc, ValidationError) else 'Ya existe un usuario con ese RUT.')


@transaction.atomic
def change_local_password(request, old_password, new_password):
    from . import shared_accounts

    user = get_user_model().objects.select_for_update().filter(pk=request.user.pk, is_active=True).first()
    if user is None or not user.check_password(old_password):
        raise ValidationError('La contraseña actual es incorrecta.')
    profile = getattr(user, 'app_profile', None)
    validate_account_password(new_password, rut=profile.rut if profile else user.username,
                              first_name=user.first_name, last_name=user.last_name)
    user.set_password(new_password)
    if shared_accounts.enabled() and profile and profile.cloud_id:
        shared_accounts.update_account(user, profile)
        profile.save(update_fields=['cloud_revision'])
    user.save(update_fields=['password'])
    update_session_auth_hash(request, user)


@require_http_methods(['GET', 'POST'])
@never_cache
@sensitive_post_parameters('current_password', 'new_password', 'confirm_password')
def change_password(request):
    if not request.user.is_authenticated or not request.user.is_active:
        return redirect('index')
    from .company_brand import brand_context
    from .pwa import asset_version
    from .tenant_runtime import using_schema, workspace

    errors = []
    status = 200
    if request.method == 'POST':
        old_password = request.POST.get('current_password', '')
        new_password = request.POST.get('new_password', '')
        try:
            if not old_password or len(old_password) > 256:
                raise ValidationError('Ingrese la contraseña actual.')
            if new_password != request.POST.get('confirm_password'):
                raise ValidationError('Las contraseñas nuevas no coinciden.')
            company_account = getattr(request, 'company_account', None)
            if company_account is not None:
                from .company_access import change_password as change_company_password
                with using_schema(settings.PLANOS_DATABASE_SCHEMA):
                    change_company_password(request, company_account, old_password, new_password)
            else:
                change_local_password(request, old_password, new_password)
            messages.success(request, 'Contraseña actualizada.')
            return redirect('change_password')
        except ValidationError as exc:
            errors, status = exc.messages, 400
        except CloudUnavailable as exc:
            errors, status = [str(exc)], 503
    company = workspace.get()
    return render(request, 'mobileApp/change_password.html', {
        'errors': errors, 'asset_version': asset_version(),
        **(company.brand if company else brand_context()),
    }, status=status)
