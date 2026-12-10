"""Invite links for staff and judges, and email sign-in (link or 6-digit code).

Both are one-time secrets stored as digests in auth_challenges, so any instance
can redeem them. Opening a link does nothing: /welcome reads the secret from the
URL fragment (never sent to the server or written to logs) and the person presses
a button to use it, because mail scanners open links on their own.

- Invites are created by Admin for a person account with staff or judge roles.
  With mail configured and an email on the account, the link can be emailed;
  otherwise Admin gets the one-time URL to pass on. A new invite replaces the
  previous one. Accepting it signs the person in (assurance 'invite') and can set
  their own password as a fallback.
- Email sign-in sends a link and a code to an account's address. The answer is the
  same whether or not the address belongs to someone. Five wrong codes end the
  flow. Sessions have assurance 'email'.

Neither assurance opens Admin when KEVENOS_ADMIN_PASSKEY_REQUIRED=1. Both may add
a passkey even when the account already has one (that is how a lost device is
replaced), and the account's email address is told when that happens.
"""
import hmac
import json
import secrets
import threading
import time

import auth_store
import event_mail
import public_origin

INVITE = '/api/admin/accounts/invite'
METHODS = '/api/access/methods'
INVITE_PEEK = '/api/access/invite/peek'
INVITE_ACCEPT = '/api/access/invite/accept'
EMAIL_START = '/api/access/email/start'
EMAIL_VERIFY = '/api/access/email/verify'
PASSWORD = '/api/access/password'
PASSWORD_LIMIT, PASSWORD_WINDOW = 5, 3600
INVITE_TTL = 72 * 3600
EMAIL_TTL = 10 * 60
CODE_ATTEMPTS = 5
EMAIL_LIMIT, EMAIL_WINDOW = 3, 15 * 60
IP_LIMIT, IP_WINDOW = 20, 15 * 60
PEEK_LIMIT, PEEK_WINDOW = 30, 60
STAFF_ROLES = ('admin', 'organizer', 'scoring', 'registration', 'judge')
INVITE_INVALID = 'This invite link is not valid any more. Ask the event Admin for a new one.'
EMAIL_INVALID = 'That code did not work. Check the latest email, or request a new code.'
EMAIL_OFF = 'Email sign-in is not available for this event.'
SENT = 'If that address belongs to an account, a sign-in email is on its way. It works for 10 minutes.'


def mail_available():
    return event_mail.configured()


def welcome_url(kind, secret):
    return public_origin.configured() + '/welcome#' + kind + '=' + secret


def _db(s):
    return s.event_access.auth_db(s)


def _account(s, db, aid):
    account = db.execute('SELECT * FROM person_accounts WHERE id=? AND active=1', (aid,)).fetchone()
    credential = db.execute('SELECT * FROM access_credentials WHERE account_id=? AND active=1 ORDER BY created LIMIT 1',
                            (aid,)).fetchone() if account else None
    return account, credential


def _roles(s, aid):
    return [g['role'] for g in s.event_access.event_roles.grants(s, aid)]


def _code_mac(s, nonce, code):
    return hmac.new(s.CFG['secret'].encode(), ('email-code:' + nonce + ':' + code).encode(), 'sha256').hexdigest()


def _sign_in(s, h, db, credential, assurance):
    """Replace this browser's session with a new one. Caller holds LOCK and a DB transaction."""
    access = s.event_access
    old = s.cookie_of(h.headers, 'pp_access')
    if old:
        db.execute('DELETE FROM role_sessions WHERE digest=?', (s.credential_digest(old),))
        db.execute('UPDATE access_profiles SET revoked=1 WHERE parent_digest=?', (s.credential_digest(old),))
    token, ttl = access.mint_session(s, credential['role'], credential['id'], credential['label'], credential['station'], assurance=assurance)
    db.execute('UPDATE access_credentials SET last_used=? WHERE id=?', (time.time(), credential['id']))
    return token, ttl


def _signed_in_response(s, h, token, ttl, credential, action):
    access = s.event_access
    h._activity_identity = {'role': credential['role'], 'credential_id': credential['id'], 'label': credential['label']}
    h._activity_action = action
    signed = access.root_session(s, {'Cookie': 'pp_access=' + token})
    info = access.session_info(signed) | {'ok': True, 'next': '/home'}
    h._response_access_context = info['context']
    h.send(200, info, extra={'Set-Cookie': access.access_cookie(s, token, ttl)})


