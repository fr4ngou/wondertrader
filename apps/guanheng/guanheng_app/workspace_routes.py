"""轻量来源探测及归档摘要。归档回执不能证明某个策略缺数。"""
from datetime import datetime, timezone
import json
from pathlib import Path
from fastapi import APIRouter, Request, Response


def router(settings):
    routes = APIRouter(prefix='/v1/ui')

    @routes.get('/account/context')
    def account_context(request: Request, response: Response):
        response.headers['Cache-Control'] = 'no-store'
        account = request.app.state.qmt_account
        if account is not None:
            return account.context()
        return dict(status='unavailable', scope_id=None, trading_day=None, environment=None,
                    label='未接入账户直查', observed_at=datetime.now(timezone.utc).isoformat())

    @routes.get('/archive/status')
    def archive_status():
        folder = settings.archive_receipts_dir if settings.collection_enabled else None
        summary = dict(enabled=bool(folder), status='unknown' if folder else 'disabled',
                       trading_day=None, missing_count=None)
        if not folder:
            return summary
        try:
            path = max(Path(folder).glob('qmt-archive-????????.json'), default=None)
            if not path or path.stat().st_size > 32 << 20:
                return summary
            data = json.loads(path.read_bytes())
            if (data.get('schema') != 'qmt.collection-publication.v1'
                    or path.stem != 'qmt-archive-' + str(data['day'])):
                return summary
            summary['trading_day'] = datetime.strptime(str(data['day']), '%Y%m%d').date().isoformat()
            if data['failures']:
                summary.update(status='partial', missing_count=len(data['failures']))
            elif data['state'] == 'published':
                summary.update(status='complete', missing_count=0)
        except (OSError, TypeError, ValueError, KeyError, AttributeError):
            pass
        return summary

    @routes.get('/account/attribution')
    def account_attribution(request: Request, response: Response, run_id: str | None = None):
        response.headers['Cache-Control'] = 'no-store'
        account = request.app.state.qmt_account
        empty = dict(scope_id=None, trading_day=None, status='unavailable', records=[], reason='无法确认当前账户来源')
        if account is None:
            return empty
        try:
            from time import monotonic
            deadline = monotonic() + 3
            scope, route, day = account._route(deadline)
            if not day:
                return empty
            rows = attribution_files(settings.runs_root, day, route[0], run_id)
            if account._route(deadline) != (scope, route, day):
                return empty
            return dict(scope_id=scope, trading_day=day, records=rows, status='partial' if rows else 'unavailable',
                        reason='仅列出已核实的委托关联' if rows else '尚无可核实的运行归属')
        except (OSError, TypeError, ValueError, KeyError):
            return empty

    return routes


def attribution_files(root, day, digest, selected):
    import re
    matches = {}
    if not root:
        return []
    folder = Path(root).resolve()
    for path in folder.glob('*/attribution/' + day.replace('-', '') + '.json'):
        run = path.parent.parent.name
        if (not re.fullmatch('[a-f0-9]{32}', run) or path.resolve() != path
                or path.stat().st_size > 16 << 20):
            continue
        data = json.loads(path.read_bytes())
        if (data['version'] != 1 or data['identity_digest'] != digest or data['run_id'] != run
                or data['trading_day'] != day.replace('-', '') or data['sequence'] != len(data['records'])):
            continue
        for record in data['records']:
            key = (record['symbol'], record['broker_order_id'], record['execution_id'])
            if not re.fullmatch(r'[0-9]{6}\.(SH|SZ)', key[0]) or not re.fullmatch(r'[!-~]{1,128}', key[1]):
                raise ValueError('委托关联字段无效')
            matches.setdefault(key, set()).add((run, record['command_digest']))
    result = []
    for (symbol, broker, execution), owners in matches.items():
        if len(owners) == 1:
            run, _ = next(iter(owners))
            if selected is None or run == selected:
                result.append(dict(run_id=run, symbol=symbol, broker_order_id=broker, execution_id=execution))
    return result
