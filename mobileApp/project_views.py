"""A common saved-plan library, plan-level motor lists and portable projects."""

from concurrent.futures import ThreadPoolExecutor
from copy import copy
import csv
from io import BytesIO, StringIO
from pathlib import Path
import sys
from time import perf_counter
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import FileResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST
from openpyxl import load_workbook

from .access import api_permissions, capabilities, can_access_plan, can_delete_plan, is_administrator, user_can_delete_plans
from .authorization import plan_owner_username
from .models import PdfPlan, ProjectSyncReceipt, SavedProject, WorkbookDocument
from .pdf_views import error_response, json_body, pdf_data, unavailable_workbook, uploaded_document, workbook_data
from .project_service import export_project, import_project, plan_model
from .workbook_service import positive_integer, formatted_value


def get_plan(kind, plan_id):
    try:
        return get_object_or_404(plan_model(kind), pk=plan_id)
    except ValidationError:
        from django.http import Http404
        raise Http404


def plan_listing(queryset):
    return queryset.select_related('workbook', 'saved_project', 'imported_by').defer(
        'saved_project__content', 'saved_project__cloud_receipt',
    ).prefetch_related('workbook__plan_sheets')


def project_plan_data(kind, plan, document, *, detail=True):
    from .display_settings import clean_display
    from .plan_workbook import workspace_data
    original = plan.draft_of if plan.draft_of_id else plan
    username = plan_owner_username(original)
    owner_name = username
    if username:
        owner = original.imported_by
        if not owner or owner.get_username() != username:
            owner = get_user_model().objects.filter(username=username).first()
        if owner:
            owner_name = owner.get_full_name() or username
    try:
        saved = original.saved_project
    except SavedProject.DoesNotExist:
        saved = None
    return {
        'owner_name': owner_name,
        'auto_save': bool(original.auto_save),
        'auto_save_url': reverse('plan_auto_save', args=[kind, plan.pk]),
        'live_changes_url': reverse('live_plan_changes', args=[kind, original.pk]),
        'sectors': plan.sectors,
        'sectors_url': reverse('plan_sectors', args=[kind, plan.pk]),
        'display_settings': clean_display(plan.display_settings),
        'display_url': reverse('project_display', args=[kind, plan.pk]),
        'kind': kind, 'saved_at': saved.saved_at.isoformat() if saved else None,
        'is_draft': bool(plan.draft_of_id),
        'draft_version': plan.draft_version if plan.draft_of_id else None,
        'has_pending_changes': plan.draft_dirty,
        'draft_stale': bool(plan.draft_of_id and plan.draft_version != (saved.saved_at.isoformat() if saved else '')),
        'original_plan_id': original.pk,
        'published_detail_url': reverse('detail_pdf', args=[original.pk]),
        'draft_url': reverse('edit_plan_draft', args=[kind, original.pk]),
        'permissions_url': reverse('plan_edit_permissions', args=[kind, original.pk]),
        'delete_url': reverse('delete_pdf_plan', args=[original.pk]),
        'project_version': saved.saved_at.isoformat() if saved else '',
        'cloud_status': saved.cloud_status if saved else 'local',
        'cloud_error': public_cloud_error(saved.cloud_error) if saved else '',
        'cloud_stage': saved.cloud_stage if saved else 'local',
        'cloud_progress': saved.cloud_progress if saved else 0,
        'version_url': reverse('project_version', args=[kind, plan.pk]),
        'refresh_url': reverse('refresh_project', args=[kind, plan.pk]),
        'cloud_key': original.cloud_key,
        'cloud_origin': getattr(plan, 'cloud_origin', ''),
        'cloud_delete_url': reverse('delete_cloud_project', args=[original.cloud_origin]) if getattr(original, 'cloud_origin', '') else None,
        'save_project_url': reverse('save_project', args=[kind, plan.pk]),
        'export_project_url': reverse('download_project', args=[kind, plan.pk]),
        'assign_listing_url': reverse('assign_plan_listing', args=[kind, plan.pk]),
        'workbook_url': reverse('plan_workbook', args=[kind, plan.pk]),
        **workspace_data(plan, document=document, summary=not detail, allow_unavailable=True),
    }


@require_POST
@api_permissions()
def project_display(request, kind, plan_id):
    from .display_settings import clean_display, clean_shape, clean_button_scale
    from .plan_workbook import markers
    plan = get_plan(kind, plan_id)
    try:
        data = json_body(request)
        if 'display_settings' in data:
            plan.display_settings = clean_display(data['display_settings'])
            plan.save(update_fields=['display_settings'])
        if 'button_id' in data:
            marker = get_object_or_404(markers(plan), pk=positive_integer(data['button_id'], 'Botón'))
            if 'button_scale' in data:
                marker.button_scale = clean_button_scale(data['button_scale'])
                marker.save(update_fields=['button_scale'])
                return JsonResponse({'button_scale': marker.button_scale})
            values = {}
            for key in ('area_radius_x', 'area_radius_y'):
                value = data.get(key, .05)
                from .project_service import finite
                if not finite(value) or not 0 < value <= 1:
                    raise ValidationError('El tamaño del área debe ser mayor que 0 y hasta 100 %.')
                values[key] = value
            if type(data.get('has_area')) is not bool:
                raise ValidationError('Indique si desea mostrar el área.')
            values.update(has_area=data['has_area'], area_shape=clean_shape(data.get('area_shape', 'ellipse')))
            for key, value in values.items():
                setattr(marker, key, value)
            marker.save(update_fields=list(values))
        return JsonResponse({'display_settings': plan.display_settings})
    except ValidationError as exc:
        return error_response(exc)


def public_cloud_error(message):
    # Saved projects can retain an error recorded by an older version.
    if 'Supabase' in message and 'CLI' in message:
        return 'No se pudo consultar la base de datos. Revisa la conexión y los permisos.'
    return message.replace('Google Drive', 'la nube').replace('Drive', 'la nube').replace('Supabase', 'la base de datos')


def local_copy_data(kind, plan, user):
    return {
        'plan_id': plan.pk, 'kind': kind, 'name': plan.name,
        'auto_save': bool(plan.auto_save),
        'permissions': capabilities(user, plan),
        'cloud_key': plan.cloud_key, 'cloud_origin': getattr(plan, 'cloud_origin', ''),
        'cloud_delete_url': reverse('delete_cloud_project', args=[plan.cloud_origin]) if getattr(plan, 'cloud_origin', '') else None,
        'detail_url': reverse('detail_pdf', args=[plan.pk]),
        'clear_url': reverse('clear_local_project', args=[kind, plan.pk]) if can_clear_local(kind, plan, user) else None,
    }


def saved_data(saved, user, live_states=None, marker_counts=None):
    plan = saved.pdf_plan
    live_rev, live_arch = (live_states or {}).get(plan.pk, (0, 0))
    return {
        **local_copy_data('pdf', plan, user), 'id': saved.pk,
        'date': saved.saved_at.isoformat(),
        'cloud_status': saved.cloud_status, 'cloud_error': public_cloud_error(saved.cloud_error),
        'cloud_stage': saved.cloud_stage, 'cloud_progress': saved.cloud_progress,
        'live_revision': live_rev, 'live_archived_revision': live_arch,
        'marker_count': (marker_counts or {}).get(plan.pk, 0),
        'export_url': reverse('download_saved_project', args=[saved.pk]),
        'delete_url': reverse('delete_pdf_plan', args=[plan.pk]),
    }


