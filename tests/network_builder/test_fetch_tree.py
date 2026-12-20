"""Tests for AtomyClient.fetch_tree retry logic.

Guards the behaviour added alongside the get_json regex fix:
- Non-302 HTTPErrors now trigger a cooldown-and-retry (up to _HTTP_RETRIES times)
  instead of immediately re-raising, so transient connection failures no longer
  cause nodes to be permanently dropped.
- Existing 302 (token-expiry) and happy-path behaviour must be unchanged.
"""

import sys
import os
import unittest
from unittest.mock import MagicMock, patch, call

# Make common/ and network_builder/ importable.
_project_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
_nb_root = os.path.join(_project_root, 'network_builder')
for _p in (_project_root, _nb_root):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from common.exceptions import AtomyLoginError, HTTPError
from common.utils.atomy_login import AtomyLoginClient, AtomySession
from nb_exceptions import NoParentException
import atomy_client as _atomy_client_module
from atomy_client import AtomyClient, TokenManager


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------

def _make_session(cookie_header='JSESSIONID=fake-token', user_agent='UA/1.0'):
    """Returns a session as the Atomy Login service would."""
    return AtomySession(cookies=[{'name': 'JSESSIONID', 'value': 'fake-token'}],
                        user_agent=user_agent, cookie_header=cookie_header)


def _make_client(get_parent_auth=None, socks5_proxy=''):
    """Returns an AtomyClient with a mock TokenManager."""
    token_mgr = MagicMock(spec=TokenManager)
    token_mgr.get_session.return_value = _make_session()
    if get_parent_auth is None:
        get_parent_auth = MagicMock(side_effect=NoParentException('root'))
    return AtomyClient(token_mgr, get_parent_auth, socks5_proxy=socks5_proxy), token_mgr


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestFetchTreeRetry(unittest.TestCase):
    """Verifies the retry-on-unexpected-HTTP-error behaviour of fetch_tree."""

    def test_unexpected_http_error_retries_and_eventually_raises(self):
        """An HTTPError with a non-302 status is retried _HTTP_RETRIES times,
        then re-raised once retries are exhausted."""
        client, token_mgr = _make_client()
        total_attempts = AtomyClient._HTTP_RETRIES + 1  # 3 retries + 1 initial

        with patch.object(_atomy_client_module, 'get_json',
                          side_effect=HTTPError('500')) as mock_gj:
            with self.assertRaises(HTTPError) as ctx:
                client.fetch_tree('12046345', ('user', 'pass'))

        self.assertEqual(ctx.exception.status, '500')
        self.assertEqual(mock_gj.call_count, total_attempts,
            f"Expected {total_attempts} attempts (1 initial + {AtomyClient._HTTP_RETRIES} retries)")

    def test_unexpected_http_error_retries_then_succeeds(self):
        """If the transient error clears before retries are exhausted,
        fetch_tree returns the successful result."""
        client, _ = _make_client()
        members = [{'custNo': '12046345', 'spnrNo': '', 'ptnrYn': 'N',
                    'trctLocCd': 'L', 'custNm': 'Test', 'curLvlCd': '01',
                    'mlvlCd': '01', 'corpNm': 'KR', 'joinDt': '2020-01-01',
                    'fnlSvolDt': None, 'ectrNm': None}]

        # Fail twice, succeed on the third attempt.
        with patch.object(_atomy_client_module, 'get_json',
                          side_effect=[HTTPError('503'), HTTPError('503'), members]):
            result = client.fetch_tree('12046345', ('user', 'pass'))

        self.assertEqual(result, members)

    def test_cooldown_applied_on_each_retry(self):
        """set_cooldown must be called once per retry so we back off between
        attempts rather than hammering the server."""
        client, token_mgr = _make_client()

        with patch.object(_atomy_client_module, 'get_json',
                          side_effect=HTTPError('429')):
            with self.assertRaises(HTTPError):
                client.fetch_tree('12046345', ('user', 'pass'))

        expected_cooldowns = AtomyClient._HTTP_RETRIES
        self.assertEqual(token_mgr.set_cooldown.call_count, expected_cooldowns)

    # --- existing 302 behaviour must be unchanged ---

    def test_302_triggers_token_invalidation_not_counted_as_http_retry(self):
        """A 302 (token expiry) still causes a re-login, not a retry counter
        decrement, so the two mechanisms are independent."""
        client, token_mgr = _make_client()
        members = [{'custNo': '12046345', 'spnrNo': '', 'ptnrYn': 'N',
                    'trctLocCd': 'L', 'custNm': 'Test', 'curLvlCd': '01',
                    'mlvlCd': '01', 'corpNm': 'KR', 'joinDt': '2020-01-01',
                    'fnlSvolDt': None, 'ectrNm': None}]

        with patch.object(_atomy_client_module, 'get_json',
                          side_effect=[HTTPError('302'), members]):
            result = client.fetch_tree('12046345', ('user', 'pass'))

        token_mgr.invalidate.assert_called_once()
        token_mgr.set_cooldown.assert_not_called()  # retry cooldown not triggered
        self.assertEqual(result, members)

    # --- happy path ---

    def test_successful_fetch_returns_member_list(self):
        """Nominal case: server returns a valid member list on first attempt."""
        client, _ = _make_client()
        members = [{'custNo': 'S5832131', 'spnrNo': '', 'ptnrYn': 'N',
                    'trctLocCd': 'L', 'custNm': 'Root', 'curLvlCd': '08',
                    'mlvlCd': '08', 'corpNm': 'KR', 'joinDt': '2010-01-01',
                    'fnlSvolDt': '2026-01-01', 'ectrNm': 'Seoul'}]

        with patch.object(_atomy_client_module, 'get_json', return_value=members):
            result = client.fetch_tree('S5832131', ('S5832131', 'password'))

        self.assertEqual(result, members)

    def test_empty_member_list_returns_empty(self):
        """Server returning an empty list is handled gracefully."""
        client, _ = _make_client()

        with patch.object(_atomy_client_module, 'get_json', return_value=[]):
            result = client.fetch_tree('S5832131', ('S5832131', 'password'))

        self.assertEqual(result, [])

    def test_not_a_downline_member_walks_up_auth_chain(self):
        """'Not a downline member' error triggers a switch to parent credentials."""
        parent_auth = ('PARENT', 'parentpass')
        get_parent_auth = MagicMock(return_value=parent_auth)
        client, token_mgr = _make_client(get_parent_auth=get_parent_auth)

        error_response = {'errorMessage': 'Not a downline member'}
        members = [{'custNo': '12046345', 'spnrNo': '', 'ptnrYn': 'N',
                    'trctLocCd': 'L', 'custNm': 'Test', 'curLvlCd': '01',
                    'mlvlCd': '01', 'corpNm': 'KR', 'joinDt': '2020-01-01',
                    'fnlSvolDt': None, 'ectrNm': None}]

        with patch.object(_atomy_client_module, 'get_json',
                          side_effect=[error_response, members]):
            result = client.fetch_tree('12046345', ('user', 'pass'))

        get_parent_auth.assert_called_once_with('user')
        self.assertEqual(result, members)


