"""生成新 Proxy 实例的独立 SHM、私有策略和本机历史客户端证书。"""
import argparse
import json
import secrets
import uuid
from pathlib import Path

from guanheng_qmt_shm.memory_runtime import _prepare_runtime
from guanheng_qmt_shm.pair import _render_memory_entry
from guanheng_qmt_shm.private_files import create_private_control_directory, write_private_new
import guanheng_qmt_shm_agent
from guanheng_qmt_shm_agent.builtin_shm import (
    HEADER_BYTES, PIPELINED_PROFILE_SCHEMA, PROFILE_SCHEMA, mapped_sizes,
)

from proxy.trade_mode import WRITE_OPERATIONS
from proxy.generate import generate
from proxy.agent_codegen import inline_market_codec
from proxy.manifest import build_manifest
from proxy.identity import address, credentials
from proxy.collection_profile import collection_symbols
from agent.account_currency import configured_account_currency


def shm_transport(profile, route_id, session_id, max_frame):
    """把共享内存轮询毫秒数和 Agent 回复槽数冻结到双方。单槽沿用原布局和预算。"""
    slots = profile.get('agent_slots', 1)
    if type(slots) is not int or not 1 <= slots <= 16:
        raise ValueError('agent_slots must be an integer between 1 and 16')
    poll_ms = profile.get('shm_poll_ms', 5)
    if type(poll_ms) is not int or not 1 <= poll_ms <= 50:
        raise ValueError('shm_poll_ms must be an integer between 1 and 50')
    transport = dict(kind='builtin-shm', schema_version=PROFILE_SCHEMA, name='qmt-broker-' + route_id,
                     windows_session_id=session_id, max_mapped_bytes=8388608, poll_seconds=poll_ms / 1000.0)
    if slots > 1:
        _, data_bytes = mapped_sizes(max_frame, slots)
        transport.update(schema_version=PIPELINED_PROFILE_SCHEMA, agent_slots=slots,
                         max_mapped_bytes=data_bytes + HEADER_BYTES)
    return transport


