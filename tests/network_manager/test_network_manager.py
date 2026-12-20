"""Unit tests for network_manager endpoints."""
import sys
import types
import unittest
from unittest.mock import MagicMock, patch

import docker
import docker.errors

# ---------------------------------------------------------------------------
# Stub out heavy / connection-requiring dependencies before importing the app
# ---------------------------------------------------------------------------

def _stub_module(name, **attrs):
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    sys.modules[name] = mod
    return mod

_stub_module('neomodel', db=MagicMock(), config=MagicMock())
_stub_module('common.model', AtomyPerson=MagicMock())

# netman_app must expose a real Flask app so that @app.route decorators work
from flask import Flask
_flask_app = Flask(__name__)
_flask_app.config['TESTING'] = True
_stub_module('netman_app', app=_flask_app)

import network_manager.network_manager  # noqa: E402 – defines bp
_flask_app.register_blueprint(network_manager.network_manager.bp)


class TestStartBuilderDockerUnavailable(unittest.TestCase):

    def setUp(self):
        self.client = _flask_app.test_client()

    def _make_docker_unavailable_exc(self):
        cause = FileNotFoundError(2, 'No such file or directory')
        exc = docker.errors.DockerException(
            f'Error while fetching server API version: {cause}'
        )
        exc.__cause__ = cause
        return exc

    # ------------------------------------------------------------------
    # Reproduces the reported bug: Docker socket missing → must get 503
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    @patch('network_manager.network_manager._get_builder_container', return_value=None)
    @patch('network_manager.network_manager.sleep')
    @patch('network_manager.network_manager.docker.from_env')
    def test_503_when_docker_socket_missing(
            self, mock_from_env, _sleep, _get_container, _db):
        mock_from_env.side_effect = self._make_docker_unavailable_exc()

        response = self.client.get('/api/v1/builder/start')

        self.assertEqual(response.status_code, 503)
        data = response.get_json()
        self.assertEqual(data['status'], 'error')
        self.assertIn('Docker', data['description'])

    # ------------------------------------------------------------------
    # Happy path: Docker available → builder starts
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    @patch('network_manager.network_manager._get_builder_container', return_value=None)
    @patch('network_manager.network_manager.sleep')
    @patch('network_manager.network_manager.docker.from_env')
    def test_started_when_docker_available(
            self, mock_from_env, _sleep, _get_container, _db):
        mock_client = MagicMock()
        mock_from_env.return_value = mock_client
        mock_client.containers.get.side_effect = docker.errors.NotFound('not found')

        response = self.client.get('/api/v1/builder/start')

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['status'], 'started')

    # ------------------------------------------------------------------
    # Container must be started with auto_remove=True so it is removed
    # after execution without manual cleanup
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    @patch('network_manager.network_manager._get_builder_container', return_value=None)
    @patch('network_manager.network_manager.sleep')
    @patch('network_manager.network_manager.docker.from_env')
    def test_container_auto_removed_after_execution(
            self, mock_from_env, _sleep, _get_container, _db):
        mock_client = MagicMock()
        mock_from_env.return_value = mock_client
        mock_client.containers.get.side_effect = docker.errors.NotFound('not found')

        self.client.get('/api/v1/builder/start')

        _, kwargs = mock_client.containers.create.call_args
        self.assertTrue(
            kwargs.get('auto_remove'),
            "Container must be started with auto_remove=True so it is cleaned up after execution",
        )

    # ------------------------------------------------------------------
    # Already running: must short-circuit before touching Docker
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    @patch('network_manager.network_manager._get_builder_container')
    @patch('network_manager.network_manager.sleep')
    def test_already_running(self, _sleep, mock_get_container, _db):
        mock_get_container.return_value = MagicMock()  # container is running

        response = self.client.get('/api/v1/builder/start')

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data['status'], 'already running')


