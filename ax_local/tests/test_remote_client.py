"""AX SSH delivers one bounded JSON request on stdin."""

import io
import json
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from ax_local.worker import remote_client


class RemoteClientTests(unittest.TestCase):
    def test_large_unicode_history_reaches_worker_without_truncation(self):
        payload = {'action': 'restore', 'messages': [{'role': 'user', 'content': '界' * 190000}]}
        data = (json.dumps(payload, ensure_ascii=False) + '\n').encode()
        with patch.object(remote_client, 'call', return_value={'status': 'ok'}) as call, \
             patch.dict(remote_client.RUNTIME['limits'], socket_message_bytes=len(data)), \
             redirect_stdout(io.StringIO()) as output:
            remote_client.main(io.BytesIO(data))
        self.assertEqual(json.loads(call.call_args.args[0]), payload)
        self.assertIn(remote_client.RESPONSE_PREFIX, output.getvalue())

    def test_invalid_input_never_reaches_the_socket(self):
        with patch.dict(remote_client.RUNTIME['limits'], socket_message_bytes=5), \
             patch.object(remote_client.socket, 'socket') as connect:
            for data in (b'', b'{}', b'[]\n', b'{bad\n', b'    {}\n'):
                with self.subTest(data=data), self.assertRaises(ValueError):
                    remote_client.main(io.BytesIO(data))
            connect.assert_not_called()
