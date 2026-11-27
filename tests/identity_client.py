#!/usr/bin/env python3
"""Hosted identity renewals fail closed and keep direct fallback explicit."""
import base64
import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch
from dealcontext_client import cli


class IdentityError(Exception):
    pass


def jwt(exp):
    payload = base64.urlsafe_b64encode(json.dumps({'exp': exp}).encode()).rstrip(b'=').decode()
    return 'header.' + payload + '.signature'


class IdentityClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = patch.dict(os.environ, {'DEALCONTEXT_SESSION_DIR': self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.cfg = {'url': 'https://app.example.com', 'email': 'member@example.com', 'password': 'must-not-fallback'}
        self.response = {'token': 'synthetic-token', 'record': {'collectionName': 'users', 'id': 'user00000000001', 'email': self.cfg['email']}, 'meta': {'accessToken': 'never-store'}}
        self.identity = types.SimpleNamespace(IdentityError=IdentityError, login=Mock(), assertion=Mock(return_value='synthetic-assertion'))
        modules = patch.dict(sys.modules, {'pocketcontext_identity': self.identity})
        modules.start()
        self.addCleanup(modules.stop)

    def test_bare_login_selects_hosted_flow(self):
        args = cli.parse(['login', '--no-browser'])
        self.assertFalse(args.google)
        self.assertFalse(args.password)
        self.assertTrue(cli.parse(['login', '--google']).google)

    def test_exchange_checks_identity_and_only_saves_app_token(self):
        with patch.object(cli, 'oauth_send', return_value=(200, self.response)) as send:
            session = cli.identity_login(self.cfg, interactive=True, no_browser=True, timeout=60)
        self.identity.login.assert_called_once_with(self.cfg['email'], no_browser=True, timeout=60)
        self.identity.assertion.assert_called_once_with(self.cfg['email'], self.cfg['url'])
        self.assertEqual(send.call_args.args[2], '/api/context/auth-with-assertion')
        self.assertEqual(session['method'], 'identity')
        saved = cli.session_file(self.cfg).read_text()
        self.assertNotIn('synthetic-assertion', saved)
        self.assertNotIn('never-store', saved)
        self.assertEqual(cli.load_session(self.cfg), session)

    def test_wrong_account_never_saved(self):
        self.response['record']['email'] = 'other@example.com'
        with patch.object(cli, 'oauth_send', return_value=(200, self.response)), self.assertRaises(cli.Fail):
            cli.identity_login(self.cfg)
        self.assertIsNone(cli.load_session(self.cfg))

    def test_central_rejection_never_downgrades_or_sends_app_request(self):
        cli.save_session(self.cfg, {'url': self.cfg['url'], 'email': self.cfg['email'], 'method': 'identity', 'token': 'expired', 'refreshed_at': 0})
        self.identity.assertion.side_effect = IdentityError('secret provider detail')
        with patch.object(cli, 'login') as password, patch.object(cli, 'google_login') as google, patch.object(cli, 'send') as send:
            with self.assertRaises(cli.Fail) as caught:
                cli.call(self.cfg, 'POST', '/api/context/query', {'sql': 'SELECT 1'})
        self.assertNotIn('secret provider detail', str(caught.exception))
        password.assert_not_called()
        google.assert_not_called()
        send.assert_not_called()
        self.identity.login.assert_not_called()

    def test_expired_session_renews_through_identity_before_request(self):
        cli.save_session(self.cfg, {'url': self.cfg['url'], 'email': self.cfg['email'], 'method': 'identity', 'token': 'expired', 'refreshed_at': 0})
        with patch.object(cli, 'oauth_send', return_value=(200, self.response)) as exchange, patch.object(cli, 'send', return_value=(200, {'ok': True})) as send:
            self.assertEqual(cli.call(self.cfg, 'GET', '/api/context/schema'), (200, {'ok': True}))
        self.assertEqual(exchange.call_args.args[2], '/api/context/auth-with-assertion')
        self.assertEqual(send.call_args.args[4], 'synthetic-token')
        self.identity.login.assert_not_called()

    def test_whoami_with_unparsable_token_uses_new_identity_token_without_extending_it(self):
        cli.save_session(self.cfg, {'url': self.cfg['url'], 'email': self.cfg['email'], 'method': 'identity', 'token': 'previous', 'refreshed_at': 0})
        with patch.object(cli, 'oauth_send', return_value=(200, self.response)) as exchange, patch.object(cli, 'send', return_value=(200, self.response)) as send:
            status, data = cli.call(self.cfg, 'POST', '/api/collections/users/auth-refresh')
        self.assertEqual(status, 200)
        self.assertEqual(data['record']['email'], self.cfg['email'])
        self.assertEqual(exchange.call_args.args[2], '/api/context/auth-with-assertion')
        self.assertEqual(send.call_args.args[4], 'synthetic-token')
        self.identity.login.assert_not_called()

    def test_rejected_fresh_app_token_never_downgrades(self):
        session = {'method': 'identity', 'token': jwt(time.time() + 600), 'refreshed_at': time.time()}
        with patch.object(cli, 'load_session', return_value=session), patch.object(cli, 'send', return_value=(401, {})), patch.object(cli, 'login') as password:
            with self.assertRaises(cli.Fail):
                cli.call(self.cfg, 'POST', '/api/context/query', {'sql': 'SELECT 1'})
        password.assert_not_called()
        self.identity.assertion.assert_not_called()

    def save_identity(self, token, refreshed_at=0):
        cli.save_session(self.cfg, {'url': self.cfg['url'], 'email': self.cfg['email'], 'method': 'identity', 'token': token, 'refreshed_at': refreshed_at})

    def test_fresh_token_makes_no_assertion_regardless_of_age(self):
        with patch.object(cli.time, 'time', return_value=10_000):
            self.save_identity(jwt(10_121), refreshed_at=1)
            with patch.object(cli, 'oauth_send') as exchange, patch.object(cli, 'send', return_value=(200, {'ok': True})) as send:
                self.assertEqual(cli.call(self.cfg, 'GET', '/api/context/schema'), (200, {'ok': True}))
        exchange.assert_not_called()
        self.identity.assertion.assert_not_called()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[4], jwt(10_121))

    def test_token_expiring_within_two_minutes_renews_through_identity(self):
        for exp in (10_120, 10_000, 9_000):
            with self.subTest(exp=exp), patch.object(cli.time, 'time', return_value=10_000):
                self.identity.assertion.reset_mock()
                self.save_identity(jwt(exp), refreshed_at=9_999)
                with patch.object(cli, 'oauth_send', return_value=(200, self.response)) as exchange, patch.object(cli, 'send', return_value=(200, {'ok': True})) as send:
                    cli.call(self.cfg, 'GET', '/api/context/schema')
                self.identity.assertion.assert_called_once_with(self.cfg['email'], self.cfg['url'])
                self.assertEqual(exchange.call_args.args[2], '/api/context/auth-with-assertion')
                self.assertEqual(send.call_args.args[4], 'synthetic-token')

    def test_unparsable_expiry_renews_through_identity(self):
        for token in ('opaque', 'a.%%%.c', jwt('soon'), jwt(True), 'header.' + base64.urlsafe_b64encode(b'[]').decode() + '.sig'):
            with self.subTest(token=token):
                self.identity.assertion.reset_mock()
                self.save_identity(token, refreshed_at=time.time())
                with patch.object(cli, 'oauth_send', return_value=(200, self.response)), patch.object(cli, 'send', return_value=(200, {'ok': True})):
                    cli.call(self.cfg, 'GET', '/api/context/schema')
                self.identity.assertion.assert_called_once()

    def test_whoami_with_fresh_token_makes_no_assertion_and_keeps_token(self):
        fresh = jwt(time.time() + 600)
        self.save_identity(fresh)
        returned = {**self.response, 'token': 'returned-by-refresh'}
        with patch.object(cli, 'oauth_send') as exchange, patch.object(cli, 'send', return_value=(200, returned)) as send:
            status, data = cli.call(self.cfg, 'POST', '/api/collections/users/auth-refresh')
        self.assertEqual(status, 200)
        self.assertEqual(data['record']['email'], self.cfg['email'])
        exchange.assert_not_called()
        self.identity.assertion.assert_not_called()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[2], '/api/collections/users/auth-refresh')
        self.assertEqual(send.call_args.args[4], fresh)
        self.assertEqual(cli.load_session(self.cfg)['token'], fresh)

    def test_google_sessions_keep_age_and_whoami_refresh(self):
        google = {**self.response, 'token': 'google-renewed'}
        with patch.object(cli.time, 'time', return_value=10_000):
            cli.save_session(self.cfg, {'url': self.cfg['url'], 'email': self.cfg['email'], 'method': 'google', 'token': jwt(20_000), 'refreshed_at': 9_699})
            with patch.object(cli, 'send', side_effect=[(200, google), (200, {'ok': True})]) as send:
                cli.call(self.cfg, 'GET', '/api/context/schema')
            self.assertTrue(send.call_args_list[0].args[2].endswith('/auth-refresh'))
            self.assertEqual(send.call_args_list[1].args[4], 'google-renewed')
            cli.save_session(self.cfg, {'url': self.cfg['url'], 'email': self.cfg['email'], 'method': 'google', 'token': jwt(20_000), 'refreshed_at': 9_999})
            with patch.object(cli, 'send', return_value=(200, google)) as send:
                cli.call(self.cfg, 'POST', '/api/collections/users/auth-refresh')
            self.assertEqual(send.call_count, 1)
            self.assertEqual(cli.load_session(self.cfg)['token'], 'google-renewed')
        self.identity.assertion.assert_not_called()


if __name__ == '__main__':
    unittest.main()
