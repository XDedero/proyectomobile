"""Web Push subscriptions and delivery through the maintenance worker."""
import base64
import json
import logging
import re
from collections import Counter
from contextlib import nullcontext
from datetime import timedelta
from functools import lru_cache
from hashlib import sha256
from threading import Event
from urllib.parse import urlsplit

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from django.conf import settings
from django.contrib.sessions.models import Session
from django.db import connection, transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from django.utils.crypto import salted_hmac
from py_vapid import Vapid
from pywebpush import WebPushException, webpush
from requests import Session as HttpSession, RequestException

from .models import DevicePushDelivery, DevicePushSubscription, MaintenanceNotification


logger = logging.getLogger(__name__)
DELIVERY_LIFETIME = timedelta(days=1)
RETRY_DELAY = timedelta(seconds=45)
PUSH_BATCH_SIZE = 40
PUSH_QUEUE_BATCH_SIZE = 200
DIGEST_THRESHOLD = 3
push_worker_wakeup = Event()
P256_ORDER = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
PUSH_HOSTS = ('fcm.googleapis.com', 'push.services.mozilla.com', 'push.apple.com',
              'notify.windows.com', 'wns.windows.com')
SUMMARY_GROUPS = {
    MaintenanceNotification.Kind.ALERT: ('mantención', 'mantenciones'),
    MaintenanceNotification.Kind.REMINDER: ('mantención', 'mantenciones'),
    MaintenanceNotification.Kind.RETRY: ('mantención', 'mantenciones'),
    MaintenanceNotification.Kind.CONFIRMED: ('confirmación', 'confirmaciones'),
    MaintenanceNotification.Kind.REVIEW: ('revisión', 'revisiones'),
    MaintenanceNotification.Kind.DEFECT: ('desperfecto', 'desperfectos'),
    MaintenanceNotification.Kind.REPAIR: ('arreglo', 'arreglos'),
    MaintenanceNotification.Kind.INSPECT: ('validación', 'validaciones'),
    MaintenanceNotification.Kind.LOW_STOCK: ('repuesto', 'repuestos'),
    MaintenanceNotification.Kind.GENERAL: ('anuncio', 'anuncios'),
    MaintenanceNotification.Kind.REPLY: ('mensaje', 'mensajes'),
}


def format_summary_body(kinds):
    counts = Counter()
    total = 0
    for kind in kinds:
        total += 1
        label = SUMMARY_GROUPS.get(kind, ('aviso', 'avisos'))
        counts[label] += 1
    if total == 0:
        return ''
    prefix = (
        'Tienes 1 aviso pendiente en el buzón'
        if total == 1
        else f'Tienes {total} avisos pendientes en el buzón'
    )
    if not counts:
        return f'{prefix}.'[:240]
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0][1]))
    parts = [f'{count} {singular if count == 1 else plural}' for (singular, plural), count in ordered[:3]]
    if len(ordered) > 3:
        parts.append('otros')
    return f"{prefix} ({', '.join(parts)})."[:240]


@lru_cache(maxsize=1)
def _private_key(secret):
    # A separate derivation keeps the push identity stable across Render deploys.
    digest = salted_hmac('reloncavi.web-push.v1', '', secret, algorithm='sha512').digest()
    scalar = int.from_bytes(digest, 'big') % (P256_ORDER - 1) + 1
    return ec.derive_private_key(scalar, ec.SECP256R1())


def public_key():
    raw = _private_key(settings.SECRET_KEY).public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _endpoint_host(endpoint):
    if not isinstance(endpoint, str) or len(endpoint) > 2048 or not re.fullmatch(r'[!-~]+', endpoint):
        raise ValueError('Invalid push endpoint')
    url = urlsplit(endpoint)
    host = url.hostname or ''
    if (url.scheme != 'https' or url.netloc not in (host, f'{host}:443') or not url.path or url.fragment
            or not any(host == domain or host.endswith('.' + domain) for domain in PUSH_HOSTS)):
        raise ValueError('Invalid push endpoint')
    return host


def _decode_key(value, size):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+={0,2}', value) or len(value) > 100:
        raise ValueError('Invalid subscription key')
    raw = base64.urlsafe_b64decode(value.rstrip('=') + '=' * (-len(value.rstrip('=')) % 4))
    if len(raw) != size:
        raise ValueError('Invalid subscription key')
    return raw


