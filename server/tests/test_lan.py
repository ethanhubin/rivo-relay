from contextlib import closing
import hashlib
import http.client
import ipaddress
import json
import ssl
import unittest
from unittest.mock import Mock, patch

from relay_test_support.http import RelayHTTPFixture
from rivo_relay.api import Handler
from rivo_relay.lan import LanHttpServer, LanListener, listener_identity


class LanTests(RelayHTTPFixture, unittest.TestCase):
    def test_shared_https_listener_uses_persistent_identity_and_existing_pairing(self):
        loopback = ipaddress.IPv4Address('127.0.0.1')
        subnet = ipaddress.IPv4Network('127.0.0.0/8')
        with patch('rivo_relay.lan.PRIVATE_LANS', (subnet,)), \
                patch('rivo_relay.lan.local_interfaces', return_value={loopback: subnet}), \
                patch('rivo_relay.lan.Zeroconf'):
            lan = LanListener(self.app, Handler)
            try:
                self.app.lan_certificate_pin = lan.pin
                self.assertEqual(lan.pin, self.request('GET', '/v1/node', token=self.token)[1]['lanCertificatePin'])
                pem = self.config.workspace / 'data' / 'lan-identity.pem'
                self.assertEqual(lan.pin, listener_identity(pem, lan.name + '.local')[1])
                context = ssl.create_default_context(cafile=str(pem))
                context.check_hostname = False  # The client authenticates the exact leaf pin for the discovered address.
                with closing(http.client.HTTPSConnection('127.0.0.1', lan.server.server_port,
                                                         context=context, timeout=2)) as connection:
                    connection.connect()
                    self.assertEqual(lan.pin, hashlib.sha256(connection.sock.getpeercert(binary_form=True)).hexdigest())
                    connection.request('GET', '/v1/node')
                    self.assertEqual(401, connection.getresponse().status)
                with closing(http.client.HTTPSConnection('127.0.0.1', lan.server.server_port,
                                                         context=context, timeout=2)) as connection:
                    connection.request('GET', '/v1/node', headers={'Authorization': f'Bearer {self.token}'})
                    response = connection.getresponse()
                    self.assertEqual(200, response.status)
                    self.assertEqual(self.config.node_id, json.load(response)['id'])
            finally:
                lan.close()
        self.assertEqual(200, self.request('GET', '/v1/node', token=self.token)[0])

    def test_listener_limits_clients_to_the_receiving_private_subnet(self):
        server = object.__new__(LanHttpServer)
        server.interfaces = {ipaddress.IPv4Address('192.168.1.10'): ipaddress.IPv4Network('192.168.1.0/24')}
        request = Mock()
        request.getsockname.return_value = ('192.168.1.10', 4567)
        self.assertTrue(server.verify_request(request, ('192.168.1.90', 1000)))
        self.assertFalse(server.verify_request(request, ('192.168.2.90', 1000)))
        request.getsockname.return_value = ('203.0.113.10', 4567)
        self.assertFalse(server.verify_request(request, ('192.168.1.90', 1000)))
