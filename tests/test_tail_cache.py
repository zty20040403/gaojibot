"""Turn-stable tail messages against real PostgreSQL, including snapshot gaps."""
from dataclasses import replace
from types import SimpleNamespace
import unittest

from src.plugins.ai_chat.agent_loop import _build_messages
from src.plugins.ai_chat.application.turn_context import turn_window
from src.plugins.ai_chat.conversation_window import ConversationStore, build_tail
from src.plugins.ai_chat.ledger import MessageLedger
from src.plugins.ai_chat.llm_gateway import _responses_request
from src.plugins.ai_chat.message_ir import MessageBody, TextNode
from src.plugins.ai_chat.platform_types import AccountKey, ActorKey, EndpointKey, InboundMessage
from src.plugins.ai_chat.timeline import is_noise, render_line
from src.plugins.ai_chat.turn_journal import TurnJournal
from tests.postgres_fixture import postgres_for_test
from tests.test_openai_responses import profile


class TailCacheTests(unittest.TestCase):
    def setUp(self):
        database = postgres_for_test(self, reset=True)
        self.ledger = MessageLedger(database)
        self.store = ConversationStore(database)
        self.journal = TurnJournal(database)
        for store in (self.ledger, self.store, self.journal):
            self.addCleanup(store.close)
        account = AccountKey('qq-official', 'TEST_APP', 'test')
        self.endpoint = EndpointKey(account, 'group', 'TEST_GROUP')
        self.actor = ActorKey(account, 'group_member', 'TEST_GROUP', 'TEST_MEMBER')
        self.scope = self.endpoint.scope
        self.app = SimpleNamespace(message_ledger=self.ledger, conversations=self.store, turn_journal=self.journal)
        self.ids = []

    def say(self, text, *, endpoint=None):
        endpoint = endpoint or self.endpoint
        message = self.ledger.record_message(
            endpoint.scope, native_message_id=f'TEST_MESSAGE_{len(self.ids)}',
            sender_native_user_id=self.actor.native_user_id, sender_display='TEST_MEMBER',
            body=MessageBody((TextNode(0, text),)), occurred_at=1000 + len(self.ids),
            actor=replace(self.actor, identity_namespace=endpoint.native_conversation_id), source_endpoint=endpoint,
        )
        self.ids.append(message.canonical_message_id)
        return message

    def start(self, trigger):
        return self.journal.start_turn(self.scope, trigger_canonical_message_id=trigger.canonical_message_id,
                                       objective='TEST question', provider='TEST_PROVIDER', model='TEST_MODEL')

    def window(self, trigger, turn=None, *, batch=()):
        inbound = InboundMessage(
            endpoint=self.endpoint, actor=self.actor, event_id=None, native_message_id=trigger.native_message_id,
            sender_display='TEST_MEMBER', platform_role='', body=trigger.body, mentions_bot=True,
            reply_to_native_message_id=None, occurred_at=trigger.occurred_at, reply_credential=None,
            batch_message_ids=batch,
        )
        return turn_window(self.app, inbound, SimpleNamespace(), journal_turn_id=turn.turn_id if turn else None)[0]

    def request(self, pieces, text='TEST volatile'):
        return _build_messages(text, system_prompt='TEST policy', group_context=pieces)

    def assert_lines(self, pieces, *, exclude=(), before=None):
        expected = '\n'.join(render_line(row, max_chars=2000) for row in
                             self.ledger.history(self.scope, after_id=self.store.tail_after(self.scope.key),
                                                 limit=3000, newest=True)
                             if row.canonical_message_id not in exclude
                             and (before is None or row.canonical_message_id < before) and not is_noise(row))
        self.assertEqual('\n'.join(pieces), expected)

    def test_consecutive_turns_extend_exact_message_prefix_without_merging(self):
        self.say('TEST old history')
        first_trigger = self.say('TEST first question')
        first_turn = self.start(first_trigger)
        first = self.request(self.window(first_trigger, first_turn), 'TEST first volatile')
        self.say('TEST answer and chatter')
        second_trigger = self.say('TEST second question')
        second_turn = self.start(second_trigger)
        second_pieces = self.window(second_trigger, second_turn)
        second = self.request(second_pieces, 'TEST second volatile')
        self.assertEqual(second[:-3], first[:-1])
        self.assertEqual(len(second), len(first) + 2)
        self.assertTrue(second[1]['content'].startswith('[聊天记录]\n'))
        self.assertNotIn('[聊天记录]', second[3]['content'])
        self.assert_lines(second_pieces, before=second_trigger.canonical_message_id)
        third_trigger = self.say('TEST third question')
        third = self.request(self.window(third_trigger, self.start(third_trigger)))
        self.assertEqual(third[:-3], second[:-1])
        # Responses retains every user-message boundary as well.
        wire1 = _responses_request(profile(), {'messages': first})['input']
        wire2 = _responses_request(profile(), {'messages': second})['input']
        self.assertEqual(wire2[:-3], wire1[:-1])

    def test_arrival_between_trigger_and_start_is_deferred_without_losing_lines(self):
        self.say('TEST old history')
        trigger = self.say('TEST question')
        late = self.say('TEST arrived before start')
        first = self.request(self.window(trigger, self.start(trigger)))
        self.assertNotIn(late.rendered_text, str(first))
        next_trigger = self.say('TEST next question')
        pieces = self.window(next_trigger, self.start(next_trigger))
        second = self.request(pieces)
        self.assertEqual(second[:-3], first[:-1])
        self.assertIn(late.rendered_text, second[-3]['content'])
        self.assert_lines(pieces, before=next_trigger.canonical_message_id)

    def test_batch_freezes_first_trigger_and_snapshot_and_never_merges_the_cuts(self):
        self.say('TEST old history')
        first_trigger = self.say('TEST first batched message')
        self.say('TEST interleaved chatter')
        last_trigger = self.say('TEST last batched message')
        late = self.say('TEST before batch start')
        turn = self.start(last_trigger)
        batch = (first_trigger.canonical_message_id, last_trigger.canonical_message_id)
        original = self.window(last_trigger, turn, batch=batch)
        self.assertEqual(len(original), 2)
        self.assert_lines(original, exclude=batch)
        self.say('TEST after snapshot')
        # A retry/restart cannot move either persisted boundary.
        self.assertEqual(self.window(last_trigger, turn, batch=batch), original)
        next_trigger = self.say('TEST next question')
        pieces = self.window(next_trigger, self.start(next_trigger))
        cuts = self.journal.tail_cut_points(self.scope, after_id=0)
        self.assertIn(first_trigger.canonical_message_id, cuts)
        self.assertNotIn(last_trigger.canonical_message_id, cuts)
        self.assertIn(late.canonical_message_id + 1, cuts)
        self.assertEqual(pieces[0], original[0])
        self.assert_lines(pieces, before=next_trigger.canonical_message_id)
        # Background delivery has no journal turn of its own but uses the same cuts.
        self.assertEqual(self.window(next_trigger), pieces)

    def test_truncation_and_clear_keep_only_visible_ordered_lines(self):
        for index in range(20):
            self.say(f'TEST history {index} ' + '字' * 50)
        first_trigger = self.say('TEST first question')
        self.window(first_trigger, self.start(first_trigger))
        for index in range(20):
            message = self.say(f'TEST later {index} ' + '字' * 50)
            if index % 5 == 0:
                self.window(message, self.start(message))
        pieces = build_tail(self.ledger, self.store, self.scope, high_tokens=600, journal=self.journal)
        anchor = self.store.tail_after(self.scope.key)
        self.assertGreater(anchor, 0)
        self.assert_lines(pieces)
        self.assertEqual(build_tail(self.ledger, self.store, self.scope, high_tokens=600,
                                    journal=self.journal), pieces)
        # Exactly the mark written by /clear: history remains available to tools.
        self.store.set_tail_after(self.scope.key, self.ids[-1])
        self.assertEqual(build_tail(self.ledger, self.store, self.scope, high_tokens=600, journal=self.journal), ())
        self.say('TEST after clear')
        trigger = self.say('TEST after clear question')
        pieces = self.window(trigger, self.start(trigger))
        self.assertEqual(len(pieces), 1)
        self.assert_lines(pieces, before=trigger.canonical_message_id)
        self.assertGreater(len(self.ledger.history(self.scope)), 2)

    def test_cut_points_are_scoped_and_use_existing_triggers_without_a_snapshot(self):
        self.say('TEST old history')
        trigger = self.say('TEST legacy trigger')
        self.start(trigger)
        other = replace(self.endpoint, native_conversation_id='TEST_OTHER_GROUP')
        other_trigger = self.say('TEST other trigger', endpoint=other)
        self.journal.start_turn(other.scope, trigger_canonical_message_id=other_trigger.canonical_message_id,
                                objective='TEST other', provider='TEST_PROVIDER', model='TEST_MODEL')
        self.assertEqual(self.journal.tail_cut_points(self.scope, after_id=0), [trigger.canonical_message_id])
        self.assertEqual(self.journal.tail_cut_points(self.scope, after_id=trigger.canonical_message_id), [])
        self.say('⚙ TEST filtered noise')
        self.say('TEST multiline\nTEST second line')
        pieces = build_tail(self.ledger, self.store, self.scope, high_tokens=10000, journal=self.journal)
        self.assertEqual(len(pieces), 2)
        self.assert_lines(pieces)
