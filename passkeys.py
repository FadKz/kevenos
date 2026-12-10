"""Passkey (WebAuthn) registration, sign-in and management for hosted accounts.

Passkeys are bound to the hostname in KEVENOS_PUBLIC_URL (the relying party).
Ceremony challenges live in the shared auth database (auth_store), so the
second step of a ceremony may reach another instance. Credentials are stored
in account_identities with kind 'passkey', issuer = relying-party id and
subject = credential id; only the public key and counters are kept.

A session signed in with a passkey has assurance 'passkey'. When
KEVENOS_ADMIN_PASSKEY_REQUIRED=1, only such a session can open the Admin
dashboard (see event_roles.enrich).
"""
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlsplit

import webauthn
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, options_to_json
from webauthn.helpers.exceptions import InvalidAuthenticationResponse, InvalidRegistrationResponse
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria, AuthenticatorTransport,
                                      PublicKeyCredentialDescriptor, ResidentKeyRequirement,
                                      UserVerificationRequirement)

import account_links
import admin_setup
import auth_store
import database
import public_origin

BASE = '/api/access/passkeys'
REGISTER_OPTIONS = BASE + '/register/options'
REGISTER = BASE + '/register'
LOGIN_OPTIONS = BASE + '/login/options'
LOGIN = BASE + '/login'
MANAGE = BASE + '/manage'
SIGN_IN_PATHS = (LOGIN_OPTIONS, LOGIN)
CEREMONY_TTL = 300
TIMEOUT_MS = 120000
OPTIONS_LIMIT, OPTIONS_WINDOW = 30, 60
MAX_PER_ACCOUNT = 10
UNAVAILABLE = 'Passkeys need the event to run at its https:// address (KEVENOS_PUBLIC_URL).'
NOT_RECOGNISED = 'That passkey was not recognised. Try again, or sign in with your password.'
TRANSPORTS = {t.value for t in AuthenticatorTransport}


def relying_party():
    """(rp_id, origin) from the public address, or None when passkeys cannot work here."""
    try:
        address = public_origin.configured()
    except ValueError:
        return None
    if not address:
        return None
    parts = urlsplit(address)
    return parts.hostname, parts.scheme + '://' + parts.netloc


def _db(s):
    return s.event_access.auth_db(s)


def _passkeys(s, account_id, rp_id):
    return [dict(r) for r in _db(s).execute(
        "SELECT * FROM account_identities WHERE account_id=? AND kind='passkey' AND issuer=? ORDER BY created",
        (account_id, rp_id))]


def _any_passkey(s, account_id):
    """Passkeys for any address count: changing KEVENOS_PUBLIC_URL must not reopen enrolment."""
    return _db(s).execute("SELECT 1 FROM account_identities WHERE account_id=? AND kind='passkey'", (account_id,)).fetchone() is not None


def _label(value, default):
    value = ' '.join(str(value or '').split())
    if not value:
        return default
    if len(value) > 60 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError('Use a passkey name of up to 60 characters.')
    return value


def _signed_in(s, h):
    """The root session of a person account, or None after sending the refusal."""
    if h.headers.get('X-Profile-Token'):
        h.send(403, {'error': 'Return to your own sign-in to manage passkeys.'})
        return None
    parent = s.event_access.root_session(s, h.headers)
    if not parent:
        h.send(401, {'error': 'Sign in to continue.'})
        return None
    if parent.get('account_id') in (None, '', 'owner-recovery'):
        h.send(403, {'error': 'The owner recovery sign-in cannot hold passkeys. Sign in with your own account.'})
        return None
    if any(g['role'] == 'guest' for g in parent.get('grants', [])):
        h.send(403, {'error': 'Shared Guest access cannot hold passkeys.'})
        return None
    return parent