def validate_subscription(data):
    if not isinstance(data, dict) or not isinstance(data.get('keys'), dict):
        raise ValueError('Invalid subscription')
    endpoint, keys = data.get('endpoint'), data['keys']
    _endpoint_host(endpoint)
    p256dh, auth = keys.get('p256dh'), keys.get('auth')
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _decode_key(p256dh, 65))
    _decode_key(auth, 16)
    return {'endpoint': endpoint, 'public_key': p256dh, 'auth_secret': auth}


def reset_push(notifications):
    notifications.update(push_state=MaintenanceNotification.PushState.PENDING)
    DevicePushDelivery.objects.filter(notification__in=notifications).delete()


@transaction.atomic
def _queue_pending_notifications():
    notices = MaintenanceNotification.objects.filter(push_state=MaintenanceNotification.PushState.PENDING).exclude(
        kind=MaintenanceNotification.Kind.UPDATE,
    )
    subscriptions = DevicePushSubscription.objects.filter(recipient_id=OuterRef('recipient_id'))
    notices = notices.filter(Exists(subscriptions), MaintenanceNotification.inbox_visibility())
    batch = notices.order_by('-day', '-pk').select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked)
    by_recipient = {}
    queued_count = 0
    for notification_id, recipient_id in batch.values_list('pk', 'recipient_id')[:PUSH_QUEUE_BATCH_SIZE]:
        by_recipient.setdefault(recipient_id, []).append(notification_id)
        queued_count += 1
    if not by_recipient:
        return False
    now = timezone.now()
    subscriptions = DevicePushSubscription.objects.filter(recipient_id__in=by_recipient).values_list('pk', 'recipient_id')
    deliveries = [
        DevicePushDelivery(notification_id=item_id, subscription_id=subscription_id,
                           available_at=now, expires_at=now + DELIVERY_LIFETIME)
        for subscription_id, recipient_id in subscriptions
        for item_id in by_recipient[recipient_id]
    ]
    DevicePushDelivery.objects.bulk_create(deliveries, ignore_conflicts=True, batch_size=500)
    MaintenanceNotification.objects.filter(pk__in={delivery.notification_id for delivery in deliveries}).update(
        push_state=MaintenanceNotification.PushState.QUEUED,
    )
    return queued_count == PUSH_QUEUE_BATCH_SIZE


class _PushSession(HttpSession):
    def post(self, url, data=None, json=None, **kwargs):
        return super().post(url, data=data, json=json, allow_redirects=False, **kwargs)


def _send_payload(subscription, payload, topic, ttl):
    host = _endpoint_host(subscription.endpoint)
    headers = {'Topic': topic, 'Urgency': 'normal'}
    if host.endswith(('.notify.windows.com', '.wns.windows.com')):
        headers.update({'X-WNS-Type': 'wns/raw', 'Content-Type': 'application/octet-stream'})
    with _PushSession() as http:
        webpush(
            {'endpoint': subscription.endpoint, 'keys': {'p256dh': subscription.public_key, 'auth': subscription.auth_secret}},
            data=json.dumps(payload, ensure_ascii=False),
            vapid_private_key=Vapid(private_key=_private_key(settings.SECRET_KEY)),
            vapid_claims={'sub': settings.WEB_PUSH_CONTACT}, headers=headers, ttl=ttl,
            timeout=5, requests_session=http,
        )


def _send(delivery, ttl, schema):
    item, subscription = delivery.notification, delivery.subscription
    topic = sha256(f'{schema}:{item.pk}'.encode()).hexdigest()[:32]
    body = item.button_name
    if not item.button_deleted:
        body = item.message or (f'{item.button_name} · Vence el {item.due_date:%d-%m-%Y}' if item.due_date else body)
    payload = {
        'title': 'Botón borrado' if item.button_deleted else item.title or item.get_kind_display(),
        'body': body[:240],
        'tag': topic,
    }
    _send_payload(subscription, payload, topic, ttl)


def _send_digest(subscription, notices, ttl, schema):
    topic = sha256(f'{schema}:digest:{subscription.recipient_id}'.encode()).hexdigest()[:32]
    count = len(notices)
    payload = {
        'title': f'Tienes {count} avisos en el buzón',
        'body': format_summary_body(item.kind for item in notices),
        'tag': topic,
    }
    _send_payload(subscription, payload, topic, ttl)


def _send_summary(subscription, title, body, ttl, schema):
    topic = sha256(f'{schema}:activation:{subscription.pk}'.encode()).hexdigest()[:32]
    payload = {'title': title[:120], 'body': body[:240], 'tag': topic}
    _send_payload(subscription, payload, topic, ttl)


