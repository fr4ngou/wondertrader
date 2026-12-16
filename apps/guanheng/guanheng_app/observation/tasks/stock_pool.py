"""沪深北上市股票池供独立任务按日计算。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
import json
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
_BS_LIMIT = Semaphore(3)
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
    """独立进程拥有 SDK 全局连接，并发数限 3 以免挤爆 BaoStock 远端连接。"""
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


def bse_pool(http, *, float_shares=None):
    """按北交所当前列表读取代码与上市日，沿接口返回页数继续。"""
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
