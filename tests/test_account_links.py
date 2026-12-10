"""Invite links, email sign-in codes and sign-in notices."""
import os
import re
import unittest
from unittest.mock import patch

import account_links
import test_access_profiles as base
import test_event_access as access
import test_multi_role as multi
import test_passkeys as pk

S = access.S
SEND_SYSTEM = account_links.event_mail.send_system


class Immediate:
    """Run background sends inline so tests can read them."""
    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


class AccountLinks(base.unittest.TestCase):
    setUp_base = base.AccessProfiles.setUp
    request = base.AccessProfiles.request
    login = base.AccessProfiles.login
    issue = base.AccessProfiles.issue
    grants = multi.MultiRole.grants
    call = pk.Passkeys.call
    person = pk.Passkeys.person
    add = pk.Passkeys.add
    revision = pk.Passkeys.revision

    def setUp(self):
        self.setUp_base()
        self.sent = []
        for target, value in ((account_links, 'mail_available'), (account_links.event_mail, 'send_system'),
                              (account_links.threading, 'Thread')):
            replacement = {'mail_available': lambda: True,
                           'send_system': lambda s, to, subject, body: self.sent.append((to, subject, body)) or 'sent',
                           'Thread': Immediate}[value]
            p = patch.object(target, value, replacement)
            p.start(); self.addCleanup(p.stop)

    def anonymous(self, path, body, status=200):
        code, data, headers = access.request('POST', path, body, headers={'X-Event-Context': S.WORKSPACE.context}, auto_context=False)
        self.assertEqual(code, status, data)
        cookie = next((v.split(';')[0] for v in headers.get('set-cookie', []) if v.startswith('pp_access=')), None)
        return data, cookie

    def set_email(self, issued, email):
        aid = issued['credential']['id']
        self.call('POST', '/api/admin/accounts', {'action': 'email', 'id': aid, 'revision': self.revision(aid),
                                                  'reason': 'Contact address', 'email': email})

    def secret(self, url, kind):
        match = re.search(r'/welcome#' + kind + r'=([A-Za-z0-9_-]{43})(?:\.(\d{6}))?$', url)
        self.assertIsNotNone(match, url)
        return match.groups()

    # ---- invites ----

    def test_invite_link_is_shared_when_not_emailed_and_works_once(self):
        issued, _ = self.person([{'role': 'judge', 'station': 2}])
        invite, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']})
        self.assertTrue(invite['url'].startswith('https://event.example.com/welcome#invite='))
        token, _ = self.secret(invite['url'], 'invite')
        peek, _ = self.anonymous('/api/access/invite/peek', {'token': token})
        self.assertEqual((peek['label'], peek['roles']), ('Synthetic desk', ['Judging']))
        # Opening (peeking) twice uses nothing up.
        self.anonymous('/api/access/invite/peek', {'token': token})
        me, cookie = self.anonymous('/api/access/invite/accept', {'token': token})
        self.assertEqual((me['assurance'], me['next']), ('invite', '/home'))
        self.assertEqual(self.call('GET', '/api/access/me', cookie=cookie, dashboard='judge')[0]['station'], 2)
        self.anonymous('/api/access/invite/accept', {'token': token}, status=403)
        self.anonymous('/api/access/invite/peek', {'token': token}, status=404)
        accounts, _ = self.call('GET', '/api/admin/accounts')
        self.assertIsNone(next(a for a in accounts['accounts'] if a['id'] == issued['credential']['id'])['invite_expires'])

    def test_a_new_invite_replaces_the_old_one_and_sets_a_private_password(self):
        issued, _ = self.person([{'role': 'registration'}])
        first, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']})
        second, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']})
        self.anonymous('/api/access/invite/peek', {'token': self.secret(first['url'], 'invite')[0]}, status=404)
        token = self.secret(second['url'], 'invite')[0]
        data, _ = self.anonymous('/api/access/invite/accept', {'token': token, 'password': 'short'}, status=400)
        self.assertIn('12', data['error'])
        self.anonymous('/api/access/invite/accept', {'token': token, 'password': 'Synthetic chosen 42'})
        self.request('POST', '/api/access/login', {'password': issued['password']}, status=403)
        self.login('desk', 'Synthetic chosen 42')
        # Signing in with a chosen password never seals it for Admin to reveal.
        row = S.AUTH_DB.execute('SELECT * FROM access_credentials WHERE id=?', (issued['credential']['id'],)).fetchone()
        self.assertEqual(bytes(row['password_box']), b'')
        with self.assertRaisesRegex(ValueError, 'chose their own password'):
            S.event_access.reveal_password(S, row)

    def test_a_refused_password_uses_up_the_invite(self):
        issued, _ = self.person([{'role': 'registration'}])
        other, _ = self.person([{'role': 'judge', 'station': 1}])
        for clash in (S.CFG['password'], other['password']):
            invite, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']})
            token = self.secret(invite['url'], 'invite')[0]
            self.anonymous('/api/access/invite/accept', {'token': token, 'password': clash if len(clash) >= 12 else clash + 'x' * 12}, status=400 if len(clash) >= 12 else 403)
            self.anonymous('/api/access/invite/accept', {'token': token}, status=403)
        # Without a valid invite, a guess at the owner password reveals nothing.
        data, _ = self.anonymous('/api/access/invite/accept', {'token': 'x' * 43, 'password': S.CFG['password'] + 'x' * 12}, status=403)
        self.assertNotIn('password', data['error'].lower())

    def test_admins_with_passkeys_get_emailed_invites_only_and_cannot_replace_by_email(self):
        issued, cookie = self.person([{'role': 'admin'}])
        aid = issued['credential']['id']
        self.set_email(issued, 'admin@example.com')
        _, other = self.person([{'role': 'admin'}])
        self.add(self.login('desk', issued['password']), pk.Authenticator())
        # The owner sign-in is retired now; another Admin (password, requirement off) continues.
        self.admin = other
        data, _ = self.call('POST', '/api/admin/accounts/invite', {'id': aid}, dashboard='admin', status=400)
        self.assertIn('Email the invite', data['error'])
        self.call('POST', '/api/admin/accounts/invite', {'id': aid, 'send': True}, dashboard='admin')
        token = self.secret(re.search(r'https://\S+', self.sent[-1][2]).group(0), 'invite')[0]
        _, invited = self.anonymous('/api/access/invite/accept', {'token': token})
        data, _ = self.call('POST', '/api/access/passkeys/register/options', {}, invited, status=403)
        self.assertIn('another Admin', data['error'])
        self.call('POST', '/api/admin/accounts', {'action': 'reset-passkeys', 'id': aid, 'revision': self.revision(aid),
                                                  'reason': 'Lost phone'}, dashboard='admin')
        self.add(self.login('desk', issued['password']), pk.Authenticator())

    def test_invites_are_emailed_when_mail_and_an_address_exist(self):
        issued, _ = self.person([{'role': 'organizer'}])
        data, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id'], 'send': True}, status=400)
        self.assertIn('email address', data['error'])
        self.set_email(issued, 'Organizer@Example.com')
        result, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id'], 'send': True})
        self.assertEqual(result['emailed'], 'organizer@example.com')
        self.assertNotIn('url', result)
        to, _, body = self.sent[-1]
        self.assertEqual(to, 'organizer@example.com')
        token = self.secret(re.search(r'https://\S+', body).group(0), 'invite')[0]
        self.anonymous('/api/access/invite/accept', {'token': token})

    def test_invites_are_admin_only_and_not_for_participants_or_guests(self):
        issued, cookie = self.person([{'role': 'registration'}])
        self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']}, cookie, dashboard='registration', status=403)
        self.login('guest', S.CFG['guest_password'])
        guest = S.AUTH_DB.execute("SELECT account_id FROM access_credentials WHERE role='guest'").fetchone()['account_id']
        self.call('POST', '/api/admin/accounts/invite', {'id': guest}, status=400)
        self.anonymous('/api/admin/accounts/invite', {'id': issued['credential']['id']}, status=401)

    def test_invite_sessions_do_not_open_admin_when_passkeys_are_required(self):
        env = patch.dict(os.environ, {'KEVENOS_ADMIN_PASSKEY_REQUIRED': '1'})
        env.start(); self.addCleanup(env.stop)
        issued, _ = self.person([{'role': 'admin'}])
        invite, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']})
        me, cookie = self.anonymous('/api/access/invite/accept', {'token': self.secret(invite['url'], 'invite')[0]})
        self.assertTrue(me['passkey_required'])
        self.call('GET', '/api/admin/credentials', cookie=cookie, dashboard='admin', status=403)
        self.add(cookie, pk.Authenticator())
        self.call('GET', '/api/admin/credentials', cookie=cookie, dashboard='admin')

    # ---- email sign-in ----

    def start_email(self, email, status=200):
        return self.anonymous('/api/access/email/start', {'email': email}, status=status)[0]

    def test_email_code_signs_in_once(self):
        issued, _ = self.person([{'role': 'judge', 'station': 3}])
        self.set_email(issued, 'judge@example.com')
        started = self.start_email('JUDGE@example.com')
        to, _, body = self.sent[-1]
        code = re.search(r'code is: (\d{6})', body).group(1)
        self.assertEqual(to, 'judge@example.com')
        link_flow, link_code = self.secret(re.search(r'https://\S+', body).group(0), 'email')
        self.assertEqual((link_flow, link_code), (started['flow'], code))
        me, cookie = self.anonymous('/api/access/email/verify', {'flow': started['flow'], 'code': code})
        self.assertEqual(me['assurance'], 'email')
        self.assertEqual(self.call('GET', '/api/access/me', cookie=cookie, dashboard='judge')[0]['station'], 3)
        self.anonymous('/api/access/email/verify', {'flow': started['flow'], 'code': code}, status=403)

    def test_unknown_addresses_get_the_same_answer_and_nothing_is_sent(self):
        known, _ = self.person([{'role': 'judge', 'station': 1}])
        self.set_email(known, 'known@example.com')
        a = self.start_email('known@example.com')
        b = self.start_email('nobody@example.com')
        self.assertEqual(set(a), set(b))
        self.assertEqual(a['message'], b['message'])
        self.assertEqual(len(self.sent), 1)
        self.anonymous('/api/access/email/verify', {'flow': b['flow'], 'code': '123456'}, status=403)

    def test_five_wrong_codes_end_the_flow(self):
        issued, _ = self.person([{'role': 'judge', 'station': 1}])
        self.set_email(issued, 'judge@example.com')
        started = self.start_email('judge@example.com')
        code = re.search(r'code is: (\d{6})', self.sent[-1][2]).group(1)
        wrong = '%06d' % ((int(code) + 1) % 1000000)
        S.FAILS.clear()
        for _ in range(account_links.CODE_ATTEMPTS):
            self.anonymous('/api/access/email/verify', {'flow': started['flow'], 'code': wrong}, status=403)
        S.FAILS.clear()
        S.AUTH_DB.execute('DELETE FROM auth_rate_events'); S.AUTH_DB.commit()
        self.anonymous('/api/access/email/verify', {'flow': started['flow'], 'code': code}, status=403)

    def test_requests_per_address_are_limited(self):
        issued, _ = self.person([{'role': 'judge', 'station': 1}])
        self.set_email(issued, 'judge@example.com')
        for _ in range(account_links.EMAIL_LIMIT):
            self.start_email('judge@example.com')
        self.start_email('judge@example.com', status=429)
        self.assertEqual(len(self.sent), account_links.EMAIL_LIMIT)

    def test_email_sign_in_is_off_without_mail(self):
        with patch.object(account_links, 'mail_available', lambda: False):
            self.start_email('judge@example.com', status=503)
            code, methods, _ = access.request('GET', '/api/access/methods', auto_context=False)
            self.assertEqual((code, methods['email']), (200, False))

    def test_email_sessions_can_replace_a_passkey_and_the_owner_is_told(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 1}])
        self.add(cookie, pk.Authenticator())
        self.set_email(issued, 'judge@example.com')
        password_session = self.login('desk', issued['password'])
        self.call('POST', '/api/access/passkeys/register/options', {}, password_session, status=403)
        started = self.start_email('judge@example.com')
        code = re.search(r'code is: (\d{6})', self.sent[-1][2]).group(1)
        _, email_session = self.anonymous('/api/access/email/verify', {'flow': started['flow'], 'code': code})
        before = len(self.sent)
        self.add(email_session, pk.Authenticator(), label='New phone')
        self.assertEqual(len(self.sent), before + 1)
        to, subject, body = self.sent[-1]
        self.assertEqual((to, subject), ('judge@example.com', 'A passkey was added to your KevenOS account'))
        self.assertIn('New phone', body)

    def test_system_messages_use_the_shared_delivery_log_and_limits(self):
        mail = account_links.event_mail
        with patch.object(mail, 'smtp_password', lambda: 'synthetic'), \
                patch.object(mail, 'deliver', lambda *args: ('sent', '')) as _:
            self.assertEqual(SEND_SYSTEM(S, 'person@example.com', 'Your KevenOS sign-in code', 'code 123456'), 'sent')
            row = S.DB.execute("SELECT * FROM notifications WHERE actor_credential='system'").fetchone()
            self.assertEqual((row['recipient'], row['status']), ('person@example.com', 'sent'))
            self.assertNotIn('123456', ' '.join(str(v) for v in tuple(row)))
            with patch.object(mail, 'rate_limited', lambda s, now: True):
                self.assertEqual(SEND_SYSTEM(S, 'person@example.com', 'x', 'y'), 'unavailable')
        self.assertEqual(SEND_SYSTEM(S, 'person@example.com', 'x', 'y'), 'unavailable')


if __name__ == '__main__':
    unittest.main()