def _may_change(s, parent, rp_id):
    """Once an account has a passkey, only a passkey session may add, rename or remove one.

    A participant QR is a bearer link that staff can mint, so it never enrols a passkey.
    """
    if parent.get('assurance') == 'participant_qr':
        raise PermissionError('Sign in with your password to add a passkey.')
    if parent.get('assurance') == 'setup' and not admin_setup.link_live(_db(s), parent['account_id']):
        # A setup session only works while its 30-minute link is valid and unused.
        raise PermissionError('This setup link has expired or was already used. Ask the server operator for a new one.')
    # An email code or an Admin's invite can replace a lost passkey; a password cannot.
    # Not for Admin accounts: a mailbox alone must not reach Admin. Another Admin removes
    # their passkeys first (Remove all passkeys), then any sign-in can add a new one.
    if _any_passkey(s, parent['account_id']) and parent.get('assurance') != 'passkey':
        holds_admin = _db(s).execute("SELECT 1 FROM account_grants WHERE account_id=? AND role='admin'", (parent['account_id'],)).fetchone()
        if parent.get('assurance') == 'setup':
            pass  # A setup or recovery link from the server operator may add one to any account.
        elif parent.get('assurance') not in ('email', 'invite', 'oidc') or holds_admin:
            raise PermissionError('Sign in with one of your passkeys to change them.' + (
                ' If you lost them, ask another Admin to remove your passkeys.' if holds_admin else ''))


def handle_get(s, h, path):
    if path != BASE:
        return False
    if not s.hosted():
        h.send(404, {'error': 'not found'}); return True
    rp = relying_party()
    with s.LOCK:
        parent = _signed_in(s, h)
        if not parent:
            return True
        rows = _passkeys(s, parent['account_id'], rp[0]) if rp else []
    h.send(200, {'available': bool(rp), 'session_passkey': parent.get('assurance') == 'passkey',
                 'required_for_admin': auth_store.admin_passkey_required(),
                 'passkeys': [{'id': r['id'], 'label': r['label'], 'created': r['created'], 'last_used': r['last_used']} for r in rows]})
    return True


def handle_post(s, h, path, body):
    if path not in (REGISTER_OPTIONS, REGISTER, LOGIN_OPTIONS, LOGIN, MANAGE):
        return False
    if not s.hosted():
        h.send(404, {'error': 'not found'}); return True
    rp = relying_party()
    if not rp:
        h.send(503, {'error': UNAVAILABLE}); return True
    if not isinstance(body, dict):
        h.send(400, {'error': 'Use JSON for this request.'}); return True
    try:
        {REGISTER_OPTIONS: register_options, REGISTER: register, LOGIN_OPTIONS: login_options,
         LOGIN: login, MANAGE: manage}[path](s, h, body, rp)
    except PermissionError as error:
        h.send(403, {'code': 'passkey_session_required', 'error': str(error)})
    except ValueError as error:
        h.send(400, {'error': str(error)})
    return True


def register_options(s, h, body, rp):
    if body:
        raise ValueError('This request takes no fields.')
    rp_id, _ = rp
    db = _db(s)
    with s.LOCK, db:
        parent = _signed_in(s, h)
        if not parent:
            return
        _may_change(s, parent, rp_id)
        existing = _passkeys(s, parent['account_id'], rp_id)
        if len(existing) >= MAX_PER_ACCOUNT:
            raise ValueError('Remove a passkey before adding another (up to %d).' % MAX_PER_ACCOUNT)
        handle = secrets.token_bytes(32)
        options = webauthn.generate_registration_options(
            rp_id=rp_id, rp_name='KevenOS', user_id=handle,
            user_name=parent.get('account_label') or parent['label'], timeout=TIMEOUT_MS,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED),
            exclude_credentials=[PublicKeyCredentialDescriptor(id=base64url_to_bytes(r['subject'])) for r in existing])
        ceremony = auth_store.issue_challenge(s, db, 'passkey.register', {
            'challenge': bytes_to_base64url(options.challenge), 'session': parent['digest'],
            'user_handle': bytes_to_base64url(handle)},
            CEREMONY_TTL, subject=parent['account_id'])
    h.send(200, {'ceremony': ceremony, 'publicKey': json.loads(options_to_json(options))})


