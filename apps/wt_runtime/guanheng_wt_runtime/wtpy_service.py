"""Windows 发行包的 wtpy 实例入口，控制操作复用原 WT 服务控制器。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from .service_control import ServiceConfig, ServiceController, _ServiceLease, _publish, _write_exclusive
from .wtpy_process import DESCRIPTOR_SCHEMA, ROLE


def materialize(path, value):
    """固定内容按摘要命名。后续代继续引用原件。"""
    raw = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(',', ':')).encode('ascii')
    digest = hashlib.sha256(raw).hexdigest()
    target = path/(digest + '.json')
    if not target.exists():
        digest = _write_exclusive(target, value)
    elif hashlib.sha256(target.read_bytes()).hexdigest() != digest:
        raise ValueError('wtpy 启动原件摘要不一致')
    return str(target), digest


def prepare(service_directory, strategy, installation):
    """组装描述、Runtime 和服务配置，账户凭据继续只保存在原配对。"""
    payloads = service_directory/'configuration'
    control = service_directory/'runtime'
    strategy_control = service_directory/'execution'
    generation = service_directory/'generations'
    current = service_directory/'public'/'CURRENT.json'
    for directory in (payloads, control, strategy_control, generation, current.parent):
        directory.mkdir(exist_ok=True)
    native = installation/'native'
    python = installation/'installed/wtpy/Scripts/python.exe'
    strategy_sha = hashlib.sha256(strategy.read_bytes()).hexdigest()
    descriptor, desc_sha = materialize(payloads, dict(
        schema=DESCRIPTOR_SCHEMA, installation=str(installation), strategy_config=str(strategy),
        strategy_sha256=strategy_sha, control_root=str(strategy_control), startup_seconds=45, stop_seconds=45))
    instance_id = str(uuid5(NAMESPACE_URL, os.path.normcase(str(service_directory))))
    bootstrap, boot_sha = materialize(payloads, dict(
        schema='guanheng.wt-runtime.v1', instance_id=instance_id, startup_seconds=50, stop_seconds=50,
        components={ROLE: dict(kind=ROLE, descriptor=descriptor, sha256=desc_sha)}))
    environment, environment_sha = materialize(payloads, {'PATH': os.pathsep.join(
        [str(native/'sdk'), str(native/'deps'), os.environ['PATH']])})
    with python.open('rb') as stream:
        python_sha = hashlib.file_digest(stream, 'sha256').hexdigest()
    return dict(schema='guanheng.wt-service.v1', pythonw=str(python), pythonw_sha256=python_sha,
                bootstrap_configuration=bootstrap, bootstrap_configuration_sha256=boot_sha,
                control_root=str(control), generation_root=str(generation), current_file=str(current),
                environment_file=environment, environment_sha256=environment_sha)


def service_directory(strategy):
    """文件位置决定实例控制目录；旧策略账本继续由 strategy.json 的 state_dir 决定。"""
    return strategy.parent/(strategy.stem + '.service')


def run(action, strategy, installation):
    root = service_directory(strategy)
    service_file = root/'service.json'
    if action in ('start', 'adopt'):
        root.mkdir(exist_ok=True)
    elif not service_file.is_file():
        print(json.dumps({'action': action, 'state': 'absent', 'ready': False}))
        return 0

    # 串行组装稳定配置。实际的 Runtime 生命周期仍由 ServiceController 的 CURRENT 租约负责。
    with _ServiceLease(service_file):
        if action == 'adopt' or action == 'start' and not service_file.exists():
            candidate = prepare(root, strategy, installation)
            config = ServiceConfig.from_mapping(candidate)
            if action == 'adopt':
                if not service_file.exists():
                    raise ValueError('首次运行请使用 start')
                code, result = ServiceController(config).adopt_bootstrap()
                if code == 0 or result['changed']:
                    _publish(service_file, candidate)
            else:
                _publish(service_file, candidate)
                code, result = ServiceController(config).start()
        else:
            operation = ServiceController(ServiceConfig.from_path(service_file))
            code, result = getattr(operation, action)()
    print(json.dumps(result, ensure_ascii=True))
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'status', 'stop', 'adopt'))
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--installation', type=Path, required=True)
    args = parser.parse_args()
    try:
        return run(args.action, args.config.resolve(), args.installation.resolve(strict=True))
    except (OSError, ValueError, TypeError):
        parser.exit(2, 'wtpy 服务控制失败，请核对实例配置、当前运行代和受管诊断日志。\n')


if __name__ == '__main__':
    raise SystemExit(main())
