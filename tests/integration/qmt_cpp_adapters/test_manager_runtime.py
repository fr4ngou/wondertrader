"""用独立进程核对所有权和恢复，Windows 分支再核对隔离目录下的真实快捷方式及跨会话互斥对象。"""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
BASE = ROOT/'src/QmtAdapters'
sys.path[:0] = [str(BASE), str(ROOT/'connectors/qmt_shm/agent'), str(ROOT/'connectors/qmt_shm/host')]
from manager import autostart
from manager.runtime import ProxyOwner, ProxyRuntime
from shm import logon
from shm.channel import Channel

# 仅替换 serve 的业务主体。真实子进程持有生产独占锁、接受窗口发送的停止请求、退出时归还资源。
CHILD = """
import os, sys, time
sys.path.insert(0, sys.argv[1])
from manager.runtime import ProxyOwner
from pathlib import Path
from threading import Event
release = Event()
with ProxyOwner(Path(sys.argv[2]), None, sys.argv[3]) as owner:
    owner.publish('ready', endpoint='127.0.0.1:1')
    with owner.watch_stop(release.set):
        deadline = time.monotonic()+15
        while not release.wait(.05) and time.monotonic()<deadline:
            if (Path(sys.argv[2])/'.fixture-crash').exists():
                os._exit(7)
"""


