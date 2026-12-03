"""明文 Web 配置的路径和环境变量回退。"""

import json
from pathlib import Path
import runpy


def test_configured_read_and_log_paths_follow_config_location(tmp_path, monkeypatch):
    """两份独立配置使用相同相对路径，各自接到自己的读根和日志。"""
    template = Path(__file__).resolve().parents[3] / 'scripts/runtime_templates/observer-web.py'
    read_config = runpy.run_path(str(template))['read_config']
    monkeypatch.setenv('GUANHENG_WEB_PORT', '18200')
    monkeypatch.setenv('GUANHENG_WT_CURRENT_FILE', str(tmp_path / 'external-current.json'))

    for name in ('one', 'two'):
        root = tmp_path / name
        root.mkdir()
        config = root / 'web.json'
        config.write_text(json.dumps({'observation_root': 'market', 'log_file': 'web.log'}), encoding='utf8')
        settings, host, port, static, log_file = read_config(config)
        assert settings.observation_root == str(root / 'market')
        assert settings.wt_current_file == str(tmp_path / 'external-current.json')
        assert (host, port, static, log_file) == ('127.0.0.1', 18200, None, str(root / 'web.log'))
