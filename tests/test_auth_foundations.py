"""HTTPS-only public address and shared sign-in state (rate limits, challenges, identities, account email)."""
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import patch

import auth_store
import public_origin
import test_api as T
from test_event_access import request

S = T.S


class PublicAddress(unittest.TestCase):
    def test_only_https_or_localhost_is_accepted(self):
        for value in ('https://event.example.com', 'https://event.example.com:8443/desk/', 'http://localhost:8080',
                      'http://127.0.0.1:8080', 'http://[::1]:8080'):
            self.assertEqual(public_origin.validate(value), value.rstrip('/'))
        for value in ('http://event.example.com', 'http://192.168.1.20:8080', 'http://event-laptop.local', 'event.example.com',
                      'ftp://event.example.com', 'https://', 'https://user:secret@event.example.com',
                      'https://event.example.com?x=1', 'https://event.example.com#top', 'https://event.example.com:99999',
                      'https://event .example.com', 'javascript:alert(1)'):
            with self.assertRaises(ValueError, msg=value):
                public_origin.validate(value)

    def test_startup_refuses_plain_http_and_hosted_without_an_address(self):
        with self.assertRaisesRegex(RuntimeError, 'https://'):
            public_origin.startup_check(False, {'KEVENOS_PUBLIC_URL': 'http://192.168.1.20:8080'})
        with self.assertRaisesRegex(RuntimeError, 'Hosted mode'):
            public_origin.startup_check(True, {})
        self.assertEqual(public_origin.startup_check(True, {'KEVENOS_PUBLIC_URL': 'https://event.example.com/'}), 'https://event.example.com')
        self.assertEqual(public_origin.startup_check(False, {}), '')

    def test_local_kit_serves_loopback_and_its_https_address_only(self):
        allowed = public_origin.request_allowed
        for host in ('localhost', 'localhost:8080', '127.0.0.1:8080', '[::1]:8080', 'LOCALHOST'):
            self.assertTrue(allowed(host, False, {}), host)
        for host in ('192.168.1.20:8080', 'event-laptop.local', 'event.example.com', '', 'bad host', 'a@localhost'):
            self.assertFalse(allowed(host, False, {}), host)
        address = {'KEVENOS_PUBLIC_URL': 'https://event.example.com'}
        self.assertTrue(allowed('event.example.com', False, address))
        self.assertFalse(allowed('192.168.1.20:8080', False, address))
        self.assertTrue(allowed('anything.example.org', True, {}))


class PlainHttpRequests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {'KEVENOS_HOSTED': '0'})
        env.start(); self.addCleanup(env.stop)
        os.environ.pop('KEVENOS_PUBLIC_URL', None)

    def get(self, host, method='GET'):
        return request(method, '/api/info', {} if method == 'POST' else None, headers={'Host': host})

    def test_health_probes_answer_on_any_address(self):
        self.assertNotEqual(request('GET', '/healthz', headers={'Host': '172.18.0.4:8080'})[0], 421)

    def test_other_devices_are_refused_without_an_https_address(self):
        status, body, _ = self.get('192.168.1.20:8080')
        self.assertEqual(status, 421)
        self.assertEqual(body['code'], 'https_required')
        self.assertNotEqual(self.get('localhost:8080')[0], 421)

    def test_other_devices_are_sent_to_the_https_address(self):
        os.environ['KEVENOS_PUBLIC_URL'] = 'https://event.example.com'
        status, _, headers = self.get('192.168.1.20:8080')
        self.assertEqual(status, 308)
        self.assertEqual(headers['location'], ['https://event.example.com/api/info'])
        self.assertEqual(self.get('192.168.1.20:8080', 'POST')[0], 421)
        self.assertNotEqual(self.get('event.example.com')[0], 421)


