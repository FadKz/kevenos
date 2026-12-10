"""First Admin from environment variables, and Admin recovery through a redeploy.

Hosted mode only. Two environment variables name the person; no secret is ever
put in the environment for this:

- KEVENOS_ADMIN_EMAIL (and optional KEVENOS_ADMIN_NAME): while no Admin has a
  passkey, every start makes sure that person has an Admin account and, unless a
  setup link is still valid, issues a new one.
- KEVENOS_ADMIN_RECOVERY: set it to a new random value and redeploy or restart.
  When the value differs from the last one used, the start issues a fresh setup
  link for KEVENOS_ADMIN_EMAIL (recreating the account or its Admin role if
  needed). The same value never works twice, so leaving it set is harmless. It
  only adds: no data, account, passkey or secret is removed.

A setup link (/welcome#setup=...) is printed to the server log and, with mail
configured, emailed together with a 6-digit code that the page asks for, so a
leaked log line alone is not enough. It lasts 30 minutes and is used up when a
passkey is saved. A setup session can only add a passkey; Admin opens after that.

Setup is complete once an Admin account has a passkey. From then on the
KEVENOS_PASSWORD owner sign-in no longer works in hosted mode, and existing owner
sessions end.
"""
import hmac
import json
import secrets
import sys
import time

import auth_store
import database
import event_mail
import public_origin

PEEK = '/api/access/setup/peek'
START = '/api/access/setup/start'
SIGN_IN_PATHS = (PEEK, START)
SETUP_TTL = 30 * 60
CODE_ATTEMPTS = 5
COMPLETE_KEY = 'auth_setup_complete'
RECOVERY_KEY = 'auth_recovery_digest'
STATE_KEYS = (COMPLETE_KEY, RECOVERY_KEY)
INVALID = 'This setup link is not valid any more. Restart the server for a new one, or use KEVENOS_ADMIN_RECOVERY.'


def admin_email(environment=None):
    import os
    values = os.environ if environment is None else environment
    raw = values.get('KEVENOS_ADMIN_EMAIL', '')
    return auth_store.normalize_email(raw) if raw else ''


def admin_name(environment=None):
    import os
    values = os.environ if environment is None else environment
    name = ' '.join(str(values.get('KEVENOS_ADMIN_NAME', '') or '').split())
    return name[:80] or 'Admin'


def _db(s):
    return s.event_access.auth_db(s)


def _kv(db, key):
    row = db.execute('SELECT v FROM kv WHERE k=?', (key,)).fetchone()
    return json.loads(row['v']) if row else None


def _set_kv(db, key, value):
    db.execute('INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v', (key, json.dumps(value)))


def _admin_has_passkey(db):
    return db.execute("""SELECT 1 FROM account_identities i JOIN person_accounts a ON a.id=i.account_id
                         JOIN account_grants g ON g.account_id=a.id
                         WHERE i.kind='passkey' AND a.active=1 AND g.role='admin' LIMIT 1""").fetchone() is not None


def setup_complete(s, db=None):
    """True once an Admin has had a passkey. Then the owner password is retired (hosted)."""
    db = db or _db(s)
    return bool(_kv(db, COMPLETE_KEY)) or _admin_has_passkey(db)


def mark_complete(db):
    if not _kv(db, COMPLETE_KEY):
        _set_kv(db, COMPLETE_KEY, time.time())


def owner_password_retired(s, db=None):
    return s.hosted() and setup_complete(s, db)


def _code_mac(s, nonce, code):
    return hmac.new(s.CFG['secret'].encode(), ('admin-setup-code:' + nonce + ':' + code).encode(), 'sha256').hexdigest()


def _recovery_digest(s, value):
    return hmac.new(s.CFG['secret'].encode(), ('admin-recovery:' + value).encode(), 'sha256').hexdigest()


