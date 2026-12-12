"""管理器可移植部署配置。只投影向导可编辑的字段，运行凭据与账号不进入导出文件。"""
from copy import deepcopy
import json
from pathlib import Path

from proxy import paper_config
from .capabilities import MARKET, PERIODS
from .setup import ADAPTER, BASE_PROFILE

SCHEMA = 'qmt.manager-settings.v2'
LABELS = {'pair': '配对目录', 'qmt': 'QMT 安装目录', 'model': '模型名称', 'sdk': '配套解释器',
          'license': 'CPython 许可证', 'listen': '监听地址', 'server': '客户端访问地址', 'port': '端口',
          'market': '行情与历史接口', 'download': '补数周期', 'account_required': '绑定股票账户',
          'environment': '账户环境'}


def fields(root, row=None):
    pair, qmt, model = row[:3] if row else (str(root/'pair'), '', 'WT_QMT_PROXY')
    return dict(pair=pair, qmt=qmt, model=model,
                sdk=(row[4] if row else '') or (str(Path(qmt)/'bin.x64/pythonw.exe') if qmt else ''),
                license=(row[5] if row else '') or str(ADAPTER/'distribution/CPYTHON-3.6.8-LICENSE.txt'),
                listen='127.0.0.1', server='localhost', port=18443)


def portable(locations, profile):
    binding = profile.get('trade_binding') or {}
    ops = profile['operations']
    return {k:locations[k] for k in ('pair','qmt','model','sdk','license','listen','server','port')} | dict(schema=SCHEMA,
            market=sorted(set(MARKET).intersection(ops)),
            download=sorted(set(PERIODS).intersection(profile.get('download_periods', []))) if 'PrepareHistory' in ops else [],
            environment=binding.get('account_environment','simulation'),
            account_required=bool(binding) and 'paper_broker' not in profile,
            **({'paper_broker':paper_config.settings(profile['paper_broker'])} if 'paper_broker' in profile else {}))


def parse(raw):
    obj = json.loads(raw)
    if isinstance(obj, dict) and obj.get('schema') == 'qmt.manager-settings.v1':
        if obj.pop('rules', None) != {}:
            raise ValueError('旧配置缺少规则信息或包含证券限制，请沿用原配对或重新按账户配置。')
        obj['schema'] = SCHEMA
    if not isinstance(obj, dict) or set(obj) - {'paper_broker'} != set(LABELS) | {'schema'} or obj['schema'] != SCHEMA:
        raise ValueError('请选择管理器导出的部署配置 JSON。')
    for key in ('pair','qmt','model','sdk','license','listen','server'):
        if not isinstance(obj[key], str):
            raise ValueError('无效字段：'+LABELS[key])
    if type(obj['port']) is not int or not 1 <= obj['port'] <= 65535:
        raise ValueError('端口必须在 1–65535 之间。')
    for key, available in [('market', MARKET), ('download', PERIODS)]:
        if not isinstance(obj[key],list) or any(not isinstance(v,str) or v not in available for v in obj[key]):
            raise ValueError('无效字段：'+LABELS[key])
    if type(obj['account_required']) is not bool or obj['environment'] not in ('simulation','live'):
        raise ValueError('账户配置格式无效。')
    if 'paper_broker' in obj:
        obj['paper_broker'] = paper_config.settings(obj['paper_broker'])
        if obj['environment'] != 'simulation' or obj['account_required']:
            raise ValueError('本地仿真配置不能指定券商账户')
    return obj


def editor_profile(settings, base=None):
    """把导入值投影到可编辑草稿。脱敏的账户绑定由用户在确认前补全。"""
    profile = deepcopy(base) if base else json.loads(BASE_PROFILE.read_bytes())
    if 'paper_broker' in settings:
        profile['paper_broker'] = settings['paper_broker']
    else:
        profile.pop('paper_broker', None)
    ops = set(profile['operations']) - MARKET.keys() - {'PrepareHistory'}
    profile['operations'] = sorted(ops | set(settings['market']) | ({'PrepareHistory'} if settings['download'] else set()))
    profile['download_periods'] = settings['download']
    return profile


def difference(current, updated):
    lines = []
    for key, label in LABELS.items():
        if current[key] == updated[key]:
            continue
        def show(value):
            if isinstance(value, list):
                return '、'.join(MARKET.get(k, PERIODS.get(k,k)) for k in value) or '无'
            if type(value) is bool:
                return '是' if value else '否'
            return str(value) or '未设置'
        lines.append(f'{label}：{show(current[key])} → {show(updated[key])}')
    if current.get('paper_broker') != updated.get('paper_broker'):
        lines.append('本地仿真账户或费率配置发生变化。')
    return lines


def export_file(path, locations, profile):
    from tempfile import NamedTemporaryFile
    import os
    if path.suffix.lower() != '.json' or any((parent/'pair.json').exists() for parent in path.resolve().parents):
        raise ValueError('请在私有配对目录之外保存独立的配置 JSON。')
    if (profile.get('trade_binding') or {}).get('symbol_rules'):
        raise ValueError('当前配对含旧证券限制，请先在「账户与能力」确认迁移后再导出账户配置。')
    data = json.dumps(portable(locations, profile), ensure_ascii=False, indent=2) + '\n'
    with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        staged.write_text(data, encoding='utf-8')
        os.replace(staged, path)
    finally:
        staged.unlink(missing_ok=True)


SCHEMA_V3 = 'qmt.manager-settings.v3'


def export_bundle(instances_store, state_root):
    """导出新版多实例管理器脱敏配置（不含私钥/证书/资金账号敏感信息）。"""
    rows = instances_store.list_managed()
    exported_instances = []
    for row in rows:
        pair_path = Path(row['pair'])
        proxy_cfg = json.loads((pair_path / 'proxy.json').read_bytes()) if (pair_path / 'proxy.json').is_file() else {}
        profile = (proxy_cfg.get('channel') or {}).get('profile') or {}
        binding = profile.get('trade_binding') or {}
        from manager.network import settings as network_settings
        net = network_settings(pair_path) if (pair_path / 'proxy.json').is_file() else {
            'listen': '127.0.0.1', 'server': 'localhost', 'port': 18443
        }
        entry = {
            'instance_id': row['instance_id'],
            'name': row['name'],
            'role': row['role'],
            'pair': row['pair'],
            'qmt': row['qmt'],
            'model': row['model'],
            'sdk': row['sdk'],
            'license': row['license'],
            'start_with_manager': bool(row['start_with_manager']),
            'auto_restart_guard': bool(row['auto_restart_guard']),
            'network': net,
            'binding_id': binding.get('binding_id') or '',
            'account_environment': binding.get('account_environment') or 'live',
        }
        if row['role'] == 'collection':
            col_cfg = instances_store.get_collection_config(row['instance_id'])
            if col_cfg:
                entry['collection'] = col_cfg
        exported_instances.append(entry)
    return {
        'schema': SCHEMA_V3,
        'preferences': instances_store.get_preferences(),
        'instances': exported_instances,
    }


def parse_bundle(raw_text):
    obj = json.loads(raw_text)
    if isinstance(obj, dict) and obj.get('schema') == SCHEMA_V3:
        if not isinstance(obj.get('instances'), list):
            raise ValueError('多实例配置缺少 instances 列表')
        return obj
    return parse(raw_text)
