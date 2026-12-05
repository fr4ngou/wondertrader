"""Windows 离线包现场验收。设置 QMT_MANAGER_TEST_SDK 指向真实 SDK，券商调用使用替身。"""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest


def run_model(model, done):
    """此入口使用 QMT 3.6.8 解释器执行安装后的冻结脚本，因此保持 3.6 兼容。"""
    class Context:
        def run_time(self, name, period, start):
            assert name == 'agent_tick'

        def get_instrument_detail(self, code):
            return dict(InstrumentID=code[:6], ExchangeID=code[-2:], InstrumentName='mock-etf')

    scope = {'__name__':'manager_smoke_agent'}
    exec(compile(model.read_bytes(), '<installed-agent>', 'exec'), scope)
    ctx = Context()
    scope['init'](ctx)
    try:
        deadline = time.monotonic() + 120
        while not done.exists() and time.monotonic() < deadline:
            scope['agent_tick'](ctx)
            time.sleep(.02)
    finally:
        scope['stop'](ctx)


def wait_for(read, predicate):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        value = read()
        if predicate(value):
            return value
        time.sleep(.15)
    raise TimeoutError('受管实例在验收时限内未达到目标状态')


@unittest.skipUnless(os.name == 'nt' and os.environ.get('QMT_MANAGER_TEST_SDK'), 'requires Windows and QMT_MANAGER_TEST_SDK')
class WindowsManagerTests(unittest.TestCase):
    def test_install_restart_and_resume(self):
        root = Path(os.environ.get('QMT_MANAGER_TEST_ROOT') or Path(__file__).resolve().parents[3])
        adapter = root/'src/QmtAdapters'
        sys.path[:0] = [str(adapter), str(root/'connectors/qmt_shm/agent'), str(root/'connectors/qmt_shm/host')]
        from manager.install import install_agent
        from manager.runtime import ProxyRuntime
        from manager.setup import new_pair, BASE_PROFILE
        from proxy.activity import read_activity
        import tkinter as tk
        from manager.desktop import Manager
        sdk = Path(os.environ['QMT_MANAGER_TEST_SDK'])
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve()
            pair, terminal = work/'pair', work/'terminal'
            (terminal/'python').mkdir(parents=True)
            with socket.socket() as probe:
                probe.bind(('127.0.0.1',0))
                port = probe.getsockname()[1]
            new_pair(pair, sdk, adapter/'distribution/CPYTHON-3.6.8-LICENSE.txt', BASE_PROFILE,
                     '127.0.0.1', 'localhost', port)
            install_agent(pair, terminal, 'QASmoke', None)
            sys.path[:0] = [str(pair/'sdk'),str(adapter/'sdk')]
            import grpc
            from python_client import Client
            from qmt.proxy.v1.common_pb2 import Instrument
            rt = ProxyRuntime(pair)
            client = Client(pair/'client.json')
            model = terminal/'python/QASmoke.py'
            done = work/'child-done'
            child = subprocess.Popen([str(sdk), '-I','-B',str(Path(__file__).resolve()),'--child',str(model),str(done)])
            try:
                rt.start()
                def handshake(state):
                    return state['components'].get('qmt_agent_link',{}).get('ready') is True
                generations = []
                for attempt in range(2):
                    if attempt:
                        rt.restart()
                    state = wait_for(rt.status,handshake)
                    generations.append(state['generation'])
                    print('Agent handshake verified, Proxy start number',attempt+1,flush=True)
                    def read_instrument():
                        try:
                            return client.reference.GetInstrument(Instrument(stock_code='510300.SH'),timeout=5,wait_for_ready=True)
                        except grpc.RpcError as exc:
                            # 在同一 SDK channel 重启场景，旧 HTTP/2 连接可能刚好在首个新请求时关闭。
                            if not attempt or exc.code() != grpc.StatusCode.UNAVAILABLE:
                                raise
                            print('Read-only RPC reconnecting on original SDK channel',flush=True)
                            return None
                    result = wait_for(read_instrument,lambda r:r is not None)
                    self.assertEqual(result.name, 'mock-etf')
                    wait_for(lambda:read_activity(pair) or {},lambda a:a.get('control_id') == state['public_control']
                             and 'GetInstrument' in a.get('last_success_ms',{}))
                self.assertNotEqual(*generations)
                from unittest.mock import patch
                with patch.dict(os.environ,LOCALAPPDATA=str(work/'test-user')), patch('manager.desktop.ROOT', work/'test-app'):
                    gui = tk.Tk()
                    try:
                        page = Manager(gui)
                        page.db.save(pair,terminal,'QASmoke')
                        page.reload()
                        self.assertEqual(page.overview.winfo_manager(), 'pack')
                        self.assertFalse(page.settings_page.winfo_manager())
                        self.assertIsNone(page.form)
                        gui.update_idletasks()
                        self.assertEqual(page.status_cards['QMT Agent'].cget('text'), '已握手')
                        self.assertTrue(page.activity.exists('GetInstrument'))
                    finally:
                        gui.destroy()
            finally:
                done.touch()
                client.close()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                rt.stop()
                wait_for(rt.status,lambda s:s['state'] in ('stopped','faulted'))
            self.assertEqual(child.returncode,0)


if __name__ == '__main__':
    if sys.argv[1:2] == ['--child']:
        run_model(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        unittest.main()