def register(s, h, body, rp):
    if set(body) - {'ceremony', 'credential', 'label'} or not isinstance(body.get('credential'), dict):
        raise ValueError('Send the ceremony and the new credential.')
    label = _label(body.get('label'), 'Passkey')
    rp_id, origin = rp
    db = _db(s)
    with s.LOCK, db:
        parent = _signed_in(s, h)
        if not parent:
            return
        _may_change(s, parent, rp_id)
        replaced = _any_passkey(s, parent['account_id'])
        ceremony = auth_store.consume_challenge(s, db, 'passkey.register', body.get('ceremony'), subject=parent['account_id'])
        if not ceremony or not hmac.compare_digest(ceremony['session'], parent['digest']):
            raise ValueError('This passkey setup expired. Start again.')
        if len(_passkeys(s, parent['account_id'], rp_id)) >= MAX_PER_ACCOUNT:
            raise ValueError('Remove a passkey before adding another (up to %d).' % MAX_PER_ACCOUNT)
        try:
            verified = webauthn.verify_registration_response(
                credential=body['credential'], expected_challenge=base64url_to_bytes(ceremony['challenge']),
                expected_rp_id=rp_id, expected_origin=origin, require_user_verification=True)
        except (InvalidRegistrationResponse, KeyError, TypeError, ValueError):
            raise ValueError('The passkey could not be verified. Try again.') from None
        transports = [t for t in (body['credential'].get('response') or {}).get('transports') or [] if t in TRANSPORTS]
        identity = auth_store.add_identity(db, parent['account_id'], 'passkey', rp_id,
                                           bytes_to_base64url(verified.credential_id), label, {
            'public_key': bytes_to_base64url(verified.credential_public_key),
            'sign_count': verified.sign_count, 'transports': transports, 'user_handle': ceremony['user_handle'],
            'backed_up': bool(verified.credential_backed_up), 'aaguid': str(verified.aaguid)})
        # Creating a passkey with user verification in this browser proves it from now on.
        # Participant QR sessions keep their narrow scope.
        if parent.get('assurance') in ('password', 'email', 'invite', 'oidc', 'setup'):
            db.execute("UPDATE role_sessions SET assurance='passkey' WHERE digest=?", (parent['digest'],))
        admin_setup.passkey_saved(s, db, parent['account_id'], parent.get('assurance'))
        s.audit('account', 'passkey-added', json.dumps({'account_id': parent['account_id'], 'identity': identity}))
    h._activity_action = 'passkey-added'
    account_links.notify_passkey_added(s, parent['account_id'], label, parent.get('assurance'), replaced)
    h.send(200, {'ok': True, 'id': identity, 'label': label})


def login_options(s, h, body, rp):
    if body:
        raise ValueError('This request takes no fields.')
    rp_id, _ = rp
    ip, _ = s.event_access.client_location(s, h)
    db = _db(s)
    with s.LOCK, db:
        if auth_store.rate_limited(s, db, 'passkey-options-ip:' + ip, OPTIONS_LIMIT, OPTIONS_WINDOW, record=True):
            h.send(429, {'error': 'Too many tries. Wait a minute.'}); return
        options = webauthn.generate_authentication_options(
            rp_id=rp_id, timeout=TIMEOUT_MS, user_verification=UserVerificationRequirement.REQUIRED)
        ceremony = auth_store.issue_challenge(s, db, 'passkey.login', {'challenge': bytes_to_base64url(options.challenge)}, CEREMONY_TTL)
    h.send(200, {'ceremony': ceremony, 'publicKey': json.loads(options_to_json(options))})


