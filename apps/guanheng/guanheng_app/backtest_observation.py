"""从 WT 已发布的报告与成交文件构建观衡只读视图。"""

import base64
import csv
import json
from pathlib import Path
import re
from time import monotonic
from types import SimpleNamespace
import zlib

from guanheng_strategy_v1 import contextualize_diagnostics, failure_diagnostics
from guanheng_wt_runtime.retained_report import report_identity
from .backtest_day_view import build_day_view
from .backtest_performance import (
    build_comparison, build_performance, build_performance_preview, comparison_inputs, _fraction, _money,
)
from .backtest_schemas import ORIGINAL_REPORT_SCHEMA, PER_DATE_REPORT_SCHEMA, RETAINED_REPORT_SCHEMAS
from .backtest_visuals import build_visuals, project_native_tables
from .published_json import contained_path, read_status_snapshot
from .settings import default_backtest_root
from . import wtpy_archive, wtpy_native_results as native


SCHEMA = 'nbw-completed-archive-v1'
SCOPE = 'isolated-raw-BT; real-source/RT/broker/production-unqualified'
PACKED_SCHEMAS = {'nsb-report-v2', 'nsb-v2-report-v1', 'nsb-historical-report-v1'}


def _document(directory, name):
    """读取归档目录中的 JSON 对象。"""
    return read_status_snapshot(contained_path(directory, directory / name)).value


class ArchiveError(ValueError):
    """只读报告的公开错误和 HTTP 状态。"""

    def __init__(self, reason='已发布的 WT 回测报告暂不可读取', code=503):
        super().__init__(reason)
        self.code = code


def _unpack(record, *, check):
    """旧报告日记录已经保存，按其原编码读出正文。"""
    check()
    try:
        return json.loads(zlib.decompress(base64.b64decode(record['payload_b64'], validate=True)))
    except zlib.error as error:
        raise ArchiveError('回测日记录编码无效') from error


def _record(report, index, *, check):
    """读取所选交易日，书面解释保留报告族自己的字段。"""
    check()
    row = dict(report['records'][index])
    schema = report['schema']
    if schema == ORIGINAL_REPORT_SCHEMA:
        summary = {'signals': row['signals'], 'cash_deficit': row['cash_deficit']}
    elif schema in RETAINED_REPORT_SCHEMAS:
        summary = row.pop('result')
        outcome = row['outcome']
        natives = report_identity(report).natives if outcome else {}
        row['submit_vector'] = [] if outcome is None else [
            {'symbol': natives[target['symbol']], 'quantity': target['shares']}
            for target in outcome['submit_targets']]
    else:
        payload = _unpack(row, check=check)
        summary = payload.pop('header')
        row = {key: row[key] for key in ('trading_date', 'minute', 'status', 'reason')} | payload
    result = {'record': row, 'evaluation_summary': summary, 'report_schema': schema}
    if schema in RETAINED_REPORT_SCHEMAS:
        if summary is not None and 'diagnostics' in summary:
            execution = ('not_requested' if outcome is None else
                         'completed' if outcome['status'] == 'converged' else 'pending')
            result['diagnostics'] = contextualize_diagnostics(summary['diagnostics'], execution_state=execution)
        elif summary is None and 'diagnostics' in report:
            result['diagnostics'] = failure_diagnostics('warmup_required')
    return result


