"""SGX A50原官方月末持仓与整月成交；公开目录及原PDF列为唯一数字来源。"""
import calendar
from datetime import date
import re
from zoneinfo import ZoneInfo

from .source_errors import SourceFailure


CONFIG_URL = 'https://www.sgx.com/config/appconfig.json'
CMS_URL = 'https://api2.sgx.com/content-api'
ZONE = ZoneInfo('Asia/Singapore')
MONTHS = ('January February March April May June July August September October November December').split()
ABBREVIATIONS = [month[:3] for month in MONTHS]
_MONTH_INDEX = {
    **{name: idx for idx, name in enumerate(MONTHS, start=1)},
    **{abbr: idx for idx, abbr in enumerate(ABBREVIATIONS, start=1)},
    'Sept': 9,
}
COLUMNS = re.compile(r'FY\d{4}\s+Q[1-4]|(?:' + '|'.join(ABBREVIATIONS)
                     + r')\s+\d{4}|[FC]YTD\s+\d{4}|YoY%')
TABLES = {'oi': 'Equity Index Futures Month-End Open Interest', 'volume': 'Equity Index Futures Volume'}
A50_PREFIXES = ('SGX FTSE China A50 Index Futures ', 'FTSE China A50 Index Futures ')


def _parse_title(title):
    """标准化标题空白并解析英文月份（全称或缩写）与年份。"""
    norm = ' '.join(title.split())
    match = re.fullmatch(r'([A-Za-z]+) (\d{4})', norm)
    if match is None or match[1] not in _MONTH_INDEX:
        raise SourceFailure('sgx_monthly_report_identity')
    return norm, _MONTH_INDEX[match[1]], int(match[2])


def report_period(title):
    """官方目录英文月份标题决定统计月末；目录发布日期独立于该期次。"""
    _, month, year = _parse_title(title)
    try:
        return date(year, month, calendar.monthrange(year, month)[1]).isoformat()
    except ValueError as exc:
        raise SourceFailure('sgx_monthly_report_identity') from exc


def table_value(text, table, title):
    """目标月份列与整数合约数逐项配对，季度/年度/上年同期列保持独立。"""
    norm, month_idx, year = _parse_title(title)
    full_title = f'{MONTHS[month_idx - 1]} {year}'
    lines = [' '.join(line.split()) for line in text.splitlines() if line.strip()]
    if (f'SGX Monthly Market Statistics {full_title}' not in lines
            and f'SGX Monthly Market Statistics {norm}' not in lines) or table not in lines:
        return None
    start = lines.index(table) + 1
    if start >= len(lines):
        raise SourceFailure('sgx_monthly_table_schema')
    header = lines[start]
    columns = COLUMNS.findall(header)
    if not columns or ''.join(header.split()) != ''.join(''.join(c.split()) for c in columns):
        raise SourceFailure('sgx_monthly_table_schema')
    target = f'{ABBREVIATIONS[month_idx - 1]} {year}'
    columns = [' '.join(column.split()) for column in columns]
    if columns.count(target) != 1:
        raise SourceFailure('sgx_monthly_table_schema')
    matches = [line for line in lines[start+1:] if line.startswith(A50_PREFIXES)]
    # 同一表跨多页重复表头；整份PDF必须各找到一次A50行，续页可无该产品。
    if not matches:
        return None
    if len(matches) != 1:
        raise SourceFailure('sgx_monthly_table_schema')
    matched_line = matches[0]
    prefix = next(p for p in A50_PREFIXES if matched_line.startswith(p))
    cells = matched_line.removeprefix(prefix).split()
    if len(cells) != len(columns):
        raise SourceFailure('sgx_monthly_table_schema')
    value = cells[columns.index(target)]
    if re.fullmatch(r'(?:\d{1,3}(?:,\d{3})+|\d+)', value) is None:
        raise SourceFailure('sgx_monthly_contract_quantity')
    quantity = int(value.replace(',', ''))
    if quantity > 2**53 - 1:
        raise SourceFailure('sgx_monthly_contract_quantity')
    return quantity