@require_GET
@api_permissions()
def saved_projects(request):
    mine = request.GET.get('mine') == '1'
    status_only = request.GET.get('status') == '1'
    if mine and not capabilities(request.user)['can_history']:
        return error_response('El espectador no tiene historial de planos creados.', 403)
    from .cloud_projects import catalog_revision_token, is_plan_tombstoned, recent_deleted_plans
    from .terminal_monitor import retry_cloud_registrations
    projects = SavedProject.objects.select_related('pdf_plan').only(
        'id', 'pdf_plan_id', 'saved_at',
        'cloud_status', 'cloud_error', 'cloud_stage', 'cloud_progress',
        'pdf_plan__id', 'pdf_plan__name', 'pdf_plan__cloud_key', 'pdf_plan__cloud_origin', 'pdf_plan__imported_by_id',
        'pdf_plan__owner_username', 'pdf_plan__draft_of_id', 'pdf_plan__auto_save',
    )
    if mine:
        from django.db.models import Q
        username = request.user.get_username()
        projects = projects.filter(
            Q(pdf_plan__owner_username=username) |
            Q(pdf_plan__imported_by=request.user, pdf_plan__owner_username='', pdf_plan__cloud_origin=''))
    availability = {}
    target_pdf_id = None
    try:
        value = request.GET.get('pdf')
        if value is not None:
            if not value.isascii() or not value.isdecimal() or len(value) > 19:
                raise ValidationError('Plano debe ser un entero válido mayor que cero.')
            plan_id = positive_integer(int(value), 'Plano', maximum=2**63 - 1)
            from .live_plans import find_plan_or_replacement
            found, replaced = find_plan_or_replacement(
                plan_id,
                cloud_key=request.GET.get('pdf_key', ''),
                cloud_origin=request.GET.get('pdf_origin', ''),
                queryset=PdfPlan.objects.only(
                    'id', 'cloud_key', 'cloud_origin', 'draft_of_id', 'imported_by_id', 'owner_username',
                ),
            )
            if found is None:
                tombstoned = is_plan_tombstoned(
                    cloud_key=request.GET.get('pdf_key', ''),
                    cloud_origin=request.GET.get('pdf_origin', ''),
                    include_local=True,
                )
                entry = {'id': plan_id, 'exists': False}
                if tombstoned:
                    entry['tombstoned'] = True
                availability['pdf'] = entry
                target_pdf_id = plan_id
            elif replaced and not can_access_plan(request.user, found):
                availability['pdf'] = {'id': plan_id, 'exists': False, 'forbidden': True}
                target_pdf_id = plan_id
            elif replaced:
                availability['pdf'] = {
                    'id': plan_id, 'exists': True, 'replaced_by': found.pk,
                    'detail_url': reverse('detail_pdf', args=[found.pk]),
                }
                target_pdf_id = found.pk
            else:
                availability['pdf'] = {'id': plan_id, 'exists': True}
                target_pdf_id = plan_id
    except ValidationError as exc:
        return error_response(exc)
    if status_only:
        if target_pdf_id is not None:
            projects = projects.filter(pdf_plan_id=target_pdf_id)
        else:
            projects = projects.none()
    from .live_plans import resume_backups
    resume_backups([target_pdf_id] if (status_only and target_pdf_id is not None) else None)
    retry_cloud_registrations(projects.values('pk') if status_only else None)
    from .authorization import prefetch_plan_edit_keys
    project_list = list(projects)
    if not status_only or project_list:
        prefetch_plan_edit_keys(request.user)
    pdf_ids = [item.pdf_plan_id for item in project_list if item.pdf_plan_id]
    live_states = {}
    marker_counts = {}
    if pdf_ids:
        from django.db.models import Count
        from .models import LivePlanState, PdfMarker
        for st in LivePlanState.objects.filter(pdf_plan_id__in=pdf_ids).values('pdf_plan_id', 'revision', 'archived_revision'):
            live_states[st['pdf_plan_id']] = (st['revision'], st['archived_revision'])
        if not status_only:
            for row in PdfMarker.objects.filter(plan_id__in=pdf_ids).values('plan_id').annotate(c=Count('id')):
                marker_counts[row['plan_id']] = row['c']
    # Check working plans as well as saved copies: a newly imported plan is
    # intentionally absent from the library until the user saves it.
    return JsonResponse({'plans': [saved_data(saved, request.user, live_states, marker_counts) for saved in project_list
                                  if can_access_plan(request.user, saved.pdf_plan)],
                         'cached': [] if mine or status_only else cached_projects(request.user),
                         'availability': availability,
                         'deleted': recent_deleted_plans(),
                         'can_delete_plans': None if status_only else user_can_delete_plans(request.user),
                         'cloud_mode': bool(settings.PLANOS_CLOUD_MODE),
                         'catalog_revision': '' if status_only else catalog_revision_token()})


def cached_projects(user):
    plans = PdfPlan.objects.exclude(cloud_origin='').filter(saved_project__isnull=True, draft_of__isnull=True).only(
        'id', 'name', 'auto_save', 'cloud_key', 'cloud_origin', 'owner_username', 'imported_by_id', 'imported_at', 'draft_of_id')
    return [{**local_copy_data('pdf', plan, user), 'date': plan.imported_at.isoformat(),
             'export_url': reverse('download_project', args=['pdf', plan.pk])} for plan in plans if can_access_plan(user, plan)]


def can_clear_local(kind, plan, user):
    from django.conf import settings
    if getattr(plan, 'draft_of_id', None):
        return False
    if settings.PLANOS_CLOUD_MODE:
        return False
    from .authorization import application_profile
    if application_profile(user) is not None:
        return can_delete_plan(user, plan)
    return can_delete_plan(user, plan) or (
        kind == 'pdf' and bool(plan.cloud_origin) and plan.imported_by_id == user.pk and not hasattr(plan, 'saved_project')
    )


def _delete_unreferenced_plan_source(storage, name):
    if not name or PdfPlan.objects.filter(source=name).exists():
        return
    try:
        storage.delete(name)
    except OSError:
        pass


def clear_plan_files(kind, plan):
    from .models import PdfMarker
    files = [(plan.source.storage, plan.source.name)] if plan.source else []
    workbook_ids = {plan.workbook_id, plan.listing_id} - {None}
    plan._keep_cloud = True
    with transaction.atomic():
        plan.delete()
        if workbook_ids:
            WorkbookDocument.objects.filter(
                pk__in=workbook_ids, pdf_workspaces__isnull=True, pdf_listings__isnull=True,
                markers__isnull=True, saved_motor__isnull=True,
            ).exclude(
                pk__in=PdfMarker.objects.filter(source_workbook_id__isnull=False).values('source_workbook_id'),
            ).delete()
        for storage, name in files:
            transaction.on_commit(lambda storage=storage, name=name: _delete_unreferenced_plan_source(storage, name))


