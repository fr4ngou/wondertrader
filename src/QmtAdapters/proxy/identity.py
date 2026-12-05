"""首次登记/轮换远端 SDK 身份。客户端私钥只在使用它的实例生成和保存。"""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import shutil
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

PEM = serialization.Encoding.PEM


def hostname(value):
    try:
        return x509.IPAddress(ipaddress.ip_address(value))
    except ValueError:
        if not (isinstance(value,str) and len(value) <= 253 and all(
                re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label) for label in value.split('.'))):
            raise ValueError('invalid DNS or IP host') from None
        return x509.DNSName(value)


def address(host, port):
    hostname(host)
    if not 0 < port < 65536:
        raise ValueError('invalid TCP port')
    return ('['+host+']' if ':' in host else host) + ':' + str(port)


def private_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def key_pem(key):
    return key.private_bytes(PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())


def common_name(text):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,text)])


def certificate(subject, public, issuer, signing_key, purpose=None, server_names=(), *, issuer_expires=None):
    now = datetime.now(timezone.utc)
    expiry = now+timedelta(days=365)
    if issuer_expires is not None:
        if issuer_expires <= now:
            raise ValueError('pair CA has expired; a new pairing authority is required')
        expiry = min(expiry, issuer_expires)
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(issuer).public_key(public)
               .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
               .not_valid_after(expiry)
               .add_extension(x509.BasicConstraints(ca=purpose is None,path_length=0 if purpose is None else None),critical=True))
    if purpose:
        builder = builder.add_extension(x509.ExtendedKeyUsage([purpose]),critical=False)
    if server_names:
        builder = builder.add_extension(x509.SubjectAlternativeName([hostname(n) for n in dict.fromkeys(server_names)]),
                                        critical=False)
    return builder.sign(signing_key,hashes.SHA256())


def credentials(write, client_id, server_name='localhost'):
    ca_key = private_key()
    issuer = common_name('QMT private instance '+str(uuid.uuid4()))
    ca = certificate(issuer,ca_key.public_key(),issuer,ca_key)
    write('ca.pem',ca.public_bytes(PEM))
    write('ca.key',key_pem(ca_key))
    for role,name,purpose,names in (
            ('server','QMT Proxy',ExtendedKeyUsageOID.SERVER_AUTH,('localhost','127.0.0.1',server_name)),
            ('client',client_id,ExtendedKeyUsageOID.CLIENT_AUTH,())):
        key = private_key()
        raw = certificate(common_name(name),key.public_key(),issuer,ca_key,purpose,names,
                          issuer_expires=ca.not_valid_after_utc).public_bytes(PEM)
        write(role+'.pem',raw)
        write(role+'.key',key_pem(key))
    return hashlib.sha256(raw.strip()).hexdigest()


def create_directory(path):
    if os.name == 'nt':
        from guanheng_qmt_shm.private_files import create_private_control_directory
        create_private_control_directory(path,inherit=True)
    else:
        path.mkdir(mode=0o700)


def new_file(path, content):
    if os.name == 'nt':
        from guanheng_qmt_shm.private_files import write_private_new
        write_private_new(path,content)
    else:
        with os.fdopen(os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600),'wb') as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())


