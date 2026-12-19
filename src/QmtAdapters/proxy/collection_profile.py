"""独立全推配对的证券范围和权限。普通配对没有 collection 字段。"""
import re


OPERATIONS = frozenset(('SetSymbols', 'PollQuotes', 'GetTradingDays', 'QueryBars'))
FACTORS = 'QueryAdjustmentFactors'
HISTORY_BUSY = 'collection history query already in progress'
RULES = {'markets': ['SH', 'SZ'], 'products': ['STOCK', 'ETF']}
# 代码段只作形状核验，品种仍由终端的专属板块与合约资料共同确认。
STOCK_OR_ETF = re.compile(
    r'(?P<STOCK>6[08][0-9]{4}\.SH|[03]0[0-9]{4}\.SZ)|(?P<ETF>5[123568][0-9]{4}\.SH|15[0-9]{4}\.SZ)')


def collection_symbols(profile):
    """None 为业务，空集合表示按市场及品种规则授权，旧配对保留固定集合。"""
    if 'collection' not in profile:
        return None
    collection = profile['collection']
    allowed = OPERATIONS
    if collection == RULES:
        allowed = allowed | {'ListInstruments'}
        symbols = []
    elif isinstance(collection, dict) and set(collection) == {'symbols'}:
        symbols = collection['symbols']
        if (not isinstance(symbols, list) or not symbols
                or any(not isinstance(code, str) or not STOCK_OR_ETF.fullmatch(code) for code in symbols)
                or len(set(symbols)) != len(symbols)):
            raise ValueError('全推范围须为去重的沪深股票或 ETF 代码')
    else:
        raise ValueError('全推仅允许沪深股票及 ETF 规则')
    operations = set(profile['operations']) - {'PrepareHistory'}
    if (not allowed <= operations <= allowed | {FACTORS}
            or any(key in profile for key in ('trade_binding', 'account_binding', 'paper_broker'))
            or profile.get('writes_enabled', False) is not False):
        raise ValueError('采集配对只允许全推与只读历史查询')
    return frozenset(symbols)


def collection_profile(base, symbols=None):
    profile = {key: value for key, value in base.items()
               if key not in ('trade_binding', 'account_binding', 'paper_broker', 'interactive_user_sid', 'download_periods')}
    scope = ({key: list(items) for key, items in RULES.items()} if symbols is None
             else {'symbols': sorted(symbols)})
    profile.update(collection=scope, writes_enabled=False,
                   operations=sorted(OPERATIONS | {FACTORS} | ({'ListInstruments'} if symbols is None else set())),
                   agent_slots=8, agent_tick_ms=20, shm_poll_ms=2, max_quote_events=32768)
    collection_symbols(profile)
    return profile