def permanently_delete_plan_records(
    plans,
    *,
    keep_cloud=False,
    extra_cloud_keys=(),
    extra_cloud_origins=(),
    extra_plan_names=(),
):
    """Permanently delete plans and all local DB/storage artifacts with no tombstones."""
    from django.db.models import Q
    from .device_push import push_worker_wakeup
    from .maintenance_alerts import touch_inboxes
    from .maintenance_reports import cleanup_report, mark_for_cleanup
    from .models import (
        DefectRepair, DeletedPlanRecord, LatestMaintenance, MaintenanceNotification,
        MaintenancePartUsage, MaintenanceSubmission, PdfMarker, PlanEditGrant, ResolvedDefect,
    )
    from .repair_evidence import release_evidence
    from .spare_parts import confirm_maintenance_parts, restore_maintenance_parts

    target_plans = list({plan.pk: plan for plan in plans}.values())
    extra_keys = {key.strip() for key in extra_cloud_keys if isinstance(key, str) and key.strip()}
    extra_origins = {origin.strip() for origin in extra_cloud_origins if isinstance(origin, str) and origin.strip()}
    extra_names = {name.strip() for name in extra_plan_names if isinstance(name, str) and name.strip()}
    if not target_plans and not extra_keys and not extra_origins and not extra_names:
        return []
    deleted_ids = [plan.pk for plan in target_plans]
    published_plans = [plan for plan in target_plans if not plan.draft_of_id]
    published_ids = [plan.pk for plan in published_plans]
    draft_plans = list(PdfPlan.objects.filter(draft_of_id__in=published_ids)) if published_ids else []
    all_plans = list({plan.pk: plan for plan in (*target_plans, *draft_plans)}.values())
    all_plan_ids = [plan.pk for plan in all_plans]

    source_files = [(plan.source.storage, plan.source.name) for plan in all_plans if plan.source]
    saved_refs = [ref for ref in SavedProject.objects.filter(pdf_plan_id__in=all_plan_ids).values_list('content', flat=True) if isinstance(ref, str) and ref] if all_plan_ids else []
    workbook_ids = set()
    for plan in all_plans:
        if plan.workbook_id:
            workbook_ids.add(plan.workbook_id)
        if plan.listing_id:
            workbook_ids.add(plan.listing_id)
    if all_plan_ids:
        for wb_id, src_id in PdfMarker.objects.filter(plan_id__in=all_plan_ids).values_list('workbook_id', 'source_workbook_id'):
            if wb_id:
                workbook_ids.add(wb_id)
            if src_id:
                workbook_ids.add(src_id)

    published_keys = {plan.cloud_key for plan in published_plans if plan.cloud_key} | extra_keys
    published_origins = {plan.cloud_origin for plan in published_plans if plan.cloud_origin} | extra_origins
    published_plan_names = {plan.name for plan in published_plans if plan.name and plan.name.strip()} | extra_names
    maintenance_keys = set(
        PdfMarker.objects.filter(plan_id__in=published_ids, maintenance_key__isnull=False)
        .values_list('maintenance_key', flat=True)
    ) if published_ids else set()
    marker_repair_ids = set()
    if published_ids:
        for defects in PdfMarker.objects.filter(plan_id__in=published_ids).values_list('maintenance_defects', flat=True):
            for row in (defects or []):
                raw_id = row.get('repair_id') if isinstance(row, dict) else None
                if raw_id:
                    try:
                        marker_repair_ids.add(UUID(str(raw_id)))
                    except (TypeError, ValueError):
                        pass

    for plan in target_plans:
        if keep_cloud:
            plan._keep_cloud = True
        else:
            plan._force_cloud_delete = True
        plan.delete()

    remaining_keys = set(
        PdfPlan.objects.filter(cloud_key__in=published_keys).values_list('cloud_key', flat=True)
    ) if published_keys else set()
    orphan_keys = published_keys - remaining_keys
    if orphan_keys:
        PlanEditGrant.objects.filter(cloud_key__in=orphan_keys).delete()

    if all_plan_ids:
        ProjectSyncReceipt.objects.filter(kind='pdf', plan_id__in=all_plan_ids).delete()

    remaining_origins = set(
        PdfPlan.objects.filter(cloud_origin__in=published_origins).values_list('cloud_origin', flat=True)
    ) if published_origins else set()
    orphan_origins = published_origins - remaining_origins
    tombstone_filter = Q()
    if orphan_keys:
        tombstone_filter |= Q(cloud_key__in=orphan_keys)
    if orphan_origins:
        tombstone_filter |= Q(cloud_origin__in=orphan_origins)
    if tombstone_filter:
        DeletedPlanRecord.objects.filter(tombstone_filter).delete()

    remaining_plan_names = set(
        PdfPlan.objects.filter(name__in=published_plan_names, draft_of__isnull=True)
        .values_list('name', flat=True)
    ) if published_plan_names else set()
    orphan_plan_names = {name for name in (published_plan_names - remaining_plan_names) if name}

    remaining_maintenance_keys = set(
        PdfMarker.objects.filter(maintenance_key__in=maintenance_keys, plan__draft_of__isnull=True)
        .values_list('maintenance_key', flat=True)
    ) if maintenance_keys else set()
    orphan_maintenance_keys = maintenance_keys - remaining_maintenance_keys

    def _only_orphan_mkeys(candidates):
        values = {key for key in candidates if key}
        if not values:
            return set()
        still_used = set(
            PdfMarker.objects.filter(maintenance_key__in=values, plan__draft_of__isnull=True)
            .values_list('maintenance_key', flat=True)
        )
        return values - still_used

    affected_recipients = set()
    repair_filter = Q()
    if orphan_keys:
        repair_filter |= Q(plan_key__in=orphan_keys)
    if orphan_maintenance_keys:
        repair_filter |= Q(maintenance_key__in=orphan_maintenance_keys)
    if marker_repair_ids:
        repair_filter |= Q(pk__in=marker_repair_ids)
    if orphan_plan_names:
        repair_filter |= Q(plan_name__in=orphan_plan_names)
    repairs = list(DefectRepair.objects.filter(repair_filter)) if repair_filter else []
    repair_ids = [task.pk for task in repairs]
    if repairs:
        orphan_maintenance_keys |= _only_orphan_mkeys(task.maintenance_key for task in repairs)

    live_marker_keys_for_names = set(
        PdfMarker.objects.filter(plan__draft_of__isnull=True, maintenance_key__isnull=False)
        .values_list('maintenance_key', flat=True)
    ) if orphan_plan_names else set()
    sub_filter = Q()
    if orphan_maintenance_keys:
        sub_filter |= Q(maintenance_key__in=orphan_maintenance_keys)
    if orphan_plan_names:
        if live_marker_keys_for_names:
            sub_filter |= (Q(plan_name__in=orphan_plan_names) & ~Q(maintenance_key__in=live_marker_keys_for_names))
        else:
            sub_filter |= Q(plan_name__in=orphan_plan_names)
    submissions = list(MaintenanceSubmission.objects.filter(sub_filter)) if sub_filter else []
    if submissions:
        orphan_maintenance_keys |= _only_orphan_mkeys(report.maintenance_key for report in submissions)

    if repairs:
        repair_notices = MaintenanceNotification.objects.filter(repair_id__in=repair_ids)
        affected_recipients.update(repair_notices.values_list('recipient_id', flat=True))
        repair_notices.delete()
        for task in repairs:
            if task.assignee_id:
                affected_recipients.add(task.assignee_id)
            if task.assigned_by_id:
                affected_recipients.add(task.assigned_by_id)
            release_evidence(task)
        MaintenancePartUsage.objects.filter(repair_id__in=repair_ids).delete()
        ResolvedDefect.objects.filter(pk__in=repair_ids).delete()
        DefectRepair.objects.filter(pk__in=repair_ids).delete()

    if submissions:
        for report in submissions:
            review_notices = MaintenanceNotification.objects.filter(review_report=report)
            affected_recipients.update(review_notices.values_list('recipient_id', flat=True))
            if report.submitted_by_id:
                affected_recipients.add(report.submitted_by_id)
            if report.status == MaintenanceSubmission.Status.UPLOADING:
                restore_maintenance_parts(
                    submission=report,
                    note=f'Devolución de mantención: {report.button_name or ""}'.strip(),
                )
            elif report.status == MaintenanceSubmission.Status.PENDING:
                confirm_maintenance_parts(submission=report)
            MaintenancePartUsage.objects.filter(submission=report).delete()
            review_notices.delete()
            if report.drive_images:
                mark_for_cleanup(report, restore_parts=False)
                transaction.on_commit(lambda r=report: cleanup_report(r))
            else:
                report.delete()

    if orphan_maintenance_keys:
        MaintenancePartUsage.objects.filter(maintenance_key__in=orphan_maintenance_keys).delete()

    notice_filter = Q()
    if orphan_maintenance_keys:
        notice_filter |= Q(maintenance_key__in=orphan_maintenance_keys)
    if orphan_plan_names:
        notice_filter |= (Q(plan_name__in=orphan_plan_names) & ~Q(kind=MaintenanceNotification.Kind.LOW_STOCK))
    if notice_filter:
        plan_notices = MaintenanceNotification.objects.filter(notice_filter)
        affected_recipients.update(plan_notices.values_list('recipient_id', flat=True))
        plan_notices.delete()

    if orphan_maintenance_keys:
        LatestMaintenance.objects.filter(pk__in=orphan_maintenance_keys).delete()

    if affected_recipients:
        touch_inboxes(affected_recipients)
        transaction.on_commit(push_worker_wakeup.set)

    workbook_refs = []
    if workbook_ids:
        orphan_books = WorkbookDocument.objects.filter(
            pk__in=workbook_ids,
            pdf_workspaces__isnull=True,
            pdf_listings__isnull=True,
            markers__isnull=True,
            saved_motor__isnull=True,
        ).exclude(
            pk__in=PdfMarker.objects.filter(source_workbook_id__isnull=False).values('source_workbook_id'),
        )
        workbook_refs = [ref for ref in orphan_books.values_list('content', flat=True) if isinstance(ref, str) and ref]
        orphan_books.delete()

    for storage, name in source_files:
        transaction.on_commit(lambda storage=storage, name=name: _delete_unreferenced_plan_source(storage, name))
    for ref in {*saved_refs, *workbook_refs}:
        transaction.on_commit(lambda ref=ref: _schedule_cleanup_replaced_content(ref))
    return deleted_ids


