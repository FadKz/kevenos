# Self-hosting a small event

The event Compose file runs three containers: Caddy terminates HTTPS and proxies
requests, KevenOS runs the application, and PostgreSQL holds the Live and
Rehearsal schemas. Only the proxy publishes ports. A starting VM size for 15
active users is 2 vCPU, 4 GB RAM and 20 GB SSD. This is a planning estimate,
not a measured capacity guarantee. The application and database share CPU;
leave headroom for the operating system and bursts.

## Configuration

The Compose file sets `KEVENOS_PUBLIC_URL` to `https://` plus `KEVENOS_DOMAIN`.
KevenOS refuses to start in hosted mode without an `https://` address; see
[HTTPS.md](HTTPS.md).

Point public DNS at the host and allow TCP ports 80 and 443 for Caddy's
certificate management. Supply these settings through your deployment secret
manager or environment, without committing them:

- `KEVENOS_DOMAIN`: the public hostname.
- `KEVENOS_DATABASE_URL`: PostgreSQL URL for user `kevenos`, database `kevenos`
  and host `db`; its password must match the database password file. URL-encode
  special characters in the password.
- `KEVENOS_DB_SECRET_PATH`: absolute path to a file containing the
  database password. PostgreSQL initializes it only on a new data volume;
  changing this file alone does not rotate an existing database password.
- `KEVENOS_SECRETS_PATH`: absolute directory containing readable secret files
  `KEVENOS_PASSWORD`, `KEVENOS_GUEST_PASSWORD`, `KEVENOS_VIEW_KEY` and
  `KEVENOS_SESSION_SECRET`. The app runs as a non-root user. With
  `KEVENOS_ADMIN_EMAIL` set, `KEVENOS_PASSWORD` stops working once Admin setup is complete.
- `KEVENOS_CLIENT_IP_HEADER`: the header your reverse proxy sets to the visitor's
  address, `X-Forwarded-For` or `X-Real-IP`. Sign-in limits (8 wrong tries a minute)
  count per address. Without this setting every visitor arrives from the proxy's address,
  so one person's mistakes slow everyone down. KevenOS reads the header only from
  private or loopback peers and uses its last entry, the one your proxy added. The
  event Compose file sets `X-Forwarded-For` for Caddy. Set it only when a proxy you
  control always sets that header. Behind Cloudflare, use `KEVENOS_TRUST_CF_HEADERS=1`
  instead.
- `KEVENOS_ADMIN_EMAIL` and `KEVENOS_ADMIN_NAME` (recommended): the first Admin, who
  gets a setup link in the log. `KEVENOS_ADMIN_RECOVERY` re-arms Admin access through a
  restart. See [ADMIN-SETUP.md](ADMIN-SETUP.md).

The application database URL is passed to its container environment. Restrict
host and Docker access accordingly. Caddy and PostgreSQL data use persistent
named volumes; the app's `/data` volume must also be preserved. Start with
`docker compose -f compose.event.yaml up -d --build` and inspect service health
and logs before opening the event. Optional integrations are off by default.
Use `/healthz` for process liveness and `/api/health` for database-aware
readiness. The latter returns HTTP 503 when the active database or event recovery
guard is unavailable.

## Sign-in

Set these up in order before the event:

1. **HTTPS address.** `KEVENOS_PUBLIC_URL` must be the `https://` address people
   open. Passkeys are tied to its hostname, so changing the domain later means
   everyone adds a new passkey (Admins through recovery). See [HTTPS.md](HTTPS.md).
2. **First Admin.** Set `KEVENOS_ADMIN_EMAIL` and start. Open the setup link from
   the log (and, with mail, enter the emailed code) and save a passkey. Admins always
   need a passkey from then on, and `KEVENOS_PASSWORD` stops working. Add a second
   passkey, or a second Admin, so one lost device cannot lock you out. See
   [ADMIN-SETUP.md](ADMIN-SETUP.md) and [PASSKEYS.md](PASSKEYS.md).
3. **Mail (optional).** With SMTP configured, invites and sign-in codes are emailed.
   Without it, Admin copies each invite link and passes it on, and email sign-in is
   not offered. See [MAIL.md](MAIL.md).
4. **Staff and judges.** Add each person in People and access and send an invite.
   They choose their own password when they accept and can add a passkey on Home.
   Admin never sees their password. See [INVITES.md](INVITES.md).
5. **Single sign-on (optional).** Google, Microsoft Entra ID or Authentik. See
   [SSO.md](SSO.md).
6. **Participants** keep signing in with their QR code and password, and the Guest
   password stays as it is.

Before the event, sign in once with each method you rely on, from a phone on the
venue network: an Admin passkey, an invite, an email code if mail is on, and SSO if
configured. Keep `KEVENOS_ADMIN_RECOVERY` in mind as the last resort; it needs only
access to the deployment settings.

## Recovery and qualification

This is a single-host deployment, not high availability. Take encrypted,
off-host PostgreSQL backups using `pg_dump` and retain relevant application
files and secret recovery material separately. Test `pg_restore` on a separate
database and verify both workspaces, sign-in, roster and scores. Keep the
previous application image for rollback, and check schema compatibility before
starting an older version. The rehearsal snapshot does not replace a backup.

Before event use, test a representative 15-user workload including concurrent
logins, score writes, quiz delivery and responses; inspect error rates, response
times, memory and database connections. Exercise a restart and backup restore.
If more than one KevenOS process shares the database, also run the two-process
sign-in qualification against a disposable database (see
[DATABASES.md](DATABASES.md)).
For a simple single-instance installation, the default Compose file uses SQLite
and a persistent volume instead; see [DATABASES.md](DATABASES.md).