def handle_get(s, h, path):
    if path != METHODS:
        return False
    if not s.hosted():
        h.send(404, {'error': 'not found'}); return True
    h.send(200, {'email': mail_available() and bool(public_origin.configured()),
                 'passkeys': bool(public_origin.configured()),
                 'sso': s.oidc.offered() if public_origin.configured() else []})
    return True


def handle_post(s, h, path, body):
    routes = {INVITE: create_invite, INVITE_PEEK: peek_invite, INVITE_ACCEPT: accept_invite,
              EMAIL_START: email_start, EMAIL_VERIFY: email_verify, PASSWORD: set_password}
    if path not in routes:
        return False
    if not s.hosted():
        h.send(404, {'error': 'not found'}); return True
    if not isinstance(body, dict):
        h.send(400, {'error': 'Use JSON for this request.'}); return True
    try:
        if not public_origin.configured():
            raise LookupError
        routes[path](s, h, body)
    except LookupError:
        h.send(503, {'error': 'Set the event address (KEVENOS_PUBLIC_URL) first.'})
    except ValueError as error:
        h.send(400, {'error': str(error)})
    return True


# ---- staff password (self-service) ---------------------------------------

PASSWORD_RULE = 'Choose a password of 12 to 128 characters, without spaces at the start or end.'


def set_password(s, h, body):
    """A staff member chooses their own fallback password. It is stored as a hash only.

    Any sign-in of their own may set it, except a participant QR or a setup link. A
    password sign-in must give the current password. The other sessions of the account
    end; this one stays. A password that belongs to the owner or to another account is
    refused and ends this session too, so it cannot be used to probe other passwords.
    """
    if set(body) - {'password', 'current'} or not isinstance(body.get('password'), str):
        raise ValueError('Send the new password.')
    password, current = body['password'], body.get('current')
    if not 12 <= len(password) <= 128 or password.strip() != password:
        raise ValueError(PASSWORD_RULE)
    if current is not None and (not isinstance(current, str) or not 1 <= len(current) <= 128):
        raise ValueError('Enter your current password.')
    if h.headers.get('X-Profile-Token'):
        h.send(403, {'error': 'Return to your own sign-in to change your password.'}); return
    access = s.event_access
    ip, _ = access.client_location(s, h)
    if s.throttled(ip):
        h.send(429, {'error': 'Too many tries. Wait a minute.'}); return
    db = _db(s)
    outcome = None
    with s.LOCK, db:
        parent = access.root_session(s, h.headers)
        if not parent:
            h.send(401, {'error': 'Sign in to continue.'}); return
        aid = parent.get('account_id')
        if aid in (None, '', 'owner-recovery') or parent.get('assurance') in ('participant_qr', 'setup'):
            h.send(403, {'error': 'Sign in with your own account to set a password.'}); return
        if access.event_roles.account_type(s, aid) != 'staff':
            h.send(403, {'error': 'Only staff and judges set their own password here.'}); return
        credential = db.execute('SELECT * FROM access_credentials WHERE id=? AND account_id=? AND active=1',
                                (parent.get('credential_id'), aid)).fetchone()
        if not credential:
            h.send(403, {'error': 'Sign in with your own account to set a password.'}); return
        if str(credential['id']).startswith('demo-'):
            h.send(403, {'error': 'Demo sign-ins keep their published password.'}); return
        if _over(s, db, 'password-set:' + aid, PASSWORD_LIMIT, PASSWORD_WINDOW):
            h.send(429, {'error': 'Too many password changes. Try again later.'}); return
        if parent.get('assurance') == 'password' and not (
                current is not None and s.match_secret(access.lookup(s, current), credential['lookup'])
                and s.match_secret(access.password_hash(current, credential['password_hash'].split(':', 1)[0]), credential['password_hash'])):
            outcome = 'wrong'
        elif s.match_secret(password, s.CFG['password']) or db.execute(
                'SELECT 1 FROM access_credentials WHERE lookup=? AND id<>?', (access.lookup(s, password), credential['id'])).fetchone():
            db.execute('UPDATE access_profiles SET revoked=1 WHERE parent_digest=?', (parent['digest'],))
            db.execute('DELETE FROM role_sessions WHERE digest=?', (parent['digest'],))
            s.audit('account', 'password-refused', json.dumps({'account_id': aid}))
            outcome = 'clash'
        else:
            db.execute('UPDATE access_credentials SET lookup=?,password_hash=?,password_box=?,revision=revision+1 WHERE id=?',
                       (access.lookup(s, password), access.password_hash(password), access.SELF_CHOSEN_BOX, credential['id']))
            others = 'SELECT digest FROM role_sessions WHERE digest<>? AND credential_id IN (SELECT id FROM access_credentials WHERE account_id=?)'
            db.execute('UPDATE access_profiles SET revoked=1 WHERE parent_digest IN (' + others + ')', (parent['digest'], aid))
            db.execute('DELETE FROM role_sessions WHERE digest IN (' + others + ')', (parent['digest'], aid))
            # An unused invite or email code (which someone else may hold) must not replace it.
            auth_store.revoke_challenges(db, 'invite', aid)
            auth_store.revoke_challenges(db, 'email.signin', aid)
            s.audit('account', 'password-set', json.dumps({'account_id': aid, 'assurance': parent.get('assurance', '')}))
            outcome = 'ok'
    if outcome != 'ok':
        s.throttled(ip, True)
    if outcome == 'wrong':
        h.send(403, {'error': 'Your current password did not match.'}); return
    if outcome == 'clash':
        h.send(400, {'error': 'That password cannot be used. You have been signed out: sign in again and choose another.'},
               extra={'Set-Cookie': access.access_cookie(s, '', 0)}); return
    h._activity_action = 'password-set'
    h.send(200, {'ok': True})