def _ensure_admin(s, db, email, name):
    """The active account for this address with the Admin role and an active credential."""
    access = s.event_access
    account = db.execute('SELECT * FROM person_accounts WHERE email=? AND active=1', (email,)).fetchone()
    if not account:
        created = access.create_credential(s, 'admin', name)
        aid = created['credential'].get('account_id') or db.execute(
            'SELECT account_id FROM access_credentials WHERE id=?', (created['credential']['id'],)).fetchone()['account_id']
        db.execute('UPDATE person_accounts SET email=? WHERE id=?', (email, aid))
        return aid, 'created'
    aid = account['id']
    changed = ''
    if not db.execute("SELECT 1 FROM account_grants WHERE account_id=? AND role='admin'", (aid,)).fetchone():
        db.execute("INSERT INTO account_grants(account_id,role,dataset,station,pair,member,subject) VALUES(?,'admin','global',0,0,0,'')", (aid,))
        changed = 'admin-restored'
    if not db.execute('SELECT 1 FROM access_credentials WHERE account_id=? AND active=1', (aid,)).fetchone():
        credential = db.execute('SELECT * FROM access_credentials WHERE account_id=? ORDER BY created DESC LIMIT 1', (aid,)).fetchone()
        password = secrets.token_urlsafe(24)
        if credential:
            db.execute('UPDATE access_credentials SET active=1,lookup=?,password_hash=?,password_box=NULL,revision=revision+1 WHERE id=?',
                       (access.lookup(s, password), access.password_hash(password), credential['id']))
        changed = changed or 'credential-restored'
    if changed:
        db.execute('UPDATE person_accounts SET revision=revision+1 WHERE id=?', (aid,))
    return aid, changed


def _log(message):
    print('KevenOS admin setup: ' + message, file=sys.stderr, flush=True)


def startup(s, environment=None):
    """Run once per start, after the databases are open. Returns what it did, for tests."""
    import os
    values = os.environ if environment is None else environment
    if not s.hosted():
        return None
    db = _db(s)
    email, recovery = admin_email(values), str(values.get('KEVENOS_ADMIN_RECOVERY', '') or '').strip()
    issued = None
    with s.LOCK, database.named_lock(db, 'admin-setup'), db:
        if not _kv(db, COMPLETE_KEY) and _admin_has_passkey(db):
            mark_complete(db)
        complete = setup_complete(s, db)
        digest = _recovery_digest(s, recovery) if recovery else ''
        reason = 'recovery' if digest and not hmac.compare_digest(digest, _kv(db, RECOVERY_KEY) or '') else ''
        if not reason and not complete and email:
            reason = 'bootstrap'
        if not reason:
            if complete and email:
                _log('setup is complete; KEVENOS_ADMIN_EMAIL is ignored and can be removed.')
            return None
        if not email:
            _log('KEVENOS_ADMIN_RECOVERY is set but KEVENOS_ADMIN_EMAIL is not. Set the address of the Admin to recover.')
            return None
        if len(recovery) > 0 and len(recovery) < 16 and reason == 'recovery':
            _log('KEVENOS_ADMIN_RECOVERY must be at least 16 characters. Nothing was changed.')
            return None
        if not public_origin.configured():
            return None
        aid, changed = _ensure_admin(s, db, email, admin_name(values))
        if reason == 'bootstrap':
            expiry = auth_store.challenge_expiry(db, 'admin.setup', aid)
            if expiry:
                _log('a setup link for %s is still valid until %s UTC (printed at the start that issued it).' % (
                    email, time.strftime('%Y-%m-%d %H:%M', time.gmtime(expiry))))
                return {'reason': reason, 'account_id': aid, 'reused': True}
        auth_store.revoke_challenges(db, 'admin.setup', aid)
        mail = event_mail.configured()
        code = '%06d' % secrets.randbelow(1000000) if mail else ''
        nonce = secrets.token_hex(16)
        payload = {'attempts': 0, 'nonce': nonce, 'code': _code_mac(s, nonce, code) if code else '', 'reason': reason}
        token = auth_store.issue_challenge(s, db, 'admin.setup', payload, SETUP_TTL, subject=aid)
        if reason == 'recovery':
            _set_kv(db, RECOVERY_KEY, digest)
        others = [r['email'] for r in db.execute(
            """SELECT DISTINCT a.email FROM person_accounts a JOIN account_grants g ON g.account_id=a.id
               WHERE g.role='admin' AND a.active=1 AND a.email<>'' AND a.id<>?""", (aid,))]
        label = db.execute('SELECT label FROM person_accounts WHERE id=?', (aid,)).fetchone()['label']
        issued = {'reason': reason, 'account_id': aid, 'token': token, 'code': code, 'changed': changed}
    s.audit('system', 'admin-' + reason, json.dumps({'account_id': aid, 'changed': changed}))
    url = public_origin.configured() + '/welcome#setup=' + token
    _log(('Admin recovery' if reason == 'recovery' else 'first Admin setup') + ' for ' + email +
         '. Open within 30 minutes: ' + url + (' (the email to that address has the code)' if code else ''))
    if code:
        status = event_mail.send_system(s, email, 'Set up your KevenOS Admin passkey', '\n'.join([
            'KevenOS Admin setup', '', 'Open this link within 30 minutes:', url, '', 'Then enter this code: ' + code, '',
            'You will be asked to save a passkey. If you did not expect this, tell the people who run your KevenOS server.']))
        if status != 'sent':
            _log('the setup email could not be sent (%s). Use this code with the link: %s' % (status, code))
        if reason == 'recovery':
            for other in others:
                event_mail.send_system(s, other, 'KevenOS Admin recovery was used', '\n'.join([
                    'KevenOS account notice', '', 'Admin recovery was started for ' + label + ' through the server settings.',
                    'If this was not expected, check who can change your deployment.']))
    return issued


