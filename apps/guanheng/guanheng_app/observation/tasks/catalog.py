"""读取软件包随附的观察目录定义。"""

from importlib.resources import files
import json


def catalog_seed():
    """返回新目录的看板、指标定义和初始偏好。"""
    return json.loads(files(__package__).joinpath('catalog_seed.json').read_text(encoding='utf8'))