def login(s, h, body, rp):
    if set(body) - {'ceremony', 'credential'} or not isinstance(body.get('credential'), dict):
        raise ValueError('Send the ceremony and the passkey response.')
    rp_id, origin = rp
    ip, _ = s.event_access.client_location(s, h)
    if s.throttled(ip):
        h.send(429, {'error': 'Too many tries. Wait a minute.'}); return
    db = _db(s)
    access = s.event_access
    result = None
    with s.LOCK, db:
        ceremony = auth_store.consume_challenge(s, db, 'passkey.login', body.get('ceremony'))
        credential_id = body['credential'].get('rawId') or body['credential'].get('id')
        row = None
        if ceremony and isinstance(credential_id, str) and re.fullmatch(r'[A-Za-z0-9_-]{16,1400}', credential_id):
            row = auth_store.find_identity(db, 'passkey', rp_id, credential_id)
        verified = None
        if row:
            data = json.loads(row['data'])
            handle = (body['credential'].get('response') or {}).get('userHandle')
            try:
                # Discoverable credentials always return the handle this credential was created with.
                if not isinstance(handle, str) or not hmac.compare_digest(base64url_to_bytes(handle), base64url_to_bytes(data['user_handle'])):
                    raise InvalidAuthenticationResponse('user handle mismatch')
                verified = webauthn.verify_authentication_response(
                    credential=body['credential'], expected_challenge=base64url_to_bytes(ceremony['challenge']),
                    expected_rp_id=rp_id, expected_origin=origin, require_user_verification=True,
                    credential_public_key=base64url_to_bytes(data['public_key']),
                    credential_current_sign_count=int(data.get('sign_count') or 0))
            except (InvalidAuthenticationResponse, KeyError, TypeError, ValueError):
                verified = None
        credential = None
        if verified:
            credential = db.execute('SELECT * FROM access_credentials WHERE account_id=? AND active=1 ORDER BY created LIMIT 1',
                                    (row['account_id'],)).fetchone()
            if credential and not access.event_roles.grants(s, row['account_id']):
                credential = None
        if credential:
            data['sign_count'] = verified.new_sign_count
            data['backed_up'] = bool(verified.credential_backed_up)
            db.execute('UPDATE account_identities SET data=?,last_used=? WHERE id=?',
                       (json.dumps(data, separators=(',', ':')), time.time(), row['id']))
            old = s.cookie_of(h.headers, 'pp_access')
            if old:
                db.execute('DELETE FROM role_sessions WHERE digest=?', (s.credential_digest(old),))
                db.execute('UPDATE access_profiles SET revoked=1 WHERE parent_digest=?', (s.credential_digest(old),))
            token, ttl = access.mint_session(s, credential['role'], credential['id'], credential['label'],
                                             credential['station'], assurance='passkey')
            db.execute('UPDATE access_credentials SET last_used=? WHERE id=?', (time.time(), credential['id']))
            result = (token, ttl, credential)
    if not result:
        s.throttled(ip, True)
        h.send(403, {'error': NOT_RECOGNISED}); return
    token, ttl, credential = result
    h._activity_identity = {'role': credential['role'], 'credential_id': credential['id'], 'label': credential['label']}
    h._activity_action = 'passkey-signin'
    signed = access.root_session(s, {'Cookie': 'pp_access=' + token})
    info = access.session_info(signed) | {'ok': True, 'next': '/home'}
    h._response_access_context = info['context']
    h.send(200, info, extra={'Set-Cookie': access.access_cookie(s, token, ttl)})


def manage(s, h, body, rp):
    if set(body) - {'action', 'id', 'label'} or body.get('action') not in ('rename', 'remove'):
        raise ValueError('Choose rename or remove.')
    rp_id, _ = rp
    db = _db(s)
    # Serialized across instances, so two removals at once cannot both see a second
    # passkey and leave an Admin with none.
    with s.LOCK, database.named_lock(db, 'passkey-manage'), db:
        parent = _signed_in(s, h)
        if not parent:
            return
        _may_change(s, parent, rp_id)
        mine = {r['id']: r for r in _passkeys(s, parent['account_id'], rp_id)}
        target = mine.get(body.get('id'))
        if not target:
            raise ValueError('Passkey not found.')
        if body['action'] == 'rename':
            db.execute('UPDATE account_identities SET label=? WHERE id=?', (_label(body.get('label'), target['label']), target['id']))
        else:
            holds_admin = db.execute("SELECT 1 FROM account_grants WHERE account_id=? AND role='admin'", (parent['account_id'],)).fetchone()
            if holds_admin and len(mine) == 1:
                raise ValueError('Keep at least one passkey while you hold Admin access.')
            db.execute('DELETE FROM account_identities WHERE id=?', (target['id'],))
            # A session started with the removed passkey must not outlive it.
            s.event_access.event_roles.revoke_other_sessions(db, parent['account_id'], parent['digest'])
        s.audit('account', 'passkey-' + ('renamed' if body['action'] == 'rename' else 'removed'),
                json.dumps({'account_id': parent['account_id'], 'identity': target['id']}))
    h.send(200, {'ok': True})
