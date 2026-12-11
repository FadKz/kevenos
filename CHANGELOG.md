# Changelog

## Unreleased

- CI now also runs `tools/qualify_auth.py`. It starts two processes on one PostgreSQL
  database and checks, from one process to the other, the first-Admin setup link,
  passkeys, invites, email codes, shared sign-in limits and recovery re-arm. A unit test
  now fails when a server module is missing from the container images' file lists.
  `docs/SELF-HOSTING.md` gains a sign-in setup order, and `docs/VERCEL-DEMO.md` says
  which sign-in methods the demo leaves off.
- Sign-in hardening after a review of the whole sign-in system:
  - With the Admin passkey requirement on, the `KEVENOS_PASSWORD` owner sign-in opens
    Admin only until some Admin has a passkey.
  - On a named install, setup is complete as soon as any Admin saves a passkey.
  - Pending invites and email codes stop working when an account becomes Admin or its
    Admin saves a passkey.
  - Removing a passkey or unlinking single sign-on on Home signs out the account's other
    sessions.
  - Linking two accounts no longer moves single sign-on links onto an account that holds
    Admin or has a passkey.
  - A setup code is never written to the log; if the setup email fails, the link is
    withdrawn.
  - Password sign-in does the same hashing work whether or not the password exists.
  - Concurrent passkey removals cannot leave an Admin with none.
  - New `KEVENOS_CLIENT_IP_HEADER` makes sign-in limits count the visitor behind a reverse
    proxy. The event Compose file and the Vercel demo set it to `X-Forwarded-For`.

- Optional single sign-on with Google, Microsoft Entra ID (one tenant) and Authentik
  (OpenID Connect, code flow with PKCE). There is no self-registration: a provider account
  signs in only once it is linked, from Home or on a first sign-in through an email
  address an Admin saved and the provider vouches for. Admin can see and remove links.
  `KEVENOS_SSO_REQUIRED=1` turns off password and email-code sign-in for staff. Single
  sign-on never replaces the Admin passkey. See `docs/SSO.md`. New dependency: `joserfc`.

- Staff and judge passwords are now a fallback that only the person knows. Admin no
  longer chooses, generates, shows or emails them: creating a staff account gives an
  invite link, Reset becomes **Clear password**, and Show password is gone for staff.
  Staff choose or change their password on Home. Copies of staff passwords that older
  releases kept for Admin to show are deleted at startup (the passwords still work).
  Participant QR codes and passwords, the Guest password and the demo sign-ins are
  unchanged. See `docs/INVITES.md`.

- Name the first Admin with `KEVENOS_ADMIN_EMAIL` (and `KEVENOS_ADMIN_NAME`). Until an
  Admin has a passkey, each start prints a 30-minute setup link (emailed with a code
  when mail is configured) that leads to saving a passkey. Naming the first Admin turns
  the Admin passkey requirement on by default.
- Recover Admin access without losing data: set `KEVENOS_ADMIN_RECOVERY` to a new value
  and redeploy for a fresh setup link. Each value works once.
- In hosted mode with a named first Admin, the `KEVENOS_PASSWORD` owner sign-in stops
  working once setup is complete, and existing owner sessions end. Older installs and
  the public demo keep it. See `docs/ADMIN-SETUP.md`.

- Invite staff and judges with a one-time link from Admin > People and access. The
  link is emailed when mail is configured and the person has an address, and is
  otherwise shown for Admin to share. Accepting it signs the person in, and they can
  set their own password (stored only as a hash) and add a passkey.
- Sign in with an email code: the sign-in page sends a 6-digit code and a link, valid
  once for 10 minutes, with limits per address and per network address. Admin can set
  each person's email address and remove all of a person's passkeys.
- An email code or invite can add a passkey to an account that already has one (to
  replace a lost device), and the account's address is told. See `docs/INVITES.md`.

- Sign in with a passkey. People add, rename and remove passkeys on Home and use
  "Sign in with a passkey" on the sign-in page. Once an account has a passkey, only
  a passkey sign-in can change its passkeys. `KEVENOS_ADMIN_PASSKEY_REQUIRED=1`
  limits the Admin dashboard to passkey sessions. Hosted mode only; see
  `docs/PASSKEYS.md`. New dependency: `webauthn`.

- Send email through any SMTP provider: `KEVENOS_SMTP_TRANSPORT=smtp` with a
  host, port 587 or 2525 (STARTTLS required) or 465 (implicit TLS), and an
  optional login name. Certificates are always verified and the client always
  authenticates. The Unix-socket relay remains the default. See `docs/MAIL.md`.

