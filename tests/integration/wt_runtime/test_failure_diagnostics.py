"""原CLI普通异常丢失原因的离线回归；全程无Host/Scan/SHM实例。"""
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'apps/wt_runtime'))
from guanheng_wt_runtime import __main__ as cli, managed_local_process
from guanheng_wt_runtime.runtime_diagnostics import flush_process_logs


class OfflineRuntime:
    def __init__(self):
        self.closed=False
        self.close_calls=[]
    def start(self,deadline):return True
    def status(self):
        return dict(schema='guanheng.wt-runtime-status.v1',state='closed' if self.closed else 'ready',
            error_code=None,ready=not self.closed,components={})
    def wait_close_request(self,timeout):return self.closed
    def check(self):self.closed=True;return True
    def request_close(self):self.closed=True
    def close(self,timeout):self.close_calls.append(timeout);self.closed=True;return True


@unittest.skipUnless(os.name == 'nt', '独立 WT 入口使用 Windows 固定卷和实例锁')
class FailureDiagnostics(unittest.TestCase):
    @contextmanager
    def control_root(self):
        # 临时目录代表旧部署卷，实际固定卷、路径、实例锁及文件替换仍走原入口。
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(managed_local_process, 'on_legacy_service_volume',
                              side_effect=lambda path: path.is_relative_to(root)):
                try:
                    yield root
                finally:
                    self.assertTrue(flush_process_logs(5))

    def test_real_windows_replace_denied_preserves_health_and_normal_close(self):
        with self.control_root() as root:
            directory=Path(root)/str(uuid4());runtime=OfflineRuntime();captured=[]
            original=cli.replace_status
            def deny_once(candidate,target):
                if target.exists() and not captured:
                    # Python普通读句柄不授删除共享，直接触发原ReplaceFileW失败；释放后原finally可收尾。
                    with target.open('rb'):
                        try:original(candidate,target)
                        except OSError as error:captured.append(error);raise
                    self.fail('Windows replacement should be denied by this read handle')
                return original(candidate,target)
            configuration=SimpleNamespace(instance_id=str(uuid4()),startup_seconds=1,stop_seconds=1)
            with patch.object(cli,'Runtime',return_value=runtime),patch.object(cli,'replace_status',side_effect=deny_once):
                result=cli.run(configuration,'a'*64,directory,str(uuid4()))
            self.assertEqual(result,0)
            self.assertEqual(runtime.close_calls,[1])
            closed=json.loads((directory/'closed.json').read_bytes())
            self.assertEqual(set(closed),{'schema','control_id','instance_id','pid',
                'configuration_sha256','components_closed','error_code','status'})
            self.assertIsNone(closed['error_code'])
            self.assertTrue(closed['components_closed'])
            self.assertEqual(json.loads((directory/'status.json').read_bytes())['state'],'closed')
            pending=list(directory.glob('.status.json.*'))
            self.assertEqual(pending,[])
            self.assertEqual(captured[0].winerror,32)
            self.assertFalse((directory/'failure.json').exists())
            self.assertFalse((directory/'diagnostic.json').exists())

    def _run(self, runtime, directory, *, publish=None):
        configuration=SimpleNamespace(instance_id=str(uuid4()),startup_seconds=1,stop_seconds=1)
        with patch.object(cli,'Runtime',return_value=runtime):
            if publish is None:return cli.run(configuration,'a'*64,directory,str(uuid4()))
            with patch.object(cli,'_publish',side_effect=publish):
                return cli.run(configuration,'a'*64,directory,str(uuid4()))

    def test_normal_run_has_original_receipt_and_no_diagnostic(self):
        with self.control_root() as root:
            directory=Path(root)/str(uuid4());runtime=OfflineRuntime()
            self.assertEqual(self._run(runtime,directory),0)
            self.assertEqual(runtime.close_calls,[1])
            self.assertTrue((directory/'closed.json').exists())
            self.assertFalse((directory/'failure.json').exists())
            self.assertFalse((directory/'diagnostic.json').exists())
            self.assertEqual({p.name for p in directory.iterdir()},{'status.json','ready.json','closed.json'})

    def test_status_snapshot_exception_is_distinct_from_file_publication(self):
        class SnapshotFail(OfflineRuntime):
            def __init__(self):super().__init__();self.snapshots=0
            def status(self):
                self.snapshots+=1
                if self.snapshots==2:raise OSError(errno.EIO,'private snapshot detail')
                return super().status()
        with self.control_root() as root:
            directory=Path(root)/str(uuid4())
            self.assertEqual(self._run(SnapshotFail(),directory),2)
            value=json.loads((directory/'diagnostic.json').read_bytes())
            self.assertEqual(value['failure']['phase'],'loop_status_snapshot')
            self.assertEqual(list(directory.glob('.status.json.*')),[])

    def test_custom_exception_name_message_cause_and_path_never_enter_diagnostic(self):
        secret='SECRET_ACCOUNT_AND_TOKEN'
        class Failing(OfflineRuntime):
            def check(self):
                custom=type(secret,(Exception,),{})
                raise custom(secret) from ValueError(secret)
        with self.control_root() as root:
            directory=Path(root)/str(uuid4());runtime=Failing()
            self.assertEqual(self._run(runtime,directory),2)
            raw=(directory/'diagnostic.json').read_text()
            self.assertNotIn(secret,raw)
            self.assertNotIn(str(directory),raw)
            event=json.loads(raw)['failure']
            self.assertEqual(event,dict(phase='component_check',exception_type='Exception',errno=None,winerror=None))

    def test_first_error_is_persisted_while_original_cleanup_is_in_progress(self):
        class Failing(OfflineRuntime):
            def check(self):raise OSError(errno.EIO,'private trigger')
            def close(self,timeout):
                self.assert_early_log()
                return super().close(timeout)
        with self.control_root() as root:
            directory=Path(root)/str(uuid4())
            runtime=Failing()

            def assert_early_log():
                self.assertTrue(flush_process_logs(5))
                raw=(directory.parent/'process-events.jsonl').read_text(encoding='utf8')
                self.assertNotIn('private trigger',raw)
                events=[json.loads(row) for row in raw.splitlines()]
                self.assertEqual(len(events),1)
                ready=json.loads((directory/'ready.json').read_bytes())
                event=events[0]
                self.assertEqual((event['event'],event['control_id'],event['pid']),
                                 ('runtime_exception',ready['control_id'],ready['pid']))
                self.assertEqual((event['phase'],event['errno']),('component_check',errno.EIO))
                self.assertTrue(event['captured_at'].endswith('+00:00'))
                self.assertEqual([frame['file'] for frame in event['frames']],['__main__.py'])
                self.assertTrue(all(frame['line'] > 0 for frame in event['frames']))
                self.assertFalse((directory/'diagnostic.json').exists())

            runtime.assert_early_log=assert_early_log
            self.assertEqual(self._run(runtime,directory),2)
            self.assertTrue((directory/'diagnostic.json').exists())

    def test_diagnostic_write_failure_keeps_original_failure_and_close(self):
        class Failing(OfflineRuntime):
            def check(self):raise ValueError('private error')
        original=cli._publish;attempts=[]
        def publish(directory,name,value,**kwargs):
            attempts.append(name)
            if name=='diagnostic.json':raise OSError(errno.EACCES,'private path')
            return original(directory,name,value,**kwargs)
        with self.control_root() as root:
            directory=Path(root)/str(uuid4());runtime=Failing()
            self.assertEqual(self._run(runtime,directory,publish=publish),2)
            self.assertEqual(runtime.close_calls,[1])
            self.assertTrue(json.loads((directory/'failure.json').read_bytes())['components_closed'])
            self.assertEqual(attempts.count('diagnostic.json'),1)
            self.assertEqual(attempts[-2:],['failure.json','diagnostic.json'])

    def test_cleanup_failure_propagates_original_and_preserves_first_failure(self):
        class Failing(OfflineRuntime):
            def check(self):raise ValueError('private trigger')
            def close(self,timeout):raise OSError(errno.EIO,'private close path')
        with self.control_root() as root:
            directory=Path(root)/str(uuid4())
            # 原close抛异常会跳过原信号恢复；替身避免测试自身改变进程的真实信号处理器。
            with patch.object(cli.signal,'signal',return_value=None):
                with self.assertRaises(OSError) as raised:self._run(Failing(),directory)
            self.assertEqual(raised.exception.errno,errno.EIO)
            value=json.loads((directory/'diagnostic.json').read_bytes())
            self.assertEqual(value['failure']['phase'],'component_check')
            self.assertEqual(value['cleanup_failure']['phase'],'runtime_close')
            self.assertEqual(value['cleanup_failure']['errno'],errno.EIO)
            self.assertFalse((directory/'closed.json').exists())

    def test_caught_background_close_error_keeps_first_error_and_cleanup_evidence(self):
        class Failing(OfflineRuntime):
            def check(self):raise ValueError('private primary failure')
        def stop_background(timeout):
            # 正常关闭接住后台写盘故障，首错与该清理错误仍须分别落在原日志及诊断里。
            raise OSError(errno.ENOSPC,'private cleanup detail')
        background=SimpleNamespace(submit=lambda value: None,stop=stop_background)
        with self.control_root() as root:
            directory=Path(root)/str(uuid4());runtime=Failing()
            with patch.object(cli,'BackgroundSnapshotPublisher',return_value=background):
                self.assertEqual(self._run(runtime,directory),2)
            value=json.loads((directory/'diagnostic.json').read_bytes())
            self.assertEqual(value['failure']['phase'],'component_check')
            self.assertEqual(value['failure']['exception_type'],'ValueError')
            self.assertEqual(value['cleanup_failure']['phase'],'loop_status_publish')
            self.assertEqual(value['cleanup_failure']['errno'],errno.ENOSPC)
            self.assertTrue(flush_process_logs(5))
            events=[json.loads(row) for row in (directory.parent/'process-events.jsonl').read_text().splitlines()]
            self.assertEqual([event['phase'] for event in events],['component_check','loop_status_publish'])
            self.assertNotIn('private',json.dumps(value)+json.dumps(events))
            self.assertEqual(runtime.close_calls,[1])
            self.assertTrue(json.loads((directory/'failure.json').read_bytes())['components_closed'])
            self.assertFalse((directory/'closed.json').exists())

    def test_same_background_failure_rethrown_at_stop_is_recorded_once(self):
        failure=OSError(errno.ENOSPC,'private first write error')
        def rethrow(*args):raise failure
        # 真实后台发布者submit/stop会再次抛出同一个_failure，传播本身不形成新故障。
        background=SimpleNamespace(submit=rethrow,stop=rethrow)
        with self.control_root() as root:
            directory=Path(root)/str(uuid4())
            with patch.object(cli,'BackgroundSnapshotPublisher',return_value=background):
                self.assertEqual(self._run(OfflineRuntime(),directory),2)
            value=json.loads((directory/'diagnostic.json').read_bytes())
            self.assertEqual(value['failure']['errno'],errno.ENOSPC)
            self.assertIsNone(value['cleanup_failure'])
            self.assertTrue(flush_process_logs(5))
            events=[json.loads(row) for row in (directory.parent/'process-events.jsonl').read_text().splitlines()]
            self.assertEqual(len(events),1)

    def test_component_failure_result_is_not_changed_into_an_exception(self):
        class Failing(OfflineRuntime):
            def check(self):return False
        with self.control_root() as root:
            directory=Path(root)/str(uuid4());runtime=Failing()
            self.assertEqual(self._run(runtime,directory),2)
            self.assertEqual(json.loads((directory/'failure.json').read_bytes())['error_code'],'component_runtime')
            self.assertFalse((directory/'diagnostic.json').exists())


if __name__=='__main__':unittest.main()
