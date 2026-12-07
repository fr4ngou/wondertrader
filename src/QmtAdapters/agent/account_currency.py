# -*- coding: utf-8 -*-
"""配对工具和冻结 Agent 共用的人民币现货资金绑定校验。"""


def configured_account_currency(profile):
    """仅承认与交易绑定的账号、环境完全一致的旧接入账户配置。"""
    if 'account_binding' not in profile:
        return None
    trade = profile.get('trade_binding')
    binding = profile['account_binding']
    if (not isinstance(trade, dict) or not isinstance(binding, dict)
            or not trade.get('account_id') or trade.get('account_type') != 'stock'
            or trade.get('account_environment') not in ('live', 'simulation')
            or binding != dict(account_id=trade['account_id'], account_environment=trade['account_environment'],
                               currency='CNY', financial_profile='cny_cash_shsz_v1')):
        raise ValueError('account_binding does not match the configured CNY cash account')
    return binding['currency']
