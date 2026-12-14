import json
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from booking import configure_response_log
from library_api import Library, Problem, RateLimited


class ResponseLogTests(unittest.TestCase):
    def test_full_reservation_response_redacted_before_http_error(self):
        for status in (200, 429, 503):
            with self.subTest(status=status):
                api = Library({'account': 'sample'})
                self.addCleanup(api.conn.close)
                api.conn = Mock()
                api.headers = {'token': 'credential-value', 'Cookie': 'sid=session-value'}
                response = api.conn.getresponse.return_value
                response.status = status
                response.getheaders.return_value = [('Set-Cookie', 'private'), ('Content-Type', 'application/json')]
                response.read.return_value = json.dumps({
                    'code': 1, 'message': '不能连续预约', 'data': {
                        'token': 'private', 'nested': [{'password': 'private'}],
                        'detail': 'credential-value session-value', 'other': [1, 2]}}).encode()
                with self.assertLogs('reserve_response', level='INFO') as logs:
                    if status == 200:
                        api.call('reserve', body={'resvDev': [123]})
                    else:
                        with self.assertRaises((Problem, RateLimited)):
                            api.call('reserve', body={'resvDev': [123]})
                text = logs.records[0].getMessage()
                value = json.loads(text)
                self.assertEqual(value['http_status'], status)
                self.assertEqual(value['response']['message'], '不能连续预约')
                self.assertEqual(value['response']['data']['other'], [1, 2])
                for secret in ('credential-value', 'session-value', 'private'):
                    self.assertNotIn(secret, text)

    def test_non_json_and_non_reservation_responses(self):
        api = Library({'account': 'sample'})
        self.addCleanup(api.conn.close)
        api.conn = Mock()
        response = api.conn.getresponse.return_value
        response.status = 502
        response.getheaders.return_value = []
        response.read.return_value = b'<html>token=secret-value error</html>'
        with self.assertLogs('reserve_response', level='INFO') as logs:
            with self.assertRaises(Problem):
                api.call('reserve', body={'resvDev': [123]})
        self.assertNotIn('secret-value', logs.records[0].getMessage())
        with patch('library_api.logging.getLogger') as logger:
            with self.assertRaises(Problem):
                api.call('auth/userInfo')
            logger.assert_not_called()

    def test_file_permissions_and_rotation_reopen(self):
        logger = logging.getLogger('reserve_response')
        handlers = logger.handlers[:]
        previous = (logger.level, logger.propagate)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)/'responses.log'
            try:
                configure_response_log({'database': str(Path(root)/'tasks.sqlite'),
                                        'response_log_file': str(path)})
                logger.info('first')
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                path.rename(path.with_suffix('.old'))
                logger.info('second')
                self.assertNotIn('first', path.read_text())
                self.assertIn('second', path.read_text())
            finally:
                for handler in logger.handlers[:]:
                    if handler not in handlers:
                        logger.removeHandler(handler)
                        handler.close()
                logger.setLevel(previous[0])
                logger.propagate = previous[1]
