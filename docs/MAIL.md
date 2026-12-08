# Email

Email is optional. Without it, KevenOS works normally and Admins share access by
hand. With it, Admins can email sign-in details and messages from the
Notifications page; later releases also use it for invites and sign-in links.

Mail is off unless `KEVENOS_SMTP_ENABLED=1`, the SMTP password secret file
exists and the transport settings below are complete. Anything missing or unsafe
leaves mail off; nothing falls back to plain text.

## Settings

| Setting | Meaning |
| --- | --- |
| `KEVENOS_SMTP_ENABLED` | `1` turns mail on. |
| `KEVENOS_SMTP_TRANSPORT` | `smtp` for a direct provider connection, or `relay` (the default) for the Unix-socket relay. |
| `KEVENOS_SMTP_HOST` | The provider's SMTP hostname, such as `smtp.provider.example`. No scheme or port. |
| `KEVENOS_SMTP_PORT` | `587` or `2525` (STARTTLS, required) or `465` (TLS from the start). Default `587`. Port 25 is not accepted. |
| `KEVENOS_SMTP_USERNAME` | The SMTP login. Defaults to the sender address. Some providers use a fixed name such as `apikey`. |
| `KEVENOS_SMTP_PASSWORD` | A secret **file** in `KEVENOS_SECRETS_DIR` holding the SMTP password or API key. |
| `KEVENOS_MAIL_SENDER` | The From address. The provider must allow it. |
| `KEVENOS_MAIL_HELO` | The name KevenOS announces to the server, usually the event hostname. |
| `KEVENOS_MAIL_ID_DOMAIN` | The domain used in Message-ID headers, usually the sender's domain. |

KevenOS always verifies the server certificate and hostname, always upgrades to
TLS before sending the password, and always logs in. A server that does not offer
STARTTLS on 587 or 2525 is refused.

Use **Check connection** on the Admin Notifications page to confirm the settings
before relying on them, then send yourself a message from the same page.

## Relay transport

`relay` keeps the original setup: a sidecar exposes `/run/notifications/smtp.sock`
and KevenOS speaks SMTP with STARTTLS through it to the provider named in
`KEVENOS_SMTP_HOST`, on port 587. Use it when the app container has no outbound
network access.

## Delivery

- Set up SPF, DKIM and DMARC for the sender's domain with your provider, or
  messages land in spam.
- Each send finishes inside the Admin's request; there is no background queue
  and no automatic retry. Delivery history shows sent, failed and uncertain
  messages.
- Sending is limited to 100 messages a day and 10 a minute, and is disabled in
  Rehearsal.

## Vercel

Vercel blocks outbound port 25 only, so 587, 2525 and 465 work from a Vercel
container. The public demo (`tools/vercel_entrypoint.py`) always keeps mail off.
