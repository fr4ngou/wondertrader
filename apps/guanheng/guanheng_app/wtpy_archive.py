"""核对 wtpy 归档收据，读取资金、成交及策略实际发布的明细。"""
import csv
from datetime import datetime
from hashlib import sha256
import json
import math
import os
import re

from guanheng_market_client.runtime_status import _open_status_file

from .backtest_performance import _fraction, _money, preview_navs
from .published_json import _object, contained_path


MARKER = 'wtpy-completed.json'
SCOPE = 'wtpy-native-backtest-v1'
V1 = 'guanheng.wtpy-backtest-archive.v1'
V2 = 'guanheng.wtpy-backtest-archive.v2'
# 键为公开的分页资源名，值为收据允许绑定的文件及其原生字段顺序。
DATASETS = {
    'positions': ('positions.csv', ('date', 'code', 'volume', 'closeprofit', 'dynprofit')),
    'signals': ('signals.csv', ('code', 'target', 'sigprice', 'gentime', 'usertag')),
    'closes': ('closes.csv', ('code', 'direct', 'opentime', 'openprice', 'closetime', 'closeprice', 'qty',
                              'profit', 'maxprofit', 'maxloss', 'totalprofit', 'entertag', 'exittag',
                              'openbarno', 'closebarno')),
    'decisions': ('decisions.json', None),
}
FUNDS = ('date', 'closeprofit', 'positionprofit', 'dynbalance', 'fee')
TRADES = ('code', 'time', 'direct', 'action', 'price', 'qty', 'tag', 'fee', 'barno')
SIDES = {('LONG', 'OPEN'): 'BUY', ('SHORT', 'CLOSE'): 'BUY',
         ('LONG', 'CLOSE'): 'SELL', ('SHORT', 'OPEN'): 'SELL'}


def _local_file(directory, name):
    """收据和原件必须为当前运行目录直接持有的普通文件。"""
    path = directory / name
    if contained_path(directory, path) != path or not path.is_file():
        raise ValueError('wtpy 归档原件缺失或引用其他位置')
    return path


def _owns_file(stream):
    """打开的原件须仅有运行目录中的这一条硬链接。"""
    if os.fstat(stream.fileno()).st_nlink != 1:
        raise ValueError('wtpy 归档文件被其他目录共用')


def _stamp(value, pattern):
    """WT 数字日期和时刻须按固定宽度往返。"""
    day = datetime.strptime(value, pattern)
    if day.strftime(pattern) != value:
        raise ValueError('wtpy 归档时刻无效')


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value) is not None


def _invalid_number(_):
    raise ValueError('wtpy 归档包含非有限 JSON 数值')


def _json(raw):
    """拒绝重复键及溢出到无穷的数字，避免公开 JSON 失真。"""
    def number(value):
        result = float(value)
        if not math.isfinite(result):
            _invalid_number(value)
        return result

    return json.loads(raw, object_pairs_hook=_object, parse_constant=_invalid_number, parse_float=number)


def _readable(value):
    return isinstance(value, str) and bool(value.strip()) and all(ord(char) >= 32 for char in value)


def _v2_metadata(receipt):
    """元信息由发布方显式声明；缺少来源证据时保留未知。"""
    if not all(_readable(receipt.get(key)) for key in
               ('strategy_id', 'strategy_name', 'strategy_version', 'display_name', 'source')):
        raise ValueError('wtpy 策略或读取通道无效')
    data = receipt['provenance']
    if (not isinstance(data, dict) or set(data) != {'kind', 'snapshot_sha256', 'adjustment', 'history_start',
            'history_end', 'fees_sha256', 'parameters'}
            or data['kind'] not in ('local_archive', 'qmt_terminal', 'local_csv', 'unspecified')
            or not _readable(data['adjustment']) or not isinstance(data['parameters'], dict)):
        raise ValueError('wtpy 行情来源说明无效')
    for field in ('snapshot_sha256', 'fees_sha256'):
        if data[field] is not None and not _digest(data[field]):
            raise ValueError('wtpy 输入或费用摘要无效')
    for field in ('history_start', 'history_end'):
        if data[field] is not None:
            if type(data[field]) is not int:
                raise ValueError('wtpy 行情窗口日期无效')
            _stamp(str(data[field]), '%Y%m%d')
    if (data['history_start'] is not None and data['history_end'] is not None
            and data['history_start'] > data['history_end']):
        raise ValueError('wtpy 行情起止日期无效')