# ---- invites -------------------------------------------------------------

def create_invite(s, h, body):
    if set(body) - {'id', 'send'}:
        raise ValueError('Send the account id, and send=true to email the invite.')
    ident = s.event_access.session(s, h.headers)
    if not ident or ident['role'] != 'admin' or ident.get('impersonation'):
        h.send(403 if ident else 401, {'error': 'Admin access is required.'}); return
    db = _db(s)
    aid = body.get('id')
    with s.LOCK, db:
        account, credential = _account(s, db, aid) if isinstance(aid, str) else (None, None)
        if not account:
            raise ValueError('Account not found.')
        roles = _roles(s, aid)
        if 'guest' in roles or not set(roles) & set(STAFF_ROLES):
            raise ValueError('Invites are for staff and judges. Participants sign in with their QR code and password.')
        if not credential:
            raise ValueError('This account has no active sign-in record. Create a Staff password for it first.')
        email = account['email'] or ''
        if 'admin' in roles and body.get('send') is not True and db.execute(
                "SELECT 1 FROM account_identities WHERE account_id=? AND kind='passkey'", (aid,)).fetchone():
            # Otherwise the inviting Admin would hold a sign-in link for another Admin's account.
            raise ValueError('This Admin already has a passkey. Email the invite to their address instead of sharing a link.')
        if body.get('send') is True and not email:
            raise ValueError('Add an email address to this person first, or share the link yourself.')
        auth_store.revoke_challenges(db, 'invite', aid)
        token = auth_store.issue_challenge(s, db, 'invite', {'by': ident.get('account_id') or ''}, INVITE_TTL, subject=aid)
        s.audit('admin', 'account-invite', json.dumps({'account_id': aid, 'emailed': bool(body.get('send'))}))
    url = welcome_url('invite', token)
    expires = time.time() + INVITE_TTL
    if body.get('send') is True:
        status = event_mail.send_system(s, email, 'Your KevenOS invite', '\n'.join([
            'KevenOS event access', '', 'You are invited to sign in to the event as ' + account['label'] + '.', '',
            'Open this link and press Continue:', url, '',
            'The link works once and expires in 3 days. If you were not expecting it, ignore this email.']))
        if status == 'sent':
            h.send(200, {'ok': True, 'emailed': email, 'expires': expires}); return
        # The invite exists; let Admin share it instead.
        h.send(200, {'ok': True, 'emailed': '', 'mail_status': status, 'url': url, 'expires': expires}); return
    h.send(200, {'ok': True, 'url': url, 'expires': expires})


