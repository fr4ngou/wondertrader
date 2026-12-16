"""NAP原帧的只读边界；账户金融投影继续归原account_projection。"""
from dataclasses import dataclass, replace
from datetime import datetime,timezone
from pathlib import Path
import re
from time import monotonic,sleep
from uuid import UUID

from guanheng_market_client.runtime_status import CollectionStatusPending
from .published_json import contained_path, read_published, read_status_snapshot
from .account_projection import (
    account_completion, require, integer, text, validate_observation, project_account, unavailable_account,
)
from .contracts.account import AccountClose,AccountOverviewV4,AccountPublication
from .wt_runtime_observation import read_runtime_snapshot, resolve_runtime_configuration, same_execution_reference

_RESOURCES={'member_before_resume','tree_reaped','stdout_eof','stderr_eof','readers_joined','resources_closed'}


def check(deadline):
    if monotonic()>=deadline:raise TimeoutError('账户发布读取超过本次时间')


def stamp(value):
    require(type(value) is str and re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z',value))
    result=datetime.fromisoformat(value.replace('Z','+00:00'))
    require(result<=datetime.now(timezone.utc))
    return result


@dataclass(frozen=True,repr=False)
class ProjectionBinding:
    account:str
    environment:str
    max_rows:int
    ipc_schema:str
    inspection_version:int
    source:str
    read_profile_version:str
    account_binding_sha256: str | None = None  # WT 已发布的账户、环境和币种身份，旧发布缺失时为 None。

    @classmethod
    def from_value(cls,value):
        require(isinstance(value, dict))
        result=cls(**{key: value[key] for key in cls.__dataclass_fields__ if key != 'account_binding_sha256'},
                   account_binding_sha256=_published_binding(value))
        require(text(result.account,63) and len(result.account.encode('utf8'))<=63
                and result.environment in ('simulation','live') and integer(result.max_rows,1,4096)
                and type(result.inspection_version) is int
                and (result.ipc_schema,result.inspection_version,result.source,result.read_profile_version)==
                ('guanheng.account-scan.v2',3,'qmt_shm_bound','qmt.read-profile.v3'))
        return result


def _published_binding(value):
    """仅转交同口径的上游账户绑定标识。"""
    identity = value.get('account_binding_sha256')
    return identity if isinstance(identity, str) and identity else None


def read_publication(path,deadline):
    """同一句柄读取账户发布，保持 Windows 原子替换时的快照。"""
    return read_published(path, deadline)


def _close(value,scan_id,completion,*,successful):
    require(isinstance(value, dict) and isinstance(value.get('resources'), dict))
    resources=value['resources'];require(all(type(resources.get(key)) is bool for key in _RESOURCES))
    require(integer(value['queued']) and (value['exit_code'] is None
        or integer(value['exit_code'],-2**31,2**32-1)) and text(value['error_code'],128))
    close=AccountClose.model_validate({key: value[key] for key in AccountClose.model_fields},strict=True)
    if completion is not None:account_completion(completion,scan_id)
    if successful:
        require(completion is not None and completion['closed'] and completion['joined']
                and not completion['worker_live'] and completion['queued']==0 and completion['error_code']=='ok'
                and close.status=='complete' and close.closed and close.joined and not close.worker_live
                and close.queued==0 and close.exit_code==0 and close.error_code=='ok' and all(resources[key] for key in _RESOURCES))
    return close


def project_publication(value,runtime_state,deadline):
    require(isinstance(value, dict) and value.get('schema')=='guanheng.account-observation.v1')
    require(integer(value['revision'],1) and value['state'] in ('waiting','refreshing','ready','degraded','stopped')
            and (value['error_code'] is None or text(value['error_code'],128)))
    require((value['state']=='degraded')==(value['error_code'] is not None))
    updated=stamp(value['updated_at']);binding=ProjectionBinding.from_value(value['binding'])
    successful=value['observation'] is not None
    if successful:
        require(type(value['scan_id']) is str and str(UUID(value['scan_id']))==value['scan_id']
                and stamp(value['last_success_at'])<=updated)
        close=_close(value['close'],value['scan_id'],value['completion'],successful=True)
        observation=validate_observation(value['observation'],value['scan_id'],binding)
        base=project_account(value['scan_id'],observation,close,schema_version='2.0')
        require(base.status=='complete')
        require(all(datetime.fromisoformat(group.execution_finished_at.replace('Z','+00:00'))
            <=stamp(value['last_success_at']) for group in base.groups.values()))
    else:
        require(all(value[key] is None for key in ('scan_id','completion','close','last_success_at')))
        base=unavailable_account('尚未取得WT发布的完整账户结果，四类数据保持未知',schema_version='2.0')
    attempt=value['attempt']
    if attempt is not None:
        require(isinstance(attempt, dict)
                and type(attempt['scan_id']) is str and str(UUID(attempt['scan_id']))==attempt['scan_id'])
        _close(attempt['close'],attempt['scan_id'],attempt['completion'],successful=False)
    require(value['state']!='ready' or successful)
    if value['state']=='waiting':require(not successful and attempt is None)
    if value['state']=='ready':
        require(all(attempt.get(key)==value[key] for key in ('scan_id','completion','close')))
    reason={'waiting':'WT账户发布入口已就绪，正在等待首轮结果。',
        'refreshing':'WT正在更新账户；下方保留上次成功结果和原查询时间。' if successful else 'WT正在进行首轮账户读取，四类结果尚未取得。',
        'ready':'WT已发布四类账户结果，各批查询时间独立，仅供只读查看。',
        'degraded':'WT本轮账户更新失败；下方保留上次成功结果和原查询时间。' if successful else 'WT本轮账户读取失败，四类数据保持未知。',
        'stopped':'WT账户发布已停止；下方为最后成功结果和原查询时间。' if successful else 'WT账户发布已停止，尚未取得成功结果。'}[value['state']]
    body=base.model_dump(mode='python');body.update(schema_version='4.0',reason=reason,
        publication=AccountPublication(scope_id=None,state=value['state'],revision=value['revision'],updated_at=value['updated_at'],
            last_success_at=value['last_success_at'],runtime_state=runtime_state))
    check(deadline);return AccountOverviewV4.model_validate(body)


def _reference(runtime):
    """前后根快照共用同一严格准入，JSON等值不能放宽身份类型。"""
    component=runtime['components'].get('account_observation');reference=component.get('account_observation') if component else None
    if reference is None:return None
    require(isinstance(reference, dict) and reference.get('schema')=='guanheng.account-observation-reference.v1')
    control,pid=reference['control_id'],reference['pid']
    require(type(control) is str and str(UUID(control))==control and type(pid) is int and 0<pid<2**32
            and type(component.get('pid')) is int and component['pid']==pid==runtime['pid'])
    require(type(reference['path']) is str and type(reference['ready_path']) is str)
    path,ready=Path(reference['path']),Path(reference['ready_path'])
    require(path.is_absolute() and ready.is_absolute() and path.name=='observation.json' and ready.name=='ready.json'
            and path.parent==ready.parent and path.parent.name==control)
    return reference


def _observe_published_account(configuration,deadline,*,binding_observer=None):
    if configuration is None:
        base=unavailable_account('尚未配置WT账户发布读取连接',schema_version='2.0').model_dump()
        return AccountOverviewV4.model_validate(base|dict(schema_version='4.0',publication=AccountPublication(
            scope_id=None,state='unconfigured',revision=0,updated_at=None,last_success_at=None,runtime_state='unconfigured')))
    before=read_runtime_snapshot(configuration,deadline).value
    reference=_reference(before)
    if reference is None:
        result=_observe_published_account(None,deadline)
        result.reason='WT尚未提供独立账户发布，四类数据保持未知'
        result.publication.runtime_state=before['state'];return result
    control,pid=reference['control_id'],reference['pid']
    path,ready=Path(reference['path']),Path(reference['ready_path'])
    root = path.parent.parent
    identity=dict(control_id=control,pid=pid)
    header=read_status_snapshot(contained_path(root, ready)).value;check(deadline)
    require(header.get('schema') == 'guanheng.account-observation.ready.v1'
            and all(header.get(key) == item and type(header[key]) is type(item) for key,item in identity.items()))
    value=read_publication(contained_path(root, path),deadline)
    require(all(value.get(key)==item and type(value.get(key)) is type(item) for key,item in identity.items()))
    result=project_publication(value,before['state'],deadline)
    result.publication.scope_id=f'{configuration.control_id}:{control}'
    after=read_runtime_snapshot(configuration,deadline).value
    require(after['pid']==before['pid'] and same_execution_reference(_reference(after), reference))
    result.publication.runtime_state=after['state'];check(deadline)
    # 回调只在同一发布代核验完成后触发，绑定原值留在进程内部。
    if binding_observer is not None:
        binding = ProjectionBinding.from_value(value['binding'])
        published = _published_binding(value)
        binding_observer(replace(binding, account_binding_sha256=published) if published else binding)
    return result


def observe_published_account(configuration,deadline,*,binding_observer=None):
    """原读池线程只读同根文件；原子替换的pending沿本次2秒D等待。

    只有短暂未见和Windows共享冲突可以重读，协议/身份错误立即失败。
    每次重读重新核整条根身份，不拼接两次读取，也不创建运行owner。
    """
    configuration=resolve_runtime_configuration(configuration,deadline)
    while True:
        check(deadline)
        try:
            return _observe_published_account(configuration,deadline,binding_observer=binding_observer)
        except (FileNotFoundError,CollectionStatusPending):
            pass
        except OSError as error:
            if getattr(error,'winerror',None) not in (32,33):raise
        check(deadline)
        sleep(min(.005,max(0,deadline-monotonic())))
