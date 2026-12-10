"""Single sign-on (OIDC) against an in-process fake provider. No network is used."""
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from joserfc import jwt
from joserfc.jwk import RSAKey

import oidc
import test_account_links as links
import test_event_access as access

S = access.S
TENANT = '11111111-2222-3333-4444-555555555555'
ISSUERS = {'google': 'https://accounts.google.com',
           'entra': 'https://login.microsoftonline.com/' + TENANT + '/v2.0',
           'authentik': 'https://auth.example.org/application/o/kevenos/'}


class FakeProvider:
    """Answers discovery, JWKS and token requests for every configured issuer."""
    def __init__(self):
        self.key = RSAKey.generate_key(2048, parameters={'kid': 'k1', 'alg': 'RS256'})
        self.codes = {}

    def fetch(self, url, data=None):
        for name, issuer in ISSUERS.items():
            base = issuer.rstrip('/')
            if url == base + '/.well-known/openid-configuration':
                return {'issuer': issuer, 'authorization_endpoint': base + '/authorize',
                        'token_endpoint': base + '/token', 'jwks_uri': base + '/jwks'}
            if url == base + '/jwks':
                return {'keys': [self.key.as_dict(private=False)]}
            if url == base + '/token':
                claims = self.codes.pop(data['code'], None)
                if claims is None:
                    raise oidc.OidcError('unknown code')
                return {'id_token': self.sign(claims), 'token_type': 'Bearer'}
        raise oidc.OidcError('unexpected URL ' + url)

    def sign(self, claims, key=None):
        return jwt.encode({'alg': 'RS256', 'kid': 'k1'}, claims, key or self.key)


