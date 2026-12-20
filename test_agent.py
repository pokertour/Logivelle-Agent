import unittest
from unittest.mock import Mock, patch
from agent import endpoint, send


class AgentTest(unittest.TestCase):
    def test_https(self):
        for url in ("http://example.org", "https://u:p@example.org", "https://example.org/path"):
            with self.assertRaises(ValueError):
                endpoint(url)

    def test_no_redirect(self):
        client = Mock()
        client.getresponse.return_value.status = 302
        with self.assertRaises(RuntimeError):
            send(client, "secret", "hello")
        self.assertEqual(client.request.call_count, 1)

    @patch("agent.time.sleep")
    def test_retry(self, sleep):
        client = Mock()
        ok = Mock(status=201)
        ok.read.return_value = b'{"accepted":1}'
        client.getresponse.side_effect = [Mock(status=429), ok]
        send(client, "secret", "hello")
        sleep.assert_called_once_with(60)
