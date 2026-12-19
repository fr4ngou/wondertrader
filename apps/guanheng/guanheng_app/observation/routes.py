"""以简化观察读侧提供目录、图表、导出及本地补齐。"""

import asyncio
import csv
import io
import json
import re
import sqlite3
from ipaddress import ip_address
from time import monotonic

from fastapi import APIRouter, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError

from ..reading import ReadCapacityError
from ..ui_origin import require_ui_origin, ui_control_allowed
from .contracts import API_PREFIX, UI_PREFIX, ExportQuery, ObservationError, SeriesQuery, USAGE
from .simple_store import SimpleObservationReader

REQUEST_SECONDS = 15.0


def _local_repair_request(request):
    """无观衡会话中间件时，仅允许本机直连触发补齐。"""
    try:
        loopback = request.client is not None and ip_address(request.client.host).is_loopback
    except ValueError:
        loopback = False
    return (loopback and request.url.hostname in ('127.0.0.1', '::1', 'localhost')
            and not any(key in request.headers for key in ('forwarded', 'x-forwarded-for', 'x-forwarded-host'))
            and request.headers.get('sec-fetch-site') == 'same-origin'
            and request.headers.get('origin') is not None)


def observation_error(_request, exc):
    """将观察异常映射到统一的 HTTP 错误。"""
    return JSONResponse(dict(code=exc.code, detail=exc.detail), status_code=exc.status,
                        headers={'Cache-Control': 'no-store'})


def _query(path, query):
    """按资源类型解析客户端查询参数。"""
    if path in ('series', 'exports'):
        return (ExportQuery if path == 'exports' else SeriesQuery).model_validate(query)
    allowed = set() if path == 'updates' or path.startswith('snapshots/') else {'snapshot_id'}
    if path == 'assets':
        allowed |= {'cursor', 'limit', 'q', 'group'}
    if path.startswith('assets/'):
        allowed.add('download')
    if set(query) - allowed:
        raise ObservationError('invalid_query', '观察查询参数未登记', 422)
    if path == 'assets':
        cursor, limit = int(query.get('cursor', '0')), int(query.get('limit', '100'))
        if cursor < 0 or limit < 1:
            raise ObservationError('invalid_query', '观察资产分页参数无效', 422)
    return query


def check_deadline(deadline):
    """让读取和导出共享原有的请求截止时间。"""
    if monotonic() >= deadline:
        raise ObservationError('observation_timeout', '观察读取超时，请重新读取', 503)


def _export(owner, query, deadline):
    """一次计算完整筛选结果，按客户端请求导出原值。"""
    version, definition, _ = owner.definition(query.metric_id, query.snapshot_id)
    pinned = SeriesQuery.model_validate(query.model_dump(exclude={'format', 'cursor'})).model_copy(
        update={'snapshot_id': version})
    columns = list(dict.fromkeys(['date', *(pinned.fields.split(',') if pinned.fields else definition['field_schema'])]))
    rows = owner.all_rows(pinned, deadline)
    if query.format == 'csv':
        with io.StringIO() as buffer:
            writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction='ignore')
            writer.writeheader()
            for row in rows:
                check_deadline(deadline)
                writer.writerow(row)
            body = buffer.getvalue().encode('utf-8-sig')
    elif query.format == 'json':
        body = json.dumps(jsonable_encoder(list(rows)), ensure_ascii=False, allow_nan=False)
    else:
        with io.StringIO() as buffer:
            for row in rows:
                check_deadline(deadline)
                buffer.write(json.dumps(jsonable_encoder(row), ensure_ascii=False, allow_nan=False) + '\n')
            body = buffer.getvalue()
    return Response(body, media_type={'csv': 'text/csv', 'json': 'application/json', 'jsonl': 'application/x-ndjson'}[query.format],
                    headers={'X-Observation-Snapshot': version, 'Cache-Control': 'no-store'})


