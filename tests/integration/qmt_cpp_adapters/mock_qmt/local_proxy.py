"""通过正式 serve 入口启动测试实例，只替换终端传输，端口由操作系统分配。"""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
import hashlib
import json
import sys
from unittest.mock import patch

from proxy import server as production
from proxy.generate import generate
from shm import channel


@contextmanager
def serve(directory, cfg, agent, public_status_dir=None):
    config_file = directory / 'proxy.json'
    config_file.write_text(json.dumps(cfg))
    if generate(directory / 'sdk'):
        raise RuntimeError('could not generate the mock pair SDK')
    files = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in directory.iterdir() if p.is_file()}
    (directory / 'pair.json').write_text(json.dumps(dict(schema='qmt.proxy-pair.v1', files=files)))
    server = production.create_server(cfg)
    started = Future()
    bind = server.add_secure_port
    wait = server.wait_for_termination
    port = None

    def bind_loopback(endpoint, credentials):
        nonlocal port
        if endpoint != '127.0.0.1:0':
            raise ValueError('the offline fixture only accepts an ephemeral loopback port')
        port = bind(endpoint, credentials)
        return port

    def wait_until_stopped():
        started.set_result(port)
        wait()

    def start():
        try:
            production.main()
        except BaseException as exc:
            if not started.done():
                started.set_exception(exc)
            raise

    # 原 serve 注册 RPC、装载证书、启动采集线程并负责关闭数据库。
    with ThreadPoolExecutor(max_workers=1) as owner:
        try:
            with ExitStack() as startup:
                startup.enter_context(patch.object(channel, 'Channel', return_value=agent))
                startup.enter_context(patch.object(production, 'create_server', return_value=server))
                startup.enter_context(patch.object(server, 'add_secure_port', side_effect=bind_loopback))
                startup.enter_context(patch.object(server, 'wait_for_termination', side_effect=wait_until_stopped))
                argv = ['serve','--pair',str(directory)]
                if public_status_dir is not None:
                    argv.extend(['--public-status-dir',str(public_status_dir)])
                startup.enter_context(patch.object(sys, 'argv', argv))
                run = owner.submit(start)
                port = started.result(timeout=10)
            yield port
        finally:
            server.stop(0).wait()
            # 正式 SHM 在线程空闲时可等待 io_seconds / 4；与宿主一起等待实际释放。
            run.result()
            sdk_path = str(directory / 'sdk')
            if sdk_path in sys.path:
                sys.path.remove(sdk_path)
