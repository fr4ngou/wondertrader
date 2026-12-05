"""测试公开状态快照、实际源采集与 HFT 回调；账户和终端使用替身。"""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
ADAPTER = ROOT/'src/QmtAdapters'
sys.path.insert(0,str(ADAPTER))
from proxy import public_status as ps
from proxy.activity import Activity, read_activity


def read_status(root):
    pointer = json.loads((root/'CURRENT.json').read_bytes())
    return pointer, json.loads(Path(pointer['wt_status_file']).read_bytes())


def wait_state(root, predicate):
    until = time.monotonic() + 4
    while True:
        try:
            _, value = read_status(root)
            if predicate(value):
                return value
        except FileNotFoundError:
            pass
        except PermissionError:
            # Windows 替换正在发布的快照时，重读同一代文件，沿用原等待期限。
            if os.name != 'nt' or time.monotonic() >= until:
                raise
        if time.monotonic() >= until:
            raise AssertionError('public status did not reach expected state')
        time.sleep(.01)


class PublicStateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)/'public'
        self.digest = ps.configuration_digest(b'local-only-credential')

    def publisher(self, role='qmt_proxy', **kwargs):
        return ps.PublicStatus(self.root, role, configuration_sha256=self.digest, **kwargs)

    def test_lifecycle_restart_schema_and_privacy(self):
        with patch.object(ps,'_REFRESH_SECONDS',.03), self.publisher() as pub:
            first, snapshot = read_status(self.root)
            self.assertEqual(snapshot['state'],'starting')
            self.assertEqual(set(first),{'schema','wt_control_id','wt_instance_id','wt_configuration_sha256','wt_status_file'})
            pub.update('ready',{'qmt_proxy':'ready','qmt_agent_link':'ready','private_account_id':'local-only-credential',
                                'qmt_report_source':{'credentials': 'local-only-credential'}})
            value = wait_state(self.root,lambda v:v['ready'])
            self.assertEqual(set(value),{'schema','instance_id','control_id','configuration_sha256','state','ready',
                                        'components','pid','published_at_ms'})
            self.assertEqual(set(value['components']),{'qmt_proxy','qmt_agent_link'})
            self.assertEqual(set(value['components']['qmt_agent_link']),{'state','ready','pending','forced'})
            wait_state(self.root,lambda v:v['published_at_ms']>value['published_at_ms'])
            self.assertNotIn('local-only-credential',repr(first)+repr(value))
            with self.assertLogs(level='WARNING'), self.publisher():
                self.assertEqual(read_status(self.root)[0],first)
        self.assertEqual(read_status(self.root)[1]['state'],'closed')
        with self.publisher() as successor:
            second, _ = read_status(self.root)
            self.assertNotEqual(first['wt_control_id'],second['wt_control_id'])
            self.assertEqual(first['wt_instance_id'],second['wt_instance_id'])
            self.assertEqual(json.loads(Path(first['wt_status_file']).read_bytes())['state'],'closed')
        with self.assertLogs(level='WARNING'), self.publisher('wtpy_channel'):
            self.assertEqual(read_status(self.root)[0],second)

    def test_activity_separates_private_clients_public_reads_and_idle_heartbeats(self):
        pair = self.root.parent/'private'
        pair.mkdir()
        activity = Activity()
        activity.record('private-client',stream_delta=1)
        activity.record('private-client')  # 心跳不会生成任何实际行情的成功记录。
        self.assertEqual(activity.snapshot()['last_success_ms'],{})
        activity.record('private-client','QueryBars')
        activity.record('private-client','PlaceLimitOrder')
        observer = ps.ProxyStatus(SimpleNamespace(connection_status=lambda:(1,True,True)),
                                  SimpleNamespace(activity=activity,pair_directory=pair,trade_worker=None))
        with self.publisher() as pub:
            pub.update('ready',{'qmt_proxy':'ready'})
            pub.observe(observer)
            snapshot = wait_state(self.root,lambda v:'activity' in v['components']['qmt_proxy'])
            public = snapshot['components']['qmt_proxy']['activity']
            self.assertEqual(public['active_streams'],1)
            self.assertEqual(set(public['last_success_ms']),{'QueryBars'})
            self.assertNotIn('private-client',repr(snapshot))
            private = read_activity(pair)
            self.assertEqual(private['control_id'],snapshot['control_id'])
            self.assertEqual(private['pid'],snapshot['pid'])
            self.assertEqual(private['clients']['private-client']['active_streams'],1)
            activity.record('private-client',stream_delta=-1)
            self.assertEqual(observer.activity(pub.control)['active_streams'],0)

    def test_private_overlap_and_publication_failure_isolation(self):
        private = self.root/'pair'
        private.mkdir(parents=True)
        with self.assertLogs(level='WARNING'), self.publisher(private_dirs=[private]) as disabled:
            disabled.update('ready')
        self.assertFalse((self.root/'CURRENT.json').exists())
        root = self.root/'public-sibling'
        with patch.object(ps,'_REFRESH_SECONDS',.03):
            with patch.object(ps,'_write',side_effect=PermissionError('credential-must-not-be-logged')):
                with self.assertLogs(level='WARNING') as log:
                    with ps.PublicStatus(root,'qmt_proxy',configuration_sha256=self.digest) as pub:
                        pub.update('ready',{'qmt_proxy':'ready'})
                        self.assertFalse((root/'CURRENT.json').exists())
                self.assertNotIn('credential-must-not-be-logged',repr(log.output))
        other = self.root/'transient'
        with ps.PublicStatus(other,'qmt_proxy',configuration_sha256=self.digest) as pub:
            with patch.object(ps,'_write',side_effect=PermissionError()), self.assertLogs(level='WARNING'):
                pub._publish()
            pub.update('ready',{'qmt_proxy':'ready'})
            wait_state(other,lambda v:v['ready'])

    def test_hft_callbacks_are_independent_of_engine_lifecycle(self):
        class Hft:
            def __init__(self,name):
                self.name=name
        wtpy=SimpleNamespace(BaseHftStrategy=Hft,EngineType=object,WtEngine=object)
        spec=importlib.util.spec_from_file_location('hft_status_test',ADAPTER/'examples/wtpy_channel.py')
        module=importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules,{'wtpy':wtpy}):
            spec.loader.exec_module(module)
        with self.assertRaisesRegex(RuntimeError,'private failure'), self.publisher('wtpy_channel') as pub:
            strategy=module.Observer(pub)
            pub.update('ready')
            wait_state(self.root,lambda v:v['ready'] and not v['components']['wtpy_channel']['ready'])
            strategy.on_channel_ready(object())
            wait_state(self.root,lambda v:v['components']['wtpy_channel']['ready'])
            strategy.on_channel_lost(object())
            wait_state(self.root,lambda v:v['ready'] and v['components']['wtpy_channel']['state']=='faulted')
            strategy.on_channel_ready(object())
            wait_state(self.root,lambda v:v['components']['wtpy_channel']['ready'])
            raise RuntimeError('private failure')
        _, final=read_status(self.root)
        self.assertEqual(final['state'],'faulted')
        self.assertNotIn('private failure',repr(final))

    def test_wtpy_command_runs_read_only_and_publishes_to_selected_directory(self):
        root = self.root.parent
        pair, build, source, output = root/'secret-pair',root/'build',root/'wtpy',root/'private-run'
        for directory in (pair,build,source/'demos/hft_fut',source/'demos/common'):
            directory.mkdir(parents=True)
        (source/'demos/hft_fut/logcfg.yaml').write_text('fixture: true')
        (build/'TraderQmtProxy.dll').touch()
        profile=json.loads((ADAPTER/'proxy/account-reports.readonly.example.json').read_bytes())
        (pair/'proxy.json').write_text(json.dumps({'source_id':'fixture','channel':{'profile':profile}}))
        (pair/'client.json').write_text(json.dumps({'timeout_ms':500,'cert_file':'private-cert-sentinel'}))
        entry = ADAPTER/'examples/wtpy_channel.py'
        test = self

        class Engine:
            def __init__(self,mode,**kwargs):
                pass
            def init(self,common,path):
                fixture=json.loads(Path(path).read_bytes())
                test.assertFalse(fixture['traders'][0]['writes_enabled'])
                test.assertEqual(fixture['parsers'],[])
            def commitConfig(self):
                pass
            def add_hft_strategy(self,strategy,trader):
                self.strategy=strategy
            def run(self,asynchronous):
                test.assertTrue(asynchronous)
                self.strategy.on_channel_ready(self)
            def release(self):
                pass
        class Strategy:
            def __init__(self,name):
                self.name=name
        library=SimpleNamespace(BaseHftStrategy=Strategy,EngineType=SimpleNamespace(ET_HFT=1),WtEngine=Engine)
        argv=list(map(str,[entry,'--pair',pair,'--build',build,'--wtpy-root',source,'--output',output,
                           '--public-status-dir',self.root,'--observe-seconds','.05']))
        spec=importlib.util.spec_from_file_location('hft_entry_status_test',entry)
        module=importlib.util.module_from_spec(spec)
        original=Path.cwd()
        try:
            with patch.dict(sys.modules,{'wtpy':library}), patch.object(sys,'argv',argv):
                spec.loader.exec_module(module)
                module.main()
        finally:
            os.chdir(original)
        _, value=read_status(self.root)
        self.assertEqual(value['state'],'closed')
        self.assertEqual(value['components']['wtpy_channel']['state'],'closed')
        self.assertNotIn('private-cert-sentinel',repr(value))

    def test_real_serve_tracks_agent_and_caught_up_source(self):
        mock_root=Path(__file__).resolve().parent/'mock_qmt'
        sys.path[:0]=[str(mock_root),str(ROOT/'connectors/qmt_shm/agent'),str(ROOT/'connectors/qmt_shm/host')]
        from local_proxy import serve
        from mock_terminal import AgentChannel,BINDING
        from proxy.identity import credentials
        from shm.channel import SourceError

        class ToggleChannel(AgentChannel):
            online=threading.Event()
            def connection_status(self):
                return self.generation, self.online.is_set(), True
            def call(self,operation,args,deadline):
                if not self.online.is_set():
                    raise SourceError('UNAVAILABLE')
                return super().call(operation,args,deadline)
        directory=self.root.parent/'private'
        directory.mkdir()
        base=json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
        extra=json.loads((ADAPTER/'proxy/account-reports.readonly.example.json').read_bytes())
        extra['trade_binding'].update(account_id='private-account-sentinel',binding_id=BINDING)
        extra['account_binding']['account_id']='private-account-sentinel'
        profile=dict(base,**extra)
        profile['operations']=base['operations']+extra['operations']
        channel=ToggleChannel(profile,ADAPTER)
        channel.terminal.account='private-account-sentinel'
        channel.generation=0
        credentials(lambda name,data:(directory/name).write_bytes(data),str(uuid4()))
        cfg=dict(workers=3,clients={},source_id='private-source-sentinel',endpoint='127.0.0.1:0',channel={'profile':profile},
                 heartbeat_seconds=.08,quote_poll_seconds=.04,rpc_timeout_seconds=1,max_page_tokens=16,
                 page_ttl_seconds=60,page_size=8,reconnect_grace=1)
        with patch.object(ps,'_REFRESH_SECONDS',.03):
            with serve(directory,cfg,channel,self.root):
                wait_state(self.root,lambda v:v['ready'] and v['components']['qmt_agent_link']['state']=='starting')
                channel.generation=1
                channel.online.set()
                value=wait_state(self.root,lambda v:v['components'].get('qmt_report_source',{}).get('ready') is True)
                self.assertTrue(value['components']['qmt_agent_link']['ready'])
                self.assertNotIn('private-',repr(value))
                channel.online.clear()
                value=wait_state(self.root,lambda v:v['components']['qmt_agent_link']['state']=='faulted')
                self.assertFalse(value['components']['qmt_report_source']['ready'])
                self.assertTrue(value['components']['qmt_proxy']['ready'])
        self.assertEqual(read_status(self.root)[1]['state'],'closed')