def _active_session_keys(keys, schema):
    from .tenant_runtime import using_schema

    central = using_schema(settings.PLANOS_DATABASE_SCHEMA) if schema else nullcontext()
    with central:
        return set(Session.objects.filter(session_key__in=keys, expire_date__gt=timezone.now())
                   .values_list('session_key', flat=True))


def _mark_notices_sent_if_delivered(notice_ids):
    if not notice_ids:
        return
    ids = sorted(set(notice_ids))
    still_pending = set()
    for offset in range(0, len(ids), 500):
        chunk = ids[offset:offset + 500]
        still_pending.update(
            DevicePushDelivery.objects.filter(notification_id__in=chunk).values_list('notification_id', flat=True),
        )
    done_ids = [nid for nid in ids if nid not in still_pending]
    for offset in range(0, len(done_ids), 500):
        MaintenanceNotification.objects.filter(pk__in=done_ids[offset:offset + 500]).update(
            push_state=MaintenanceNotification.PushState.SENT,
        )


def _deliver_activation_summaries(*, schema=None):
    now = timezone.now()
    ready = list(
        DevicePushSubscription.objects.filter(pending_summary__gt='', summary_available_at__lte=now)
        .order_by('summary_available_at', 'pk')[:PUSH_BATCH_SIZE]
    )
    if not ready:
        return False
    active = _active_session_keys({sub.session_key for sub in ready}, schema)
    ttl = int(DELIVERY_LIFETIME.total_seconds())
    for subscription in ready:
        current_now = timezone.now()
        claimed = DevicePushSubscription.objects.filter(
            pk=subscription.pk, pending_summary=subscription.pending_summary, summary_available_at__lte=current_now,
        ).update(summary_available_at=current_now + RETRY_DELAY)
        if not claimed:
            continue
        if subscription.session_key not in active:
            subscription.delete()
            continue
        try:
            _send_summary(subscription, 'Notificaciones activadas', subscription.pending_summary, ttl, schema)
        except WebPushException as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (404, 410):
                subscription.delete()
                continue
            logger.warning('Web Push provider rejected activation summary %s (HTTP %s).', subscription.pk, status)
            if status in (408, 429) or status is None or status >= 500:
                continue
        except RequestException:
            logger.warning('Web Push provider unavailable for activation summary %s.', subscription.pk)
            continue
        except ValueError:
            logger.warning('Invalid Web Push data for activation summary %s.', subscription.pk)
        DevicePushSubscription.objects.filter(
            pk=subscription.pk, pending_summary=subscription.pending_summary,
        ).update(pending_summary='', summary_available_at=None)
    return len(ready) == PUSH_BATCH_SIZE


def _deliver_single(delivery, pending, ttl, schema):
    notice_id = delivery.notification_id
    try:
        _send(delivery, ttl, schema)
    except WebPushException as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status in (404, 410):
            delivery.subscription.delete()
            _mark_notices_sent_if_delivered([notice_id])
            return
        logger.warning('Web Push provider rejected delivery %s (HTTP %s).', delivery.pk, status)
        if status in (408, 429) or status is None or status >= 500:
            return
    except RequestException:
        logger.warning('Web Push provider unavailable for delivery %s.', delivery.pk)
        return
    except ValueError:
        logger.warning('Invalid Web Push data for delivery %s.', delivery.pk)
    else:
        with transaction.atomic():
            if delivery.delete()[0]:
                _mark_notices_sent_if_delivered([notice_id])
        return
    delivery.delete()
    _mark_notices_sent_if_delivered([notice_id])


