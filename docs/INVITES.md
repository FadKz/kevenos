# Invites and email sign-in

Hosted events (`KEVENOS_HOSTED=1`) with an `https://` `KEVENOS_PUBLIC_URL` offer two
one-time ways in, next to passwords and passkeys.

## Invite links (staff and judges)

In **Admin > People and access**, open a person with a staff or judge role and press
**Create invite link**.

- With mail configured (see `docs/MAIL.md`) and an email address saved on the person,
  the invite is emailed. Otherwise, or if sending fails, Admin sees the link with a
  copy button to pass on privately.
- The link works once, for 3 days. A new invite replaces the previous one.
- The link opens `/welcome`. Nothing happens until the person presses **Continue**,
  because mail scanners open links on their own. The secret is in the URL fragment,
  so it is not sent to the server when the page loads and never reaches access logs.
- Accepting signs the person in and opens Home, where they can add a passkey. They
  can also set their own password (12 or more characters) as a fallback. A password
  set this way is stored only as a hash (Admin cannot reveal it), replaces their
  previous password and signs out their other sessions. If the chosen password is
  refused, the invite is used up and Admin sends a new one.
- An Admin who already has a passkey can only be invited by email, so the inviting
  Admin never holds a sign-in link for another Admin's account. For the same reason, an
  invite or email code pending for an account stops working when the account gains the
  Admin role, and when its Admin saves a passkey.
- Participants keep using their QR code and password. Guest access cannot be invited.

## Staff passwords

Staff and judges choose their own password; Admin never chooses, sees or emails it.

- **Admin > People and access > Staff accounts** creates the account and shows an
  invite link (or emails it). **Invite** makes a new link for an existing person.
- **Clear password** replaces the person's password with one nobody knows and signs
  them out everywhere. Their passkeys keep working; otherwise they sign in with an
  invite or an email code and choose a new password.
- On Home, staff can choose or change their password (12 to 128 characters). A sign-in
  with a password must give the current one; a passkey, invite or email-code sign-in
  need not. Saving signs out their other devices. A password that belongs to another
  account is refused and signs the person out, so it cannot be used to test passwords.
- A password is never enough for the Admin dashboard when the Admin passkey
  requirement is on.
- Choosing a password ends any unused invite link or email code for that person.
  An invite link that Admin keeps instead of passing on still signs in once, and the
  audit log records who created it.
- Giving a staff role to a participant account replaces the participant password
  (which Admin issued) with one nobody knows.
- Local kits (`KEVENOS_HOSTED=0`, loopback only) have no invites, so Admin still
  issues and can show staff passwords there.
- On upgrade, the copies of staff passwords that older releases kept so Admin could
  show them are deleted at startup. Existing staff passwords keep working.
- Participant passwords (and their QR codes), the shared Guest password and the
  public demo sign-ins work as before. The agent commands that email passwords
  (`credentials.issue`, `credentials.reset`) now only handle participant passwords.

## Email sign-in

When mail is configured, the sign-in page offers **Email me a code**.

- The email holds a 6-digit code and a link with the same code. Both work once, for
  10 minutes. Five wrong codes end that request.
- The page answers the same way whether or not the address belongs to an account,
  and the email is sent after answering, so the address cannot be tested.
- Limits: 3 requests per address and 20 per network address in 15 minutes, plus the
  shared sign-in attempt limit and the mail limits (100 a day, 10 a minute).
- Email addresses are set per person in Admin. One address belongs to one account.

## Passkeys and Admin

Sessions from an invite or an email code count like password sessions:

- With `KEVENOS_ADMIN_PASSKEY_REQUIRED=1` they do not open the Admin dashboard. Adding a
  passkey from such a session upgrades it.
- Unlike a password, they can add a passkey even when the account already has one. This
  is how a person replaces a lost device. When that happens, the account's email address
  receives a notice.
- Accounts with the Admin role are the exception: once they have a passkey, an email
  code or invite cannot add another, so access to an Admin's mailbox is not enough to
  open Admin. Another Admin uses **Remove all passkeys**, then the person signs in and
  adds a new one.
- System mail shares the mail limits with Admin messages (100 a day), and the
  per-address limit can delay a person's email sign-in by up to 15 minutes.

Invite and sign-in emails appear in Admin's delivery history with the sender
`system`. Their content (codes and links) is never stored.
