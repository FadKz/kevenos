"""Single sign-on with OpenID Connect: Google, Microsoft Entra ID (one tenant) and Authentik.

Each provider is optional and offered only when fully configured (hosted mode only):

- Google: KEVENOS_OIDC_GOOGLE_CLIENT_ID and the secret file KEVENOS_OIDC_GOOGLE_CLIENT_SECRET.
  KEVENOS_OIDC_GOOGLE_DOMAINS (comma list) limits sign-in to those Workspace domains (`hd`).
- Entra: KEVENOS_OIDC_ENTRA_TENANT (the directory ID), KEVENOS_OIDC_ENTRA_CLIENT_ID and the
  secret file KEVENOS_OIDC_ENTRA_CLIENT_SECRET. Only that tenant is accepted. Entra's email
  claim is not verified, so it links by email only for KEVENOS_OIDC_ENTRA_DOMAINS.
- Authentik: KEVENOS_OIDC_AUTHENTIK_ISSUER (the application's https issuer URL),
  KEVENOS_OIDC_AUTHENTIK_CLIENT_ID and the secret file KEVENOS_OIDC_AUTHENTIK_CLIENT_SECRET.
  It links by email only with KEVENOS_OIDC_AUTHENTIK_TRUST_EMAIL=1 and a verified email.
  KEVENOS_OIDC_AUTHENTIK_LABEL names the button.

Secret files are read from KEVENOS_SECRETS_DIR (default /run/secrets).

The flow is the authorization code flow with PKCE, state and nonce. State, nonce and the
PKCE verifier live in auth_challenges (any instance can finish the sign-in) and the state is
tied to the browser that started it by a short-lived cookie. ID tokens are checked against
the provider's published keys, issuer, audience, expiry and nonce.

Identities are stored as (issuer, subject) in account_identities with kind 'oidc'; for Entra
the subject is tid:oid. A first sign-in links to an existing account only through an email
the provider vouches for (rules above) that an Admin saved on the account. There is no
self-registration. People can also link a provider from Home while signed in.

Sessions from single sign-on have assurance 'oidc'. Like a password, they never open the
Admin dashboard when an Admin passkey is required.
"""
import base64
import hashlib
import hmac
import http.client
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

import auth_store
import database
import event_mail
import public_origin

START = '/api/access/oidc/start'
CALLBACK = '/api/access/oidc/callback'
LINK = '/api/access/oidc/link'
UNLINK = '/api/access/oidc/unlink'
MINE = '/api/access/oidc'
COOKIE = 'pp_oidc'
FLOW_TTL = 600
CACHE_TTL = 3600
LEEWAY = 120
ALGORITHMS = ('RS256', 'RS384', 'RS512', 'PS256', 'ES256', 'ES384')
START_LIMIT, START_WINDOW = 30, 15 * 60
MAX_RESPONSE = 1 << 20
SSO_REQUIRED = 'Staff sign in with single sign-on or a passkey at this event.'

_cache = {}
_cache_lock = threading.Lock()


class OidcError(Exception):
    """A provider or token problem. The message is for logs, never shown to the person."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Provider endpoints are used exactly as published: a redirect is an error, so a
    response can never send KevenOS on to another (possibly internal or plain-http) address."""
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _env(name):
    return str(os.environ.get(name, '') or '').strip()


def _domains(name):
    return tuple(sorted({d.strip().lower().lstrip('@') for d in _env(name).split(',') if d.strip()}))


def _secret(name):
    path = Path(os.environ.get('KEVENOS_SECRETS_DIR', '/run/secrets')) / name
    try:
        value = path.read_text(encoding='utf-8').strip()
    except OSError:
        return ''
    return value if value and len(value) <= 4096 and '\n' not in value else ''