@require_POST
@api_permissions()
def clear_local_project(request, kind, plan_id):
    from django.db.models import F
    from .models import LivePlanState
    plan = get_plan(kind, plan_id)
    if not can_clear_local(kind, plan, request.user):
        return error_response('No tiene permiso para limpiar esta copia.', status=403)
    with transaction.atomic():
        locked = get_object_or_404(PdfPlan.objects.select_for_update(), pk=plan.pk)
        has_pending = (
            SavedProject.objects.filter(
                pdf_plan=locked, cloud_status__in=('pending', 'uploaded', 'partial', 'error'),
            ).exists()
            or LivePlanState.objects.filter(pdf_plan=locked, revision__gt=F('archived_revision')).exists()
            or locked.drafts.filter(draft_dirty=True).exists()
        )
        if has_pending:
            return error_response('Este plano tiene cambios pendientes de sincronizar y no se puede limpiar.', status=409)
        clear_plan_files(kind, locked)
    return JsonResponse({'deleted': True})


@require_GET
@api_permissions()
def cloud_projects(request):
    from .cloud_projects import CloudUnavailable, catalog_revision_token, list_cloud_projects, project_title

    force = request.GET.get('refresh') == '1'
    can_delete = user_can_delete_plans(request.user)
    try:
        return JsonResponse({
            'plans': [
                {'id': project['id'], 'name': project['name'], 'title': project_title(project['name']), 'date': project['date'],
                 'cloud_key': project.get('projectKey'), 'excel_id': project.get('excelId') or '',
                 'open_url': reverse('open_cloud_project', args=[project['id']]),
                 'delete_url': reverse('delete_cloud_project', args=[project['id']]),
                 'can_delete': can_delete}
                for project in list_cloud_projects(force=force) if can_open_cloud(request.user, project)
            ],
            'can_delete_plans': can_delete,
            'catalog_revision': catalog_revision_token(),
        })
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)


def can_open_cloud(user, project):
    from .authorization import application_profile, roles_for, has_role_configuration
    if application_profile(user) is not None:
        return True
    if is_administrator(user):
        return True
    roles = roles_for(user)
    if not has_role_configuration(user) or roles.filter(can_view=True, all_plans=True).exists():
        return True
    from django.db.models import Q
    copies = PdfPlan.objects.filter(Q(cloud_origin=project['id']) | Q(cloud_key=project.get('projectKey')))
    return any(can_access_plan(user, plan) for plan in copies)


@require_POST
@api_permissions()
def open_cloud_project(request, pdf_id):
    from .cloud_projects import CloudUnavailable, open_cloud_project as restore, list_cloud_projects

    started = perf_counter()
    try:
        from .authorization import application_profile, roles_for, has_role_configuration
        roles = roles_for(request.user)
        if application_profile(request.user) is None and has_role_configuration(request.user) and not is_administrator(request.user) and not roles.filter(can_view=True, all_plans=True).exists():
            project = next((p for p in list_cloud_projects() if p['id'] == pdf_id), None)
            if not project or not can_open_cloud(request.user, project):
                return error_response('Su rol no permite abrir este plano de la nube.', 403)
        cached = next((p for p in PdfPlan.objects.filter(cloud_origin=pdf_id, draft_of__isnull=True)
                       if can_access_plan(request.user, p)), None)
        if not cached:
            requested_key = request.GET.get('cloud_key', '').strip()
            if requested_key:
                cached = next((p for p in PdfPlan.objects.filter(cloud_key=requested_key, draft_of__isnull=True)
                               if can_access_plan(request.user, p)), None)
        if cached:
            from .cloud_projects import (
                _is_empty_cloud_stub,
                cloud_project_reference,
                drive_pair_matches,
                has_unsynced_local_changes,
                sync_mobile_workbook,
            )
            if _is_empty_cloud_stub(cached):
                plan, warning = restore(pdf_id, request.user, replace_plan=cached, merge_duplicates=True)
            else:
                pending_upload = has_unsynced_local_changes(cached)
                if pending_upload:
                    plan, warning = cached, ''
                elif cached.cloud_origin == pdf_id and not cached.cloud_snapshot and (
                    (cached.cloud_base_state or {}).get('drive_checksums')
                    or (cached.cloud_base_state or {}).get('drive_pair')
                    or cached.cloud_workbook_version
                ):
                    remote = cloud_project_reference(pdf_id)
                    if remote and remote.get('excelId') and drive_pair_matches(cached, remote):
                        sync_mobile_workbook(cached, request.user)
                        plan, warning = cached, ''
                    else:
                        plan, warning = restore(pdf_id, request.user, replace_plan=cached, merge_duplicates=True)
                else:
                    plan, warning = restore(pdf_id, request.user, replace_plan=cached, merge_duplicates=True)
        else:
            plan, warning = restore(pdf_id, request.user, merge_duplicates=True)
        if not plan.auto_save:
            plan.auto_save = True
            plan.save(update_fields=['auto_save'])
        from .models import LivePlanState
        LivePlanState.objects.get_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})
        if not can_access_plan(request.user, plan):
            return error_response('Su rol no permite abrir este plano.', 403)
        response = JsonResponse({'plan': pdf_data(plan), 'warning': warning})
        response['Server-Timing'] = f'cloud-open;dur={(perf_counter() - started) * 1000:.1f}'
        return response
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)
    except ValidationError as exc:
        return error_response(exc)


