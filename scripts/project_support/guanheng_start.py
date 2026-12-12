"""兼容独立观衡启动的显式本机读取配置。"""

from contextlib import contextmanager
import json
import os
from pathlib import Path


@contextmanager
def launch_environment(config, _legacy_manager=None):
    """不读取 QMT Proxy Manager 的私有配对或运行状态。"""
    settings = json.loads(config.read_text(encoding='utf-8-sig'))
    if not isinstance(settings, dict):
        raise ValueError('观衡配置应为 JSON 对象')
    env = os.environ.copy()
    catalog = config.parent / 'security-catalog.json'
    if ('security_catalog_file' not in settings and 'GUANHENG_SECURITY_CATALOG_FILE' not in env
            and catalog.is_file()):
        env['GUANHENG_SECURITY_CATALOG_FILE'] = str(catalog)
    client = settings.get('qmt_market_client_config', env.get('GUANHENG_QMT_MARKET_CLIENT_CONFIG'))
    if (client and Path(client).is_absolute() and 'account_source' not in settings
            and not any(settings.get(field) or env.get('GUANHENG_' + field.upper())
                        for field in ('qmt_account_snapshot_file', 'qmt_account_pair_dir'))):
        env.setdefault('GUANHENG_ACCOUNT_SOURCE', 'qmt_proxy')
    yield env