def providers():
    """The configured providers, by id. Incomplete configuration means the provider is off."""
    found = {}
    google = _env('KEVENOS_OIDC_GOOGLE_CLIENT_ID')
    if google and _secret('KEVENOS_OIDC_GOOGLE_CLIENT_SECRET'):
        found['google'] = {'id': 'google', 'label': 'Google', 'issuer': 'https://accounts.google.com',
                           'client_id': google, 'secret': 'KEVENOS_OIDC_GOOGLE_CLIENT_SECRET',
                           'domains': _domains('KEVENOS_OIDC_GOOGLE_DOMAINS')}
    tenant, entra = _env('KEVENOS_OIDC_ENTRA_TENANT').lower(), _env('KEVENOS_OIDC_ENTRA_CLIENT_ID')
    if tenant and entra and _secret('KEVENOS_OIDC_ENTRA_CLIENT_SECRET') and _tenant_id(tenant):
        found['entra'] = {'id': 'entra', 'label': 'Microsoft', 'issuer': 'https://login.microsoftonline.com/' + tenant + '/v2.0',
                          'client_id': entra, 'secret': 'KEVENOS_OIDC_ENTRA_CLIENT_SECRET', 'tenant': tenant,
                          'domains': _domains('KEVENOS_OIDC_ENTRA_DOMAINS')}
    issuer, authentik = _env('KEVENOS_OIDC_AUTHENTIK_ISSUER'), _env('KEVENOS_OIDC_AUTHENTIK_CLIENT_ID')
    if issuer.startswith('https://') and authentik and _secret('KEVENOS_OIDC_AUTHENTIK_CLIENT_SECRET'):
        found['authentik'] = {'id': 'authentik', 'label': _env('KEVENOS_OIDC_AUTHENTIK_LABEL')[:40] or 'Authentik',
                              'issuer': issuer, 'client_id': authentik, 'secret': 'KEVENOS_OIDC_AUTHENTIK_CLIENT_SECRET',
                              'trust_email': _env('KEVENOS_OIDC_AUTHENTIK_TRUST_EMAIL') == '1'}
    return found


def _tenant_id(value):
    """Entra must name one directory (a GUID): never common, organizations or consumers."""
    parts = value.split('-')
    return [len(p) for p in parts] == [8, 4, 4, 4, 12] and all(c in '0123456789abcdef' for c in value.replace('-', ''))


def offered():
    """Providers to show on the sign-in page: [{id, label}]."""
    return [{'id': p['id'], 'label': p['label']} for p in providers().values()]


def sso_required():
    """KEVENOS_SSO_REQUIRED=1 turns off password and email-code sign-in for staff. It only
    applies while at least one provider is configured, so it cannot lock everyone out."""
    return _env('KEVENOS_SSO_REQUIRED') == '1' and bool(providers())


def staff_blocked(s, credential):
    """True when SSO-required mode stops this credential's password or email-code sign-in."""
    access = s.event_access
    return bool(s.hosted() and sso_required() and credential is not None
                and not str(credential['id']).startswith('demo-')
                and access.event_roles.account_type(s, credential['account_id']) == 'staff')


# ---- provider metadata ----------------------------------------------------

def _fetch(url, data=None):
    """GET (or POST a form) to an https provider endpoint and return its JSON."""
    if not isinstance(url, str) or not url.startswith('https://'):
        raise OidcError('Provider endpoints must use https.')
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    request = urllib.request.Request(url, data=body, headers={'Accept': 'application/json', 'User-Agent': 'KevenOS'})
    if body is not None:
        request.add_header('Content-Type', 'application/x-www-form-urlencoded')
    try:
        with _opener.open(request, timeout=8) as response:
            raw = response.read(MAX_RESPONSE + 1)
    except urllib.error.HTTPError as error:
        raise OidcError('Provider answered HTTP %s.' % error.code) from None
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as error:
        raise OidcError('Provider could not be reached: %s' % type(error).__name__) from None
    if len(raw) > MAX_RESPONSE:
        raise OidcError('Provider response is too large.')
    try:
        value = json.loads(raw)
    except ValueError:
        raise OidcError('Provider response is not JSON.') from None
    if not isinstance(value, dict):
        raise OidcError('Provider response is not an object.')
    return value


def _cached(key, loader, refresh=False):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not refresh and now - hit[0] < CACHE_TTL:
            return hit[1]
        # A forced refresh (unknown signing key) happens at most once a minute.
        if hit and refresh and now - hit[0] < 60:
            return hit[1]
    value = loader()
    with _cache_lock:
        _cache[key] = (now, value)
    return value


def discovery(provider):
    def load():
        doc = _fetch(provider['issuer'].rstrip('/') + '/.well-known/openid-configuration')
        if doc.get('issuer') != provider['issuer']:
            raise OidcError('Discovery issuer does not match the configured issuer.')
        for field in ('authorization_endpoint', 'token_endpoint', 'jwks_uri'):
            if not isinstance(doc.get(field), str) or not doc[field].startswith('https://'):
                raise OidcError('Discovery is missing an https %s.' % field)
        return doc
    return _cached(('discovery', provider['issuer']), load)