class SharedSignInState(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.previous = S.CFG, S.DB, S.DATA, S.CONTENT
        self.addCleanup(self.restore)
        S.DATA = self.tmp.name
        S.CFG = S.load_config(str(Path(S.DATA) / 'config.json'))
        S.CFG['guest_password'] = 'SyntheticGuest8!'
        self.path = str(Path(S.DATA) / 'db')
        S.DB = S.open_db(self.path)
        S.CONTENT = S.bundled_content(); S.FAILS.clear()
        env = patch.dict(os.environ, {'KEVENOS_HOSTED': '1', 'KEVENOS_GATEWAY_ENABLED': '0'})
        env.start(); self.addCleanup(env.stop)

    def restore(self):
        S.DB.close(); S.CFG, S.DB, S.DATA, S.CONTENT = self.previous

    def second_instance(self):
        other = S.open_db(self.path)
        self.addCleanup(other.close)
        return other

    def test_challenges_are_single_use_across_instances(self):
        with S.LOCK, S.DB:
            token = auth_store.issue_challenge(S, S.DB, 'passkey.register', {'challenge': 'abc'}, 300, subject='account-1')
        stored = S.DB.execute('SELECT * FROM auth_challenges').fetchone()
        self.assertNotIn(token, json.dumps(dict(stored)))
        other = self.second_instance()
        self.assertIsNone(auth_store.consume_challenge(S, other, 'passkey.login', token))
        self.assertIsNone(auth_store.consume_challenge(S, other, 'passkey.register', token, subject='account-2'))
        self.assertEqual(auth_store.peek_challenge(S, other, 'passkey.register', token), {'challenge': 'abc'})
        with other:
            self.assertEqual(auth_store.consume_challenge(S, other, 'passkey.register', token, subject='account-1'), {'challenge': 'abc'})
        self.assertIsNone(auth_store.consume_challenge(S, S.DB, 'passkey.register', token))

    def test_expired_and_malformed_challenges_are_refused(self):
        with S.LOCK, S.DB:
            token = auth_store.issue_challenge(S, S.DB, 'email.link', {}, 1)
            S.DB.execute('UPDATE auth_challenges SET expires=?', (time.time() - 1,))
        self.assertIsNone(auth_store.consume_challenge(S, S.DB, 'email.link', token))
        for bad in (None, '', 'x' * 43 + '!', token + 'x'):
            self.assertIsNone(auth_store.consume_challenge(S, S.DB, 'email.link', bad))
        for purpose, ttl in (('Bad Purpose', 60), ('email.link', 0), ('email.link', 10 ** 9)):
            with self.assertRaises(ValueError):
                auth_store.issue_challenge(S, S.DB, purpose, {}, ttl)

    def test_sign_in_limit_is_shared_by_every_instance(self):
        for _ in range(S.SIGNIN_LIMIT - 1):
            self.assertFalse(S.throttled('203.0.113.7', True))
        other = self.second_instance()
        self.assertFalse(auth_store.rate_limited(S, other, 'signin-ip:203.0.113.7', S.SIGNIN_LIMIT, S.SIGNIN_WINDOW))
        with other:
            self.assertTrue(auth_store.rate_limited(S, other, 'signin-ip:203.0.113.7', S.SIGNIN_LIMIT, S.SIGNIN_WINDOW, record=True))
        self.assertTrue(S.throttled('203.0.113.7'))
        self.assertFalse(S.throttled('203.0.113.8'))
        S.FAILS.clear()
        self.assertTrue(S.throttled('203.0.113.7'), 'clearing process memory must not reset the shared limit')
        self.assertFalse(auth_store.rate_limited(S, S.DB, 'signin-ip:203.0.113.7', S.SIGNIN_LIMIT, S.SIGNIN_WINDOW,
                                                 now=time.time() + S.SIGNIN_WINDOW + 1))
        self.assertNotIn('203.0.113.7', json.dumps([dict(r) for r in S.DB.execute('SELECT * FROM auth_rate_events')]))

    def test_simultaneous_attempts_are_counted_before_they_are_checked(self):
        def attempt(release):
            self.assertFalse(S.throttled('203.0.113.9'))
            if release:
                S.finish_signin_attempt()
        for release in (True, True, False, False, False, False, False, False, False, False):
            worker = threading.Thread(target=attempt, args=(release,))
            worker.start(); worker.join()
        # Eight attempts are still in flight (none verified yet): the ninth is refused.
        self.assertTrue(S.throttled('203.0.113.9'))
        self.assertEqual(S.DB.execute('SELECT count(*) FROM auth_rate_events').fetchone()[0], 8)
        # A failure keeps its reserved slot instead of adding a second one.
        S.DB.execute('DELETE FROM auth_rate_events')
        S.DB.commit()
        self.assertFalse(S.throttled('203.0.113.9'))
        self.assertFalse(S.throttled('203.0.113.9', True))
        S.finish_signin_attempt()
        self.assertEqual(S.DB.execute('SELECT count(*) FROM auth_rate_events').fetchone()[0], 1)

    def test_successful_sign_in_releases_its_slot(self):
        for _ in range(S.SIGNIN_LIMIT + 2):
            self.assertEqual(request('POST', '/api/access/login', {'password': S.CFG['password']})[0], 200)
        self.assertEqual(S.DB.execute('SELECT count(*) FROM auth_rate_events').fetchone()[0], 0)
        for _ in range(S.SIGNIN_LIMIT):
            self.assertEqual(request('POST', '/api/access/login', {'password': 'wrong password'})[0], 403)
        self.assertEqual(request('POST', '/api/access/login', {'password': S.CFG['password']})[0], 429)

    def test_challenge_subject_comparison_handles_any_text(self):
        with S.LOCK, S.DB:
            token = auth_store.issue_challenge(S, S.DB, 'email.link', {'ok': True}, 60, subject='renée')
        self.assertIsNone(auth_store.peek_challenge(S, S.DB, 'email.link', token, subject='zoë'))
        self.assertIsNone(auth_store.peek_challenge(S, S.DB, 'email.link', token, subject=7))
        self.assertEqual(auth_store.peek_challenge(S, S.DB, 'email.link', token, subject='renée'), {'ok': True})

    def test_hosted_requests_forwarded_over_plain_http_are_sent_to_https(self):
        with patch.dict(os.environ, {'KEVENOS_PUBLIC_URL': 'https://event.example.com'}):
            status, _, headers = request('GET', '/admin', headers={'X-Forwarded-Proto': 'http'})
            self.assertEqual((status, headers['location']), (308, ['https://event.example.com/admin']))
            self.assertNotIn(request('GET', '/admin', headers={'X-Forwarded-Proto': 'https'})[0], (308, 421))

    def test_identities_are_unique_and_follow_linked_accounts(self):
        admin = login_owner()
        account = create_staff(admin, 'Example Organizer', 'organizer')
        with S.LOCK, S.DB:
            auth_store.add_identity(S.DB, account, 'passkey', 'event.example.com', 'credential-1', 'Laptop')
            with self.assertRaisesRegex(ValueError, 'already belongs'):
                auth_store.add_identity(S.DB, account, 'passkey', 'event.example.com', 'credential-1')
            with self.assertRaises(ValueError):
                auth_store.add_identity(S.DB, account, 'password', 'x', 'y')
            with self.assertRaises(ValueError):
                auth_store.add_identity(S.DB, 'missing', 'oidc', 'https://accounts.google.com', 'sub')
        self.assertEqual(auth_store.find_identity(S.DB, 'passkey', 'event.example.com', 'credential-1')['account_id'], account)
        self.assertEqual([i['label'] for i in auth_store.identities(S.DB, account)], ['Laptop'])

    def test_admin_sets_a_unique_normalized_email(self):
        admin = login_owner()
        S.event_access.seed_guest(S)
        first = create_staff(admin, 'Example Organizer', 'organizer')
        second = create_staff(admin, 'Example Scorer', 'scoring')
        revision = account(admin, first)['revision']
        status, body, _ = set_email(admin, first, revision, '  Organizer@Example.COM ')
        self.assertEqual(status, 200, body)
        self.assertEqual(account(admin, first)['email'], 'organizer@example.com')
        status, body, _ = set_email(admin, second, account(admin, second)['revision'], 'organizer@example.com')
        self.assertEqual(status, 400); self.assertIn('another account', body['error'])
        for bad in ('not-an-address', 'a@b', 'two@example.com,three@example.com', 'ünï@example.com', 42):
            status, body, _ = set_email(admin, second, account(admin, second)['revision'], bad)
            self.assertEqual(status, 400, bad); self.assertEqual(body['error'], 'Enter one email address.')
        status, body, _ = set_email(admin, 'guest', account(admin, 'guest')['revision'], 'guests@example.com')
        self.assertEqual(status, 400); self.assertIn('Guest', body['error'])
        status, body, _ = set_email(admin, first, account(admin, first)['revision'], '')
        self.assertEqual(status, 200, body)
        self.assertEqual(account(admin, first)['email'], '')
        audit = ' '.join(r['detail'] for r in S.DB.execute("SELECT detail FROM audit WHERE action='account-email'"))
        self.assertNotIn('organizer@example.com', audit)

    def test_existing_databases_gain_the_new_columns_and_tables(self):
        S.DB.execute('DROP INDEX person_account_email')
        S.DB.execute('ALTER TABLE person_accounts DROP COLUMN email')
        for table in ('auth_rate_events', 'auth_challenges', 'account_identities'):
            S.DB.execute('DROP TABLE ' + table)
        S.DB.execute("UPDATE kv SET v='14' WHERE k='schema_version'")
        S.DB.commit(); S.DB.close()
        S.DB = S.open_db(self.path)
        self.assertIn('email', {r['name'] for r in S.DB.execute('PRAGMA table_info(person_accounts)')})
        tables = {r[0] for r in S.DB.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertLessEqual({'auth_rate_events', 'auth_challenges', 'account_identities'}, tables)
        self.assertEqual(S.kv_get('schema_version'), S.SCHEMA_VERSION)


def login_owner():
    status, body, headers = request('POST', '/api/access/login', {'password': S.CFG['password']})
    assert status == 200, body
    return next(x for x in headers['set-cookie'] if x.startswith('pp_access=')).split(';')[0]


def create_staff(admin, label, role):
    status, body, _ = request('POST', '/api/admin/credentials', {'action': 'create', 'role': role, 'label': label}, admin)
    assert status == 200, body
    return body['credential']['id']


def account(admin, account_id):
    status, body, _ = request('GET', '/api/admin/accounts', cookie=admin)
    assert status == 200, body
    return next(a for a in body['accounts'] if a['id'] == account_id)


def set_email(admin, account_id, revision, email):
    return request('POST', '/api/admin/accounts', {'action': 'email', 'id': account_id, 'revision': revision,
                                                   'reason': 'Synthetic email update', 'email': email}, admin)


if __name__ == '__main__':
    unittest.main()