def render_agent(channel, sdk_path, license_bytes):
    """用现有通道的身份和能力渲染当前版本的 QMT 模型。"""
    from proxy.paper_config import market_profile

    profile = market_profile(channel['profile'])
    configured_account_currency(profile)
    collection_symbols(profile)
    roots = ('guanheng_qmt_shm_agent.source_connection', 'guanheng_qmt_shm_agent.transport',
             'guanheng_qmt_shm_agent.trading_kernel', 'guanheng_qmt_shm_agent.history_1m')
    memory, info = _prepare_runtime(Path(guanheng_qmt_shm_agent.__file__).parent,
                                   json.loads(sdk_path.read_text(encoding='utf-8-sig')), license_bytes, roots)
    bridge = Path(__file__).resolve().parents[1]
    sources = ['market.py']
    injected = ['get_trading_calendar', 'download_history_data']
    callbacks = ['init', 'after_init', 'agent_tick', 'handlebar', 'stop']
    if profile.get('trade_binding'):
        from guanheng_qmt_shm_agent.trading_contract import validate_trade_binding
        binding = validate_trade_binding(profile['trade_binding'], allow_simulation=True)
        if 'symbol_rules' in binding:
            raise ValueError('旧配置包含逐证券限制。请沿用原配对，或在管理器中按账户生成新配对。')
        sources.extend(('account_currency.py', 'trade.py'))
        injected.append('get_trade_detail_data')
        if profile.get('writes_enabled') is True:
            injected.extend(('passorder', 'cancel'))
        callbacks.extend(('order_callback', 'deal_callback', 'orderError_callback'))
    body = '\n'.join((bridge/'agent'/name).read_text(encoding='utf-8') for name in (*sources, 'entry.py'))
    script = _render_memory_entry(dict(channel, profile=profile), memory, inline_market_codec(body), injected, callbacks)
    return script, info['runtime_sha256']


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for arg in ('sdk','license','out','profile'):
        p.add_argument('--'+arg, required=True, type=Path)
    p.add_argument('--port', type=int, default=18443)
    p.add_argument('--listen-host', default='127.0.0.1', help='服务端监听地址')
    p.add_argument('--server-name', default='localhost', help='远端 SDK 使用的 DNS 名或 IP，写入证书 SAN')
    p.add_argument('--interactive-logon', action='store_true', help='绑定当前 Windows 用户，每次在该用户当前交互会话中启动')
    args = p.parse_args()
    listen = address(args.listen_host, args.port)
    if args.listen_host not in ('127.0.0.1', '::1', 'localhost') and args.server_name in ('localhost','127.0.0.1','::1','0.0.0.0','::'):
        p.error('remote listeners require a routable --server-name')
    endpoint = address(args.server_name, args.port)
    profile = json.loads(args.profile.read_text(encoding='utf-8-sig'))
    if profile.get('schema') != 'qmt.proxy-agent.v1':
        p.error('unsupported agent profile')
    profile.pop('download_periods', None)
    profile['operations'] = [op for op in profile['operations'] if op != 'PrepareHistory']
    interval_ms = profile.get("agent_tick_ms", 100)
    if type(interval_ms) is not int or interval_ms < 1:
        p.error("agent_tick_ms must be a positive integer")
    configured_account_currency(profile)
    try:
        capture = collection_symbols(profile) is not None
    except ValueError as exc:
        p.error(str(exc))
    generated = args.out.resolve()
    from guanheng_qmt_shm_agent.windows_security import current_session, current_user, libraries
    kernel, security = libraries()
    session_id = current_session(kernel)
    if 'interactive_user_sid' in profile:
        p.error('interactive_user_sid is assigned only by --interactive-logon')
    if args.interactive_logon:
        if not session_id:
            p.error('interactive-logon pairing requires an interactive Windows session')
        _, profile['interactive_user_sid'] = current_user(kernel, security)
    rid, client_id = str(uuid.uuid4()), str(uuid.uuid4())
    max_frame = 2097152
    try:
        transport = shm_transport(profile, rid, session_id, max_frame)
    except ValueError as exc:
        p.error(str(exc))
    channel = dict(route=dict(route_id=rid, executor_id='qmt-proxy', route_epoch=1),
        secret_hex=secrets.token_hex(32), profile=profile, max_frame=max_frame, transport=transport,
        connect_seconds=30,io_seconds=30,reconnect_seconds=1,max_pending=32)
    binding = profile.get('trade_binding')
    if binding and 'paper_broker' not in profile and profile.get('writes_enabled') is True:
        profile['operations'] = list(dict.fromkeys(profile['operations'] + list(WRITE_OPERATIONS)))
    license_bytes = args.license.read_bytes()
    try:
        script, frozen_sha256 = render_agent(channel, args.sdk, license_bytes)
    except ValueError as exc:
        p.error(str(exc))
    bindings = [binding['binding_id']] if binding else []
    create_private_control_directory(generated, inherit=True)
    def write(name, payload):
        write_private_new(generated/name, payload, maximum_bytes=16777216)
    def save(name, obj):
        write(name,json.dumps(obj, indent=2).encode())
    fingerprint = credentials(write, client_id,args.server_name)
    client = dict(endpoint=endpoint, ca_file=str(generated/'ca.pem'), cert_file=str(generated/'client.pem'),
                  key_file=str(generated/'client.key'),timeout_ms=60000,client_id_file=str(generated/'client.id'))
    write('client.id',client_id.encode())
    write('strategy.py',script)
    write('CPYTHON-LICENSE.txt',license_bytes)
    save('client.json',client)
    save('proxy.json',dict(channel=channel,endpoint=listen,source_id=rid,workers=8,rpc_timeout_seconds=60,
        reconnect_grace=120,heartbeat_seconds=5,quote_poll_seconds=.05 if capture else .15,trade_report_poll_seconds=.15,
        quote_retention_batches=128 if capture else 512,quote_poll_count=512 if capture else 128,
        max_page_tokens=256,page_ttl_seconds=300,page_size=512,
        clients={fingerprint:dict(client_id=client_id,bindings=bindings,writes_enabled=False)}))
    if generate(generated/'sdk') != 0:
        raise RuntimeError('failed to generate SDK')
    save('pair.json',build_manifest(generated, frozen_sha256))


if __name__ == '__main__':
    main()
