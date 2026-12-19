import os
import tempfile
from unittest.mock import MagicMock, patch

import requests

from common.exceptions import AtomyLoginError
from common.utils.atomy_login import (
    REQUEST_TIMEOUT,
    AtomyLoginClient,
    AtomyLoginServiceError,
    AtomySession,
)
from tests import BaseTestCase


def make_response(status=200, body=None, has_json=True):
    response = MagicMock()
    response.status_code = status
    if has_json:
        response.json.return_value = body
    else:
        response.json.side_effect = ValueError('Not JSON')
    return response


def session_body(**overrides):
    body = {
        'cookieHeader': 'JSESSIONID=abc; cf_clearance=xyz',
        'cookies': [
            {'name': 'JSESSIONID', 'value': 'abc',
             'domain': '.atomy.com', 'path': '/'},
            {'name': 'cf_clearance', 'value': 'xyz',
             'domain': '.atomy.com', 'path': '/'},
        ],
        'storageState': {'cookies': [], 'origins': []},
        'userAgent': 'Mozilla/5.0 Test',
        'warnings': ['inactive'],
        'reused': False,
        'obtainedAt': '2026-12-18T10:00:00Z',
    }
    body.update(overrides)
    return body


@patch('common.utils.atomy_login.requests.post')
class AtomyLoginClientTest(BaseTestCase):
    def test_login_returns_session(self, mock_post):
        mock_post.return_value = make_response(body=session_body())
        client = AtomyLoginClient('http://atomy-login:8000')
        session = client.login(
            'u123', 'secret', user_agent='Mozilla/5.0 Test',
            socks5_proxy='host:1080')
        self.assertIsInstance(session, AtomySession)
        self.assertEqual([c['name'] for c in session.cookies],
                         ['JSESSIONID', 'cf_clearance'])
        self.assertEqual(session.user_agent, 'Mozilla/5.0 Test')
        self.assertEqual(session.cookie_header,
                         'JSESSIONID=abc; cf_clearance=xyz')
        self.assertEqual(session.storage_state,
                         {'cookies': [], 'origins': []})
        self.assertEqual(session.warnings, ['inactive'])
        self.assertFalse(session.reused)
        self.assertEqual(session.obtained_at, '2026-12-18T10:00:00Z')
        mock_post.assert_called_once_with(
            'http://atomy-login:8000/sessions',
            json={
                'username': 'u123', 'password': 'secret', 'reuse': True,
                'userAgent': 'Mozilla/5.0 Test',
                'socks5Proxy': 'socks5://host:1080',
            },
            timeout=REQUEST_TIMEOUT)

    def test_login_omits_user_agent_and_forces_direct_connection(self, mock_post):
        mock_post.return_value = make_response(body=session_body())
        AtomyLoginClient('http://atomy-login:8000').login('u123', 'secret')
        payload = mock_post.call_args.kwargs['json']
        self.assertNotIn('userAgent', payload)
        # Explicit null prevents the service's default SOCKS5_PROXY from
        # being used behind the caller's back.
        self.assertIn('socks5Proxy', payload)
        self.assertIsNone(payload['socks5Proxy'])
        self.assertTrue(payload['reuse'])

    def test_socks5_proxy_scheme_is_kept(self, mock_post):
        mock_post.return_value = make_response(body=session_body())
        AtomyLoginClient('http://atomy-login:8000').login(
            'u123', 'secret', socks5_proxy='socks5://host:1080')
        self.assertEqual(mock_post.call_args.kwargs['json']['socks5Proxy'],
                         'socks5://host:1080')

    def test_blank_socks5_proxy_means_direct_connection(self, mock_post):
        mock_post.return_value = make_response(body=session_body())
        AtomyLoginClient('http://atomy-login:8000').login(
            'u123', 'secret', socks5_proxy='  ')
        self.assertIsNone(mock_post.call_args.kwargs['json']['socks5Proxy'])

    def test_base_url_trailing_slash_is_normalized(self, mock_post):
        mock_post.return_value = make_response(body=session_body())
        AtomyLoginClient('http://atomy-login:8000/').login('u123', 'secret')
        self.assertEqual(mock_post.call_args.args[0],
                         'http://atomy-login:8000/sessions')

    def test_reuse_flag_is_passed(self, mock_post):
        mock_post.return_value = make_response(
            body=session_body(reused=True))
        session = AtomyLoginClient('http://atomy-login:8000').login(
            'u123', 'secret', reuse=False)
        self.assertFalse(mock_post.call_args.kwargs['json']['reuse'])
        self.assertTrue(session.reused)

    def test_empty_warnings_and_optional_fields_defaulted(self, mock_post):
        body = session_body()
        del body['warnings'], body['storageState'], body['cookieHeader'], \
            body['obtainedAt']
        mock_post.return_value = make_response(body=body)
        session = AtomyLoginClient('http://atomy-login:8000').login(
            'u123', 'secret')
        self.assertEqual(session.warnings, [])
        self.assertEqual(session.storage_state, {})
        self.assertEqual(session.cookie_header, '')
        self.assertIsNone(session.obtained_at)

    def test_custom_timeout_is_used(self, mock_post):
        mock_post.return_value = make_response(body=session_body())
        AtomyLoginClient('http://atomy-login:8000', timeout=5).login(
            'u123', 'secret')
        self.assertEqual(mock_post.call_args.kwargs['timeout'], 5)

    def test_invalid_credentials_raise_login_error(self, mock_post):
        mock_post.return_value = make_response(status=401, body={
            'error': 'invalid_credentials',
            'message': 'The ID or password is incorrect.'})
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginError) as ctx:
            client.login('u123', 'wrong-secret')
        self.assertEqual(ctx.exception.username, 'u123')
        self.assertEqual(ctx.exception.message,
                         'The ID or password is incorrect.')
        self.assertEqual(ctx.exception.args,
                         ('u123', 'The ID or password is incorrect.'))
        # The password must not leak into the error
        self.assertNotIn('wrong-secret', str(ctx.exception))

    def test_registration_required_raises_login_error(self, mock_post):
        mock_post.return_value = make_response(status=409, body={
            'error': 'registration_required', 'message': '수당발생 안내'})
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginError) as ctx:
            client.login('u123', 'secret')
        self.assertEqual(ctx.exception.message, '수당발생 안내')

    def test_browser_unavailable_is_retryable(self, mock_post):
        mock_post.return_value = make_response(status=503, body={
            'error': 'browser_unavailable', 'message': 'Browser is down'})
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        error = ctx.exception
        self.assertTrue(error.retryable)
        self.assertEqual(error.code, 'browser_unavailable')
        self.assertEqual(error.status, 503)
        self.assertEqual(error.message, 'Browser is down')
        self.assertEqual(
            str(error),
            'Atomy login service error (503 browser_unavailable): Browser is down')

    def test_login_timeout_is_retryable(self, mock_post):
        mock_post.return_value = make_response(status=504, body={
            'error': 'login_timeout', 'message': 'Login timed out'})
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertTrue(ctx.exception.retryable)

    def test_captcha_failed_is_not_retryable(self, mock_post):
        mock_post.return_value = make_response(status=422, body={
            'error': 'captcha_failed',
            'message': 'Cloudflare Turnstile challenge is not solved'})
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(ctx.exception.code, 'captcha_failed')

    def test_invalid_request_is_not_retryable(self, mock_post):
        mock_post.return_value = make_response(status=400, body={
            'error': 'invalid_request',
            'message': 'username must be a non-empty string'})
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('', 'secret')
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(ctx.exception.code, 'invalid_request')

    def test_error_without_json_body_is_retryable_on_5xx(self, mock_post):
        mock_post.return_value = make_response(status=502, has_json=False)
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertTrue(ctx.exception.retryable)
        self.assertIsNone(ctx.exception.code)
        self.assertEqual(ctx.exception.message, 'HTTP 502')

    def test_connection_error_is_retryable(self, mock_post):
        mock_post.side_effect = requests.ConnectionError('refused')
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertTrue(ctx.exception.retryable)
        self.assertIsNone(ctx.exception.code)
        self.assertIn('http://atomy-login:8000/sessions',
                      ctx.exception.message)
        self.assertIsNotNone(ctx.exception.__cause__)
        self.assertNotIn('secret', str(ctx.exception))

    def test_timeout_is_retryable(self, mock_post):
        mock_post.side_effect = requests.Timeout('too slow')
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertTrue(ctx.exception.retryable)

    def test_response_without_cookies_is_invalid(self, mock_post):
        mock_post.return_value = make_response(
            body=session_body(cookies=[]))
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertEqual(ctx.exception.code, 'invalid_response')
        self.assertFalse(ctx.exception.retryable)

    def test_response_without_user_agent_is_invalid(self, mock_post):
        body = session_body()
        del body['userAgent']
        mock_post.return_value = make_response(body=body)
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertEqual(ctx.exception.code, 'invalid_response')

    def test_success_response_without_json_is_invalid(self, mock_post):
        mock_post.return_value = make_response(status=200, has_json=False)
        client = AtomyLoginClient('http://atomy-login:8000')
        with self.assertRaises(AtomyLoginServiceError) as ctx:
            client.login('u123', 'secret')
        self.assertEqual(ctx.exception.code, 'invalid_response')

    def test_error_str_without_details(self, mock_post):
        error = AtomyLoginServiceError('Something went wrong')
        self.assertEqual(str(error),
                         'Atomy login service error: Something went wrong')


    def test_video_name_is_sent(self, mock_post):
        mock_post.return_value = make_response(body=session_body(video='kon.PO-1'))
        session = AtomyLoginClient('http://atomy-login:8000').login(
            'u123', 'secret', video_name='kon.PO-1')
        self.assertEqual(mock_post.call_args.kwargs['json']['videoName'],
                         'kon.PO-1')
        self.assertEqual(session.video, 'kon.PO-1')

    def test_no_video_name_is_not_sent(self, mock_post):
        mock_post.return_value = make_response(body=session_body())
        session = AtomyLoginClient('http://atomy-login:8000').login(
            'u123', 'secret')
        self.assertNotIn('videoName', mock_post.call_args.kwargs['json'])
        self.assertIsNone(session.video)


