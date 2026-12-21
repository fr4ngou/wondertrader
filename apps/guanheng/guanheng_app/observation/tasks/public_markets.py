"""期货、期权、指数和银行间市场的独立任务。"""

from concurrent.futures import ThreadPoolExecutor
from time import sleep

import httpx

from .. import providers
from .common import number, quotes, task, window
from .structure_and_supply import csi_rows

TENCENT_SYMBOLS = ('sh000001', 'sh000016', 'sh000300', 'sh000688', 'sh000852', 'sh000905',
                   'sz399006', 'hkHSI', 'hkHSCEI', 'hkHSTECH')
SSE_PRODUCTS = ('510050', '510300', '510500', '588000', '588080')


def tencent_spec(store, config):
    """发布公开指数源表，某个代码缺失时保留其他代码的日线。"""
    outputs = (*('market.' + symbol for symbol in TENCENT_SYMBOLS), 'source.csi_all')

    def collect(http):
        """腾讯指数与中证全指各用公开日线。"""
        days, _ = window(store, config, outputs, warmup=21)
        if not days:
            return {}, ['请求区间内无交易日']
        result, errors = {}, []
        for symbol in TENCENT_SYMBOLS:
            try:
                result['market.' + symbol] = quotes(http, symbol, days[0], days[-1])
            except Exception as error:
                errors.append(f'{symbol} {error}')
        try:
            result['source.csi_all'] = csi_rows(http, '000985', days[0], days[-1])
        except Exception as error:
            errors.append(f'中证全指 {error}')
        return result, errors

    return task(store, config, 'tencent.indices', '中港多指数原始日线', outputs, collect)


def shenwan_spec(store, config):
    """刷新申万 A 指 801003 市场估值源表。"""
    identity = 'source.shenwan'

    def collect(http):
        """允许报表分页期间变化，使用交易日作为去重键。"""
        days, _ = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        url = 'https://www.swsresearch.com/institute-sw/api/index_analysis/index_analysis_report/'
        headers = {'Referer': 'https://www.swsresearch.com/'}
        rows, page, page_size = [], 1, 1000
        fields = dict(pe='pe', weighted_pb='pb', reference='closeindex',
                      bargainamount='bargainamount', turnoverrate='turnoverrate')
        while True:
            params = dict(page=page, page_size=page_size, index_type='市场表征',
                          start_date=days[0], end_date=days[-1], type='DAY', swindexcode='all')
            data = http.get_json(url, params=params, headers=headers)['data']
            batch = data['results']
            for row in batch:
                if str(row.get('swindexcode')) == '801003':
                    values = {key: number(row.get(field)) for key, field in fields.items()}
                    rows.append(dict(date=row['bargaindate'][:10], **values))
            if not batch or page * page_size >= int(data['count']):
                break
            page += 1
        return {identity: rows}, []

    return task(store, config, 'shenwan.801003', '申万 A 指收盘、PE、PB 和成交额', (identity,), collect)


class PublicBody:
    """为现有公开报表解析函数提供一项带请求头的字节读取。"""

    def __init__(self, client):
        """复用当前任务的 HTTP 会话。"""
        self.client = client

    def get(self, url, params=None, referer=None):
        """返回原响应字节，区分交易所尚未发布的 404。"""
        try:
            return self.client.get_bytes(url, params=params, headers={'Referer': referer} if referer else None)
        except httpx.HTTPStatusError as error:
            raise providers.SourceFailure(f'source_http_{error.response.status_code}') from error