# ---- setup page ------------------------------------------------------------

def handle_post(s, h, path, body):
    if path not in SIGN_IN_PATHS:
        return False
    if not s.hosted():
        h.send(404, {'error': 'not found'}); return True
    if not isinstance(body, dict) or not isinstance(body.get('token'), str) or set(body) - {'token', 'code'}:
        h.send(400, {'error': 'Send the setup token.'}); return True
    db = _db(s)
    ip, _ = s.event_access.client_location(s, h)
    if s.throttled(ip):
        h.send(429, {'error': 'Too many tries. Wait a minute.'}); return True
    result = None
    with s.LOCK, db:
        payload = auth_store.peek_challenge(s, db, 'admin.setup', body['token'])
        row = db.execute('SELECT subject FROM auth_challenges WHERE digest=?',
                         (auth_store._digest(s, 'challenge', body['token']),)).fetchone() if payload else None
        account = db.execute('SELECT * FROM person_accounts WHERE id=? AND active=1', (row['subject'],)).fetchone() if row else None
        credential = db.execute('SELECT * FROM access_credentials WHERE account_id=? AND active=1 ORDER BY created LIMIT 1',
                                (account['id'],)).fetchone() if account else None
        if credential and path == PEEK:
            result = 'peek'
        elif credential:
            code = str(body.get('code') or '').strip().replace(' ', '')
            if payload['code'] and not hmac.compare_digest(payload['code'], _code_mac(s, payload['nonce'], code)):
                auth_store.record_challenge_failure(s, db, 'admin.setup', body['token'], CODE_ATTEMPTS)
            else:
                token, ttl = s.account_links._sign_in(s, h, db, credential, 'setup')
                result = token, ttl, credential
    if result == 'peek':
        h.send(200, {'label': account['label'], 'code_required': bool(payload['code'])}); return True
    if not result:
        s.throttled(ip, True)
        h.send(403, {'error': INVALID if not credential else 'That code did not work. Check the setup email.'}); return True
    s.account_links._signed_in_response(s, h, *result, 'admin-setup-signin')
    return True


def passkey_saved(s, db, account_id, assurance):
    """Called inside passkeys.register's transaction."""
    if db.execute("SELECT 1 FROM account_grants WHERE account_id=? AND role='admin'", (account_id,)).fetchone():
        mark_complete(db)
    if assurance == 'setup':
        auth_store.revoke_challenges(db, 'admin.setup', account_id)
