"""Shared sign-in state that must hold across every app instance.

Rate limits, one-time challenges (passkey ceremonies, sign-in links, setup
links, OIDC state) and external identities live in the auth database rather
than process memory, because a hosted deployment can run several instances
and the next request may reach a different one.

Secrets are never stored: challenge tokens and rate-limit keys are kept as
HMAC digests under the session secret.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import time

RATE_RETENTION = 3600            # seconds of attempts kept for any window
CHALLENGE_MAX_TTL = 7 * 24 * 3600
PURPOSE = re.compile(r'[a-z][a-z0-9_.-]{0,47}')
IDENTITY_KINDS = ('passkey', 'oidc')
EMAIL_ERROR = 'Enter one email address.'
ATOM = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
LABEL = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?')


def migrate(db):
    db.executescript('''
    CREATE TABLE IF NOT EXISTS auth_rate_events (
      id TEXT PRIMARY KEY, bucket TEXT NOT NULL, ts REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS auth_rate_bucket ON auth_rate_events(bucket, ts);
    CREATE TABLE IF NOT EXISTS auth_challenges (
      digest TEXT PRIMARY KEY, purpose TEXT NOT NULL, subject TEXT NOT NULL,
      payload TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL);
    CREATE INDEX IF NOT EXISTS auth_challenge_expiry ON auth_challenges(expires);
    CREATE TABLE IF NOT EXISTS account_identities (
      id TEXT PRIMARY KEY, account_id TEXT NOT NULL, kind TEXT NOT NULL,
      issuer TEXT NOT NULL, subject TEXT NOT NULL, label TEXT NOT NULL DEFAULT '',
      data TEXT NOT NULL DEFAULT '{}', created REAL NOT NULL, last_used REAL);
    CREATE UNIQUE INDEX IF NOT EXISTS account_identity_subject ON account_identities(kind, issuer, subject);
    CREATE INDEX IF NOT EXISTS account_identity_owner ON account_identities(account_id);
    ''')
    columns = {row['name'] for row in db.execute('PRAGMA table_info(person_accounts)')}
    if 'email' not in columns:
        db.execute("ALTER TABLE person_accounts ADD COLUMN email TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS person_account_email ON person_accounts(email) WHERE email<>'' AND active=1")


def _digest(s, kind, value):
    return hmac.new(s.CFG['secret'].encode(), ('kevenos-auth:' + kind + ':' + value).encode(), hashlib.sha256).hexdigest()


def normalize_email(value):
    """Return a lowercase address, '' for an empty value, or raise ValueError(EMAIL_ERROR)."""
    if value is None or value == '':
        return ''
    if not isinstance(value, str) or not value.isascii() or len(value.strip()) > 254:
        raise ValueError(EMAIL_ERROR)
    value = value.strip().lower()
    parts = value.split('@')
    if len(parts) != 2:
        raise ValueError(EMAIL_ERROR)
    local, domain = parts
    labels = domain.split('.')
    if (not 1 <= len(local) <= 64 or not re.fullmatch(ATOM + r'(?:\.' + ATOM + r')*', local)
            or len(labels) < 2 or any(not LABEL.fullmatch(label) for label in labels)):
        raise ValueError(EMAIL_ERROR)
    return value


def rate_limited(s, db, bucket, limit, window, record=False, now=None):
    """Count attempts for a bucket inside the window; optionally record one first.

    Returns True once the bucket has reached the limit. Call with LOCK held; the
    caller owns the transaction so a record commits with the request's work.
    """
    now = time.time() if now is None else now
    key = _digest(s, 'rate', bucket)
    if record:
        db.execute('DELETE FROM auth_rate_events WHERE ts<?', (now - RATE_RETENTION,))
        db.execute('INSERT INTO auth_rate_events(id,bucket,ts) VALUES(?,?,?)', (secrets.token_hex(16), key, now))
    count = db.execute('SELECT count(*) FROM auth_rate_events WHERE bucket=? AND ts>?', (key, now - window)).fetchone()[0]
    return count >= limit


def reserve_attempt(s, db, bucket, limit, window, now=None):
    """Count this attempt before it is checked, so simultaneous attempts cannot all slip under the limit.

    Returns the reservation id, or None when the bucket is already full. Keep the
    reservation for a failed attempt; release it for any other outcome. Call with
    LOCK held inside a transaction.
    """
    now = time.time() if now is None else now
    key = _digest(s, 'rate', bucket)
    attempt = secrets.token_hex(16)
    db.execute('DELETE FROM auth_rate_events WHERE ts<?', (now - RATE_RETENTION,))
    db.execute('INSERT INTO auth_rate_events(id,bucket,ts) VALUES(?,?,?)', (attempt, key, now))
    count = db.execute('SELECT count(*) FROM auth_rate_events WHERE bucket=? AND ts>?', (key, now - window)).fetchone()[0]
    if count > limit:
        db.execute('DELETE FROM auth_rate_events WHERE id=?', (attempt,))
        return None
    return attempt


def release_attempt(db, attempt):
    db.execute('DELETE FROM auth_rate_events WHERE id=?', (attempt,))


def issue_challenge(s, db, purpose, payload, ttl, subject=''):
    """Store a single-use challenge and return its bearer token (shown once, stored as a digest)."""
    if not PURPOSE.fullmatch(purpose or '') or not isinstance(subject, str) or len(subject) > 200:
        raise ValueError('Invalid challenge purpose.')
    if not 1 <= ttl <= CHALLENGE_MAX_TTL:
        raise ValueError('Invalid challenge lifetime.')
    now = time.time()
    token = secrets.token_urlsafe(32)
    db.execute('DELETE FROM auth_challenges WHERE expires<=?', (now,))
    db.execute('INSERT INTO auth_challenges(digest,purpose,subject,payload,created,expires) VALUES(?,?,?,?,?,?)',
               (_digest(s, 'challenge', token), purpose, subject, json.dumps(payload, separators=(',', ':')), now, now + ttl))
    return token


def peek_challenge(s, db, purpose, token, subject=None):
    """Read a live challenge without using it up, for pages that confirm before acting."""
    row = _live(s, db, purpose, token, subject)
    return json.loads(row['payload']) if row else None


def consume_challenge(s, db, purpose, token, subject=None):
    """Use a challenge exactly once. Returns its payload, or None if unknown, expired, used or mismatched.

    The DELETE decides the winner: when two instances race on one token, only
    the one whose DELETE removed the row gets the payload.
    """
    row = _live(s, db, purpose, token, subject)
    if not row:
        return None
    removed = db.execute('DELETE FROM auth_challenges WHERE digest=? AND expires>?', (row['digest'], time.time()))
    if removed.rowcount != 1:
        return None
    return json.loads(row['payload'])


def record_challenge_failure(s, db, purpose, token, limit):
    """Count a wrong answer (such as an email code). The challenge is removed at the limit.

    Returns the attempts left, 0 once removed. The UPDATE is conditional on the stored
    count, so concurrent wrong answers on several instances cannot exceed the limit.
    """
    row = _live(s, db, purpose, token, None)
    if not row:
        return 0
    payload = json.loads(row['payload'])
    used = int(payload.get('attempts', 0)) + 1
    if used >= limit:
        db.execute('DELETE FROM auth_challenges WHERE digest=?', (row['digest'],))
        return 0
    changed = db.execute('UPDATE auth_challenges SET payload=? WHERE digest=? AND payload=?',
                         (json.dumps(payload | {'attempts': used}, separators=(',', ':')), row['digest'], row['payload']))
    if changed.rowcount != 1:
        db.execute('DELETE FROM auth_challenges WHERE digest=?', (row['digest'],))
        return 0
    return limit - used


def revoke_challenges(db, purpose, subject):
    """Remove every live challenge of one purpose for one subject (for example older invites)."""
    db.execute('DELETE FROM auth_challenges WHERE purpose=? AND subject=?', (purpose, subject))


def challenge_expiry(db, purpose, subject):
    row = db.execute('SELECT max(expires) FROM auth_challenges WHERE purpose=? AND subject=? AND expires>?',
                     (purpose, subject, time.time())).fetchone()
    return row[0] if row else None


def _live(s, db, purpose, token, subject):
    if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token) or not PURPOSE.fullmatch(purpose or ''):
        return None
    row = db.execute('SELECT * FROM auth_challenges WHERE digest=? AND purpose=? AND expires>?',
                     (_digest(s, 'challenge', token), purpose, time.time())).fetchone()
    if not row or (subject is not None and (not isinstance(subject, str)
                                                or not hmac.compare_digest(row['subject'].encode(), subject.encode()))):
        return None
    return row


def add_identity(db, account_id, kind, issuer, subject, label='', data=None):
    """Link an external identity (passkey credential or OIDC subject) to an account."""
    if kind not in IDENTITY_KINDS:
        raise ValueError('Unknown identity kind.')
    for value, limit in ((issuer, 500), (subject, 1024), (label, 80)):
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError('Invalid identity.')
    if not issuer or not subject:
        raise ValueError('Invalid identity.')
    if not db.execute('SELECT 1 FROM person_accounts WHERE id=? AND active=1', (account_id,)).fetchone():
        raise ValueError('Account not found.')
    if db.execute('SELECT 1 FROM account_identities WHERE kind=? AND issuer=? AND subject=?', (kind, issuer, subject)).fetchone():
        raise ValueError('This sign-in method already belongs to an account.')
    identity_id = secrets.token_hex(12)
    db.execute('INSERT INTO account_identities(id,account_id,kind,issuer,subject,label,data,created) VALUES(?,?,?,?,?,?,?,?)',
               (identity_id, account_id, kind, issuer, subject, label, json.dumps(data or {}, separators=(',', ':')), time.time()))
    return identity_id


def find_identity(db, kind, issuer, subject):
    """The active account's identity row for (kind, issuer, subject), or None."""
    return db.execute('''SELECT i.* FROM account_identities i JOIN person_accounts a ON a.id=i.account_id AND a.active=1
                         WHERE i.kind=? AND i.issuer=? AND i.subject=?''', (kind, issuer, subject)).fetchone()