def make_stream_response(status=200, chunks=(b'webm',), error=None):
    response = MagicMock()
    response.status_code = status
    def iter_content(chunk_size=None):
        yield from chunks
        if error is not None:
            raise error
    response.iter_content.side_effect = iter_content
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    return response


@patch('common.utils.atomy_login.requests.get')
class AtomyLoginClientDownloadVideoTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.target = os.path.join(self.tmp.name, 'PO-1-login.webm')

    def tearDown(self):
        self.tmp.cleanup()
        super().tearDown()

    def test_video_is_written_to_the_target(self, mock_get):
        mock_get.return_value = make_stream_response(chunks=(b'ab', b'cd'))
        saved = AtomyLoginClient('http://atomy-login:8000/').download_video(
            'kon.PO-1', self.target)
        self.assertTrue(saved)
        with open(self.target, 'rb') as f:
            self.assertEqual(f.read(), b'abcd')
        mock_get.assert_called_once_with(
            'http://atomy-login:8000/videos/kon.PO-1', stream=True,
            timeout=REQUEST_TIMEOUT)
        self.assertEqual(os.listdir(self.tmp.name), ['PO-1-login.webm'])

    def test_name_is_url_quoted(self, mock_get):
        mock_get.return_value = make_stream_response()
        AtomyLoginClient('http://atomy-login:8000').download_video(
            'a/b', self.target)
        self.assertEqual(mock_get.call_args.args[0],
                         'http://atomy-login:8000/videos/a%2Fb')

    def test_missing_video_returns_false(self, mock_get):
        mock_get.return_value = make_stream_response(status=404)
        saved = AtomyLoginClient('http://atomy-login:8000').download_video(
            'kon.PO-1', self.target)
        self.assertFalse(saved)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_server_error_raises(self, mock_get):
        mock_get.return_value = make_stream_response(status=500)
        with self.assertRaises(AtomyLoginServiceError):
            AtomyLoginClient('http://atomy-login:8000').download_video(
                'kon.PO-1', self.target)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_connection_error_raises(self, mock_get):
        mock_get.side_effect = requests.ConnectionError('refused')
        with self.assertRaises(AtomyLoginServiceError):
            AtomyLoginClient('http://atomy-login:8000').download_video(
                'kon.PO-1', self.target)

    def test_interrupted_download_leaves_no_file(self, mock_get):
        mock_get.return_value = make_stream_response(
            chunks=(b'ab',), error=requests.ConnectionError('reset'))
        with self.assertRaises(AtomyLoginServiceError):
            AtomyLoginClient('http://atomy-login:8000').download_video(
                'kon.PO-1', self.target)
        self.assertEqual(os.listdir(self.tmp.name), [])

    def test_target_dir_is_created(self, mock_get):
        mock_get.return_value = make_stream_response()
        target = os.path.join(self.tmp.name, 'po', 'video', 'PO-1-login.webm')
        AtomyLoginClient('http://atomy-login:8000').download_video(
            'kon.PO-1', target)
        self.assertTrue(os.path.isfile(target))