def initialize(directory, reuse_id=None):
    """首次发布完整私有身份目录；并发初始化只接纳最先发布的密钥及 CSR。"""
    directory = directory.resolve()
    if not directory.exists():
        staging = directory.parent/('.qmt-sdk-'+uuid.uuid4().hex)
        create_directory(staging)
        try:
            ident = reuse_id if reuse_id is not None else str(uuid.uuid4())
            if str(uuid.UUID(ident)) != ident or uuid.UUID(ident).version != 4:
                raise ValueError('expected canonical UUIDv4')
            key = private_key()
            csr = x509.CertificateSigningRequestBuilder().subject_name(common_name(ident)).sign(key,hashes.SHA256())
            new_file(staging/'client.key',key_pem(key))
            new_file(staging/'client.id',ident.encode())
            new_file(staging/'client.csr',csr.public_bytes(PEM))
            try:
                staging.rename(directory)
            except OSError:
                if not directory.is_dir():
                    raise
        finally:
            if staging.exists():
                shutil.rmtree(staging)
    if os.name != 'nt' and directory.stat().st_mode & 0o077:
        raise ValueError('SDK identity directory must be private (0700)')
    request = directory/'client.csr'
    csr = x509.load_pem_x509_csr(request.read_bytes())
    key = serialization.load_pem_private_key((directory/'client.key').read_bytes(),password=None)
    ident = (directory/'client.id').read_text().strip()
    if (csr_id(csr) != ident or csr.public_key().public_numbers() != key.public_key().public_numbers()
            or reuse_id is not None and ident != reuse_id):
        raise ValueError('client identity mismatch')
    return request


def csr_id(csr):
    names = csr.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    if len(names)!=1:
        raise ValueError('client CSR must name a single UUIDv4')
    ident = uuid.UUID(names[0].value)
    if ident.version != 4 or str(ident) != names[0].value or not csr.is_signature_valid:
        raise ValueError('invalid client CSR signature or identity')
    key = csr.public_key()
    if not isinstance(key,rsa.RSAPublicKey) or key.key_size < 2048:
        raise ValueError('client RSA key below required size')
    return str(ident)


def _registry_schema(db):
    db.execute('CREATE TABLE IF NOT EXISTS clients(id TEXT PRIMARY KEY, fp TEXT UNIQUE NOT NULL, '
               'pub BLOB NOT NULL, cert BLOB NOT NULL, rights TEXT NOT NULL)')
    db.execute('CREATE TABLE IF NOT EXISTS client_audit(id INTEGER PRIMARY KEY, at TEXT NOT NULL, '
               'actor TEXT NOT NULL, action TEXT NOT NULL, fp TEXT NOT NULL, rights TEXT NOT NULL)')


def _audit(db, action, fp, rights):
    if os.name == 'nt':
        actor = os.getlogin()
    else:
        import pwd
        actor = pwd.getpwuid(os.getuid()).pw_name
    db.execute('INSERT INTO client_audit(at,actor,action,fp,rights) VALUES(?,?,?,?,?)',
               (datetime.now(timezone.utc).isoformat(), actor, action, fp, rights))


