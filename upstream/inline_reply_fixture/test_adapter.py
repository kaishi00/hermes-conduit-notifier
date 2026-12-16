"""Unit checks of the fixture policy, not production route/authorization tests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import unittest

from .adapter import FixtureTurns
from .producers.fixture_weather import render as weather
from .producers.fixture_inventory import render as inventory


class FixturePolicyTests(unittest.TestCase):
    def setUp(self):
        self.w = dict(task_id='weather-task', session_id='same-chat', turn_id='weather-turn', platform='api_server')
        self.i = dict(task_id='stock-task', session_id='same-chat', turn_id='stock-turn', platform='api_server')
        self.turns = FixtureTurns({'weather-task': ['same-chat', 'private_chat'],
                                   'stock-task': ['same-chat', 'private_chat'],
                                   'room-task': ['same-chat', 'private_room']},
                                  {'fixture_weather': weather, 'fixture_inventory': inventory})

    def queue_weather(self, event=None, **changes):
        call = dict(tool_name='fixture_weather', args={'inline_preview': True}, status='ok')
        self.turns.observe(**(event or self.w), **(call | changes))

    def finish(self, event=None, rewritten=None):
        return self.turns.finish(rewritten, **(event or self.w), response_text='Plain fallback.')

    def test_rewrite_precedes_attachment_and_reply_is_consumed_once(self):
        self.turns.begin(**self.w)
        self.queue_weather()
        self.assertEqual(self.finish(rewritten='Rewritten by notifier.'), weather({}) + '\n\nRewritten by notifier.')
        self.assertEqual(self.finish(rewritten='Rewritten by notifier.'), 'Rewritten by notifier.')

    def test_unlisted_or_denied_admission_leaves_rewrite_intact(self):
        for task in ('unknown-task', 'room-task'):
            with self.subTest(task=task):
                event = dict(self.w, task_id=task)
                self.turns.begin(**event)
                self.queue_weather(event, result='arbitrary tool-result text')
                self.assertEqual(self.finish(event, rewritten='Normal rewrite.'), 'Normal rewrite.')

    def test_only_exact_successful_opt_in_can_queue(self):
        self.turns.begin(**self.w)
        self.queue_weather(dict(self.w, task_id='stock-task'))
        self.queue_weather(dict(self.w, turn_id='another-turn'))
        self.queue_weather(status='error')
        self.queue_weather(args={'inline_preview': 'true'})
        self.queue_weather(args={'inline_preview': True}, tool_name='different-tool')
        self.assertIsNone(self.finish())

    def test_cancelled_turn_cannot_leak_to_next_turn_or_be_replayed(self):
        self.turns.begin(**self.w)
        self.queue_weather()
        self.turns.end(**self.w)  # synthetic cancellation, not a Hermes cancellation contract
        self.queue_weather()
        self.assertIsNone(self.finish())
        another_turn = dict(self.w, turn_id='another-turn')
        self.turns.begin(**another_turn)
        self.queue_weather(another_turn)
        self.assertIsNone(self.finish(another_turn))

    def test_parallel_turn_ids_do_not_exchange_producer_content(self):
        barrier = Barrier(2)

        def turn(event, tool, data):
            self.turns.begin(**event)
            self.turns.observe(**event, tool_name=tool, args=dict(data, inline_preview=True), status='ok')
            barrier.wait(timeout=5)
            return self.finish(event)

        with ThreadPoolExecutor(max_workers=2) as pool:
            forecast = pool.submit(turn, self.w, 'fixture_weather', {})
            stock = pool.submit(turn, self.i, 'fixture_inventory', {'item': 'Washers & bolts', 'count': 42})
            self.assertIn('18°C', forecast.result())
            self.assertIn('Washers &amp; bolts: <strong id="count">42</strong>', stock.result())
            self.assertNotIn('18°C', stock.result())

    def test_wrong_final_platform_drops_card_and_preserves_rewrite(self):
        self.turns.begin(**self.w)
        self.queue_weather()
        self.assertEqual(self.finish(dict(self.w, platform='voice'), rewritten='Normal voice.'), 'Normal voice.')
        self.assertIsNone(self.finish())

    def test_missing_or_blank_reply_does_not_become_card(self):
        self.turns.begin(**self.w)
        self.queue_weather()
        self.assertIsNone(self.turns.finish(None, **self.w, response_text='\n '))
        self.assertIsNone(self.finish())


if __name__ == '__main__':
    unittest.main()
