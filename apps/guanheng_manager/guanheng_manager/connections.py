"""本地持有客户端私钥，通过公开协议探测已登记的上游。"""

from datetime import datetime, timezone
import hmac
import os
from pathlib import Path
import shutil
import sys
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from .state import ROOT, ROLES, _write, private_dir, read, write


def adapter_imports(stubs=None):
    # Windows 上 host 的私有文件工具依赖 agent 中的 windows_security。
    for path in (ROOT / 'src/QmtAdapters', ROOT / 'connectors/qmt_shm/host',
                 ROOT / 'connectors/qmt_shm/agent', stubs):
        if path and str(path) not in sys.path:
            sys.path.append(str(path))


def check_role(role):
    if role not in ROLES:
        raise ValueError('未知连接用途')
    return role


class Connections:
    def __init__(self, store, runtime_info=None):
        self.store = store
        self.runtime_info = runtime_info or runtime
        self.root = store.root / 'connections'
        if os.name != 'nt' and self.root.stat().st_mode & 0o077:
            self.root.chmod(0o700)

    def directory(self, role):
        directory = self.root / check_role(role)
        private_dir(directory)
        return directory

    def csr(self, role, rotate=False):
        from proxy.identity import initialize

        root = self.directory(role)
        pending = root / 'pending'
        if rotate and pending.exists():
            shutil.rmtree(pending)
        return initialize(pending).read_text(encoding='ascii')

    def _publish(self, role, config, previous, source, certificate, ca, server, port, ca_sha256):
        from proxy.identity import activate, address
        from cryptography import x509
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

        endpoint = address(server, port)
        if server in {'0.0.0.0', '::'}:
            raise ValueError('客户端需要实际访问名称')
        cert = x509.load_pem_x509_certificate(certificate)
        authority = x509.load_pem_x509_certificate(ca)
        fingerprint = authority.fingerprint(hashes.SHA256()).hex()
        if not isinstance(ca_sha256, str) or not hmac.compare_digest(fingerprint, ca_sha256.lower()):
            raise ValueError('CA 的 SHA-256 指纹与预期不一致')
        try:
            cert.verify_directly_issued_by(authority)
            usage = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
        except (InvalidSignature, x509.ExtensionNotFound) as error:
            raise ValueError('证书签发链或客户端用途无效') from error
        now = datetime.now(timezone.utc)
        if not authority.not_valid_before_utc <= now < authority.not_valid_after_utc:
            raise ValueError('签发 CA 不在有效期内')
        if not cert.not_valid_before_utc <= now < cert.not_valid_after_utc:
            raise ValueError('客户端证书不在有效期内')
        if ExtendedKeyUsageOID.CLIENT_AUTH not in usage:
            raise ValueError('所选证书未授权客户端身份')
        names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(names) != 1 or str(UUID(names[0].value)) != names[0].value or UUID(names[0].value).version != 4:
            raise ValueError('证书缺少有效客户端编号')
        raw_key = (source / 'client.key').read_bytes()
        key = serialization.load_pem_private_key(raw_key, None)
        if key.public_key().public_numbers() != cert.public_key().public_numbers():
            raise ValueError('证书与本机客户端私钥不匹配')
        # 相同私钥不得跨用途复用，即便证书或绑定不同。
        for other in set(ROLES) - {role}:
            path = self.store.connection(config, other)
            if path:
                other_cert = x509.load_pem_x509_certificate((path.parent / 'client.pem').read_bytes())
                if other_cert.public_key().public_numbers() == cert.public_key().public_numbers():
                    raise ValueError('凭据已用于另一个连接')
        generation = uuid4().hex
        destination = self.directory(role) / generation
        private_dir(destination)
        try:
            _write(destination / 'client.key', raw_key, private=True)
            if (source / 'client.csr').is_file():
                _write(destination / 'client.csr', (source / 'client.csr').read_bytes(), private=True)
                _write(destination / 'client.id', names[0].value.encode('ascii'), private=True)
                _write(destination / 'client.pem.in', certificate, private=True)
                _write(destination / 'ca.pem.in', ca, private=True)
                activate(destination, destination / 'client.pem.in', destination / 'ca.pem.in', server, port)
                for name in ('client.csr', 'client.pem.in', 'ca.pem.in'):
                    (destination / name).unlink()
            else:
                for name, contents in (('client.id', names[0].value.encode('ascii')),
                                       ('ca.pem', ca), ('client.pem', certificate)):
                    _write(destination / name, contents, private=True)
                write(destination / 'client.json', {
                    'endpoint': endpoint, 'timeout_ms': 60000,
                    'ca_file': str(destination / 'ca.pem'), 'cert_file': str(destination / 'client.pem'),
                    'key_file': str(destination / 'client.key'), 'client_id_file': str(destination / 'client.id'),
                }, private=True)
            info = self.runtime_info(destination / 'client.json', config['client_stubs'])
            verify_runtime_role(info, role)
            connections = config['connections'] | {role: generation}
            version = self.store.publish(config | {'connections': connections}, previous)
        except BaseException:
            shutil.rmtree(destination, ignore_errors=True)
            raise
        return {'version': version, 'role': role, 'endpoint': endpoint, 'ca_sha256': fingerprint}

    def activate(self, role, config, previous, **payload):
        allowed = {'certificate', 'ca', 'server', 'port', 'ca_sha256'}
        if (payload.keys() != allowed or type(payload['port']) is not int or any(
                not isinstance(payload[key], str) for key in allowed - {'port'})):
            raise ValueError('请提交签发证书、CA、独立核实的指纹和代理地址')
        pending = self.directory(role) / 'pending'
        result = self._publish(role, config, previous, pending, payload['certificate'].encode('ascii'),
                               payload['ca'].encode('ascii'), payload['server'], payload['port'], payload['ca_sha256'])
        shutil.rmtree(pending, ignore_errors=True)
        return result

    def import_local(self, role, config, previous, directory, ca_sha256, server=None, port=None):
        path = Path(directory)
        if not path.is_absolute():
            raise ValueError('请输入本机凭据目录的绝对路径')
        public = read(path / 'client.json')
        if server is None and port is None:
            endpoint = urlsplit('//' + public['endpoint'])
            if endpoint.username or endpoint.password or endpoint.path or endpoint.query or endpoint.fragment:
                raise ValueError('客户端端点格式无效')
            server, port = endpoint.hostname, endpoint.port
        return self._publish(role, config, previous, path, (path / 'client.pem').read_bytes(),
                             (path / 'ca.pem').read_bytes(), server, port, ca_sha256)