def issue(pair, request, destination, *, download=False, binding=None, writes=False, rotate=False,
          expected_fingerprint=None, expected_csr_sha256=None):
    """签发并登记唯一授权；再次导出相同 CSR 使用已有证书，密钥轮换须显式授权。"""
    pair = pair.resolve()
    config = json.loads((pair/'proxy.json').read_bytes())
    profile = config['channel']['profile']
    raw_request = request.read_bytes()
    if expected_csr_sha256 is not None and expected_csr_sha256 != hashlib.sha256(raw_request).hexdigest():
        raise ValueError('CSR changed since confirmation')
    csr = x509.load_pem_x509_csr(raw_request)
    identity = csr_id(csr)
    if any(v['client_id'] == identity for v in config['clients'].values()):
        raise ValueError('identity already bound by the paired local client')
    if (binding and binding != (profile.get('trade_binding') or {}).get('binding_id')
            or writes and (not binding or profile.get('writes_enabled') is not True)
            or download and 'PrepareHistory' not in profile['operations']):
        raise ValueError('requested authority exceeds the paired capabilities')
    ca = x509.load_pem_x509_certificate((pair/'ca.pem').read_bytes())
    signer = serialization.load_pem_private_key((pair/'ca.key').read_bytes(),password=None)
    public = csr.public_key()
    claim = json.dumps(dict(client_id=identity,bindings=[binding] if binding else [],
                            download=download,writes_enabled=writes), sort_keys=True)
    public_digest = hashlib.sha256(public.public_bytes(serialization.Encoding.DER,
                serialization.PublicFormat.SubjectPublicKeyInfo)).digest()
    with closing(sqlite3.connect(pair/'client-registry.sqlite3')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        _registry_schema(db)
        old = db.execute('SELECT pub,cert,rights FROM clients WHERE id=?',(identity,)).fetchone()
        # 管理器选择行后至签发间，其他窗口可能已经轮换或撤销；旧选择不应覆盖新授权。
        if expected_fingerprint is not None:
            if not rotate or not old or hashlib.sha256(old[1].strip()).hexdigest() != expected_fingerprint:
                raise ValueError('selected certificate changed or CSR belongs to another client; refresh before rotating')
            if json.loads(old[2]).get('revoked'):
                raise ValueError('selected certificate was revoked; explicit re-enrollment required')
        if old and not rotate:
            if old[0] != public_digest or old[2] != claim:
                raise ValueError('already registered; explicit rotation needed')
            raw = old[1]
        else:
            raw = certificate(common_name(identity),public,ca.subject,signer,ExtendedKeyUsageOID.CLIENT_AUTH,
                              issuer_expires=ca.not_valid_after_utc).public_bytes(PEM)
            fp = hashlib.sha256(raw.strip()).hexdigest()
            db.execute('INSERT OR REPLACE INTO clients VALUES(?,?,?,?,?)', (identity,fp,public_digest,raw,claim))
            _audit(db, 'rotate' if old else 'issue', fp, claim)
        # 仅在证书已导出时提交登记或轮换；目标冲突时保留旧凭据。
        if destination.exists():
            if destination.read_bytes() != raw:
                raise FileExistsError(destination)
        else:
            new_file(destination,raw)
    return identity


def registered(pair, fingerprint, paired=None):
    """每次鉴权使用当前登记；原配对自带身份也受同一撤销记录约束。"""
    if not pair:
        return paired
    path = Path(pair)/'client-registry.sqlite3'
    if not path.is_file():
        return paired
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        # 新库建立到首次提交之间，读者可能先于事务看到空文件。
        try:
            row = db.execute('SELECT rights FROM clients WHERE fp=?', (fingerprint,)).fetchone()
        except sqlite3.OperationalError as exc:
            if str(exc) != 'no such table: clients':
                raise
            return paired
    if not row:
        return paired
    rights = json.loads(row[0])
    return None if rights.get('revoked') else rights


def list_clients(pair):
    """列出当前配对证书和授权，证书有效期为 UTC，撤销记录保留可见。"""
    pair = Path(pair)
    cfg = json.loads((pair/'proxy.json').read_bytes())
    rows = {}
    for fp, rights in cfg['clients'].items():
        rows[rights['client_id']] = (fp, (pair/'client.pem').read_bytes(), rights)
    path = pair/'client-registry.sqlite3'
    if path.exists():
        with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='clients'").fetchone():
                for ident, fp, raw, rights in db.execute('SELECT id,fp,cert,rights FROM clients'):
                    rows[ident] = (fp, raw, json.loads(rights))
    ca_expiry = x509.load_pem_x509_certificate((pair/'ca.pem').read_bytes()).not_valid_after_utc
    return [dict(rights, fingerprint=fp, local=fp in cfg['clients'], revoked=bool(rights.get('revoked')),
                 expires_at=min(ca_expiry, x509.load_pem_x509_certificate(raw).not_valid_after_utc).isoformat())
            for fp, raw, rights in (rows[k] for k in sorted(rows))]


def revoke(pair, client_id, fingerprint, *, allow_paired=False):
    """原子撤销所选证书，保留历史命令及订阅身份；过时的界面选择不能撤销继任者。"""
    pair = Path(pair)
    cfg = json.loads((pair/'proxy.json').read_bytes())
    if fingerprint in cfg['clients'] and not allow_paired:
        raise ValueError('paired local certificate requires separate explicit revocation')
    with closing(sqlite3.connect(pair/'client-registry.sqlite3')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        _registry_schema(db)
        row = db.execute('SELECT fp,rights FROM clients WHERE id=?', (client_id,)).fetchone()
        if row:
            rights = json.loads(row[1])
            if row[0] != fingerprint:
                raise ValueError('client certificate changed; refresh before revoking')
            if rights.get('revoked'):
                return
        else:
            rights = cfg['clients'].get(fingerprint)
            if not rights or rights['client_id'] != client_id:
                raise ValueError('unknown client certificate')
            db.execute('INSERT INTO clients VALUES(?,?,?,?,?)',
                       (client_id, fingerprint, b'', (pair/'client.pem').read_bytes(), json.dumps(rights)))
        claim = json.dumps(dict(rights, revoked=True), sort_keys=True)
        db.execute('UPDATE clients SET rights=? WHERE id=? AND fp=?', (claim, client_id, fingerprint))
        _audit(db, 'revoke', fingerprint, claim)


def audit_events(pair, before=None, limit=50):
    """从新到旧读取本机操作，传上一页最小 id 可继续读取更早变更。"""
    path = Path(pair)/'client-registry.sqlite3'
    if not path.exists():
        return []
    if type(limit) is not int or limit < 1:
        raise ValueError('positive audit page size required')
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='client_audit'").fetchone():
            return []
        rows = db.execute('SELECT id,at,actor,action,fp,rights FROM client_audit '
                          'WHERE (? IS NULL OR id < ?) ORDER BY id DESC LIMIT ?', (before,before,limit))
        return [dict(json.loads(rights), id=i, at=at, actor=actor, action=action, fingerprint=fp)
                for i,at,actor,action,fp,rights in rows]


def activate(directory, certificate_file, ca_file, server, port):
    directory = directory.resolve()
    csr = x509.load_pem_x509_csr(initialize(directory).read_bytes())
    cert = x509.load_pem_x509_certificate(certificate_file.read_bytes())
    ca = x509.load_pem_x509_certificate(ca_file.read_bytes())
    cert.verify_directly_issued_by(ca)
    if (cert.subject != csr.subject or cert.public_key().public_numbers() != csr.public_key().public_numbers()
            or ExtendedKeyUsageOID.CLIENT_AUTH not in cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value):
        raise ValueError('issued certificate does not match the initialized SDK')
    files = {'ca.pem':ca.public_bytes(PEM),'client.pem':cert.public_bytes(PEM)}
    cfg = dict(endpoint=address(server,port),ca_file=str(directory/'ca.pem'),cert_file=str(directory/'client.pem'),
               key_file=str(directory/'client.key'),timeout_ms=60000,client_id_file=str(directory/'client.id'))
    files['client.json']=json.dumps(cfg,indent=2).encode()
    for name,raw in files.items():
        path = directory/name
        if not path.exists():
            new_file(path,raw)
        elif path.read_bytes() != raw:
            raise FileExistsError(path)
    return directory/'client.json'


def cli(action):
    p = argparse.ArgumentParser(description=__doc__)
    if action == 'client-issue':
        for name in ('pair','csr','out'):
            p.add_argument('--'+name,type=Path,required=True)
        p.add_argument('--download',action='store_true')
        p.add_argument('--binding')
        p.add_argument('--writes',action='store_true')
        p.add_argument('--rotate',action='store_true')
        args = p.parse_args()
        print(issue(args.pair,args.csr,args.out,download=args.download,binding=args.binding,
                    writes=args.writes,rotate=args.rotate))
    else:
        p.add_argument('--directory',type=Path,required=True)
        if action == 'client-init':
            p.add_argument('--reuse-id',help='轮换新密钥时复用原实例 UUID，仅对新私有目录生效')
            args = p.parse_args()
            print(initialize(args.directory,args.reuse_id))
            return
        p.add_argument('--cert',type=Path,required=True)
        p.add_argument('--ca',type=Path,required=True)
        p.add_argument('--host',required=True)
        p.add_argument('--port',type=int,default=18443)
        args = p.parse_args()
        print(activate(args.directory,args.cert,args.ca,args.host,args.port))
