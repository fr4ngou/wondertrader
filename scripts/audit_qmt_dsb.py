"""Compare serial QMT history reads with the published WT archive, without publishing anything."""

import argparse
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from datetime import datetime, time, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


FIELDS = ('open', 'high', 'low', 'close', 'volume', 'amount')
PERIODS = ('m1', 'm5', 'd1')


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def config_path(repo):
    state = repo / 'build/guanheng-manager'
    db = (state / 'guanheng-manager.sqlite3').resolve(strict=True)
    with closing(sqlite3.connect(db.as_uri() + '?mode=ro', uri=True)) as conn:
        row = conn.execute('SELECT version FROM settings WHERE id=1').fetchone()
    if row is None:
        raise ValueError('观衡没有已发布的配置，请指定 --collection-config')
    return state / 'config' / str(row[0]) / 'collection.json'


def values(row):
    return row.open, row.high, row.low, row.close, row.vol, row.money


def stamp(key):
    day, relative = key
    return f'{day:08d} {relative % 10000:04d}' if relative else f'{day:08d}'


def compare(qmt, dsb, limit):
    missing = qmt.keys() - dsb.keys()
    extra = dsb.keys() - qmt.keys()
    changed = [key for key in qmt.keys() & dsb.keys() if qmt[key] != dsb[key]]
    detail = []
    for key in sorted(missing | extra | set(changed))[:limit]:
        fields = FIELDS
        if key in qmt and key in dsb:
            fields = [field for field, left, right in zip(FIELDS, qmt[key], dsb[key]) if left != right]
        detail.append(dict(time=stamp(key), fields=fields,
                           qmt=dict(zip(FIELDS, qmt[key])) if key in qmt else None,
                           dsb=dict(zip(FIELDS, dsb[key])) if key in dsb else None))
    if not qmt and not dsb:
        status = 'both_empty'
    elif not qmt:
        status = 'qmt_empty'
    elif not dsb:
        status = 'dsb_empty'
    elif missing or extra or changed:
        status = 'different'
    else:
        status = 'match'
    return dict(status=status, qmt_rows=len(qmt), dsb_rows=len(dsb), missing_in_dsb=len(missing),
                extra_in_dsb=len(extra), different_values=len(changed), examples=detail)


def fingerprint(rows):
    if rows:
        return sha256(json.dumps(sorted(rows.items()), allow_nan=False, separators=(',', ':')).encode()).hexdigest()
    return None


def cross_matches(period, signatures):
    by_qmt, by_dsb = defaultdict(list), defaultdict(list)
    for symbol, (qmt, dsb) in signatures.items():
        if qmt:
            by_qmt[qmt].append(symbol)
        if dsb:
            by_dsb[dsb].append(symbol)
    for symbol, (qmt, dsb) in signatures.items():
        if qmt == dsb:
            continue
        qmt_matches = [other for other in by_dsb.get(qmt, ()) if other != symbol]
        dsb_matches = [other for other in by_qmt.get(dsb, ()) if other != symbol]
        if qmt_matches or dsb_matches:
            yield dict(symbol=symbol, period=period, qmt_matches_other_dsb=qmt_matches,
                       dsb_matches_other_qmt=dsb_matches)


def dsb_day(codec, path, day, period, archive):
    if not path.is_file():
        return {}, False
    before = path.stat()
    rows = [row for row in codec.read(path) if row.date == day]
    after = path.stat()
    if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError('DSB 在读取时发生变化')
    if not all(map(archive.valid, rows)):
        raise ValueError('DSB 含无效行情行')
    return {key: values(row) for key, row in archive.index(rows, period).items()}, True