@require_POST
@api_permissions()
def delete_cloud_project(request, pdf_id):
    from .cloud_projects import (
        CloudUnavailable, catalog_revision_token, drive_command, invalidate_cloud_projects_cache,
        list_cloud_projects, supabase_query,
    )

    if not user_can_delete_plans(request.user):
        return error_response('Solo el administrador principal o los usuarios autorizados pueden eliminar planos.', status=403)

    expected_cloud_key = ''
    expected_excel_id = ''
    if request.body:
        try:
            payload = json_body(request)
            if isinstance(payload.get('cloud_key'), str):
                expected_cloud_key = payload['cloud_key'].strip()
            if isinstance(payload.get('excel_id'), str):
                expected_excel_id = payload['excel_id'].strip()
        except ValidationError:
            pass

    try:
        project = next((item for item in list_cloud_projects(force=True) if item['id'] == pdf_id), None)
        if not project:
            return error_response('El proyecto ya no está en la nube.', status=404)
        project_key = project.get('projectKey') or ''
        excel_id = project.get('excelId') or ''
        if expected_cloud_key and project_key and expected_cloud_key != project_key:
            return error_response('El plano no coincide con el seleccionado. Actualiza la lista antes de eliminar.', status=409)
        if expected_excel_id and excel_id and expected_excel_id != excel_id:
            return error_response('El archivo del plano cambió en la nube. Actualiza la lista antes de eliminar.', status=409)
        from django.db.models import Q
        if not all(value and all(char.isascii() and (char.isalnum() or char in '_-') for char in value) for value in (pdf_id, excel_id)):
            return error_response('El identificador del archivo en la nube no es válido.')
        safe_key = project_key.replace("'", "''")
        preflight_sql = (
            "SELECT CASE WHEN to_regclass('app_mobile.operations') IS NULL THEN false "
            f"ELSE EXISTS(SELECT 1 FROM app_mobile.operations WHERE entity = '{safe_key}' "
            "AND kind = 'project' AND state IN ('reserved', 'uploaded') AND expires_at > now()) "
            "END AS active_upload;"
        ) if project_key else 'SELECT false AS active_upload;'
        preflight = supabase_query(preflight_sql, read_only=True)
        rows = preflight.get('rows') if isinstance(preflight, dict) else None
        if rows and isinstance(rows[0], dict) and rows[0].get('active_upload') is True:
            return error_response(
                'Otro dispositivo está guardando cambios en este plano. Espera unos segundos antes de eliminarlo.',
                status=409,
            )
        assoc_filter = f" OR association_key = '{safe_key}'" if project_key else ''
        mobile_delete_sql = (
            "DO $$ BEGIN "
            "IF to_regclass('app_mobile.projects') IS NOT NULL THEN "
            f"DELETE FROM app_mobile.projects WHERE project_key = '{safe_key}'; "
            "END IF; "
            "IF to_regclass('app_mobile.operations') IS NOT NULL THEN "
            f"DELETE FROM app_mobile.operations WHERE entity = '{safe_key}'; "
            "END IF; "
            "END $$; "
        ) if project_key else ''
        supabase_query(
            f"BEGIN; "
            f"DELETE FROM public.saved_projects WHERE pdf_drive_file_id = '{pdf_id}'{assoc_filter}; "
            f"DELETE FROM public.pdf_plans WHERE drive_file_id = '{pdf_id}'{assoc_filter}; "
            f"DELETE FROM public.workbook_documents WHERE drive_file_id = '{excel_id}'{assoc_filter}; "
            f"{mobile_delete_sql}COMMIT;",
            read_only=False,
        )
        from .terminal_monitor import mark_cloud_key_deleted
        mark_cloud_key_deleted(project_key, pdf_id)
        drive_command('--delete-project', '--drive-id', pdf_id, '--excel-id', excel_id)
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)
    with transaction.atomic():
        copies = list(PdfPlan.objects.filter(cloud_origin=pdf_id, draft_of__isnull=True))
        if project_key:
            copies.extend(
                PdfPlan.objects.filter(
                    cloud_key=project_key, draft_of__isnull=True,
                ).filter(Q(cloud_origin='') | Q(cloud_origin=pdf_id))
            )
        unique_copies = {plan.pk: plan for plan in copies}
        removed = permanently_delete_plan_records(
            unique_copies.values(),
            keep_cloud=True,
            extra_cloud_keys=(project_key,) if project_key else (),
            extra_cloud_origins=(pdf_id,) if pdf_id else (),
            extra_plan_names=(project.get('name', '').strip(),) if isinstance(project.get('name'), str) and project.get('name').strip() else (),
        )
    invalidate_cloud_projects_cache()
    return JsonResponse({
        'deleted': True,
        'local_ids': removed,
        'cloud_key': project_key,
        'cloud_origin': pdf_id,
        'catalog_revision': catalog_revision_token(),
    })


