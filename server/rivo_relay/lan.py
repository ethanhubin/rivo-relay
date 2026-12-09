"""Advertise a separate, authenticated HTTPS listener on directly connected IPv4 LANs."""
from __future__ import annotations

import datetime as dt
import ipaddress
import os
import ssl
import tempfile
import threading

import ifaddr
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from zeroconf import IPVersion, ServiceInfo, Zeroconf

from .http_server import BoundedHTTPServer
from .observability import event

SERVICE_TYPE = '_rivo-relay._tcp.local.'
PRIVATE_LANS = tuple(ipaddress.ip_network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


def local_interfaces() -> dict[ipaddress.IPv4Address, ipaddress.IPv4Network]:
    interfaces = {}
    for adapter in ifaddr.get_adapters():
        for ip in adapter.ips:
            if not ip.is_IPv4:
                continue
            interface = ipaddress.IPv4Interface((ip.ip, ip.network_prefix))
            if any(interface.ip in lan for lan in PRIVATE_LANS):
                interfaces[interface.ip] = interface.network
    return interfaces


def listener_identity(path, name):
    if not path.exists():
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
        certificate = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                       .public_key(key.public_key()).serial_number(x509.random_serial_number())
                       .not_valid_before(now - dt.timedelta(days=1)).not_valid_after(now + dt.timedelta(days=3650))
                       .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
                       .sign(key, hashes.SHA256()))
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
                temporary = output.name
                output.write(certificate.public_bytes(serialization.Encoding.PEM))
                output.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
            os.replace(temporary, path)
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)
    identity = path.read_bytes()
    certificate = x509.load_pem_x509_certificate(identity)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.minimum_version = ssl.TLSVersion.TLSv1_2
    tls.load_cert_chain(path)
    return tls, certificate.fingerprint(hashes.SHA256()).hex()


class LanHttpServer(BoundedHTTPServer):
    interfaces = {}

    def verify_request(self, request, client_address):
        local_address = ipaddress.IPv4Address(request.getsockname()[0])
        subnet = self.interfaces.get(local_address)
        peer = ipaddress.IPv4Address(client_address[0])
        return subnet is not None and peer in subnet and any(peer in lan for lan in PRIVATE_LANS)


class LanListener:
    def __init__(self, app, handler):
        self.name = f'rivo-{app.config.node_id}'
        tls, self.pin = listener_identity(app.config.workspace / 'data' / 'lan-identity.pem', self.name + '.local')
        self.server = LanHttpServer(('0.0.0.0', 0), handler, app=app, tls_context=tls, close_events=False)
        self.stop = threading.Event()
        self.http = threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': .2}, daemon=True)
        self.discovery = threading.Thread(target=self.advertise, daemon=True)
        self.http.start()
        self.discovery.start()

    def advertise(self):
        discovery = None
        advertised = None
        try:
            while not self.stop.is_set():
                try:
                    interfaces = local_interfaces()
                    self.server.interfaces = interfaces
                    addresses = sorted(interfaces)
                    if addresses != advertised:
                        if discovery is not None:
                            discovery.close()
                            discovery = None
                        if addresses:
                            discovery = Zeroconf(interfaces=[str(address) for address in addresses], ip_version=IPVersion.V4Only)
                            service = ServiceInfo(SERVICE_TYPE, f'{self.name}.{SERVICE_TYPE}',
                                                  addresses=[address.packed for address in addresses],
                                                  properties={'ipv4': ','.join(map(str, addresses[:12]))},
                                                  port=self.server.server_port, server=self.name + '.local.')
                            discovery.register_service(service)
                        advertised = addresses
                except Exception as error:
                    # Discovery failure must leave other transports available.
                    event('lan_discovery_unavailable', reason=type(error).__name__)
                    if discovery is not None:
                        discovery.close()
                        discovery = None
                    advertised = None
                self.stop.wait(5 if advertised is not None else 30)
        finally:
            if discovery is not None:
                discovery.close()

    def close(self):
        self.stop.set()
        self.server.shutdown()
        self.server.server_close()
        self.discovery.join(timeout=5)