class TestBuilderContainer(unittest.TestCase):
    """The builder logs in via the Atomy Login service, so its containers need
    the service URL and the networks the service is reachable on. The
    networks are connected before the container starts, so the builder
    doesn't log in before it can reach the service."""

    def setUp(self):
        self.client = _flask_app.test_client()
        self.docker = MagicMock()
        self.docker.containers.get.side_effect = docker.errors.NotFound('not found')
        self.container = self.docker.containers.create.return_value
        self.events = []
        self.docker.networks.get.side_effect = lambda name: self._network(name)
        self.container.start.side_effect = lambda: self.events.append('start')
        patches = [
            patch('network_manager.network_manager._test_db_connection', return_value=True),
            patch('network_manager.network_manager._get_builder_container', return_value=None),
            patch('network_manager.network_manager.sleep'),
            patch('network_manager.network_manager.docker.from_env', return_value=self.docker),
            patch('network_manager.network_manager.BUILDER_NETWORK', 'order'),
            patch('network_manager.network_manager.BUILDER_EXTRA_NETWORKS', ['atomy']),
            patch.dict('network_manager.network_manager.environ',
                       {'ATOMY_LOGIN_URL': 'http://atomy-login:8000'}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _network(self, name):
        network = MagicMock()
        network.connect.side_effect = lambda container: self.events.append(f'connect {name}')
        return network

    def _assert_builder_container(self):
        kwargs = self.docker.containers.create.call_args.kwargs
        self.assertEqual(kwargs['environment']['ATOMY_LOGIN_URL'], 'http://atomy-login:8000')
        self.assertEqual(kwargs['network'], 'order')
        self.assertEqual(self.events, ['connect atomy', 'start'])

    def test_full_build_gets_login_service_and_networks(self):
        response = self.client.get('/api/v1/builder/start')

        self.assertEqual(response.get_json()['status'], 'started')
        self._assert_builder_container()
        self.assertTrue(self.docker.containers.create.call_args.kwargs['auto_remove'])

    def test_node_update_gets_login_service_and_networks(self):
        response = self.client.post('/api/v1/node/S123/update')

        self.assertEqual(response.get_json()['status'], 'success')
        self._assert_builder_container()
        self.assertEqual(self.docker.containers.create.call_args.kwargs['name'],
                         'network-builder-S123')

    def test_container_removed_when_network_connect_fails(self):
        """A container that can't reach the login service is useless"""
        self.docker.networks.get.side_effect = docker.errors.NotFound('no atomy')

        response = self.client.get('/api/v1/builder/start')

        self.assertEqual(response.get_json()['status'], "couldn't start")
        self.container.remove.assert_called_once_with(force=True)
        self.container.start.assert_not_called()


class TestExtraNetworksSetting(unittest.TestCase):

    def test_parses_comma_separated_list(self):
        parse = network_manager.network_manager._parse_networks
        self.assertEqual(parse(' atomy, other ,,'), ['atomy', 'other'])
        self.assertEqual(parse(''), [])
        self.assertEqual(parse(None), [])


class TestGetNodeBranches(unittest.TestCase):

    def setUp(self):
        self.client = _flask_app.test_client()

    def _patch_db(self, rows):
        """Patch db.cypher_query to return *rows* as the result set."""
        mock_db = sys.modules['neomodel'].db
        mock_db.cypher_query.return_value = (rows, None)

    # ------------------------------------------------------------------
    # Happy path: root has both left and right descendants
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    def test_returns_left_and_right_branches(self, _db_conn):
        self._patch_db([['A001', 'left'], ['A002', 'right'], ['A003', 'left']])

        response = self.client.get(
            '/api/v1/node/branch?root_id=ROOT&ids=A001&ids=A002&ids=A003')

        self.assertEqual(response.status_code, 200)
        data = response.get_json()
        self.assertEqual(data, {'A001': 'left', 'A002': 'right', 'A003': 'left'})

    # ------------------------------------------------------------------
    # Missing root_id → empty dict, no DB call
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    def test_missing_root_id_returns_empty(self, _db_conn):
        response = self.client.get('/api/v1/node/branch?ids=A001')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {})

    # ------------------------------------------------------------------
    # Missing ids → empty dict, no DB call
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    def test_missing_ids_returns_empty(self, _db_conn):
        response = self.client.get('/api/v1/node/branch?root_id=ROOT')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {})

    # ------------------------------------------------------------------
    # Node not under root → absent from result (neither left nor right)
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    def test_unrelated_node_not_in_result(self, _db_conn):
        # DB returns nothing for this node — it is not under root
        self._patch_db([])

        response = self.client.get(
            '/api/v1/node/branch?root_id=ROOT&ids=UNRELATED')

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('UNRELATED', response.get_json())

    # ------------------------------------------------------------------
    # Root itself is passed as an id → absent from result
    # (root has no PARENT path to itself via left/right child)
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    def test_root_node_not_in_result(self, _db_conn):
        self._patch_db([])  # DB correctly returns nothing for the root

        response = self.client.get(
            '/api/v1/node/branch?root_id=ROOT&ids=ROOT')

        self.assertEqual(response.status_code, 200)
        self.assertNotIn('ROOT', response.get_json())

    # ------------------------------------------------------------------
    # Correct params are passed to cypher_query
    # ------------------------------------------------------------------
    @patch('network_manager.network_manager._test_db_connection', return_value=True)
    def test_cypher_called_with_correct_params(self, _db_conn):
        self._patch_db([])
        mock_db = sys.modules['neomodel'].db

        self.client.get('/api/v1/node/branch?root_id=ROOT&ids=A001&ids=A002')

        call_kwargs = mock_db.cypher_query.call_args
        params = call_kwargs[1]['params']
        self.assertEqual(params['root_id'], 'ROOT')
        self.assertIn('A001', params['ids'])
        self.assertIn('A002', params['ids'])


if __name__ == '__main__':
    unittest.main()
