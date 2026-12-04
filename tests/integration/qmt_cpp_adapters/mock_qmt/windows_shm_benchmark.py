"""使用独立模拟终端进程和 Windows 正式命名共享内存测量 SDK 负载。"""
import argparse
import ctypes
import json
import multiprocessing as mp
import os
import platform
from pathlib import Path
import secrets
import re
from contextlib import nullcontext
import tempfile
import time
from queue import Empty

from benchmark import run_account_reads, run_quote_burst, run_stream, run_unary, latency_ms
from test_contract import accounts
from test_contract import ADAPTER, BINDING, CODE, Client, DEFAULTS, credentials, serve, uid
from mock_terminal import AgentChannel
from shm.channel import Channel
from guanheng_qmt_shm_agent.protocol import canonical
from guanheng_qmt_shm_agent.source_connection import SourceConnection


def terminal_process(settings, stop, updates, byte_count, work, trace, cpu_ns, large_history, cadence):
    fixture = AgentChannel(settings['profile'], ADAPTER)
    ns, terminal = fixture.namespace, fixture.terminal
    ns['_settings'] = settings
    if large_history:
        from history_workload import install_history
        install_history(terminal)
    if cadence:
        from cadence_workload import QUOTE, REPORT, EMPTY_STREAK, LAST_EMPTY_NS
        counts, acknowledgments, timed_operation = cadence
        rows_key = 'items' if timed_operation == 'PollTradeReports' else 'ticks'

    class MeasuredConnection(SourceConnection):
        def receive(self, credit):
            req = super().receive(credit)
            if cadence:
                self.measured_op = req['op']
                if self.measured_op in ('PollQuotes','PollTradeReports'):
                    counts[QUOTE if self.measured_op == 'PollQuotes' else REPORT] += 1
            else:
                byte_count.value += len(canonical(req))
            return req

        def send(self, reply, credit):
            super().send(reply, credit)
            if cadence:
                if self.measured_op == timed_operation:
                    with counts.get_lock():
                        if reply.get('result', {}).get(rows_key) == []:
                            counts[EMPTY_STREAK] += 1
                            counts[LAST_EMPTY_NS] = time.perf_counter_ns()
                        else:
                            counts[EMPTY_STREAK] = 0
            else:
                byte_count.value += len(canonical(reply))

    ns['SourceConnection'] = MeasuredConnection
    interval = []
    def register_timer(name, period, start):
        if name != 'agent_tick':
            raise ValueError('unexpected mock timer')
        interval.append(int(re.fullmatch(r'(\d+)nMilliSecond', period).group(1)))
    terminal.run_time = register_timer
    if trace:
        from latency_probe import attach_agent
        flush = attach_agent(ns, terminal, work)
    ns['init'](terminal)
    if interval != [settings['profile'].get('agent_tick_ms', 100)]:
        raise ValueError('Agent registration differs from requested cadence')
    try:
        while not stop.is_set():
            start = time.monotonic()
            while True:
                try:
                    update = updates.get_nowait()
                except Empty:
                    break
                if isinstance(update, dict) and update.get('kind') == 'cadence_tick':
                    last_empty = counts[LAST_EMPTY_NS]
                    injected = time.perf_counter_ns()
                    terminal.push_tick()
                    acknowledgments.put((update['seq'], injected, last_empty))
                elif isinstance(update, dict) and update.get('kind') == 'cadence_report':
                    from report_workload import inject_cadence_report
                    last_empty = counts[LAST_EMPTY_NS]
                    injected = inject_cadence_report(update['run'], update['seq'], ns, terminal)
                    acknowledgments.put((update['seq'], injected, last_empty))
                elif isinstance(update, dict) and update.get('kind') == 'quote_burst':
                    for _ in range(update['cycles']):
                        terminal.push_tick()
                elif isinstance(update, dict):
                    from report_workload import inject_report_burst
                    if not inject_report_burst(update, ns, terminal):
                        raise ValueError('unrecognized mock instruction')
                else:
                    terminal.push_tick()
            ns['agent_tick'](terminal)
            cpu_ns.value = time.process_time_ns()
            stop.wait(max(0, interval[0]/1000 - (time.monotonic()-start)))
    finally:
        ns['stop'](terminal)
        fixture.worker.shutdown()
        if trace:
            flush()


def profile():
    market = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    trade = json.loads((ADAPTER/'proxy/account-reports.readonly.example.json').read_bytes())
    trade['trade_binding'].update(schema_version='qmt.trade-binding.v1', binding_id=BINDING, strategy_name=BINDING,
        account_id='simulated', symbol_rules={CODE:dict(price_tick='0.001',buy_min=100,buy_step=100,sell_min=100,sell_step=100)})
    trade['account_binding']['account_id'] = 'simulated'
    return dict(dict(market, **trade), writes_enabled=False, operations=market['operations']+trade['operations'])



