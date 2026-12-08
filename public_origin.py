"""The one public address KevenOS is reached at, and the HTTPS rule around it.

Every device other than the computer running KevenOS must use HTTPS: passkeys
only work in a secure context, and sign-in links and QR codes must never send
people to a plain-HTTP address on a shared network. Plain HTTP stays available
on the loopback interface for development and for the computer running a local
judging kit.
"""
import ipaddress
import os
import re
from urllib.parse import urlsplit

LOOPBACK_NAMES = frozenset({'localhost'})
HTTPS_REQUIRED = ('KEVENOS_PUBLIC_URL must be a complete https:// address, such as https://event.example.com. '
                  'Plain http:// is only accepted for localhost.')
HOSTED_NEEDS_ADDRESS = 'Hosted mode needs KEVENOS_PUBLIC_URL set to the https:// address people open.'
INSECURE_MESSAGE = ('KevenOS needs HTTPS on other devices. Open it on this computer at http://localhost, '
                    'or set KEVENOS_PUBLIC_URL to an https:// address served by a TLS proxy and use that address.')


def is_loopback(hostname):
    """True for localhost and loopback IP literals. Brackets around IPv6 are accepted."""
    name = (hostname or '').strip().lower().removeprefix('[').removesuffix(']')
    if name in LOOPBACK_NAMES:
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def host_name(host_header):
    """The hostname part of a Host header, without the port; '' when it cannot be read."""
    value = (host_header or '').strip()
    if not value or re.search(r'[\s/?#@\\]', value):
        return ''
    try:
        return (urlsplit('//' + value).hostname or '').lower()
    except ValueError:
        return ''


def validate(value):
    """Return the address without a trailing slash, or raise ValueError(HTTPS_REQUIRED)."""
    value = str(value or '').strip().rstrip('/')
    try:
        parts = urlsplit(value)
        usable = (parts.scheme in ('http', 'https') and bool(parts.hostname) and parts.port != 0
                  and not (parts.username or parts.password)
                  and not re.search(r'[\s?#]', value))
    except ValueError:          # an invalid port or bracketed host
        usable = False
    if not usable or (parts.scheme == 'http' and not is_loopback(parts.hostname)):
        raise ValueError(HTTPS_REQUIRED)
    return value


def configured(environment=None):
    """The validated KEVENOS_PUBLIC_URL, or '' when it is not set."""
    values = os.environ if environment is None else environment
    value = str(values.get('KEVENOS_PUBLIC_URL', '') or '').strip()
    return validate(value) if value else ''


def startup_check(hosted, environment=None):
    """Refuse to start with an unusable address. Raises RuntimeError with an operator-facing message."""
    try:
        address = configured(environment)
    except ValueError as error:
        raise RuntimeError(str(error)) from None
    if hosted and not address:
        raise RuntimeError(HOSTED_NEEDS_ADDRESS)
    return address


def request_allowed(host_header, hosted, environment=None):
    """Whether a plain request for this Host may be served.

    Hosted deployments sit behind a TLS proxy that startup_check has tied to an
    https:// address, so every Host is served. A local kit serves loopback only,
    plus the configured address when a TLS proxy forwards to it.
    """
    if hosted:
        return True
    name = host_name(host_header)
    if is_loopback(name):
        return True
    try:
        address = configured(environment)
    except ValueError:
        return False
    return bool(address) and name == (urlsplit(address).hostname or '').lower()
