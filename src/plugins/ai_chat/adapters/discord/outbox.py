"""Discord plans and native attempts on the shared outbox and receipt ledger."""
import json
from dataclasses import asdict

from ...application.vm_sessions import VMSource
from ...platform_delivery.identity_store import snapshot

from ...delivery_types import OutboxInvariantError, digest, stable_json
from ...platform_delivery.outbox import OutboxStore, enqueue_plan, stored_body
from ...platform_delivery.conversation_control import permitted, state
from ...platform_types import ActorKey, EndpointKey
from ...message_ir import MessageBody, MediaNode, body_to_json
from .renderer import render_plan


class DiscordOutbox(OutboxStore):
    vm_sessions = None

    def _vm_admitted(self, cursor, endpoint, actor, source):
        author = snapshot(cursor, endpoint.account)
        if (not isinstance(source, VMSource) or source.endpoint != endpoint or self.vm_sessions is None
                or author is None or author.bot_actor != actor):
            raise OutboxInvariantError('vm_source_unavailable')
        self.vm_sessions.check(cursor, source)
        return True

    def _enqueue_plan(self, cursor, *, rendered, requester, logical_key, source_native_message_id='',
                      control_reply_id=None, source_proof=None, source_generation=None, **request):
        endpoint = rendered.endpoint

        def authorize(cursor, endpoint, row):
            admitted = (self._vm_admitted(cursor, endpoint, requester, source_proof)
                        if requester.identity_kind == 'bot' else self.admission(cursor, endpoint, requester))
            if not admitted:
                raise OutboxInvariantError('discord_not_admitted')
            return row

        def freeze(_):
            manifest = stable_json({'v': 1, 'texts': rendered.texts, 'reply_to': source_native_message_id,
                **({'vm_source': {k: v for k, v in asdict(source_proof).items() if k != 'endpoint'}}
                   if isinstance(source_proof, VMSource) else {})})
            base = [endpoint.account.key, endpoint.key, logical_key]
            key = 'dp1:' + digest(stable_json(base))
            parts = tuple('dp1:' + digest(stable_json([*base, i])) for i in range(len(rendered.texts)))
            return manifest, key, parts, rendered.texts

        def conversation(cursor, endpoint, row):
            current = state(cursor, endpoint)
            if not permitted(cursor, endpoint, canonical=request.get('source_canonical_message_id'),
                             generation=source_generation, commands=True):
                raise OutboxInvariantError('conversation_stopped')
            return current['stop_generation']

        return enqueue_plan(cursor, requester=requester, logical_key=logical_key,
            source_native_message_id=source_native_message_id,
            parts=lambda: (endpoint, rendered.bodies), authorize=authorize, freeze=freeze,
            conversation=conversation, **request)

    def _render_media(self, endpoint, filename):
        from ...message_ir import TextNode
        return render_plan(MessageBody((TextNode(0, '文件：' + filename),)), endpoint)

    def _media_request_matches(self, manifest, job_request):
        return json.loads(manifest).get('job_request') == job_request

    def _media_content(self, *, uploaded, filename, sha256, byte_size, mime,
                       source_native_message_id, job_request):
        media = uploaded.descriptor()
        if (media['sha256'], media['filename'], media['byte_size'], media['mime']) != (sha256, filename, byte_size, mime):
            raise OutboxInvariantError('discord_file_conflict')
        kind = next((k for k in ('image', 'video', 'audio') if mime.startswith(k + '/')), 'file')
        body = MessageBody((MediaNode(0, kind, name=filename, mime=mime, source_type='discord_file',
            raw_data={'sha256': sha256, 'size': byte_size}),))
        return stable_json({'v': 1, 'media': media, 'reply_to': source_native_message_id,
                            **({'job_request': job_request} if job_request is not None else {})}), body_to_json(body)

    def _freeze_media_manifest(self, cursor, plan_id, manifest):
        initial = cursor.execute('SELECT manifest_json FROM delivery_plans WHERE plan_id=?', (plan_id,)).fetchone()
        original, media = json.loads(initial['manifest_json']), json.loads(manifest)
        if 'vm_source' in original:
            media['vm_source'] = original['vm_source']
        return stable_json(media)

    def _prepare_target(self, cursor, token, row, now):
        endpoint = EndpointKey.parse(row['endpoint_key'])
        actor = ActorKey.parse(row['requester_actor_key'])
        route = cursor.execute('SELECT * FROM qq_official_endpoints WHERE endpoint_key=?', (endpoint.key,)).fetchone()
        return endpoint, actor, route

    def _prepare_authorized(self, cursor, token, row, endpoint, actor, route):
        admitted = self.admission(cursor, endpoint, actor)
        if actor.identity_kind == 'bot':
            plan = cursor.execute('SELECT manifest_json,manifest_digest FROM delivery_plans WHERE plan_id=?', (row['plan_id'],)).fetchone()
            try:
                if digest(plan['manifest_json']) != plan['manifest_digest']:
                    raise OutboxInvariantError('delivery_manifest_corrupt')
                admitted = self._vm_admitted(cursor, endpoint, actor,
                    VMSource(endpoint, **json.loads(plan['manifest_json'])['vm_source']))
            except (PermissionError, KeyError, TypeError, OutboxInvariantError):
                admitted = False
        allowed = (endpoint.account.key == token.account_key and route is not None
            and (route['generation'], route['route_epoch']) == (row['endpoint_generation'], row['route_epoch'])
            and route['membership_state'] == 'present' and route['binding_state'] == 'active' and admitted)
        return allowed, 'delivery_not_authorized'

    def _conversation_permitted(self, cursor, row, token):
        plan = cursor.execute('SELECT conversation_generation FROM delivery_plans WHERE plan_id=?', (row['plan_id'],)).fetchone()
        command = cursor.execute("SELECT 1 FROM qq_official_turn_executions WHERE plan_id=? AND execution_kind='command'",
                                 (row['plan_id'],)).fetchone()
        return permitted(cursor, EndpointKey.parse(row['endpoint_key']), canonical=row['source_canonical_message_id'],
            generation=plan['conversation_generation'], commands=bool(command))

    def _delivery_denial(self, cursor, token, row):
        endpoint, actor, route = self._prepare_target(cursor, token, row, int(self.clock()))
        allowed, reason = self._prepare_authorized(cursor, token, row, endpoint, actor, route)
        return None if allowed else reason

    def _prepare_payload(self, cursor, token, row, endpoint, now):
        plan = cursor.execute('SELECT manifest_json,manifest_digest FROM delivery_plans WHERE plan_id=?', (row['plan_id'],)).fetchone()
        if digest(plan['manifest_json']) != plan['manifest_digest']:
            raise OutboxInvariantError('delivery_manifest_corrupt')
        data = json.loads(plan['manifest_json'])
        if 'media' in data:
            media = data['media']
            node = stored_body(row).nodes[0]
            if (not isinstance(node, MediaNode) or (node.name, node.mime, node.raw_data) !=
                    (media['filename'], media['mime'], {'sha256': media['sha256'], 'size': media['byte_size']})):
                raise OutboxInvariantError('discord_file_conflict')
            content = '文件：' + media['filename']
        else:
            content = data['texts'][row['part_index']]
            if not 0 < len(content) <= 2000 or stored_body(row).nodes[0].text != content:
                raise OutboxInvariantError('discord_content_conflict')
        return stable_json({'content': content, 'nonce': digest(row['idempotency_key'])[:24],
            'enforce_nonce': True, 'allowed_mentions': {'parse': [], 'replied_user': False},
            'reply_to': (data['reply_to'] or None) if row['part_index'] == 0 else None,
            **({'media': data['media']} if 'media' in data else {})})

    def _attempt_fields(self):
        return dict(send_mode='native', window_id=None, msg_seq=None, window_charge_state='none')

    def capture_receipt(self, reservation, message):
        if message.author.id != self._author(reservation) or message.channel_id != reservation.endpoint.native_conversation_id.rsplit('/', 1)[-1]:
            raise OutboxInvariantError('discord_receipt_identity_conflict')
        return self.record_receipt(reservation, message.id)

    def _author(self, reservation):
        with self.deliveries.transaction() as cursor:
            row = cursor.execute('SELECT bot_actor_key FROM delivery_attempts WHERE attempt_id=?', (reservation.attempt_id,)).fetchone()
            return ActorKey.parse(row['bot_actor_key']).native_user_id

    def _projection(self, cursor, delivery):
        return stored_body(delivery), {}

    def _reply_target(self, cursor, attempt, delivery, endpoint):
        reference = json.loads(attempt['wire_payload_json'])['reply_to']
        return reference, None

    def _receipt_effects(self, cursor, **kwargs):
        pass
