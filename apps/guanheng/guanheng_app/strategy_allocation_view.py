"""策略分账只读视图编排层。仅经 account_allocation 只读接口与 QmtMarket 汇总展示 DTO。"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
import re
import sys
from time import monotonic

from .contracts.market import SHANGHAI_TIME_ZONE as SH

_REPO_ROOT = Path(__file__).resolve().parents[3]
_HEX64 = re.compile(r'^[0-9a-f]{64}$')


def _load_allocation_module():
    for rel in ('strategies', 'src/QmtAdapters'):
        target = str((_REPO_ROOT / rel).resolve())
        if target not in sys.path:
            sys.path.insert(0, target)
    import account_allocation  # type: ignore[import-not-found]
    return account_allocation


def _to_mills(price: float | None) -> int | None:
    if price is None or not isinstance(price, (int, float)):
        return None
    dec = Decimal(str(price))
    if not dec.is_finite() or dec <= 0:
        return None
    return int((dec * 1000).to_integral_value(rounding=ROUND_HALF_UP))


def _mills_str(value: int | None) -> str | None:
    if value is None:
        return None
    dec = (Decimal(value) / Decimal(1000)).normalize()
    if dec == 0:
        return '0'
    text = format(dec, 'f')
    return text


def _money_2dp(value: int | None) -> str | None:
    if value is None:
        return None
    dec = (Decimal(value) / Decimal(1000)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return format(dec, 'f')


def _price_str(value: Decimal | None, places: int) -> str | None:
    if value is None or not value.is_finite():
        return None
    quant = Decimal(1).scaleb(-places)
    return format(value.quantize(quant, rounding=ROUND_HALF_UP), 'f')


def _pct_str(numerator: int | None, denominator: int | None) -> str | None:
    if numerator is None or denominator is None or denominator <= 0:
        return None
    pct = (Decimal(numerator) * Decimal(100) / Decimal(denominator)).quantize(
        Decimal('0.01'), rounding=ROUND_HALF_UP
    )
    return format(pct, 'f')


def _day_iso(day: int | None) -> str | None:
    if not day or type(day) is not int:
        return None
    text = str(day)
    if len(text) != 8 or not text.isdigit():
        return None
    return f'{text[:4]}-{text[4:6]}-{text[6:8]}'


def _day_date(day: int | None) -> date | None:
    iso = _day_iso(day)
    if not iso:
        return None
    try:
        return date.fromisoformat(iso)
    except ValueError:
        return None


def _ms_iso(ms: int | None) -> str | None:
    if not ms or type(ms) is not int or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _candidate_ledgers(runs_root: Path | None) -> list[Path]:
    if runs_root is None:
        return []
    alloc_root = runs_root.parent / 'allocation'
    if not alloc_root.is_dir():
        return []
    results: list[Path] = []
    for entry in sorted(alloc_root.iterdir()):
        if not _HEX64.fullmatch(entry.name):
            continue
        ledger = entry / 'ledger.sqlite'
        if ledger.is_file():
            results.append(ledger)
    return results


def _group_prefixes(strategy_control, group_id: str) -> list[str]:
    prefixes: list[str] = []
    if group_id:
        prefixes.append(f'{group_id}/')
        groups = getattr(strategy_control, 'groups', None)
        if groups is not None:
            try:
                saved = groups.rows().get(group_id)
                uid = saved.get('uid') if isinstance(saved, dict) else None
                if isinstance(uid, str) and uid and f'{uid}/' not in prefixes:
                    prefixes.append(f'{uid}/')
            except Exception:
                pass
    return prefixes


def _match_members(
    all_ids: list[str],
    *,
    group_id: str,
    strategy_id: str,
    member_id: str,
    prefixes: list[str],
) -> list[str]:
    if not all_ids:
        return []
    if member_id:
        return [mid for mid in all_ids if mid == member_id]
    if prefixes:
        scoped = [mid for mid in all_ids if any(mid.startswith(p) for p in prefixes)]
        if scoped:
            return scoped
    if strategy_id:
        suffix = f'/{strategy_id}'
        matched = [mid for mid in all_ids if mid == strategy_id or mid.endswith(suffix)]
        if matched:
            return matched
    if not group_id and not strategy_id:
        return list(all_ids)
    return []


def _format_member(
    raw: dict,
    *,
    quotes: dict[str, dict],
    price_sources: dict[str, str],
    securities,
) -> dict:
    security_names: dict[str, str] = {}

    def note_name(symbol: str) -> str | None:
        if not symbol:
            return None
        if symbol not in security_names and securities is not None:
            name = securities.name(symbol)
            if name:
                security_names[symbol] = name
        return security_names.get(symbol)

    initial = raw['initial']
    opening_value = raw['opening_value']
    baseline_equity = initial + opening_value

    positions = []
    for pos in raw['positions']:
        sym = pos['symbol']
        qty = pos['quantity']
        total_cost = pos['total_cost']
        avg_cost_dec = (
            (Decimal(total_cost) / Decimal(1000) / Decimal(qty))
            if (total_cost is not None and qty > 0)
            else None
        )
        cost_pct = _pct_str(pos['float_profit'], total_cost) if (total_cost and total_cost > 0) else None
        quote = quotes.get(sym)
        positions.append(
            dict(
                symbol=sym,
                name=note_name(sym),
                quantity=qty,
                yesterday_quantity=pos['yesterday_quantity'],
                sellable_quantity=pos['sellable_quantity'],
                frozen_quantity=pos['frozen_quantity'],
                onroad_buy_quantity=pos['onroad_buy_quantity'],
                total_cost_cny=_money_2dp(total_cost),
                cost_price_cny=_price_str(avg_cost_dec, 4),
                exact_cost_price_cny=_price_str(avg_cost_dec, 6),
                last_price_cny=_mills_str(pos['mark_price']),
                price_source=price_sources.get(sym),
                price_observed_at=quote.get('observed_at') if quote else None,
                market_value_cny=_money_2dp(pos['market_value']),
                float_profit_cny=_money_2dp(pos['float_profit']),
                float_profit_pct=cost_pct,
                opened_at=_ms_iso(pos['opened_stamp']),
            )
        )

    orders = []
    for order in raw['orders']:
        sym = order['symbol']
        orders.append(
            dict(
                command=order['command'],
                decision=order['decision'],
                symbol=sym,
                name=note_name(sym),
                day=_day_iso(order['day']),
                side='buy' if order['side'] == 1 else 'sell' if order['side'] == 2 else 'unknown',
                price_cny=_mills_str(order['price']),
                quantity=order['quantity'],
                filled=order['filled'],
                remaining=order['remaining'],
                state=order['state'],
                broker_order_id=order['broker_order_id'],
                accepted_at=_ms_iso(order['accepted_ms']),
                closed=order['closed'],
                cancel_requested=order['cancel_requested'],
            )
        )

    fills = []
    for fill in raw['fills']:
        sym = fill['symbol']
        fills.append(
            dict(
                event_id=fill['event_id'],
                day=_day_iso(fill['day']),
                command=fill['command'],
                decision=fill['decision'],
                symbol=sym,
                name=note_name(sym),
                side='buy' if fill['side'] == 1 else 'sell' if fill['side'] == 2 else 'unknown',
                quantity=fill['quantity'],
                price_cny=_mills_str(fill['price']),
                amount_cny=_money_2dp(fill['amount']),
                fee_cny=_money_2dp(fill['fee']),
                order_fee_cny=_money_2dp(fill['order_fee']),
                shared=fill['shared'],
            )
        )

    daily = []
    for point in raw['daily']:
        daily.append(
            dict(
                date=_day_iso(point['day']),
                cash_cny=_money_2dp(point['cash']),
                market_value_cny=_money_2dp(point['market_value']),
                equity_cny=_money_2dp(point['equity']),
                pnl_cny=_money_2dp(point['pnl']),
                pnl_pct=_pct_str(point['pnl'], baseline_equity),
                unrealized_cny=_money_2dp(point['unrealized']),
                realized_cny=_money_2dp(point['realized']),
                valuation_complete=point['valuation_complete'],
                position_count=point['position_count'],
                buy_count=point['buy_count'],
                sell_count=point['sell_count'],
                fill_count=point['fill_count'],
                fees_cny=_money_2dp(point['fees']),
                turnover_cny=_money_2dp(point['turnover']),
            )
        )

    summary = dict(
        initial_cny=_money_2dp(initial),
        opening_value_cny=_money_2dp(opening_value),
        baseline_equity_cny=_money_2dp(baseline_equity),
        cash_cny=_money_2dp(raw['cash']),
        frozen_cash_cny=_money_2dp(raw['frozen_cash']),
        available_cash_cny=_money_2dp(raw['available_cash']),
        total_cost_cny=_money_2dp(raw['total_cost']),
        market_value_cny=_money_2dp(raw['market_value']),
        equity_cny=_money_2dp(raw['equity']),
        pnl_cny=_money_2dp(raw['pnl']),
        pnl_pct=_pct_str(raw['pnl'], baseline_equity),
        unrealized_cny=_money_2dp(raw['unrealized']),
        realized_cny=_money_2dp(raw['realized']),
        fees_paid_cny=_money_2dp(raw['fees_paid']),
        marks_complete=raw['marks_complete'],
        curve_replayed=raw['curve_replayed'],
    )

    return dict(
        id=raw['id'],
        summary=summary,
        positions=positions,
        orders=orders,
        fills=fills,
        daily=daily,
        security_names=security_names,
    )


def build_strategy_allocation_view(
    settings,
    strategy_control,
    qmt_market,
    securities,
    *,
    group_id: str = '',
    strategy_id: str = '',
    member_id: str = '',
    deadline: float | None = None,
) -> dict:
    """汇总当前策略/策略组在分账账本中的只读数据与实时估值。"""
    runs_root = getattr(strategy_control, 'runs_root', None)
    if runs_root is None and getattr(settings, 'runs_root', ''):
        runs_root = Path(settings.runs_root)
    ledgers = _candidate_ledgers(runs_root)
    if not ledgers:
        return dict(read_only=True, available=False, reason='尚未发现分账账本', members=[])

    alloc = _load_allocation_module()
    prefixes = _group_prefixes(strategy_control, group_id)

    chosen_ledger: Path | None = None
    matched_ids: list[str] = []
    for ledger in ledgers:
        try:
            all_ids = alloc.ledger_member_ids(ledger)
        except (OSError, ValueError):
            continue
        found = _match_members(
            all_ids,
            group_id=group_id,
            strategy_id=strategy_id,
            member_id=member_id,
            prefixes=prefixes,
        )
        if found:
            chosen_ledger = ledger
            matched_ids = found
            break

    if chosen_ledger is None or not matched_ids:
        return dict(
            read_only=True,
            available=False,
            reason='当前策略未在分账账本中登记',
            members=[],
        )

    symbols, first_day = alloc.ledger_symbols(chosen_ledger, member_ids=matched_ids)
    sorted_symbols = sorted(symbols)

    budget_end = deadline if deadline is not None else monotonic() + 8.0
    quotes: dict[str, dict] = {}
    daily_closes: dict[str, dict[int, int]] = {}
    trading_days: set[int] = set()
    quotes_available = False

    if qmt_market is not None and sorted_symbols:
        if monotonic() < budget_end:
            try:
                quotes = qmt_market.snapshots(sorted_symbols, budget_end)
                quotes_available = bool(quotes)
            except Exception:
                quotes = {}
        start_date = _day_date(first_day)
        if start_date is not None:
            for sym in sorted_symbols:
                if monotonic() >= budget_end:
                    break
                try:
                    bundle = qmt_market.chart(
                        sym, '1d', 250, None, budget_end, from_date=start_date
                    )
                except Exception:
                    continue
                if not getattr(bundle, 'data_available', False):
                    continue
                sym_map: dict[int, int] = {}
                for bar in bundle.candles:
                    d_num = int(bar.occurred_at.astimezone(SH).strftime('%Y%m%d'))
                    px = _to_mills(bar.close)
                    if px is not None:
                        sym_map[d_num] = px
                        trading_days.add(d_num)
                if sym_map:
                    daily_closes[sym] = sym_map

    marks: dict[str, int] = {}
    price_sources: dict[str, str] = {}
    quote_day = 0
    for sym in sorted_symbols:
        q = quotes.get(sym)
        if q:
            px = _to_mills(q.get('last_price'))
            if px is not None:
                marks[sym] = px
                price_sources[sym] = 'snapshot'
            qday = q.get('trading_day')
            if type(qday) is int and qday > quote_day:
                quote_day = qday
        if sym not in marks and sym in daily_closes:
            latest_day = max(daily_closes[sym])
            marks[sym] = daily_closes[sym][latest_day]
            price_sources[sym] = 'daily_close'

    cal_day = max(trading_days) if trading_days else 0
    trading_day = max(quote_day, cal_day) or None

    raw = alloc.read_allocation_ledger(
        chosen_ledger,
        trading_day=trading_day,
        marks=marks,
        daily_closes=daily_closes,
        trading_days=trading_days,
        member_ids=matched_ids,
    )
    if not raw.get('available'):
        return dict(
            read_only=True,
            available=False,
            reason='分账账本尚未完成开账',
            members=[],
        )

    formatted_members = [
        _format_member(
            m,
            quotes=quotes,
            price_sources=price_sources,
            securities=securities,
        )
        for m in raw['members']
    ]

    # 默认优先选中精确匹配 group_id/strategy_id 的成员，否则选第一个
    default_id = formatted_members[0]['id'] if formatted_members else None
    if member_id and any(m['id'] == member_id for m in formatted_members):
        default_id = member_id
    elif strategy_id:
        preferred = next(
            (m['id'] for m in formatted_members if m['id'] == strategy_id or m['id'].endswith(f'/{strategy_id}')),
            None,
        )
        if preferred:
            default_id = preferred

    all_names: dict[str, str] = {}
    for m in formatted_members:
        all_names.update(m['security_names'])

    return dict(
        read_only=True,
        available=True,
        live=raw['live'],
        trading_day=_day_iso(raw['trading_day']),
        opening_day=_day_iso(raw['opening_day']),
        quotes_available=quotes_available,
        selected_member=default_id,
        members=formatted_members,
        security_names=all_names,
    )
