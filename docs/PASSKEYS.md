# Passkeys

People with a person account can sign in with a passkey (WebAuthn) instead of
their password: a fingerprint, face or device PIN on a laptop, phone or security
key. Passkeys work in hosted mode (`KEVENOS_HOSTED=1`) at the `https://` address in
`KEVENOS_PUBLIC_URL`.

## How it works

- The relying party is the host name of `KEVENOS_PUBLIC_URL`. Passkeys created for
  one address do not work at another. After changing the public address, an Admin
  resets each person's passkeys (below) and people add them again.
- Every passkey is discoverable and requires user verification. KevenOS keeps only
  the public key, the signature counter, transports, the backup flag and the random
  user handle created with the passkey, which sign-in must return.
- Ceremony challenges are single-use, last five minutes and are stored in the
  shared auth database, so a multi-instance deployment works.
- A session signed in with a passkey has assurance `passkey`. Staff sessions keep
  the short organiser lifetime.

## Managing passkeys

People add, rename and remove passkeys on **Home**. Participants who open their
dashboard straight away can reach the list at `/home#passkeys`.

- Adding the first passkey needs a password sign-in. A participant QR sign-in
  cannot add one, because staff can create those links.
- Once an account has a passkey, a password sign-in can no longer add, rename or
  remove passkeys, so someone who learns the password cannot replace them. A
  passkey sign-in can, and so can an invite or email code sign-in (to replace a lost
  device; the account's email address is told), except on Admin accounts. See
  `docs/INVITES.md`.
- Up to ten passkeys per account.
- Admin can remove every passkey of an account (lost device, changed address)
  in People and access (accounts API action `reset-passkeys`). This also signs the
  person out.
- Removing a passkey on Home signs out the account's other sessions, since any of them
  may have started with it. Renaming one does not.
- Linking two accounts removes the passkeys of the retired source account.
- The owner sign-in (`KEVENOS_PASSWORD`) and the shared Guest access
  cannot hold passkeys.

## Requiring passkeys for Admin

Set `KEVENOS_ADMIN_PASSKEY_REQUIRED=1` to make the Admin dashboard available only
to passkey sessions. It is on by default when `KEVENOS_ADMIN_EMAIL` names the first
Admin (see `docs/ADMIN-SETUP.md`); set it to `0` to opt out. A password session of an Admin then sees Home with its other
dashboards and a prompt to add or use a passkey. Adding the first passkey upgrades
that browser's session, so an Admin without a passkey enrols from a password
sign-in. The last passkey of an Admin account cannot be removed.

Turn this on once every Admin has added a passkey. An Admin account without any
passkey can still enrol one with its password. The owner sign-in (`KEVENOS_PASSWORD`)
opens Admin, in hosted mode, only until some Admin account has a passkey. After that it
sees Home like any other password session. If every Admin passkey is lost, use
`KEVENOS_ADMIN_RECOVERY` (which needs `KEVENOS_ADMIN_EMAIL`; see `docs/ADMIN-SETUP.md`), or
set `KEVENOS_ADMIN_PASSKEY_REQUIRED=0` and restart, so the owner password opens Admin
until you have added a new passkey. When an Admin saves a passkey, or an account becomes Admin, any
invite or email code still pending for that account stops working. When the first Admin is named
with `KEVENOS_ADMIN_EMAIL` and setup is complete, the `KEVENOS_PASSWORD` owner sign-in
stops working in hosted mode; recovery then uses `KEVENOS_ADMIN_RECOVERY`
(`docs/ADMIN-SETUP.md`).
