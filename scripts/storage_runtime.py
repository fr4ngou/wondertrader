"""存储配置与已采用运行配置的只读核对；生命周期继续委托原owner。"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path


def read_json(path, expected=None):
    raw = Path(path).read_bytes()
    if expected is not None and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('storage_deployment_document_changed')
    return json.loads(raw.decode('utf-8-sig'))


def _same(actual, expected):
    if Path(actual).resolve() != Path(expected).resolve():
        raise ValueError('storage_deployment_path_mismatch')


def verify_group(layout, group_file):
    """复用原控制器的CURRENT优先规则，整组检查在第一个start之前完成。"""
    from guanheng_wt_runtime.service_control import ServiceConfig, ServiceController
    from guanheng_wt_runtime.runtime import RuntimeConfig

    group = read_json(group_file)
    checked, roles = [], []
    for member in group['services']:
        service = ServiceConfig.from_mapping(read_json(member['configuration'], member['sha256']))
        controller = ServiceController(service)
        current = controller._owned_current()
        if current is None:
            runtime_path, runtime_sha = service.bootstrap_configuration, service.bootstrap_configuration_sha256
        else:
            runtime_path, runtime_sha = controller._configuration_for(current)
        runtime = RuntimeConfig.from_path(str(runtime_path), runtime_sha)
        kinds = {item.kind for _, item in runtime.components}
        for name, component in runtime.components:
            value = read_json(component.descriptor, component.sha256)
            role = _component_role(component.kind, name, kinds, value)
            if role is None:
                raise ValueError('storage_deployment_unknown_component')
            configured = value['configuration']['producer'] if role == 'analysis_window' else value
            for field, path in layout.component_paths(role).items():
                _same(configured[field], path)
            if role == 'execution':
                native = read_json(value['configuration'], value['configuration_sha256'])
                _verify_native(layout, native)
            elif role == 'collector':
                worker = read_json(value['configuration'], value['configuration_sha256'])
                reference = worker['native']
                native = read_json(reference['configuration'], reference['configuration_sha256'])
                layout.require_path('market.native_store', native['writer']['path'])
            elif role == 'trade':
                # 沿原Source解码及manifest证明读取Journal身份，不加载SDK或打开数据库。
                identity, _ = controller._trade_deployment_identity(component)
                _same(identity['journal_path'], layout.path('account_root') / 'qmt/communication.sqlite')
            elif component.kind == 'source_market':
                source = read_json(value['configuration'], value['configuration_sha256'])
                _verify_market(layout, source)
            roles.append(role)
        checked.append({'service': str(member['configuration']), 'runtime': str(runtime_path),
                        'runtime_sha256': runtime_sha, 'has_current': current is not None})
    return {'services': checked, 'roles': roles, 'paths_match': True}


def _component_role(kind, name, kinds, value):
    if kind == 'qmt_history_preparation':
        return 'hpr'
    if kind == 'quote_collection':
        return 'collector'
    if kind == 'analysis_window':
        return 'analysis_window'
    if kind == 'execution':
        return 'execution'
    if kind == 'qmt_trade':
        return 'trade'
    if kind == 'native_account_observation':
        return 'account_observation'
    if kind == 'qmt_read':
        if 'execution' in kinds:
            return {'account_host': 'account_read', 'analysis_host': 'analysis_read'}.get(name)
        return {'analysis_batch_host': 'batch', 'host': 'security_reference'}.get(name)
    if kind == 'source_market':
        if 'execution' in kinds:
            return 'financial_quotes'
        if 'quote_collection' in kinds:
            return 'collection_history'
        configuration = read_json(value['configuration'], value['configuration_sha256'])
        return 'daily_history' if 'daily_update' in configuration else 'quotes'
    return None


def _verify_native(layout, native):
    account = layout.path('account_root')
    _same(native['output_directory'], account / 'native')
    _same(native['shared_account_storage']['allocation_root'], account / 'allocation')
    publication = layout.path('runtime.adopted_components.analysis_window.publication')
    daily = native['data']['store'].get('daily', {})
    if 'publication' in daily:
        _same(daily['publication']['publication_file'], publication)
    for strategy in native['strategies']:
        parameters = strategy.get('parameters', {}).get('python_strategy', {})
        if 'market_window' in parameters:
            _same(parameters['market_window']['path'], publication)


def _verify_market(layout, configuration):
    source_ref = configuration.get('source_configuration')
    if source_ref:
        source = read_json(source_ref['path'], source_ref['sha256'])
        # 来源可多次用base包装；逐层核实际存储，冻结历史归档仍沿原描述符。
        pending = [source]
        while pending:
            value = pending.pop()
            for field in ('collection', 'minute_native'):
                if field in value:
                    layout.require_path('market.native_store', value[field]['storage_root'])
            delegate = value.get('delegate', {})
            if isinstance(delegate, dict) and 'current_file' in delegate:
                _same(delegate['current_file'], layout.path('market.publication') / 'CURRENT.json')
            pending.extend(value[field] for field in ('base', 'history')
                           if isinstance(value.get(field), dict))
    daily_ref = configuration.get('daily_update')
    if daily_ref:
        daily = read_json(daily_ref['path'], daily_ref['sha256'])
        layout.require_path('daily.task_root', daily['directory'])
        layout.require_path('daily.raw_store', daily['raw_store'])
        layout.require_path('market.publication', daily['template']['publication_directory'])
        layout.require_path('reference.calendar', daily['template']['calendar']['path'])
        exceptions = daily.get('price_scope', {}).get('strategy_history', {}).get('trading_exceptions')
        if exceptions:
            layout.require_path('reference.exceptions', exceptions['path'])


def verify_observer(layout):
    """主Web使用原profile和环境SHA；不探测或修改独立Preview。"""
    deployment = read_json(layout.path('runtime.observer_entry') / 'DEPLOYMENT.json')
    profile = read_json(deployment['source_profile'])
    environment = read_json(profile['environment_file'], profile['environment_sha256'])
    layout.observer_environment(environment)
    return deployment


def verify_observation(layout):
    deployment = read_json(layout.path('runtime.observer_entry') / 'UPDATE-DEPLOYMENT.json')
    prepared = read_json(Path(deployment['controller']).parent / 'PREPARED.json')
    profile = prepared['profiles']['live']
    layout.require_path('market.observation', profile['root'])
    service = read_json(profile['service'], profile['service_sha256'])
    layout.require_path('market.observation', service['root'])
    for field in ('deployment', 'sources'):
        read_json(profile[field], profile[field + '_sha256'])
    return deployment
