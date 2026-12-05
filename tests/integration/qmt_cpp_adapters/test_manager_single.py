"""单实例迁移、脱敏配置和初始化流程回归，全程使用本地临时配对。"""
from contextlib import closing
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'src/QmtAdapters'), str(ROOT/'connectors/qmt_shm/agent'), str(ROOT/'connectors/qmt_shm/host')]
from manager import configuration as cfg, setup
from proxy.manifest import build_manifest


def make_pair(target, profile):
    target.mkdir()
    (target/'proxy.json').write_text(json.dumps(dict(source_id='fixture',endpoint='127.0.0.1:18443',channel={'profile':profile})))
    (target/'client.json').write_text('{"endpoint":"localhost:18443"}')
    (target/'server.pem').write_text('test')
    (target/'strategy.py').write_text('# fixture')
    (target/'sdk').mkdir()
    (target/'sdk/fixture.py').write_text('')
    (target/'pair.json').write_text(json.dumps(build_manifest(target,'0'*64)))


class SingleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.qmt = self.home/'qmt'
        (self.qmt/'python').mkdir(parents=True)
        self.base = json.loads(setup.BASE_PROFILE.read_bytes())

    def test_legacy_three_column_registry_and_stale_activation(self):
        d = self.home/'manager-data'
        d.mkdir()
        pair = self.home/'pair'
        make_pair(pair,self.base)
        with closing(sqlite3.connect(d/'instances.sqlite3')) as db, db:
            db.execute('CREATE TABLE instances(pair TEXT PRIMARY KEY,qmt TEXT,model TEXT)')
            db.execute('INSERT INTO instances VALUES(?,?,?)',(str(pair),str(self.qmt),'Model'))
        registry = setup.Instances(d)
        self.assertEqual(len(registry.migration_rows()),1)
        registry.activate(pair,self.qmt,'Model','','',0)
        self.assertEqual(registry.default()[2],'Model')
        with self.assertRaises(ValueError):
            registry.activate(pair,self.qmt,'Stale','','',0)
        original = registry.default()
        (pair/'strategy.py').write_text('changed')
        with self.assertRaises(ValueError):
            registry.activate(pair,self.qmt,'Bad','','',1)
        self.assertEqual(registry.default(),original)
        (pair/'strategy.py').write_text('# fixture')
        (pair/'pair.json').write_text(json.dumps(dict(json.loads((pair/'pair.json').read_bytes()), frozen_sha256='1'*64)))
        with self.assertRaisesRegex(ValueError,'清单已变化'):
            registry.activate(pair,self.qmt,'Replaced','','',1)
        self.assertEqual(registry.default(),original)

    def test_legacy_global_registry_only_adopts_verified_local_installation(self):
        pair = self.home/'package/pair'
        pair.parent.mkdir()
        make_pair(pair,self.base)
        global_dir = self.home/'appdata/Guanheng/QmtProxyManager'
        global_dir.mkdir(parents=True)
        with closing(sqlite3.connect(global_dir/'instances.sqlite3')) as db, db:
            db.execute('CREATE TABLE instances(pair TEXT PRIMARY KEY,qmt TEXT,model TEXT)')
            db.execute('INSERT INTO instances VALUES(?,?,?)',(str(pair),str(self.qmt),'Prior'))
        with patch.dict('os.environ',LOCALAPPDATA=str(self.home/'appdata')):
            store = setup.Instances(pair.parent/'manager-data')
            self.assertEqual(store.migration_rows(), [(str(pair),str(self.qmt),'Prior')])
            self.assertEqual(setup.Instances(self.home/'other/manager-data').migration_rows(), [])

    def test_new_binding_name_and_preserved_existing_binding(self):
        from manager.capabilities import compose
        market = ['GetInstrument']
        profile = compose(self.base, market, [], 'TEST', 'simulation')
        self.assertEqual(profile['trade_binding']['binding_id'], 'stock-account')
        for name in ('account-read-demo', 'custom-binding'):
            profile['trade_binding'].update(binding_id=name, strategy_name='previous-strategy')
            edited = compose(profile, market, [], 'TEST', 'simulation')
            self.assertEqual(edited['trade_binding']['binding_id'], name)
            self.assertEqual(edited['trade_binding']['strategy_name'], 'previous-strategy')

    def test_portable_roundtrip_redacts_private_fields(self):
        loc = cfg.fields(self.home)
        profile = setup.account_profile(setup.BASE_PROFILE,'PRIVATE-ACCOUNT','live')
        profile.update(secret_hex='PRIVATE-SECRET', interactive_user_sid='S-PRIVATE')
        out = self.home/'settings.json'
        cfg.export_file(out,loc,profile)
        raw = out.read_text()
        self.assertNotIn('PRIVATE',raw)
        obj = cfg.parse(raw)
        self.assertNotIn('rules', json.loads(raw))
        legacy = dict(obj, schema='qmt.manager-settings.v1', rules={})
        self.assertEqual(cfg.parse(json.dumps(legacy)), obj)
        legacy['rules'] = {'510300.SH': {}}
        with self.assertRaisesRegex(ValueError,'旧配置'):
            cfg.parse(json.dumps(legacy))
        self.assertTrue(obj['account_required'])
        self.assertEqual(obj['environment'],'live')
        self.assertFalse(cfg.difference(obj,cfg.portable(loc,profile)))
        with self.assertRaises(ValueError):
            cfg.parse(json.dumps(dict(obj, secret_hex='invalid')))
        pair = self.home/'pair'
        make_pair(pair,self.base)
        with self.assertRaises(ValueError):
            cfg.export_file(pair/'proxy.json',loc,profile)

    def test_initialization_reuse_restart_and_import_preview(self):
        import tkinter as tk
        from manager.desktop import Manager
        try:
            gui = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        gui.withdraw()
        self.addCleanup(gui.destroy)
        pair = self.home/'pair'
        make_pair(pair,self.base)
        source = (pair/'strategy.py').read_bytes()
        with patch('manager.desktop.ROOT',self.home), patch.object(Manager,'read_status'), patch('manager.onboarding.confirm',return_value=True):
            ui = Manager(gui)
            self.assertIsNotNone(ui.form)
            self.assertEqual(ui.form.reuse,pair)
            self.assertEqual(ui.form.choice_mode.get(),'reuse')
            ui.form.advance_choice()
            self.assertFalse(ui.shell.winfo_manager())
            ui.job = lambda _,fn,done:done(fn())
            ui.form.values['qmt'].set(str(self.qmt))
            ui.form.submit()
            self.assertIsNone(ui.form)
            self.assertEqual(ui.settings_page.winfo_manager(),'pack')
            self.assertEqual(ui.section.get(),'QMT Agent')
            with self.assertRaisesRegex(ValueError,'先在 QMT'):
                ui.install()
            ui.toggle_settings()
            self.assertEqual(ui.overview.winfo_manager(),'pack')
            self.assertFalse(ui.settings_page.winfo_manager())
            ui.navigation.invoke()
            self.assertFalse(ui.overview.winfo_manager())
            self.assertEqual(list(ui.sections),
                             ['账户与能力','QMT Agent','客户端与权限','网络设置','常规'])
            self.assertEqual(ui.settings_page.winfo_manager(),'pack')
            ui.section.set('网络设置')
            ui.select_section()
            self.assertEqual(ui.sections['网络设置'].winfo_manager(),'pack')
            ui.toggle_settings()
            self.assertEqual(ui.overview.winfo_manager(),'pack')
            self.assertEqual(Path(ui.db.default()[0]),pair)
            ui.reload()
            self.assertIsNone(ui.form)
            settings = self.home/'export.json'
            with patch('manager.desktop.filedialog.asksaveasfilename',return_value=str(settings)):
                ui.export_settings()
            obj = json.loads(settings.read_bytes())
            obj['model']='Edited'
            settings.write_text(json.dumps(obj))
            with patch('manager.onboarding.filedialog.askopenfilename',return_value=str(settings)):
                ui.import_settings()
            self.assertEqual(ui.model,'WT_QMT_PROXY')
            self.assertEqual(ui.form.values['model'].get(),'Edited')
            with patch('manager.onboarding.confirm',side_effect=AssertionError('重复确认')):
                ui.form.submit()
            self.assertEqual(ui.model,'Edited')
            self.assertEqual(Path(ui.db.default()[0]),pair)
            self.assertEqual((pair/'strategy.py').read_bytes(),source)

    def test_dashboard_counts_streams_and_expires_stale_evidence(self):
        import time
        import tkinter as tk
        from manager.desktop import Manager
        try:
            gui = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        gui.withdraw()
        self.addCleanup(gui.destroy)
        pair = self.home/'pair'
        make_pair(pair,self.base)
        store = setup.Instances(self.home/'manager-data')
        store.activate(pair,self.qmt,'Model','','',0)
        state = dict(pid=7,state='ready',generation='generation',public_control='generation',trade_mode_scope='instance',
                     components={'qmt_agent_link':{'state':'starting'}})
        activity = dict(pid=7,control_id='generation',published_at_ms=int(time.time()*1000),
                        clients={'one':{'active_streams':2}},last_success_ms={'ListOrders':1000,'QueryBars':3000})
        with patch('manager.desktop.ROOT',self.home), patch('manager.desktop.read_activity',return_value=activity), \
                patch('manager.desktop.ProxyRuntime.status',return_value=state), \
                patch('manager.desktop.ProxyRuntime.autostart_enabled',return_value=False), \
                patch('manager.desktop.identity.list_clients',return_value=[]):
            ui = Manager(gui)
            ui.notice.set('正在启动 Proxy…')
            ui.runtime_done({'state':'starting','detail':'Proxy 启动中'})
            ui.refresh()
            self.assertEqual(ui.notice.get(),'')
            self.assertEqual(ui.status_cards['Proxy 服务'].cget('text'),'运行中')
            self.assertEqual(ui.status_cards['WT 客户端'].cget('text'),'2 个活动流')
            self.assertEqual(ui.status_cards['QMT Agent'].cget('text'),'等待握手')
            self.assertEqual(ui.activity.get_children(),('QueryBars','ListOrders'))
            activity['control_id'] = 'prior'
            ui.refresh()
            self.assertEqual(ui.status_cards['WT 客户端'].cget('text'),'暂无活动观测')
            self.assertFalse(ui.activity.exists('QueryBars'))

            # 保存只改下次启动配置，用户主动选择重启才提示中断当前连接。
            ui.job = lambda _,work,done:done(work())
            ui.network_values['port'].set('18444')
            with patch('manager.desktop.network.save_settings') as save, patch(
                    'manager.desktop.messagebox.askyesno',return_value=False) as ask, patch.object(ui.runtime,'restart') as restart:
                ui.save_network_form()
                save.assert_called_once()
                ask.assert_not_called()
                self.assertEqual(ui.network_restart.winfo_manager(),'pack')
                ui.apply_network_restart()
                ask.assert_called_once()
                self.assertIs(ask.call_args.kwargs['parent'],gui)
                restart.assert_not_called()

    def test_existing_bound_query_pair_upgrades_on_save_without_rules(self):
        import tkinter as tk
        from manager.desktop import Manager
        from proxy.trade_mode import current, unavailable_reason
        try:
            gui = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        gui.withdraw()
        self.addCleanup(gui.destroy)
        old = setup.account_profile(setup.BASE_PROFILE,'sample','live')
        old.update(writes_enabled=False, operations=[op for op in old['operations']
                                                   if op not in ('PlaceLimitOrder','CancelOrder')])
        original = self.home/'pair'
        make_pair(original,old)
        sdk = self.home/'pythonw.exe'
        sdk.touch()
        store = setup.Instances(self.home/'manager-data')
        store.activate(original,self.qmt,'Model',str(sdk),str(sdk),0)
        def generate(path,*args,approved_profile):
            make_pair(path,json.loads(approved_profile))
        with patch('manager.desktop.ROOT',self.home), patch.object(Manager,'read_status'), patch(
                'manager.onboarding.confirm',side_effect=AssertionError('重复确认')), patch('manager.onboarding.new_pair',side_effect=generate):
            ui = Manager(gui)
            ui.job = lambda _,fn,done:done(fn())
            self.assertTrue(unavailable_reason(ui.active_profile()))
            ui.open_form()
            ui.form.submit()
            self.assertEqual(ui.pair,original)
            ui.open_form(profile=ui.active_profile())
            ui.form.submit()
            self.assertNotEqual(ui.pair,original)
            self.assertFalse(unavailable_reason(ui.active_profile()))
            self.assertNotIn('symbol_rules',ui.active_profile()['trade_binding'])
            self.assertFalse(current(ui.pair,'fixture'))

    def test_new_install_and_failed_then_successful_repair(self):
        import tkinter as tk
        from manager.desktop import Manager
        try:
            gui = tk.Tk()
        except tk.TclError as exc:
            self.skipTest(str(exc))
        gui.withdraw()
        self.addCleanup(gui.destroy)
        sdk = self.qmt/'bin.x64/pythonw.exe'
        sdk.parent.mkdir()
        sdk.touch()
        def generate(path,*args,approved_profile):
            make_pair(path,json.loads(approved_profile))
        with patch('manager.desktop.ROOT',self.home), patch.object(Manager,'read_status'), patch('manager.onboarding.confirm',side_effect=AssertionError('重复确认')):
            ui = Manager(gui)
            self.assertIsNone(ui.form.reuse)
            ui.form.advance_choice()
            self.assertTrue(ui.form.draft_switch.instate(['disabled']))
            ui.form.editor.account.set('onboarding-test')
            self.assertFalse(ui.form.draft_switch.instate(['disabled']))
            ui.form.draft_switch.invoke()
            self.assertTrue(ui.form.draft_write.get())
            ui.form.editor.environment.set('live')
            self.assertFalse(ui.form.draft_write.get())
            ui.form.editor.account.set('')
            self.assertTrue(ui.form.draft_switch.instate(['disabled']))
            ui.job = lambda _,fn,done:done(fn())
            ui.form.values['qmt'].set(str(self.qmt))
            self.assertEqual(ui.form.values['sdk'].get(),str(sdk))
            with patch('manager.onboarding.new_pair',side_effect=generate):
                ui.form.submit()
            original = ui.db.default()
            ui.section.set('账户与能力')
            ui.select_section()
            self.assertIsNone(ui.form)
            self.assertEqual(ui.account_form.save_button.cget('text'),'保存配置')
            ui.account_form.editor.account.set('synthetic')
            self.assertEqual(ui.account_form.save_button.cget('text'),'保存并生成新配对')
            self.assertIn('更新 QMT Agent',ui.account_form.impact.cget('text'))
            self.assertIn('客户端凭据',ui.account_form.impact.cget('text'))
            self.assertTrue(ui.account_form.draft_switch.instate(['!disabled']))
            ui.account_form.draft_switch.invoke()
            self.assertTrue(ui.account_form.draft_write.get())
            ui.account_form.lock_fields(True)
            ui.account_form.draft_switch.invoke()
            self.assertTrue(ui.account_form.draft_write.get())
            ui.account_form.lock_fields(False)
            self.assertTrue(ui.account_form.draft_switch.instate(['!disabled']))
            from proxy.trade_mode import current
            self.assertFalse(current(Path(original[0]),'fixture'))
            with patch('manager.onboarding.messagebox.askyesno',return_value=False):
                ui.account_form.submit()
            self.assertEqual(ui.db.default(),original)
            with patch('manager.onboarding.messagebox.askyesno',return_value=True), patch('manager.onboarding.new_pair',side_effect=ValueError('sdk failed')), self.assertRaisesRegex(ValueError,'sdk failed'):
                ui.account_form.submit()
            self.assertEqual(ui.db.default(),original)
            with patch('manager.onboarding.messagebox.askyesno',return_value=True), patch('manager.onboarding.new_pair',side_effect=generate):
                ui.account_form.submit()
            self.assertIn('更新 QMT Agent',ui.notice.get())
            self.assertIn(ui.model,ui.notice.get())
            self.assertTrue(current(ui.pair,'fixture'))
            self.assertFalse(current(Path(original[0]),'fixture'))
            self.assertEqual(ui.section.get(),'QMT Agent')
            self.assertNotEqual(ui.db.default()[0],original[0])
            self.assertTrue((Path(original[0])/'strategy.py').exists())
            self.assertEqual(ui.active_profile()['trade_binding']['account_id'],'synthetic')
            self.assertIsNone(ui.form)
            writable_pair = ui.pair
            ui.account_form.editor.environment.set('live')
            self.assertIn('更新 QMT Agent',ui.account_form.impact.cget('text'))
            self.assertFalse(ui.account_form.draft_write.get())
            ui.account_form.editor.account.set('')
            self.assertTrue(ui.account_form.draft_switch.instate(['disabled']))
            self.assertIn('更新 QMT Agent',ui.account_form.impact.cget('text'))
            with patch('manager.onboarding.new_pair',side_effect=generate):
                ui.account_form.submit()
            self.assertTrue(current(writable_pair,'fixture'))
            self.assertFalse(current(ui.pair,'fixture'))
            self.assertIn('更新 QMT Agent',ui.notice.get())
