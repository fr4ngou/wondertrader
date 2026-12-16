"""绑定经管理器确认的策略版本、参数摘要与交易代际。"""

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
import json
import re
from pathlib import Path
from threading import RLock
from time import monotonic, time
from uuid import uuid4

from .connections import runtime, verify_runtime_role
from .state import ROOT, _write, encode, identifier, read

# The deployment may point at an external strategy tree. Only load the bundled helper.
_spec = spec_from_file_location('runtime_paths', ROOT / 'strategies/runtime_paths.py')
_paths = module_from_spec(_spec)
_spec.loader.exec_module(_paths)


IDENTITY_FIELDS = ('source_id', 'binding_id', 'active_trade_route', 'route_epoch', 'paper_ledger_generation')
BASE_FIELDS = {'group_id', 'strategy_id', 'strategy_version', 'config_version', 'parameters_digest'}
CONFIRM_FIELDS = {'preflight_id', 'operation_id', 'run_id'}


class Conflict(ValueError):
    pass


def identity_from(info):
    account = info['account']
    identity = {
        'source_id': info['source_id'],
        'binding_id': account['binding_id'],
        'active_trade_route': account['active_trade_route'],
        'route_epoch': int(account['route_epoch']),
        'paper_ledger_generation': account.get('paper_ledger_generation', ''),
    }
    route = identity['active_trade_route']
    if (not identity['source_id'] or not identity['binding_id'] or identity['route_epoch'] < 1
            or route not in {'local_paper', 'qmt_counter'}
            or bool(identity['paper_ledger_generation']) != (route == 'local_paper')):
        raise ValueError('上游返回的交易身份不完整')
    return identity


def identity_digest(identity):
    return sha256(encode([1, *(identity[key] for key in IDENTITY_FIELDS)])).hexdigest()


def _masked(value):
    return f'{value[:2]}…{value[-2:]}' if len(value) > 4 else '••••' if value else ''


@dataclass(frozen=True)
class LaunchEvidence:
    manifest_digest: str
    deployment_digest: str
    entry_digest: str
    client: str
    enabled: bool
    identity: dict
    environment: str
    view_relation: str
    runtime_dir: str
    process_generation: str


