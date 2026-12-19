"""同一份服务前置检查用于总览、手工启动和守护恢复。"""

import os
from pathlib import Path


def missing(name, store, config, mock):
    if name == 'collection' and not config['collection_enabled']:
        return 'disabled', '请在「行情采集」启用托管 QuoteFactory'
    if mock:
        return None
    if name in ('web', 'observation', 'wt_monitor'):
        key = 'wt_python' if name == 'wt_monitor' else 'web_python'
        if not Path(config[key]).is_file():
            return 'unconfigured', '未找到 Python，请运行 scripts/setup.cmd'
    if name == 'wt_monitor' and not Path(config['wt_credentials_file']).is_file():
        return 'unconfigured', '请在「WT 策略服务」设置登录材料路径'
    if name == 'observation':
        source = Path(config['observation_config'])
        if not source.is_file():
            return 'unconfigured', '请在「观衡服务」设置市场观察配置'
        from guanheng_app.observation.simple_config import load_config
        try:
            root = load_config(source).data_root.resolve()
        except (OSError, KeyError, ValueError, TypeError, AttributeError):
            return 'unconfigured', '市场观察配置无效，请检查 JSON 和数据目录'
        if root != store.root / 'observations':
            return 'unconfigured', '市场观察数据目录须指向本部署的 observations'
    if name == 'collection':
        from .collection import _native
        source = config['collection_config']
        if not Path(source).is_file():
            return 'unconfigured', '请在「行情采集」设置原生 Writer 部署配置'
        if not Path(config['calendar_file']).is_file():
            return 'unconfigured', '缺少统一交易日历，请运行 scripts/build.cmd guanheng'
        try:
            native = _native({'quote_factory_config': source})
        except (OSError, KeyError, ValueError, TypeError):
            return 'unconfigured', '原生 Writer 部署配置无效'
        if not native['data_helper'].is_file():
            return 'unconfigured', '请检查原生 Writer 配置中的 WtDtHelper 路径'
        if native.get('contracts') and not native['contracts'].is_file():
            return 'unconfigured', '未找到采集白名单文件'
        names = ('QuoteFactory.exe', 'WtDataStorage.dll', 'ParserQmtProxy.dll', 'QmtProxySdk.dll') if os.name == 'nt' else (
            'QuoteFactory', 'libWtDataStorage.so', 'libParserQmtProxy.so', 'libQmtProxySdk.so')
        for file in names:
            if not (native['binaries'] / file).is_file():
                return 'unconfigured', f'缺少 {file}，请构建 native'
        client = store.connection(config, 'fullpush')
        if not client or not client.is_file():
            return 'unconfigured', '请在「上游网关连接」接入全推只读连接'
    return None