def _invite(s, db, token):
    """The account behind a live invite, or None."""
    row = db.execute("SELECT subject FROM auth_challenges WHERE digest=? AND purpose='invite' AND expires>?",
                     (auth_store._digest(s, 'challenge', token), time.time())).fetchone() if isinstance(token, str) and len(token) == 43 else None
    return row['subject'] if row else None


def _ip_limited(s, h, db, bucket, limit, window):
    ip, _ = s.event_access.client_location(s, h)
    return _over(s, db, bucket + ':' + ip, limit, window)


def _over(s, db, bucket, limit, window):
    """Record this request; True when it is beyond `limit` requests in the window."""
    return auth_store.rate_limited(s, db, bucket, limit + 1, window, record=True)


def peek_invite(s, h, body):
    if set(body) != {'token'}:
        raise ValueError('Send the invite token.')
    db = _db(s)
    with s.LOCK, db:
        if _ip_limited(s, h, db, 'invite-peek', PEEK_LIMIT, PEEK_WINDOW):
            h.send(429, {'error': 'Too many tries. Wait a minute.'}); return
        aid = _invite(s, db, body['token'])
        account, credential = _account(s, db, aid) if aid else (None, None)
        roles = _roles(s, aid) if account else []
    if not credential or not roles:
        h.send(404, {'error': INVITE_INVALID}); return
    labels = s.event_access.event_roles.ROLES
    h.send(200, {'label': account['label'], 'roles': [labels[r][0] for r in roles]})


def accept_invite(s, h, body):
    if set(body) - {'token', 'password'} or not isinstance(body.get('token'), str):
        raise ValueError('Send the invite token.')
    password = body.get('password')
    if password is not None and (not isinstance(password, str) or not 12 <= len(password) <= 128 or password.strip() != password):
        raise ValueError('Choose a password of 12 to 128 characters, without spaces at the start or end.')
    ip, _ = s.event_access.client_location(s, h)
    if s.throttled(ip):
        h.send(429, {'error': 'Too many tries. Wait a minute.'}); return
    access = s.event_access
    db = _db(s)
    result = clash = None
    with s.LOCK, db:
        aid = _invite(s, db, body['token'])
        account, credential = _account(s, db, aid) if aid else (None, None)
        if credential and _roles(s, aid) and auth_store.consume_challenge(s, db, 'invite', body['token'], subject=aid):
            # The invite is used up even when the password is refused, so it cannot be used
            # to test whether a password belongs to the owner or to another account.
            clash = password is not None and bool(s.match_secret(password, s.CFG['password']) or db.execute(
                'SELECT 1 FROM access_credentials WHERE lookup=? AND id<>?', (access.lookup(s, password), credential['id'])).fetchone())
            if clash:
                s.audit('account', 'invite-password-refused', json.dumps({'account_id': aid}))
            else:
                if password is not None:
                    # A password the person chose is never stored reversibly (event_access.SELF_CHOSEN_BOX).
                    db.execute('UPDATE access_credentials SET lookup=?,password_hash=?,password_box=?,revision=revision+1 WHERE id=?',
                               (access.lookup(s, password), access.password_hash(password), access.SELF_CHOSEN_BOX, credential['id']))
                    access.event_roles.revoke_sessions(db, aid)
                    db.execute('UPDATE person_accounts SET revision=revision+1 WHERE id=?', (aid,))
                    credential = db.execute('SELECT * FROM access_credentials WHERE id=?', (credential['id'],)).fetchone()
                token, ttl = _sign_in(s, h, db, credential, 'invite')
                s.audit('account', 'invite-accepted', json.dumps({'account_id': aid, 'password_set': password is not None}))
                result = token, ttl, credential
    if not result:
        s.throttled(ip, True)
        h.send(400 if clash else 403, {'error': 'That password cannot be used. This invite is now used up: ask the event Admin for a new one.'
                                       if clash else INVITE_INVALID}); return
    _signed_in_response(s, h, *result, 'invite-signin')


# ---- email sign-in -------------------------------------------------------

