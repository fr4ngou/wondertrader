"""WT 原生 CTA 过滤器。仅对已核实停机的受管恢复目录做条件更新。"""
from hashlib import sha256
import json
from pathlib import Path
import re
from time import monotonic

from fastapi import HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .job_publication import atomic, digest, read
from .native_wt_monitor import OWNER
from .run_admission import problem
from .ui_origin import require_ui_origin, ui_control_allowed
from .wt_monitor_panels import _name
from .wt_run_control import require_control_write

TYPES = ('strategy_filters', 'code_filters', 'executer_filters')


class FilterChange(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    revision: str = Field(pattern=r'^[a-f0-9]{64}$')
    strategy_filters: list[str] = Field(max_length=128)
    code_filters: list[str] = Field(max_length=512)
    executer_filters: list[str] = Field(max_length=128)


def _read_native(path, published, instruments):
    # DataMgr 把所有非布尔值都投影成 True。拒绝覆盖自定义 ignore、非零目标等。
    if path.resolve() != path or path.with_suffix('.yaml').exists():
        raise ValueError()
    if path.exists() and path.stat().st_size > 131072:
        raise ValueError()
    actual = read(path)
    if actual is None:
        actual = {}
    if actual.keys() - set(TYPES):
        raise ValueError()
    current, choices = {}, {}
    for kind in TYPES:
        native = published[kind]
        local = actual.get(kind, {})
        if not all(_name(k) and type(v) is bool for k, v in native.items()):
            raise ValueError()
        for key, value in local.items():
            if kind == 'executer_filters':
                if type(value) is not bool:
                    raise ValueError()
            elif value != {'action': 'redirect', 'target': 0}:
                raise ValueError()
        current[kind] = sorted(k for k, v in native.items() if v)
        if current[kind] != sorted(k for k, v in local.items() if v):
            raise ValueError()
        options = set(native)
        if kind == 'code_filters':
            options.update(symbol for symbol in instruments if _name(symbol))
        choices[kind] = sorted(options)
    return actual, current, choices


def _replacement(body, options):
    result = {}
    for kind in TYPES:
        chosen = getattr(body, kind)
        if len(set(chosen)) != len(chosen) or not set(chosen) <= set(options[kind]):
            raise problem(422, 'invalid_filter', '过滤项不属于该组合')
        # 与 wtpy DataMgr.set_group_filters 完全相同的目标语义。
        result[kind] = ({key: key in chosen for key in options[kind]} if kind == 'executer_filters'
                        else {key: {'action': 'redirect', 'target': 0} for key in chosen})
    return result


def _inspect(control, group_id, deadline):
    if not control.runs_root:
        raise ValueError()
    current = control.current_run(deadline)
    run = current['run_id']
    if (current['group_id'] != group_id or not run or not re.fullmatch('[a-f0-9]{32}', run)
            or current['state'] not in ('running', 'stopped')):
        raise problem(409, 'filter_unknown', '须先核实受管组合的运行身份')
    run_doc = control.runs_root/run/'run.json'
    legacy_doc = control.runs_root/run/'expected.json'
    descriptor_path = run_doc if run_doc.is_file() else legacy_doc
    if descriptor_path.resolve() != descriptor_path:
        raise ValueError()
    payload = descriptor_path.read_bytes()
    doc = json.loads(payload)
    record = next((r for r in control.records() if r and r['action'] == 'start' and
                   r['group_id'] == group_id and r['run_id'] == run), None)
    if doc.get('run_id') != run:
        raise ValueError()
    if record is not None and record.get('descriptor_digest'):
        if descriptor_path == legacy_doc and record['descriptor_digest'] != sha256(payload).hexdigest():
            raise ValueError()
    folder = Path(doc['runtime_dir'])
    if (not folder.is_relative_to(control.runs_root.parent/'strategy-runtime') or folder.resolve() != folder
            or (folder/'wt.json').resolve() != folder/'wt.json'):
        raise ValueError()
    env = read(folder/'wt.json')['env']
    if env.get('name') != 'cta' or env.get('filters') != 'filters.json':
        raise problem(409, 'filter_unsupported', '该次运行未接入 CTA 过滤器。HFT 逐笔下单不受此设置控制。')
    monitor = control.monitor
    if not monitor.lock.acquire(timeout=max(0, deadline - monotonic())):
        raise TimeoutError()
    try:
        monitor._connect(deadline)
        if monitor.config['group_id'] != group_id or (monitor.products and group_id not in monitor.products):
            raise ValueError()
        group = monitor._group(deadline)
        attrs = dict(monitor.auth, groupid=group_id)
        watch = monitor._post('qrymon', attrs, deadline)['config'] or {}
        snapshot = monitor._registered_snapshot(group, watch) if group else None
        if (not group or group.get('info') != OWNER or group['path'] != str(folder)
                or (record is not None and record.get('registration_digest') and (not snapshot or snapshot['digest'] != record['registration_digest']))):
            raise ValueError()
        stopped = (current['state'] == 'stopped' and group.get('running') is False and not group.get('pid')
                   and not watch.get('running') and not watch.get('pid') and not watch.get('guard')
                   and not any(t.get('active') for t in (watch.get('schedule') or {}).get('tasks', []))
                   and not (control.groups and control.groups.rows().get(group_id, {}).get('arm')))
        published = monitor._post('qryportfilters', attrs, deadline)['filters']
    finally:
        monitor.lock.release()
    path = folder/'filters.json'
    marker = folder/'generated'/'marker.json'
    if marker.resolve() != marker:
        raise ValueError()
    active = read(marker) or {}
    member_codes = (
        snapshot.get('member_codes', [])
        if snapshot
        else [code for member in (current.get('settings') or {}).get('members', []) for code in member.get('instruments', [])]
    )
    instruments = [*current['settings']['instruments'], *member_codes]
    actual, selected, options = _read_native(path, published, instruments)
    # DataMgr 可能仍保留上次登记的策略、执行器名单，禁止按旧名单改组。
    for kind, field in [('strategy_filters', 'marks'), ('executer_filters', 'executers')]:
        if set(options[kind]) != set(active.get(field, [])) | set(actual.get(kind, {})):
            raise ValueError()
    revision = digest([group_id, run, actual, options])
    return path, dict(revision=revision, editable=stopped and control.authorized(group_id),
                      selected=selected, options=options)


def _filters(control, group, change=None):
    deadline = monotonic() + 3
    if not control.group_lock.acquire(timeout=.5):
        raise problem(409, 'group_busy', '组合正在执行操作')
    try:
        path, state = _inspect(control, group, deadline)
        if change is None:
            return state
        with control.admission.lock:
            control.admission.require_open()
            if not control.authorized(group) or not state['editable']:
                raise problem(403, 'filter_denied', '请先停组、关闭自动调度并核实控制权限')
            original = read(path) or {}
            if (change.revision != state['revision'] or any(r['group_id'] == group for r in control.pending())
                    or digest([group, control.last_current['run_id'], original, state['options']]) != state['revision']
                    or path.resolve() != path):
                raise problem(409, 'filter_changed', '组合或原生过滤器已更改，请重新读取')
            # 原生 cmtgrpfilters 直接截断文件。沿用它的格式，原子替换防止写入中断。
            atomic(path, _replacement(change, state['options']))
        return {'saved': True}
    except (OSError, StopIteration, KeyError, TypeError, AttributeError, RuntimeError, ValueError):
        raise problem(409, 'filter_unverified', '原生配置、运行身份或自定义过滤规则无法安全核实') from None
    finally:
        control.group_lock.release()


def install_filters(app):
    route = '/v1/ui/strategy-control/filters'

    @app.get(route)
    def read_filters(request: Request, response: Response, group_id: str = Query(min_length=1, max_length=128)):
        require_ui_origin(request, '过滤器仅接受观衡同源请求')
        if not ui_control_allowed(request):
            raise HTTPException(403, '请登录观衡或使用本机页面查看过滤器')
        parent = request.app.state.strategy_control
        parent.session(request, response)
        response.headers['Cache-Control'] = 'no-store'
        return _filters(parent.for_group(group_id), group_id)

    @app.put(route)
    def write_filters(request: Request, body: FilterChange, group_id: str = Query(min_length=1, max_length=128)):
        require_control_write(request)
        parent = request.app.state.strategy_control
        parent.session(request)
        return _filters(parent.for_group(group_id), group_id, body)
