#!/usr/bin/env python3
"""Qualify sign-in across two KevenOS processes that share one PostgreSQL database.

A hosted deployment can answer each request from a different instance, so every
step below starts on one process and finishes on the other:

- first Admin bootstrap: two simultaneous starts issue exactly one setup link;
- the setup code, passkey registration and passkey sign-in ceremonies;
- single use: a replayed ceremony, setup link, invite or email code is refused;
- email code attempts and the per-address sign-in limit are counted in one place;
- recovery re-arm (KEVENOS_ADMIN_RECOVERY): one link per new value, none for a
  value already used, and no data lost.

Mail is captured by tools/qualify_auth_child.py. Run with
KEVENOS_TEST_DATABASE_URL (and optionally KEVENOS_TEST_SCHEMA_PREFIX).
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import struct
import subprocess
import sys
import tempfile
import time

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


ROOT = Path(__file__).resolve().parents[1]
HOST = "event.qualify.test"
ORIGIN = "https://" + HOST
OWNER = "owner@qualify.test"
STAFF = "staff@qualify.test"
OWNER_PASSWORD = "synthetic-owner-password"


class Failed(RuntimeError):
    pass


def check(condition, message, detail=None):
    if not condition:
        raise Failed(message + ("" if detail is None else ": " + repr(detail)[:600]))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Authenticator:
    """One discoverable ES256 credential with 'none' attestation."""

    def __init__(self):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = secrets.token_bytes(32)
        self.count = 0
        self.user_handle = None

    def _client_data(self, kind, challenge):
        return json.dumps({"type": kind, "challenge": challenge, "origin": ORIGIN, "crossOrigin": False}).encode()

    def create(self, options):
        self.user_handle = options["user"]["id"]
        numbers = self.key.public_key().public_numbers()
        cose = cbor2.dumps({1: 2, 3: -7, -1: 1, -2: numbers.x.to_bytes(32, "big"), -3: numbers.y.to_bytes(32, "big")})
        auth_data = (hashlib.sha256(options["rp"]["id"].encode()).digest() + bytes([0x45]) + struct.pack(">I", 0) +
                     bytes(16) + struct.pack(">H", len(self.credential_id)) + self.credential_id + cose)
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id), "type": "public-key",
                "response": {"clientDataJSON": b64(self._client_data("webauthn.create", options["challenge"])),
                             "attestationObject": b64(attestation), "transports": ["internal"]},
                "clientExtensionResults": {}}

    def get(self, options):
        self.count += 1
        auth_data = hashlib.sha256(options["rpId"].encode()).digest() + bytes([0x05]) + struct.pack(">I", self.count)
        client_data = self._client_data("webauthn.get", options["challenge"])
        signature = self.key.sign(auth_data + hashlib.sha256(client_data).digest(), ec.ECDSA(hashes.SHA256()))
        return {"id": b64(self.credential_id), "rawId": b64(self.credential_id), "type": "public-key",
                "response": {"clientDataJSON": b64(client_data), "authenticatorData": b64(auth_data),
                             "signature": b64(signature), "userHandle": self.user_handle},
                "clientExtensionResults": {}}


class Instance:
    def __init__(self, name, folder, environment):
        self.name = name
        self.port = free_port()
        self.log_path = Path(folder) / ("server-%s.log" % name)
        self.environment = dict(environment, KEVENOS_PORT=str(self.port), KEVENOS_DATA=str(Path(folder) / ("data-" + name)))
        self.process = None
        self.context = ""

    def start(self, extra=None):
        self.log_path.write_text("")
        log = self.log_path.open("a")
        self.process = subprocess.Popen([sys.executable, str(ROOT / "tools" / "qualify_auth_child.py")], cwd=ROOT,
                                        env=dict(self.environment, **(extra or {})), stdout=log, stderr=subprocess.STDOUT)
        log.close()

    def wait(self):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if self.process.poll() is not None:
                raise Failed("%s exited during start:\n%s" % (self.name, self.log()))
            if "Startup services" in self.log():  # stderr, flushed; printed once start-up is done
                status, _, headers = self.raw("GET", "/api/access/me")
                if status == 200 and headers.get("x-event-context"):
                    self.context = headers["x-event-context"]
                    return
            time.sleep(0.2)
        raise Failed("%s did not become ready:\n%s" % (self.name, self.log()))

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()

    def log(self):
        return self.log_path.read_text(errors="replace") if self.log_path.exists() else ""

    def raw(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        payload = json.dumps(body).encode() if body is not None else None
        sent = {"Host": HOST, "Origin": ORIGIN}
        if payload is not None:
            sent["Content-Type"] = "application/json"
        sent.update(headers or {})
        connection.request(method, path, body=payload, headers=sent)
        response = connection.getresponse()
        data = response.read()
        received = {}
        for key, value in response.getheaders():
            received.setdefault(key.lower(), []).append(value)
        connection.close()
        try:
            result = json.loads(data) if data else {}
        except json.JSONDecodeError:
            result = {"raw": data[:200].decode(errors="replace")}
        flat = {k: v[0] for k, v in received.items()}
        flat["set-cookie"] = received.get("set-cookie", [])
        return response.status, result, flat

    def call(self, method, path, body=None, cookie="", ip="", dashboard=""):
        """One request as a browser would send it. Returns (status, json, pp_access cookie or '')."""
        headers = {}
        if ip:
            headers["X-Forwarded-For"] = "192.0.2.250, " + ip
        if cookie:
            headers["Cookie"] = cookie
        if dashboard:
            headers["X-Dashboard"] = dashboard
        if method == "POST":
            headers["X-Event-Context"] = self.context
            if cookie:
                _, me, _ = self.raw("GET", "/api/access/me", headers={k: v for k, v in headers.items() if k != "X-Event-Context"})
                headers["X-Access-Context"] = me.get("context", "")
        status, result, received = self.raw(method, path, body, headers)
        session = next((c.split(";", 1)[0] for c in received["set-cookie"] if c.startswith("pp_access=")), "")
        return status, result, session


class Outbox:
    def __init__(self, path: Path):
        self.path = path
        self.path.write_text("")

    def messages(self):
        return [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]

    def wait_for(self, count, to, subject_part):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            found = [m for m in self.messages() if m["to"] == to and subject_part in m["subject"]]
            if len(found) >= count:
                return found
            time.sleep(0.1)
        raise Failed("expected %d message(s) to %s about %r" % (count, to, subject_part), self.messages())


def secret_from(text, kind):
    match = re.search(r"/welcome#" + kind + r"=([A-Za-z0-9_-]{43})(?:\.(\d{6}))?", text)
    check(match, "no %s link in message" % kind, text)
    return match.group(1)


def code_from(text):
    match = re.search(r"code(?: is)?:? (\d{6})", text)
    check(match, "no code in message", text)
    return match.group(1)


def add_passkey(first, second, cookie, device, ip):
    """Start registration on one process and finish it on the other; the ceremony then works no more."""
    status, start, _ = first.call("POST", "/api/access/passkeys/register/options", {}, cookie, ip)
    check(status == 200, "passkey registration options failed on " + first.name, start)
    body = {"ceremony": start["ceremony"], "credential": device.create(start["publicKey"]), "label": "Qualification key"}
    status, saved, _ = second.call("POST", "/api/access/passkeys/register", body, cookie, ip)
    check(status == 200, "passkey registration started on %s did not finish on %s" % (first.name, second.name), saved)
    status, replay, _ = first.call("POST", "/api/access/passkeys/register", body, cookie, ip)
    check(status != 200, "a passkey registration ceremony worked twice", replay)


def passkey_sign_in(first, second, device, ip):
    status, start, _ = first.call("POST", "/api/access/passkeys/login/options", {}, ip=ip)
    check(status == 200, "passkey sign-in options failed on " + first.name, start)
    body = {"ceremony": start["ceremony"], "credential": device.get(start["publicKey"])}
    status, me, cookie = second.call("POST", "/api/access/passkeys/login", body, ip=ip)
    check(status == 200 and cookie and me.get("assurance") == "passkey",
          "passkey sign-in started on %s did not finish on %s" % (first.name, second.name), me)
    status, replay, _ = first.call("POST", "/api/access/passkeys/login", body, ip=ip)
    check(status != 200, "a passkey sign-in ceremony worked twice", replay)
    return cookie


def setup_session(a, b, token, code, ip):
    """Peek on A, a wrong code on B, the right code on A. Returns the setup session cookie."""
    status, peek, _ = a.call("POST", "/api/access/setup/peek", {"token": token}, ip=ip)
    check(status == 200 and peek.get("code_required") is True, "setup link peek failed", peek)
    wrong = "%06d" % ((int(code) + 1) % 1000000)
    status, refused, _ = b.call("POST", "/api/access/setup/start", {"token": token, "code": wrong}, ip=ip)
    check(status == 403, "a wrong setup code was accepted", refused)
    status, me, cookie = a.call("POST", "/api/access/setup/start", {"token": token, "code": code}, ip=ip)
    check(status == 200 and cookie and me.get("assurance") == "setup", "setup sign-in failed", me)
    status, _, _ = b.call("GET", "/api/admin/accounts", cookie=cookie, dashboard="admin")
    check(status == 403, "a setup session opened the Admin dashboard before a passkey was saved", status)
    return cookie


def setup_lines(instances, kind):
    return [line for i in instances for line in i.log().splitlines() if "KevenOS admin setup: " + kind in line]


def run(a, b, outbox, extra_start):
    both = (a, b)

    def restart(extra):
        for instance in both:
            instance.stop()
        for instance in both:
            instance.start(dict(extra_start, **extra))
        for instance in both:
            instance.wait()

    # 1. Two simultaneous first starts issue one setup link.
    restart({})
    issued = setup_lines(both, "first Admin setup")
    check(len(issued) == 1, "two starts must issue exactly one setup link", issued)
    check(len(setup_lines(both, "a setup link for")) == 1, "the other start must reuse the valid link")
    mail = outbox.wait_for(1, OWNER, "Set up your KevenOS Admin passkey")
    check(len(mail) == 1, "exactly one setup email", mail)
    token, code = secret_from(mail[0]["body"], "setup"), code_from(mail[0]["body"])
    check(code not in issued[0], "the setup code must not be in the server log")
    status, owner, _ = b.call("POST", "/api/access/login", {"password": OWNER_PASSWORD}, ip="198.51.100.1")
    check(status == 200, "the owner password works until setup is complete", owner)

    # 2. Setup code and passkey ceremonies across instances.
    cookie = setup_session(a, b, token, code, "198.51.100.2")
    owner_key = Authenticator()
    add_passkey(a, b, cookie, owner_key, "198.51.100.2")
    status, _, _ = a.call("POST", "/api/access/setup/start", {"token": token, "code": code}, ip="198.51.100.3")
    check(status == 403, "a setup link worked after its passkey was saved", status)
    for instance in both:
        status, refused, _ = instance.call("POST", "/api/access/login", {"password": OWNER_PASSWORD}, ip="198.51.100.4")
        check(status == 403, "the owner password must stop working on %s once setup is complete" % instance.name, refused)
    admin = passkey_sign_in(b, a, owner_key, "198.51.100.5")
    status, accounts, _ = b.call("GET", "/api/admin/accounts", cookie=admin, dashboard="admin")
    check(status == 200, "an Admin passkey session from %s must open Admin on %s" % (a.name, b.name), accounts)

    # 3. An emailed invite, accepted on the other instance, works once.
    status, created, _ = a.call("POST", "/api/admin/credentials",
                                {"action": "create", "role": "desk", "label": "Qualification staff"}, admin, dashboard="admin")
    check(status == 200, "Admin could not create a staff account", created)
    aid = created["credential"]["id"]
    status, roles, _ = b.call("POST", "/api/admin/accounts", {"action": "roles", "id": aid, "revision": 1,
                              "reason": "Qualification", "grants": [{"role": "organizer"}]}, admin, dashboard="admin")
    check(status == 200, "Admin could not grant a role", roles)
    status, saved, _ = a.call("POST", "/api/admin/accounts", {"action": "email", "id": aid, "revision": roles["revision"],
                              "reason": "Qualification", "email": STAFF}, admin, dashboard="admin")
    check(status == 200, "Admin could not save an email address", saved)
    status, invite, _ = b.call("POST", "/api/admin/accounts/invite", {"id": aid, "send": True}, admin, dashboard="admin")
    check(status == 200 and invite.get("emailed") == STAFF, "the invite was not emailed", invite)
    invite_token = secret_from(outbox.wait_for(1, STAFF, "invite")[-1]["body"], "invite")
    status, peek, _ = a.call("POST", "/api/access/invite/peek", {"token": invite_token}, ip="198.51.100.6")
    check(status == 200, "invite peek failed", peek)
    status, me, staff = b.call("POST", "/api/access/invite/accept", {"token": invite_token}, ip="198.51.100.6")
    check(status == 200 and staff and me.get("assurance") == "invite", "invite accept failed", me)
    status, replay, _ = a.call("POST", "/api/access/invite/accept", {"token": invite_token}, ip="198.51.100.6")
    check(status == 403, "an invite worked twice", replay)

    # 4. Email codes: wrong answers on both instances share one attempt count.
    def email_flow(first, ip):
        before = len(outbox.wait_for(0, STAFF, "sign-in code"))
        status, started, _ = first.call("POST", "/api/access/email/start", {"email": STAFF}, ip=ip)
        check(status == 200 and started.get("flow"), "email sign-in start failed on " + first.name, started)
        message = outbox.wait_for(before + 1, STAFF, "sign-in code")[-1]["body"]
        return started["flow"], code_from(message)

    flow, code = email_flow(a, "198.51.100.7")
    wrong = "%06d" % ((int(code) + 1) % 1000000)
    for index in range(5):
        instance = both[index % 2]
        status, refused, _ = instance.call("POST", "/api/access/email/verify", {"flow": flow, "code": wrong},
                                           ip="198.51.100.%d" % (20 + index))
        check(status == 403, "a wrong email code was accepted", refused)
    status, refused, _ = b.call("POST", "/api/access/email/verify", {"flow": flow, "code": code}, ip="198.51.100.30")
    check(status == 403, "five wrong codes split across instances must use up the code", refused)
    flow, code = email_flow(b, "198.51.100.8")
    status, me, signed = a.call("POST", "/api/access/email/verify", {"flow": flow, "code": code}, ip="198.51.100.31")
    check(status == 200 and signed and me.get("assurance") == "email", "an email code from %s failed on %s" % (b.name, a.name), me)
    status, replay, _ = b.call("POST", "/api/access/email/verify", {"flow": flow, "code": code}, ip="198.51.100.32")
    check(status == 403, "an email code worked twice", replay)

    # 5. The wrong-password limit for one address is shared by both instances.
    statuses = [both[i % 2].call("POST", "/api/access/login", {"password": "wrong-%d" % i}, ip="203.0.113.9")[0]
                for i in range(10)]
    check(429 in statuses, "eight wrong passwords from one address across instances must be throttled", statuses)

    # 6. Recovery re-arm: one link per new value, nothing lost.
    recovery = secrets.token_urlsafe(24)
    restart({"KEVENOS_ADMIN_RECOVERY": recovery})
    issued = setup_lines(both, "Admin recovery")
    check(len(issued) == 1, "a new recovery value must issue exactly one link", issued)
    mail = outbox.wait_for(2, OWNER, "Set up your KevenOS Admin passkey")
    check(len(mail) == 2, "exactly one recovery email", mail)
    cookie = setup_session(b, a, secret_from(mail[-1]["body"], "setup"), code_from(mail[-1]["body"]), "198.51.100.40")
    add_passkey(b, a, cookie, Authenticator(), "198.51.100.40")
    restart({"KEVENOS_ADMIN_RECOVERY": recovery})
    check(not setup_lines(both, "Admin recovery"), "a recovery value that was already used must do nothing",
          setup_lines(both, "Admin recovery"))
    check(len(outbox.wait_for(2, OWNER, "Set up")) == 2, "no further setup email after a used recovery value")
    admin = passkey_sign_in(a, b, owner_key, "198.51.100.41")
    status, accounts, _ = a.call("GET", "/api/admin/accounts", cookie=admin, dashboard="admin")
    check(status == 200 and any(row.get("email") == STAFF for row in accounts.get("accounts", [])),
          "the original passkey and the staff account must survive recovery", accounts)


def main() -> int:
    database_url = os.environ.get("KEVENOS_TEST_DATABASE_URL", "")
    if not database_url:
        print("KEVENOS_TEST_DATABASE_URL is required.", file=sys.stderr)
        return 2
    prefix = os.environ.get("KEVENOS_TEST_SCHEMA_PREFIX", "kevenos_ci") + "_auth_" + secrets.token_hex(4)
    with tempfile.TemporaryDirectory(prefix="kevenos-auth-qualification-") as folder:
        secret_dir = Path(folder) / "secrets"
        secret_dir.mkdir(mode=0o700)
        for name, value in (("KEVENOS_PASSWORD", OWNER_PASSWORD), ("KEVENOS_GUEST_PASSWORD", "synthetic-guest-password"),
                            ("KEVENOS_VIEW_KEY", "synthetic-view-key"),
                            ("KEVENOS_SESSION_SECRET", "synthetic-auth-qualification-session-secret")):
            (secret_dir / name).write_text(value)
        outbox = Outbox(Path(folder) / "outbox.jsonl")
        environment = {key: value for key, value in os.environ.items() if not key.startswith("KEVENOS_")}
        environment.update({
            "KEVENOS_HOSTED": "1",
            "KEVENOS_DB_BACKEND": os.environ.get("KEVENOS_TEST_DB_BACKEND", "postgres"),
            "KEVENOS_DATABASE_URL": database_url,
            "KEVENOS_DB_SCHEMA_PREFIX": prefix,
            "KEVENOS_SECRETS_DIR": str(secret_dir),
            "KEVENOS_PUBLIC_URL": ORIGIN,
            "KEVENOS_ADMIN_EMAIL": OWNER,
            "KEVENOS_ADMIN_NAME": "Qualification Owner",
            "KEVENOS_CLIENT_IP_HEADER": "X-Forwarded-For",
            "KEVENOS_GATEWAY_ENABLED": "0",
            "KEVENOS_ASSISTANT_ENABLED": "0",
            "KEVENOS_PUSH_ENABLED": "0",
            "KEVENOS_QUALIFY_OUTBOX": str(outbox.path),
            "PYTHONUNBUFFERED": "1",
            "TZ": "UTC",
        })
        a, b = Instance("A", folder, environment), Instance("B", folder, environment)
        try:
            run(a, b, outbox, {})
        except Failed as error:
            print("Auth qualification failed: %s" % error, file=sys.stderr)
            for instance in (a, b):
                print("---- %s log ----\n%s" % (instance.name, instance.log()[-6000:]), file=sys.stderr)
            return 1
        finally:
            for instance in (a, b):
                with contextlib.suppress(Exception):
                    instance.stop()
    print("Auth qualification passed: one bootstrap link from two starts, setup code, passkey registration and sign-in, "
          "invites, email codes and shared limits across instances, and recovery re-arm without data loss.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
