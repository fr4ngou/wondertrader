"""从上交所、深交所和中证指数官网更新 ETF 观察。"""

from decimal import Decimal
from io import BytesIO
import re
from xml.etree import ElementTree
from zipfile import ZipFile

import httpx

from .. import etf_flow
from .common import closes, number, read_rows, task, window

SSE = 'https://query.sse.com.cn/commonQuery.do'
SSE_HOME = 'https://www.sse.com.cn/'
SZSE = 'https://www.szse.cn/api/report/ShowReport'
SZSE_HOME = 'https://www.szse.cn/market/fund/volume/etf/index.html'
CSI_REPORT = ('https://oss-ch.csindex.com.cn/static/html/csindex/public/uploads/'
              'researches/files/zh_CN/csiindexdailyreport{}.pdf')


def sse_shares(http, day):
    """按交易日和来源回复的页数读取基金份额，转为份。"""
    rows = {}
    page = 1
    while True:
        params = {'sqlId': 'COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L', 'STAT_DATE': day,
                  'isPagination': 'true', 'pageHelp.pageSize': 10000, 'pageHelp.pageNo': page,
                  'pageHelp.beginPage': page, 'pageHelp.endPage': page, 'pageHelp.cacheSize': 1}
        packet = http.get_json(SSE, params=params, headers={'Referer': SSE_HOME})
        batch = packet['result']
        for row in batch:
            if row['STAT_DATE'] == day:
                value = number(row.get('TOT_VOL'))
                if value is not None and value >= 0:
                    rows['SSE.' + row['SEC_CODE']] = Decimal(str(row['TOT_VOL']).replace(',', '')) * 10000
        if not batch or page >= int(packet['pageHelp']['pageCount']):
            return rows
        page += 1


def xlsx_rows(raw):
    """提取深交所导出的第一张表，支持共享字符串和内联字符串。"""
    strings = []
    namespace = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with ZipFile(BytesIO(raw)) as archive:
        if 'xl/sharedStrings.xml' in archive.namelist():
            root = ElementTree.fromstring(archive.read('xl/sharedStrings.xml'))
            strings = [''.join(item.itertext()).strip() for item in root]
        sheet = ElementTree.fromstring(archive.read('xl/worksheets/sheet1.xml'))
        for row in sheet.findall('s:sheetData/s:row', namespace):
            cells = {}
            for cell in row:
                column = cell.attrib['r'].rstrip('0123456789')
                value = cell.findtext('s:v', namespaces=namespace)
                if cell.get('t') == 's':
                    value = strings[int(value)]
                elif cell.get('t') == 'inlineStr':
                    value = ''.join(node.text or '' for node in cell.findall('.//s:t', namespace))
                cells[column] = value
            yield [cells.get(column) for column in 'ABCD']


def szse_shares(http, first, last):
    """用一次日期区间导出读取深市份额，按基金和报告日索引。"""
    params = dict(SHOWTYPE='xlsx', CATALOGID='scsj_fund_jjgm', TABKEY='tab1',
                  txtStart=first, txtEnd=last, jjlb='ETF')
    rows = iter(xlsx_rows(http.get_bytes(SZSE, params=params, headers={'Referer': SZSE_HOME})))
    if next(rows, None) != ['日期', '基金代码', '基金简称', '基金规模(份)']:
        raise ValueError('深交所 ETF XLSX 列名或份额单位变化')
    result = {}
    for day, code, _, shares in rows:
        if day and code and first <= day <= last and number(shares) is not None:
            result.setdefault('SZSE.' + code.strip().zfill(6), {})[day] = Decimal(shares.replace(',', ''))
    return result


def fetch_pdf(http, url, chunk_size=262_144):
    """获取中证日报 PDF，完整读取超时时改用 HTTP Range 分片续传。"""
    headers = {'Referer': 'https://www.csindex.com.cn/'}
    try:
        return http.get_bytes(url, headers=headers)
    except httpx.TimeoutException:
        buf = bytearray()
        start = 0
        total = None
        while total is None or start < total:
            response = http.get_response(
                url, headers={**headers, 'Range': f'bytes={start}-{start + chunk_size - 1}'})
            if response.status_code == 200 and start == 0:
                return response.content
            if response.status_code != 206 or not response.content:
                raise ValueError(f'中证日报分片下载失败 HTTP {response.status_code}')
            match = re.search(r'bytes\s+\d+-\d+/(\d+)', response.headers.get('Content-Range', ''))
            if not match:
                raise ValueError('中证日报分片响应缺少总长度')
            total = int(match[1])
            buf.extend(response.content)
            start += len(response.content)
        return bytes(buf)


