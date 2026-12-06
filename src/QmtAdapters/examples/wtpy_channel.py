"""通过 wtpy_windows.py 启动只读 HFT 观察策略，输出 WT 通道事件。"""
import argparse
import json
import os
from pathlib import Path
import shutil
import threading
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from proxy import trade_mode
from proxy.public_status import PublicStatus, configuration_digest

from wtpy import BaseHftStrategy, EngineType, WtEngine


class Observer(BaseHftStrategy):
    def __init__(self, public=None):
        super().__init__('qmt_read_observer')
        self.public = public
        self.ready = threading.Event()
        self.lost = threading.Event()

    def on_channel_ready(self, context):
        if self.public:
            self.public.update(components={'wtpy_channel': 'ready'})
        print('WT on_channel_ready', flush=True)
        self.ready.set()

    def on_channel_lost(self, context):
        if self.public:
            self.public.update(components={'wtpy_channel': 'faulted'})
        print('WT on_channel_lost', flush=True)
        self.lost.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--pair', required=True, type=Path)
    parser.add_argument('--client-config', type=Path, help='实际使用的客户端连接 JSON，默认读取配对中的 client.json')
    parser.add_argument('--build', required=True, type=Path)
    parser.add_argument('--wtpy-root', required=True, type=Path, help='含 demos 的 wtpy 源码目录')
    parser.add_argument('--output', required=True, type=Path, help='新的私有运行目录')
    parser.add_argument('--observe-seconds', type=float, help='就绪后观察时长，省略时持续至 Ctrl+C')
    parser.add_argument('--quote-code', help='可选，同时启动行情插件，格式 SSE.510300 或 SZSE.159780')
    parser.add_argument('--public-status-dir', type=Path, help='可选，此服务独占且与配对及运行数据分开的公开状态目录')
    args = parser.parse_args()
    if args.quote_code:
        import re
        if not re.fullmatch(r'(SSE|SZSE)\.[0-9]{6}', args.quote_code):
            parser.error('--quote-code 需要 SSE.510300 或 SZSE.159780 格式')
    public_dir = args.public_status_dir.absolute() if args.public_status_dir is not None else None
    if args.observe_seconds is not None and not (0 < args.observe_seconds < float('inf')):
        parser.error('--observe-seconds must be finite and positive')
    pair = args.pair.resolve(strict=True)
    cfg = json.loads((pair / 'proxy.json').read_bytes())
    profile = cfg['channel']['profile']
    required = {'GetAccount', 'ListPositions', 'ListOrders', 'ListFills', 'PollTradeReports'}
    ops = set(profile['operations'])
    if not required <= ops or trade_mode.current(pair, cfg['source_id']):
        parser.error('expected a read-only pair with account queries and PollTradeReports')
    client_file = (args.client_config or pair / 'client.json').resolve(strict=True)
    client = json.loads(client_file.read_bytes())
    demos = (args.wtpy_root / 'demos').resolve(strict=True)
    common = demos / 'common'
    build = args.build.resolve(strict=True)
    plugin = (build / 'TraderQmtProxy.dll').resolve(strict=True)
    run = args.output.resolve()
    run.mkdir()
    os.chdir(run)
    Path('traders').mkdir()
    Path('storage').mkdir()
    shutil.copy2(plugin, 'traders')
    # 原生 WtPorter 从工作目录拼接日志配置路径。
    shutil.copy2(demos / 'hft_fut/logcfg.yaml', 'logcfg.yaml')
    base = dict(commodity='etf_comms.json', contract='etfs.json', session='sessions.json', holiday='holidays.json')
    trader = dict(active=True, id='qmtro', module='TraderQmtProxy', writes_enabled=False, savedata=True,
                  binding_id=profile['trade_binding']['binding_id'], state_db=str(run / 'commands.sqlite'), proxy=client)
    config = dict(basefiles={key: str(common / name) for key, name in base.items()},
                  env=dict(name='hft', mode='product', product=dict(session='TRADING')),
                  bspolicy=str(demos / 'hft_fut/actpolicy.yaml'), data=dict(store=dict(path=str(run / 'storage'))),
                  parsers=[], traders=[trader])
    if args.quote_code:
        Path('parsers').mkdir()
        shutil.copy2(build / 'ParserQmtProxy.dll', 'parsers')
        config['parsers'].append(dict(active=True, id='qmt_quote', module='ParserQmtProxy',
                                      code=args.quote_code, proxy=client))
    configuration = json.dumps(config, indent=2).encode('ascii')
    Path('wt.json').write_bytes(configuration)
    with PublicStatus(public_dir, 'wtpy_channel', configuration_sha256=configuration_digest(configuration),
                      private_dirs=(pair, run, client_file.parent)) as public:
        engine = WtEngine(EngineType.ET_HFT, logCfg='logcfg.yaml', genDir=str(run / 'generated'))
        observer = Observer(public)
        try:
            engine.init(str(common), 'wt.json')
            engine.commitConfig()
            engine.add_hft_strategy(observer, trader='qmtro')
            engine.run(True)
            public.update('ready')
            if not observer.ready.wait(client['timeout_ms'] / 1000):
                raise RuntimeError('WT channel did not become ready; see Logs/Trader')
            if observer.lost.wait(args.observe_seconds):
                raise RuntimeError('WT channel disconnected; see Logs/Trader')
        except KeyboardInterrupt:
            print('Observer stopped', flush=True)
        finally:
            public.update('stopping')
            engine.release()


if __name__ == '__main__':
    main()
