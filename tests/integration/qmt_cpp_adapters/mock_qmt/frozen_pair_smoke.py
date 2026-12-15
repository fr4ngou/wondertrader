"""在配对清单指定的 Windows CPython 3.6.8 中运行真实冻结策略，使用模拟终端。"""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import uuid


SYMBOLS = ['510300.SH', '510500.SH', '159915.SZ', '159919.SZ']
QUOTE_START = 1704240000000
QUOTE_COUNT = 4


def child(work):
    """此函数及其顶层依赖必须兼容 3.6.8。仅外围模拟器访问临时文件。"""
    class Context:
        def __init__(self):
            self.symbols = []
            self.period = None
            self.active = False
            self.unsubscribed = 0

        def run_time(self, name, period, start):
            if name != 'agent_tick' or period != '20nMilliSecond':
                raise ValueError('unexpected timer')
            self.period = .020

        def get_instrument_detail(self, code):
            self.symbols.append(code)
            return dict(InstrumentID=code[:6], ExchangeID=code[-2:], InstrumentName='mock-' + code)

        def subscribe_whole_quote(self, codes, callback):
            if self.active or codes != [SYMBOLS[0]]:
                raise ValueError('unexpected mock subscription')
            self.active = True
            callback({codes[0]: [dict(time=QUOTE_START+i, lastPrice=10+i, open=10, low=9, high=15,
                                      lastClose=9, volume=i+1, amount=100+i) for i in range(QUOTE_COUNT)]})
            return 71

        def unsubscribe_quote(self, handle):
            if not self.active or handle != 71:
                raise ValueError('unexpected mock unsubscribe')
            self.active = False
            self.unsubscribed += 1

    try:
        script = work / 'pair' / 'strategy.py'
        ns = {'__name__': 'frozen_pair_smoke'}
        exec(compile(script.read_bytes(), '<generated-strategy>', 'exec'), ns)
        context = Context()
        ns['init'](context)
        try:
            if context.period is None:
                raise RuntimeError('missing timer')
            deadline = time.monotonic() + 60
            while not (work / 'stop').exists():
                if time.monotonic() >= deadline:
                    raise TimeoutError('smoke deadline')
                ns['agent_tick'](context)
                time.sleep(context.period)
            if context.active or context.unsubscribed != 1:
                raise ValueError('subscription was not explicitly released')
        finally:
            ns['stop'](context)
        if context.symbols != SYMBOLS or ns['_memory_forbidden_attempts'] != 0:
            raise ValueError('frozen Agent execution differs')
        details = {'ok': True, 'python': list(sys.version_info[:3]), 'source_calls': len(context.symbols)}
    except BaseException as exc:
        # pythonw 没有控制台。只回传异常类型、栈内函数和行号，配对及源码不出私有目录。
        details = {'ok': False, 'error': type(exc).__name__,
                   'stack': ['%s:%d' % (frame.name, frame.lineno) for frame in traceback.extract_tb(exc.__traceback__)]}
    (work / 'child.json').write_text(json.dumps(details), encoding='ascii')
    return 0 if details['ok'] else 1


