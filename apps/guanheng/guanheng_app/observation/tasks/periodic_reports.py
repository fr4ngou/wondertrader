"""从公开原文刷新 A50 月报、基金配置与中债财富指数。"""

from datetime import date, datetime
import hashlib
from io import BytesIO
import json
import os
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .. import bond_mtm, legulegu_gdp, sgx_reports
from ..simple_store import utc_now
from .common import number, read_rows, task, window


def sgx_month_pdf(raw, title):
    """从原统计 PDF 的两张 A50 表提取报告月份的整数手数。"""
    from pypdf import PdfReader

    values = {}
    with BytesIO(raw) as stream:
        with PdfReader(stream) as document:
            for index, page in enumerate(document.pages, start=1):
                text = page.extract_text() or ''
                for metric, table in sgx_reports.TABLES.items():
                    value = sgx_reports.table_value(text, table, title)
                    if value is not None:
                        if metric in values:
                            raise ValueError(f'SGX 月报存在重复 {metric} 表')
                        values.update({metric: value, metric + '_page': index})
    if not {'oi', 'volume'} <= values.keys():
        raise ValueError('SGX 月报缺少 A50 持仓或成交统计')
    return dict(date=sgx_reports.report_period(title), **values)


def sgx_monthly_spec(store, config):
    """新交所月报使用官方目录实际出现的报告期。"""
    identity = 'sgx_a50_monthly'

    def collect(http):
        """沿返回目录分页，单份 PDF 解读失败时继续其他月份。"""
        days, first = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        first = first[:4] + '-01-01'
        app = http.get_json(sgx_reports.CONFIG_URL)
        version = app['CMS_VERSION']
        rows, errors = [], []
        offset, limit = 0, 24
        while True:
            variables = dict(lang='EN', limit=limit, offset=offset,
                             fromStartDate=first+'T00:00:00.000Z', fromStartDateFilterEnabled=True)
            data = http.get_json(sgx_reports.CMS_URL, params={
                'queryId': version + ':market_statistics_reports_list',
                'variables': json.dumps(variables, separators=(',', ':')),
            })['data']['list']
            reports = data['results']
            for item in reports:
                source = item['data']
                title = source['title']
                try:
                    period = sgx_reports.report_period(title)
                    media = source['report']['data']
                    stamp = max(source['reportDate'], media['date'])
                    published = datetime.fromtimestamp(stamp, sgx_reports.ZONE).date().isoformat()
                    if not first <= period <= days[-1] or published > days[-1]:
                        continue
                    file = media['file']['data']
                    parts = urlsplit(file['url'])
                    if parts.scheme != 'https' or parts.netloc != 'api2.sgx.com' or file['filemime'] != 'application/pdf':
                        raise ValueError('SGX 目录附件类型或主机变化')
                    rows.append(sgx_month_pdf(http.get_bytes(file['url']), title))
                except Exception as error:
                    errors.append(f'{title} {error}')
            offset += len(reports)
            if not reports or offset >= int(data['count']):
                return {identity: rows}, errors

    return task(store, config, 'sgx.a50.monthly', '新交所 A50 原始月度报告', (identity,), collect)


def wealth_index_spec(store, config):
    """更新公开的中债新综合财富指数总值。"""
    def collect(http):
        """使用官方指数目录核对身份，并按上海日期解析毫秒时间戳。"""
        index_id = bond_mtm.INDEX_ID
        tree_url = 'https://yield.chinabond.com.cn/cbweb-mn/indices/queryTree?locale=zh_CN'
        tree = http.post_json(tree_url, data={'locale': 'zh_CN'})
        if not any(row.get('id') == index_id and row.get('name') == '中债-新综合指数' for row in tree):
            raise ValueError('中债指数目录缺新综合指数')
        params = dict(indexid=index_id, qxlxt='00', ltcslx='', zslxt='CFZS', lx='1', locale='')
        packet = http.post_json(bond_mtm.URL, params=params, data={'locale': ''})
        if packet.get('dqcName') != {'00': '总值'}:
            raise ValueError('中债指数报告总值口径变化')
        zone = ZoneInfo('Asia/Shanghai')
        rows = []
        for timestamp, value in packet['CFZS_00'].items():
            stamp = datetime.fromtimestamp(int(timestamp)/1000, zone)
            if config.end_date is not None and stamp.date().isoformat() > config.end_date:
                continue
            close = number(value)
            if close is not None and close > 0:
                rows.append(dict(date=stamp.date().isoformat(), close=close))
        return {bond_mtm.TABLE: rows}, []

    return task(store, config, 'chinabond.wealth', '中债新综合财富指数', (bond_mtm.TABLE,), collect)


def fund_spec(store, config):
    """更新东财披露的基金季度配置，保留真实基金数和单位。"""
    identity = 'holdings_fund'

    def collect(http):
        """直接解析公开基金资产配置列表的报告期与百分数。"""
        days, first = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        url = 'https://fund.eastmoney.com/data/FundDataPortfolio_Interface.aspx'
        params = dict(dt=3, pi=1, pn=1000, mc='zcpzlist', sc='reportdate', st='desc')
        text = http.get_text(url, params=params, headers={'Referer': 'https://fund.eastmoney.com/'})
        match = re.search(r'\bdata\s*:\s*(\[\[.*?\]\])', text, re.S)
        if not match:
            raise ValueError('东财基金资产配置列表格式变化')
        rows = []
        for row in json.loads(match[1]):
            day = date.fromisoformat(row[0]).isoformat()
            if not first[:4] + '-01-01' <= day <= days[-1]:
                continue
            count, stock, bond, cash = map(number, row[1:5])
            if count and all(value is not None and value >= 0 for value in (stock, bond, cash)):
                rows.append(dict(date=day, fund_records=int(count), stock_pct=stock,
                                 bond_pct=bond, cash_pct=cash, source_received_at=utc_now()))
        return {identity: rows}, []

    return task(store, config, 'fund.allocation', '东财基金季度配置', (identity,), collect)


