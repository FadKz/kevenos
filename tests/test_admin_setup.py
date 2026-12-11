"""First Admin from environment variables, recovery re-arm and owner password retirement."""
import contextlib
import io
import os
import re
import unittest
from unittest.mock import patch

import admin_setup
import test_access_profiles as base
import test_event_access as access
import test_multi_role as multi
import test_passkeys as pk

S = access.S
EMAIL = {'KEVENOS_ADMIN_EMAIL': 'Owner@Example.com', 'KEVENOS_ADMIN_NAME': 'Event Owner'}


class AdminSetup(base.unittest.TestCase):
    setUp_base = base.AccessProfiles.setUp
    request = base.AccessProfiles.request
    login = base.AccessProfiles.login
    issue = base.AccessProfiles.issue
    grants = multi.MultiRole.grants
    call = pk.Passkeys.call
    add = pk.Passkeys.add
    passkey_login = pk.Passkeys.passkey_login

    def setUp(self):
        self.setUp_base()
        self.sent = []
        self.mail = False
        for name, value in (('configured', lambda: self.mail),
                            ('send_system', lambda s, to, subject, body: self.sent.append((to, subject, body)) or 'sent')):
            p = patch.object(admin_setup.event_mail, name, value)
            p.start(); self.addCleanup(p.stop)

    def start(self, **extra):
        log = io.StringIO()
        with contextlib.redirect_stderr(log):
            result = admin_setup.startup(S, {**EMAIL, **extra})
        return result, log.getvalue()

    def anonymous(self, path, body, status=200):
        code, data, headers = access.request('POST', path, body, headers={'X-Event-Context': S.WORKSPACE.context}, auto_context=False)
        self.assertEqual(code, status, data)
        return data, next((v.split(';')[0] for v in headers.get('set-cookie', []) if v.startswith('pp_access=')), None)

    def account(self):
        return S.AUTH_DB.execute("SELECT * FROM person_accounts WHERE email='owner@example.com' AND active=1").fetchone()

    def test_first_admin_is_created_with_a_setup_link_that_only_adds_a_passkey(self):
        issued, log = self.start()
        self.assertEqual(issued['reason'], 'bootstrap')
        self.assertIn('https://event.example.com/welcome#setup=' + issued['token'], log)
        account = self.account()
        self.assertEqual(account['label'], 'Event Owner')
        self.assertEqual(self.start()[0]['reused'], True, 'a valid link is not replaced on every start')
        peek, _ = self.anonymous('/api/access/setup/peek', {'token': issued['token']})
        self.assertEqual(peek, {'label': 'Event Owner', 'code_required': False})
        me, cookie = self.anonymous('/api/access/setup/start', {'token': issued['token']})
        self.assertEqual((me['assurance'], me['passkey_required']), ('setup', True))
        self.call('GET', '/api/admin/credentials', cookie=cookie, dashboard='admin', status=403)
        self.add(cookie, pk.Authenticator())
        self.call('GET', '/api/admin/credentials', cookie=cookie, dashboard='admin')
        self.anonymous('/api/access/setup/start', {'token': issued['token']}, status=403)
        self.assertTrue(admin_setup.setup_complete(S))
        # The owner password is retired, and so is the existing owner session.
        self.request('POST', '/api/access/login', {'password': S.CFG['password']}, status=403)
        self.call('GET', '/api/admin/credentials', cookie=self.admin, status=401)
        result, log = self.start()
        self.assertIsNone(result)
        self.assertIn('can be removed', log)

    def test_with_mail_the_emailed_code_is_also_needed(self):
        self.mail = True
        issued, log = self.start()
        self.assertNotIn(issued['code'], log)
        to, _, body = self.sent[-1]
        self.assertEqual(to, 'owner@example.com')
        self.assertIn(issued['code'], body)
        self.assertEqual(self.anonymous('/api/access/setup/peek', {'token': issued['token']})[0]['code_required'], True)
        self.anonymous('/api/access/setup/start', {'token': issued['token']}, status=403)
        wrong = '%06d' % ((int(issued['code']) + 1) % 1000000)
        self.anonymous('/api/access/setup/start', {'token': issued['token'], 'code': wrong}, status=403)
        S.FAILS.clear(); S.AUTH_DB.execute('DELETE FROM auth_rate_events'); S.AUTH_DB.commit()
        me, _ = self.anonymous('/api/access/setup/start', {'token': issued['token'], 'code': issued['code']})
        self.assertEqual(me['assurance'], 'setup')

    def test_wrong_codes_end_the_link(self):
        self.mail = True
        issued, _ = self.start()
        wrong = '%06d' % ((int(issued['code']) + 1) % 1000000)
        for _ in range(admin_setup.CODE_ATTEMPTS):
            S.FAILS.clear(); S.AUTH_DB.execute('DELETE FROM auth_rate_events'); S.AUTH_DB.commit()
            self.anonymous('/api/access/setup/start', {'token': issued['token'], 'code': wrong}, status=403)
        S.FAILS.clear(); S.AUTH_DB.execute('DELETE FROM auth_rate_events'); S.AUTH_DB.commit()
        self.anonymous('/api/access/setup/start', {'token': issued['token'], 'code': issued['code']}, status=403)

    def complete_setup(self):
        issued, _ = self.start()
        _, cookie = self.anonymous('/api/access/setup/start', {'token': issued['token']})
        device = pk.Authenticator()
        self.add(cookie, device)
        return device

    def test_recovery_issues_a_new_link_once_and_keeps_everything(self):
        old_device = self.complete_setup()
        aid = self.account()['id']
        self.assertIsNone(self.start()[0])
        short, log = self.start(KEVENOS_ADMIN_RECOVERY='too-short')
        self.assertIsNone(short)
        self.assertIn('16 characters', log)
        issued, _ = self.start(KEVENOS_ADMIN_RECOVERY='synthetic-recovery-value-1')
        self.assertEqual((issued['reason'], issued['account_id']), ('recovery', aid))
        self.assertIsNone(self.start(KEVENOS_ADMIN_RECOVERY='synthetic-recovery-value-1')[0], 'the same value never works twice')
        _, cookie = self.anonymous('/api/access/setup/start', {'token': issued['token']})
        self.add(cookie, pk.Authenticator(), label='Replacement')
        self.assertEqual(S.AUTH_DB.execute("SELECT count(*) FROM account_identities WHERE account_id=? AND kind='passkey'", (aid,)).fetchone()[0], 2)
        self.passkey_login(old_device)

    def test_recovery_recreates_a_removed_admin_and_restores_the_role(self):
        self.complete_setup()
        aid = self.account()['id']
        S.AUTH_DB.execute("DELETE FROM account_grants WHERE account_id=? AND role='admin'", (aid,)); S.AUTH_DB.commit()
        import auth_store
        with S.AUTH_DB:
            auth_store.issue_challenge(S, S.AUTH_DB, 'invite', {}, 3600, subject=aid)
        issued, _ = self.start(KEVENOS_ADMIN_RECOVERY='synthetic-recovery-value-2')
        self.assertEqual((issued['account_id'], issued['changed']), (aid, 'admin-restored'))
        self.assertIsNone(auth_store.challenge_expiry(S.AUTH_DB, 'invite', aid), 'restoring Admin ends older invites')
        S.AUTH_DB.execute('UPDATE person_accounts SET active=0 WHERE id=?', (aid,)); S.AUTH_DB.commit()
        issued, _ = self.start(KEVENOS_ADMIN_RECOVERY='synthetic-recovery-value-3')
        self.assertEqual(issued['changed'], 'created')
        self.assertNotEqual(issued['account_id'], aid)
        self.assertEqual(self.account()['id'], issued['account_id'])

    def test_recovery_needs_an_admin_email_and_other_admins_are_told(self):
        result, log = self.start(KEVENOS_ADMIN_EMAIL='', KEVENOS_ADMIN_RECOVERY='synthetic-recovery-value-4')
        self.assertIsNone(result)
        self.assertIn('KEVENOS_ADMIN_EMAIL', log)
        other = self.issue('desk')
        self.grants(other['credential'], [{'role': 'admin'}])
        self.complete_setup()
        S.AUTH_DB.execute("UPDATE person_accounts SET email='second@example.com' WHERE id=?", (other['credential']['id'],)); S.AUTH_DB.commit()
        self.mail = True
        self.start(KEVENOS_ADMIN_RECOVERY='synthetic-recovery-value-5')
        self.assertIn(('second@example.com', 'KevenOS Admin recovery was used'), [(to, subject) for to, subject, _ in self.sent])

    def test_one_link_cannot_leave_a_second_session_behind(self):
        issued, _ = self.start()
        _, first = self.anonymous('/api/access/setup/start', {'token': issued['token']})
        _, second = self.anonymous('/api/access/setup/start', {'token': issued['token']})
        self.add(first, pk.Authenticator())
        self.call('POST', '/api/access/passkeys/register/options', {}, second, status=401)

    def test_bootstrap_never_promotes_an_existing_non_admin_account(self):
        other = self.issue('desk')
        self.grants(other['credential'], [{'role': 'organizer'}])
        S.AUTH_DB.execute("UPDATE person_accounts SET email='owner@example.com' WHERE id=?", (other['credential']['id'],)); S.AUTH_DB.commit()
        result, log = self.start()
        self.assertIsNone(result)
        self.assertIn('not promoted', log)
        self.assertIsNone(S.AUTH_DB.execute("SELECT 1 FROM account_grants WHERE account_id=? AND role='admin'", (other['credential']['id'],)).fetchone())

    def test_a_short_recovery_value_does_not_block_first_setup(self):
        result, log = self.start(KEVENOS_ADMIN_RECOVERY='short')
        self.assertEqual(result['reason'], 'bootstrap')
        self.assertIn('16 characters', log)

    def test_an_account_without_a_sign_in_record_gets_one(self):
        self.complete_setup()
        aid = self.account()['id']
        S.AUTH_DB.execute('DELETE FROM role_sessions'); S.AUTH_DB.execute('DELETE FROM access_credentials WHERE account_id=?', (aid,)); S.AUTH_DB.commit()
        issued, _ = self.start(KEVENOS_ADMIN_RECOVERY='synthetic-recovery-value-6')
        self.assertEqual(issued['changed'], 'credential-restored')
        self.anonymous('/api/access/setup/start', {'token': issued['token']})

    def test_an_admin_passkey_added_any_way_completes_setup_on_a_named_install(self):
        issued, cookie = pk.Passkeys.person(self, [{'role': 'admin'}])
        with patch.dict(os.environ, EMAIL):
            self.add(cookie, pk.Authenticator())
        self.assertTrue(admin_setup.setup_complete(S))

    def test_an_admin_passkey_on_an_unnamed_install_does_not_retire_the_owner_password(self):
        _, cookie = pk.Passkeys.person(self, [{'role': 'admin'}])
        with patch.dict(os.environ, {'KEVENOS_ADMIN_EMAIL': ''}):
            self.add(cookie, pk.Authenticator())
        self.assertFalse(admin_setup.setup_complete(S))

    def test_a_failed_setup_email_withdraws_the_link_and_never_logs_the_code(self):
        self.mail = True
        p = patch.object(admin_setup.event_mail, 'send_system', lambda *a: 'failed')
        p.start(); self.addCleanup(p.stop)
        issued, log = self.start()
        self.assertNotIn(issued['code'], log)
        self.assertIn('withdrawn', log)
        self.anonymous('/api/access/setup/peek', {'token': issued['token']}, status=403)
        # The next start issues a fresh link rather than reusing the withdrawn one.
        again, _ = self.start()
        self.assertNotEqual(again.get('token'), issued['token'])
        self.assertFalse(again.get('reused'))

    def test_demo_and_unnamed_installs_keep_the_owner_password(self):
        self.complete_setup()
        with patch.dict(os.environ, {'KEVENOS_DEMO_ROLE_PASSWORDS': '1'}):
            self.assertFalse(admin_setup.owner_password_retired(S))
        self.assertTrue(admin_setup.owner_password_retired(S))

    def test_owner_password_keeps_working_until_an_admin_has_a_passkey(self):
        self.login('admin', S.CFG['password'])
        self.assertFalse(admin_setup.owner_password_retired(S))
        with patch.dict(os.environ, {'KEVENOS_HOSTED': '0'}):
            self.assertIsNone(admin_setup.startup(S, EMAIL))

    def test_the_requirement_defaults_on_when_the_first_admin_is_named(self):
        import auth_store
        with patch.dict(os.environ, {'KEVENOS_ADMIN_EMAIL': 'owner@example.com'}):
            os.environ.pop('KEVENOS_ADMIN_PASSKEY_REQUIRED', None)
            self.assertTrue(auth_store.admin_passkey_required())
            with patch.dict(os.environ, {'KEVENOS_ADMIN_PASSKEY_REQUIRED': '0'}):
                self.assertFalse(auth_store.admin_passkey_required())
        with patch.dict(os.environ, {'KEVENOS_ADMIN_EMAIL': ''}):
            self.assertFalse(auth_store.admin_passkey_required())

    def test_setup_state_survives_the_live_transition(self):
        import event_transition
        with open(event_transition.__file__, encoding='utf-8') as handle:
            source = handle.read()
        for key in admin_setup.STATE_KEYS:
            self.assertIn(key, source)


if __name__ == '__main__':
    unittest.main()
