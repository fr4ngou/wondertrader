"""独立全推配对的证券范围和权限。普通配对没有 collection 字段。"""
import re


OPERATIONS = frozenset(('SetSymbols', 'PollQuotes', 'GetTradingDays', 'QueryBars', 'PrepareHistory'))
STOCK_OR_ETF = re.compile(
    r'(?:60[0-9]{4}|68[0-9]{4}|5[168][0-9]{4})\.SH|(?:00[0-9]{4}|30[0-9]{4}|15[0-9]{4})\.SZ')


def collection_symbols(profile):
    if 'collection' not in profile:
        return None
    collection = profile['collection']
    if not isinstance(collection, dict) or set(collection) != {'symbols'}:
        raise ValueError('全推配置需要 collection.symbols')
    symbols = collection['symbols']
    if (not isinstance(symbols, list) or not symbols
            or any(not isinstance(code, str) or not STOCK_OR_ETF.fullmatch(code) for code in symbols)
            or len(set(symbols)) != len(symbols)):
        raise ValueError('全推范围须为去重的沪深股票或 ETF 代码')
    operations = set(profile['operations'])
    if (not (OPERATIONS - {'PrepareHistory'}) <= operations <= OPERATIONS
            or any(key in profile for key in ('trade_binding', 'account_binding', 'paper_broker'))
            or profile.get('writes_enabled', False) is not False):
        raise ValueError('采集配对只允许全推与只读历史查询')
    return frozenset(symbols)


def collection_profile(base, symbols):
    profile = {key: value for key, value in base.items()
               if key not in ('trade_binding', 'account_binding', 'paper_broker', 'interactive_user_sid')}
    profile.update(collection={'symbols': sorted(symbols)}, writes_enabled=False,
                   operations=sorted(OPERATIONS), download_periods=['1m', '5m', '1d'],
                   agent_slots=8, agent_tick_ms=20, shm_poll_ms=2, max_quote_events=32768)
    collection_symbols(profile)
    return profile