def _keys(doc, refresh=False):
    def load():
        try:
            return KeySet.import_key_set(_fetch(doc['jwks_uri']))
        except (JoseError, ValueError, TypeError, KeyError) as error:
            raise OidcError('Provider keys could not be read: %s' % type(error).__name__) from None
    return _cached(('jwks', doc['jwks_uri']), load, refresh)


def _b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


def redirect_uri():
    return public_origin.configured().rstrip('/') + CALLBACK


# ---- tokens ---------------------------------------------------------------

def exchange(provider, doc, code, verifier):
    secret = _secret(provider['secret'])
    if not secret:
        raise OidcError('Client secret is missing.')
    reply = _fetch(doc['token_endpoint'], {
        'grant_type': 'authorization_code', 'code': code, 'redirect_uri': redirect_uri(),
        'client_id': provider['client_id'], 'client_secret': secret, 'code_verifier': verifier})
    token = reply.get('id_token')
    if not isinstance(token, str) or len(token) > 16384:
        raise OidcError('Token response has no ID token.')
    return token


def verify(provider, doc, id_token, nonce):
    """Checked ID token claims, or OidcError."""
    def decode(keys):
        return jwt.decode(id_token, keys, algorithms=list(ALGORITHMS))
    try:
        try:
            token = decode(_keys(doc))
        except (JoseError, ValueError) as error:
            if 'key' not in type(error).__name__.lower() and 'kid' not in str(error).lower():
                raise
            token = decode(_keys(doc, refresh=True))
        claims = token.claims
        jwt.JWTClaimsRegistry(leeway=LEEWAY, iss={'essential': True, 'value': doc['issuer']},
                              sub={'essential': True}, exp={'essential': True}, iat={'essential': True},
                              nonce={'essential': True, 'value': nonce}).validate(claims)
    except (JoseError, ValueError, TypeError) as error:
        raise OidcError('ID token rejected: %s' % type(error).__name__) from None
    if not isinstance(claims.get('nonce'), str) or not hmac.compare_digest(claims['nonce'], nonce):
        raise OidcError('ID token nonce does not match.')
    audience = claims.get('aud')
    audiences = [audience] if isinstance(audience, str) else audience if isinstance(audience, list) else []
    if provider['client_id'] not in audiences or (len(audiences) > 1 and claims.get('azp') != provider['client_id']):
        raise OidcError('ID token is for another application.')
    if not isinstance(claims.get('sub'), str) or not 1 <= len(claims['sub']) <= 255:
        raise OidcError('ID token has no usable subject.')
    if provider['id'] == 'entra' and (claims.get('tid') != provider['tenant'] or not isinstance(claims.get('oid'), str)):
        raise OidcError('ID token is from another Entra tenant.')
    if provider['id'] == 'google' and provider['domains'] and claims.get('hd') not in provider['domains']:
        raise OidcError('Google account is outside the allowed domains.')
    return claims


def subject(provider, claims):
    """The stable identity key: (issuer, subject). Entra uses tid:oid, which never changes per app."""
    if provider['id'] == 'entra':
        return provider['issuer'], claims['tid'] + ':' + claims['oid']
    return provider['issuer'], claims['sub']


def trusted_email(provider, claims):
    """The email this provider vouches for, normalized, or '' when it must not be used to link."""
    try:
        email = auth_store.normalize_email(claims.get('email'))
    except (ValueError, TypeError, AttributeError):
        return ''
    if not email:
        return ''
    if provider['id'] == 'google':
        return email if claims.get('email_verified') is True else ''
    if provider['id'] == 'entra':
        # Entra's email comes from the editable mail attribute (guests in the tenant too), so it
        # counts only with the xms_edov optional claim (domain owner verified the address) and
        # inside the configured domains.
        return email if provider['domains'] and email.rsplit('@', 1)[-1] in provider['domains'] and claims.get('xms_edov') is True else ''
    if provider['id'] == 'authentik':
        return email if provider.get('trust_email') and claims.get('email_verified') is True else ''
    return ''


def _label(claims):
    for key in ('email', 'preferred_username', 'name'):
        value = claims.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:80]
    return ''


# ---- HTTP ------------------------------------------------------------------

