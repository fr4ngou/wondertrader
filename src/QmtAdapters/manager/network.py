"""私有实例的监听配置。端点和服务端证书同时发布，原配对和客户端登记继续复用。"""
import hashlib
import json
from pathlib import Path
from urllib.parse import urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.x509.oid import ExtendedKeyUsageOID

from proxy.identity import PEM, address, certificate, hostname
from proxy.manifest import verify_manifest
from .runtime import _control_root, _lease, _load, _save


def _parts(endpoint):
    parts = urlsplit('//' + endpoint)
    return parts.hostname, parts.port


def _validate_hosts(listen, server, port):
    address(listen, port)
    address(server, port)
    if server in ('0.0.0.0', '::') or (listen not in ('127.0.0.1', '::1', 'localhost')
            and server in ('127.0.0.1', '::1', 'localhost')):
        raise ValueError('外部监听需要填写客户端实际访问的 DNS 名称或 IP')


def settings(pair):
    """读取下次启动所用地址和版本。界面只接触公开证书资料。"""
    pair = Path(pair)
    override = _load(pair/'.manager'/'network.json')
    if override:
        return override
    cfg = json.loads((pair/'proxy.json').read_bytes())
    client = json.loads((pair/'client.json').read_bytes())
    listen, port = _parts(cfg['endpoint'])
    server, _ = _parts(client['endpoint'])
    return dict(listen=listen, port=port, server=server, pem=(pair/'server.pem').read_text('ascii'))


def revision(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


def save_settings(pair, listen, server, port, expected):
    """串行比较并写入下一次启动配置；失败时旧配置仍可用。"""
    verify_manifest(pair)
    _validate_hosts(listen, server, port)
    root = _control_root(pair)
    with _lease(root/'network.lock') as acquired:
        if not acquired:
            raise RuntimeError('另一个窗口正在修改网络设置，请刷新')
        previous = settings(pair)
        if revision(previous) != expected:
            raise ValueError('网络配置已被修改，请刷新后重试')
        cert = x509.load_pem_x509_certificate(previous['pem'].encode())
        names = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if hostname(server) not in names:
            ca = x509.load_pem_x509_certificate((pair/'ca.pem').read_bytes())
            ca_key = serialization.load_pem_private_key((pair/'ca.key').read_bytes(), password=None)
            cert = certificate(cert.subject, cert.public_key(), ca.subject, ca_key,
                               ExtendedKeyUsageOID.SERVER_AUTH, ('localhost','127.0.0.1',server),
                               issuer_expires=ca.not_valid_after_utc)
        _save(root/'network.json', dict(listen=listen, port=port, server=server,
                                        pem=cert.public_bytes(PEM).decode('ascii')))


def effective_network(pair, cfg):
    """返回本次 serve 冻结的监听端点与证书，以配对 CA 验证替代证书。"""
    override = _load(pair/'.manager'/'network.json')
    if not override:
        return cfg['endpoint'], (pair/'server.pem').read_bytes()
    listen, server, port = (override[k] for k in ('listen', 'server', 'port'))
    _validate_hosts(listen, server, port)
    raw = override['pem'].encode('ascii')
    cert = x509.load_pem_x509_certificate(raw)
    cert.verify_directly_issued_by(x509.load_pem_x509_certificate((pair/'ca.pem').read_bytes()))
    original = x509.load_pem_x509_certificate((pair/'server.pem').read_bytes())
    if (cert.public_key().public_numbers() != original.public_key().public_numbers()
            or hostname(server) not in cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
            or ExtendedKeyUsageOID.SERVER_AUTH not in cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value):
        raise ValueError('网络配置中的服务端证书与配对或目标名称不匹配')
    return address(listen,port), raw