def identities(db, account_id):
    return [dict(row) for row in db.execute(
        'SELECT id,kind,issuer,label,created,last_used FROM account_identities WHERE account_id=? ORDER BY created', (account_id,))]


def remove_identities(db, account_id):
    db.execute('DELETE FROM account_identities WHERE account_id=?', (account_id,))


def admin_passkey_required():
    """The Admin dashboard needs a passkey session.

    KEVENOS_ADMIN_PASSKEY_REQUIRED=1 or 0 decides. Unset, it is on for installs that
    name their first Admin with KEVENOS_ADMIN_EMAIL, and off for older installs.
    """
    value = os.environ.get('KEVENOS_ADMIN_PASSKEY_REQUIRED', '')
    if value in ('0', '1'):
        return value == '1'
    return bool(os.environ.get('KEVENOS_ADMIN_EMAIL', '').strip())


# Requests that establish an identity. They skip the workspace-context and
# signed-in identity guards, like password sign-in.
SIGN_IN_PATHS = ('/api/access/passkeys/login/options', '/api/access/passkeys/login',
                 '/api/access/invite/peek', '/api/access/invite/accept',
                 '/api/access/email/start', '/api/access/email/verify',
                 '/api/access/setup/peek', '/api/access/setup/start',
                 '/api/access/oidc/start', '/api/access/oidc/callback')
