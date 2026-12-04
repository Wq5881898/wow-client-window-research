import threading
import unittest
from client_timed_key import TimedKey
from client_route_retreat import retreat_with_handoff


class TimedKeyTests(unittest.TestCase):
    def test_release_while_sampler_still_blocked(self):
        released = threading.Event()
        with TimedKey(lambda down: released.set() if not down else None, .03) as lease:
            self.assertTrue(released.wait(1), 'release must not wait for screenshot')
            self.assertTrue(lease.expired.is_set())

    def test_expired_deadline_cannot_repress(self):
        calls = []
        with TimedKey(calls.append, .03, press=False) as lease:
            lease.set(True)
            self.assertTrue(lease.expired.wait(1))
            lease.set(True)
        self.assertEqual(calls, [True, False])

    def test_exception_transfers_to_handoff(self):
        calls = []
        def broken():
            raise ValueError('capture failed')
        result = retreat_with_handoff(broken, lambda _: None, lambda *_: None,
                                      [], turn_rate=2,
                                      handoff=lambda result: calls.append(result['reason']))
        self.assertFalse(result['resolved'])
        self.assertEqual(calls, ['retreat_exception'])
