from unittest import TestCase
from unittest.mock import patch

from common.utils import DEFAULT_USER_AGENT, get_document

PAGE = ('<html><body><p class="x">ok</p></body></html>', '< HTTP/2 200')


class TestGetDocument(TestCase):
    @patch('common.utils.invoke_curl', return_value=PAGE)
    def test_passes_proxy_and_user_agent(self, invoke_curl):
        doc = get_document('https://example.com', headers=[{'Cookie': 'a=b'}],
                           socks5_proxy='proxy:1080', user_agent='UA/1.0')
        self.assertEqual(doc.select('.x')[0].get_text(), 'ok')
        invoke_curl.assert_called_once_with(
            url='https://example.com', headers=[{'Cookie': 'a=b'}], raw_data='',
            socks5_proxy='proxy:1080', user_agent='UA/1.0')

    @patch('common.utils.invoke_curl', return_value=PAGE)
    def test_defaults_to_direct_connection_and_default_user_agent(self, invoke_curl):
        get_document('https://example.com')
        invoke_curl.assert_called_once_with(
            url='https://example.com', headers=[], raw_data='',
            socks5_proxy='', user_agent=DEFAULT_USER_AGENT)

    @patch('common.utils.sleep')
    @patch('common.utils.invoke_curl', side_effect=[
        ('', '< HTTP/2 503'), PAGE])
    def test_retry_keeps_proxy_and_user_agent(self, invoke_curl, _sleep):
        get_document('https://example.com', socks5_proxy='proxy:1080',
                     user_agent='UA/1.0')
        self.assertEqual(invoke_curl.call_count, 2)
        for call in invoke_curl.call_args_list:
            self.assertEqual(call.kwargs['socks5_proxy'], 'proxy:1080')
            self.assertEqual(call.kwargs['user_agent'], 'UA/1.0')