def _cookie(value, age):
    return COOKIE + '=' + value + '; Path=/api/access/oidc; HttpOnly; Secure; SameSite=Lax; Max-Age=' + str(age)


def _binder(s, value):
    return hmac.new(s.CFG['secret'].encode(), ('oidc-browser:' + value).encode(), 'sha256').hexdigest()


def handle_get(s, h, path, q):
    if path not in (CALLBACK, MINE):
        return False
    if not s.hosted() or not providers():
        h.send(404, {'error': 'not found'}); return True
    if path == MINE:
        mine(s, h)
    else:
        callback(s, h, q)
    return True


def handle_post(s, h, path, body):
    if path not in (START, LINK, UNLINK):
        return False
    if not s.hosted():
        h.send(404, {'error': 'not found'}); return True
    if not isinstance(body, dict):
        h.send(400, {'error': 'Use JSON for this request.'}); return True
    if not public_origin.configured():
        h.send(503, {'error': 'Set the event address (KEVENOS_PUBLIC_URL) first.'}); return True
    try:
        if path == UNLINK:
            unlink(s, h, body)
        else:
            start(s, h, body, link=path == LINK)
    except ValueError as error:
        h.send(400, {'error': str(error)})
    return True


def _own_session(s, h):
    """The signed-in root session of a person account (not a profile view), or None after replying."""
    if h.headers.get('X-Profile-Token'):
        h.send(403, {'error': 'Return to your own sign-in to manage single sign-on.'}); return None
    parent = s.event_access.root_session(s, h.headers)
    if not parent:
        h.send(401, {'error': 'Sign in to continue.'}); return None
    if parent.get('account_id') in (None, '', 'owner-recovery') or parent.get('assurance') in ('participant_qr', 'setup') \
            or any(g['role'] == 'guest' for g in parent.get('grants', [])):
        h.send(403, {'error': 'Sign in with your own account to manage single sign-on.'}); return None
    return parent


def _may_link(s, parent):
    """Linking adds a way into the account, so it follows the passkey rules: an account with a
    passkey needs a passkey session (or, except for Admin accounts, an email code or invite)."""
    db = s.event_access.auth_db(s)
    if not db.execute("SELECT 1 FROM account_identities WHERE account_id=? AND kind='passkey'", (parent['account_id'],)).fetchone():
        return True
    if parent.get('assurance') == 'passkey':
        return True
    holds_admin = db.execute("SELECT 1 FROM account_grants WHERE account_id=? AND role='admin'", (parent['account_id'],)).fetchone()
    return not holds_admin and parent.get('assurance') in ('email', 'invite', 'oidc')


def start(s, h, body, link=False):
    if set(body) != {'provider'} or not isinstance(body.get('provider'), str):
        raise ValueError('Choose a sign-in provider.')
    provider = providers().get(body['provider'])
    if not provider:
        h.send(404, {'error': 'This sign-in provider is not available.'}); return
    access = s.event_access
    db = access.auth_db(s)
    payload = {'provider': provider['id'], 'intent': 'link' if link else 'signin'}
    with s.LOCK:
        if link:
            parent = _own_session(s, h)
            if not parent:
                return
            if not _may_link(s, parent):
                h.send(403, {'error': 'Sign in with one of your passkeys to link single sign-on.'}); return
            payload.update(account=parent['account_id'], session=parent['digest'])
    ip, _ = access.client_location(s, h)
    with s.LOCK, db:
        if auth_store.rate_limited(s, db, 'oidc-start:' + ip, START_LIMIT + 1, START_WINDOW, record=True):
            h.send(429, {'error': 'Too many sign-in attempts. Wait a few minutes.'}); return
    try:
        doc = discovery(provider)
    except OidcError as error:
        s.audit('account', 'oidc-provider-error', json.dumps({'provider': provider['id'], 'error': str(error)}))
        h.send(502, {'error': provider['label'] + ' sign-in is not reachable right now. Try again, or use another way to sign in.'}); return
    nonce, verifier, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(48), secrets.token_urlsafe(32)
    payload.update(nonce=nonce, verifier=verifier, browser=_binder(s, browser))
    with s.LOCK, db:
        state = auth_store.issue_challenge(s, db, 'oidc', payload, FLOW_TTL)
    query = {'response_type': 'code', 'client_id': provider['client_id'], 'redirect_uri': redirect_uri(),
             'scope': 'openid email profile', 'state': state, 'nonce': nonce,
             'code_challenge': _b64(hashlib.sha256(verifier.encode()).digest()), 'code_challenge_method': 'S256'}
    if provider['id'] == 'google':
        query['prompt'] = 'select_account'
        if len(provider['domains']) == 1:
            query['hd'] = provider['domains'][0]
    url = doc['authorization_endpoint'] + ('&' if '?' in doc['authorization_endpoint'] else '?') + urllib.parse.urlencode(query)
    h.send(200, {'url': url}, extra={'Set-Cookie': _cookie(browser, FLOW_TTL)})


