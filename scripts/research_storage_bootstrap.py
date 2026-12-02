"""部署到普通研究脚本旁的小入口；工具安装位置沿同一显式存储配置。"""
import json
import os
from pathlib import Path
import sys


configuration = os.environ.get('GUANHENG_STORAGE_CONFIG')
if '--storage-config' in sys.argv:
    index = sys.argv.index('--storage-config')
    selected = str(Path(sys.argv[index + 1]).resolve())
    if configuration and Path(configuration).resolve() != Path(selected):
        raise ValueError('storage_layout_configuration_conflict')
    configuration = selected
    del sys.argv[index:index + 2]
if not configuration:
    raise ValueError('storage_layout_configuration_required')
os.environ['GUANHENG_STORAGE_CONFIG'] = configuration
tools = Path(json.loads(Path(configuration).read_text(encoding='utf-8-sig'))['runtime']['storage_tools'])
if not tools.is_absolute() or not (tools / 'scripts/research_storage.py').is_file():
    raise ValueError('research_storage_tools_missing')
# 本文件部署名research_storage_entry，避免与安装目录的公共实现同名。
sys.path.insert(0, str(tools / 'scripts'))
from research_storage import inputs, layout, load_json_proof, load_signals, prepare_native_imports