@require_POST
@api_permissions(allow_add=True)
def save_project(request, kind, plan_id):
    from .authorization import plan_edit_level
    from .cloud_projects import CloudUnavailable

    started = perf_counter()
    if not capabilities(request.user)['can_save_pdf_plan']:
        return error_response('No tiene permiso para guardar planos.', status=403)
    plan = get_plan(kind, plan_id)
    working = plan if plan.draft_of_id else None
    offline_sync = False
    if request.body:
        try:
            offline_sync = bool(json_body(request).get('offline_sync'))
        except ValidationError:
            offline_sync = False
    try:
        with transaction.atomic():
            if not working:
                plan = get_object_or_404(type(plan).objects.select_for_update(), pk=plan.pk)
                if plan_edit_level(request.user, plan) not in ('add', 'full'):
                    return error_response('Abre el plano en edición para guardar los cambios permitidos.', 403)
            sync_token = request.headers.get('X-Project-Sync-Token')
            if sync_token is not None:
                receipt, created = project_sync_receipt(request.user, sync_token)
                if not created:
                    return sync_response(receipt)
            if working:
                from .plan_drafts import publish_draft
                plan = publish_draft(working, request.user)
            saved, layout_changed = persist_project(kind, plan, request.user, check_conflict=bool(working is not None or offline_sync))
            from django.db.models import F
            from .models import LivePlanState
            if working is not None or layout_changed:
                LivePlanState.objects.filter(pdf_plan_id=plan.pk).update(
                    revision=F('revision') + 1,
                )
            LivePlanState.objects.filter(pdf_plan_id=plan.pk).update(
                archived_revision=F('revision'),
            )
            if working:
                plan.refresh_from_db()
                from .plan_drafts import copy_document, copy_markers
                documents = {}
                working.workbook = copy_document(plan.workbook, documents)
                working.listing = copy_document(plan.listing, documents)
                for field in ('name', 'sectors', 'display_settings'):
                    setattr(working, field, getattr(plan, field))
                inverse = {str(original): int(draft) for draft, original in working.draft_markers.items()}
                mapping = copy_markers(plan, working, documents, inverse)
                working.draft_markers = {str(draft): int(original) for original, draft in mapping.items()}
                working.draft_version = saved.saved_at.isoformat()
                working.draft_dirty = False
                working.save(update_fields=['workbook', 'listing', 'name', 'sectors', 'display_settings', 'draft_markers', 'draft_version', 'draft_dirty'])
            if sync_token is not None:
                record_project_sync(receipt, kind, plan)
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503 if request.headers.get('X-Project-Sync-Token') else 400)
    except ValidationError as exc:
        return error_response(exc, status=409 if getattr(exc, 'code', '') == 'draft_conflict' else 400)
    saved.refresh_from_db(fields=['cloud_status', 'cloud_error', 'cloud_stage', 'cloud_progress'])
    if saved.cloud_status != 'error':
        from .cloud_projects import invalidate_cloud_projects_cache
        invalidate_cloud_projects_cache()
    result = {'saved': saved_data(saved, request.user), 'saved_at': saved.saved_at.isoformat()}
    if sync_token is not None:
        result.update(kind=kind, plan_id=plan.pk)
    if layout_changed or working:
        shown = working or plan
        result['plan'] = pdf_data(shown)
    # Offline storage receives the actual published object, never the working
    # copy that will immediately accept new (unsaved) buttons and workbook edits.
    if working:
        result['published_plan'] = pdf_data(plan)
    response = JsonResponse(result)
    response['Server-Timing'] = f'save-prepare;dur={(perf_counter() - started) * 1000:.1f}'
    return response


_CLEANUP_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix='storage-cleanup')


def _cleanup_replaced_content(reference_name):
    from django.core.files.storage import default_storage
    from .terminal_monitor import is_content_ref_pinned
    if not reference_name or is_content_ref_pinned(reference_name) or any(
        model.objects.filter(content=reference_name).exists()
        for model in (WorkbookDocument, SavedProject)
    ):
        return
    try:
        default_storage.delete(reference_name)
    except OSError:
        pass


def _schedule_cleanup_replaced_content(reference_name):
    if not reference_name:
        return
    if not getattr(settings, 'PLANOS_CLOUD_MODE', False) or 'test' in sys.argv:
        _cleanup_replaced_content(reference_name)
        return
    from django.db import close_old_connections
    from .tenant_runtime import capture_workspace

    def cleanup_task():
        close_old_connections()
        try:
            _cleanup_replaced_content(reference_name)
        finally:
            close_old_connections()

    _CLEANUP_EXECUTOR.submit(capture_workspace(cleanup_task))


def persist_project(kind, plan, user, *, check_conflict=False, live=False):
    from .cloud_projects import CloudUnavailable, shared_publish_target
    from .cloud_save import capture_base_state, merge_only_additions, remote_changed_since_base
    from .plan_workbook import materialize_button_sources, organize_project_sheets
    from .project_service import build_project_manifest
    from .terminal_monitor import is_monitor_enabled, queue_saved_project_sync

    layout_changed = materialize_button_sources(plan, user)
    if not live:
        layout_changed = organize_project_sheets(plan, user) or layout_changed
    monitor_enabled = is_monitor_enabled()
    remote_cache = [False, None]

    def get_remote_target():
        if not remote_cache[0]:
            remote_cache[0] = True
            remote_cache[1] = shared_publish_target(plan.pk, plan.cloud_origin)
        return remote_cache[1]

    manifest, document, marker_rows = build_project_manifest(plan)
    marker_pks = [row.pk for row in marker_rows]
    base_state = None
    if not live and kind == 'pdf' and monitor_enabled:
        if plan.cloud_origin and plan.cloud_base_state:
            base_state = capture_base_state(
                plan, manifest=manifest, document=document, marker_pks=marker_pks, previous_base=plan.cloud_base_state,
            )
        if merge_only_additions(plan, user, prefetched_target=get_remote_target, prefetched_base=base_state):
            layout_changed = True
            manifest, document, marker_rows = build_project_manifest(plan)
            marker_pks = [row.pk for row in marker_rows]
            base_state = capture_base_state(
                plan, manifest=manifest, document=document, marker_pks=marker_pks, previous_base=plan.cloud_base_state,
            )
        elif check_conflict and remote_changed_since_base(plan, prefetched_target=get_remote_target):
            raise ValidationError(
                'Otro usuario guardó cambios más recientes en la nube para este plano. Revisa o exporta tu borrador antes de continuar para no perder el trabajo del otro usuario.',
                code='draft_conflict',
            )
    prefetched_remote = remote_cache[1] if remote_cache[0] else None
    # Cloud and live saves never zip or upload the whole project: .planproj files are
    # rebuilt on demand. Only a manual save on a local install keeps its portable snapshot.
    keep_zip = not live and not getattr(settings, 'PLANOS_CLOUD_MODE', False)
    content = export_project(kind, plan) if keep_zip else b''
    lookup = {'pdf_plan': plan}
    previous_ref = SavedProject.objects.filter(**lookup).values_list('content', flat=True).first()
    saved, _ = SavedProject.objects.update_or_create(
        **lookup,
        defaults={'name': plan.name, 'content': content, 'saved_by': user},
    )
    if isinstance(previous_ref, str) and previous_ref and previous_ref != saved.__dict__.get('content'):
        transaction.on_commit(lambda ref=previous_ref: _schedule_cleanup_replaced_content(ref))
    queue_saved_project_sync(kind, plan, content or None, saved.saved_at,
                             content_reference=saved.__dict__['content'],
                             manifest=manifest, document=document, marker_pks=marker_pks, live=live,
                             prefetched_base_state=base_state, prefetched_remote=prefetched_remote)
    return saved, layout_changed

def project_sync_receipt(user, token):
    try:
        token = UUID(str(token))
    except ValueError as exc:
        raise ValidationError('El identificador de sincronización no es válido.') from exc
    return ProjectSyncReceipt.objects.get_or_create(user=user, token=token)


def sync_response(receipt):
    return JsonResponse({'kind': receipt.kind, 'plan_id': receipt.plan_id})


def record_project_sync(receipt, kind, plan):
    receipt.kind, receipt.plan_id = kind, plan.pk
    receipt.save(update_fields=['kind', 'plan_id'])