class RuntimeUnavailable(RuntimeError):
    """可向本机操作者展示的上游兼容性与可用性提示。"""

    def __init__(self, message, *, retryable=True):
        super().__init__(message)
        self.retryable = retryable


def runtime(path, stubs, *, timeout=1.25):
    """预检仅建立 mTLS 通道调用 GetRuntimeInfo。"""
    import grpc

    adapter_imports(stubs)
    from google.protobuf.json_format import MessageToDict
    from qmt.proxy.v1 import reference_pb2, reference_pb2_grpc

    config = read(Path(path))
    ca, key, cert = [Path(config[name]).read_bytes() for name in ('ca_file', 'key_file', 'cert_file')]
    with grpc.secure_channel(config['endpoint'], grpc.ssl_channel_credentials(ca, key, cert)) as channel:
        try:
            reply = reference_pb2_grpc.ReferenceDataServiceStub(channel).GetRuntimeInfo(
                reference_pb2.RuntimeInfoRequest(), timeout=timeout)
        except grpc.RpcError as exc:
            code = exc.code()
            if code == grpc.StatusCode.UNIMPLEMENTED:
                raise RuntimeUnavailable('上游未提供 GetRuntimeInfo，请升级 Proxy', retryable=False) from None
            retryable = code not in (grpc.StatusCode.PERMISSION_DENIED, grpc.StatusCode.UNAUTHENTICATED)
            raise RuntimeUnavailable('无法核实上游代理的运行状态', retryable=retryable) from None
    data = MessageToDict(reply, preserving_proto_field_name=True, always_print_fields_with_no_presence=True)
    if data.get('api_version', 0) < 2:
        raise RuntimeUnavailable('上游运行协议版本过低，请升级 Proxy', retryable=False)
    return data


def verify_runtime_role(info, role):
    account = info.get('account')
    gateway = info.get('role')
    if gateway not in ({'fullpush', 'full_market', 'collection'} if role == 'fullpush' else {'business'}):
        raise ValueError('Proxy 角色与连接用途不匹配')
    if role != 'strategy' and account and account.get('writes_enabled') is not False:
        raise ValueError('只读连接未确认禁用交易权限')
    if role == 'fullpush' and account:
        raise ValueError('全推连接必须使用纯行情凭据')
    if role == 'strategy' and not account:
        raise ValueError('策略证书缺少账户绑定')
