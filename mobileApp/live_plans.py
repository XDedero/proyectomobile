"""Commit shared drawing operations and coalesce their portable cloud backups."""
from concurrent.futures import ThreadPoolExecutor
from threading import Lock, Timer
from time import monotonic, sleep
import logging
import re
import sys

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import OperationalError, close_old_connections, connection, transaction
from django.db.models import F
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_POST

from .authorization import api_permissions
from .models import LivePlanState, PdfPlan, SavedProject
from .tenant_runtime import capture_workspace, workspace

_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix='plan-backup')
_lock = Lock()
_scheduled = set()
_timers = {}
_first_queued = {}

IMMEDIATE_BACKUP_VIEWS = frozenset({
    'create_marker', 'delete_marker', 'plan_sectors', 'update_marker',
    'button_details', 'update_pdf_plan', 'assign_marker_workbook', 'workbook_save',
})

EDIT_VIEWS = {
    'project_display', 'plan_sectors', 'button_details', 'update_pdf_plan', 'create_marker',
    'update_marker', 'delete_marker', 'assign_marker_workbook', 'workbook_save',
    'assign_plan_listing', 'plan_workbook',
}


def backup_debounce_seconds():
    configured = getattr(settings, 'PLANOS_LIVE_BACKUP_DEBOUNCE_SECONDS', None)
    if configured is not None:
        return max(0.0, float(configured))
    return 0.0 if 'test' in sys.argv else 1.0


def cancel_pending_backup(state_id):
    company = workspace.get()
    key = (company.company_id if company else None, state_id)
    with _lock:
        timer = _timers.pop(key, None)
        _first_queued.pop(key, None)
    if timer is not None:
        timer.cancel()


def target(plan):
    return {'pdf_plan_id': plan.pk}


def _submit_backup(key, state_id):
    def work():
        close_old_connections()
        succeeded = False
        try:
            for _ in range(10):
                for attempt in range(4):
                    try:
                        backup(state_id)
                        break
                    except OperationalError as exc:
                        if 'locked' not in str(exc).lower() or attempt == 3:
                            raise
                        sleep(0.15 * (attempt + 1))
                if not LivePlanState.objects.filter(pk=state_id, revision__gt=F('archived_revision')).exists():
                    break
            succeeded = True
        except Exception:
            logging.getLogger(__name__).exception('Pending drawing backup %s', state_id)
        finally:
            with _lock:
                _scheduled.discard(key)
            still_pending = False
            if succeeded:
                try:
                    still_pending = LivePlanState.objects.filter(
                        pk=state_id, revision__gt=F('archived_revision'),
                    ).exists()
                except Exception:
                    still_pending = False
            close_old_connections()
            if still_pending:
                queue_backup(state_id)

    _workers.submit(capture_workspace(work))


def queue_backup(state_id, *, immediate=False):
    if connection.vendor == 'sqlite' and 'test' in sys.argv and getattr(settings, 'PLANOS_LIVE_BACKUP_DEBOUNCE_SECONDS', None) is None:
        return
    company = workspace.get()
    key = (company.company_id if company else None, state_id)
    delay = backup_debounce_seconds()
    if immediate or delay <= 0:
        with _lock:
            timer = _timers.pop(key, None)
            _first_queued.pop(key, None)
            if timer is not None:
                timer.cancel()
            if key in _scheduled:
                return
            _scheduled.add(key)
        _submit_backup(key, state_id)
        return

    with _lock:
        if key in _scheduled:
            return
        prior = _timers.pop(key, None)
        if prior is not None:
            prior.cancel()
        first_at = _first_queued.setdefault(key, monotonic())
        remaining_cap = max(0.0, (delay * 2.5) - (monotonic() - first_at))
        wait_s = min(delay, remaining_cap)
        if wait_s <= 0.01:
            _first_queued.pop(key, None)
            _scheduled.add(key)
            _submit_backup(key, state_id)
            return

        timer_holder = [None]

        def fire():
            with _lock:
                if _timers.get(key) is not timer_holder[0]:
                    return
                _timers.pop(key, None)
                _first_queued.pop(key, None)
                if key in _scheduled:
                    return
                _scheduled.add(key)
            _submit_backup(key, state_id)

        timer = Timer(wait_s, capture_workspace(fire))
        timer.daemon = True
        timer_holder[0] = timer
        _timers[key] = timer
        timer.start()