@require_POST
@api_permissions()
def sync_new_project(request):
    from .cloud_projects import CloudUnavailable
    from .project_service import create_offline_pdf

    if not capabilities(request.user)['can_save_pdf_plan']:
        return error_response('No tiene permiso para guardar planos.', status=403)
    try:
        with transaction.atomic():
            receipt, created = project_sync_receipt(request.user, request.POST.get('sync_token'))
            if not created:
                return sync_response(receipt)
            upload = request.FILES.get('file')
            if upload is None:
                raise ValidationError('Falta el archivo del plano guardado en el dispositivo.')
            if request.POST.get('format') == 'pdf':
                kind = 'pdf'
                plan = create_offline_pdf(upload, request.user, request.POST.get('draft', '{}'), request.FILES)
            else:
                kind, plan = import_project(upload, request.user)
            if not plan.auto_save:
                plan.auto_save = True
                plan.save(update_fields=['auto_save'])
            from .models import LivePlanState
            LivePlanState.objects.get_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})
            persist_project(kind, plan, request.user)
            if kind == 'pdf':
                from .maintenance_reports import refresh_button_inboxes
                for marker in plan.markers.exclude(maintenance_key__isnull=True):
                    refresh_button_inboxes(marker)
            record_project_sync(receipt, kind, plan)
            return sync_response(receipt)
    except (CloudUnavailable, OSError) as exc:
        return error_response(exc, status=503)
    except ValidationError as exc:
        return error_response(exc)


def project_file(content, name):
    return FileResponse(BytesIO(content), as_attachment=True, filename=Path(name).stem + '.planproj', content_type='application/zip')


@require_GET
@api_permissions()
def download_project(request, kind, plan_id):
    plan = get_plan(kind, plan_id)
    try:
        from .plan_workbook import markers as plan_markers, materialize_button_sources
        if kind == 'pdf' and plan_markers(plan).filter(source_workbook__isnull=False).exists():
            with transaction.atomic():
                materialize_button_sources(plan, request.user)
        archive = export_project(kind, plan)
        if not getattr(settings, 'PLANOS_CLOUD_MODE', False) and not getattr(plan, 'draft_of_id', None):
            target = {'pdf_plan': plan.pk}
            existing = SavedProject.objects.filter(**target).values_list('pk', 'content').first()
            if existing:
                from .file_content import write_content
                saved_pk, previous_ref = existing
                new_ref = write_content(archive, 'planproj')
                SavedProject.objects.filter(pk=saved_pk).update(name=plan.name, content=new_ref)
                if isinstance(previous_ref, str) and previous_ref and previous_ref != new_ref:
                    _schedule_cleanup_replaced_content(previous_ref)
        return project_file(archive, plan.name)
    except (ValidationError, OSError) as exc:
        return error_response(exc)


@require_GET
@api_permissions()
def download_saved_project(request, saved_id):
    saved = get_object_or_404(SavedProject.objects.select_related('pdf_plan'), pk=saved_id)
    plan = saved.pdf_plan
    if not can_access_plan(request.user, plan) or not can_access_plan(request.user, plan, 'can_export'):
        return error_response('Su rol no permite exportar este plano.', 403)
    try:
        kind = 'pdf'
        from .plan_workbook import markers as plan_markers, materialize_button_sources
        if plan_markers(plan).filter(source_workbook__isnull=False).exists():
            with transaction.atomic():
                materialize_button_sources(plan, request.user)
        archive = export_project(kind, plan)
        if not getattr(settings, 'PLANOS_CLOUD_MODE', False):
            from .file_content import write_content
            previous_ref = saved.__dict__.get('content')
            new_ref = write_content(archive, 'planproj')
            SavedProject.objects.filter(pk=saved.pk).update(name=plan.name, content=new_ref)
            if isinstance(previous_ref, str) and previous_ref and previous_ref != new_ref:
                _schedule_cleanup_replaced_content(previous_ref)
        return project_file(archive, plan.name)
    except (ValidationError, OSError) as exc:
        return error_response(exc)


@require_POST
@api_permissions()
def upload_project(request):
    from .models import LivePlanState
    upload = request.FILES.get('file')
    if upload is None:
        return error_response('Seleccione un archivo de proyecto .planproj.')
    publish = capabilities(request.user)['can_save_pdf_plan']
    plan = None
    try:
        from .cloud_projects import CloudUnavailable
        with transaction.atomic():
            kind, plan = import_project(upload, request.user)
            if not plan.auto_save:
                plan.auto_save = True
                plan.save(update_fields=['auto_save'])
            LivePlanState.objects.get_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})
            if publish:
                persist_project(kind, plan, request.user, live=True)
                if kind == 'pdf':
                    from .maintenance_reports import refresh_button_inboxes
                    for marker in plan.markers.exclude(maintenance_key__isnull=True):
                        refresh_button_inboxes(marker)
    except (CloudUnavailable, OSError):
        if plan is not None:
            for ref in (plan.source.name if plan.source else '', plan.workbook.__dict__.get('content') if plan.workbook_id else ''):
                if ref:
                    _schedule_cleanup_replaced_content(ref)
        return error_response('No se pudo almacenar el proyecto en este momento. Intente nuevamente.', status=503)
    except ValidationError as exc:
        if plan is not None:
            for ref in (plan.source.name if plan.source else '', plan.workbook.__dict__.get('content') if plan.workbook_id else ''):
                if ref:
                    _schedule_cleanup_replaced_content(ref)
        return error_response(exc)
    return JsonResponse({'kind': kind, 'plan': pdf_data(plan)}, status=201)


def listing_template(count):
    source = (Path(__file__).resolve().parent / 'data' / 'motor-list-template.xlsx').read_bytes()
    if count <= 9:
        return source
    workbook = load_workbook(BytesIO(source))
    try:
        sheet = workbook['Listado']
        row_merges = [(item.min_col, item.max_col) for item in sheet.merged_cells.ranges if item.min_row == 16 and item.max_row == 16]
        for number in range(10, min(count, 5000) + 1):
            row = 7 + number
            for column in range(2, sheet.max_column + 1):
                cell = sheet.cell(row, column)
                cell._style = copy(sheet.cell(16, column)._style)
            for first, last in row_merges:
                sheet.merge_cells(start_row=row, start_column=first, end_row=row, end_column=last)
            sheet.cell(row, 2, number)
            sheet.row_dimensions[row].height = sheet.row_dimensions[16].height
        output = BytesIO()
        workbook.save(output)
        return output.getvalue()
    finally:
        workbook.close()


@require_POST
@api_permissions()
def assign_plan_listing(request, kind, plan_id):
    plan = get_plan(kind, plan_id)
    from .plan_workbook import add_listing, add_existing_listing, change_primary_listing, rename_listing, delete_listing, workspace_data, WorkbookConflict
    try:
        upload = request.FILES.get('file')
        if upload is not None:
            if request.POST.get('action') == 'inspect':
                from .button_import import inspect_button_file
                return JsonResponse(inspect_button_file(upload, request.POST.get('source_sheet'), preview=True, flatten_formulas=False))
            add_listing(plan, request.user, upload, request.POST.get('source_sheet'))
        else:
            data = json_body(request)
            if data.get('action') == 'delete':
                delete_listing(plan, positive_integer(data.get('listing_id'), 'Listado'), request.user)
            elif data.get('action') == 'rename':
                rename_listing(plan, positive_integer(data.get('listing_id'), 'Listado'), data.get('name'), request.user)
            elif data.get('action') == 'set_primary':
                change_primary_listing(plan, data.get('sheet'), request.user)
            elif data.get('action') == 'add_sheet':
                add_existing_listing(plan, data.get('sheet'), request.user)
            elif data.get('action') == 'add' or data.get('create_template') is True:
                add_listing(plan, request.user)
            else:
                raise ValidationError('Elija una hoja o agregue un nuevo listado.')
    except PermissionError as exc:
        return error_response(exc, status=403)
    except ValidationError as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)
    except OSError:
        return unavailable_workbook()
    return JsonResponse(workspace_data(plan, request.user))


