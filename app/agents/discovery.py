"""DNS-SD is an address hint; only the pinned public key establishes hub trust."""
from __future__ import annotations

import socket
import threading

from zeroconf import IPVersion, ServiceBrowser, ServiceInfo, ServiceListener, Zeroconf

SERVICE = '_kaka-gpu._tcp.local.'
PATH = '/api/gpu/agents/ws'


def local_addresses():
    import ifaddr
    addresses = set()
    for adapter in ifaddr.get_adapters():
        for item in adapter.ips:
            if isinstance(item.ip, str) and not item.ip.startswith(('127.', '169.254.')):
                addresses.add(item.ip)
    return sorted(addresses)


class Advertisement:
    def __init__(self, cluster_id, fingerprint, port=4175, addresses=None):
        addresses = addresses or local_addresses()
        if not addresses:
            raise OSError('No LAN address available for discovery')
        self.zc = Zeroconf(ip_version=IPVersion.V4Only)
        self.info = ServiceInfo(SERVICE, f'Kaka-{cluster_id[:12]}.{SERVICE}',
            addresses=[socket.inet_aton(ip) for ip in addresses], port=port,
            properties={'version':'1','cluster_id':cluster_id,'fingerprint':fingerprint,'path':PATH,'scheme':'ws'},
            server=f'kaka-{cluster_id[:12]}.local.')
        try:
            self.zc.register_service(self.info, allow_name_change=True)
        except Exception:
            self.zc.close()
            raise

    def close(self):
        self.zc.unregister_service(self.info)
        self.zc.close()


class Finder(ServiceListener):
    def __init__(self, expected_fingerprint):
        self.expected = expected_fingerprint
        self.urls = {}
        self.lock = threading.Lock()
        self.changed = threading.Event()
        self.zc = Zeroconf(ip_version=IPVersion.V4Only)
        self.browser = ServiceBrowser(self.zc, SERVICE, self)

    def add_service(self, zc, type_, name):
        self.update_service(zc, type_, name)

    def update_service(self, zc, type_, name):
        info = zc.get_service_info(type_, name, timeout=1500)
        if not info or info.properties.get(b'fingerprint', b'').decode() != self.expected:
            return
        addresses = info.parsed_addresses(IPVersion.V4Only)
        if addresses:
            with self.lock:
                self.urls[name] = [f'ws://{address}:{info.port}{PATH}' for address in addresses]
            self.changed.set()

    def remove_service(self, zc, type_, name):
        with self.lock:
            self.urls.pop(name, None)

    def candidates(self):
        with self.lock:
            return sorted({url for urls in self.urls.values() for url in urls})

    def close(self):
        self.browser.cancel()
        self.zc.close()