def receipt_for(directory):
    """读取绑定运行身份的完成收据；旧版沿其已发布的策略和文件合同核验。"""
    with _open_status_file(_local_file(directory, MARKER)) as stream:
        _owns_file(stream)
        raw = stream.read()
    receipt = _json(raw)
    if (not isinstance(receipt, dict) or receipt.get('schema') not in (V1, V2)
            or not re.fullmatch(r'[a-f0-9]{32}', directory.name) or receipt.get('run_id') != directory.name
            or type(receipt.get('start')) is not int or type(receipt.get('end')) is not int
            or receipt['start'] >= receipt['end'] or not isinstance(receipt.get('initial_capital_cny'), str)
            or _fraction(receipt['initial_capital_cny']) <= 0 or not _digest(receipt['porter_sha256'])):
        raise ValueError('wtpy 完成收据信息无效')
    required = {'funds.csv', 'trades.csv'}
    files = receipt['files']
    if not isinstance(files, dict) or not required <= set(files):
        raise ValueError('wtpy 归档缺少资金或成交文件')
    if receipt['schema'] == V1:
        if (receipt.get('source') != 'qmt_proxy' or receipt.get('strategy_id') != 'resonance-regime-v1'
                or receipt.get('strategy_name') != 'resonance_v1' or not _readable(receipt.get('strategy_version'))
                or not _digest(receipt['retained_sha256']) or set(files) != required):
            raise ValueError('旧版 wtpy 完成收据无效')
    else:
        _v2_metadata(receipt)
        if set(files) - required - {name for name, _ in DATASETS.values()}:
            raise ValueError('wtpy 完成收据包含未知数据集')
    for stamp in ('start', 'end'):
        _stamp(str(receipt[stamp]), '%Y%m%d%H%M')
    for name, item in files.items():
        if (not isinstance(item, dict) or not _digest(item.get('sha256'))
                or type(item.get('rows')) is not int or item['rows'] < 0):
            raise ValueError('wtpy 原件摘要或记录数无效')
        _local_file(directory, name)
    if not files['funds.csv']['rows']:
        raise ValueError('wtpy 完成归档缺少资金记录')
    return receipt, sha256(raw).hexdigest()


def _rows(directory, name, fields, evidence, check):
    """从同一个只读句柄解析和摘要；完成整份核验后调用方才能发布投影。"""
    digest, count = sha256(), 0
    with _open_status_file(_local_file(directory, name)) as stream:
        _owns_file(stream)
        def lines():
            for line_number, line in enumerate(stream):
                check()
                digest.update(line)
                yield line.decode('utf-8' if line_number else 'utf-8-sig')
        try:
            reader = csv.DictReader(lines(), strict=True)
            if tuple(reader.fieldnames or ()) != fields:
                raise ValueError('wtpy 原生 CSV 列名无效')
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError('wtpy 原生 CSV 行与列名不符')
                count += 1
                yield row
        except csv.Error as error:
            raise ValueError('wtpy 原生 CSV 编码无效') from error
    if count != evidence['rows'] or digest.hexdigest() != evidence['sha256']:
        raise ValueError('wtpy 原件摘要或记录数与完成收据不符')


def outputs(directory, receipt, check, *, offset=0, limit=0):
    """逐日净资产等于本金加已扣费的 dynbalance；成交按文件行次分页。"""
    initial = _fraction(receipt['initial_capital_cny'])
    funds, points, navs, trades = [], [], [], []
    start, end = str(receipt['start']), str(receipt['end'])
    for row in _rows(directory, 'funds.csv', FUNDS, receipt['files']['funds.csv'], check):
        date = row['date']
        _stamp(date, '%Y%m%d')
        if not start[:8] <= date <= end[:8] or points and points[-1][0] >= date:
            raise ValueError('wtpy 资金日期超出窗口、无序或重复')
        for key in ('closeprofit', 'positionprofit', 'fee'):
            _fraction(row[key])
        nav = initial + _fraction(row['dynbalance'])
        navs.append(nav)
        points.append([date, _money(nav)])
        funds.append(row)
    # v1 是日盘 ETF 专用格式；通用 CTA 的夜盘成交自然日可早于资金结算交易日。
    etf_days = {date for date, _ in points} if receipt['schema'] == V1 else None
    for index, row in enumerate(_rows(directory, 'trades.csv', TRADES, receipt['files']['trades.csv'], check)):
        stamp = row['time']
        _stamp(stamp, '%Y%m%d%H%M')
        side = SIDES.get((row['direct'], row['action']))
        if (not start <= stamp <= end or (etf_days is not None and stamp[:8] not in etf_days) or not side
                or not row['code'] or not re.fullmatch(r'[0-9]+', row['barno'])
                or _fraction(row['price']) <= 0 or _fraction(row['qty']) <= 0 or _fraction(row['fee']) < 0):
            raise ValueError('wtpy 成交记录无效')
        if offset <= index < offset + limit:
            trades.append(dict(index=index, date=stamp[:8], time=stamp, symbol=row['code'], side=side,
                               direction=row['direct'], action=row['action'], price=row['price'], quantity=row['qty'],
                               fee_cny=row['fee'], tag=row['tag'], barno=row['barno']))
    return points, funds, trades, navs


def catalog_entry(directory, receipt, digest, check, *, summaries):
    """目录共用运行身份和原件摘要；wtpy 没有原报告协议的宿主与请求编号。"""
    identity = (receipt['retained_sha256'] if receipt['schema'] == V1
                else (receipt['provenance']['snapshot_sha256'] or digest))
    config = dict(label=receipt.get('display_name', 'wtpy 八 ETF 共振'), name=receipt['strategy_name'],
                  start=receipt['start'], end=receipt['end'], session_sha256=identity, max_seconds=None)
    item = dict(run_id=receipt['run_id'], owner_id=None, request_id=None, scope=SCOPE, configuration=config,
                record_count=receipt['files']['funds.csv']['rows'], report_sha256=digest, receipt_sha256=digest)
    _, _, _, navs = outputs(directory, receipt, check)
    if summaries:
        initial = _fraction(receipt['initial_capital_cny'])
        item['summary'] = dict(strategy=dict(id=receipt['strategy_id'], version=receipt['strategy_version']),
                               initial_capital_cny=_money(initial), performance=preview_navs(initial, navs))
    return item