@transaction.atomic
def backup(state_id):
    from .project_views import persist_project

    state = LivePlanState.objects.filter(pk=state_id).first()
    if not state:
        return
    plan = PdfPlan.objects.select_for_update().filter(pk=state.pdf_plan_id).first()
    if not plan:
        return
    state.refresh_from_db()
    if state.archived_revision == state.revision:
        return
    target_revision = state.revision
    persist_project('pdf', plan, state.editor or plan.imported_by, live=True)
    LivePlanState.objects.filter(pk=state.pk).update(archived_revision=target_revision)


def changed(plan, user, *, immediate=False):
    state, _ = LivePlanState.objects.get_or_create(**target(plan))
    LivePlanState.objects.filter(pk=state.pk).update(revision=F('revision') + 1, editor=user)
    state.refresh_from_db(fields=['revision'])
    transaction.on_commit(lambda pk=state.pk, imm=immediate: queue_backup(pk, immediate=imm))
    return state.revision


def resume_backups(plan_targets=None):
    qs = LivePlanState.objects.filter(revision__gt=F('archived_revision'))
    if plan_targets is not None:
        if not plan_targets:
            return
        qs = qs.filter(pdf_plan_id__in=list(plan_targets))
    for pk in qs.values_list('pk', flat=True)[:50]:
        transaction.on_commit(lambda pk=pk: queue_backup(pk))


def edit(request, view, args, kwargs):
    from .authorization import _target, can_access_plan, workbook_plans
    from .project_service import plan_model
    from .project_views import project_sync_receipt

    if (view.__name__ in ('assign_plan_listing', 'assign_marker_workbook')
            and request.FILES.get('file') and request.POST.get('action') == 'inspect'):
        return view(request, *args, **kwargs)

    from .cloud_projects import CloudUnavailable, has_unsynced_local_changes, sync_mobile_workbook
    pre_obj, pre_book = _target(view.__name__, kwargs)
    if any(k in kwargs for k in ('marker_id', 'button_id')):
        pre_obj = pre_obj.plan
    pre_related = [pre_obj] if pre_obj else workbook_plans(pre_book) if pre_book else []
    for candidate in pre_related:
        if (not candidate.draft_of_id and candidate.auto_save and candidate.cloud_origin
                and isinstance(candidate.cloud_base_state, dict)
                and isinstance(candidate.cloud_base_state.get('mobile_workbook'), dict)
                and can_access_plan(request.user, candidate)
                and not has_unsynced_local_changes(candidate)
                and not candidate.drafts.filter(draft_dirty=True).exists()):
            try:
                sync_mobile_workbook(candidate, request.user)
            except (CloudUnavailable, ValidationError):
                pass

    with transaction.atomic():
        header = request.headers.get('X-Live-Plan')
        if header:
            # Bind queued operations to the original object, even when a numeric ID was reused.
            kind, _, key = header.partition('/')
            if kind != 'pdf':
                return JsonResponse({'error': 'Plano no válido.'}, status=400)
            plan = get_object_or_404(plan_model('pdf').objects.select_for_update(), cloud_key=key, draft_of__isnull=True)
            if not can_access_plan(request.user, plan):
                transaction.set_rollback(True)
                return JsonResponse({'error': 'No tiene acceso al plano.'}, status=403)
            try:
                receipt, new = project_sync_receipt(request.user, request.headers.get('X-Live-Token'))
            except ValidationError:
                transaction.set_rollback(True)
                return JsonResponse({'error': 'Identificador de operación no válido.'}, status=400)
            if not new:
                if receipt.kind != 'pdf' or receipt.plan_id != plan.pk:
                    transaction.set_rollback(True)
                    return JsonResponse({'error': 'La operación pertenece a otro plano.'}, status=409)
                rev = LivePlanState.objects.filter(**target(plan)).values_list('revision', flat=True).first() or 0
                headers = {'X-Live-Applied': str(receipt.token)}
                if rev:
                    headers['X-Live-Revision'] = str(rev)
                return JsonResponse({'already_applied': True}, headers=headers)
            if not plan.auto_save:
                plan.auto_save = True
                plan.save(update_fields=['auto_save'])
        obj, book = _target(view.__name__, kwargs)
        if any(k in kwargs for k in ('marker_id', 'button_id')):
            obj = obj.plan
        related = [obj] if obj else workbook_plans(book) if book else []
        if header and plan not in related:
            transaction.set_rollback(True)
            return JsonResponse({'error': 'El elemento ya no pertenece al plano.'}, status=409)
        if not header:
            for related_plan in related:
                if not related_plan.draft_of_id:
                    locked_plan = get_object_or_404(
                        type(related_plan).objects.select_for_update().only('pk', 'auto_save'),
                        pk=related_plan.pk,
                    )
                    if not locked_plan.auto_save:
                        locked_plan.auto_save = True
                        locked_plan.save(update_fields=['auto_save'])
                        related_plan.auto_save = True
        response = view(request, *args, **kwargs)
        if response.status_code >= 300:
            transaction.set_rollback(True)
            return response
        if header:
            receipt.kind, receipt.plan_id = 'pdf', plan.pk
            receipt.save(update_fields=['kind', 'plan_id'])
            response['X-Live-Applied'] = str(receipt.token)
        latest_revision = 0
        immediate_backup = view.__name__ in IMMEDIATE_BACKUP_VIEWS
        for related_plan in related:
            if not related_plan.draft_of_id:
                if not related_plan.auto_save:
                    related_plan.auto_save = True
                    type(related_plan).objects.filter(pk=related_plan.pk).update(auto_save=True)
                latest_revision = max(latest_revision, changed(related_plan, request.user, immediate=immediate_backup))
        if latest_revision:
            response['X-Live-Revision'] = str(latest_revision)
        return response