def email_start(s, h, body):
    if set(body) != {'email'}:
        raise ValueError(auth_store.EMAIL_ERROR)
    if not mail_available():
        h.send(503, {'error': EMAIL_OFF}); return
    email = auth_store.normalize_email(body['email'])
    if not email:
        raise ValueError(auth_store.EMAIL_ERROR)
    db = _db(s)
    flow = secrets.token_urlsafe(32)
    message = None
    with s.LOCK, db:
        ip, _ = s.event_access.client_location(s, h)
        busy = _over(s, db, 'email-signin-ip:' + ip, IP_LIMIT, IP_WINDOW)
        busy = _over(s, db, 'email-signin-address:' + email, EMAIL_LIMIT, EMAIL_WINDOW) or busy
        if busy:
            h.send(429, {'error': 'Too many sign-in emails. Wait a few minutes.'}); return
        account = db.execute('SELECT * FROM person_accounts WHERE email=? AND active=1', (email,)).fetchone()
        _, credential = _account(s, db, account['id']) if account else (None, None)
        roles = _roles(s, account['id']) if credential else []
        if credential and roles and 'guest' not in roles and not s.oidc.staff_blocked(s, credential):
            code, nonce = '%06d' % secrets.randbelow(1000000), secrets.token_hex(16)
            flow = auth_store.issue_challenge(s, db, 'email.signin', {'attempts': 0, 'nonce': nonce, 'code': _code_mac(s, nonce, code)},
                                              EMAIL_TTL, subject=account['id'])
            message = '\n'.join([
                'KevenOS sign-in', '', 'Your sign-in code is: ' + code, '',
                'Or open this link and press Continue:', welcome_url('email', flow + '.' + code), '',
                'The code works once, for 10 minutes. If you did not ask to sign in, ignore this email.'])
    if message:
        # Sent after answering, so the response time does not reveal whether the address has an account.
        threading.Thread(target=event_mail.send_system, args=(s, email, 'Your KevenOS sign-in code', message), daemon=True).start()
    h.send(200, {'ok': True, 'flow': flow, 'message': SENT})


def email_verify(s, h, body):
    if set(body) != {'flow', 'code'} or not isinstance(body['flow'], str) or not isinstance(body['code'], str):
        raise ValueError('Enter the 6-digit code from the email.')
    code = body['code'].strip().replace(' ', '')
    if not code.isdigit() or len(code) != 6:
        raise ValueError('Enter the 6-digit code from the email.')
    ip, _ = s.event_access.client_location(s, h)
    if s.throttled(ip):
        h.send(429, {'error': 'Too many tries. Wait a minute.'}); return
    db = _db(s)
    result = None
    with s.LOCK, db:
        payload = auth_store.peek_challenge(s, db, 'email.signin', body['flow'])
        if payload and hmac.compare_digest(payload.get('code', ''), _code_mac(s, payload.get('nonce', ''), code)):
            row = db.execute("SELECT subject FROM auth_challenges WHERE digest=?", (auth_store._digest(s, 'challenge', body['flow']),)).fetchone()
            aid = row['subject'] if row else None
            account, credential = _account(s, db, aid) if aid else (None, None)
            if credential and _roles(s, aid) and not s.oidc.staff_blocked(s, credential) and auth_store.consume_challenge(s, db, 'email.signin', body['flow'], subject=aid):
                token, ttl = _sign_in(s, h, db, credential, 'email')
                s.audit('account', 'email-signin', json.dumps({'account_id': aid}))
                result = token, ttl, credential
        elif payload:
            auth_store.record_challenge_failure(s, db, 'email.signin', body['flow'], CODE_ATTEMPTS)
    if not result:
        s.throttled(ip, True)
        h.send(403, {'error': EMAIL_INVALID}); return
    _signed_in_response(s, h, *result, 'email-signin')


# ---- notices -------------------------------------------------------------

def notify_passkey_added(s, account_id, label, assurance, replaced):
    """Tell the account's address when a passkey was added to an account that already had one,
    through an email code or an invite. Sent in the background."""
    if assurance not in ('email', 'invite', 'oidc') or not replaced or not mail_available():
        return
    db = _db(s)
    with s.LOCK:
        row = db.execute('SELECT email FROM person_accounts WHERE id=? AND active=1', (account_id,)).fetchone()
    if not row or not row['email']:
        return
    threading.Thread(target=event_mail.send_system, daemon=True, args=(s, row['email'], 'A passkey was added to your KevenOS account', '\n'.join([
        'KevenOS account notice', '', 'A passkey named "' + label + '" was added to your account after signing in with ' +
        {'email': 'an email code.', 'invite': 'an invite link.'}.get(assurance, 'single sign-on.'), '',
        'If this was not you, tell the event Admin now so they can remove it.']))).start()