class BacktestArchive:
    """归档展示持有只读目录引用，每个请求沿同一时间预算读取。"""

    def __init__(self, root):
        self.root = Path(root)

    def _check(self, deadline):
        """在文件读取与逐日投影之间复核原请求截止。"""
        if monotonic() >= deadline:
            raise ArchiveError('回测报告读取超时，请重新读取')

    def _receipt(self, run_id):
        """打开根目录内的已完成回执，未完成运行不出现在报告页。"""
        if not re.fullmatch(r'[a-f0-9]{32}', run_id):
            raise ArchiveError('回测运行编号无效', 422)
        directory = contained_path(self.root, self.root / run_id)
        try:
            receipt = _document(directory, 'completed-archive.json')
        except FileNotFoundError:
            raise ArchiveError('当前归档没有所选的已完成报告', 404) from None
        if receipt.get('schema') == 'orr-completed-archive-v1':
            raise ArchiveError('此报告族由原报告入口读取', 410)
        if (receipt.get('schema') != SCHEMA or receipt.get('run_id') != run_id
                or receipt.get('exit_code') != 0 or receipt.get('forced') is True):
            raise ArchiveError()
        fields = ('label', 'name', 'start', 'end', 'session_sha256', 'max_seconds')
        receipt['configuration'] = {key: receipt['configuration'][key] for key in fields}
        return directory, receipt

    def _report(self, directory, receipt):
        """读取报告及其原始配置，按交易日与输入家族解释已发布数值。"""
        request = _document(directory, 'request.json')
        result = _document(directory, 'result.json')
        if request.get('run_id') != receipt['run_id'] or result.get('run_id') != receipt['run_id']:
            raise ArchiveError()
        report = result['report']
        schema = report['schema']
        if schema not in PACKED_SCHEMAS and schema not in (*RETAINED_REPORT_SCHEMAS, ORIGINAL_REPORT_SCHEMA):
            raise ArchiveError('此回测报告格式当前不可用')
        session = request['session']
        if schema == PER_DATE_REPORT_SCHEMA:
            session = session['session']
        return request, result, report, session

    def list(self, deadline, *, summaries=False):
        """仅列出完成回执，单个目录不可读时继续读取其余运行。"""
        runs, invalid, unarchived = [], 0, 0
        check = lambda: self._check(deadline)
        if str(self.root) == default_backtest_root() and not self.root.exists():
            return dict(schema='nbw-archive-summary-index-v1' if summaries else 'nbw-archive-index-v1',
                        runs=[], invalid_receipts=0, unarchived_runs=0, scope=SCOPE)
        for directory in native.locations(self.root, check):
            try:
                item, _, _ = native.read(self.root, directory, native.identity(self.root, directory), check, summaries=summaries)
                runs.append(item)
            except ArchiveError:
                raise
            except (OSError, ValueError, KeyError, TypeError, ArithmeticError, csv.Error):
                invalid += 1
        for path in self.root.iterdir():
            self._check(deadline)
            if path.name.startswith('.') or not path.is_dir() or (path/'.wtpy-running').exists():
                continue
            try:
                if (path / wtpy_archive.MARKER).exists():
                    directory, receipt, digest = self._wtpy_receipt(path.name)
                    runs.append(wtpy_archive.catalog_entry(directory, receipt, digest, lambda: self._check(deadline),
                                                            summaries=summaries))
                    continue
                if not re.fullmatch(r'[a-f0-9]{32}', path.name) and not (path/'completed-archive.json').exists():
                    continue
                directory, receipt = self._receipt(path.name)
                fields = ('run_id', 'owner_id', 'request_id', 'record_count', 'report_sha256', 'configuration', 'scope')
                item = {key: receipt[key] for key in fields}
                # 旧客户端字段沿用发布方已有结果摘要，缺结果摘要的旧回执使用报告摘要。
                item['receipt_sha256'] = receipt.get('result_sha256') or receipt['report_sha256']
                if summaries:
                    try:
                        item['summary'] = self._summary(directory, receipt, deadline)
                    except (OSError, ValueError, KeyError, TypeError, IndexError):
                        item['summary'] = None
                runs.append(item)
            except ArchiveError as error:
                if error.code in (404, 422):
                    unarchived += 1
                elif error.code != 410:
                    invalid += 1
            except (OSError, ValueError, KeyError, TypeError):
                invalid += 1
        runs.sort(key=lambda item: item['run_id'])
        return dict(schema='nbw-archive-summary-index-v1' if summaries else 'nbw-archive-index-v1',
                    runs=runs, invalid_receipts=invalid, unarchived_runs=unarchived, scope=SCOPE)

    def _wtpy_receipt(self, run_id):
        """原生归档以运行目录、固定收据和原件摘要共同绑定身份。"""
        if not re.fullmatch(r'[a-f0-9]{32}', run_id):
            raise ArchiveError('回测运行编号无效', 422)
        root = self.root.resolve()
        directory = contained_path(root, root / run_id)
        if directory != root / run_id:
            raise ArchiveError('wtpy 运行目录身份冲突')
        if not (directory / wtpy_archive.MARKER).exists():
            raise ArchiveError('当前归档没有所选的 wtpy 完成报告', 404)
        if (directory / 'completed-archive.json').exists():
            raise ArchiveError('wtpy 完成收据与原报告收据冲突')
        receipt, digest = wtpy_archive.receipt_for(directory)
        return directory, receipt, digest

    def wtpy(self, run_id, receipt_sha, deadline, *, offset, limit, dataset=None):
        """主报告和所选原生明细页均绑定同一完成收据。"""
        self._check(deadline)
        if not re.fullmatch(r'[a-f0-9]{32}', run_id):
            raise ArchiveError('回测运行编号无效', 422)
        check = lambda: self._check(deadline)
        if not (self.root/run_id/wtpy_archive.MARKER).exists():
            for directory in native.locations(self.root, check):
                if native.identity(self.root, directory) != run_id:
                    continue
                try:
                    item, detail, page = native.read(self.root, directory, run_id, check, dataset=dataset, offset=offset, limit=limit)
                except (ValueError, KeyError, TypeError) as exc:
                    raise ArchiveError(str(exc) or '回测归档元数据无效', 422) from exc
                if item['receipt_sha256'] != receipt_sha:
                    raise ArchiveError('原生结果已变化，请重新选择回测', 409)
                if dataset is None:
                    return detail
                if page['total'] is None:
                    raise ArchiveError('本次回测未提供此明细', 404)
                return page
            raise ArchiveError('未找到本次回测', 404)
        directory, receipt, digest = self._wtpy_receipt(run_id)
        if digest != receipt_sha:
            raise ArchiveError('wtpy 完成收据已变化，请重新选择报告', 409)
        def check():
            self._check(deadline)
        if dataset is not None:
            schema = wtpy_archive.DATASETS.get(dataset)
            if schema is None or schema[0] not in receipt['files']:
                raise ArchiveError('本次归档未发布所选的 wtpy 明细', 404)
            return wtpy_archive.dataset_page(directory, receipt, digest, check, dataset, offset, limit)
        return wtpy_archive.detail(directory, receipt, digest, check, offset, limit)

    def _summary(self, directory, receipt, deadline):
        """列表摘要沿原档归属和本金，逐日值用于收益预览。"""
        result = _document(directory, 'result.json')
        if result.get('run_id') != receipt['run_id']:
            raise ArchiveError()
        report = result['report']
        packed = report['schema'] in PACKED_SCHEMAS
        if packed:
            request = _document(directory, 'request.json')
            session = request['session']
            strategy = session.get('strategy', session.get('config'))
            initial = _fraction(session['policy']['initial_capital_cny'])
        elif report['schema'] in (*RETAINED_REPORT_SCHEMAS, ORIGINAL_REPORT_SCHEMA):
            strategy = report
            initial = _fraction(report['policy']['initial_capital_cny'])
        else:
            raise ArchiveError('此回测报告格式当前不可用')
        if initial <= 0:
            raise ArchiveError('回测初始本金须为正')
        result = dict(strategy=dict(id=strategy['strategy_id'], version=strategy['strategy_version']),
                      initial_capital_cny=_money(initial))
        if report['schema'] == ORIGINAL_REPORT_SCHEMA and report['records']:
            result['evaluation_start'] = report['records'][0]['trading_date']
        try:
            result['performance'] = build_performance_preview(
                report, initial, check=lambda: self._check(deadline), packed=packed, unpack=_unpack)
        except (KeyError, ValueError, TypeError, ArithmeticError):
            result['performance'] = None
        return result

    def _performance(self, receipt, request, report, session, check, position_points=None):
        """复用原净值、回撤和费用公式，日值取报告正文。"""
        def daily_capture(_admitted, index, *, check):
            """绩效只消费当日资金和日期，详细信号由记录接口投影。"""
            row = report['records'][index]
            capture = _unpack(row, check=check)['capture'] if report['schema'] in PACKED_SCHEMAS else row['capture']
            return {'record': {'trading_date': row['trading_date'], 'capture': capture}}

        return build_performance(receipt=receipt, receipt_sha256=receipt.get('result_sha256') or receipt['report_sha256'],
            request=request, session=session, report=report, admitted=SimpleNamespace(record_count=len(report['records'])),
            check=check, position_points=position_points, project=daily_capture)

    def read(self, run_id, receipt_sha, deadline, *, offset=0, limit=50, index=None, configuration=False, performance=False):
        """查询原配置、绩效、记录索引或单个交易日。"""
        self._check(deadline)
        directory, receipt = self._receipt(run_id)
        request, _result, report, session = self._report(directory, receipt)
        if performance:
            return self._performance(receipt, request, report, session, lambda: self._check(deadline))
        if configuration:
            return self._configuration(receipt, report, session)
        response = dict(request_id=receipt['request_id'], report_sha256=receipt['report_sha256'], scope=SCOPE)
        records = report['records']
        if index is None:
            fields = ('trading_date', 'minute', 'status', 'reason')
            return dict(response, total=len(records), offset=offset,
                        records=[{key: row[key] for key in fields} for row in records[offset:offset + limit]])
        if not 0 <= index < len(records):
            raise ArchiveError('回测记录索引越界', 404)
        projected = _record(report, index, check=lambda: self._check(deadline))
        if projected['report_schema'] == 'nsb-report-v2':
            del projected['report_schema']
        return response | {'index': index} | projected

    def _configuration(self, receipt, report, session):
        """复用回执时间窗口和发布的模型，避免把历史输入正文放到接口。"""
        config = (session['request']['configuration'] if session.get('schema') == 'guanheng.retained-replay-input.v1'
                  else session.get('strategy', session.get('config')))
        response = {
            'schema': 'nbw-archive-configuration-v1', 'run_id': receipt['run_id'],
            'receipt_sha256': receipt.get('result_sha256') or receipt['report_sha256'],
            'request_id': receipt['request_id'], 'report_sha256': receipt['report_sha256'],
            'installation_sha256': receipt['installation_sha256'], 'configuration': receipt['configuration'],
            'session_configuration': config, 'policy': session['policy'], 'fee_reserve_cny': session['fee_reserve_cny'],
            'fee_source': session['fee_source'], 'scope': SCOPE, 'business_diagnostics': report.get('diagnostics'),
        }
        if report['schema'] == ORIGINAL_REPORT_SCHEMA:
            dates = [row['trading_date'] for row in report['records'] if row['cash_deficit']]
            keys = ('signal_algorithm_id', 'reference_report_sha256', 'source_snapshot_sha256', 'historical_model',
                    'evaluation_window', 'source_qualified', 'execution_qualified', 'point_in_time_qualified')
            response['original_native'] = {key: report[key] for key in keys} | dict(
                execution_model=report['historical_model']['execution'], cash_deficit_count=len(dates), cash_deficit_dates=dates)
        return response

    def visual(self, run_id, receipt_sha, deadline, *, ledger=False, summaries=False, day=None, offset=0, limit=50):
        """读取行情报告、原生成交与日末持仓，沿原有按日投影展示。"""
        directory, receipt = self._receipt(run_id)
        request, result, report, session = self._report(directory, receipt)

        def check():
            """图表与明细共用一次读取期限。"""
            self._check(deadline)

        def native(name):
            """只读取完成报告声明的原生 CSV 路径。"""
            relative = f"outputs/{receipt['configuration']['name']}/{name}.csv"
            if relative in result.get('native_outputs', {}):
                return contained_path(directory, directory / relative).read_bytes()
            return None

        trades, positions = project_native_tables(native, check)
        points = []
        performance = self._performance(receipt, request, report, session, check, position_points=points)
        visuals = build_visuals(performance, trades, check=check) | {'position_points': points}
        day_report = report
        if report['schema'] in PACKED_SCHEMAS:
            day_report = dict(report, records=[
                {'trading_date': row['trading_date'], 'capture': _unpack(row, check=check)['capture']}
                for row in report['records']])
        view = build_day_view(receipt=receipt, receipt_sha=performance['receipt_sha256'], report=day_report,
                              trades=trades, positions=positions, proof=(), visuals=visuals, check=check)
        if ledger:
            if day is not None and day not in view.dates:
                raise ArchiveError('该报告没有所选日期', 404)
            return view.ledger(day, offset, limit)
        return json.loads(view.summary_json if summaries else view.visuals_json)

    def compare(self, left_run_id, left_receipt_sha, right_run_id, right_receipt_sha, deadline):
        """对照两个归档的实际输入值和原绩效，不公开完整历史输入。"""
        views, inputs = [], []
        for run_id in (left_run_id, right_run_id):
            self._check(deadline)
            directory, receipt = self._receipt(run_id)
            request, _result, report, session = self._report(directory, receipt)
            views.append(self._performance(receipt, request, report, session, lambda: self._check(deadline)))
            inputs.append(comparison_inputs(session, report))
        return build_comparison(*views, SCOPE, *inputs)
