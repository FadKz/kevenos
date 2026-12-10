# Single sign-on (Google, Microsoft Entra ID, Authentik)

Hosted events (`KEVENOS_HOSTED=1`) with an `https://` `KEVENOS_PUBLIC_URL` can offer
"Continue with Google", "Continue with Microsoft" and "Continue with Authentik" on the
sign-in page. Each provider is optional and appears only when it is fully configured.
Roles stay in KevenOS: single sign-on only proves who someone is.

## Register the app with the provider

Use one redirect URI for every provider:

    https://<your event address>/api/access/oidc/callback

Ask for the `openid email profile` scopes. KevenOS uses the authorization code flow with
PKCE and a client secret.

## Configure

Client secrets are files in `KEVENOS_SECRETS_DIR` (default `/run/secrets`), like the SMTP
password. They are never read from request data or plain environment values.

| Provider | Environment | Secret file |
| --- | --- | --- |
| Google | `KEVENOS_OIDC_GOOGLE_CLIENT_ID`; optional `KEVENOS_OIDC_GOOGLE_DOMAINS` | `KEVENOS_OIDC_GOOGLE_CLIENT_SECRET` |
| Microsoft Entra ID | `KEVENOS_OIDC_ENTRA_TENANT` (directory ID), `KEVENOS_OIDC_ENTRA_CLIENT_ID`; optional `KEVENOS_OIDC_ENTRA_DOMAINS` | `KEVENOS_OIDC_ENTRA_CLIENT_SECRET` |
| Authentik | `KEVENOS_OIDC_AUTHENTIK_ISSUER`, `KEVENOS_OIDC_AUTHENTIK_CLIENT_ID`; optional `KEVENOS_OIDC_AUTHENTIK_TRUST_EMAIL=1`, `KEVENOS_OIDC_AUTHENTIK_LABEL` | `KEVENOS_OIDC_AUTHENTIK_CLIENT_SECRET` |

- **Google**: `KEVENOS_OIDC_GOOGLE_DOMAINS` (comma-separated) accepts only Google Workspace
  accounts from those domains (the `hd` claim). Without it, any Google account can try.
- **Entra**: register a single-tenant app. `KEVENOS_OIDC_ENTRA_TENANT` must be the
  directory ID (a GUID); `common`, `organizations` and `consumers` are refused, and tokens
  from any other tenant are rejected.
- **Authentik**: `KEVENOS_OIDC_AUTHENTIK_ISSUER` is the provider's issuer URL, for example
  `https://auth.example.org/application/o/kevenos/` (with the trailing slash Authentik uses).

## Who can sign in

There is no self-registration. A person signs in with single sign-on only when their
provider account is linked to an existing KevenOS account, which happens in one of two ways:

1. **On Home.** A signed-in person presses **Link Google** (or another provider). Once an
   account has a passkey, linking needs a passkey sign-in (or, except for Admin accounts,
   an email code or invite), the same rule as for changing passkeys.
2. **By email, on the first sign-in.** If an Admin saved the person's email address on
   their account and the provider vouches for that address, the first sign-in links it:
   - Google: when `email_verified` is true.
   - Entra: its email claim comes from the editable mail attribute, so only for
     addresses in `KEVENOS_OIDC_ENTRA_DOMAINS` and only when the token carries the
     `xms_edov` optional claim set to true (add it under **Token configuration** in the app
     registration). Without both, Entra links from Home only.
   - Authentik: only with `KEVENOS_OIDC_AUTHENTIK_TRUST_EMAIL=1` and `email_verified`
     true. Turn this on only if your Authentik property mappings verify email.

   - Never for accounts that hold the Admin role or already have a passkey: those people
     link from Home, under the passkey rule above.

Anyone else is told to ask the event Admin for an invite. A new link sends a notice to the
account's email address when mail is configured. Links are stored by the provider's
subject (Entra: tenant and object ID), never by email, so a later change of address does
not move the link. People unlink on Home, which signs out their other sessions; Admin sees
and removes links in **People and access** (the person is signed out). Linking two
accounts in People and access moves the retired account's links to the kept account,
unless the kept account holds Admin or has a passkey. Then the links are removed, and the
person links again from Home.

## Admin and passkeys

A single sign-on session counts like a password session. When the Admin passkey
requirement is on, it does not open the Admin dashboard; the person adds or uses a
passkey. An outage at the provider therefore never locks Admin out.

## SSO required for staff

`KEVENOS_SSO_REQUIRED=1` turns off password and email-code sign-in for staff and judges,
so they use single sign-on or a passkey. It does not change:

- passkeys, including the Admin passkey requirement;
- invite links (how new staff get in and link their provider);
- participants (QR and password), the shared Guest password and the demo sign-ins;
- owner recovery (`KEVENOS_ADMIN_RECOVERY`).

A refused staff password gets the same answer as a wrong one, so the sign-in page cannot
be used to test staff passwords. The switch only applies while at least one provider is configured, so removing the last
provider cannot lock staff out.

## Security notes

- The `state`, `nonce` and PKCE verifier are stored as a single-use challenge in the
  database (any instance can finish the sign-in) and expire after 10 minutes. The state
  is tied to the browser that started it by a short-lived cookie.
- ID tokens are checked against the provider's published keys, the issuer from
  discovery, the audience (and `azp` with several audiences), expiry, issue time and nonce.
- Provider endpoints must be https and are used exactly as published: redirects are refused.
- Provider metadata and keys are cached for an hour; an unknown signing key refreshes
  them at most once a minute.
- The public demo on Vercel does not offer single sign-on.

Automated tests use an in-process fake provider. Test real Google and Entra registrations
by hand before an event.
