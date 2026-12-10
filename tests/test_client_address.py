"""Which address sign-in limits count: the connection, or the header a trusted proxy sets."""
import email.message
import os
import unittest
from unittest.mock import patch

import event_access


class Handler:
    def __init__(self, peer, **headers):
        self.client_address = (peer, 1000)
        self.headers = email.message.Message()
        for name, value in headers.items():
            for item in value if isinstance(value, list) else [value]:
                self.headers[name.replace('_', '-')] = item


def address(handler, **env):
    with patch.dict(os.environ, {'KEVENOS_CLIENT_IP_HEADER': '', 'KEVENOS_TRUST_CF_HEADERS': '', **env}):
        return event_access.client_location(None, handler)[0]


class ClientAddress(unittest.TestCase):
    def test_the_header_is_ignored_unless_configured(self):
        self.assertEqual(address(Handler('10.0.0.5', X_Forwarded_For='198.51.100.7')), '10.0.0.5')

    def test_the_last_forwarded_entry_is_used_behind_a_private_proxy(self):
        handler = Handler('10.0.0.5', X_Forwarded_For='203.0.113.1, 198.51.100.7')
        self.assertEqual(address(handler, KEVENOS_CLIENT_IP_HEADER='x-forwarded-for'), '198.51.100.7')
        # Several header lines read as one list, so a spoofed first line cannot win.
        handler = Handler('10.0.0.5', X_Forwarded_For=['203.0.113.1', '198.51.100.8'])
        self.assertEqual(address(handler, KEVENOS_CLIENT_IP_HEADER='X-Forwarded-For'), '198.51.100.8')
        self.assertEqual(address(Handler('127.0.0.1', X_Real_IP='198.51.100.9'), KEVENOS_CLIENT_IP_HEADER='X-Real-IP'), '198.51.100.9')

    def test_a_public_peer_or_a_bad_value_keeps_the_connection_address(self):
        self.assertEqual(address(Handler('9.9.9.9', X_Forwarded_For='198.51.100.7'),
                                 KEVENOS_CLIENT_IP_HEADER='X-Forwarded-For'), '9.9.9.9')
        self.assertEqual(address(Handler('10.0.0.5', X_Forwarded_For='not-an-address'),
                                 KEVENOS_CLIENT_IP_HEADER='X-Forwarded-For'), '10.0.0.5')
        self.assertEqual(address(Handler('10.0.0.5', X_Forwarded_For='198.51.100.7'),
                                 KEVENOS_CLIENT_IP_HEADER='Forwarded'), '10.0.0.5')


if __name__ == '__main__':
    unittest.main()
