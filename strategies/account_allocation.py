"""CTA 成员分账。一个库对应一个账户，调用方持有交易写入权并负责 RPC。"""

from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
import re
import sqlite3
from uuid import uuid4

from account_ledger import AccountLedger, Lot, initial_mills, natural


def encode(value):
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        allow_nan=False,
    )


def persistent_identity(identity):
    if not isinstance(identity, dict):
        return None
    return {k: v for k, v in identity.items() if k != "route_epoch"}


def mills(value):
    amount = Decimal(str(value)) * 1000
    if not amount.is_finite() or amount < 0:
        raise ValueError("价格或金额精度超出厘")
    rounded = amount.to_integral_value(rounding=ROUND_HALF_UP)
    if abs(amount - rounded) > Decimal("1e-3"):
        raise ValueError("价格或金额精度超出厘")
    return natural(int(rounded))


def split(amount, quantities):
    """以实际成交份额分摊费用，最大余数相同则按登记顺序。"""
    total = sum(quantities)
    parts = [amount * q // total for q in quantities]
    for i in sorted(range(len(parts)), key=lambda i: -(amount * quantities[i] % total))[
        : amount - sum(parts)
    ]:
        parts[i] += 1
    return parts


def restore(data):
    record = json.loads(data)
    record["positions"] = {
        s: [Lot(**lot) for lot in lots] for s, lots in record["positions"].items()
    }
    return AccountLedger(**record)


def affordable_buy(budget, price, wanted, symbol, fee_fn, *, lot=100, extra_reserve=0):
    """按整单累计费用与按笔额外保守预留，计算最大可买整手股数。"""
    natural(price, 1)
    natural(lot, 1)
    natural(wanted)
    natural(extra_reserve)
    if budget is None or budget <= extra_reserve or wanted < lot:
        return 0
    usable = budget - extra_reserve
    lo, hi = 0, min(wanted // lot, usable // (price * lot))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        qty = mid * lot
        if AccountLedger.reserve(1, price, qty, fee_fn(price * qty, symbol, 1)) <= usable:
            lo = mid
        else:
            hi = mid - 1
    return lo * lot


class Allocation:
    def __init__(self, path, identity, fee, t0=(), *, threaded=False, sell_reserve=None):
        self.fee = fee  # (累计成交额, 证券, 方向) -> 整单费用
        self._sell_reserve = sell_reserve
        self.t0 = frozenset(t0)
        self.db = sqlite3.connect(
            path, isolation_level=None, check_same_thread=not threaded
        )
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS account(id INTEGER PRIMARY KEY CHECK(id=1), identity TEXT NOT NULL,
                unallocated INTEGER NOT NULL, cursor BLOB, route_epoch INTEGER);
            CREATE TABLE IF NOT EXISTS opening(id INTEGER PRIMARY KEY CHECK(id=1), day INTEGER,
                stamp INTEGER, plan TEXT NOT NULL, marks TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS members(id TEXT PRIMARY KEY, book TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS plans(command TEXT PRIMARY KEY, decision TEXT UNIQUE NOT NULL,
                request TEXT NOT NULL, symbol TEXT NOT NULL, day INTEGER NOT NULL, side INTEGER NOT NULL,
                price INTEGER NOT NULL, original TEXT NOT NULL, parts TEXT NOT NULL, gross INTEGER NOT NULL DEFAULT 0,
                terminal INTEGER, closed INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS dispatch(command TEXT PRIMARY KEY, owner TEXT NOT NULL,
                expires INTEGER NOT NULL, attempted INTEGER NOT NULL DEFAULT 0,
                broker TEXT, accepted INTEGER, cancel_id TEXT, cancel_expires INTEGER);
            CREATE TABLE IF NOT EXISTS opened(member TEXT, symbol TEXT, stamp INTEGER NOT NULL,
                PRIMARY KEY(member, symbol));
            CREATE TABLE IF NOT EXISTS fills(event TEXT PRIMARY KEY, fact TEXT NOT NULL, allocations TEXT NOT NULL);
        """)
        normalized = persistent_identity(identity)
        self.live = (normalized or {}).get("active_trade_route") == "qmt_counter"
        self.identity = encode(normalized) if normalized else ""
        try:
            if not normalized:
                raise ValueError("账户身份与已有账本不符")
            with self.transaction():
                columns = {row[1] for row in self.db.execute("PRAGMA table_info(account)")}
                if "route_epoch" not in columns:
                    self.db.execute("ALTER TABLE account ADD COLUMN route_epoch INTEGER")
                # 保留已消费的手动撤单信号，即使回执文件丢失也不能自动重撤。
                if not any(r[1] == "cancel_signal_expiry" for r in self.db.execute("PRAGMA table_info(dispatch)")):
                    self.db.execute("ALTER TABLE dispatch ADD COLUMN cancel_signal_expiry INTEGER")
                row = self.account()
                if row and row["route_epoch"] is None:
                    # 旧库以 identity 保存代次。迁移只能使用原值，不能用本次启动代次猜测。
                    epoch = json.loads(row["identity"]).get("route_epoch")
                    if type(epoch) is int and 0 < epoch < 2**63:
                        self.db.execute("UPDATE account SET route_epoch=? WHERE id=1", (epoch,))
        except BaseException:
            self.close()
            raise

    def close(self):
        self.db.close()

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.account()
            if row and encode(persistent_identity(json.loads(row["identity"]))) != self.identity:
                raise ValueError("账户身份与已有账本不符")
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def account(self):
        return self.db.execute("SELECT * FROM account").fetchone()

    def books(self):
        return {
            name: restore(data)
            for name, data in self.db.execute(
                "SELECT id,book FROM members ORDER BY rowid"
            )
        }

    def preview(self, seeds, available):
        account = self.account()
        books = self.books()
        if not seeds or any(not isinstance(k, str) or not k.strip() for k in seeds):
            raise ValueError("请填写成员编号和初始资金")
        new = {}
        for name, amount in seeds.items():
            if name in books:
                if books[name].initial != initial_mills(amount):
                    raise ValueError("已有成员不能修改初始资金")
            else:
                new[name] = AccountLedger.open(amount)
        needed = sum(book.initial for book in new.values())
        if available is None:
            if not (self.live and account and not new):
                raise ValueError("账户可用资金未知")
            free = 0
        else:
            free = natural(available)
            if account:
                # 留存只允许按原额度分配，先保证现有全部成员的现金有柜台资金覆盖。
                surplus = max(0, free - sum(book.cash for book in books.values()))
                free = min(account["unallocated"], surplus)
        return dict(required=needed, available=free, new=list(new))

    def can_resume(self, check, route_epoch):
        account = self.account()
        return bool(self.live and account and account["route_epoch"] == route_epoch and not check["new"])

    def inventory(self, snapshot, seeds, request):
        """仅首次建账可划分存量，接管范围为本次组内成员的标的并集。"""
        universe = set()
        for code in request["instruments"]:
            if not re.fullmatch(r"(SSE|SZSE)\.(ETF|STK)\.[0-9]{6}", code):
                raise ValueError("持仓接管仅支持沪深股票和 ETF")
            market, _, number = code.split(".")
            universe.add(number + {"SSE": ".SH", "SZSE": ".SZ"}[market])
        if not universe:
            raise ValueError("缺少成员交易标的")
        choices = request.get("quantities", {})
        if not choices.keys() <= seeds.keys() or any(
            not row.keys() <= universe for row in choices.values()
        ):
            raise ValueError("接管成员或证券超出策略范围")
        if self.account():
            if choices or request.get("baseline"):
                raise ValueError("已有分账，不能重新接管持仓")
            for name, book in self.books().items():
                if name in seeds and not book.positions.keys() <= universe:
                    raise ValueError("成员已有持仓超出本次策略范围")
            return {}
        return self.opening_inventory(snapshot, seeds, request, universe, self.t0, self.live)

    @staticmethod
    def opening_inventory(snapshot, seeds, request, universe, t0, live):
        """预览与首次建账共用同一账户快照和成员顺序，预览无需打开账本。"""
        choices = request.get("quantities", {})
        if snapshot["working"] or snapshot["frozen"]:
            raise ValueError("存在未结委托或冻结")
        baseline = sha256(
            encode([snapshot, list(seeds), sorted(universe)]).encode()
        ).hexdigest()
        if request.get("baseline") != baseline and (choices or request.get("baseline")):
            raise ValueError("账户基线变化，请重新预览")
        rows = []
        for symbol in sorted(universe | snapshot["positions"].keys()):
            total = snapshot["positions"].get(symbol, 0)
            free = snapshot["sellable"][symbol] if total else 0
            if not 0 <= free <= total or symbol in t0 and free != total:
                raise ValueError("账户可卖量异常")
            prior = snapshot.get("yesterday", {}).get(symbol, free)
            # 实盘昨仓是昨日收盘快照。无冻结时以当前可卖量划分 T+1，T+0 全量可卖。
            if live:
                prior = free
            if not 0 <= prior <= total or symbol not in t0 and prior != free:
                raise ValueError("昨仓与可卖数量不符")
            remaining, available = total, free
            parts = []
            if symbol in universe:
                for member in seeds:
                    qty = natural(choices.get(member, {}).get(symbol, 0))
                    if qty > remaining:
                        raise ValueError(f"{symbol} 接管合计超过账户持仓")
                    sellable = min(qty, available)
                    carried = min(qty, prior)
                    parts.append(
                        dict(
                            member=member,
                            quantity=qty,
                            sellable=sellable,
                            yesterday=carried,
                        )
                    )
                    prior -= carried
                    remaining -= qty
                    available -= sellable
            rows.append(
                dict(
                    symbol=symbol,
                    quantity=total,
                    sellable=free,
                    remaining=remaining,
                    remaining_sellable=available,
                    parts=parts,
                )
            )
        return dict(baseline=baseline, holdings=rows)

    def _adopt(self, plan, day, stamp, marks):
        books = self.books()
        for row in plan["holdings"]:
            symbol = row["symbol"]
            for part in row["parts"]:
                quantity = part["quantity"]
                if not quantity:
                    continue
                name, carried = part["member"], part["yesterday"]
                book = books[name]
                price = natural(marks.get(symbol), 1)
                book.opening_value += price * quantity
                book.positions[symbol] = [
                    Lot(d, q, q * price)
                    for d, q in ((0, carried), (day, quantity - carried))
                    if q
                ]
                self.db.execute(
                    "INSERT INTO opened VALUES(?,?,?)",
                    (name, symbol, natural(stamp, 1)),
                )
                self.db.execute(
                    "UPDATE members SET book=? WHERE id=?", (encode(asdict(book)), name)
                )
        self.db.execute(
            "INSERT INTO opening VALUES(1,?,?,?,?)",
            (day, stamp, encode(plan), encode(marks)),
        )

    def start(
        self,
        seeds,
        observe,
        *,
        inventory=None,
        baseline=None,
        cursor=None,
        reset_cursor=False,
        route_epoch=None,
        stamp=None,
        marks=None,
    ):
        """成员、留存、回报游标与期初估值一次提交。"""
        with self.transaction():
            snapshot = observe()
            if encode(persistent_identity(snapshot["identity"])) != self.identity:
                raise ValueError("资金观测与账户身份不符")
            cash = snapshot["available"]
            check = self.preview(seeds, cash)
            if check["required"] > check["available"]:
                raise ValueError(
                    f"可分配金额不足，差额 {Decimal(check['required'] - check['available']) / 1000} 元"
                )
            plan = self.inventory(snapshot, seeds, inventory) if inventory else {}
            if plan.get("baseline") != baseline:
                raise ValueError("建账时账户基线变化，请重新预览")
            resume = not reset_cursor and not plan and self.can_resume(check, route_epoch)
            if not self.account():
                self.db.execute(
                    "INSERT INTO account(id,identity,unallocated,cursor,route_epoch) VALUES(1,?,?,?,?)",
                    (self.identity, cash, cursor, route_epoch),
                )
            elif reset_cursor:
                self.db.execute(
                    "UPDATE account SET identity=?,cursor=?,route_epoch=? WHERE id=1",
                    (self.identity, cursor, route_epoch),
                )
            else:
                self.db.execute(
                    "UPDATE account SET identity=?,route_epoch=coalesce(route_epoch,?) WHERE id=1",
                    (self.identity, route_epoch),
                )
            for name in check["new"]:
                self.db.execute(
                    "INSERT INTO members VALUES(?,?)",
                    (name, encode(asdict(AccountLedger.open(seeds[name])))),
                )
            self.db.execute(
                "UPDATE account SET unallocated=unallocated-?", (check["required"],)
            )
            if plan:
                self._adopt(plan, snapshot["day"], stamp, marks or {})
            restriction = self.reconcile(snapshot, allow_reduce_only=resume)
            if restriction:
                check["restriction"] = restriction
            return check

    def reconcile(self, snapshot, *, allow_reduce_only=False):
        restriction, _, _ = self._resources(snapshot, allow_reduce_only)
        return restriction

    def _resources(self, snapshot, allow_reduce_only):
        if encode(persistent_identity(snapshot["identity"])) != self.identity:
            raise ValueError("账户身份变化")
        pending = self.pending()
        if not pending and (snapshot["working"] or snapshot["frozen"] != 0):
            raise ValueError("未结委托须先核对")
        positions, sellable = {}, {}
        opening = self.db.execute("SELECT day,plan FROM opening").fetchone()
        if opening:
            if snapshot["day"] < opening["day"]:
                raise ValueError("交易日早于建账日")
            for row in json.loads(opening["plan"])["holdings"]:
                if row["remaining"]:
                    positions[row["symbol"]] = row["remaining"]
                    sellable[row["symbol"]] = (
                        row["remaining_sellable"]
                        if snapshot["day"] == opening["day"]
                        else row["remaining"]
                    )
        account = self.account()
        # 实盘留存隔离于成员账本，费用差异不能反向改写成员现金。
        cash = 0 if self.live else (account["unallocated"] if account else snapshot["available"])
        for book in self.books().values():
            cash += book.cash
            for symbol, lots in book.positions.items():
                positions[symbol] = positions.get(symbol, 0) + sum(
                    lot.quantity for lot in lots
                )
                available = book.position(symbol, snapshot["day"], symbol in self.t0)[
                    "sellable_quantity"
                ]
                sellable[symbol] = sellable.get(symbol, 0) + available
        if positions != snapshot["positions"]:
            raise ValueError("账户资金或持仓不符，请核对")
        available = snapshot["available"]
        free = dict(snapshot["sellable"])
        if free.keys() - positions.keys():
            raise ValueError("账户可卖持仓不符，请核对")
        member_cash = cash
        if pending:
            available, cash = self._working_resources(snapshot, pending, cash, sellable, free)
            # 持仓与委托分次读取，冻结生效或释放时只允许卖出双方都确认的份额。
            for symbol in free:
                free[symbol] = max(0, min(free[symbol], sellable.get(symbol, 0)))
        elif any(free.get(s, 0) != q for s, q in sellable.items()):
            raise ValueError("账户可卖持仓不符，请核对")
        if available is None:
            restriction = "cash_unknown"
        elif self.live:
            # 已核实挂单归属后，柜台多冻的费用仍在户内，只用于核对偿付能力。
            covered = available >= cash or (
                bool(pending) and snapshot["available"] + snapshot["frozen"] >= member_cash
            )
            restriction = None if covered else "cash_mismatch"
        else:
            restriction = "cash_mismatch" if available != cash else None
        if restriction and not allow_reduce_only:
            raise ValueError("账户资金或持仓不符，请核对")
        return restriction, None if available is None else min(available, cash), free

    def _working_resources(self, snapshot, pending, cash, sellable, free):
        # 柜台可用量已扣除可见挂单。未投影的 SDK 收据另扣本地预留，账本余额再设一道上限。
        by_broker = {p["broker"]: p for p in pending if p["broker"]}
        if len(by_broker) != sum(bool(p["broker"]) for p in pending):
            raise ValueError("在途计划的券商委托号重复")
        visible = set()
        for order in snapshot["order_rows"]:
            broker = order["broker_order_id"]
            plan = by_broker.get(broker)
            if not plan and order["status"] in (4, 6, 7):
                continue
            if not plan or broker in visible:
                raise ValueError("发现未归属或重复的在途委托")
            ordered = sum(q for _, q in json.loads(plan["original"]))
            remaining = sum(q for _, q in json.loads(plan["parts"]))
            if (order["status"] in (4, 6, 7) or order["symbol"] != plan["symbol"]
                    or order["side"] != plan["side"] or order["ordered_quantity"] != ordered
                    or order["filled_quantity"] != ordered - remaining):
                raise ValueError("柜台委托进度与账本不符")
            visible.add(broker)
        available = snapshot["available"]
        for p in pending:
            if (p["day"] != snapshot["day"] or p["terminal"] is not None
                    or (not p["broker"] and p["attempted"] != 2)):
                raise ValueError("未结委托须先核对")
            symbol = p["symbol"]
            qty = sum(q for _, q in json.loads(p["parts"]))
            if not qty:
                continue  # 逐笔已全部入账，仍等委托终态，不再预留。
            reserve = self.cash_reserve(p["side"], p["price"], qty, symbol, p["gross"], member=False)
            cash -= reserve
            if p["side"] == 2:
                sellable[symbol] = sellable.get(symbol, 0) - qty
            if p["broker"] not in visible:
                if available is not None:
                    available -= reserve
                if p["side"] == 2:
                    free[symbol] = free.get(symbol, 0) - qty
        return available, cash

    def decision_status(self, decision, member):
        """从同一份订单计划读取本成员的实际成交量，终态未追平时仍视为待核对。"""
        row = self.db.execute(
            "SELECT original,parts,closed,terminal,attempted,broker,cancel_id FROM plans "
            "LEFT JOIN dispatch USING(command) WHERE decision=?", (decision,)
        ).fetchone()
        if row is None:
            return None
        total = dict(json.loads(row["original"]))[member]
        filled = total - dict(json.loads(row["parts"]))[member]
        if row["closed"]:
            state = "filled" if total == filled else "partial_closed" if filled else "unfilled"
        elif row["terminal"] is not None:
            state = "reconciling"
        else:
            if row["cancel_id"]:
                state = "cancel_pending"
            elif row["attempted"] == 1 and not row["broker"] and not filled:
                state = "unknown"
            else:
                state = "partial" if filled else "pending"
        return dict(state=state, filled=filled, quantity=total)

    def pending(self):
        return self.db.execute(
            "SELECT plans.*,broker,attempted FROM plans LEFT JOIN dispatch USING(command) "
            "WHERE closed=0 ORDER BY plans.rowid"
        ).fetchall()

    def has_pending(self, *, members=None, symbol=None):
        return any((symbol is None or p["symbol"] == symbol) and
                   (members is None or any(name in members for name, _ in json.loads(p["original"])))
                   for p in self.pending())

    def cash_reserve(self, side, price, quantity, symbol, gross=0, *, member=True):
        if side == 2 and self._sell_reserve is not None:
            return self._sell_reserve(price, symbol, gross, member=member)
        future = gross + price * (quantity if side == 1 else 1)
        fee = self.fee(future, symbol, side) - self.fee(gross, symbol, side)
        return AccountLedger.reserve(side, price, quantity, fee)

    def reserves(self):
        cash, quantities = {}, {}
        for plan in self.pending():
            symbol, side, price = plan["symbol"], plan["side"], plan["price"]
            for name, remaining in json.loads(plan["parts"]):
                if not remaining:
                    continue
                # 尚未成交的成员也可能独自承担首笔最低佣金。只冻结，不重复扣费。
                cash[name] = cash.get(name, 0) + self.cash_reserve(
                    side, price, remaining, symbol, plan["gross"]
                )
                if side == 2:
                    quantities[name, symbol] = (
                        quantities.get((name, symbol), 0) + remaining
                    )
        return cash, quantities

    def view(self, name, day, marks):
        with self.transaction():
            book = self.books()[name]
            cash, held = self.reserves()
            frozen = cash.get(name, 0)
            return dict(
                opened=dict(self.db.execute("SELECT symbol,stamp FROM opened WHERE member=?", (name,))),
                initial=book.initial,
                cash=book.cash,
                frozen=frozen,
                available=book.available(frozen),
                positions={
                    s: book.position(s, day, s in self.t0, held.get((name, s), 0))
                    for s in book.positions
                },
                **book.valuation(marks),
            )

    def executable_targets(
        self,
        symbol,
        day,
        price,
        targets,
        snapshot,
        *,
        lot=100,
        extra_reserve=0,
        partial_buy=True,
    ):
        """将成员期望仓位转换为满足申报单位、整户零股清算与费用约束的可执行目标。"""
        natural(price, 1)
        natural(day, 1)
        natural(lot, 1)
        natural(extra_reserve)
        frozen_cash, held_qty = self.reserves()
        restriction, available, free = self._resources(snapshot, True)
        if day != snapshot["day"]:
            raise ValueError("交易日不符")
        books = self.books()
        if not targets.keys() <= books.keys():
            raise ValueError("未知成员")
        intents = []
        directions = set()
        skipped = []
        for name, book in books.items():
            if name not in targets:
                continue
            pos = book.position(symbol, day, symbol in self.t0, held_qty.get((name, symbol), 0))
            current = pos["quantity"]
            delta = natural(targets[name]) - current
            if not delta:
                continue
            direction = 1 if delta > 0 else 2
            if restriction and direction == 1:
                skipped.append((name, restriction))
                continue
            directions.add(direction)
            intents.append((name, book, current, pos["sellable_quantity"], delta))
        if len(directions) > 1:
            return {}, [(symbol, "direction_conflict")]
        if not intents:
            return {}, skipped
        side = next(iter(directions))
        if any(p["symbol"] == symbol and p["side"] != side for p in self.pending()):
            return {}, [(symbol, "opposite_pending_order")]
        adjusted = {}
        if side == 1:
            if available is None:
                return {}, [(symbol, "cash_unknown")]
            total = 0
            for name, book, current, _, delta in intents:
                rounded = (delta // lot) * lot
                if not rounded or (not partial_buy and rounded != delta):
                    skipped.append((name, "lot_round"))
                    continue
                qty = affordable_buy(
                    book.available(frozen_cash.get(name, 0)), price, rounded, symbol, self.fee,
                    lot=lot, extra_reserve=extra_reserve,
                )
                if not partial_buy and qty < rounded:
                    qty = 0
                while qty > 0 and AccountLedger.reserve(
                    1, price, total + qty, self.fee(price * (total + qty), symbol, 1)
                ) > available:
                    qty = qty - lot if partial_buy else 0
                if not qty:
                    skipped.append((name, "insufficient_cash"))
                    continue
                adjusted[name] = current + qty
                total += qty
            return adjusted, skipped

        account_sellable = free.get(symbol, 0)
        candidates = []
        for name, book, current, sellable, delta in intents:
            wanted = min(-delta, sellable)
            if not wanted:
                skipped.append((name, "insufficient_sellable"))
                continue
            if self.cash_reserve(2, price, wanted, symbol) > book.available(frozen_cash.get(name, 0)):
                skipped.append((name, "insufficient_cash"))
                continue
            round_qty = (wanted // lot) * lot
            full_qty = wanted if wanted == sellable else round_qty
            if not full_qty:
                skipped.append((name, "lot_round"))
                continue
            candidates.append((name, current, full_qty, round_qty))
        if not candidates:
            return {}, skipped
        base = sum(item[3] for item in candidates)
        if base > account_sellable:
            return {}, [*skipped, (symbol, "insufficient_sellable")]
        # 成员零股只允许随其全部可卖量申报。先保留整手，再找可合并的零股组合。
        # 同一数量优先选登记在前的成员，重算同一目标时分配顺序不变。
        combinations = {0: ()}
        for i, (_, _, full_qty, round_qty) in enumerate(candidates):
            remainder = full_qty - round_qty
            if not remainder:
                continue
            for previous, members in tuple(combinations.items()):
                combined = previous + remainder
                if base + combined > account_sellable:
                    continue
                choice = (*members, i)
                if combined not in combinations or choice < combinations[combined]:
                    combinations[combined] = choice
        extra = max(qty for qty in combinations if qty % lot == 0 or base + qty == account_sellable)
        with_remainder = set(combinations[extra])
        selected = []
        for i, (name, current, full_qty, round_qty) in enumerate(candidates):
            qty = full_qty if i in with_remainder else round_qty
            if not qty:
                skipped.append((name, "odd_lot_blocked"))
                continue
            selected.append((name, current, qty))
        total = sum(qty for _, _, qty in selected)
        if not total:
            return {}, skipped
        if total > account_sellable or (total % lot and total != account_sellable):
            return {}, [*skipped, (symbol, "insufficient_sellable")]
        reserve = self.cash_reserve(2, price, total, symbol, member=False)
        if reserve and (available is None or reserve > available):
            return {}, [*skipped, (symbol, "insufficient_cash")]
        for name, current, qty in selected:
            adjusted[name] = current - qty
        return adjusted, skipped

    def prepare(self, decision, symbol, day, price, targets, observe, *, dispatch=None, raw_targets=None):
        """按最新快照及在途预留生成新命令，重放旧决策不会重复提交。"""
        natural(price, 1)
        natural(day, 1)
        if not decision or not symbol or not targets:
            raise ValueError("缺少决策标识、证券或目标")
        request = encode([symbol, day, price, targets if raw_targets is None else raw_targets])
        with self.transaction():
            prior = self.db.execute(
                "SELECT request FROM plans WHERE decision=?", (decision,)
            ).fetchone()
            if prior:
                if request != prior["request"]:
                    raise ValueError("同一决策内容冲突")
                return None
            snapshot = observe()
            frozen_cash, held_qty = self.reserves()
            restriction, available, free = self._resources(snapshot, True)
            if day != snapshot["day"]:
                raise ValueError("交易日不符")
            books = self.books()
            if not targets.keys() <= books.keys():
                raise ValueError("未知成员")
            parts = []
            side = None
            for name, book in books.items():
                if name not in targets:
                    continue
                position = book.position(symbol, day, symbol in self.t0, held_qty.get((name, symbol), 0))
                delta = natural(targets[name]) - position["quantity"]
                if not delta:
                    continue
                direction = 1 if delta > 0 else 2
                if restriction and direction == 1:
                    continue
                if side and side != direction:
                    raise ValueError("成员方向冲突，禁止自成交")
                side = direction
                qty = abs(delta)
                if side == 2 and qty > position["sellable_quantity"]:
                    raise ValueError("成员可卖持仓不足")
                if qty % 100 and (side == 1 or qty != position["sellable_quantity"]):
                    raise ValueError("委托数量不符合申报单位")
                if self.cash_reserve(side, price, qty, symbol) > book.available(frozen_cash.get(name, 0)):
                    raise ValueError("成员资金不足")
                parts.append([name, qty])
            if not parts:
                return None
            if any(p["symbol"] == symbol and p["side"] != side for p in self.pending()):
                raise ValueError("同标的存在反向在途委托，禁止自成交风险")
            total = sum(q for _, q in parts)
            if side == 2:
                sellable = free.get(symbol, 0)
                if total > sellable or total % 100 and total != sellable:
                    raise ValueError("账户可卖量或零股申报不符")
            reserve = self.cash_reserve(side, price, total, symbol, member=False)
            if reserve and (available is None or reserve > available):
                raise ValueError("账户可用资金不足")
            command = str(uuid4())
            self.db.execute(
                "INSERT INTO plans(command,decision,request,symbol,day,side,price,original,parts) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    command,
                    decision,
                    request,
                    symbol,
                    day,
                    side,
                    price,
                    encode(parts),
                    encode(parts),
                ),
            )
            if dispatch is not None:
                owner, expires = dispatch
                self.db.execute("INSERT INTO dispatch(command,owner,expires) VALUES(?,?,?)",
                                (command, owner, natural(expires, 1)))
            return dict(
                command_id=command,
                symbol=symbol,
                side=side,
                quantity=total,
                price=price,
            )

    def accepted(self, command, day, order, cursor):
        with self.transaction():
            row = self.db.execute("SELECT * FROM plans WHERE command=?", (command,)).fetchone()
            if (not row or row["day"] != day or row["symbol"] != order.instrument.stock_code
                    or row["side"] != order.side or not order.broker_order_id or order.created_at_ms <= 0
                    or order.ordered_quantity != sum(q for _, q in json.loads(row["original"]))):
                raise ValueError("委托受理信息与计划不符")
            prior = self.db.execute("SELECT broker,accepted FROM dispatch WHERE command=?", (command,)).fetchone()
            if prior and prior["broker"]:
                if tuple(prior) != (order.broker_order_id, order.created_at_ms):
                    raise ValueError("委托受理身份变化")
                self.db.execute("UPDATE account SET cursor=?", (cursor,))
                return
            if row["closed"]:
                raise ValueError("委托受理信息与计划不符")
            self.db.execute("UPDATE dispatch SET broker=?,accepted=? WHERE command=?",
                            (order.broker_order_id, order.created_at_ms, command))
            self.db.execute("UPDATE account SET cursor=?", (cursor,))

    def apply(
        self,
        command,
        day,
        symbol,
        side,
        *,
        execution=None,
        quantity=0,
        price=0,
        terminal=None,
        cursor=None,
        executed_ms=None,
        actual_fee=None,
    ):
        """处理逐笔成交或确认终态，累计成交量只用于核对。"""
        with self.transaction():
            plan = self.db.execute(
                "SELECT * FROM plans WHERE command=?", (command,)
            ).fetchone()
            if not plan or (plan["day"], plan["symbol"], plan["side"]) != (
                day,
                symbol,
                side,
            ):
                raise ValueError("委托归属不符")
            if (execution is None) == (terminal is None):
                raise ValueError("需要逐笔成交或委托终态")
            parts = json.loads(plan["parts"])
            gross = plan["gross"]
            final = plan["terminal"]
            if execution is not None:
                natural(quantity, 1)
                natural(price, 1)
                if not execution or (
                    price > plan["price"] if side == 1 else price < plan["price"]
                ):
                    raise ValueError("成交标识或价格无效")
                event = encode([day, symbol.rsplit(".", 1)[-1], execution])
                facts = [command, quantity, price]
                if self.live:
                    # 实盘费用也是成交事实。缺失时连同游标一起回滚，绝不套用预估费率。
                    facts.append(natural(actual_fee))
                fact = encode(facts)
                old = self.db.execute(
                    "SELECT fact FROM fills WHERE event=?", (event,)
                ).fetchone()
                if old:
                    if old[0] != fact:
                        raise ValueError("成交编号冲突")
                    return
                if side == 1:
                    natural(executed_ms, 1)
                if plan["closed"]:
                    raise ValueError("终态后出现未知成交")
                left = quantity
                taken = []
                for part in parts:
                    used = min(left, part[1])
                    if used:
                        taken.append((part[0], used))
                        part[1] -= used
                        left -= used
                if left:
                    raise ValueError("成交超过委托数量")
                new_gross = gross + price * quantity
                if not self.live:
                    actual_fee = self.fee(new_gross, symbol, side) - self.fee(gross, symbol, side)
                fees = split(actual_fee, [q for _, q in taken])
                gross = new_gross
                books = self.books()
                allocations = []
                for (name, qty), fee in zip(taken, fees):
                    book = books[name]
                    book.apply_fill(
                        symbol, day, side, qty, price, fee, t0=symbol in self.t0
                    )
                    if side == 1:
                        self.db.execute(
                            "INSERT OR IGNORE INTO opened VALUES(?,?,?)",
                            (name, symbol, executed_ms),
                        )
                    elif symbol not in book.positions:
                        self.db.execute(
                            "DELETE FROM opened WHERE member=? AND symbol=?",
                            (name, symbol),
                        )
                    self.db.execute(
                        "UPDATE members SET book=? WHERE id=?",
                        (encode(asdict(book)), name),
                    )
                    allocations.append([name, qty, fee])
                self.db.execute(
                    "INSERT INTO fills VALUES(?,?,?)",
                    (event, fact, encode(allocations)),
                )
            else:
                natural(terminal)
                if final is not None and final != terminal:
                    raise ValueError("委托终态冲突")
                final = terminal
            remaining = sum(q for _, q in parts)
            filled = sum(q for _, q in json.loads(plan["original"])) - remaining
            if final is not None and not filled <= final <= filled + remaining:
                raise ValueError("累计数量与逐笔成交冲突")
            self.db.execute(
                "UPDATE plans SET parts=?,gross=?,terminal=?,closed=? WHERE command=?",
                (encode(parts), gross, final, int(final == filled), command),
            )
            if cursor is not None:
                self.db.execute("UPDATE account SET cursor=?", (cursor,))


def _open_readonly_ledger(path):
    from pathlib import Path

    resolved = Path(path).resolve(strict=True)
    db = sqlite3.connect(
        resolved.as_uri() + "?mode=ro",
        uri=True,
        timeout=0.5,
        isolation_level=None,
    )
    db.row_factory = sqlite3.Row
    return db


def _order_state_from_row(row, total, filled):
    if row["closed"]:
        return "filled" if total == filled else "partial_closed" if filled else "unfilled"
    if row["terminal"] is not None:
        return "reconciling"
    if row["cancel_id"]:
        return "cancel_pending"
    if row["attempted"] == 1 and not row["broker"] and not filled:
        return "unknown"
    return "partial" if filled else "pending"


def _reserve_for_read(side, price, remaining, symbol, gross, fee_fn, sell_reserve):
    if side == 2 and sell_reserve is not None:
        return sell_reserve(price, symbol, gross, member=True)
    if fee_fn is None:
        return AccountLedger.reserve(side, price, remaining, 0)
    future = gross + price * (remaining if side == 1 else 1)
    fee = fee_fn(future, symbol, side) - fee_fn(gross, symbol, side)
    return AccountLedger.reserve(side, price, remaining, max(0, fee))


def ledger_member_ids(path) -> list[str]:
    """只读返回账本内全部成员编号（按登记顺序）。"""
    db = _open_readonly_ledger(path)
    try:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='members'"
        ).fetchone():
            return []
        return [row["id"] for row in db.execute("SELECT id FROM members ORDER BY rowid")]
    finally:
        db.close()


def ledger_has_members(path, member_ids) -> bool:
    """只读检查账本是否包含指定成员集合中的任一成员。"""
    wanted = {m for m in member_ids if isinstance(m, str) and m}
    if not wanted:
        return False
    db = _open_readonly_ledger(path)
    try:
        if not db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='members'"
        ).fetchone():
            return False
        placeholders = ",".join("?" for _ in wanted)
        return (
            db.execute(
                f"SELECT 1 FROM members WHERE id IN ({placeholders}) LIMIT 1",
                tuple(wanted),
            ).fetchone()
            is not None
        )
    finally:
        db.close()


def ledger_symbols(path, member_ids=None) -> tuple[set[str], int | None]:
    """只读提取账本（或指定成员）涉及的全部证券代码及最早交易日 YYYYMMDD。"""
    wanted = None if member_ids is None else {m for m in member_ids if isinstance(m, str) and m}
    if wanted is not None and not wanted:
        return set(), None
    db = _open_readonly_ledger(path)
    try:
        db.execute("BEGIN DEFERRED")
        try:
            tables = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            if "members" not in tables or "account" not in tables:
                return set(), None
            symbols: set[str] = set()
            first_day: int | None = None

            def note_day(day):
                nonlocal first_day
                if type(day) is int and day > 0:
                    first_day = day if first_day is None else min(first_day, day)

            matched_members: set[str] = set()
            for row in db.execute("SELECT id, book FROM members ORDER BY rowid"):
                mid = row["id"]
                if wanted is not None and mid not in wanted:
                    continue
                matched_members.add(mid)
                book = restore(row["book"])
                symbols.update(book.positions.keys())
                for lots in book.positions.values():
                    for lot in lots:
                        if lot.day > 0:
                            note_day(lot.day)

            if not matched_members:
                return set(), None

            if "opening" in tables:
                opening = db.execute("SELECT day, plan FROM opening WHERE id=1").fetchone()
                if opening:
                    plan_obj = json.loads(opening["plan"])
                    used = False
                    for holding in plan_obj.get("holdings", ()):
                        if any(
                            p.get("member") in matched_members and p.get("quantity", 0) > 0
                            for p in holding.get("parts", ())
                        ):
                            symbols.add(holding["symbol"])
                            used = True
                    if used:
                        note_day(opening["day"])

            if "plans" in tables:
                for row in db.execute("SELECT symbol, day, original FROM plans ORDER BY rowid"):
                    if any(name in matched_members for name, _ in json.loads(row["original"])):
                        symbols.add(row["symbol"])
                        note_day(row["day"])

            if "fills" in tables:
                for row in db.execute("SELECT event, allocations FROM fills ORDER BY rowid"):
                    if any(name in matched_members for name, _, _ in json.loads(row["allocations"])):
                        event = json.loads(row["event"])
                        if event and type(event[0]) is int:
                            note_day(event[0])

            return symbols, first_day
        finally:
            db.execute("COMMIT")
    finally:
        db.close()


def read_allocation_ledger(
    path,
    *,
    trading_day=None,
    marks=None,
    daily_closes=None,
    trading_days=None,
    t0=(),
    fee_fn=None,
    sell_reserve=None,
    member_ids=None,
) -> dict:
    """只读读取分账账本的持仓、委托、全量成交与日级收益回放（全部金额/价格为整数厘）。"""
    t0_set = frozenset(t0)
    marks_map = {k: int(v) for k, v in (marks or {}).items() if type(v) is int and v > 0}
    closes_map = {
        sym: {int(d): int(p) for d, p in day_map.items() if type(d) is int and type(p) is int and p > 0}
        for sym, day_map in (daily_closes or {}).items()
    }
    wanted = None if member_ids is None else {m for m in member_ids if isinstance(m, str) and m}

    db = _open_readonly_ledger(path)
    try:
        db.execute("BEGIN DEFERRED")
        try:
            tables = {
                row[0]
                for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "account" not in tables or "members" not in tables:
                return dict(available=False, live=False, unallocated=0, members=[])
            acct = db.execute("SELECT identity, unallocated FROM account WHERE id=1").fetchone()
            if acct is None:
                return dict(available=False, live=False, unallocated=0, members=[])
            identity = persistent_identity(json.loads(acct["identity"])) or {}
            live = identity.get("active_trade_route") == "qmt_counter"

            opening_row = (
                db.execute("SELECT day, stamp, plan, marks FROM opening WHERE id=1").fetchone()
                if "opening" in tables
                else None
            )
            opening_day = opening_row["day"] if opening_row else None
            opening_plan = json.loads(opening_row["plan"]) if opening_row else None
            opening_marks = json.loads(opening_row["marks"]) if opening_row else {}

            raw_members = [
                (row["id"], restore(row["book"]))
                for row in db.execute("SELECT id, book FROM members ORDER BY rowid")
                if wanted is None or row["id"] in wanted
            ]
            member_set = {mid for mid, _ in raw_members}

            plans_by_cmd = {}
            plan_rows = []
            if "plans" in tables:
                has_dispatch = "dispatch" in tables
                sql = (
                    "SELECT plans.rowid AS seq, plans.*, dispatch.broker, dispatch.attempted, "
                    "dispatch.accepted, dispatch.cancel_id "
                    "FROM plans LEFT JOIN dispatch USING(command) ORDER BY plans.rowid"
                    if has_dispatch
                    else "SELECT rowid AS seq, *, NULL AS broker, 0 AS attempted, "
                    "NULL AS accepted, NULL AS cancel_id FROM plans ORDER BY rowid"
                )
                for row in db.execute(sql):
                    plan_rows.append(row)
                    plans_by_cmd[row["command"]] = row

            fill_rows = (
                list(db.execute("SELECT rowid AS seq, event, fact, allocations FROM fills ORDER BY rowid"))
                if "fills" in tables
                else []
            )

            opened_by_member = {mid: {} for mid, _ in raw_members}
            if "opened" in tables:
                for row in db.execute("SELECT member, symbol, stamp FROM opened"):
                    if row["member"] in opened_by_member:
                        opened_by_member[row["member"]][row["symbol"]] = row["stamp"]

            # 计算基准评估日：保证不早于账本内任意持仓批次/委托/成交日
            max_day = opening_day or 0
            for _, book in raw_members:
                for lots in book.positions.values():
                    for lot in lots:
                        if lot.day > max_day:
                            max_day = lot.day
            for prow in plan_rows:
                if prow["day"] > max_day:
                    max_day = prow["day"]
            parsed_fills = []
            for frow in fill_rows:
                event = json.loads(frow["event"])
                fact = json.loads(frow["fact"])
                allocs = json.loads(frow["allocations"])
                fday = event[0] if event and type(event[0]) is int else 0
                if fday > max_day:
                    max_day = fday
                parsed_fills.append((frow["seq"], fday, event, fact, allocs))
            eval_day = max(trading_day or 0, max_day) if (trading_day or max_day) else None

            # 汇总每个成员的在途预留与委托记录
            frozen_cash = {mid: 0 for mid in member_set}
            frozen_sell = {}
            onroad_buy = {}
            orders_by_member = {mid: [] for mid in member_set}
            for prow in plan_rows:
                orig_map = dict(json.loads(prow["original"]))
                parts_map = dict(json.loads(prow["parts"]))
                symbol = prow["symbol"]
                side = prow["side"]
                price = prow["price"]
                for name, orig_qty in orig_map.items():
                    if name not in member_set:
                        continue
                    rem_qty = parts_map.get(name, 0)
                    filled_qty = orig_qty - rem_qty
                    if not prow["closed"] and rem_qty > 0:
                        frozen_cash[name] += _reserve_for_read(
                            side, price, rem_qty, symbol, prow["gross"], fee_fn, sell_reserve
                        )
                        if side == 2:
                            frozen_sell[(name, symbol)] = frozen_sell.get((name, symbol), 0) + rem_qty
                        else:
                            onroad_buy[(name, symbol)] = onroad_buy.get((name, symbol), 0) + rem_qty
                    orders_by_member[name].append(
                        dict(
                            seq=prow["seq"],
                            command=prow["command"],
                            decision=prow["decision"],
                            symbol=symbol,
                            day=prow["day"],
                            side=side,
                            price=price,
                            quantity=orig_qty,
                            filled=filled_qty,
                            remaining=rem_qty,
                            state=_order_state_from_row(prow, orig_qty, filled_qty),
                            broker_order_id=prow["broker"],
                            accepted_ms=prow["accepted"],
                            terminal=prow["terminal"],
                            closed=bool(prow["closed"]),
                            cancel_requested=bool(prow["cancel_id"]),
                        )
                    )

            # 汇总每个成员的成交明细（按流水正序用于回放，输出倒序）
            fills_by_member = {mid: [] for mid in member_set}
            for seq, fday, event, fact, allocs in parsed_fills:
                cmd = fact[0]
                price = fact[2]
                order_fee = fact[3] if len(fact) > 3 else None
                prow = plans_by_cmd.get(cmd)
                symbol = prow["symbol"] if prow else ""
                side = prow["side"] if prow else 0
                decision = prow["decision"] if prow else ""
                exec_id = event[2] if len(event) > 2 else ""
                shared = len(allocs) > 1
                for name, qty, fee in allocs:
                    if name not in member_set:
                        continue
                    fills_by_member[name].append(
                        dict(
                            seq=seq,
                            event_id=exec_id,
                            day=fday,
                            command=cmd,
                            decision=decision,
                            symbol=symbol,
                            side=side,
                            quantity=qty,
                            price=price,
                            amount=price * qty,
                            fee=fee,
                            order_fee=order_fee,
                            shared=shared,
                        )
                    )

            calendar_set = {int(d) for d in (trading_days or ()) if type(d) is int and d > 0}
            member_results = []
            for name, book in raw_members:
                f_cash = frozen_cash.get(name, 0)
                positions = []
                total_cost = 0
                cost_complete = True
                for symbol in sorted(book.positions):
                    lots = book.positions[symbol]
                    pos_info = (
                        book.position(symbol, eval_day, symbol in t0_set, frozen_sell.get((name, symbol), 0))
                        if eval_day
                        else dict(
                            quantity=sum(lot.quantity for lot in lots),
                            yesterday_quantity=0,
                            sellable_quantity=0,
                            frozen_quantity=frozen_sell.get((name, symbol), 0),
                        )
                    )
                    lot_costs = [lot.cost for lot in lots]
                    sym_cost = None if None in lot_costs else sum(lot_costs)
                    if sym_cost is None:
                        cost_complete = False
                    else:
                        total_cost += sym_cost
                    mark = marks_map.get(symbol)
                    mv = mark * pos_info["quantity"] if mark is not None else None
                    fp = (mv - sym_cost) if (mv is not None and sym_cost is not None) else None
                    positions.append(
                        dict(
                            symbol=symbol,
                            quantity=pos_info["quantity"],
                            yesterday_quantity=pos_info["yesterday_quantity"],
                            sellable_quantity=pos_info["sellable_quantity"],
                            frozen_quantity=pos_info["frozen_quantity"],
                            onroad_buy_quantity=onroad_buy.get((name, symbol), 0),
                            total_cost=sym_cost,
                            mark_price=mark,
                            market_value=mv,
                            float_profit=fp,
                            opened_stamp=opened_by_member[name].get(symbol),
                        )
                    )

                marks_complete = all(sym in marks_map for sym in book.positions)
                if marks_complete:
                    val = book.valuation(marks_map)
                else:
                    val = dict(
                        market_value=None,
                        equity=None,
                        pnl=None,
                        unrealized=None,
                        realized=None,
                    )

                m_fills_asc = fills_by_member[name]
                fees_paid = sum(f["fee"] for f in m_fills_asc)

                # 按开账基线与成交流水正序回放日级曲线
                replay_book = AccountLedger(book.initial, book.initial)
                has_opening_for_member = False
                if opening_plan and opening_day:
                    for holding in opening_plan.get("holdings", ()):
                        sym = holding["symbol"]
                        for part in holding.get("parts", ()):
                            if part.get("member") != name or not part.get("quantity"):
                                continue
                            has_opening_for_member = True
                            qty = part["quantity"]
                            carried = part["yesterday"]
                            op_price = opening_marks.get(sym)
                            if type(op_price) is int and op_price > 0:
                                replay_book.opening_value += op_price * qty
                                replay_book.positions[sym] = [
                                    Lot(d, q, q * op_price)
                                    for d, q in ((0, carried), (opening_day, qty - carried))
                                    if q
                                ]

                fills_by_day: dict[int, list[dict]] = {}
                for f in m_fills_asc:
                    fills_by_day.setdefault(f["day"], []).append(f)

                member_first = min(
                    [
                        *(d for d in ([opening_day] if has_opening_for_member else []) if d),
                        *(d for d in fills_by_day if d),
                        *(lot.day for lots in book.positions.values() for lot in lots if lot.day > 0),
                        *([eval_day] if eval_day else []),
                    ],
                    default=eval_day,
                )

                curve_days = set(fills_by_day.keys())
                if has_opening_for_member and opening_day:
                    curve_days.add(opening_day)
                if eval_day:
                    curve_days.add(eval_day)
                for d in calendar_set:
                    if member_first and eval_day and member_first <= d <= eval_day:
                        curve_days.add(d)
                for day_map in closes_map.values():
                    for d in day_map:
                        if member_first and eval_day and member_first <= d <= eval_day:
                            curve_days.add(d)

                daily = []
                last_known_price = {
                    sym: int(p) for sym, p in opening_marks.items() if type(p) is int and p > 0
                }
                replay_failed = False
                for d in sorted(curve_days):
                    day_fills = fills_by_day.get(d, [])
                    buy_count = sell_count = 0
                    day_fees = day_turnover = 0
                    for f in day_fills:
                        try:
                            replay_book.apply_fill(
                                f["symbol"],
                                d,
                                f["side"],
                                f["quantity"],
                                f["price"],
                                f["fee"],
                                t0=f["symbol"] in t0_set,
                            )
                        except ValueError:
                            replay_failed = True
                            break
                        if f["side"] == 1:
                            buy_count += 1
                        elif f["side"] == 2:
                            sell_count += 1
                        day_fees += f["fee"]
                        day_turnover += f["amount"]
                    if replay_failed:
                        break

                    # 更新当日估值参考价
                    day_marks = {}
                    for sym in replay_book.positions:
                        close_px = closes_map.get(sym, {}).get(d)
                        if close_px is not None:
                            last_known_price[sym] = close_px
                        if d == eval_day and sym in marks_map:
                            day_marks[sym] = marks_map[sym]
                        elif close_px is not None:
                            day_marks[sym] = close_px
                        elif sym in last_known_price:
                            day_marks[sym] = last_known_price[sym]

                    complete = all(sym in day_marks for sym in replay_book.positions)
                    if complete:
                        dv = replay_book.valuation(day_marks)
                    else:
                        dv = dict(
                            market_value=None,
                            equity=None,
                            pnl=None,
                            unrealized=None,
                            realized=None,
                        )
                    daily.append(
                        dict(
                            day=d,
                            cash=replay_book.cash,
                            market_value=dv["market_value"],
                            equity=dv["equity"],
                            pnl=dv["pnl"],
                            unrealized=dv["unrealized"],
                            realized=dv["realized"],
                            valuation_complete=complete,
                            position_count=len(replay_book.positions),
                            buy_count=buy_count,
                            sell_count=sell_count,
                            fill_count=len(day_fills),
                            fees=day_fees,
                            turnover=day_turnover,
                        )
                    )

                replay_ok = (
                    not replay_failed
                    and replay_book.cash == book.cash
                    and replay_book.positions == book.positions
                )
                if not replay_ok:
                    today_fills = fills_by_day.get(eval_day, []) if eval_day else []
                    daily = (
                        [
                            dict(
                                day=eval_day,
                                cash=book.cash,
                                market_value=val["market_value"],
                                equity=val["equity"],
                                pnl=val["pnl"],
                                unrealized=val["unrealized"],
                                realized=val["realized"],
                                valuation_complete=marks_complete,
                                position_count=len(book.positions),
                                buy_count=sum(1 for f in today_fills if f["side"] == 1),
                                sell_count=sum(1 for f in today_fills if f["side"] == 2),
                                fill_count=len(today_fills),
                                fees=sum(f["fee"] for f in today_fills),
                                turnover=sum(f["amount"] for f in today_fills),
                            )
                        ]
                        if eval_day
                        else []
                    )

                member_results.append(
                    dict(
                        id=name,
                        initial=book.initial,
                        opening_value=book.opening_value,
                        cash=book.cash,
                        frozen_cash=f_cash,
                        available_cash=book.available(f_cash),
                        total_cost=total_cost if cost_complete else None,
                        market_value=val["market_value"],
                        equity=val["equity"],
                        pnl=val["pnl"],
                        unrealized=val["unrealized"],
                        realized=val["realized"],
                        fees_paid=fees_paid,
                        marks_complete=marks_complete,
                        curve_replayed=replay_ok,
                        positions=positions,
                        orders=list(reversed(orders_by_member[name])),
                        fills=list(reversed(m_fills_asc)),
                        daily=daily,
                        opened=opened_by_member[name],
                    )
                )

            return dict(
                available=True,
                live=live,
                trading_day=eval_day,
                opening_day=opening_day,
                unallocated=acct["unallocated"],
                members=member_results,
            )
        finally:
            db.execute("COMMIT")
    finally:
        db.close()