class TestFetchTreeSession(unittest.TestCase):
    """The tree is requested with the login service's session. Its Cloudflare
    clearance cookie is bound to the User-Agent and exit IP it was obtained
    with, so both must be used for the request."""

    def test_request_uses_session_cookie_user_agent_and_proxy(self):
        client, _ = _make_client(socks5_proxy='localhost:9050')

        with patch.object(_atomy_client_module, 'get_json', return_value=[]) as mock_gj:
            client.fetch_tree('12046345', ('user', 'pass'))

        kwargs = mock_gj.call_args.kwargs
        self.assertIn({'Cookie': 'JSESSIONID=fake-token'}, kwargs['headers'])
        self.assertEqual(kwargs['user_agent'], 'UA/1.0')
        self.assertEqual(kwargs['socks5_proxy'], 'localhost:9050')

    def test_proxy_scheme_is_stripped_for_curl(self):
        """curl's --socks5 takes host:port without a scheme"""
        client, _ = _make_client(socks5_proxy='socks5://localhost:9050')

        with patch.object(_atomy_client_module, 'get_json', return_value=[]) as mock_gj:
            client.fetch_tree('12046345', ('user', 'pass'))

        self.assertEqual(mock_gj.call_args.kwargs['socks5_proxy'], 'localhost:9050')

    def test_login_rejected_walks_up_auth_chain(self):
        parent_auth = ('PARENT', 'parentpass')
        get_parent_auth = MagicMock(return_value=parent_auth)
        client, token_mgr = _make_client(get_parent_auth=get_parent_auth)
        token_mgr.get_session.side_effect = [AtomyLoginError('user'), _make_session()]

        with patch.object(_atomy_client_module, 'get_json', return_value=[]):
            client.fetch_tree('12046345', ('user', 'pass'))

        self.assertEqual(token_mgr.get_session.call_args_list,
                         [call('user', 'pass'), call('PARENT', 'parentpass')])


class TestTokenManager(unittest.TestCase):
    """TokenManager gets sessions from the Atomy Login service."""

    def _make_manager(self, socks5_proxy='localhost:9050'):
        login_client = MagicMock(spec=AtomyLoginClient)
        login_client.login.return_value = _make_session()
        return TokenManager(login_client, socks5_proxy=socks5_proxy), login_client

    def test_logs_in_via_service_with_proxy_and_reuse(self):
        manager, login_client = self._make_manager()

        session = manager.get_session('user', 'pass')

        login_client.login.assert_called_once_with(
            'user', 'pass', socks5_proxy='localhost:9050', reuse=True)
        self.assertEqual(session.cookie_header, 'JSESSIONID=fake-token')

    def test_session_is_cached_per_user(self):
        manager, login_client = self._make_manager()

        manager.get_session('user', 'pass')
        manager.get_session('user', 'pass')
        manager.get_session('other', 'pass')

        self.assertEqual(login_client.login.call_count, 2)

    def test_invalidated_session_is_not_reused_by_service(self):
        """After Atomy rejects a session (302) the service must log in anew
        instead of returning the same expired session."""
        manager, login_client = self._make_manager()

        manager.get_session('user', 'pass')
        manager.invalidate('user')
        manager.get_session('user', 'pass')
        manager.invalidate('user')
        manager.get_session('user', 'pass')

        self.assertEqual([c.kwargs['reuse'] for c in login_client.login.call_args_list],
                         [True, False, False])

    def test_invalidation_affects_only_that_user(self):
        manager, login_client = self._make_manager()

        manager.get_session('user', 'pass')
        manager.invalidate('user')
        manager.get_session('other', 'pass')
        manager.get_session('user', 'pass')

        self.assertEqual([(c.args[0], c.kwargs['reuse'])
                          for c in login_client.login.call_args_list],
                         [('user', True), ('other', True), ('user', False)])

    def test_rejected_credentials_propagate(self):
        manager, login_client = self._make_manager()
        login_client.login.side_effect = AtomyLoginError('user')

        with self.assertRaises(AtomyLoginError):
            manager.get_session('user', 'pass')


if __name__ == '__main__':
    unittest.main()