def _done(h, location):
    h.send(303, '', 'text/plain', extra={'Location': location, 'Set-Cookie': _cookie('', 0)})


def callback(s, h, q):
    access = s.event_access
    db = access.auth_db(s)
    state, code = (q.get('state') or [''])[0], (q.get('code') or [''])[0]
    with s.LOCK, db:
        flow = auth_store.consume_challenge(s, db, 'oidc', state) if state else None
    if not flow:
        _done(h, '/?sso=expired'); return
    back = '/home' if flow['intent'] == 'link' else '/'
    browser = s.cookie_of(h.headers, COOKIE) or ''
    if not browser or not hmac.compare_digest(_binder(s, browser), flow.get('browser', '')):
        _done(h, back + '?sso=expired'); return
    if q.get('error') or not code or len(code) > 4096:
        _done(h, back + '?sso=cancelled'); return
    provider = providers().get(flow['provider'])
    if not provider:
        _done(h, back + '?sso=failed'); return
    try:
        doc = discovery(provider)
        claims = verify(provider, doc, exchange(provider, doc, code, flow['verifier']), flow['nonce'])
    except OidcError as error:
        s.audit('account', 'oidc-failed', json.dumps({'provider': provider['id'], 'error': str(error)}))
        _done(h, back + '?sso=failed'); return
    issuer, key = subject(provider, claims)
    try:
        if flow['intent'] == 'link':
            _finish_link(s, h, db, provider, flow, issuer, key, claims)
        else:
            _finish_signin(s, h, db, provider, issuer, key, claims)
    except (ValueError, *database.integrity_errors()) as error:
        # For example another instance linked the same identity a moment earlier.
        s.audit('account', 'oidc-failed', json.dumps({'provider': provider['id'], 'error': type(error).__name__}))
        _done(h, back + ('?sso=taken' if flow['intent'] == 'link' else '?sso=failed'))


def _finish_link(s, h, db, provider, flow, issuer, key, claims):
    access = s.event_access
    linked = False
    with s.LOCK, db:
        parent = access.root_session(s, h.headers)
        if not parent or parent.get('digest') != flow.get('session') or parent.get('account_id') != flow.get('account'):
            outcome = 'expired'
        elif auth_store.find_identity(db, 'oidc', issuer, key) or db.execute(
                "SELECT 1 FROM account_identities WHERE kind='oidc' AND issuer=? AND subject=?", (issuer, key)).fetchone():
            outcome = 'taken'
        else:
            auth_store.add_identity(db, parent['account_id'], 'oidc', issuer, key, _label(claims), {'provider': provider['id']})
            s.audit('account', 'oidc-linked', json.dumps({'account_id': parent['account_id'], 'provider': provider['id'], 'from': 'home'}))
            outcome, linked = 'linked', True
    if linked:
        notify_linked(s, flow['account'], provider['label'])
    _done(h, '/home?sso=' + outcome)


def _auto_link_allowed(db, account_id):
    """Linking by email on a first sign-in is for accounts without stronger protection. An account
    with a passkey or the Admin role links from Home, under the passkey rules (_may_link)."""
    return not db.execute("""SELECT 1 FROM account_identities WHERE account_id=? AND kind='passkey'
                             UNION SELECT 1 FROM account_grants WHERE account_id=? AND role='admin'""",
                          (account_id, account_id)).fetchone()