def run(work, sdk, license_path, adapter, slots):
    from concurrent.futures import Future
    from shm.channel import Channel

    profile = dict(schema='qmt.proxy-agent.v1', operations=['GetInstrument', 'SetSymbols', 'PollQuotes'],
                   writes_enabled=False, agent_tick_ms=20, max_quote_events=QUOTE_COUNT, tick_volume_scale=100)
    if slots > 1:
        profile['agent_slots'] = slots
    profile_path = work / 'profile.json'
    profile_path.write_text(json.dumps(profile), encoding='ascii')
    pair = work / 'pair'
    # 通过实际部署入口生成配对，签名、证书、冻结模块及 SDK 源码核验均沿用生产路径。
    cmd = [sys.executable, '-B', str(adapter / 'qmt_proxy.py'), 'pair', '--sdk', str(sdk),
           '--license', str(license_path), '--profile', str(profile_path), '--out', str(pair)]
    paired = subprocess.run(cmd, cwd=str(work), stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=100)
    if paired.returncode:
        # 只暴露异常类，避免原始输出意外包含生成的文件内容。
        last = paired.stderr.decode('utf-8', errors='replace').splitlines()
        kind = last[-1].split(':')[0] if last else ''
        raise RuntimeError('pair failed (%s)' % (kind if kind.isidentifier() else paired.returncode))
    settings = json.loads((pair / 'proxy.json').read_bytes())['channel']
    if settings['transport'].get('agent_slots', 1) != slots or settings['profile'] != profile:
        raise ValueError('generated pair profile differs')
    target = Path(json.loads(sdk.read_text(encoding='utf-8-sig'))['python_executable'])
    channel = Channel(settings)
    # 在启动 owner 前一次性填入 FIFO，确保单槽与多槽面对完全相同的四笔积压。
    deadline = time.monotonic() + 45
    futures = []
    for symbol in SYMBOLS:
        future = Future()
        channel.pending.put_nowait(('GetInstrument', {'stock_code': symbol}, deadline, future))
        futures.append(future)
    # 记录生产端实际送出的包，区分窗口与四个单请求。
    from guanheng_qmt_shm_agent.protocol import Session
    from unittest.mock import patch
    original_send = Session.send
    original_receive = Session.receive
    request_sizes = []
    quote_frames = {}
    details = None

    def observed_send(session, value, until):
        original_send(session, value, until)
        if value.get('op') == 'ReadWindow':
            request_sizes.append(len(value['args']['requests']))
        elif value.get('op') == 'GetInstrument':
            request_sizes.append(1)
        elif value.get('op') == 'PollQuotes':
            quote_frames[value['id']] = []

    def observed_receive(session, until):
        reply = original_receive(session, until)
        if reply.get('id') in quote_frames:
            quote_frames[reply['id']].append((reply.get('quote_index'), reply.get('quote_more')))
        return reply

    with patch.object(Session, 'send', observed_send), patch.object(Session, 'receive', observed_receive):
        proc = subprocess.Popen([str(target), '-I', '-B', str(Path(__file__).resolve()), '--child', str(work)],
                                cwd=str(work), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        channel.start()
        try:
            while not channel.ready.wait(.05):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError('frozen Agent did not authenticate')
            for code, future in zip(SYMBOLS, futures):
                row = future.result(timeout=max(0, deadline - time.monotonic()))
                if row != {'instrument': {'stock_code': code}, 'name': 'mock-' + code}:
                    raise ValueError('instrument window differs')
            if channel.generation != 1 or request_sizes != [slots] * (len(SYMBOLS) // slots):
                raise ValueError('authenticated request grouping differs from selected layout')
            channel.call('SetSymbols', {'codes': [SYMBOLS[0]]}, deadline)
            ticks = []
            for _ in range(QUOTE_COUNT // slots):
                for batch in channel.quote_batches(1, deadline):
                    if len(batch) != 1:
                        raise ValueError('expected one native tick per reply')
                    ticks.extend(batch)
            expected = [dict(instrument={'stock_code': SYMBOLS[0]}, trading_day=20240103,
                             time_ms=QUOTE_START+i, last=10+i, open=10, low=9, high=15,
                             previous_close=9, volume=(i+1)*100, amount=100+i) for i in range(QUOTE_COUNT)]
            if ticks != expected:
                raise ValueError('authenticated tick content or ordering differs')
            one_poll = [(None, None)] if slots == 1 else [(i, i+1 < slots) for i in range(slots)]
            if list(quote_frames.values()) != [one_poll] * (QUOTE_COUNT // slots):
                raise ValueError('quote reply sequences differ from the negotiated layout')
            if channel.call('SetSymbols', {'codes': []}, deadline) != {} or channel.generation != 1:
                raise ValueError('unsubscribe did not complete in original generation')
        finally:
            (work / 'stop').touch()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            finally:
                channel.close()
            if (work / 'child.json').exists():
                details = json.loads((work / 'child.json').read_bytes())
                if not details['ok']:
                    raise RuntimeError('frozen child: ' + str(details))
    if proc.returncode != 0 or details != {'ok': True, 'python': [3, 6, 8], 'source_calls': len(SYMBOLS)}:
        raise RuntimeError('frozen child did not finish cleanly')
    print(json.dumps(dict(ok=True, interpreter='3.6.8', agent_slots=slots, authenticated_generations=1,
                          request_sizes=request_sizes, isolated_replies=len(SYMBOLS),
                          quote_frames_per_request=[len(frames) for frames in quote_frames.values()],
                          ticks=QUOTE_COUNT, unsubscribed=True)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sdk', required=True, type=Path)
    parser.add_argument('--license', required=True, type=Path)
    parser.add_argument('--agent-slots', type=int, choices=(1, 2, 4), default=4)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[4]
    adapter = root / 'src' / 'QmtAdapters'
    sys.path[:0] = [str(adapter), str(root/'connectors/qmt_shm/agent'), str(root/'connectors/qmt_shm/host')]
    from guanheng_qmt_shm.private_files import create_private_control_directory
    work = Path(tempfile.gettempdir()).resolve() / ('qmt-frozen-smoke-' + uuid.uuid4().hex)
    create_private_control_directory(work, inherit=True)
    try:
        run(work, args.sdk.resolve(), args.license.resolve(), adapter, args.agent_slots)
    finally:
        shutil.rmtree(work)


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--child':
        sys.exit(child(Path(sys.argv[2])))
    main()