def free_float_cap(http, day):
    """从同一交易日的中证日报读取沪深300自由流通市值，转换为元。"""
    from pypdf import PdfReader

    raw = fetch_pdf(http, CSI_REPORT.format(day.replace('-', '')))
    report = PdfReader(BytesIO(raw))
    summary, matrix = (report.pages[index].extract_text(extraction_mode='layout') for index in (0, 1))
    year, month, dom = map(int, day.split('-'))
    title = re.sub(r'\s+', '', summary).replace('（', '(').replace('）', ')')
    expected = rf'沪深300指数\({year}年0?{month}月0?{dom}日\)'
    if not re.search(expected, title) or '自由流通市值' not in re.sub(r'\s+', '', matrix):
        raise ValueError(f'中证日报 {day} 日期或市值列变化')
    match = re.search(r'^\s*000300\s+沪深300\s+20041231\s+20050408\s+1000\s+[\d,.]+\s+([\d,.]+)', matrix, re.M)
    if not match or number(match[1]) <= 0:
        raise ValueError(f'中证日报 {day} 缺少自由流通市值')
    return Decimal(match[1].replace(',', '')) * 100_000_000


def inputs(http, symbols, days, errors):
    """分别采集两市份额与基金价格，记录局部失败后继续其他来源。"""
    shares = {symbol: {} for symbol in symbols}
    prices = {symbol: {} for symbol in symbols}
    for day in days:
        try:
            daily = sse_shares(http, day)
            for symbol in shares.keys() & daily.keys():
                shares[symbol][day] = daily[symbol]
        except Exception as error:
            errors.append(f'上交所 {day} {error}')
    try:
        szse = szse_shares(http, days[0], days[-1])
        for symbol in shares.keys() & szse.keys():
            shares[symbol].update(szse[symbol])
    except Exception as error:
        errors.append(f'深交所 {error}')
    for symbol in symbols:
        market, code = symbol.split('.')
        try:
            prices[symbol] = closes(http, ('sh' if market == 'SSE' else 'sz') + code, days[0], days[-1])
        except Exception as error:
            errors.append(f'{symbol} {error}')
    return prices, shares


def flow_spec(store, config):
    """声明六只主要 ETF 日净申赎的写入职责。"""
    outputs = tuple(map(etf_flow.metric, etf_flow.FUNDS))

    def collect(http):
        """保留缺口前后能独立计算的观察。"""
        days, first = window(store, config, outputs, warmup=1)
        if not days:
            return {}, ['请求区间内无交易日']
        errors = []
        prices, shares = inputs(http, etf_flow.FUNDS, days, errors)
        result = {}
        for symbol, identity in zip(etf_flow.FUNDS, outputs):
            observed = set(shares[symbol])
            for row in read_rows(store, identity):
                if row.get('shares') is not None:
                    shares[symbol].setdefault(str(row['date']), Decimal(str(row['shares'])))
            rows = etf_flow.calculate(days, first, prices[symbol], shares[symbol])
            result[identity] = [row for row in rows if row['flow'] is not None and row['date'] in observed]
            missing = [row['date'] for row in rows if row['flow'] is None or row['date'] not in observed]
            if missing:
                errors.append(f'{identity} 缺少 {", ".join(missing)} 的相邻份额或收盘价')
        return result, errors

    return task(store, config, 'etf_flow', '主要 ETF 净申赎', outputs, collect)


def cap_spec(store, config):
    """声明四只沪深300 ETF 合计市值占比的写入职责。"""
    def collect(http):
        """单日缺少报告或行情时保留原值，继续计算其他日期。"""
        days, _ = window(store, config, (etf_flow.CAP_METRIC,))
        if not days:
            return {}, ['请求区间内无交易日']
        errors = []
        prices, shares = inputs(http, etf_flow.CAP_FUNDS, days, errors)
        for row in read_rows(store, 'etf_flow.510300'):
            if row.get('shares') is not None:
                shares['SSE.510300'].setdefault(str(row['date']), Decimal(str(row['shares'])))
        prices[etf_flow.CSI300_INDEX] = closes(http, 'sh000300', days[0], days[-1])
        caps = {}
        for row in read_rows(store, etf_flow.CAP_METRIC):
            cached_cap = number(row.get('index_free_float_cap'))
            if cached_cap is not None and cached_cap > 0:
                caps[str(row['date'])] = Decimal(str(row['index_free_float_cap'])) * 100_000_000
        for day in days:
            if day in caps:
                continue
            try:
                caps[day] = free_float_cap(http, day)
            except Exception as error:
                errors.append(f'中证日报 {day} {error}')
        rows = etf_flow.cap_rows(days, prices, shares, caps)
        complete = [row for row in rows if etf_flow.cap_row_complete(row)]
        missing = [row['date'] for row in rows if not etf_flow.cap_row_complete(row)]
        if missing:
            errors.append(f'市值占比缺少 {", ".join(missing)} 的输入')
        return {etf_flow.CAP_METRIC: complete}, errors

    return task(store, config, 'csi300_etf_cap', etf_flow.CAP_LABEL, (etf_flow.CAP_METRIC,), collect, timeout=300)