def detail(directory, receipt, digest, check, offset, limit):
    """返回同一收据的完整资金曲线，以及原生成交页和精确总行数。"""
    points, funds, trades, _ = outputs(directory, receipt, check, offset=offset, limit=limit)
    result = dict(schema='guanheng.wtpy-backtest-view.v1', run_id=receipt['run_id'], receipt_sha256=digest,
                strategy=dict(id=receipt['strategy_id'], version=receipt['strategy_version']),
                initial_capital_cny=_money(_fraction(receipt['initial_capital_cny'])), source=receipt['source'],
                points=points, funds=funds,
                trades=dict(total=receipt['files']['trades.csv']['rows'], offset=offset, items=trades))
    if receipt['schema'] == V2:
        # 空文件没有下一页请求，须在展示“0 条”前核验。非空附件在打开时核验全部原件。
        for key, (name, _) in DATASETS.items():
            if name in receipt['files'] and receipt['files'][name]['rows'] == 0:
                dataset_page(directory, receipt, digest, check, key, 0, 0)
        result.update(schema='guanheng.wtpy-backtest-view.v2', display_name=receipt['display_name'],
                      provenance=receipt['provenance'],
                      configuration={key: receipt[key] for key in ('start', 'end', 'porter_sha256')},
                      datasets={key: receipt['files'].get(name, {}).get('rows')
                                for key, (name, _) in DATASETS.items()})
    return result


def _table_row(dataset, row, start, end):
    """按 WT 原生单位核验字段，日期和金额文本保持原文件精度。"""
    if not _readable(row['code']):
        raise ValueError('wtpy 明细证券代码为空')
    if dataset == 'positions':
        _stamp(row['date'], '%Y%m%d')
        if not start[:8] <= row['date'] <= end[:8]:
            raise ValueError('wtpy 持仓日期超出窗口')
        for key in ('volume', 'closeprofit', 'dynprofit'):
            _fraction(row[key])
    elif dataset == 'signals':
        stamp = row['gentime']
        # WT 原生信号时钟为 YYYYMMDDHHMMSSmmm，部分回放器只给到分钟。
        if len(stamp) == 17 and re.fullmatch(r'[0-9]{17}', stamp):
            _stamp(stamp[:14], '%Y%m%d%H%M%S')
        else:
            _stamp(stamp, '%Y%m%d%H%M')
        if not start <= stamp[:12] <= end:
            raise ValueError('wtpy 信号时间超出窗口')
        _fraction(row['target'])
        _fraction(row['sigprice'])
    else:
        for key in ('opentime', 'closetime'):
            _stamp(row[key], '%Y%m%d%H%M')
        if (row['opentime'] > row['closetime'] or not start <= row['closetime'] <= end
                or row['direct'] not in ('LONG', 'SHORT') or _fraction(row['qty']) <= 0
                or not all(re.fullmatch(r'[0-9]+', row[key]) for key in ('openbarno', 'closebarno'))):
            raise ValueError('wtpy 平仓记录无效')
        for key in ('openprice', 'closeprice', 'profit', 'maxprofit', 'maxloss', 'totalprofit'):
            _fraction(row[key])


def dataset_page(directory, receipt, digest, check, dataset, offset, limit):
    """返回声明的数据集页；核验过的空表是 0 行，未发布的数据集由路由报告 404。"""
    name, fields = DATASETS[dataset]
    evidence = receipt['files'][name]
    start, end = str(receipt['start']), str(receipt['end'])
    if dataset == 'decisions':
        with _open_status_file(_local_file(directory, name)) as stream:
            _owns_file(stream)
            raw = stream.read()
        check()
        if sha256(raw).hexdigest() != evidence['sha256']:
            raise ValueError('wtpy 策略决策文件摘要无效')
        records = _json(raw)
        if not isinstance(records, list) or len(records) != evidence['rows']:
            raise ValueError('wtpy 策略决策记录数无效')
        for row in records:
            check()
            if not isinstance(row, dict) or type(row.get('trading_date')) is not int:
                raise ValueError('wtpy 策略决策缺少交易日')
            day = str(row['trading_date'])
            _stamp(day, '%Y%m%d')
            if not start[:8] <= day <= end[:8]:
                raise ValueError('wtpy 策略决策日期超出窗口')
        items = records[offset:offset+limit]
    else:
        items = []
        for index, row in enumerate(_rows(directory, name, fields, evidence, check)):
            _table_row(dataset, row, start, end)
            if offset <= index < offset + limit:
                items.append(row)
    return dict(run_id=receipt['run_id'], receipt_sha256=digest, dataset=dataset,
                total=evidence['rows'], offset=offset, items=items)
