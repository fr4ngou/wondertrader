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
COLUMNS = re.compile(r'FY\d{4}\s+Q[1-4]|(?:' + '|'.join(ABBREVIATIONS)
                     + r')\s+\d{4}|[FC]YTD\s+\d{4}|YoY%')
TABLES = {'oi': 'Equity Index Futures Month-End Open Interest', 'volume': 'Equity Index Futures Volume'}


def report_period(title):
    """官方目录英文月份标题决定统计月末；目录发布日期独立于该期次。"""
    match = re.fullmatch(r'(' + '|'.join(MONTHS) + r') (\d{4})', title)
    if match is None:
        raise SourceFailure('sgx_monthly_report_identity')
    month, year = MONTHS.index(match[1]) + 1, int(match[2])
    try:
        return date(year, month, calendar.monthrange(year, month)[1]).isoformat()
    except ValueError as exc:
        raise SourceFailure('sgx_monthly_report_identity') from exc


def table_value(text, table, title):
    """目标月份列与整数合约数逐项配对，季度/年度/上年同期列保持独立。"""
    lines = [' '.join(line.split()) for line in text.splitlines() if line.strip()]
    if f'SGX Monthly Market Statistics {title}' not in lines or table not in lines:
        return None
    start = lines.index(table) + 1
    if start >= len(lines):
        raise SourceFailure('sgx_monthly_table_schema')
    header = lines[start]
    columns = COLUMNS.findall(header)
    if not columns or ''.join(header.split()) != ''.join(''.join(c.split()) for c in columns):
        raise SourceFailure('sgx_monthly_table_schema')
    month, year = title.split()
    target = month[:3] + ' ' + year
    columns = [' '.join(column.split()) for column in columns]
    if columns.count(target) != 1:
        raise SourceFailure('sgx_monthly_table_schema')
    matches = [line for line in lines[start+1:] if line.startswith('SGX FTSE China A50 Index Futures ')]
    # 同一表跨多页重复表头；整份PDF必须各找到一次A50行，续页可无该产品。
    if not matches:
        return None
    if len(matches) != 1:
        raise SourceFailure('sgx_monthly_table_schema')
    cells = matches[0].removeprefix('SGX FTSE China A50 Index Futures ').split()
    if len(cells) != len(columns):
        raise SourceFailure('sgx_monthly_table_schema')
    value = cells[columns.index(target)]
    if re.fullmatch(r'(?:\d{1,3}(?:,\d{3})+|\d+)', value) is None:
        raise SourceFailure('sgx_monthly_contract_quantity')
    quantity = int(value.replace(',', ''))
    if quantity > 2**53 - 1:
        raise SourceFailure('sgx_monthly_contract_quantity')
    return quantity