@api_permissions()
def plan_workbook(request, kind, plan_id):
    from .plan_workbook import empty_workbook, ensure_workbook, import_workbook, initialize_marker, markers, workspace_data, WorkbookConflict
    from .views import validate_excel
    if request.method not in ('GET', 'POST'):
        from django.http import HttpResponseNotAllowed
        return HttpResponseNotAllowed(['GET', 'POST'])
    plan = get_plan(kind, plan_id)
    try:
        document = ensure_workbook(plan, request.user)
        if request.method == 'POST':
            upload = request.FILES.get('file')
            if upload is not None:
                validate_excel(upload)
                from .workbook_service import sanitize_col_level
                import_workbook(plan, upload.name, sanitize_col_level(upload.read()), request.user,
                                first_as_listing=request.POST.get('first_as_listing') == 'true')
            elif json_body(request).get('action') == 'template':
                if document.plan_mode != 'template':
                    import_workbook(plan, 'Excel del plano.xlsx', empty_workbook(), request.user)
                    document.refresh_from_db()
                    document.plan_mode = 'template'
                    document.save(update_fields=['plan_mode'])
                for marker in markers(plan).filter(sheet_name=''):
                    initialize_marker(marker, request.user)
            else:
                raise ValidationError('Seleccione un Excel o el formato vacío.')
        result = workspace_data(plan, request.user)
        if request.method == 'POST':
            result['plan'] = pdf_data(plan)
        return JsonResponse(result)
    except ValidationError as exc:
        return error_response(exc, status=409 if isinstance(exc, WorkbookConflict) else 400)
    except OSError:
        return unavailable_workbook()
    except OSError:
        return unavailable_workbook()


@require_GET
@api_permissions()
def workbook_csv(request, workbook_id):
    from .workbook_service import load_document
    document = get_object_or_404(WorkbookDocument, pk=workbook_id)
    try:
        workbook = load_document(document.content, read_only=False, data_only=True)
    except OSError:
        return unavailable_workbook()
    except ValidationError as exc:
        return error_response(exc)
    try:
        name = request.GET.get('sheet') or workbook.sheetnames[0]
        if name not in workbook.sheetnames:
            return error_response('La hoja solicitada no existe.')
        sheet = workbook[name]
        used = [cell for cell in sheet._cells.values() if cell.value is not None]
        rows = max((cell.row for cell in used), default=1)
        cols = max((cell.column for cell in used), default=1)
        if rows * cols > 5_000_000:
            return error_response('La hoja es demasiado grande para exportarla a CSV. Exporte el libro como XLSX.')
        stream = StringIO(newline='')
        writer = csv.writer(stream)
        for row in sheet.iter_rows(max_row=rows, max_col=cols):
            values = []
            for cell in row:
                value = '' if cell.value is None else formatted_value(cell.value, cell.number_format, workbook.epoch)
                # CSV has no cell types. Keep user text from becoming a formula
                # when a spreadsheet application opens the exported file.
                if isinstance(cell.value, str) and value.lstrip().startswith(('=', '+', '-', '@')):
                    value = "'" + value
                values.append(value)
            writer.writerow(values)
        return FileResponse(BytesIO(stream.getvalue().encode('utf-8-sig')), as_attachment=True, filename=f'{Path(document.name).stem}-{name}.csv', content_type='text/csv; charset=utf-8')
    finally:
        workbook.close()


@require_GET
@api_permissions()
def project_version(request, kind, plan_id):
    from .cloud_projects import CloudUnavailable, cloud_project_reference, drive_pair_matches, has_unsynced_local_changes
    from .live_plans import revision_token
    plan = get_plan(kind, plan_id)
    if plan.draft_of_id:
        plan = plan.draft_of
    saved = SavedProject.objects.filter(pdf_plan_id=plan.pk).values('saved_at', 'cloud_status').first()
    current = saved['saved_at'].isoformat() if saved and saved['saved_at'] else ''
    known = request.GET.get('version', current)
    stale = bool(known and current and known != current)
    pending_upload = has_unsynced_local_changes(plan)
    result = {'stale': stale, 'remote': False, 'latest_version': current,
              'live_revision': revision_token(request.user, plan),
              'auto_save': bool(plan.auto_save),
              'refresh_url': reverse('refresh_project', args=[kind, plan.pk]), 'verified': True}
    if plan.cloud_origin and not pending_upload:
        from .cloud_projects import sync_mobile_workbook
        try:
            sync_mobile_workbook(plan, request.user)
        except (CloudUnavailable, ValidationError):
            pass
    if plan.cloud_origin and plan.cloud_workbook_version and not pending_upload:
        try:
            remote = cloud_project_reference(plan.cloud_origin)
            if remote and remote.get('excelId'):
                result['remote'] = not drive_pair_matches(plan, remote)
                result['stale'] = stale or result['remote']
            else:
                result.update(verified=False, warning='El par PDF y Excel no está disponible en la nube. Se conserva la copia descargada.')
        except CloudUnavailable:
            result.update(verified=False, warning='No se pudo comprobar la versión en la nube. Se conserva la última copia descargada.')
    return JsonResponse(result)


@require_POST
@api_permissions()
def refresh_project(request, kind, plan_id):
    from .cloud_projects import CloudUnavailable, cloud_project_reference, drive_pair_matches, has_unsynced_local_changes, open_cloud_project as restore
    from .models import LivePlanState
    plan = get_plan(kind, plan_id)
    if plan.draft_of_id:
        plan = plan.draft_of
    try:
        warning = ''
        restored = False
        if plan.cloud_origin:
            pending_upload = has_unsynced_local_changes(plan)
            if pending_upload:
                return JsonResponse({'plan': pdf_data(plan), 'warning': ''})
            from .cloud_projects import sync_mobile_workbook
            before_wb = (plan.workbook_id, plan.workbook.revision if plan.workbook_id else None)
            try:
                sync_mobile_workbook(plan, request.user)
            except (CloudUnavailable, ValidationError):
                pass
            after_wb = (plan.workbook_id, plan.workbook.revision if plan.workbook_id else None)
            wb_updated = after_wb != before_wb
            if plan.cloud_workbook_version:
                remote = cloud_project_reference(plan.cloud_origin)
                if remote and remote.get('excelId') and drive_pair_matches(plan, remote):
                    if wb_updated:
                        state, _ = LivePlanState.objects.get_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})
                        next_rev = state.revision + 1
                        LivePlanState.objects.filter(pk=state.pk).update(revision=next_rev, archived_revision=next_rev, editor=request.user)
                    return JsonResponse({'plan': pdf_data(plan), 'warning': ''})
            plan, warning = restore(plan.cloud_origin, request.user, replace_plan=plan)
            restored = True
        if not plan.auto_save:
            plan.auto_save = True
            plan.save(update_fields=['auto_save'])
        state, _ = LivePlanState.objects.get_or_create(pdf_plan=plan, defaults={'revision': 1, 'archived_revision': 1})
        if restored:
            next_rev = state.revision + 1
            LivePlanState.objects.filter(pk=state.pk).update(revision=next_rev, archived_revision=next_rev, editor=request.user)
        return JsonResponse({'plan': pdf_data(plan), 'warning': warning})
    except CloudUnavailable as exc:
        return error_response(exc, 503)
    except (ValidationError, OSError) as exc:
        return error_response(exc)