def audit(source, codec, archive, history, day, symbols, periods, rpc, limit, output, rpc_error):
    from history.bars import SHANGHAI

    start = datetime.combine(datetime.strptime(str(day), '%Y%m%d').date(), time(), SHANGHAI)
    end = start + timedelta(days=1)
    total = len(symbols) * len(periods)
    statuses = Counter()
    signatures = {period: {} for period in periods}
    clock = perf_counter()
    with (output / 'comparisons.jsonl').open('x', encoding='utf-8') as report:
        try:
            for period in periods:
                for symbol in symbols:
                    wt_code = f'{archive.EXCHANGE[symbol[-2:]]}.{symbol[:6]}'
                    path = history / archive.bar_path(symbol, period)
                    item = dict(symbol=symbol, period=period, dsb=str(path))
                    try:
                        started = perf_counter()
                        if rpc == 'single':
                            result = source.query(wt_code, period, start, end, as_of=end)
                        else:
                            result = source.query_closed_batch([wt_code], period, day)[wt_code]
                        item['qmt_ms'] = round((perf_counter() - started) * 1000, 1)
                        verified = archive.verified_bars(result, period, day) if result.bars else {}
                        if verified is None or not result.complete:
                            raise ValueError('QMT 返回的行情未通过归档校验')
                        qmt = {key: values(row) for key, row in verified.items()}
                    except (rpc_error, OSError, RuntimeError, ValueError, KeyError) as error:
                        code_fn = getattr(error, 'code', None)
                        err_text = (code_fn().name if isinstance(error, rpc_error) and callable(code_fn)
                                    else f'{type(error).__name__}: {error}')
                        item.update(status='qmt_error', error=err_text)
                    else:
                        try:
                            started = perf_counter()
                            dsb, exists = dsb_day(codec, path, day, period, archive)
                            item.update(compare(qmt, dsb, limit), dsb_exists=exists,
                                        dsb_ms=round((perf_counter() - started) * 1000, 1))
                            signatures[period][symbol] = (fingerprint(qmt), fingerprint(dsb))
                        except (OSError, ValueError) as error:
                            item.update(status='dsb_error', error=f'{type(error).__name__}: {error}')
                    report.write(json.dumps(item, ensure_ascii=False, allow_nan=False) + '\n')
                    statuses[item['status']] += 1
                    checked = sum(statuses.values())
                    if checked % 100 == 0 or checked == total:
                        report.flush()
                        print(f'已核对 {checked}/{total} 项 {dict(statuses)}', flush=True)
        finally:
            candidates = [item for period in periods for item in cross_matches(period, signatures[period])]
            (output / 'cross-symbol.json').write_text(json.dumps(candidates, indent=2), encoding='utf-8')
            summary = dict(day=day, rpc=rpc, securities=len(symbols), periods=periods, checked=sum(statuses.values()),
                           total=total, statuses=statuses, cross_symbol_candidates=len(candidates),
                           elapsed_seconds=round(perf_counter() - clock, 2))
            (output / 'summary.json').write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return 0 if set(statuses) <= {'match', 'both_empty'} else 1


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--day', required=True, help='已收盘交易日 YYYYMMDD')
    cli.add_argument('--symbols', nargs='+', help='只测试清单中的这些代码，例如 510050.SH 510020.SH')
    cli.add_argument('--rpc', choices=('single', 'batch-one'), default='single',
                     help='默认走 QueryBars；batch-one 走归档的 QueryBarsBatch，每批只传一个证券')
    cli.add_argument('--collection-config', type=Path, help='生效的 collection.json；缺省读取观衡当前版本')
    cli.add_argument('--client-config', type=Path, help='专用核对凭据 client.json（建议独立 client_id，不与生产共享）；缺省回退至 collection.json 的 client_config')
    cli.add_argument('--helper', type=Path, help='WtDtHelper.dll；缺省优先取配置 data_helper 或工程原生运行包')
    cli.add_argument('--output', type=Path, help='尚不存在的输出目录；缺省在工程 build 下新建')
    cli.add_argument('--diff-limit', type=int, default=10, help='每证券每周期最多保留多少条差异样例')
    args = cli.parse_args()
    repo = next((path for path in Path(__file__).resolve().parents
                 if (path / 'src/QmtAdapters/history/bars.py').is_file()), None)
    if repo is None:
        cli.error('请把脚本放在 wondertrader 工程中，例如 build 目录')
    if len(args.day) != 8 or not args.day.isascii() or not args.day.isdecimal() or args.diff_limit < 0:
        cli.error('日期须为 YYYYMMDD，差异样例上限须非负')
    try:
        day = datetime.strptime(args.day, '%Y%m%d').date()
    except ValueError:
        cli.error('日期无效')

    sys.path[:0] = [str(repo / 'src/QmtAdapters'), str(repo / 'apps/guanheng_manager')]
    from guanheng_manager.collection import _read_manifest, locations
    from guanheng_manager.connections import adapter_imports, runtime, verify_runtime_role
    from history.bars import HistorySource, SHANGHAI

    try:
        if datetime.now(SHANGHAI) < datetime.combine(day, time(15), SHANGHAI):
            raise ValueError('请在目标交易日收盘后核对')
        cfg_file = (args.collection_config or config_path(repo)).resolve(strict=True)
        cfg = read_json(cfg_file)
        work, _, history = locations(cfg)
        manifest = _read_manifest(work / 'manifests' / f'{args.day}.json', int(args.day))
        symbols = list(dict.fromkeys(code.upper() for code in args.symbols)) if args.symbols else manifest['symbols']
        unknown = sorted(set(symbols) - set(manifest['symbols']))
        if unknown:
            raise ValueError(f'以下证券不在当日归档清单内：{", ".join(unknown)}')
        adapter_imports(cfg['client_stubs'])
        import grpc
        from proxy import collection_archive as archive
        from sdk.python_client import Client

        if args.client_config:
            bundle = args.client_config.resolve(strict=True)
        else:
            raw_bundle = Path(cfg['client_config'])
            if not raw_bundle.is_absolute():
                raw_bundle = cfg_file.parent / raw_bundle
            bundle = raw_bundle.resolve(strict=True)
        info = runtime(bundle, cfg['client_stubs'], timeout=5)
        verify_runtime_role(info, 'fullpush')
        if not info.get('agent_ready'):
            raise ValueError('全推 Agent 尚未就绪')
        if args.helper:
            helper = args.helper.resolve(strict=True)
        elif cfg.get('data_helper'):
            raw_helper = Path(cfg['data_helper'])
            if not raw_helper.is_absolute():
                raw_helper = cfg_file.parent / raw_helper
            helper = raw_helper.resolve(strict=True)
        else:
            helper = (repo / 'build/wt-native/runtime' /
                      ('WtDtHelper.dll' if os.name == 'nt' else 'libWtDtHelper.so')).resolve(strict=True)
        output = (args.output or repo / 'build' /
                  f'qmt-dsb-audit-{args.day}-{args.rpc}-{datetime.now():%Y%m%d-%H%M%S-%f}').resolve()
        if output.is_relative_to(history.resolve()) or output.is_relative_to(work.resolve()):
            raise ValueError('输出目录不能放在正式归档或采集工作目录内')
        with ExitStack() as stack:
            if os.name == 'nt':
                stack.enter_context(os.add_dll_directory(str(helper.parent)))
            codec = archive.Dsb(helper)
            tmp = Path(stack.enter_context(TemporaryDirectory(prefix='qmt-dsb-audit-')))
            client_cfg = read_json(bundle)
            for cred_key in ('ca_file', 'cert_file', 'key_file', 'client_id_file'):
                cred_val = client_cfg.get(cred_key)
                if isinstance(cred_val, str) and cred_val and not Path(cred_val).is_absolute():
                    client_cfg[cred_key] = str((bundle.parent / cred_val).resolve())
            # SDK 对 client_id_file 的同级目录建订阅库，给本次核对单独的临时位置；
            # 若需与生产完全隔离的 client_id，请通过 --client-config 传入专用核对凭据包。
            local_id = tmp / 'client-id'
            local_id.write_bytes(Path(client_cfg['client_id_file']).read_bytes())
            client_cfg['client_id_file'] = str(local_id)
            temp_config = tmp / 'client.json'
            temp_config.write_text(json.dumps(client_cfg), encoding='utf-8')
            client = stack.enter_context(closing(Client(temp_config)))
            output.mkdir(parents=True, exist_ok=False)
            print(f'核对 {args.day}，{len(symbols)} 只证券，{args.rpc}，报告 {output}', flush=True)
            code = audit(HistorySource(client), codec, archive, history, int(args.day), symbols,
                         PERIODS, args.rpc, args.diff_limit, output, grpc.RpcError)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError) as error:
        cli.exit(2, f'核对无法继续：{error}\n')
    return code


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
