"""Unit tests for the HR-004 global zero-chat kill-switch (`WOWCLIENT_NO_CHAT_TYPING`)."""
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from wowclient.town import is_chat_typing_disabled, send_chat_command


class TestZeroChatKillSwitch(unittest.TestCase):
    def test_blocks_send_chat_command_when_env_set(self):
        rt = mock.Mock()
        with mock.patch.dict(os.environ, {'WOWCLIENT_NO_CHAT_TYPING': '1'}):
            self.assertTrue(is_chat_typing_disabled())
            res = send_chat_command(rt, '/run print("hello")')
        self.assertFalse(res['ok'])
        self.assertEqual(res['reason'], 'chat_typing_disabled')
        rt.tap_key.assert_not_called()
        rt.type_text.assert_not_called()

    def test_allows_normal_path_when_env_unset(self):
        with mock.patch.dict(os.environ, {'WOWCLIENT_NO_CHAT_TYPING': ''}):
            self.assertFalse(is_chat_typing_disabled())


if __name__ == '__main__':
    unittest.main()