class Runtime(ProxyRuntime):
    def _spawn(self, generation):
        child = subprocess.Popen([sys.executable, '-I', '-B', '-c', CHILD, str(BASE), str(self.pair), generation])
        self.children.append(child)
        return child


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.pair = self.home/'配对 1'
        self.pair.mkdir()
        config = self.pair/'proxy.json'
        config.write_text(json.dumps(dict(rpc_timeout_seconds=2,channel=dict(io_seconds=1,connect_seconds=1))))
        (self.pair/'pair.json').write_text(json.dumps(dict(schema='qmt.proxy-pair.v1',
                                    files={config.name:hashlib.sha256(config.read_bytes()).hexdigest()})))
        self.children = []
        self.addCleanup(self.reap)

    def reap(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)

    def window(self):
        window = Runtime(self.pair)
        window.children = self.children
        return window

    def wait(self, rt, state):
        until = time.monotonic()+5
        while time.monotonic()<until:
            result = rt.status()
            if result['state'] == state:
                return result
            time.sleep(.02)
        self.fail(f'未观察到 {state}, 当前 {result}')

    def test_windows_reopen_racing_start_restart_and_graceful_stop(self):
        first, second = self.window(), self.window()
        self.assertEqual(first.status()['state'],'stopped')
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda r:r.start(), (first,second)))
        self.assertEqual(results[0]['generation'],results[1]['generation'])
        self.assertEqual(len(self.children),1)
        alive = self.wait(second,'ready')
        self.assertEqual(alive['endpoint'],'127.0.0.1:1')
        changed = second.restart()
        self.assertNotEqual(changed['generation'],alive['generation'])
        # 旧窗口和过期停止收据都无法停止本次重启的下一代。
        (first.root/('stop-'+alive['generation'])).touch()
        third = self.window()
        self.assertEqual(self.wait(third,'ready')['generation'], changed['generation'])
        third.stop()
        self.wait(third,'stopped')
        self.assertEqual(third.stop()['state'],'stopped')

    def test_close_dialog_stops_only_on_confirmation_and_closes_after_success(self):
        from manager.desktop import Manager
        for answer in (True, False):
            with self.subTest(answer=answer):
                ui = Mock(busy=False, pair=self.pair)
                ui.runtime.status.return_value = dict(state='ready', pid=123, generation='observed')
                with patch('manager.desktop.messagebox.askokcancel', return_value=answer):
                    Manager.close(ui)
                if answer is True:
                    _, work, done = ui.job.call_args.args
                    work()
                    ui.runtime.stop_and_wait.assert_called_once_with('observed')
                    ui.root.destroy.assert_not_called()
                    done(None)
                    ui.root.after_idle.assert_called_once_with(ui.root.destroy)
                else:
                    ui.job.assert_not_called()
                    ui.root.destroy.assert_not_called()
        ui = Mock(busy=False)
        ui.runtime.status.side_effect = ValueError('fixture')
        with patch('manager.desktop.messagebox.showerror') as error:
            Manager.close(ui)
            error.assert_called_once()
        ui.job.assert_not_called()
        ui.root.destroy.assert_not_called()
        ui = Mock(busy=False)
        ui.runtime.status.return_value = dict(state='stopped', pid=None)
        Manager.close(ui)
        ui.root.destroy.assert_called_once()

    def test_close_waits_for_child_and_stale_confirmation_preserves_running_proxy(self):
        rt = self.window()
        started = rt.start()
        with self.assertRaisesRegex(RuntimeError, '重新启动'):
            rt.stop_and_wait(str(uuid4()))
        self.assertEqual(self.wait(rt, 'ready')['generation'], started['generation'])
        self.assertEqual(rt.stop_and_wait(started['generation'])['state'], 'stopped')
        self.assertIsNotNone(self.children[0].poll())

    def test_venv_launcher_and_interpreter_can_have_different_pids(self):
        rt = self.window()
        def spawn(generation):
            # 类似 Windows venv，launcher 等待实际承载 owner 的独立解释器。
            launch = "import subprocess,sys;sys.exit(subprocess.call(sys.argv[1:]))"
            child = subprocess.Popen([sys.executable,'-c',launch,sys.executable,'-I','-B','-c',CHILD,
                                      str(BASE),str(self.pair),generation])
            self.children.append(child)
            return child
        with patch.object(rt,'_spawn',side_effect=spawn):
            result = rt.start()
            self.assertNotEqual(result['pid'], self.children[0].pid)
            rt.stop()
            self.wait(rt,'stopped')

    def test_abrupt_exit_and_stale_receipt_cannot_target_other_instance(self):
        window = self.window()
        original = window.start()
        child = self.children[0]
        crash = self.pair/'.fixture-crash'
        crash.touch()
        child.wait(timeout=5)
        crash.unlink()
        status = self.wait(window,'faulted')
        self.assertIsNone(status['pid'])
        other = self.home/'other'
        other.mkdir()
        with ProxyOwner(other,None) as survivor:
            self.assertEqual(window.stop()['state'],'faulted')
            self.assertFalse(survivor.stop_request.exists())
            self.assertNotEqual(window.start()['generation'],original['generation'])
            window.stop()
            self.wait(window,'stopped')
            self.assertFalse(survivor.stop_request.exists())

    def test_direct_serve_competes_with_managed_start(self):
        rt = self.window()
        with ProxyOwner(self.pair,None) as owner:
            with self.assertRaisesRegex(RuntimeError,'持有'):
                with ProxyOwner(self.pair,None):
                    self.fail('同一配对有两个所有者')
            self.assertEqual(rt.start()['generation'], owner.generation)
            self.assertFalse(self.children)

    def test_logon_session_keeps_wire_identity_and_rejects_wrong_user_or_session_zero(self):
        profile = dict(schema='qmt.proxy-agent.v1',interactive_user_sid='test-sid')
        from proxy.pair import shm_transport
        from guanheng_qmt_shm_agent.transport import LocalTransport
        from shm.channel import transport_args
        rid = str(uuid4())
        cfg = dict(profile=profile, max_frame=2097152, max_pending=32, secret_hex='ab'*32,
                   route=dict(route_id=rid, executor_id='qmt-proxy',route_epoch=1),
                   transport=shm_transport(profile,rid,1,2097152))
        from guanheng_qmt_shm_agent import builtin_shm
        isolate_layout = patch.object(builtin_shm, 'sys', SimpleNamespace(platform='win32',version='AMD64'))
        isolate_layout.start()
        self.addCleanup(isolate_layout.stop)
        enrolled = LocalTransport(**transport_args(cfg)).shm_profile
        with patch.object(logon,'libraries',return_value=(None,None)), patch.object(logon,'current_user',return_value=(b'','test-sid')):
            with patch.object(logon,'current_session',return_value=5):
                actual = Channel(cfg)._transport().shm_profile
                self.assertEqual((actual.profile_hash,actual.name),(enrolled.profile_hash,enrolled.name))
                self.assertEqual((actual.session_id,enrolled.session_id),(5,1))
                with self.assertRaises(ValueError):
                    logon.interactive_session({'interactive_user_sid':'other'})
            with patch.object(logon,'current_session',return_value=0),self.assertRaises(ValueError):
                Channel(cfg)
        del profile['interactive_user_sid']
        with (patch.object(logon,'os',SimpleNamespace(name='nt')),
              patch.object(logon,'libraries',return_value=(None,None)),
              patch.object(logon,'current_session',return_value=1)):
            self.assertEqual(Channel(cfg)._transport().shm_profile.session_id,1)
            with patch.object(logon,'current_session',return_value=5), self.assertRaisesRegex(ValueError,'旧配对'):
                Channel(cfg)

    def test_real_grpc_instance_releases_on_managed_stop(self):
        mock_root = str(Path(__file__).parent/'mock_qmt')
        sys.path.insert(0,mock_root)
        self.addCleanup(sys.path.remove, mock_root)
        from local_proxy import serve
        from mock_terminal import AgentChannel
        from proxy.identity import credentials
        directory = self.home/'offline real serve'
        directory.mkdir()
        public = self.home/'public'
        profile = json.loads((BASE/'proxy/readonly.example.json').read_bytes())
        class ObservedAgent(AgentChannel):
            def connection_status(self):
                return self.generation, True, True

        agent = ObservedAgent(profile,BASE)
        credentials(lambda name,data:(directory/name).write_bytes(data), str(uuid4()))
        cfg = dict(workers=3,clients={},source_id='fixture',endpoint='127.0.0.1:0',channel={'profile':profile},
                   heartbeat_seconds=.1,quote_poll_seconds=.04,rpc_timeout_seconds=1,max_page_tokens=16,
                   page_ttl_seconds=60,page_size=8,reconnect_grace=1)
        with serve(directory,cfg,agent,public):
            rt = ProxyRuntime(directory,public)
            active = self.wait(rt,'ready')
            self.assertTrue(active['public_control'])
            self.assertEqual(rt.stop()['generation'],active['generation'])
            self.wait(rt,'stopped')
        status = json.loads((public/active['public_control']/'status.json').read_bytes())
        self.assertEqual(status['state'],'closed')

    @unittest.skipUnless(os.name=='nt','需要 Windows Shell COM 和内核命名对象')
    def test_real_startup_shortcut_long_paths_only_in_temp_and_real_mutex(self):
        # 重定向仅限测试进程，禁止触碰真实 Windows 登录启动目录。
        isolated = self.home/'test Startup'
        isolated.mkdir()
        explanation = 'long install path '+('ab'*42)
        entry = self.home/explanation/explanation/'qmt_proxy.py'
        with patch.object(autostart,'_startup_folder',return_value=isolated), patch.object(autostart,'ENTRY',entry):
            rt = self.window()
            self.assertGreater(len(autostart._spec(self.pair,rt.public_dir)[3]),260)
            rt.set_autostart(True)
            self.assertTrue(rt.autostart_enabled())
            rt.set_autostart(False)
            self.assertFalse(rt.autostart_enabled())
            self.assertEqual(list(isolated.iterdir()),[])
        kernel,security = logon.libraries()
        if not logon.current_session(kernel):
            self.skipTest('当前测试宿主未登录交互会话')
        _, sid = logon.current_user(kernel,security)
        cfg = dict(profile=dict(interactive_user_sid=sid),route=dict(route_id=str(uuid4())))
        with logon.interactive_route_owner(cfg),self.assertRaisesRegex(RuntimeError,'持有'):
            with logon.interactive_route_owner(cfg):
                self.fail('同一配对的副本取得了第二个 owner')
        with logon.interactive_route_owner(cfg):
            pass


if __name__ == '__main__':
    unittest.main()