def legu_gdp_spec(store, config):
    """乐咕乐股全A市值/GDP，支持历史 JSON 序列与当日页面快照合并。"""
    identity = legulegu_gdp.METRIC
    history_url = 'https://legulegu.com/api/stockdata/marketcap-gdp/get-marketcap-gdp'

    def collect(http):
        """沿原页面展示值保存最新快照，并在初始化/回填时补齐历史序列。"""
        raw_html = http.get_bytes(legulegu_gdp.URL)
        row = legulegu_gdp.page_snapshot(raw_html)
        days, _ = window(store, config, (identity,))
        if not days:
            return {}, []
        collected = []
        existing = read_rows(store, identity)
        if config.start_date is not None or len(existing) < 100:
            csrf_match = re.search(
                r'<meta[^>]+name=["\']_csrf["\'][^>]+content=["\']([^"\']+)["\']',
                raw_html.decode('utf8', 'ignore'),
            )
            csrf = csrf_match[1] if csrf_match else ''
            if csrf:
                token = os.environ.get('LEGULEGU_REQUEST_TOKEN', '').strip()
                if not token:
                    today_cn = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')
                    token = hashlib.md5(today_cn.encode('ascii')).hexdigest()
                try:
                    payload = http.get_json(
                        history_url,
                        params=dict(token=token),
                        headers={'Referer': legulegu_gdp.URL, 'X-CSRF-Token': csrf},
                    )
                    items = payload.get('data', payload) if isinstance(payload, dict) else payload
                    if isinstance(items, list):
                        for item in items:
                            if not isinstance(item, dict) or not item.get('date'):
                                continue
                            day = date.fromisoformat(str(item['date'])[:10]).isoformat()
                            mc = number(item.get('marketCap'))
                            gdp_yi = number(item.get('gdp'))
                            if (mc is not None and mc >= 0 and gdp_yi is not None and gdp_yi > 0
                                    and (config.start_date is None or day >= config.start_date)
                                    and day <= days[-1] and day != row['date']):
                                collected.append(dict(
                                    date=day,
                                    ratio=mc / gdp_yi,
                                    marketcap_trillion=mc / 10000.0,
                                    gdp_trillion=gdp_yi / 10000.0,
                                    gdp_year=int(day[:4]) - 1,
                                    available_at=None,
                                ))
                except Exception:
                    pass
        if (config.start_date is None or row['date'] >= config.start_date) and row['date'] <= days[-1]:
            collected.append(row)
        collected.sort(key=lambda item: item['date'])
        return {identity: collected}, []

    return task(store, config, 'legulegu.marketcap_gdp', '乐咕乐股市值GDP页面快照', (identity,), collect)

def legu_pb_spec(store, config):
    """读取乐咕乐股 ALL 股票池当日会话授权后的原始估值。"""
    from html.parser import HTMLParser

    identity = 'pb_all'
    referer = 'https://legulegu.com/stockdata/all-pb'
    url = 'https://legulegu.com/api/stock-data/market-index-pb'

    class PageToken(HTMLParser):
        """读取页面发布的公开会话字段。"""

        csrf = None  # 本次页面返回的 CSRF 文本，缺失时保留源错误。

        def handle_starttag(self, tag, attributes):
            """识别供应商声明的会话字段。"""
            values = dict(attributes)
            if tag == 'meta' and values.get('name') == '_csrf':
                self.csrf = values.get('content')

    def collect(http):
        """接口需要同一会话和供应商当日请求值，缺条件只记本任务错误。"""
        days, _ = window(store, config, (identity,))
        if not days:
            return {}, ['乐咕乐股 PB 缺采集窗口或供应商当日 LEGULEGU_REQUEST_TOKEN']
        token = os.environ.get('LEGULEGU_REQUEST_TOKEN', '').strip()
        if not token:
            today_cn = datetime.now(ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d')
            token = hashlib.md5(today_cn.encode('ascii')).hexdigest()
        parser = PageToken()
        parser.feed(http.get_text(referer))
        if not parser.csrf:
            return {}, ['乐咕乐股 PB 页面缺少会话字段']
        try:
            response = http.get_json(url, params=dict(marketId='ALL', token=token),
                                     headers={'Referer': referer, 'X-CSRF-Token': parser.csrf})
        except Exception as error:
            status = getattr(getattr(error, 'response', None), 'status_code', None)
            return {}, [f'乐咕乐股 PB 请求失败 {type(error).__name__} HTTP {status}']
        rows = []
        for item in response['data']:
            day = date.fromisoformat(item['date']).isoformat()
            if (config.start_date is None or day >= config.start_date) and day <= days[-1]:
                rows.append(dict(date=day, equal_pb=number(item['equalWeightAveragePB']),
                                 median_pb=number(item['middlePB']), reference=number(item['close'])))
        return {identity: rows}, []

    return task(store, config, 'legulegu.pb_all', '乐咕乐股全市场 PB', (identity,), collect)