class Preflight:
    def __init__(self, store, runtime_info=runtime):
        self.store = store
        self.runtime_info = runtime_info
        self.pending = OrderedDict()
        self.lock = RLock()
        with store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS confirmed_runs '
                       '(operation_id TEXT PRIMARY KEY, run_id TEXT NOT NULL UNIQUE, preflight_id TEXT NOT NULL UNIQUE, claim BLOB NOT NULL, '
                       'descriptor BLOB NOT NULL)')

    def inspect(self, claim):
        version, config = self.store.current()
        if version != claim['config_version']:
            raise Conflict('受管配置已变化，请重新预览')
        path = self.store.root / '.web-control/groups.json'
        managed = read(path).get(claim['group_id']) if path.is_file() else None
        row = config['strategies'].get(claim['group_id'])
        if managed:
            if row is not None:
                raise Conflict('此组已由服务配置登记，不能使用第二份定义')
            row = managed
        if row is None or any(row[key] != claim[key] for key in ('strategy_id', 'strategy_version')):
            raise Conflict('策略组与策略版本未登记')
        root = Path(config['strategy_root']).resolve()
        folder = (root / row['directory']).resolve()
        if not folder.is_relative_to(root):
            raise Conflict('策略目录超出受管部署范围')
        path = folder / 'strategy.json'
        if not path.resolve().is_relative_to(folder):
            raise Conflict('策略清单超出受管部署范围')
        manifest = read(path)
        section = manifest.get('online')
        default_version = 'resonance-regime-v1' if row['strategy_id'] == 'resonance_v1' else 'v1'
        if (manifest.get('schema_version') != 1 or manifest.get('id') != row['strategy_id']
                or str(manifest.get('version', default_version)) != row['strategy_version']
                or not isinstance(section, dict)):
            raise Conflict('受管策略清单身份或在线版本已变化')
        entry = (folder / section.get('entry', 'run.py')).resolve(strict=True)
        if not entry.is_file() or not entry.is_relative_to(folder) or entry.suffix != '.py':
            raise Conflict('在线入口超出受管部署范围')
        deployment = folder / 'online.local.json'
        if not deployment.resolve().is_relative_to(folder):
            raise Conflict('在线部署超出受管部署范围')
        if deployment.is_file():
            deploy_raw = deployment.read_bytes()
            deploy = read(deployment)
        else:
            deploy_raw, deploy = b'', {}
        if not isinstance(deploy, dict):
            raise Conflict('在线部署格式无效')
        enabled = deploy.get('enable_execution', section.get('enable_execution', False))
        if type(enabled) is not bool:
            raise Conflict('策略执行开关必须为布尔值')
        target = dict(role='', source_id='', binding_id='', active_trade_route='', account_environment='')
        blocks, identity = [], {}
        if not config['wt_credentials_file']:
            blocks.append('尚未配置 WtMonSvr 策略组登录材料')
        else:
            monitor = read(self.store.config / str(version) / 'native_wt_monitor_config.json')
            if (not managed and monitor.get('group_id') != claim['group_id']) or monitor.get('allow_group_control') is not True:
                blocks.append('WtMonSvr 未授权此策略组启停')
        # 三个在线入口即使只读也会创建 Trader，启动前必须绑定同一策略账户。
        client = self.store.connection(config, 'strategy')
        if client is None:
            blocks.append('策略账户连接未激活')
        else:
            try:
                before = time()
                info = self.runtime_info(client, config['client_stubs'])
                server = int(info.get('server_time_ms', 0))
                if server and not before * 1000 - 2000 <= server <= time() * 1000 + 2000:
                    blocks.append('策略端与 Proxy 时钟偏差超过 2 秒，请先同步系统时间')
                verify_runtime_role(info, 'strategy')
                if (info.get('api_version') != 2 or not info.get('process_generation')
                        or 'bound_commands' not in info.get('capabilities', ())):
                    blocks.append('策略连接无法核验 Proxy 协议版本或绑定命令能力')
                identity = identity_from(info)
                account = info['account']
                target.update(role=info['role'], source_id=_masked(identity['source_id']),
                              binding_id=_masked(identity['binding_id']),
                              active_trade_route=identity['active_trade_route'],
                              account_environment=account.get('account_environment', ''))
                if info.get('agent_ready') is not True or account.get('route_committed') is not True:
                    blocks.append('Agent 或交易路由未确认就绪')
                if enabled and account.get('writes_enabled') is not True:
                    blocks.append('策略证书未获交易写权限')
                if (deploy.get('source_id', identity['source_id']) != identity['source_id']
                        or row['strategy_id'] == 'resonance_v1' and not deploy.get('source_id')
                        or deploy.get('binding_id') != identity['binding_id']):
                    blocks.append('策略部署与登记账户不一致')
                if (not isinstance(deploy.get('client'), str)
                        or (deployment.parent / deploy['client']).resolve() != client.resolve()):
                    blocks.append('策略部署未使用登记的策略账户连接')
            except (KeyError, TypeError, ValueError, OSError, RuntimeError, ImportError):
                blocks.append('无法核实策略连接与交易身份')
        # A separate read-only certificate can point at a different Proxy. Compare
        # the full identity here so no account identifiers reach the browser.
        target['view_relation'] = 'unknown'
        view_client = self.store.connection(config, 'business')
        if identity and view_client:
            try:
                viewed = self.runtime_info(view_client, config['client_stubs'])
                verify_runtime_role(viewed, 'business')
                if viewed['account']['route_committed']:
                    target['view_relation'] = 'same' if identity_from(viewed) == identity else 'different'
            except (KeyError, TypeError, ValueError, OSError, RuntimeError, ImportError):
                pass
        if enabled and 'enable_execution' not in deploy:
            blocks.append('受管策略的执行开关必须来自实际在线部署')
        runtime_dir = ''
        if client and identity and not blocks:
            try:
                proxy = read(client)
                absolute = {k: (client.parent / proxy[k]).resolve(strict=True)
                            for k in ('ca_file', 'client_id_file')}
                scope = _paths.ledger_digest(identity) if claim.get("allocation") else identity_digest(identity)
                key = _paths.recovery_id(scope, absolute)
                runtime_dir = self.store.root.resolve() / 'strategy-runtime'
                if managed:
                    runtime_dir = runtime_dir / 'groups' / identifier(managed['uid'])
                runtime_dir = runtime_dir / identifier(row['strategy_id']) / key
                _paths.check_recovery_dir(folder, runtime_dir, key)
            except (TypeError, KeyError, OSError, ValueError):
                blocks.append('恢复目录或连接身份无法核实，请检查旧 generated、.online 和当前恢复库，核对后再启动')
        if enabled and identity.get("active_trade_route") == "local_paper" and not claim.get("allocation"):
            if _paths.has_allocation(self.store.root, identity):
                blocks.append("此仿真账户已有分账，请按原分账设置启动")
        evidence = LaunchEvidence(
            sha256(path.read_bytes()).hexdigest(), sha256(deploy_raw).hexdigest(),
            sha256(entry.read_bytes()).hexdigest(), str(client or ''), enabled, identity,
            target['account_environment'], target['view_relation'], str(runtime_dir),
            info.get('process_generation') if identity else '')
        return target, blocks, evidence

    def check_allocation(self, claim, evidence):
        if not claim.get("allocation"):
            return None
        if not evidence.enabled or evidence.identity.get("active_trade_route") != "local_paper" or evidence.environment != "simulation":
            raise Conflict("分账需要已启用的本地仿真账户")
        from contextlib import closing
        from .connections import adapter_imports
        import sys
        adapter_imports(self.store.current()[1]["client_stubs"])
        if str(ROOT / "strategies") not in sys.path:
            sys.path.append(str(ROOT / "strategies"))
        from paper_allocation import preview
        from sdk.python_client import Client
        try:
            with closing(Client(evidence.client)) as client:
                result = preview(self.store.root, client, evidence.identity, evidence.process_generation, dict(claim["allocation"]),
                                 inventory=claim.get("inventory"))
        except ValueError as exc:
            raise Conflict(str(exc)) from None
        except Exception:
            raise Conflict("无法核实仿真账户资金和持仓") from None
        return result

    def submit(self, claim):
        if not isinstance(claim, dict) or set(claim) - {"allocation", "inventory"} not in (BASE_FIELDS, BASE_FIELDS | CONFIRM_FIELDS):
            raise ValueError('策略预检字段不完整')
        if "inventory" in claim and ("allocation" not in claim or not isinstance(claim["inventory"], dict)):
            raise Conflict("持仓接管需要分账成员")
        if "allocation" in claim:
            rows = claim["allocation"]
            if (claim["strategy_id"] not in ("dual_thrust_etf", "resonance_v1") or not isinstance(rows, list) or not 1 <= len(rows) <= 16
                    or any(not isinstance(r, list) or len(r) != 2 or not all(isinstance(v, str) for v in r) for r in rows)
                    or len(dict(rows)) != len(rows)):
                raise Conflict("分账成员清单无效")
        for field in set(claim) - {'parameters_digest', 'config_version', 'allocation', 'inventory'}:
            identifier(claim[field])
        if (type(claim['config_version']) is not int or not isinstance(claim['parameters_digest'], str)
                or not re.fullmatch(r'[a-f0-9]{64}', claim['parameters_digest'])):
            raise ValueError('配置版本或参数摘要无效')
        with self.lock:
            if CONFIRM_FIELDS <= claim.keys():
                return self.confirm(claim)
            target, blocks, evidence = self.inspect(claim)
            allocation = None
            if not blocks and "allocation" in claim:
                try:
                    allocation = self.check_allocation(claim, evidence)
                    if allocation["required"] > allocation["available"]:
                        blocks.append("可分配资金不足，请调低初始资金")
                except Conflict as exc:
                    blocks.append(str(exc))
            while self.pending and next(iter(self.pending.values()))[0] < monotonic():
                self.pending.popitem(last=False)
            if len(self.pending) >= 512:
                self.pending.popitem(last=False)
            preflight = uuid4().hex
            lifetime = 60
            self.pending[preflight] = (monotonic() + lifetime, claim, evidence, blocks, (allocation or {}).get("baseline"))
            # 定时重启只恢复成员账本，不再提交首次接管选择。
            pin_claim = {k: v for k, v in claim.items() if k != "inventory"}
            return {'preflight_id': preflight, 'expires_at': int(time()) + lifetime,
                    'target': target, 'execution_mode': target['active_trade_route'] if evidence.enabled else 'read_only',
                    'automation_pin': sha256(encode([pin_claim, evidence.identity, evidence.enabled, evidence.client,
                                                       evidence.manifest_digest, evidence.entry_digest,
                                                       evidence.deployment_digest])).hexdigest(),
                    **({"allocation": allocation} if allocation else {}), 'blocking_reasons': blocks}

    def confirm(self, claim):
        operation, run = claim['operation_id'], claim['run_id']
        with self.store.connect() as db:
            existing = db.execute('SELECT claim,descriptor FROM confirmed_runs WHERE operation_id=?', (operation,)).fetchone()
            if existing:
                if existing[0] != encode(claim):
                    raise Conflict('操作编号已经绑定其他运行')
                payload = existing[1]
            else:
                pending = self.pending.get(claim['preflight_id'])
                base = {key: claim[key] for key in claim.keys() - CONFIRM_FIELDS}
                if pending is None or pending[0] < monotonic() or pending[1] != base:
                    raise Conflict('预检已失效，请重新预览')
                if pending[3]:
                    raise Conflict('预检包含阻断项')
                _target, blocks, current = self.inspect(base)
                if blocks or pending[2] != current:
                    raise Conflict('交易身份或策略部署已变化，请重新预览')
                allocation = self.check_allocation(base, current)
                if pending[4] != (allocation or {}).get("baseline"):
                    raise Conflict("账户持仓或资金变化，请重新预览")
                if allocation and allocation["required"] > allocation["available"]:
                    raise Conflict("仿真账户可分配资金不足")
                recorded = db.execute('SELECT 1 FROM confirmed_runs WHERE run_id=? OR preflight_id=?',
                                      (run, claim['preflight_id'])).fetchone()
                if recorded:
                    raise Conflict('运行编号已经使用')
                identity = current.identity
                descriptor = {
                    **({"opening_baseline": pending[4]} if pending[4] else {}),
                    **base, 'run_id': run, 'operation_id': operation, **identity,
                    'runtime_dir': current.runtime_dir, 'process_generation': current.process_generation,
                    'enable_execution': current.enabled, 'client_config': current.client,
                    'deployment_digest': current.deployment_digest, 'manifest_digest': current.manifest_digest, 'entry_digest': current.entry_digest,
                    'identity_digest': identity_digest(identity) if identity else '',
                    'market_data_config': str(self.store.config / str(base['config_version']) / 'market_data.json'),
                }
                payload = encode(descriptor)
                db.execute('INSERT INTO confirmed_runs VALUES (?, ?, ?, ?, ?)',
                           (operation, run, claim['preflight_id'], encode(claim), payload))
        # The durable claim remains replayable if the manager crashes before this publication.
        runs = self.store.root / 'runs'
        folder = runs / run
        folder.mkdir(mode=0o700, exist_ok=True)
        if folder.is_symlink() or folder.resolve().parent != runs.resolve():
            raise Conflict('运行描述目录不安全')
        path = folder / 'expected.json'
        if path.is_symlink() or (path.exists() and path.read_bytes() != payload):
            raise Conflict('运行编号已有不同的启动描述')
        if not path.exists():
            _write(path, payload, private=True)
        self.pending.pop(claim['preflight_id'], None)
        return {'run_id': run, 'descriptor_ref': f'{run}/expected.json', 'descriptor_digest': sha256(payload).hexdigest(),
                'recovery_id': Path(json.loads(payload)['runtime_dir']).name}
