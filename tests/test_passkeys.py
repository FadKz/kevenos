"""Passkey registration, sign-in, management and the Admin passkey requirement.

A small software authenticator produces real WebAuthn responses ('none'
attestation, ES256), so these tests exercise py_webauthn verification itself.
"""
import base64
import hashlib
import json
import os
import secrets
import struct
import unittest
from unittest.mock import patch

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

import test_access_profiles as base
import test_event_access as access
import test_multi_role as multi

S = access.S
ORIGIN = 'https://event.example.com'
RP_ID = 'event.example.com'


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))


class Authenticator:
    """One discoverable credential on a synthetic device."""

    def __init__(self, rp_id=RP_ID):
        self.rp_id = rp_id
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)
        self.count = 0
        self.user_handle = None

    def cose_key(self):
        numbers = self.key.public_key().public_numbers()
        return cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, 'big'), -3: numbers.y.to_bytes(32, 'big')})

    def client_data(self, kind, challenge, origin):
        return json.dumps({'type': kind, 'challenge': challenge, 'origin': origin, 'crossOrigin': False}).encode()

    def create(self, options, origin=ORIGIN):
        self.user_handle = options['user']['id']
        flags = 0x01 | 0x04 | 0x40  # user present, user verified, attested credential data
        auth_data = (hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + struct.pack('>I', self.count) +
                     bytes(16) + struct.pack('>H', len(self.credential_id)) + self.credential_id + self.cose_key())
        attestation = cbor2.dumps({'fmt': 'none', 'attStmt': {}, 'authData': auth_data})
        return {'id': b64(self.credential_id), 'rawId': b64(self.credential_id), 'type': 'public-key',
                'response': {'clientDataJSON': b64(self.client_data('webauthn.create', options['challenge'], origin)),
                             'attestationObject': b64(attestation), 'transports': ['internal', 'made-up']},
                'clientExtensionResults': {}}

    def get(self, options, origin=ORIGIN, verified=True, handle=True):
        self.count += 1
        flags = 0x01 | (0x04 if verified else 0)
        auth_data = hashlib.sha256(self.rp_id.encode()).digest() + bytes([flags]) + struct.pack('>I', self.count)
        client_data = self.client_data('webauthn.get', options['challenge'], origin)
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        response = {'clientDataJSON': b64(client_data), 'authenticatorData': b64(auth_data), 'signature': b64(signature)}
        if handle:
            response['userHandle'] = self.user_handle
        return {'id': b64(self.credential_id), 'rawId': b64(self.credential_id), 'type': 'public-key',
                'response': response, 'clientExtensionResults': {}}


