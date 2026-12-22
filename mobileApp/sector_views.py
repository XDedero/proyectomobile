from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_http_methods

from .authorization import api_permissions, can_create_plan_sectors, can_edit_plan_fully
from .pdf_views import error_response, json_body
from .project_views import get_plan
from .sectors import clean_sectors


@require_http_methods(['GET', 'POST'])
@api_permissions(allow_add=True)
@transaction.atomic
def plan_sectors(request, kind, plan_id):
    plan = get_plan(kind, plan_id)
    if request.method == 'POST':
        plan = get_object_or_404(type(plan).objects.select_for_update(), pk=plan.pk)
        if not can_create_plan_sectors(request.user, plan):
            return error_response('Tu permiso sobre este plano solo permite agregar botones en el sector asignado.', 403)
        buttons = plan.markers
        can_edit = can_edit_plan_fully(request.user, plan)
        try:
            data = json_body(request)
            rows = list(plan.sectors)
            action = data.get('action')
            if action == 'save':
                sector = data.get('sector')
                cleaned = clean_sectors([sector], pages=len(plan.pages))[0]
                previous = next((row for row in rows if row['id'] == cleaned['id']), None)
                if (cleaned['shape'] == 'polygon' and len(cleaned['points']) != 8
                        and not (previous and previous.get('shape') == 'polygon'
                                 and len(previous.get('points') or []) == len(cleaned['points']))):
                    raise ValidationError('Marque ocho puntos distintos en el orden del contorno, sin cruzar los lados.')
                if previous and not can_edit:
                    return error_response('Necesitas edición total para modificar un sector existente.', 403)
                if previous != data.get('previous'):
                    return error_response('Este sector cambió en otra sesión. Cierre y vuelva a abrir Sectores.', 409)
                if previous and previous['page'] != cleaned['page'] and buttons.filter(sector_id=cleaned['id']).exists():
                    raise ValidationError('El sector tiene botones asignados en su página actual.')
                rows = [row for row in rows if row['id'] != cleaned['id']] + [cleaned]
            elif action == 'delete':
                if not can_edit:
                    return error_response('Necesitas edición total para eliminar un sector.', 403)
                identifier = str(UUID(data.get('id', '')))
                previous = next((row for row in rows if row['id'] == identifier), None)
                if previous != data.get('previous'):
                    return error_response('Este sector cambió en otra sesión. Cierre y vuelva a abrir Sectores.', 409)
                rows = [row for row in rows if row['id'] != identifier]
            else:
                raise ValidationError('Elija una acción válida para los sectores.')
            plan.sectors = clean_sectors(rows, pages=len(plan.pages))
            plan.save(update_fields=['sectors'])
            if action == 'delete':
                buttons.filter(sector_id=identifier).update(sector_id='')
                if not plan.draft_of_id:
                    from .models import PlanEditGrant
                    from .plan_drafts import PERMISSION_CHANGED
                    revoked = list(PlanEditGrant.objects.filter(
                        cloud_key=plan.cloud_key, level=PlanEditGrant.Level.SECTOR, sector_id=identifier,
                    ).values_list('user_id', flat=True))
                    if revoked:
                        plan.drafts.filter(draft_user_id__in=revoked).update(draft_version=PERMISSION_CHANGED)
        except (ValidationError, ValueError, TypeError, AttributeError) as exc:
            return error_response(exc)
    return JsonResponse({'sectors': plan.sectors, 'can_edit': can_edit_plan_fully(request.user, plan)})