def serial_account(sdk, samples):
    request = accounts.AccountRequest(binding_id=BINDING)

    def query():
        start = time.perf_counter_ns()
        reply = sdk.accounts.GetAccount(request, timeout=sdk.timeout)
        duration = time.perf_counter_ns() - start
        if reply.observation.binding_id != BINDING:
            raise RuntimeError('unexpected account binding')
        return duration

    query()
    start = time.perf_counter()
    elapsed = [query() for _ in range(samples)]
    seconds = time.perf_counter() - start
    return dict(workload='account', status='OK', requests=samples, concurrency=1,
                seconds=round(seconds, 3), qps=round(samples/seconds, 2), **latency_ms(elapsed))


def run(work, opt):
    session = ctypes.c_ulong()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session)):
        raise ctypes.WinError()
    ident, route = uid(), uid()
    settings = dict(route=dict(route_id=route,executor_id='qmt-proxy',route_epoch=1),secret_hex=secrets.token_hex(32),
        profile=profile(), max_frame=2097152,
        connect_seconds=30,io_seconds=30,reconnect_seconds=1,max_pending=32)
    if opt.market_only:
        settings['profile'] = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
    if opt.agent_ms != 100:
        settings['profile']['agent_tick_ms'] = opt.agent_ms
    if opt.agent_slots != 1:
        settings['profile']['agent_slots'] = opt.agent_slots
    if opt.shm_poll_ms != 5:
        settings['profile']['shm_poll_ms'] = opt.shm_poll_ms
    from proxy.pair import shm_transport
    settings['transport'] = shm_transport(settings['profile'], route, session.value, settings['max_frame'])
    if settings['transport']['poll_seconds'] != opt.shm_poll_ms / 1000:
        raise RuntimeError('paired SHM poll interval differs from benchmark configuration')
    fp = credentials(lambda name,data:(work/name).write_bytes(data), ident)
    (work/'client.id').write_text(ident)
    cfg = dict(DEFAULTS, channel=settings,clients={fp:dict(client_id=ident,bindings=[BINDING],writes_enabled=False,download=False)},
        endpoint='127.0.0.1:0',source_id=route,workers=8,heartbeat_seconds=.5,quote_poll_seconds=.15,trade_report_poll_seconds=.15,
        max_page_tokens=128,page_ttl_seconds=60,page_size=128,rpc_timeout_seconds=10)
    ctx = mp.get_context('spawn')
    stop, updates, total = ctx.Event(), ctx.Queue(), ctx.Value('Q',0)
    cpu_ns = ctx.Value('Q',0)
    cadence = None
    if {'cadence', 'report_cadence'}.intersection(opt.workloads):
        timed_operation = 'PollTradeReports' if 'report_cadence' in opt.workloads else 'PollQuotes'
        cadence = (ctx.Array('q',4), ctx.Queue(), timed_operation)
    proc = ctx.Process(target=terminal_process,args=(settings,stop,updates,total,work,opt.trace,cpu_ns,
                                                     'history' in opt.workloads,cadence))
    channel = Channel(settings)
    if opt.trace:
        from latency_probe import Probe
        probe = Probe(work, channel)
    proc.start()
    failed = False
    try:
        with (probe if opt.trace else nullcontext()), serve(work,cfg,channel) as port:
            if not channel.ready.wait(30):
                raise RuntimeError('Windows SHM handshake failed; Agent exit='+str(proc.exitcode))
            config = dict(endpoint='127.0.0.1:'+str(port),timeout_ms=10000,client_id_file=str(work/'client.id'),
                          ca_file=str(work/'ca.pem'),key_file=str(work/'client.key'),cert_file=str(work/'client.pem'))
            path=work/'client.json'
            path.write_text(json.dumps(config))
            sdk=Client(path)
            symbols=[f'{500000+i}.SH' for i in range(16)]
            try:
                for op in opt.workloads:
                    if opt.trace:
                        probe.phase(op)
                    before,start=total.value,time.monotonic()
                    agent_cpu, proxy_cpu = cpu_ns.value, time.process_time_ns()
                    if op == 'idle':
                        time.sleep(opt.idle_seconds)
                        result = dict(workload='idle',status='OK')
                    elif op in ('cadence', 'report_cadence'):
                        from cadence_workload import run_cadence
                        result = run_cadence(sdk, updates.put, cadence[1], cadence[0], cpu_ns, opt.samples,
                                             opt.rate, opt.idle_seconds, opt.cadence_seed,
                                             report_journal=work/'trade.sqlite3' if op == 'report_cadence' else None)
                    elif op == 'history':
                        from history_workload import read_large_history
                        result = read_large_history(sdk)
                    elif op == 'reports':
                        from report_workload import run_report_burst
                        result=run_report_burst(sdk,updates.put,work,pairs=opt.updates,readers=opt.concurrency,subscribers=2,
                                                require_commit_probe=opt.trace)
                    elif op == 'account':
                        result = serial_account(sdk, opt.samples)
                    elif op in ('account_burst', 'read_mix', 'barriers'):
                        result = run_account_reads(sdk, opt.samples, opt.concurrency, op)
                    elif op == 'quote_burst':
                        result = run_quote_burst(sdk, lambda cycles: updates.put(dict(kind=op, cycles=cycles)), symbols)
                    elif op in ('single','spaced','same','distinct','batch'):
                        single_symbol = op in ('single','spaced','same')
                        result = run_unary(sdk,opt.samples,1 if op in ('single','spaced') else opt.concurrency,
                                           symbols[:1] if single_symbol else symbols,rotate=op=='distinct',spaced=op=='spaced')
                    else:
                        result=run_stream(sdk,updates.put,opt.updates,symbols,accounts=op=='mixed',rate=opt.rate)
                    duration=time.monotonic()-start
                    result.update(phase=op,agent_cpu_one_core_pct=round((cpu_ns.value-agent_cpu)/1e7/duration,2),
                                  proxy_sdk_cpu_one_core_pct=round((time.process_time_ns()-proxy_cpu)/1e7/duration,2))
                    if opt.trace:
                        probe.phase(None)
                    if not cadence:
                        result['shm_json_MB_per_second']=round((total.value-before)/(time.monotonic()-start)/1e6,5)
                    print(json.dumps(result),flush=True)
                    failed |= (result['status']!='OK' or result.get('missing',0)!=0 or
                               result.get('duplicate_or_out_of_order',0)!=0 or result.get('delivered')!=result.get('expected') or
                               (op=='mixed' and (not result['account_queries'] or not result['report_heartbeats'])))
            finally:
                sdk.close()
    finally:
        stop.set()
        proc.join(10)
        if proc.is_alive():
            proc.terminate()
            proc.join()
        updates.close()
        if cadence:
            cadence[1].close()
    if proc.exitcode:
        raise RuntimeError('mock Agent exited '+str(proc.exitcode))
    if opt.trace:
        breakdown = probe.summary()
        print(json.dumps({'breakdown':breakdown}),flush=True)
        failed |= any(v['unmatched_sent_requests'] for v in breakdown.values())
        if opt.require_window and not any(v['wire']['windows'] for v in breakdown.values()):
            raise RuntimeError('no read window crossed authenticated SHM during measured workloads')
        if 'quote_burst' in opt.workloads:
            wire = breakdown['quote_burst']['wire']
            if wire['max_quote_frames'] < min(2, opt.agent_slots) or wire['max_quote_frames'] > opt.agent_slots:
                raise RuntimeError('quote burst did not exercise the configured reply frame window')
    return int(failed)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--samples',type=int,default=20)
    parser.add_argument('--updates',type=int,default=24)
    parser.add_argument('--trace',action='store_true',help='按请求 ID 关联 Proxy/Agent 分段，仅写测试临时目录')
    parser.add_argument('--market-only',action='store_true',help='剔除后台账户回报采集，隔离串行请求')
    parser.add_argument('--agent-ms',type=int,default=100,help='通过 Agent 实际注册的模拟回调周期（毫秒）')
    parser.add_argument('--agent-slots',type=int,default=1,choices=range(1,17),help='生产配对的回复槽数，1 表示旧版')
    parser.add_argument('--shm-poll-ms',type=int,default=5,choices=range(1,51),metavar='1..50',
                        help='生产配对的共享内存轮询间隔（毫秒），默认 5')
    parser.add_argument('--require-window',action='store_true',help='要求追踪证据中至少有一帧实际窗口请求')
    parser.add_argument('--idle-seconds',type=int,default=5)
    parser.add_argument('--cadence-seed',type=int,default=36121,help='双采集器压测的首笔相位随机种子')
    parser.add_argument('--concurrency',type=int,default=4)
    parser.add_argument('--rate',type=int,default=8,help='每只证券每秒合成更新数')
    parser.add_argument('--workloads',nargs='+',choices=('single','same','distinct','batch','stream','mixed','account','account_burst','read_mix','barriers','spaced','idle','reports','history','quote_burst','cadence','report_cadence'),
                        default=['single','batch','stream','mixed'])
    opt=parser.parse_args()
    if opt.market_only and {'mixed','account','account_burst','read_mix','barriers','reports'}.intersection(opt.workloads):
        parser.error('account workloads require a mock account')
    if opt.require_window and (not opt.trace or opt.agent_slots == 1):
        parser.error('--require-window requires --trace and --agent-slots greater than one')
    if 'quote_burst' in opt.workloads and not opt.trace:
        parser.error('quote_burst requires --trace to verify physical reply frames')
    if {'cadence','report_cadence'}.intersection(opt.workloads) and (opt.trace or opt.market_only or len(opt.workloads) != 1 or opt.samples < 40):
        parser.error('cadence requires both collectors, a dedicated run without --trace and at least 40 samples')
    if os.name!='nt' or min(opt.samples,opt.updates,opt.agent_ms,opt.concurrency,opt.rate,opt.idle_seconds)<1:
        parser.error('requires Windows and positive sample counts')
    print(json.dumps(dict(platform=platform.platform(),python=platform.python_version(),
          transport='Windows builtin-shm, separate Agent process',timer_ms=opt.agent_ms,
          agent_slots=opt.agent_slots,shm_poll_ms=opt.shm_poll_ms,market_only=opt.market_only,
          quote_poll_seconds=.15,trade_report_poll_seconds=.15)),flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        raise SystemExit(run(Path(tmp),opt))
