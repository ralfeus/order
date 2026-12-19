from tests import BaseTestCase
from unittest.mock import patch

from common.exceptions import AtomyLoginError
from common.utils.atomy import atomy_login2, get_bu_place_from_network, invoke_curl, get_bu_place_from_page

class AtomyTest(BaseTestCase):
    def test_login2(self):
        atomy_login2('23426444', 'atomy#01')
        atomy_login2('23426444', 'atomy#01')
        with self.assertRaises(AtomyLoginError):
            atomy_login2('11111111', '1')

    def test_try_perform(self):
        pass
 

SHEET_WITH_BU_PLACE = 'var data = "{\\"buPlace\\":\\"A123\\",\\"x\\":1}";'


def _session(**overrides):
    from common.utils.atomy_login import AtomySession
    values = dict(cookies=[{'name': 'JSESSIONID', 'value': 'abc'}],
                  user_agent='Mozilla/5.0 Service', cookie_header='JSESSIONID=abc')
    values.update(overrides)
    return AtomySession(**values)


@patch('common.utils.atomy.invoke_curl')
@patch('common.utils.atomy.AtomyLoginClient')
class BuPlaceFromPageTest(BaseTestCase):
    def test_logs_in_via_service_and_reads_bu_place(self, client_cls, curl):
        client_cls.return_value.login.return_value = _session()
        curl.side_effect = [('{}', ''), (SHEET_WITH_BU_PLACE, '')]
        code = get_bu_place_from_page(
            'u123', 'secret', login_url='http://atomy-login:8000',
            socks5_proxy='proxy.local:1080')
        self.assertEqual(code, 'A123')
        client_cls.assert_called_once()
        self.assertEqual(client_cls.call_args.args[0], 'http://atomy-login:8000')
        client_cls.return_value.login.assert_called_once_with(
            'u123', 'secret', socks5_proxy='proxy.local:1080', reuse=True)
        self.assertEqual(curl.call_count, 2)
        for call in curl.call_args_list:
            self.assertIn({'Cookie': 'JSESSIONID=abc'}, call.kwargs['headers'])
            # Cloudflare binds the session to the User-Agent and the exit IP
            self.assertEqual(call.kwargs['user_agent'], 'Mozilla/5.0 Service')
            self.assertEqual(call.kwargs['socks5_proxy'], 'proxy.local:1080')
        self.assertTrue(curl.call_args_list[1].kwargs['url'].endswith('/order/sheet'))

    def test_proxy_scheme_is_stripped_for_curl(self, client_cls, curl):
        client_cls.return_value.login.return_value = _session()
        curl.side_effect = [('{}', ''), (SHEET_WITH_BU_PLACE, '')]
        get_bu_place_from_page('u123', 'secret', login_url='http://login',
                               socks5_proxy='socks5://proxy.local:1080')
        self.assertEqual(client_cls.return_value.login.call_args.kwargs['socks5_proxy'],
                         'socks5://proxy.local:1080')
        for call in curl.call_args_list:
            self.assertEqual(call.kwargs['socks5_proxy'], 'proxy.local:1080')

    def test_no_proxy_means_direct_connection(self, client_cls, curl):
        client_cls.return_value.login.return_value = _session()
        curl.side_effect = [('{}', ''), (SHEET_WITH_BU_PLACE, '')]
        get_bu_place_from_page('u123', 'secret', login_url='http://login')
        self.assertIsNone(client_cls.return_value.login.call_args.kwargs['socks5_proxy'])
        for call in curl.call_args_list:
            self.assertEqual(call.kwargs['socks5_proxy'], '')

    def test_login_error_is_raised(self, client_cls, curl):
        client_cls.return_value.login.side_effect = AtomyLoginError(
            username='u123', message='Wrong password')
        with self.assertRaises(AtomyLoginError):
            get_bu_place_from_page('u123', 'bad', login_url='http://login')
        curl.assert_not_called()

    def test_missing_bu_place_raises_page_error(self, client_cls, curl):
        client_cls.return_value.login.return_value = _session()
        curl.side_effect = [('{}', ''), ('{"errorMessage": "Cart is empty"}', '')]
        with self.assertRaises(Exception) as ctx:
            get_bu_place_from_page('u123', 'secret', login_url='http://login')
        self.assertIn('Cart is empty', str(ctx.exception))


@patch('common.utils.atomy.invoke_curl')
class BuPlaceFromNetworkTest(BaseTestCase):
    def test_uses_given_network_manager_url(self, curl):
        curl.return_value = ('{"center_code": "C001"}', '< HTTP/1.1 200 OK')
        code = get_bu_place_from_network('u123', 'http://network-manager:5001/')
        self.assertEqual(code, 'C001')
        self.assertEqual(curl.call_args.args[0],
                         'http://network-manager:5001/api/v1/node/u123')


class InvokeCurlUserAgentTest(BaseTestCase):
    @patch('common.utils.subprocess.run')
    def test_custom_user_agent_replaces_default(self, run):
        run.return_value.stdout, run.return_value.stderr = '', ''
        invoke_curl('https://example.com', user_agent='Mozilla/5.0 Service')
        params = run.call_args.args[0]
        user_agents = [params[i + 1] for i, p in enumerate(params)
                       if p == '-H' and params[i + 1].startswith('User-Agent:')]
        self.assertEqual(user_agents, ['User-Agent: Mozilla/5.0 Service'])

    @patch('common.utils.subprocess.run')
    def test_default_user_agent_is_kept(self, run):
        run.return_value.stdout, run.return_value.stderr = '', ''
        invoke_curl('https://example.com')
        params = run.call_args.args[0]
        user_agents = [p for p in params if p.startswith('User-Agent:')]
        self.assertEqual(len(user_agents), 1)
        self.assertIn('Safari', user_agents[0])
