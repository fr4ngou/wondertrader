"""沪深北上市股票池供独立任务按日计算。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
import os
import re
import subprocess
import sys
from threading import Lock, Semaphore

import httpx

from ..stock_universe import shsz_listings
from .common import number

BSE_URL = 'https://www.bse.cn/nqxxController/nqxxCnzq.do?callback=guanhengBseList'
BSE_PAGE = 'https://www.bse.cn/nq/listedcompany.html'
SINA_KLINE = 'https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData'
_BS_LIMIT = Semaphore(1)
_BS_LOCK = Lock()
_BS_CHILDREN = set()
_BS_STOPPING = False


def stop_baostock_workers():
    """关闭派发，并结束本进程尚未收回的 BaoStock 子进程。"""
    global _BS_STOPPING
    with _BS_LOCK:
        _BS_STOPPING = True
        for child in _BS_CHILDREN:
            try:
                child.kill()
            except ProcessLookupError:
                pass


def bs_batch(plan, timeout):
    """独立进程拥有 SDK 全局连接，并发数限 1 以避免同 IP 并发 logout 踢掉相邻 BaoStock 会话。"""
    with _BS_LIMIT:
        with _BS_LOCK:
            if _BS_STOPPING:
                raise RuntimeError('市场观察正在停止')
            child = subprocess.Popen(
                [sys.executable, '-B', '-m', __package__ + '.baostock_worker'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                encoding='utf-8', errors='replace', creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            )
            _BS_CHILDREN.add(child)
        try:
            with child:
                try:
                    out, err = child.communicate(json.dumps(plan), timeout=timeout)
                except BaseException:
                    child.kill()
                    child.communicate()
                    raise
        finally:
            with _BS_LOCK:
                _BS_CHILDREN.discard(child)
    if child.returncode:
        reason = err.strip().splitlines()
        raise ValueError(f'BaoStock 子进程退出 {child.returncode} {reason[-1] if reason else ""}')
    info = json.loads(out)
    return info['results'], info['errors']


def shsz_pool(timeout=120):
    """读取沪深上市区间，独占本次 SDK 连接。"""
    results, errors = bs_batch([('pool', 'listed', [])], timeout)
    if errors:
        raise ValueError(errors['pool'])
    return shsz_listings(*results['pool'])


def _ant_bse_pool(http):
    """北交所官网不可达时，通过蚂蚁码表接口兜底读取上市代码与上市日期。"""
    key = os.environ.get('FINANCIAL_DATA_API_KEY', '').strip()
    if not key:
        return {}
    url = 'https://dfdatamcpnexus-prod.antgroup-inc.cn/api/v1/common_query'
    payload = {
        'mode': 'data',
        'requests': [{
            'url': '/api/v1/common/symbol-by-cond',
            'params': {'market': '北京证券交易所', 'asset_type': '股票'},
        }],
    }
    text = http.post_text(url, json=payload, headers={'X-API-Key': key, 'X-API-Version': '1.7.0'})
    body = json.loads(text)
    if body.get('status') != 'SUCCESS':
        return {}
    group, = body['results']
    fields = group['meta']['fields']
    result = {}
    for values in group['data']:
        row = dict(zip(fields, values))
        if row.get('trading_state') in ('退市', '未上市'):
            continue
        symbol = row.get('symbol')
        listed_raw = row.get('listed_status')
        if not isinstance(symbol, str) or not re.fullmatch(r'[0-9]{6}\.BJ', symbol):
            continue
        if not isinstance(listed_raw, str) or len(listed_raw) < 10:
            continue
        try:
            listed = date.fromisoformat(listed_raw[:10]).isoformat()
        except ValueError:
            continue
        result['bj.' + symbol[:6]] = (listed, '')
    return result


def bse_pool(http, *, float_shares=None):
    """按北交所当前列表读取代码与上市日，沿接口返回页数继续；失败时尝试蚂蚁码表兜底。"""
    try:
        result = {}
        http.get_bytes(BSE_PAGE)
        page = 0
        while True:
            params = {'page': str(page), 'typejb': 'T', 'xxfcbj[]': '2', 'xxzqdm': '',
                      'sortfield': 'xxzqdm', 'sorttype': 'asc'}
            text = http.post_text(BSE_URL, data=params, headers={'Referer': BSE_PAGE})
            match = re.fullmatch(r'\s*guanhengBseList\((.*)\);?\s*', text, re.S)
            if not match:
                raise ValueError('北交所上市股票列表响应格式变化')
            packet, = json.loads(match[1])
            rows = packet['content']
            for row in rows:
                stamp = row['fxssrq']
                if '/' in stamp:
                    listed = date(*map(int, stamp.split('/')))
                else:
                    listed = date.fromisoformat(stamp)
                code = 'bj.' + row['xxzqdm']
                result[code] = (listed.isoformat(), '')
                if float_shares is not None:
                    volume = number(row.get('xxfxsgb'))
                    stamp = str(row.get('xxjsrq') or '')
                    if volume and volume > 0 and len(stamp) == 8:
                        float_shares[code] = (date.fromisoformat(stamp).isoformat(), volume)
            page += 1
            if not rows or page >= int(packet['totalPages']):
                break
        if not result:
            raise ValueError('北交所上市股票列表为空')
        return result
    except (httpx.HTTPError, ValueError):
        try:
            fallback = _ant_bse_pool(http)
        except Exception:
            fallback = {}
        if fallback:
            return fallback
        raise


def bse_daily(http, float_shares):
    """返回定日北交所公开行情，只有已确认股本时才计算换手率。"""
    page_url = 'https://www.bse.cn/nq/quotation.html'
    url = 'https://www.bse.cn/nqhqController/nqhq_en.do'
    http.get_bytes(page_url)
    results = {}
    page = 0
    while True:
        params = dict(page=str(page), type_en='["B"]', sortfield='hqcjsl', sorttype='desc', xxfcbj_en='[2]', zqdm='')
        text = http.post_text(url, data=params, headers={'Referer': page_url})
        match = re.search(r'\(\s*(\[.*\])\s*\)\s*;?\s*$', text, re.S)
        if match:
            text = match[1]
        payload, = json.loads(text)
        batch = payload['content']
        for row in batch:
            day = date.fromisoformat(str(row['hqjsrq'])).isoformat()
            code = 'bj.' + row['hqzqdm']
            volume, close, prior = (number(row.get(key)) for key in ('hqcjsl', 'hqzjcj', 'hqzrsp'))
            if volume is None or volume <= 0 or close is None or prior is None:
                continue
            stamp, shares = float_shares.get(code, (None, None))
            results.setdefault(day, {})[code] = dict(date=day, code=code, close=close, preclose=prior,
                tradestatus='1', volume=int(volume), amount=number(row.get('hqcjje')),
                turn=100*volume/shares if stamp == day else None)
        page += 1
        if not batch or page >= int(payload['totalPages']):
            return results


def bse_sina_history(http, codes, first, last, *, datalen=120, max_workers=6):
    """从新浪公开日线读取北交所历史各日行情，补充非最新交易日与前收推算。"""
    results = {}
    targets = sorted(code for code in codes if code.startswith('bj.'))
    if not targets:
        return results

    def fetch_one(code):
        """单只北交所股票失败或未开盘不影响其余标的。"""
        try:
            packet = http.get_json(
                SINA_KLINE,
                params=dict(symbol=code.replace('.', ''), scale='240', ma='no', datalen=str(datalen)),
            )
        except (httpx.HTTPError, ValueError):
            return []
        if not isinstance(packet, list):
            return []
        parsed = []
        prev_close = None
        for item in packet:
            day = str(item.get('day') or '')
            close = number(item.get('close'))
            volume = number(item.get('volume'))
            if day and close and close > 0:
                if first <= day <= last and volume is not None and volume > 0 and prev_close and prev_close > 0:
                    parsed.append((day, dict(
                        date=day, code=code, close=close, preclose=prev_close,
                        tradestatus='1', volume=int(volume), amount=None, turn=None,
                    )))
                prev_close = close
        return parsed

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for items in pool.map(fetch_one, targets):
            for day, row in items:
                results.setdefault(day, {})[row['code']] = row
    return results


def ant_bse_history(http, codes, first, last):
    """通过蚂蚁公开日线与估值接口读取北交所历史行情，补齐成交额与流通换手率。"""
    key = os.environ.get('FINANCIAL_DATA_API_KEY', '').strip()
    if not key:
        return {}
    targets = sorted(code.split('.')[1] + '.BJ' for code in codes if code.startswith('bj.'))
    if not targets:
        return {}
    url = 'https://dfdatamcpnexus-prod.antgroup-inc.cn/api/v1/common_query'
    headers = {'X-API-Key': key, 'X-API-Version': '1.7.0'}
    start_str, end_str = first + ' 00:00:00', last + ' 23:59:59'

    def post_batches(requests):
        groups = []
        for offset in range(0, len(requests), 20):
            text = http.post_text(url, json={'mode': 'data', 'requests': requests[offset:offset + 20]}, headers=headers)
            body = json.loads(text)
            if body.get('status') != 'SUCCESS':
                raise ValueError('蚂蚁北交所历史行情接口状态异常')
            groups.extend(body.get('results') or ())
        return groups

    kline_reqs = [
        {'url': '/api/v1/quote/kline-batch', 'params': {
            'symbols': targets[offset:offset + 10],
            'period': 'P_Day1', 'split': 'S_Unsplit',
            'start_date': start_str, 'end_date': end_str,
        }}
        for offset in range(0, len(targets), 10)
    ]
    num_days = max(1, (date.fromisoformat(last) - date.fromisoformat(first)).days + 1)
    mcap_chunk = max(1, min(50, 80 // num_days))
    mcap_reqs = [
        {'url': '/api/v1/stock/daily-valuation-indicators', 'params': {
            'symbols': targets[offset:offset + mcap_chunk],
            'start_date': start_str, 'end_date': end_str,
            'fields': ['symbol', 'trading_day', 'ab_float_market_cap'],
        }}
        for offset in range(0, len(targets), mcap_chunk)
    ]

    mcap_map = {}
    for group in post_batches(mcap_reqs):
        fields = group['meta']['fields']
        for values in group['data']:
            row = dict(zip(fields, values))
            sym = row.get('symbol')
            day = str(row.get('trading_day') or '')[:10]
            mcap = number(row.get('ab_float_market_cap'))
            if sym and day and mcap and mcap > 0:
                mcap_map[('bj.' + sym[:6], day)] = mcap

    results = {}
    for group in post_batches(kline_reqs):
        fields = group['meta']['fields']
        for values in group['data']:
            row = dict(zip(fields, values))
            sym = row.get('symbol')
            day = str(row.get('date') or '')[:10]
            if not sym or not (first <= day <= last):
                continue
            code = 'bj.' + sym[:6]
            close = number(row.get('close'))
            prior = number(row.get('previous_close'))
            vol = number(row.get('volume'))
            amt = number(row.get('amount'))
            if close is None or close <= 0 or prior is None or prior <= 0:
                continue
            if vol is None or vol <= 0:
                results.setdefault(day, {})[code] = dict(
                    date=day, code=code, close=close, preclose=prior,
                    tradestatus='0', volume=0, amount=0.0, turn=0.0,
                )
            else:
                mcap = mcap_map.get((code, day))
                turn = (100.0 * amt / mcap) if (amt is not None and amt >= 0 and mcap and mcap > 0) else None
                results.setdefault(day, {})[code] = dict(
                    date=day, code=code, close=close, preclose=prior,
                    tradestatus='1', volume=int(vol), amount=amt, turn=turn,
                )
    return results