- Require HTTPS for every device other than the computer running KevenOS.
  `KEVENOS_PUBLIC_URL` must be an `https://` address (plain `http://` only for
  localhost), hosted mode refuses to start without one, and a local kit without
  one answers only on localhost. Sign-in QR codes no longer use a private-network
  `http://` address. Venue setups are described in `docs/HTTPS.md`.
- Count sign-in attempts in the shared database so every instance of a hosted
  deployment applies the same limit.
- Add an email address to accounts (set by Admin through the accounts API) and
  shared storage for one-time sign-in challenges and linked sign-in identities,
  ahead of passkeys, email sign-in and SSO. Database schema 15.

- Fix a repeated Start on a running judge clock discarding the time already run.
- Fix sign-in QR codes pointing at a placeholder address when `KEVENOS_PUBLIC_URL`
  is unset: a local desk on a private network address now uses that address, and
  every other case is declined with instructions instead of issuing an unusable code.
- Fix intermittent failed requests under concurrent load by reading the shared
  workspace selection under the database lock.
- Fix device-alert setup guidance never appearing on iPhone.
- Fix garbled wording in the built-in judge feedback shown when AI is unavailable.
- Fix a malformed judge sheet causing a server error, and one malformed stored
  sheet breaking the Scoring Desk scores view. Invalid sheets and corrections
  are now refused with a message, and a correction for a sheet that no longer
  exists is reported as such.
- Report where an unexpected request failure happened in the server log, without
  request data or the error text, and stop announcing the release and Python
  version in the `Server` header.
- Fix `run.sh` building an image tagged 1.0.0; it now uses the packaged version,
  and the release check also covers `compose.event.yaml`.
- Fix emailed sign-in details pointing at a placeholder address when
  `KEVENOS_PUBLIC_URL` is unset or incomplete: sharing is declined with
  instructions and nothing is sent.
- Correct the agent guide: how to enable agent access, the HTTP API address and
  how to start the MCP server.
- Fix PostgreSQL and Supabase deployments becoming unresponsive after an admin
  email action: the connection lock is now released when a transaction is begun
  inside an open transaction block.
- Fix timestamps on PostgreSQL and Supabase being rounded to 128-second steps,
  which affected sign-in link expiry, rate limits and audit order. Existing
  databases are converted in place, one table at a time, when the new release
  starts; see `docs/DATABASES.md`.
- Fix the admin activity view failing on PostgreSQL and Supabase.
- Extend the PostgreSQL qualification to cover storage precision, column
  conversion, connection release and the activity view.

## 1.2.0 — 2026-11-19

- Improve cold-start asset delivery and reduce database work for public assets and health checks.
- Add a small-event self-hosted configuration with HTTPS and PostgreSQL. (#25)

## 1.1.1 — 2026-11-18

- Fix managed Vercel cold starts by avoiding global workspace and demo-access
  locks when the shared rehearsal state is already current, preventing the
  public site from stalling on an `initializing` response. (#23)

## 1.1.0 — 2026-11-18

- Add selectable SQLite, PostgreSQL and Supabase storage backends while keeping
  SQLite as the zero-configuration default.
- Keep Live and Rehearsal isolated in provider-neutral database schemas and
  persist editable content and history in the shared server database.
- Serialize schema setup, demo seeding and workspace changes across processes;
  add a two-process PostgreSQL qualification to CI.
- Stabilize scaled Vercel sessions and event context to prevent Safari reload
  loops caused by instance-local state.
- Add synthetic role-named demo passwords for Admin, Organizer, Scoring,
  Registration, Judge, Participant and Guest.

## 1.0.1 — 2026-11-18

- Upgrade the supported runtime baseline to Python 3.15 and Node.js 26 LTS.
- Upgrade the Nginx, React tooling, Remotion, TypeScript, esbuild, jsdom,
  HTTPX2 and Web Push dependency stack to current releases.
- Add CI type-checking, deterministic bundle verification and dependency audits
  for the live-display application.
- Add a Vercel container target for a branded, synthetic, disposable rehearsal
  environment with secret-to-file projection and platform-port handling.

## 1.0.0 — 2026-11-18

- First public KevenOS release.
- Rebrand the reusable event operations platform and synthetic demonstration data.
- Add the KevenOS visual identity, launch site and public CI workflow.
- Retain role-based access, rehearsal isolation, registration, participant tools,
  judging, live display, quiz, notification, API and MCP capabilities.