def _dispatch(owner: SimpleObservationReader, path, query, deadline, *, ui):
    """保持前端请求路径与返回结构，读取当前数据修订。"""
    check_deadline(deadline)
    fixed = query.get('snapshot_id') if isinstance(query, dict) else query.snapshot_id
    if path == 'catalog':
        return owner.catalog(fixed)
    if path == 'updates':
        return owner.updates()
    if path == 'series':
        return owner.series(query, deadline)
    if path == 'exports':
        return _export(owner, query, deadline)
    action, _, identity = path.partition('/')
    if path != 'assets' and not re.fullmatch('[a-zA-Z0-9_.-]+', identity):
        raise ObservationError('unknown_route', '观察接口或指标身份无效', 404)
    if action == 'reference':
        return owner.reference(identity, fixed)
    if action in ('definitions', 'history', 'quality'):
        version, definition, item = owner.definition(identity, fixed)
        if action == 'definitions':
            return dict(snapshot_id=version, definition=definition)
        if action == 'history':
            rows = owner.derived(item, definition, SeriesQuery(metric_id=identity), deadline)
            key = definition.get('primary_field') or definition['lines'][0]['key']
            stride = max(1, (len(rows) + 1999) // 2000)
            points = [dict(date=row['date'], value=row.get(key)) for row in rows[::stride]]
            if rows and points[-1]['date'] != rows[-1]['date']:
                points.append(dict(date=rows[-1]['date'], value=rows[-1].get(key)))
            return dict(snapshot_id=version, coverage=definition['coverage'], points=points,
                        aggregation=f'stride:{stride}' if stride > 1 else 'none', raw_count=len(rows))
        return dict(snapshot_id=version, metric_id=identity, coverage=definition['coverage'],
                    frequency=definition['frequency'], quality=definition.get('quality'),
                    limitations=definition.get('limitations'), freshness=definition.get('freshness'),
                    runs=owner.updates()['runs'], usage=USAGE)
    if action == 'snapshots':
        catalog = owner.catalog(identity)
        return dict(snapshot_id=identity, published_at=catalog['published_at'],
                    datasets={item['id']: dict(dataset_version=item['dataset_version'], parents=[])
                              for item in catalog['datasets']}, usage=USAGE)
    if action == 'lineage':
        version, definition, item = owner.definition(identity, fixed)
        return dict(snapshot_id=version, asset_id=identity, partition=item['dataset_version'],
                    parent_assets=[], parent_objects=[], source_ref=definition.get('source_url'), usage=USAGE)
    if path == 'assets' or (action == 'assets' and not ui):
        catalog = owner.catalog(fixed)
        assets = [dict(asset_id=item['id'], group=item['board'], source_ref=item['source'],
                       dataset_version=item['dataset_version']) for item in catalog['datasets']]
        version = catalog['snapshot_id']
        if identity:
            for asset in assets:
                if asset['asset_id'] == identity and query.get('download', 'false') == 'false':
                    return dict(snapshot_id=version, **asset)
            raise ObservationError('asset_not_found', '观察原始资产不可用', 404)
        cursor, limit = int(query.get('cursor', '0')), int(query.get('limit', '100'))
        term, group = query.get('q', '').strip().casefold(), query.get('group')
        items = [item for item in assets if (not group or group == item['group'])
                 and (not term or term in ' '.join(item.values()).casefold())]
        return dict(snapshot_id=version, total=len(items), all_total=len(assets),
                    groups=sorted({item['group'] for item in assets}), items=items[cursor:cursor + limit],
                    next_cursor=cursor + limit if cursor + limit < len(items) else None)
    raise ObservationError('unknown_route', '观察接口未登记', 404)


def make_router():
    """把同一个观察处理器安装在 UI 和公开读前缀。"""
    router = APIRouter()

    @router.post(API_PREFIX + '/data-repair', status_code=202)
    @router.post(UI_PREFIX + '/data-repair', status_code=202)
    def request_repair(request: Request):
        """受理同源补齐，任务在后台独立运行。"""
        require_ui_origin(request, '补齐命令只接收观衡同源请求')
        if not ui_control_allowed(request, local_check=_local_repair_request):
            raise ObservationError('data_repair_local_only', '请登录观衡或使用本机页面触发补齐', 403)
        if request.url.query or request.headers.get('content-length', '0') != '0' or request.headers.get('transfer-encoding'):
            raise ObservationError('invalid_data_repair_request', '补齐命令无需提供参数或正文', 422)
        owner = getattr(request.app.state, 'observation_owner', None)
        if owner is None:
            raise ObservationError('data_repair_unavailable', '观察补齐任务尚未配置', 503)
        return JSONResponse(owner.trigger_repair(), status_code=202, headers={'Cache-Control': 'no-store'})

    async def read_only():
        """其余观察接口仅接受读取请求。"""
        return JSONResponse(dict(code='read_only', detail='市场观察仅提供只读查询'), status_code=405,
                            headers={'Allow': 'GET', 'Cache-Control': 'no-store'})

    async def read(request: Request, path: str):
        """校验查询，再由应用读线程持有完整查询生命周期。"""
        deadline = monotonic() + REQUEST_SECONDS
        if request.headers.get('content-length', '0') != '0' or request.headers.get('transfer-encoding'):
            raise ObservationError('invalid_query', '观察读取请求不能包含正文', 422)
        pairs = list(request.query_params.multi_items())
        if len(pairs) != len({key for key, _ in pairs}):
            raise ObservationError('invalid_query', '观察查询参数重复', 422)
        try:
            query = _query(path, dict(pairs))
        except (ValidationError, ValueError, TypeError):
            raise ObservationError('invalid_query', '观察查询条件无效，请核对日期和参数范围', 422) from None
        owner = getattr(request.app.state, 'observation_owner', None)
        if owner is None:
            error = getattr(request.app.state, 'observation_error', None)
            if error is not None:
                raise ObservationError(error['code'], error['detail'], error['status'])
            raise ObservationError('not_configured', '尚未配置独立市场观察数据', 503)

        def operation(_remaining):
            try:
                result = _dispatch(owner, path, query, deadline, ui=request.url.path.startswith(UI_PREFIX))
                check_deadline(deadline)
                if isinstance(result, Response):
                    return result
                return JSONResponse(jsonable_encoder(result), headers={'Cache-Control': 'no-store'})
            except ObservationError:
                raise
            except (ValueError, TypeError, KeyError, OSError, sqlite3.Error):
                raise ObservationError('observation_unavailable', '观察数据暂不可用，请重新读取', 503) from None

        future = None
        try:
            future = request.app.state.reader.submit(operation, deadline)
            wrapped = asyncio.wrap_future(future)
            wrapped.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            return await asyncio.wait_for(asyncio.shield(wrapped), max(0, deadline - monotonic()))
        except (ReadCapacityError, TimeoutError):
            raise ObservationError('observation_timeout', '观察读取繁忙或超时，请重新读取', 503) from None
        finally:
            if future is not None:
                future.cancel()

    for prefix in (UI_PREFIX, API_PREFIX):
        router.add_api_route(prefix + '/{path:path}', read, methods=['GET'])
        router.add_api_route(prefix + '/{path:path}', read_only,
                             methods=['POST', 'PUT', 'PATCH', 'DELETE', 'HEAD', 'OPTIONS', 'TRACE', 'CONNECT'])
    return router
