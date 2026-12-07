# HTTPS is required

KevenOS only serves other devices over HTTPS. Passkeys work only in a secure
context, and sign-in links, QR codes and emailed details must never send people
to a plain-HTTP address on a shared network.

## The rule

- `KEVENOS_PUBLIC_URL` is the address people open. It must be a complete
  `https://` address, such as `https://event.example.com`. Plain `http://` is
  accepted only for `localhost`, `127.0.0.1` and `[::1]`, for development.
- The server refuses to start when `KEVENOS_PUBLIC_URL` is set to anything else.
- Hosted mode (`KEVENOS_HOSTED=1`) also refuses to start when it is unset.
- A local kit without an `https://` address answers only on the computer it runs
  on (`http://localhost:8080`). A request from another device gets HTTP 421 with
  instructions. When an `https://` address is set, a plain-HTTP page request from
  another device is redirected to it. This check reads the request's `Host`
  header: it steers browsers to HTTPS but is not a firewall, so do not publish
  a local kit's port to an untrusted network.
- In hosted mode, a request the proxy reports as plain HTTP
  (`X-Forwarded-Proto: http`) is redirected to the `https://` address.
- QR codes and emailed sign-in details always use `KEVENOS_PUBLIC_URL`. They are
  declined until it is set.

KevenOS itself speaks HTTP to the proxy in front of it. TLS is terminated by that
proxy (Caddy in [`compose.event.yaml`](../compose.event.yaml), or Vercel).

## Choosing a setup

| Setup | Needs internet at the venue | Certificate |
| --- | --- | --- |
| Hosted ([SELF-HOSTING.md](SELF-HOSTING.md) or [Vercel](VERCEL-DEMO.md)) | Yes | Automatic (Caddy or Vercel) |
| Venue machine behind a tunnel | Yes | Automatic (tunnel provider) |
| Venue machine with a DNS-validated certificate | Only to obtain or renew the certificate | Let's Encrypt via DNS-01 |

A private certificate authority or a self-signed certificate does not work for
an event: attendee phones do not trust it, and passkeys refuse untrusted
certificates.

### Venue machine behind a tunnel

Run KevenOS on the venue machine as usual and point a tunnel (for example
Cloudflare Tunnel) at `http://localhost:8080`. Set `KEVENOS_PUBLIC_URL` to the
tunnel's `https://` hostname and restart. Phones reach the event through the
internet, so the venue needs a reliable uplink.

### Venue machine with a DNS-validated certificate

For a venue network that should keep working if the uplink drops:

1. Choose a subdomain you control, for example `event.example.com`, and point
   its DNS record at the venue machine's private address (for example
   `192.168.1.20`). Give that machine a fixed address on the venue network.
2. Run Caddy on the venue machine with a DNS provider module and the DNS-01
   challenge, so it can obtain a certificate without being reachable from the
   internet. Proxy `event.example.com` to `localhost:8080`.
3. Set `KEVENOS_PUBLIC_URL=https://event.example.com` and restart KevenOS.
4. Before the event, open the address on a phone joined to the venue Wi-Fi and
   check that it loads without a certificate warning. Some routers block DNS
   answers that point at private addresses ("DNS rebinding protection"); allow
   the subdomain or use the router's local DNS for it.

Phones still need DNS to resolve the subdomain. If the venue may be fully
offline, serve the record from the venue router's local DNS.