def deliver_push_notifications(*, schema=None):
    from .maintenance_alerts import prune_expired_notifications
    prune_expired_notifications()
    expired_qs = DevicePushDelivery.objects.filter(expires_at__lte=timezone.now())
    expired_notice_ids = list(expired_qs.values_list('notification_id', flat=True).distinct()[:500])
    if expired_notice_ids:
        expired_qs.delete()
        _mark_notices_sent_if_delivered(expired_notice_ids)
    more_summaries = _deliver_activation_summaries(schema=schema)
    more_to_queue = _queue_pending_notifications()
    now = timezone.now()
    ready_sub_ids = list(
        DevicePushDelivery.objects.filter(available_at__lte=now)
        .order_by('subscription_id')
        .values_list('subscription_id', flat=True)
        .distinct()[:PUSH_BATCH_SIZE]
    )
    if not ready_sub_ids:
        if more_summaries or more_to_queue:
            push_worker_wakeup.set()
        return
    pending = DevicePushDelivery.objects.filter(subscription_id__in=ready_sub_ids, available_at__lte=now)
    rows = list(pending.select_related('notification', 'subscription').order_by(
        'subscription_id', '-notification__day', '-notification__pk',
    ))
    if not rows:
        if more_summaries or more_to_queue:
            push_worker_wakeup.set()
        return
    grouped = {}
    for delivery in rows:
        grouped.setdefault(delivery.subscription_id, []).append(delivery)
    active = _active_session_keys({delivery.subscription.session_key for delivery in rows}, schema)
    for group in grouped.values():
        subscription = group[0].subscription
        if subscription.session_key not in active:
            dropped_notice_ids = [d.notification_id for d in group]
            subscription.delete()
            _mark_notices_sent_if_delivered(dropped_notice_ids)
            continue
        live_group = []
        expired_ids = []
        expired_group_notices = []
        check_now = timezone.now()
        for delivery in group:
            if delivery.expires_at <= check_now:
                expired_ids.append(delivery.pk)
                expired_group_notices.append(delivery.notification_id)
            else:
                live_group.append(delivery)
        if expired_ids:
            DevicePushDelivery.objects.filter(pk__in=expired_ids).delete()
            _mark_notices_sent_if_delivered(expired_group_notices)
        if not live_group:
            continue
        if len(live_group) <= DIGEST_THRESHOLD:
            for delivery in live_group:
                if not DevicePushDelivery.objects.filter(pk=delivery.pk, available_at__lte=timezone.now()).update(
                    available_at=timezone.now() + RETRY_DELAY,
                ):
                    continue
                ttl = int((delivery.expires_at - timezone.now()).total_seconds())
                if ttl <= 0:
                    delivery.delete()
                    continue
                _deliver_single(delivery, pending, ttl, schema)
            continue
        # Atomically claim the whole group so concurrent workers cannot double-send a digest.
        delivery_ids = [delivery.pk for delivery in live_group]
        with transaction.atomic():
            claim_now = timezone.now()
            claimed_ids = list(
                DevicePushDelivery.objects.filter(pk__in=delivery_ids, available_at__lte=claim_now)
                .select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked)
                .values_list('pk', flat=True)
            )
            if claimed_ids:
                for offset in range(0, len(claimed_ids), 500):
                    DevicePushDelivery.objects.filter(pk__in=claimed_ids[offset:offset + 500]).update(
                        available_at=claim_now + RETRY_DELAY,
                    )
        claimed_set = set(claimed_ids)
        claimed_group = [delivery for delivery in live_group if delivery.pk in claimed_set]
        if not claimed_group:
            continue
        if len(claimed_group) <= DIGEST_THRESHOLD:
            for delivery in claimed_group:
                ttl = int((delivery.expires_at - timezone.now()).total_seconds())
                if ttl <= 0:
                    delivery.delete()
                    continue
                _deliver_single(delivery, pending, ttl, schema)
            continue
        ttl = min(int((delivery.expires_at - timezone.now()).total_seconds()) for delivery in claimed_group)
        if ttl <= 0:
            DevicePushDelivery.objects.filter(pk__in=claimed_ids).delete()
            _mark_notices_sent_if_delivered([delivery.notification_id for delivery in claimed_group])
            continue
        try:
            _send_digest(subscription, [delivery.notification for delivery in claimed_group], ttl, schema)
        except WebPushException as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status in (404, 410):
                subscription.delete()
                _mark_notices_sent_if_delivered([delivery.notification_id for delivery in claimed_group])
                continue
            logger.warning('Web Push provider rejected digest for subscription %s (HTTP %s).', subscription.pk, status)
            if status in (408, 429) or status is None or status >= 500:
                continue
        except RequestException:
            logger.warning('Web Push provider unavailable for digest on subscription %s.', subscription.pk)
            continue
        except ValueError:
            logger.warning('Invalid Web Push data for digest on subscription %s.', subscription.pk)
        else:
            with transaction.atomic():
                for offset in range(0, len(claimed_ids), 500):
                    DevicePushDelivery.objects.filter(pk__in=claimed_ids[offset:offset + 500]).delete()
                _mark_notices_sent_if_delivered([delivery.notification_id for delivery in claimed_group])
            continue
        for offset in range(0, len(claimed_ids), 500):
            DevicePushDelivery.objects.filter(pk__in=claimed_ids[offset:offset + 500]).delete()
        _mark_notices_sent_if_delivered([delivery.notification_id for delivery in claimed_group])
    if len(ready_sub_ids) == PUSH_BATCH_SIZE or more_summaries or more_to_queue:
        push_worker_wakeup.set()
