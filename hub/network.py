"""network.py - reaching Roostry from other devices, over HTTPS only.

The window and the commands on the hub's own PC keep using http://127.0.0.1 (nothing leaves the PC). When an admin
switches "other devices" on, the same pages are also served on every network address of the PC, on one more port
(the page port + 1), and only through TLS: passwords and session cookies never cross the network in the clear.

The certificate is in <data>/tls: cert.pem and key.pem. If they are there (a certificate from the company's own
authority), they are used as they are. If not, Roostry makes its own, which browsers warn about once; the account page
shows its fingerprint so that a person can compare it with what their browser shows.
"""
import datetime
import hashlib
import ipaddress
import os
import socket
import ssl

from aiohttp import web


def addresses():
    """this PC's names and addresses on its networks"""
    names, ips = {socket.gethostname(), 'localhost'}, {'127.0.0.1'}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            ips.add(info[4][0].split('%')[0])
    except OSError:
        pass
    return sorted(n for n in names if n), sorted(ips)


def make_cert(folder):
    """a self-signed certificate for this PC's names and addresses, good for two years"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    names, ips = addresses()
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Roostry on ' + socket.gethostname()[:40])])
    alt = [x509.DNSName(n) for n in names]
    for ip in ips:
        try:
            alt.append(x509.IPAddress(ipaddress.ip_address(ip)))
        except ValueError:
            pass
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=730))
            .add_extension(x509.SubjectAlternativeName(alt), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .sign(key, hashes.SHA256()))
    os.makedirs(folder, exist_ok=True)
    kp = os.path.join(folder, 'key.pem')
    with open(os.open(kp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), 'wb') as f:      # (the key: this user only)
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    with open(os.path.join(folder, 'cert.pem'), 'wb') as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))


def fingerprint(cert_path):
    """the certificate's SHA-256 fingerprint, as browsers show it"""
    der = ssl.PEM_cert_to_DER_cert(open(cert_path, encoding='ascii').read())
    h = hashlib.sha256(der).hexdigest().upper()
    return ':'.join(h[i:i + 2] for i in range(0, len(h), 2))


class Network:
    def __init__(self, data, port, log):
        self.folder, self.port, self.log = os.path.join(data, 'tls'), port, log
        self.flag = os.path.join(data, 'network.on')          # (there: other devices may reach this Roostry)
        self.runner, self.site, self.error = None, None, ''

    def wanted(self):
        return os.path.exists(self.flag)

    def context(self):
        cert, key = os.path.join(self.folder, 'cert.pem'), os.path.join(self.folder, 'key.pem')
        if not (os.path.exists(cert) and os.path.exists(key)):
            make_cert(self.folder)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(cert, key)
        return ctx

    async def start(self):
        """serve the pages on the network too. -> '' or why not"""
        if self.site or not self.runner:
            return ''
        try:
            host = os.environ.get('ROOSTRY_NET_HOST') or '0.0.0.0'      # (the tests: this PC only)
            site = web.TCPSite(self.runner, host, self.port, ssl_context=self.context(), reuse_address=False)
            await site.start()
        except ImportError:
            self.error = ('making a certificate needs the Python package "cryptography" (pip install cryptography), '
                          'or put your own cert.pem and key.pem in %s' % self.folder)
        except (OSError, ssl.SSLError, ValueError) as e:
            self.error = 'could not open port %d for other devices: %s' % (self.port, e)
        else:
            self.site, self.error = site, ''
            self.log('other devices: https on port %d' % self.port)
        return self.error

    async def stop(self):
        if self.site:
            await self.site.stop()
            self.site = None
            self.log('other devices: off')

    async def set(self, on):
        if on:
            err = await self.start()
            if err:
                return err
            open(self.flag, 'w').close()
        else:
            if os.path.exists(self.flag):
                os.remove(self.flag)
            await self.stop()
        return ''

    def view(self):
        names, ips = addresses()
        cert = os.path.join(self.folder, 'cert.pem')
        return {'on': bool(self.site), 'error': self.error, 'port': self.port,
                'urls': ['https://%s:%d/' % (h, self.port) for h in [n for n in names if n != 'localhost']
                         + [i for i in ips if not i.startswith('127.') and ':' not in i]],
                'fingerprint': fingerprint(cert) if os.path.exists(cert) else ''}
