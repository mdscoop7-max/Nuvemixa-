"""Bounded HEAD-only link check, pinned public DNS and TLS hostname verification."""
import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urlsplit, urljoin
from nv_promotions import https_link


def check(url):
    try:
        for _ in range(4):
            if not https_link(url):
                raise ValueError
            parts = urlsplit(url)
            if parts.port not in (None, 443):
                raise ValueError
            addresses = socket.getaddrinfo(parts.hostname, 443, type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(a[4][0]).is_global for a in addresses):
                raise ValueError
            address = addresses[0][4][0]
            class PinnedHTTPS(http.client.HTTPSConnection):
                def connect(self):
                    raw = socket.create_connection((address,443), timeout=4)
                    try:
                        self.sock = ssl.create_default_context().wrap_socket(raw, server_hostname=parts.hostname)
                    except BaseException:
                        raw.close()
                        raise
            connection = PinnedHTTPS(parts.hostname, timeout=4)
            try:
                path = parts.path or '/'
                if parts.query:
                    path += '?' + parts.query
                connection.request('HEAD', path, headers={'User-Agent': 'NUVEMIXA-Linkcontrole/1.0'})
                response = connection.getresponse()
                status, location = response.status, response.getheader('Location')
            finally:
                connection.close()
            if status in (301,302,303,307,308) and location:
                url = urljoin(url, location)
                continue
            if 200 <= status < 400:
                return f'Link bereikbaar (HTTP {status}). Dit bevestigt geen samenwerking of kortingsbelofte.'
            return f'Niet automatisch bevestigd (HTTP {status}). Controleer de link ook in je browser.'
        return 'Te veel doorverwijzingen. Controleer de link in je browser.'
    except (ValueError, OSError, http.client.HTTPException):
        return 'Link niet bevestigd. Gebruik een bereikbare openbare HTTPS-link zonder inloggegevens of afwijkende poort.'