def parsed_spec(store, config, identity, description, outputs, parse, source, *, per_day=False):
    """复用报表合同解析，逐日披露中的某天失败时继续其他日期。"""
    def collect(http):
        """将来源观察交给调度器统一合并与发布。"""
        days, _ = window(store, config, outputs)
        if not days:
            return {}, ['请求区间内无交易日']
        fetch = PublicBody(http)
        intervals = [(day, day) for day in days] if per_day else [(days[0], days[-1])]
        if per_day and identity == 'szse.options':
            intervals = [(first, last) for first, last in intervals if first >= '2022-09-19']
        result, errors = {}, []

        if per_day and identity == 'szse.options':
            consecutive_transport = 0
            for idx, (first, last) in enumerate(intervals):
                if idx > 0 and len(intervals) > 15:
                    sleep(0.25)
                try:
                    batch = parse(fetch, source, first, last)
                except Exception as error:
                    errors.append(f'{first} 至 {last} {error}')
                    is_transport = isinstance(error, httpx.TransportError) or (
                        isinstance(error, providers.SourceFailure) and isinstance(error.__cause__, httpx.TransportError)
                    )
                    if is_transport:
                        consecutive_transport += 1
                        if consecutive_transport >= 3:
                            errors.append(f'{first} 起深交所连接中断，中止剩余 {len(intervals) - idx - 1} 日请求: {error}')
                            break
                    else:
                        consecutive_transport = 0
                    continue
                consecutive_transport = 0
                for key, rows in batch.items():
                    if key in outputs and rows:
                        result.setdefault(key, []).extend(rows)
                if not any(batch.values()):
                    errors.append(f'{first} 尚无披露')
            return result, errors

        def run_interval(interval):
            first, last = interval
            try:
                return first, last, parse(fetch, source, first, last), None
            except Exception as error:
                return first, last, None, error

        if per_day and len(intervals) > 8:
            with ThreadPoolExecutor(max_workers=6) as pool:
                fetched = list(pool.map(run_interval, intervals))
        else:
            fetched = [run_interval(interval) for interval in intervals]

        for first, last, batch, error in fetched:
            if error is not None:
                errors.append(f'{first} 至 {last} {error}')
                continue
            for key, rows in batch.items():
                if key in outputs and rows:
                    result.setdefault(key, []).extend(rows)
            if per_day and not any(batch.values()):
                errors.append(f'{first} 尚无披露')
        return result, errors

    return task(store, config, identity, description, outputs, collect)


def irs_tables(fetch, source, first, last):
    """同一条公开曲线供历史与参考看板使用。"""
    rows = providers.irs(fetch, source, first, last)
    if first <= rows['swap.mid_history'][0]['date'] <= last:
        rows['swap.reference_curve'] = rows['liquidity_shibor3m_swap']
        return rows
    return {}


def exchange_specs(store, config):
    """将中金所、上交所、深交所和新交所各设置独立回执。"""
    return [
        parsed_spec(store, config, 'cffex.daily', '中金所股指期货与股指期权', (
            'cffex_if', 'cffex_ih', 'cffex_ic', 'cffex_im', 'pcr_ho', 'pcr_io', 'pcr_mo'),
            providers.cffex, dict(url='http://www.cffex.com.cn/sj/hqsj/rtj/{month}/{day}/{date}_1.csv',
                                  referer='http://www.cffex.com.cn/lsjysj/'), per_day=True),
        parsed_spec(store, config, 'sse.options', '上交所期权日终成交与持仓',
            tuple('pcr_' + code for code in SSE_PRODUCTS), providers.exchange_options,
            dict(kind='sse', url='https://query.sse.com.cn/commonQuery.do', referer='https://www.sse.com.cn/',
                 products=SSE_PRODUCTS, sql_id='COMMON_SSE_ZQPZ_YSP_QQ_SJTJ_MRTJ_CX'), per_day=True),
        parsed_spec(store, config, 'szse.options', '深交所创业板 ETF 期权 PCR', ('pcr_159915',),
            providers.exchange_options, dict(kind='szse', url='https://investor.szse.cn/api/report/ShowReport/data',
                referer='https://investor.szse.cn/market/option/day/index.html', products=('159915',)), per_day=True),
        parsed_spec(store, config, 'sgx.a50', '新交所 A50 期货日成交与持仓', ('sgx_a50_daily',),
            providers.sgx, dict(url='https://api.sgx.com/derivatives/v1.0/history/cc/CN')),
        parsed_spec(store, config, 'chinamoney.irs', '银行间互换历史与当前曲线',
            ('swap.mid_history', 'liquidity_shibor3m_swap', 'swap.reference_curve'), irs_tables,
            dict(url='https://www.chinamoney.com.cn/ags/ms/cm-u-bk-shibor/Ifcc',
                 params=dict(cfgItemType='71', curveId='16', lang='CN'))),
    ]


def repo_spec(store, config):
    """更新银行间 FR007、FDR007 定盘利率。"""
    identity = 'liquidity_repo_fixing'

    def collect(http):
        """官网用只读表单接受日期区间。"""
        days, _ = window(store, config, (identity,))
        if not days:
            return {}, ['请求区间内无交易日']
        url = 'https://www.chinamoney.com.cn/ags/ms/cm-u-bk-currency/FrrHis'
        data = http.post_json(url, data=dict(startDate=days[0], endDate=days[-1], lang='CN'))
        rows = []
        for row in data['records']:
            day, values = row['lfiProducDate'], row['frValueMap']
            if days[0] <= day <= days[-1]:
                rows.append(dict(date=day, fr007=number(values['FR007']), fdr007=number(values['FDR007'])))
        return {identity: rows}, []

    return task(store, config, 'chinamoney.repo', '全国银行间回购定盘利率', (identity,), collect)