def revision_token(user, plan, state=None):
    from .authorization import plan_edit_grant
    if state is None:
        state = LivePlanState.objects.filter(**target(plan)).values('revision').first()
    rev = state['revision'] if state else 0
    level, allowed_sector = plan_edit_grant(user, plan)
    return f'{rev}.{int(bool(plan.auto_save))}.{level or ""}.{allowed_sector}'


_CLOUD_ORIGIN_RE = re.compile(r'^[A-Za-z0-9_-]{1,128}$')


def find_plan_or_replacement(plan_id, *, cloud_key='', cloud_origin='', queryset=None):
    """Resolve a live plan by primary key, falling back to its cloud identity after a row refresh."""
    qs = queryset if queryset is not None else PdfPlan.objects.all()
    plan = qs.filter(pk=plan_id, draft_of__isnull=True).first()
    if plan is not None:
        return plan, False
    key = (cloud_key or '').strip() if isinstance(cloud_key, str) else ''
    if key and len(key) <= 80:
        plan = qs.filter(cloud_key=key, draft_of__isnull=True).order_by('-id').first()
        if plan is not None:
            return plan, True
    origin = (cloud_origin or '').strip() if isinstance(cloud_origin, str) else ''
    if origin and _CLOUD_ORIGIN_RE.match(origin):
        plan = qs.filter(cloud_origin=origin, draft_of__isnull=True).order_by('-id').first()
        if plan is not None:
            return plan, True
    return None, False


@require_GET
@never_cache
def changes(request, kind, plan_id):
    from .authorization import can_access_plan, capabilities
    from .pdf_views import pdf_data

    if not request.user.is_authenticated or kind != 'pdf':
        return HttpResponse(status=403)
    base_fields = ('id', 'auto_save', 'sectors', 'cloud_key', 'draft_of_id', 'imported_by_id', 'owner_username', 'cloud_origin', 'cloud_base_state')
    plan, replaced = find_plan_or_replacement(
        plan_id,
        cloud_key=request.GET.get('cloud_key', ''),
        cloud_origin=request.GET.get('cloud_origin', ''),
        queryset=PdfPlan.objects.only(*base_fields),
    )
    if plan is None:
        return HttpResponse(status=404)
    if not can_access_plan(request.user, plan):
        return HttpResponse(status=403)
    state = LivePlanState.objects.filter(**target(plan)).values('pk', 'revision', 'archived_revision').first()
    if state and state['revision'] != state['archived_revision']:
        transaction.on_commit(lambda pk=state['pk']: queue_backup(pk))
    has_mobile_wb = bool(
        isinstance(plan.cloud_base_state, dict)
        and isinstance(plan.cloud_base_state.get('mobile_workbook'), dict)
    )
    revision = revision_token(request.user, plan, state=state)
    if not replaced and not has_mobile_wb and request.GET.get('since') == revision:
        return HttpResponse(status=204)
    full_qs = PdfPlan.objects.select_related('workbook', 'listing', 'imported_by')
    full_plan, refetched_replaced = find_plan_or_replacement(
        plan.pk, cloud_key=plan.cloud_key, cloud_origin=plan.cloud_origin, queryset=full_qs,
    )
    if full_plan is None:
        return HttpResponse(status=404)
    replaced = replaced or refetched_replaced
    if not can_access_plan(request.user, full_plan):
        return HttpResponse(status=403)
    wb_updated = False
    if full_plan.cloud_origin:
        from .cloud_projects import CloudUnavailable, sync_mobile_workbook
        before_wb = (full_plan.workbook_id, full_plan.workbook.revision if full_plan.workbook_id else None)
        try:
            if sync_mobile_workbook(full_plan, request.user):
                after_wb = (full_plan.workbook_id, full_plan.workbook.revision if full_plan.workbook_id else None)
                wb_updated = after_wb != before_wb
                reloaded, reloaded_replaced = find_plan_or_replacement(
                    full_plan.pk, cloud_key=full_plan.cloud_key, cloud_origin=full_plan.cloud_origin, queryset=full_qs,
                )
                if reloaded is not None:
                    full_plan = reloaded
                    replaced = replaced or reloaded_replaced
        except (CloudUnavailable, ValidationError):
            pass
    if wb_updated:
        state_obj, _ = LivePlanState.objects.get_or_create(**target(full_plan), defaults={'revision': 1, 'archived_revision': 1})
        next_rev = state_obj.revision + 1
        LivePlanState.objects.filter(pk=state_obj.pk).update(revision=next_rev, archived_revision=next_rev, editor=request.user)
        revision = revision_token(request.user, full_plan, state={'revision': next_rev})
    elif replaced:
        revision = revision_token(request.user, full_plan)
    data = pdf_data(full_plan)
    data['permissions'] = capabilities(request.user, full_plan)
    for button in data.get('markers', []):
        button['can_edit'] = data['permissions']['can_change_plan']
    payload = {'revision': revision, 'plan': data}
    if replaced:
        payload['replaced_plan_id'] = plan_id
    return JsonResponse(payload)