@patch('common.utils.atomy_login.requests.post')
class ValidateCredentialsTest(BaseTestCase):
    def test_valid_credentials(self, mock_post):
        from common.utils.atomy_login import validate_credentials
        mock_post.return_value = make_response(body=session_body())
        self.assertIsNone(validate_credentials(
            'http://atomy-login:8000', 'u123', 'secret', socks5_proxy='host:1080'))
        payload = mock_post.call_args.kwargs['json']
        self.assertEqual(payload['username'], 'u123')
        self.assertEqual(payload['password'], 'secret')
        self.assertEqual(payload['socks5Proxy'], 'socks5://host:1080')
        self.assertTrue(payload['reuse'])
        self.assertNotIn('userAgent', payload)

    def test_any_non_200_is_invalid(self, mock_post):
        from common.utils.atomy_login import validate_credentials
        for status, error in (
            (401, 'invalid_credentials'), (409, 'registration_required'),
            (422, 'captcha_failed'), (422, 'login_failed'),
            (503, 'browser_unavailable'), (504, 'login_timeout'),
            (500, 'internal_error'), (400, 'invalid_request'),
        ):
            with self.subTest(status=status, error=error):
                mock_post.return_value = make_response(
                    status=status, body={'error': error, 'message': f'msg {error}'})
                self.assertEqual(
                    validate_credentials('http://atomy-login:8000', 'u123', 'bad'),
                    f'msg {error}')

    def test_unreachable_service_is_invalid(self, mock_post):
        from common.utils.atomy_login import validate_credentials
        mock_post.side_effect = requests.ConnectionError('refused')
        self.assertIn('refused', validate_credentials(
            'http://atomy-login:8000', 'u123', 'secret'))

    def test_service_not_configured(self, mock_post):
        from common.utils.atomy_login import validate_credentials
        self.assertEqual(validate_credentials('  ', 'u123', 'secret'),
                         "The Atomy login service isn't configured")
        mock_post.assert_not_called()
