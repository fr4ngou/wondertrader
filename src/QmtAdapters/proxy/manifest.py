"""核对配对时冻结的输入，以及 Proxy 将从 sdk 目录导入的生成源码。"""
import hashlib
import json


class PairManifestChanged(ValueError):
    """The selected pair no longer matches the authorized manifest."""


def _sdk_paths(directory):
    return {path.relative_to(directory).as_posix() for path in (directory/'sdk').rglob('*.py')}


def build_manifest(directory, frozen_sha256):
    paths = {p.name for p in directory.iterdir() if p.is_file()} | _sdk_paths(directory)
    return dict(schema='qmt.proxy-pair.v2', frozen_sha256=frozen_sha256,
                files={name: hashlib.sha256((directory/name).read_bytes()).hexdigest() for name in sorted(paths)})


def verify_manifest(directory, *, expected_digest=None, retain=()):
    raw = (directory / 'pair.json').read_bytes()
    if expected_digest is not None and hashlib.sha256(raw).hexdigest() != expected_digest:
        raise PairManifestChanged('启动前配对清单已变化，请核对实例配对后重试')
    manifest = json.loads(raw)
    files = manifest['files']
    schema = manifest['schema']
    if schema not in ('qmt.proxy-pair.v1', 'qmt.proxy-pair.v2') or not isinstance(files, dict):
        raise ValueError('unsupported pair manifest')
    paths = {p.name for p in directory.iterdir() if p.is_file()}
    if schema == 'qmt.proxy-pair.v2':
        sdk = _sdk_paths(directory)
        if not sdk or sdk != {name for name in files if name.startswith('sdk/')}:
            raise ValueError('paired SDK source inventory differs')
        paths.update(sdk)
    if not set(files) <= paths or not set(retain) <= files.keys():
        raise ValueError('pair integrity check failed')
    retained = {}
    for name, digest in files.items():
        contents = (directory / name).read_bytes()
        if hashlib.sha256(contents).hexdigest() != digest:
            raise ValueError('pair integrity check failed')
        if name in retain:
            retained[name] = contents
    return retained