class Passkeys(base.unittest.TestCase):
    setUp = base.AccessProfiles.setUp
    request = base.AccessProfiles.request
    login = base.AccessProfiles.login
    issue = base.AccessProfiles.issue
    grants = multi.MultiRole.grants

    def person(self, roles=({'role': 'admin'},)):
        issued = self.issue('desk')
        self.grants(issued['credential'], list(roles))
        return issued, self.login('desk', issued['password'])

    def add(self, cookie, device, label='Laptop', status=200):
        start, _ = self.call('POST', '/api/access/passkeys/register/options', {}, cookie)
        self.assertEqual(start['publicKey']['rp']['id'], RP_ID)
        self.assertEqual(start['publicKey']['authenticatorSelection']['userVerification'], 'required')
        self.assertEqual(start['publicKey']['authenticatorSelection']['residentKey'], 'required')
        return self.call('POST', '/api/access/passkeys/register',
                         {'ceremony': start['ceremony'], 'credential': device.create(start['publicKey']), 'label': label},
                         cookie, status=status)[0]

    def passkey_login(self, device, status=200, **kwargs):
        start, _ = self.call('POST', '/api/access/passkeys/login/options', {}, cookie='-')
        body = {'ceremony': start['ceremony'], 'credential': device.get(start['publicKey'], **kwargs)}
        code, result, headers = access.request('POST', '/api/access/passkeys/login', body,
                                               headers={'X-Event-Context': S.WORKSPACE.context}, auto_context=False)
        self.assertEqual(code, status, result)
        if status != 200:
            return result, None
        return result, next(v for v in headers['set-cookie'] if v.startswith('pp_access=')).split(';')[0]

    def call(self, method, path, body=None, cookie=None, dashboard=None, status=200):
        if cookie == '-':
            code, data, _ = access.request(method, path, body, headers={'X-Event-Context': S.WORKSPACE.context}, auto_context=False)
            self.assertEqual(code, status, data)
            return data, None
        return multi.MultiRole.call(self, method, path, body, cookie, dashboard, status)

    def test_register_then_sign_in_with_a_real_assertion(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 2}])
        device = Authenticator()
        added = self.add(cookie, device)
        listed, _ = self.call('GET', '/api/access/passkeys', cookie=cookie)
        self.assertEqual([p['label'] for p in listed['passkeys']], ['Laptop'])
        self.assertTrue(listed['session_passkey'])
        row = S.AUTH_DB.execute('SELECT * FROM account_identities WHERE id=?', (added['id'],)).fetchone()
        self.assertEqual((row['kind'], row['issuer'], row['subject']), ('passkey', RP_ID, b64(device.credential_id)))
        self.assertEqual(json.loads(row['data'])['transports'], ['internal'])
        self.assertNotIn(issued['credential']['id'], json.dumps(device.user_handle))

        me, signed = self.passkey_login(device)
        self.assertEqual((me['assurance'], me['next']), ('passkey', '/home'))
        self.assertEqual(self.call('GET', '/api/access/me', cookie=signed, dashboard='judge')[0]['station'], 2)
        self.assertEqual(json.loads(S.AUTH_DB.execute('SELECT data FROM account_identities WHERE id=?', (added['id'],)).fetchone()['data'])['sign_count'], 1)
        # A cloned authenticator replaying an older counter is refused.
        device.count = 0
        self.passkey_login(device, status=403)

    def test_ceremonies_are_single_use_and_bound_to_origin_and_verification(self):
        _, cookie = self.person([{'role': 'judge', 'station': 1}])
        device = Authenticator()
        self.add(cookie, device)
        start, _ = self.call('POST', '/api/access/passkeys/login/options', {}, cookie='-')
        body = {'ceremony': start['ceremony'], 'credential': device.get(start['publicKey'])}
        first = access.request('POST', '/api/access/passkeys/login', body, headers={'X-Event-Context': S.WORKSPACE.context}, auto_context=False)
        again = access.request('POST', '/api/access/passkeys/login', body, headers={'X-Event-Context': S.WORKSPACE.context}, auto_context=False)
        self.assertEqual((first[0], again[0]), (200, 403))
        self.passkey_login(device, status=403, origin='https://evil.example.com')
        self.passkey_login(device, status=403, verified=False)
        self.passkey_login(Authenticator(), status=403)
        other = Authenticator(rp_id='evil.example.com'); other.credential_id = device.credential_id; other.user_handle = device.user_handle
        self.passkey_login(other, status=403)

    def test_password_sessions_cannot_change_existing_passkeys(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 1}])
        device = Authenticator()
        added = self.add(cookie, device)
        password_session = self.login('desk', issued['password'])
        data, _ = self.call('POST', '/api/access/passkeys/register/options', {}, password_session, status=403)
        self.assertEqual(data['code'], 'passkey_session_required')
        self.call('POST', '/api/access/passkeys/manage', {'action': 'remove', 'id': added['id']}, password_session, status=403)
        _, signed = self.passkey_login(device)
        self.call('POST', '/api/access/passkeys/manage', {'action': 'rename', 'id': added['id'], 'label': 'Phone'}, signed)
        self.call('POST', '/api/access/passkeys/manage', {'action': 'rename', 'id': added['id'], 'label': 'x' * 61}, signed, status=400)
        self.assertEqual(self.call('GET', '/api/access/passkeys', cookie=signed)[0]['passkeys'][0]['label'], 'Phone')
        self.call('POST', '/api/access/passkeys/manage', {'action': 'remove', 'id': added['id']}, signed)
        self.assertEqual(self.call('GET', '/api/access/passkeys', cookie=signed)[0]['passkeys'], [])

    def revision(self, account_id):
        return S.AUTH_DB.execute('SELECT revision FROM person_accounts WHERE id=?', (account_id,)).fetchone()['revision']

    def test_sign_in_requires_the_stored_user_handle(self):
        _, cookie = self.person([{'role': 'judge', 'station': 1}])
        device = Authenticator()
        self.add(cookie, device)
        self.passkey_login(device, status=403, handle=False)
        real = device.user_handle
        device.user_handle = b64(secrets.token_bytes(32))
        self.passkey_login(device, status=403)
        device.user_handle = real
        self.passkey_login(device)

    def test_linking_accounts_drops_the_source_passkeys(self):
        retained, _ = self.person([{'role': 'admin'}])
        source, cookie = self.person([{'role': 'registration'}])
        device = Authenticator()
        self.add(cookie, device)
        aid, sid = retained['credential']['id'], source['credential']['id']
        self.call('POST', '/api/admin/accounts', {'action': 'link', 'id': aid, 'revision': self.revision(aid),
            'source_id': sid, 'source_revision': self.revision(sid), 'reason': 'Same verified person',
            'confirm': 'LINK AND RETIRE SOURCE PASSWORD'})
        self.assertIsNone(S.AUTH_DB.execute("SELECT 1 FROM account_identities WHERE kind='passkey'").fetchone())
        self.passkey_login(device, status=403)

    def test_admin_can_reset_a_persons_passkeys(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 1}])
        device = Authenticator()
        self.add(cookie, device)
        aid = issued['credential']['id']
        self.call('POST', '/api/admin/accounts', {'action': 'reset-passkeys', 'id': aid, 'revision': self.revision(aid),
                                                  'reason': 'Lost phone'})
        self.passkey_login(device, status=403)
        self.add(self.login('desk', issued['password']), Authenticator())

    def test_participant_qr_sessions_cannot_enrol(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 1}])
        S.AUTH_DB.execute("UPDATE role_sessions SET assurance='participant_qr',dataset=? WHERE digest=?", (S.event_access.active_dataset(S), S.credential_digest(cookie.split('=', 1)[1]),))
        S.AUTH_DB.commit()
        self.call('POST', '/api/access/passkeys/register/options', {}, cookie, status=403)

    def test_owner_recovery_guest_and_profiles_cannot_hold_passkeys(self):
        self.call('POST', '/api/access/passkeys/register/options', {}, self.admin, status=403)
        guest = self.login('guest', S.CFG['guest_password'])
        self.call('POST', '/api/access/passkeys/register/options', {}, guest, status=403)
        self.call('POST', '/api/access/passkeys/register/options', {}, cookie='-', status=401)

    def test_admin_requires_a_passkey_session_when_enabled(self):
        env = patch.dict(os.environ, {'KEVENOS_ADMIN_PASSKEY_REQUIRED': '1'})
        env.start(); self.addCleanup(env.stop)
        issued, cookie = self.person([{'role': 'admin'}, {'role': 'registration'}])
        me, _ = self.call('GET', '/api/access/me', cookie=cookie, dashboard='home')
        self.assertTrue(me['passkey_required'])
        self.assertEqual(me['next'], '/home')
        self.assertEqual([d['role'] for d in me['dashboards']], ['registration'])
        self.call('GET', '/api/access/me', cookie=cookie, dashboard='admin', status=403)
        self.call('GET', '/api/admin/credentials', cookie=cookie, dashboard='admin', status=403)
        self.call('GET', '/api/registration', cookie=cookie, dashboard='registration')
        # The first passkey is added from the password session, which it then upgrades.
        device = Authenticator()
        added = self.add(cookie, device)
        self.call('GET', '/api/admin/credentials', cookie=cookie, dashboard='admin')
        # A later password sign-in is limited again; a passkey sign-in opens Admin.
        again = self.login('desk', issued['password'])
        self.call('GET', '/api/admin/credentials', cookie=again, dashboard='admin', status=403)
        me, signed = self.passkey_login(device)
        self.assertFalse(me['passkey_required'])
        self.call('GET', '/api/admin/credentials', cookie=signed, dashboard='admin')
        data, _ = self.call('POST', '/api/access/passkeys/manage', {'action': 'remove', 'id': added['id']}, signed, status=400)
        self.assertIn('Admin', data['error'])
        # Without KEVENOS_ADMIN_EMAIL (an older install) the owner password is not retired, but
        # once an Admin has a passkey the requirement covers it too: it no longer opens Admin.
        me, _ = self.call('GET', '/api/access/me', cookie=self.admin, dashboard='home')
        self.assertTrue(me['passkey_required'])
        self.call('GET', '/api/admin/credentials', cookie=self.admin, dashboard='admin', status=403)
        self.call('POST', '/api/access/passkeys/manage', {'action': 'rename', 'id': added['id'], 'label': 'x'}, self.admin, status=403)

    def test_owner_password_opens_admin_until_an_admin_has_a_passkey(self):
        env = patch.dict(os.environ, {'KEVENOS_ADMIN_PASSKEY_REQUIRED': '1'})
        env.start(); self.addCleanup(env.stop)
        self.call('GET', '/api/admin/credentials', cookie=self.admin, dashboard='admin')
        _, cookie = self.person([{'role': 'judge', 'station': 1}])
        self.add(cookie, Authenticator())
        # A passkey on a non-Admin account changes nothing for the owner password.
        self.call('GET', '/api/admin/credentials', cookie=self.admin, dashboard='admin')

    def test_removing_a_passkey_ends_the_accounts_other_sessions(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 2}])
        first, second = Authenticator(), Authenticator()
        added = self.add(cookie, first)
        self.add(cookie, second, label='Phone')
        _, stolen = self.passkey_login(first)
        self.call('GET', '/api/access/me', cookie=stolen, dashboard='judge')
        _, mine = self.passkey_login(second)
        self.call('POST', '/api/access/passkeys/manage', {'action': 'remove', 'id': added['id']}, mine)
        self.call('GET', '/api/access/passkeys', cookie=stolen, status=401)
        self.call('GET', '/api/access/passkeys', cookie=mine)
        # A rename ends nothing.
        listed, _ = self.call('GET', '/api/access/passkeys', cookie=mine)
        _, other = self.passkey_login(second)
        self.call('POST', '/api/access/passkeys/manage', {'action': 'rename', 'id': listed['passkeys'][0]['id'], 'label': 'Phone 2'}, mine)
        self.call('GET', '/api/access/passkeys', cookie=other)

    def test_admin_keeps_password_access_while_the_requirement_is_off(self):
        issued, cookie = self.person([{'role': 'admin'}])
        me, _ = self.call('GET', '/api/access/me', cookie=cookie, dashboard='home')
        self.assertFalse(me['passkey_required'])
        self.call('GET', '/api/admin/credentials', cookie=cookie, dashboard='admin')

    def test_passkeys_need_hosted_mode_and_an_https_address(self):
        with patch.dict(os.environ, {'KEVENOS_PUBLIC_URL': ''}):
            os.environ.pop('KEVENOS_PUBLIC_URL')
            self.call('POST', '/api/access/passkeys/login/options', {}, cookie='-', status=503)
        with patch.dict(os.environ, {'KEVENOS_HOSTED': '0'}):
            code, _, _ = access.request('POST', '/api/access/passkeys/login/options', {}, headers={'Host': 'localhost'}, auto_context=False)
            self.assertEqual(code, 404)


if __name__ == '__main__':
    unittest.main()
