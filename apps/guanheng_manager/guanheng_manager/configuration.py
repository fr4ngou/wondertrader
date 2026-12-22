"""用户只维护 guanheng.json。版本目录、登录凭据和连接登记由程序管理。"""

import json
from pathlib import Path

from .state import PUBLIC_ACCESS_DEFAULTS, ROOT, read, write, _write

FIELDS = ('wt_monitor_port', 'allow_group_control', 'storage_root', 'collection_enabled', 'strategy_root',
          'backtest_archive_root', 'theme', 'strategies', 'autostart_services', *PUBLIC_ACCESS_DEFAULTS)
COLLECTION = {'archive_time': '22:00', 'archive_tick': False, 'contracts': ''}
LEGACY_WRITER_CLOSE_TIME = 'writer_close_time'
OBSERVATION = {'max_workers': 6, 'request_timeout_sec': 20, 'overlap_days': 7, 'tasks': {}}


def _existing(path):
    return read(Path(path)) if path else {}


def document(config):
    result = {key: config[key] for key in FIELDS if key in config}
    result['server_port'] = config['web_port']
    result['autostart_services'] = [s for s in config['autostart_services'] if s != 'web']
    writer = _existing(config['collection_config'])
    result['collection'] = {k: writer.get(k, default) for k, default in COLLECTION.items()}
    result['collection']['archive_tick'] = False
    observation = _existing(config['observation_config'])
    result['observation'] = OBSERVATION | {k: v for k, v in observation.items() if k != 'data_root'}
    return result


def save(path, data):
    _write(path, (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + '\n').encode())


def data_calendar(storage, previous):
    from .connections import adapter_imports

    adapter_imports()
    from proxy.exchange_calendar import calendar_version, load_calendar

    root = Path(storage)
    path = root / 'calendar/calendar.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    (root / 'factors').mkdir(exist_ok=True)
    if not path.is_file():
        if previous and Path(previous).is_file():
            data = load_calendar(previous)
        else:
            template = read(ROOT / 'src/QmtAdapters/proxy/readonly.example.json')
            data = {key: template[key] for key in ('calendar_coverage', 'calendar_weekday_closures')}
            data.update(version=calendar_version(data), source='随工程发布的沪深休市表')
        write(path, data)
    load_calendar(path)
    return str(path)


def apply(store, values, previous, *, from_file=False):
    from guanheng_app.observation.simple_config import load_config
    from manager.collection import parse_archive_time

    version, config = store.current()
    if version != previous:
        raise ValueError('配置版本已变化，请重新加载')
    before = PUBLIC_ACCESS_DEFAULTS | document(config)
    if not isinstance(values, dict) or values.keys() - before.keys():
        raise ValueError('guanheng.json 包含未知字段')
    updated = before | values
    if not isinstance(updated['autostart_services'], list) or 'web' in updated['autostart_services']:
        raise ValueError('服务端只能由启动器守护')
    config.update({k: updated[k] for k in FIELDS}, web_port=updated['server_port'])
    if config['storage_root'] != before['storage_root']:
        config['archive_receipts_dir'] = ''
        if Path(config['calendar_file']) in {ROOT / 'build/calendar.json',
                                            Path(before['storage_root']) / 'calendar/calendar.json'}:
            config['calendar_file'] = data_calendar(config['storage_root'], config['calendar_file'])
    writer, observer = updated['collection'], updated['observation']
    if from_file and isinstance(writer, dict):
        # 旧版可编辑配置保留 archive_time，收盘时间恢复由原生模板决定。
        writer = {key: value for key, value in writer.items() if key != LEGACY_WRITER_CLOSE_TIME}
    if (not isinstance(writer, dict) or writer.keys() - COLLECTION.keys()
            or not isinstance(observer, dict) or 'data_root' in observer):
        raise ValueError('采集或观察设置无效')
    writer = before['collection'] | writer
    archive_time = writer['archive_time']
    if not isinstance(archive_time, str) or not archive_time.strip():
        raise ValueError('QMT 正式归档时间格式为 HH:MM')
    writer['archive_time'] = parse_archive_time(archive_time, label='QMT 正式归档时间')[0]
    if type(writer['archive_tick']) is not bool or not isinstance(writer['contracts'], str):
        raise ValueError('行情归档参数无效')
    if writer['archive_tick']:
        if not from_file:
            raise ValueError('共享行情目录仅支持从 QMT 归档 K 线，暂不支持 Tick 转存')
        writer['archive_tick'] = False
    if writer['contracts'] and not Path(writer['contracts']).is_absolute():
        raise ValueError('标的清单需要绝对路径')
    observer = OBSERVATION | observer
    data = observer | {'data_root': str(store.root / 'observations')}
    try:
        load_config(store.settings_path, content=json.dumps(data).encode())
    except (TypeError, AttributeError, KeyError) as exc:
        raise ValueError('市场观察参数无效') from exc
    derived = {}
    native = _existing(config['collection_config'])
    if writer != before['collection'] or LEGACY_WRITER_CLOSE_TIME in native or native.get('archive_tick'):
        if not native.get('binaries') or not native.get('data_helper'):
            raise ValueError('请先编译并初始化观衡，生成 QuoteFactory 的程序路径，再保存采集设置')
        native.pop(LEGACY_WRITER_CLOSE_TIME, None)
        derived['collection_config'] = native | writer
    if observer != before['observation']:
        derived['observation_config'] = data
    return store.publish(config, previous, derived=derived, from_file=from_file)


def initialize_settings(store):
    version, config = store.current()
    if not store.settings_path.exists():
        save(store.settings_path, document(config))
    contents = read(store.settings_path)
    native = _existing(config['collection_config'])
    if contents != document(config) or LEGACY_WRITER_CLOSE_TIME in native or native.get('archive_tick'):
        return apply(store, contents, version, from_file=True)
    # 已运行的服务仍使用原配置版本，新启动的服务使用独立程序目录。
    published = store.config / str(version)
    if ('runtime_dir' not in read(published / 'collection.json')
            or not {'session_file', 'collection_enabled'} <= read(published / 'market_data.json').keys()):
        return store.publish(config, version)
    return version
