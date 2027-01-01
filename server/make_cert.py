"""Generate a local CA and a TLS cert for the UU Remote API domains.

Produces (next to this script by default):
  ca.pem            -> import into Windows "Trusted Root Certification Authorities"
  server_cert.pem   -> served by uuyc_server.py
  server_key.pem

Requires: pip install cryptography

Usage:
  python make_cert.py                 # generate only if missing
  python make_cert.py --force         # regenerate (browsers/PC must re-trust ca.pem)
  python make_cert.py --out DIR --domain signal.example.com
"""
import argparse
import datetime
import ipaddress
import os

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

if __package__:
    from .private_io import write_private_file
else:
    from private_io import write_private_file

OUT = os.path.dirname(os.path.abspath(__file__))
DOMAINS = [
    'api.nrd.nie.163.com',
    'api-dcdn.nrd.nie.163.com',
    'api-ipv4.nrd.nie.163.com',
    'api-event.nrd.nie.163.com',
    'localhost',
]


def _key(size=2048):
    return rsa.generate_private_key(public_exponent=65537, key_size=size)


def _save(path, data):
    with open(path, 'wb') as f:
        f.write(data)
    print('wrote', path)


def generate(out_dir=OUT, force=False, days=825, ca_days=3650, extra_domains=(), key_size=2048):
    """Create ca.pem / server_cert.pem / server_key.pem in *out_dir*.

    Returns True when new material was written, False when existing files were kept.
    """
    out_dir = os.path.abspath(out_dir)
    names = ('ca.pem', 'server_cert.pem', 'server_key.pem')
    paths = {n: os.path.join(out_dir, n) for n in names}
    if not force and all(os.path.exists(p) for p in paths.values()):
        print('certificates already exist in %s (use --force to regenerate)' % out_dir)
        return False
    os.makedirs(out_dir, exist_ok=True)

    # naive UTC keeps compatibility with older cryptography releases
    now = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None)

    ca_key = _key(key_size)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'UU Remote local mock CA')])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name).issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=ca_days))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                       critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                     key_encipherment=False, data_encipherment=False,
                                     key_agreement=False, key_cert_sign=True, crl_sign=True,
                                     encipher_only=False, decipher_only=False), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    _save(paths['ca.pem'], ca_cert.public_bytes(serialization.Encoding.PEM))

    domains = list(DOMAINS)
    for d in extra_domains or ():
        d = str(d).strip()
        if d and d not in domains:
            domains.append(d)

    key = _key(key_size)
    san = [x509.DNSName(d) for d in domains] + [
        x509.IPAddress(ipaddress.ip_address('127.0.0.1')),
        x509.IPAddress(ipaddress.ip_address('::1')),
    ]
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, domains[0])]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
                       critical=False)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                     key_encipherment=True, data_encipherment=False,
                                     key_agreement=False, key_cert_sign=False, crl_sign=False,
                                     encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
                       critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    _save(paths['server_cert.pem'], cert.public_bytes(serialization.Encoding.PEM))
    write_private_file(paths['server_key.pem'], key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption()))
    print('wrote', paths['server_key.pem'])
    print('SAN:', ', '.join(domains + ['127.0.0.1', '::1']))
    print('done. import ca.pem into the Windows trusted root store (LocalMachine\\Root)')
    return True


def main():
    ap = argparse.ArgumentParser(description='Generate local CA + server cert for UUYC mock server')
    ap.add_argument('--out', default=OUT, help='output directory (default: next to this script)')
    ap.add_argument('--force', action='store_true', help='regenerate even if files exist')
    ap.add_argument('--days', type=int, default=825, help='leaf certificate validity in days')
    ap.add_argument('--ca-days', type=int, default=3650, help='CA validity in days')
    ap.add_argument('--key-size', type=int, default=2048, choices=(2048, 3072, 4096))
    ap.add_argument('--domain', action='append', default=[], help='extra DNS SAN (repeatable)')
    args = ap.parse_args()
    generate(out_dir=args.out, force=args.force, days=args.days, ca_days=args.ca_days,
             extra_domains=args.domain, key_size=args.key_size)


if __name__ == '__main__':
    main()
