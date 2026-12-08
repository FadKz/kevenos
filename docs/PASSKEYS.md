# Passkeys

People with a person account can sign in with a passkey (WebAuthn) instead of
their password: a fingerprint, face or device PIN on a laptop, phone or security
key. Passkeys work in hosted mode (`KEVENOS_HOSTED=1`) at the `https://` address in
`KEVENOS_PUBLIC_URL`.

## How it works

- The relying party is the host name of `KEVENOS_PUBLIC_URL`. Passkeys created for
  one address do not work at another, so changing the public address means people
  add their passkeys again (their passwords keep working).
- Every passkey is discoverable and requires user verification. KevenOS keeps only
  the public key, the signature counter, transports and the backup flag; the user
  id sent to the device is an opaque value derived from the event secret.
- Ceremony challenges are single-use, last five minutes and are stored in the
  shared auth database, so a multi-instance deployment works.
- A session signed in with a passkey has assurance `passkey`. Staff sessions keep
  the short organiser lifetime.

## Managing passkeys

People add, rename and remove passkeys on **Home**. Participants who open their
dashboard straight away can reach the list at `/home#passkeys`.

- Adding the first passkey works from a password or participant QR session. A
  participant QR session cannot add one to an account that also holds staff roles.
- Once an account has a passkey, only a passkey sign-in can add, rename or
  remove passkeys. Someone who learns the password cannot replace them.
- Up to ten passkeys per account.
- The owner recovery sign-in (`KEVENOS_PASSWORD`) and the shared Guest access
  cannot hold passkeys.

## Requiring passkeys for Admin

Set `KEVENOS_ADMIN_PASSKEY_REQUIRED=1` to make the Admin dashboard available only
to passkey sessions. A password session of an Admin then sees Home with its other
dashboards and a prompt to add or use a passkey. Adding the first passkey upgrades
that browser's session, so an Admin without a passkey enrols from a password
sign-in. The last passkey of an Admin account cannot be removed.

Turn this on once every Admin has added a passkey. Until the first-Admin setup
link and recovery switch arrive in a later release, the owner recovery sign-in is
not affected by this setting, and an Admin account without any passkey can still
enrol one with its password.