@require_POST
@api_permissions()
def toggle_auto_save(request, kind, plan_id):
    from .authorization import can_edit_plan_fully, owns_plan
    from .access import is_administrator
    from .pdf_views import error_response, json_body, pdf_data
    from .plan_drafts import PERMISSION_CHANGED, publish_draft
    from .project_views import get_plan, persist_project

    target_plan = get_plan(kind, plan_id)
    original = target_plan.draft_of if target_plan.draft_of_id else target_plan
    if not (can_edit_plan_fully(request.user, original) and (is_administrator(request.user) or owns_plan(request.user, original))):
        return error_response('Solo un administrador o el dueño del plano puede cambiar el auto guardado.', status=403)
    try:
        enabled = json_body(request).get('auto_save')
        if type(enabled) is not bool:
            raise ValidationError('Indique si desea mantener el auto guardado.')
        if not enabled:
            return error_response('El auto guardado es obligatorio en todos los planos y no puede desactivarse.', status=400)
        with transaction.atomic():
            original = get_object_or_404(PdfPlan.objects.select_for_update(), pk=original.pk)
            published_dirty = False
            if target_plan.draft_of_id == original.pk and target_plan.draft_user_id == request.user.pk:
                working = get_object_or_404(PdfPlan.objects.select_for_update(), pk=target_plan.pk)
                published_dirty = bool(working.draft_dirty)
                if published_dirty:
                    original = publish_draft(working, request.user)
                original.drafts.filter(draft_user=request.user).delete()
            original.drafts.update(draft_version=PERMISSION_CHANGED)
            if not original.auto_save:
                original.auto_save = True
                original.save(update_fields=['auto_save'])
            needs_sync_save = published_dirty or not SavedProject.objects.filter(**target(original)).exists()
            state, _ = LivePlanState.objects.get_or_create(**target(original))
            was_archived = state.revision == state.archived_revision
            LivePlanState.objects.filter(pk=state.pk).update(revision=F('revision') + 1, editor=request.user)
            state.refresh_from_db()
            if needs_sync_save:
                cancel_pending_backup(state.pk)
                persist_project('pdf', original, request.user, live=True)
                LivePlanState.objects.filter(pk=state.pk).update(archived_revision=state.revision)
            elif was_archived:
                LivePlanState.objects.filter(pk=state.pk).update(archived_revision=state.revision)
            elif state.revision != state.archived_revision:
                transaction.on_commit(lambda pk=state.pk: queue_backup(pk))
            return JsonResponse({'auto_save': True, 'plan': pdf_data(original)})
    except ValidationError as exc:
        return error_response(exc, status=409 if getattr(exc, 'code', '') == 'draft_conflict' else 400)