class Oidc(unittest.TestCase):
    # Borrow the account fixtures without re-running the invite tests.
    setUp_links = links.AccountLinks.setUp
    setUp_base = links.AccountLinks.setUp_base
    for _name in ('request', 'login', 'issue', 'grants', 'call', 'person', 'add', 'revision', 'anonymous', 'set_email', 'secret'):
        locals()[_name] = getattr(links.AccountLinks, _name)
    del _name

    def setUp(self):
        self.setUp_links()
        self.secrets = TemporaryDirectory()
        self.addCleanup(self.secrets.cleanup)
        for name in ('GOOGLE', 'ENTRA', 'AUTHENTIK'):
            Path(self.secrets.name, 'KEVENOS_OIDC_' + name + '_CLIENT_SECRET').write_text('synthetic-secret')
        env = patch.dict(os.environ, {
            'KEVENOS_SECRETS_DIR': self.secrets.name,
            'KEVENOS_OIDC_GOOGLE_CLIENT_ID': 'google-client',
            'KEVENOS_OIDC_ENTRA_TENANT': TENANT, 'KEVENOS_OIDC_ENTRA_CLIENT_ID': 'entra-client',
            'KEVENOS_OIDC_ENTRA_DOMAINS': 'example.com',
            'KEVENOS_OIDC_AUTHENTIK_ISSUER': ISSUERS['authentik'], 'KEVENOS_OIDC_AUTHENTIK_CLIENT_ID': 'authentik-client',
        })
        env.start(); self.addCleanup(env.stop)
        self.idp = FakeProvider()
        fetch = patch.object(oidc, '_fetch', self.idp.fetch)
        fetch.start(); self.addCleanup(fetch.stop)
        oidc._cache.clear(); self.addCleanup(oidc._cache.clear)

    # ---- helpers ----

    def begin(self, provider, cookie='', link=False, status=200):
        path = oidc.LINK if link else oidc.START
        if link:
            data, headers = self.call('POST', path, {'provider': provider}, cookie, dashboard='home', status=status), None
            code, data, headers = (status, data[0], data[1])
        else:
            code, data, headers = access.request('POST', path, {'provider': provider}, cookie,
                                                 headers={'X-Event-Context': S.WORKSPACE.context}, auto_context=False)
            self.assertEqual(code, status, data)
        if status != 200:
            return data, None
        url = urlparse(data['url'])
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        browser = next(v.split(';')[0] for v in headers['set-cookie'] if v.startswith('pp_oidc='))
        return query, browser

    def claims(self, provider, query, **changes):
        now = int(time.time())
        base = {'iss': ISSUERS[provider], 'aud': provider + '-client', 'sub': 'subject-1', 'iat': now, 'exp': now + 300,
                'nonce': query['nonce']}
        if provider == 'entra':
            base.update(tid=TENANT, oid='object-1')
        base.update(changes)
        return {k: v for k, v in base.items() if v is not None}

    def finish(self, query, browser, claims, cookie='', code='code-1'):
        self.idp.codes[code] = claims
        jar = '; '.join(c for c in (cookie, browser) if c)
        status, data, headers = access.request('GET', oidc.CALLBACK + '?state=' + query['state'] + '&code=' + code, None, jar, auto_context=False)
        self.assertEqual(status, 303, data)
        session = next((v.split(';')[0] for v in headers.get('set-cookie', []) if v.startswith('pp_access=') and v.split(';')[0] != 'pp_access='), None)
        return headers['location'][0], session

    def sign_in(self, provider, **changes):
        query, browser = self.begin(provider)
        return self.finish(query, browser, self.claims(provider, query, **changes))

    def me(self, cookie):
        return self.call('GET', '/api/access/me', cookie=cookie, dashboard='home')[0]

    # ---- tests ----

    def test_methods_list_the_configured_providers(self):
        methods, _ = self.call('GET', '/api/access/methods', cookie='-')
        self.assertEqual([p['id'] for p in methods['sso']], ['google', 'entra', 'authentik'])
        with patch.dict(os.environ, {'KEVENOS_OIDC_ENTRA_TENANT': 'common'}):
            self.assertNotIn('entra', oidc.providers())

    def test_google_links_by_verified_email_then_signs_in_by_subject(self):
        issued, _ = self.person([{'role': 'judge', 'station': 2}])
        self.set_email(issued, 'judge@example.com')
        location, cookie = self.sign_in('google', email='Judge@Example.com', email_verified=True)
        self.assertEqual(location, '/home')
        me = self.me(cookie)
        self.assertEqual((me['account_id'], me['assurance']), (issued['credential']['id'], 'oidc'))
        self.assertTrue(any('linked' in subject for _, subject, _ in self.sent))
        # Later sign-ins use the stored subject, even when the email changed.
        location, cookie = self.sign_in('google', email='renamed@example.net', email_verified=False)
        self.assertEqual(self.me(cookie)['account_id'], issued['credential']['id'])

    def test_unknown_or_unverified_email_is_not_linked(self):
        issued, _ = self.person([{'role': 'organizer'}])
        self.set_email(issued, 'staff@example.com')
        self.assertEqual(self.sign_in('google', email='other@example.com', email_verified=True), ('/?sso=not-linked', None))
        self.assertEqual(self.sign_in('google', sub='s2', email='staff@example.com', email_verified=False), ('/?sso=not-linked', None))
        # Authentik does not link by email unless the operator trusts its email claim.
        self.assertEqual(self.sign_in('authentik', email='staff@example.com', email_verified=True), ('/?sso=not-linked', None))
        with patch.dict(os.environ, {'KEVENOS_OIDC_AUTHENTIK_TRUST_EMAIL': '1'}):
            self.assertEqual(self.sign_in('authentik', email='staff@example.com', email_verified=True)[0], '/home')

    def test_entra_needs_its_tenant_and_links_only_allowed_domains(self):
        issued, _ = self.person([{'role': 'scoring'}])
        self.set_email(issued, 'scorer@example.com')
        self.assertEqual(self.sign_in('entra', tid='99999999-2222-3333-4444-555555555555', email='scorer@example.com', xms_edov=True), ('/?sso=failed', None))
        # Without the domain-owner-verified claim the editable mail attribute is not trusted.
        self.assertEqual(self.sign_in('entra', email='scorer@example.com'), ('/?sso=not-linked', None))
        location, cookie = self.sign_in('entra', email='scorer@example.com', xms_edov=True)
        self.assertEqual(location, '/home')
        row = S.AUTH_DB.execute("SELECT issuer,subject FROM account_identities WHERE kind='oidc'").fetchone()
        self.assertEqual((row['issuer'], row['subject']), (ISSUERS['entra'], TENANT + ':object-1'))
        other, _ = self.person([{'role': 'registration'}])
        self.set_email(other, 'desk@elsewhere.org')
        self.assertEqual(self.sign_in('entra', oid='object-2', email='desk@elsewhere.org', xms_edov=True), ('/?sso=not-linked', None))

    def test_bad_tokens_are_refused(self):
        issued, _ = self.person([{'role': 'organizer'}])
        self.set_email(issued, 'staff@example.com')
        good = {'email': 'staff@example.com', 'email_verified': True}
        for changes in ({'aud': 'another-app'}, {'iss': 'https://evil.example'}, {'nonce': 'wrong'},
                        {'exp': int(time.time()) - 600}, {'aud': ['google-client', 'other'], 'azp': 'other'}):
            self.assertEqual(self.sign_in('google', **good, **changes), ('/?sso=failed', None), changes)
        with patch.dict(os.environ, {'KEVENOS_OIDC_GOOGLE_DOMAINS': 'example.com'}):
            self.assertEqual(self.sign_in('google', **good), ('/?sso=failed', None))
            self.assertEqual(self.sign_in('google', **good, hd='example.com')[0], '/home')
        # A token signed by another key.
        query, browser = self.begin('google')
        forged = RSAKey.generate_key(2048, parameters={'kid': 'k1'})
        original = self.idp.sign
        with patch.object(self.idp, 'sign', lambda claims, key=None: original(claims, forged)):
            self.assertEqual(self.finish(query, browser, self.claims('google', query, **good)), ('/?sso=failed', None))

    def test_state_is_single_use_and_tied_to_the_browser(self):
        issued, _ = self.person([{'role': 'organizer'}])
        self.set_email(issued, 'staff@example.com')
        query, browser = self.begin('google')
        claims = self.claims('google', query, email='staff@example.com', email_verified=True)
        # Another browser (no flow cookie, or someone else's) cannot finish it.
        self.assertEqual(self.finish(query, '', claims), ('/?sso=expired', None))
        query, browser = self.begin('google')
        _, other = self.begin('google')
        self.assertEqual(self.finish(query, other, self.claims('google', query, email='staff@example.com', email_verified=True)), ('/?sso=expired', None))
        query, browser = self.begin('google')
        claims = self.claims('google', query, email='staff@example.com', email_verified=True)
        self.assertEqual(self.finish(query, browser, claims)[0], '/home')
        self.assertEqual(self.finish(query, browser, claims, code='code-2'), ('/?sso=expired', None))

    def test_link_from_home_and_unlink(self):
        issued, cookie = self.person([{'role': 'judge', 'station': 1}])
        query, browser = self.begin('authentik', cookie, link=True)
        location, session = self.finish(query, browser, self.claims('authentik', query, sub='ak-1'), cookie=cookie)
        self.assertEqual((location, session), ('/home?sso=linked', None))
        mine, _ = self.call('GET', oidc.MINE, cookie=cookie, dashboard='home')
        self.assertEqual([(i['provider'], i['provider_label']) for i in mine['linked']], [('authentik', 'Authentik')])
        location, signed = self.sign_in('authentik', sub='ak-1')
        self.assertEqual(self.me(signed)['account_id'], issued['credential']['id'])
        # The same identity cannot be linked to a second account.
        other, other_cookie = self.person([{'role': 'registration'}])
        query, browser = self.begin('authentik', other_cookie, link=True)
        self.assertEqual(self.finish(query, browser, self.claims('authentik', query, sub='ak-1'), cookie=other_cookie)[0], '/home?sso=taken')
        # A link finished in another session is refused.
        query, browser = self.begin('authentik', other_cookie, link=True)
        self.assertEqual(self.finish(query, browser, self.claims('authentik', query, sub='ak-2'), cookie=cookie)[0], '/home?sso=expired')
        self.call('POST', oidc.UNLINK, {'id': mine['linked'][0]['id']}, cookie, dashboard='home')
        self.assertEqual(self.sign_in('authentik', sub='ak-1'), ('/?sso=not-linked', None))
        # The session that came through the removed link has ended; the one that removed it has not.
        self.assertFalse(access.request('GET', '/api/access/me', cookie=signed, auto_context=False)[1].get('authenticated'))
        self.assertTrue(self.me(cookie)['authenticated'])

    def test_linking_accounts_drops_the_source_sso_links(self):
        retained, _ = self.person([{'role': 'admin'}])
        source, cookie = self.person([{'role': 'registration'}])
        query, browser = self.begin('authentik', cookie, link=True)
        self.finish(query, browser, self.claims('authentik', query, sub='ak-source'), cookie=cookie)
        aid, sid = retained['credential']['id'], source['credential']['id']
        self.call('POST', '/api/admin/accounts', {'action': 'link', 'id': aid, 'revision': self.revision(aid),
            'source_id': sid, 'source_revision': self.revision(sid), 'reason': 'Same verified person',
            'confirm': 'LINK AND RETIRE SOURCE PASSWORD'})
        self.assertIsNone(S.AUTH_DB.execute("SELECT 1 FROM account_identities WHERE kind='oidc'").fetchone())
        self.assertEqual(self.sign_in('authentik', sub='ak-source'), ('/?sso=not-linked', None))

    def test_linking_ordinary_accounts_moves_the_sso_link_with_the_person(self):
        retained, _ = self.person([{'role': 'organizer'}])
        source, cookie = self.person([{'role': 'registration'}])
        query, browser = self.begin('authentik', cookie, link=True)
        self.finish(query, browser, self.claims('authentik', query, sub='ak-moved'), cookie=cookie)
        aid, sid = retained['credential']['id'], source['credential']['id']
        self.call('POST', '/api/admin/accounts', {'action': 'link', 'id': aid, 'revision': self.revision(aid),
            'source_id': sid, 'source_revision': self.revision(sid), 'reason': 'Same verified person',
            'confirm': 'LINK AND RETIRE SOURCE PASSWORD'})
        _, signed = self.sign_in('authentik', sub='ak-moved')
        self.assertEqual(self.me(signed)['account_id'], aid)

    def test_admin_can_see_and_remove_linked_sign_ins(self):
        issued, cookie = self.person([{'role': 'organizer'}])
        query, browser = self.begin('google', cookie, link=True)
        self.finish(query, browser, self.claims('google', query, email='a@example.com'), cookie=cookie)
        accounts, _ = self.call('GET', '/api/admin/accounts')
        account = next(a for a in accounts['accounts'] if a['id'] == issued['credential']['id'])
        self.assertEqual([i['label'] for i in account['sso']], ['a@example.com'])
        aid = issued['credential']['id']
        self.call('POST', '/api/admin/accounts', {'action': 'unlink-sso', 'id': aid, 'revision': self.revision(aid),
                                                  'reason': 'Left the team', 'identity_id': account['sso'][0]['id']})
        self.assertFalse(S.AUTH_DB.execute("SELECT 1 FROM account_identities WHERE kind='oidc'").fetchone())

    def test_sso_sessions_do_not_open_admin_when_a_passkey_is_required(self):
        issued, password_session = self.person([{'role': 'admin'}])
        query, browser = self.begin('google', password_session, link=True)
        self.assertEqual(self.finish(query, browser, self.claims('google', query, sub='admin-1'), cookie=password_session)[0], '/home?sso=linked')
        with patch.dict(os.environ, {'KEVENOS_ADMIN_PASSKEY_REQUIRED': '1'}):
            _, cookie = self.sign_in('google', sub='admin-1')
            me = self.me(cookie)
            self.assertTrue(me['passkey_required'])
            self.assertNotIn('admin', [d['role'] for d in me['dashboards']])

    def test_sso_required_mode_turns_off_staff_passwords_and_email_codes(self):
        issued, _ = self.person([{'role': 'organizer'}])
        self.set_email(issued, 'staff@example.com')
        self.request('POST', '/api/desk/roster', {'rows': [{'pair': 1, 'partner': 'Example', 'p1': 'Synthetic Player'}]}, self.admin)
        participant = self.issue('participant', pair=1, member=1)
        with patch.dict(os.environ, {'KEVENOS_SSO_REQUIRED': '1'}):
            data, _ = self.request('POST', '/api/access/login', {'password': issued['password']}, status=403)
            wrong, _ = self.request('POST', '/api/access/login', {'password': 'Not-the-password-1'}, status=403)
            # The same answer whether or not the staff password matched.
            self.assertEqual(data, wrong)
            self.assertIn('single sign-on', data['error'])
            self.login('participant', participant['password'])
            self.sent.clear()
            self.anonymous('/api/access/email/start', {'email': 'staff@example.com'})
            self.assertEqual(self.sent, [])
            self.assertEqual(self.sign_in('google', email='staff@example.com', email_verified=True)[0], '/home')
            # With no provider configured the switch does nothing, so nobody is locked out.
            with patch.dict(os.environ, {'KEVENOS_OIDC_GOOGLE_CLIENT_ID': '', 'KEVENOS_OIDC_ENTRA_CLIENT_ID': '',
                                         'KEVENOS_OIDC_AUTHENTIK_CLIENT_ID': ''}):
                self.login('desk', issued['password'])

    def test_odd_email_claims_never_break_the_callback(self):
        for email in ('jörg@example.com', 'no-at-sign', 12, ['a@example.com']):
            self.assertEqual(self.sign_in('google', sub='odd', email=email, email_verified=True), ('/?sso=not-linked', None), email)

    def test_email_never_links_accounts_with_a_passkey_or_admin_role(self):
        admin, _ = self.person([{'role': 'admin'}])
        self.set_email(admin, 'admin@example.com')
        self.assertEqual(self.sign_in('google', sub='a', email='admin@example.com', email_verified=True), ('/?sso=not-linked', None))
        staff, _ = self.person([{'role': 'organizer'}])
        self.set_email(staff, 'staff@example.com')  # an Admin change signs the person out
        self.add(self.login('desk', staff['password']), links.pk.Authenticator())
        self.assertEqual(self.sign_in('google', sub='b', email='staff@example.com', email_verified=True), ('/?sso=not-linked', None))
        # Linking from Home on that account now needs a passkey session.
        password_session = self.login('desk', staff['password'])
        self.call('POST', oidc.LINK, {'provider': 'google'}, password_session, dashboard='home', status=403)

    def test_nonce_must_be_the_exact_string(self):
        query, browser = self.begin('google')
        claims = self.claims('google', query)
        claims['nonce'] = [query['nonce']]
        self.assertEqual(self.finish(query, browser, claims), ('/?sso=failed', None))

    def test_guest_and_profile_sessions_cannot_link(self):
        guest = self.login('guest', S.CFG['guest_password'])
        self.call('POST', oidc.LINK, {'provider': 'google'}, guest, status=403)
        self.call('POST', oidc.START, {'provider': 'nope'}, cookie='-', status=404)


if __name__ == '__main__':
    unittest.main()
