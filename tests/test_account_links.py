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

    def test_becoming_admin_or_saving_an_admin_passkey_ends_older_invites(self):
        issued, _ = self.person([{'role': 'organizer'}])
        aid = issued['credential']['id']
        invite, _ = self.call('POST', '/api/admin/accounts/invite', {'id': aid})
        token, _ = self.secret(invite['url'], 'invite')
        self.call('POST', '/api/admin/accounts', {'action': 'roles', 'id': aid, 'revision': self.revision(aid),
                                                  'reason': 'Promote', 'grants': [{'role': 'admin'}, {'role': 'organizer'}]})
        self.anonymous('/api/access/invite/accept', {'token': token}, status=403)
        # An invite emailed to the Admin themselves ends once they save a passkey.
        self.set_email(issued, 'admin@example.com')
        emailed = lambda: self.secret(next(l for l in self.sent[-1][2].splitlines() if '/welcome#invite=' in l), 'invite')[0]
        self.call('POST', '/api/admin/accounts/invite', {'id': aid, 'send': True})
        _, cookie = self.anonymous('/api/access/invite/accept', {'token': emailed()})
        self.call('POST', '/api/admin/accounts/invite', {'id': aid, 'send': True})
        token = emailed()
        self.add(cookie, pk.Authenticator())
        self.anonymous('/api/access/invite/accept', {'token': token}, status=403)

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


    # ---- staff passwords (phase 6) ----

    def test_staff_set_their_own_password_and_other_sessions_end(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 2}])
        other = self.login('desk', issued['password'])
        url = '/api/access/password'
        # A password session must prove the current password.
        self.call('POST', url, {'password': 'Synthetic new pass 1'}, cookie, dashboard='home', status=403)
        self.call('POST', url, {'password': 'Synthetic new pass 1', 'current': 'wrong-password'}, cookie, dashboard='home', status=403)
        data, _ = self.call('POST', url, {'password': 'short', 'current': issued['password']}, cookie, dashboard='home', status=400)
        self.assertIn('12', data['error'])
        self.call('POST', url, {'password': 'Synthetic new pass 1', 'current': issued['password']}, cookie, dashboard='home')
        self.assertTrue(self.call('GET', '/api/access/me', cookie=cookie, dashboard='home')[0]['authenticated'])
        self.assertFalse(self.call('GET', '/api/access/me', cookie=other, dashboard='home')[0]['authenticated'])
        self.request('POST', '/api/access/login', {'password': issued['password']}, status=403)
        self.login('desk', 'Synthetic new pass 1')
        row = S.AUTH_DB.execute('SELECT * FROM access_credentials WHERE id=?', (issued['credential']['id'],)).fetchone()
        self.assertEqual(bytes(row['password_box']), b'')
        self.call('POST', '/api/admin/credentials', {'action': 'reveal', 'id': row['id']}, status=409)

    def test_invite_sessions_set_a_password_without_the_old_one(self):
        issued, _ = self.person([{'role': 'registration'}])
        invite, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']})
        _, cookie = self.anonymous('/api/access/invite/accept', {'token': self.secret(invite['url'], 'invite')[0]})
        self.call('POST', '/api/access/password', {'password': 'Synthetic invite pass'}, cookie, dashboard='home')
        self.login('desk', 'Synthetic invite pass')

    def test_a_clashing_password_signs_the_person_out(self):
        issued, cookie = self.person([{'role': 'organizer'}])
        other, _ = self.person([{'role': 'scoring'}])
        taken = access.give_test_password(other['credential']['id'])
        data, _ = self.call('POST', '/api/access/password', {'password': taken, 'current': issued['password']}, cookie,
                            dashboard='home', status=400)
        self.assertIn('signed out', data['error'])
        self.assertFalse(self.call('GET', '/api/access/me', cookie=cookie, dashboard='home')[0]['authenticated'])
        # Their own password still works; the other account is untouched.
        self.login('desk', issued['password'])
        self.login('desk', taken)

    def test_participants_guests_and_owner_cannot_use_the_staff_password_form(self):
        self.request('POST', '/api/desk/roster', {'rows': [{'pair': 1, 'partner': 'Example', 'p1': 'Synthetic Player'}]}, self.admin)
        participant = self.issue('participant', pair=1, member=1)
        cookie = self.login('participant', participant['password'])
        self.call('POST', '/api/access/password', {'password': 'Synthetic new pass 1', 'current': participant['password']},
                  cookie, dashboard='home', status=403)
        self.call('POST', '/api/access/password', {'password': 'Synthetic new pass 1', 'current': S.CFG['password']},
                  self.admin, dashboard='home', status=403)

    def test_admin_cannot_choose_show_or_email_a_staff_password(self):
        creds = '/api/admin/credentials'
        self.call('POST', creds, {'action': 'create-staff', 'label': 'Synthetic staff', 'password': 'Admin chosen pass',
                                  'grants': [{'role': 'organizer'}]}, status=400)
        self.call('POST', creds, {'action': 'create', 'role': 'judge', 'station': 1, 'label': 'Synthetic judge',
                                  'password': 'Admin chosen pass'}, status=400)
        created, _ = self.call('POST', creds, {'action': 'create-staff', 'label': 'Synthetic staff', 'grants': [{'role': 'organizer'}]})
        self.assertIsNone(created['password'])
        self.assertNotIn('issuance_grant', created)
        cid = created['credential']['id']
        row = S.AUTH_DB.execute('SELECT password_box FROM access_credentials WHERE id=?', (cid,)).fetchone()
        self.assertIsNone(row['password_box'])
        self.call('POST', creds, {'action': 'reveal', 'id': cid}, status=409)
        self.call('POST', creds, {'action': 'reset', 'id': cid, 'password': 'Admin chosen pass'}, status=400)
        cleared, _ = self.call('POST', creds, {'action': 'reset', 'id': cid})
        self.assertEqual((cleared['password'], cleared['cleared']), (None, True))

    def test_promoting_a_participant_to_staff_forgets_the_admin_issued_password(self):
        self.request('POST', '/api/desk/roster', {'rows': [{'pair': 1, 'partner': 'Example', 'p1': 'Synthetic Player'}]}, self.admin)
        participant = self.issue('participant', pair=1, member=1)
        self.assertTrue(participant['password'])
        self.grants(participant['credential'], [{'role': 'organizer'}])
        self.request('POST', '/api/access/login', {'password': participant['password']}, status=403)
        row = S.AUTH_DB.execute('SELECT password_box FROM access_credentials WHERE id=?', (participant['credential']['id'],)).fetchone()
        self.assertIsNone(row['password_box'])
        self.call('POST', '/api/admin/credentials', {'action': 'reveal', 'id': participant['credential']['id']}, status=409)

    def test_choosing_a_password_ends_pending_invites(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 1}])
        invite, _ = self.call('POST', '/api/admin/accounts/invite', {'id': issued['credential']['id']})
        self.call('POST', '/api/access/password', {'password': 'Synthetic new pass 1', 'current': issued['password']}, cookie, dashboard='home')
        self.anonymous('/api/access/invite/peek', {'token': self.secret(invite['url'], 'invite')[0]}, status=404)

    def test_local_kits_keep_admin_issued_staff_passwords(self):
        with patch.dict(os.environ, {'KEVENOS_HOSTED': '0'}):
            with S.AUTH_DB:
                local = S.event_access.create_credential(S, 'judge', 'Synthetic local judge', station=1)
            self.assertTrue(local['password'])
            row = S.AUTH_DB.execute('SELECT * FROM access_credentials WHERE id=?', (local['credential']['id'],)).fetchone()
            self.assertFalse(S.event_access.hashed_only(S, row))
            self.assertEqual(S.event_access.reveal_password(S, row), local['password'])
        # The same record is hashed-only once the event is hosted, and startup forgets the copy.
        self.assertTrue(S.event_access.hashed_only(S, row))
        with S.AUTH_DB:
            S.event_access.migrate(S.AUTH_DB)
        self.assertIsNone(S.AUTH_DB.execute('SELECT password_box FROM access_credentials WHERE id=?', (row['id'],)).fetchone()['password_box'])

    def test_startup_forgets_reversible_staff_passwords_but_keeps_participant_and_demo_ones(self):
        db = S.AUTH_DB
        self.request('POST', '/api/desk/roster', {'rows': [{'pair': 1, 'partner': 'Example', 'p1': 'Synthetic Player'}]}, self.admin)
        participant = self.issue('participant', pair=1, member=1)
        staff = self.issue('registration')
        with db:
            # As an older release left them: every password sealed for Admin to show.
            for cid in (participant['credential']['id'], staff['credential']['id']):
                db.execute('UPDATE access_credentials SET password_box=? WHERE id=?', (b'x' * 40, cid))
            db.execute("INSERT INTO access_credentials(id,label,role,lookup,password_hash,created,password_box) VALUES('demo-organizer','Demo','organizer','demo-lookup','x',0,?)", (b'y' * 40,))
        with db:
            S.event_access.migrate(db)
        boxes = {r['id']: r['password_box'] for r in db.execute('SELECT id,password_box FROM access_credentials')}
        self.assertIsNone(boxes[staff['credential']['id']])
        self.assertEqual(bytes(boxes[participant['credential']['id']]), b'x' * 40)
        self.assertEqual(bytes(boxes['demo-organizer']), b'y' * 40)


if __name__ == '__main__':
    unittest.main()
