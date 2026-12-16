"""以 WT 原生回报为准，SSE 只推有变化的快照。"""
import asyncio
import json
from collections import OrderedDict
from pathlib import Path
import re
from time import monotonic

from fastapi import HTTPException, Request, Query
from fastapi.responses import StreamingResponse

from .ui_origin import require_ui_origin


HEADERS = {
    'orders': 'localid,date,inserttime,code,action,volume,traded,price,orderid,canceled,remark',
    'trades': 'localid,date,time,code,action,volume,price,tradeid,orderid',
}


def channel_tail(directory, member, panel):
    # wtpy 0.9.9.3 DataMgr 没有递增通道 CSV 的 lastrow。频繁调用会重复
    # 追加全部历史。对已核实的本机运行，直接读取 TraderAdapter 同一份 CSV。
    folder = Path(directory)
    path = folder/'generated'/'traders'/member/(panel + '.csv')
    if not folder.is_absolute() or path.resolve() != path:
        raise ValueError('invalid channel directory')
    try:
        stream = path.open('rb')
    except FileNotFoundError:
        return []
    with stream:
        header = HEADERS[panel]
        if stream.readline(256).strip() != header.encode():
            raise ValueError('unexpected WT channel columns')
        start = stream.tell()
        offset = max(start, stream.seek(0, 2) - 256 * 1024)
        stream.seek(offset)
        raw = stream.read(256 * 1024)
    lines = raw.split(b'\n')[int(offset > start):-1]
    if offset > start and len(lines) < 200:
        raise ValueError('channel rows too large')
    result = []
    for line in lines[-200:]:
        values = line.rstrip(b'\r').decode('gb18030', 'replace').split(',', header.count(','))
        row = dict(zip(header.split(','), values, strict=True))
        if panel == 'orders':
            row.update(total=row.pop('volume'), time=row.pop('inserttime'))
            del row['remark']
        if not re.fullmatch(r'\d{8}', row['date']) or not re.fullmatch(r'\d{1,9}', row['time']):
            raise ValueError('invalid channel timestamps')
        row['time'] = row.pop('date') + row['time'].zfill(9)
        result.append(row)
    return result


def runner_lines(content):
    if not isinstance(content, str):
        raise ValueError('invalid log')
    lines = []
    for line in content[-32768:].splitlines()[-100:]:
        if re.search(r'(?i)passw(?:or)?d|token|password|secret|private key|authorization|client.key|密码|密钥', line):
            line = '[已隐藏敏感日志]'
        lines.append({'message': re.sub(r'(?<!\d)\d{8,18}(?!\d)', '***', line[:1024])})
    return lines


async def events(request, query, group, channel, revision, *, session_valid=None):
    last = None
    while not await request.is_disconnected():
        if session_valid is not None and not session_valid():
            return
        try:
            snapshot = await query()
            if session_valid is not None and not session_valid():
                return
            if (not snapshot or snapshot.get('revision') != revision or snapshot.get('group_id') != group
                    or snapshot.get('member') != channel or snapshot.get('state') != 'ready'
                    or not snapshot.get('local_channel')):
                break
            frame = json.dumps(snapshot, ensure_ascii=False, allow_nan=False)
        except Exception:
            break
        yield ('data: ' + frame + '\n\n') if frame != last else ': checked\n\n'
        last = frame
        await asyncio.sleep(1)
    yield 'event: reset\ndata: {}\n\n'


def install_feed(app, panels, read):
    # 重叠标签页在一个核对周期内共享同一通道的读取。
    reads = OrderedDict()

    @app.get('/v1/ui/native-wt/channel-stream')
    async def stream(request: Request, group_id: str = Query(min_length=1, max_length=128),
                     member: str = Query(min_length=1, max_length=128),
                     revision: str = Query(pattern='^[a-f0-9]{64}$'),
                     panel: str = Query(pattern='^(orders|trades)$')):
        require_ui_origin(request, '组合推送仅接受同源请求')
        if panels is None:
            raise HTTPException(404, '尚未配置 WT 监控')

        async def query():
            key = group_id, member, panel, revision
            stamp = monotonic()
            deadline = stamp + 2

            def checked(_):
                # 服务进入停机检查时关闭长连接，避免 uvicorn 等待活跃 SSE。
                app.state.strategy_control.admission.require_open()
                return panels.query(deadline, group_id, 'channel', panel, member)

            previous = reads.get(key)
            if previous is None or (previous[1].done() and stamp - previous[0] >= .9):
                task = asyncio.create_task(read(app.state.status_reader, checked, deadline))
                task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                reads[key] = stamp, task
                reads.move_to_end(key)
                if len(reads) > 32:
                    reads.popitem(last=False)
            return await asyncio.shield(reads[key][1])

        return StreamingResponse(events(request, query, group_id, member, revision,
                                        session_valid=getattr(request.state, 'user_session_valid', None)),
                                 media_type='text/event-stream',
                                 headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})