def _finish_signin(s, h, db, provider, issuer, key, claims):
    access = s.event_access
    links = s.account_links
    result = None
    linked_account = None
    with s.LOCK, db:
        identity = auth_store.find_identity(db, 'oidc', issuer, key)
        account_id = identity['account_id'] if identity else None
        if not identity:
            email = trusted_email(provider, claims)
            account = db.execute('SELECT * FROM person_accounts WHERE email=? AND active=1', (email,)).fetchone() if email else None
            if account and _auto_link_allowed(db, account['id']) and not db.execute(
                    "SELECT 1 FROM account_identities WHERE kind='oidc' AND issuer=? AND subject=?", (issuer, key)).fetchone():
                roles = links._roles(s, account['id'])
                if roles and 'guest' not in roles:
                    auth_store.add_identity(db, account['id'], 'oidc', issuer, key, _label(claims), {'provider': provider['id']})
                    s.audit('account', 'oidc-linked', json.dumps({'account_id': account['id'], 'provider': provider['id'], 'from': 'email'}))
                    account_id = linked_account = account['id']
        _, credential = links._account(s, db, account_id) if account_id else (None, None)
        roles = links._roles(s, account_id) if credential else []
        if credential and roles and 'guest' not in roles:
            if identity:
                db.execute('UPDATE account_identities SET last_used=? WHERE id=?', (time.time(), identity['id']))
            token, ttl = links._sign_in(s, h, db, credential, 'oidc')
            s.audit('account', 'oidc-signin', json.dumps({'account_id': account_id, 'provider': provider['id']}))
            result = token, ttl, credential
    if not result:
        s.audit('account', 'oidc-unknown', json.dumps({'provider': provider['id']}))
        _done(h, '/?sso=not-linked'); return
    if linked_account:
        notify_linked(s, linked_account, provider['label'])
    token, ttl, credential = result
    h._activity_identity = {'role': credential['role'], 'credential_id': credential['id'], 'label': credential['label']}
    h._activity_action = 'signin-oidc'
    # One Set-Cookie header per response here; the flow cookie expires on its own after 10 minutes.
    h.send(303, '', 'text/plain', extra={'Location': '/home', 'Set-Cookie': access.access_cookie(s, token, ttl)})


def notify_linked(s, account_id, label):
    """Tell the account's address that a single sign-on identity was linked. Sent in the background."""
    if not s.account_links.mail_available():
        return
    db = s.event_access.auth_db(s)
    with s.LOCK:
        row = db.execute('SELECT email FROM person_accounts WHERE id=? AND active=1', (account_id,)).fetchone()
    if not row or not row['email']:
        return
    threading.Thread(target=event_mail.send_system, daemon=True, args=(s, row['email'], 'Single sign-on was linked to your KevenOS account', '\n'.join([
        'KevenOS account notice', '', 'A ' + label + ' sign-in was linked to your account. You can now use it to sign in.', '',
        'If this was not you, tell the event Admin now so they can remove it.']))).start()


def mine(s, h):
    with s.LOCK:
        parent = _own_session(s, h)
        if not parent:
            return
        db = s.event_access.auth_db(s)
        rows = db.execute("SELECT id,issuer,label,data,created,last_used FROM account_identities WHERE account_id=? AND kind='oidc' ORDER BY created",
                          (parent['account_id'],)).fetchall()
    h.send(200, {'providers': offered(), 'linked': [describe(r) for r in rows], 'may_link': _may_link(s, parent)})


def describe(row):
    try:
        provider = json.loads(row['data'] or '{}').get('provider', '')
    except ValueError:
        provider = ''
    labels = {p['id']: p['label'] for p in providers().values()}
    return {'id': row['id'], 'provider': provider, 'provider_label': labels.get(provider, 'Single sign-on'),
            'label': row['label'], 'created': row['created'], 'last_used': row['last_used']}


def unlink(s, h, body):
    if set(body) != {'id'} or not isinstance(body.get('id'), str):
        raise ValueError('Choose a linked sign-in.')
    db = s.event_access.auth_db(s)
    with s.LOCK, db:
        parent = _own_session(s, h)
        if not parent:
            return
        removed = db.execute("DELETE FROM account_identities WHERE id=? AND account_id=? AND kind='oidc'", (body['id'], parent['account_id']))
        if removed.rowcount != 1:
            h.send(404, {'error': 'That linked sign-in was not found.'}); return
        # A session started through the removed link must not outlive it.
        s.event_access.event_roles.revoke_other_sessions(db, parent['account_id'], parent['digest'])
        s.audit('account', 'oidc-unlinked', json.dumps({'account_id': parent['account_id'], 'by': 'self'}))
    h.send(200, {'ok': True})
