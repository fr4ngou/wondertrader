"""人民币现货限价仿真。调用方持有 trade_lock，命令、账本和回报共用一个事务。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re
import uuid

from account_ledger import AccountLedger, Lot, continuous, cumulative_fee, initial_mills, sell_fee_reserve
from proxy.paper_config import is_etf
from proxy.paper_ledger import ledger_state
from proxy.services import check
from shm.channel import SourceError

SHANGHAI = timezone(timedelta(hours=8))
OPEN = (2, 3)  # 已受理、部分成交。
MILL = Decimal(1000)  # 账本金钱和价格按千分之一元存储。


def yuan(mills):
    return format(Decimal(mills) / MILL, "f")


def supported(symbol):
    return is_etf(symbol) or bool(re.fullmatch(r"(?:60[0135][0-9]{3}\.SH|00[0123][0-9]{3}\.SZ)", symbol))


def available_depth(levels, previous):
    """同一价位已消耗的展示量只随新增深度恢复；重复报价和重启不会重复使用。"""
    depth = {}
    for level in levels:
        price = Decimal(str(level.price))
        if (
            not price.is_finite()
            or not 0 < price <= 1000000
            or price * MILL != (price * MILL).to_integral_value()
        ):
            return None
        price = int(price * MILL)
        if price in depth or level.quantity <= 0:
            return None
        shown, left = previous.get(str(price), (0, 0))
        depth[price] = [level.quantity, min(level.quantity, max(0, left + level.quantity - shown))]
    return depth


class PaperBroker:
    def __init__(self, db, profile, append):
        self.db = db
        self.generation, self.config = ledger_state(db, profile["paper_broker"])
        self.append = append  # 写入同一 SQLite 事务内的可重放事件。
        self.coverage = profile["calendar_coverage"]
        self.last_tick = {}  # 仅保存当前订阅的时序水位。
        self.closures = profile["calendar_weekday_closures"]
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS paper_cash(id INTEGER PRIMARY KEY CHECK(id=1), balance INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS paper_positions(symbol TEXT PRIMARY KEY, qty INTEGER NOT NULL,
                today INTEGER NOT NULL, day INTEGER NOT NULL, mark INTEGER NOT NULL, marked_at INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS paper_costs(symbol TEXT PRIMARY KEY, lots TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS paper_orders(id TEXT PRIMARY KEY, broker TEXT NOT NULL UNIQUE, label TEXT NOT NULL, symbol TEXT NOT NULL,
                day INTEGER NOT NULL, created INTEGER NOT NULL, side INTEGER NOT NULL, price INTEGER NOT NULL,
                qty INTEGER NOT NULL, filled INTEGER NOT NULL DEFAULT 0, gross INTEGER NOT NULL DEFAULT 0,
                fee INTEGER NOT NULL DEFAULT 0, status INTEGER NOT NULL DEFAULT 2);
            CREATE INDEX IF NOT EXISTS paper_open ON paper_orders(status,symbol);
            CREATE TABLE IF NOT EXISTS paper_fills(day INTEGER NOT NULL, payload TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS paper_fill_day ON paper_fills(day);
            CREATE TABLE IF NOT EXISTS paper_book(symbol TEXT PRIMARY KEY, stamp INTEGER NOT NULL, depth TEXT NOT NULL);
        """)
        self.db.execute(
            "INSERT OR IGNORE INTO paper_cash VALUES(1,?)",
            (initial_mills(self.config["initial_cash"]),),
        )

    def day(self, stamp):
        local = datetime.fromtimestamp(stamp / 1000, SHANGHAI)
        date = local.date()
        while True:
            day = int(date.strftime("%Y%m%d"))
            for exchange in ("SH", "SZ"):
                first, last = self.coverage[exchange]
                check(first <= day <= last, "FAILED_PRECONDITION")
            if date.weekday() < 5 and all(day not in self.closures[ex] for ex in ("SH", "SZ")):
                return day, local
            date -= timedelta(days=1)

    def fees(self, gross, symbol, side):
        return cumulative_fee(gross, self.config, taxable=side == 2 and not is_etf(symbol))

    def ledger(self, symbol=None):
        book = AccountLedger(initial_mills(self.config["initial_cash"]), self.balance())
        rows = self.db.execute(
            "SELECT p.*, c.lots FROM paper_positions p LEFT JOIN paper_costs c USING(symbol) "
            "WHERE p.qty>0" + (" AND p.symbol=?" if symbol else ""), (symbol,) if symbol else (),
        )
        for row in rows:
            if row["lots"] is None:
                # 升级前只有数量，保留原来的日切信息，不能用市价推算历史成本。
                lots = [Lot(day, qty, None) for day, qty in
                        ((0, row["qty"]-row["today"]), (row["day"], row["today"])) if qty]
            else:
                lots = [Lot(*entry) for entry in json.loads(row["lots"])]
            if sum(lot.quantity for lot in lots) != row["qty"]:
                raise ValueError("仿真持仓批次与余额不符")
            book.positions[row["symbol"]] = lots
        return book

    def open_orders(self):
        return self.db.execute("SELECT * FROM paper_orders WHERE status IN (2,3) ORDER BY rowid").fetchall()

    def frozen_cash(self):
        total = 0
        for order in self.open_orders():
            if order["side"] == 2:
                total += self.sell_fee_reserve(
                    order["price"], order["symbol"], order["gross"], order["fee"]
                )
            else:
                left = (order["qty"] - order["filled"]) * order["price"]
                total += AccountLedger.reserve(1, order["price"], order["qty"] - order["filled"],
                                               self.fees(order["gross"] + left, order["symbol"], 1) - order["fee"])
        return total

    def sell_fee_reserve(self, price, symbol, cumulative, charged):
        return sell_fee_reserve(price, cumulative, charged, self.config, taxable=not is_etf(symbol))

    def position(self, symbol, day):
        frozen = self.db.execute(
            "SELECT coalesce(sum(qty-filled),0) FROM paper_orders "
            "WHERE symbol=? AND side=2 AND status IN (2,3)",
            (symbol,),
        ).fetchone()[0]
        book = self.ledger(symbol)
        result = dict(instrument={"stock_code": symbol},
                      **book.position(symbol, day, symbol in self.config["t0_etfs"], frozen))
        mark_row = self.db.execute(
            "SELECT mark FROM paper_positions WHERE symbol=? AND qty>0",
            (symbol,),
        ).fetchone()
        if mark_row is not None and result["quantity"] > 0:
            mv_mills = result["quantity"] * mark_row["mark"]
            result["market_value"] = yuan(mv_mills)
            lots = book.positions.get(symbol, ())
            if lots and all(lot.cost is not None for lot in lots):
                cost_mills = sum(lot.cost for lot in lots)
                avg = format(Decimal(cost_mills) / (MILL * result["quantity"]), ".8f")
                result["average_price"] = avg
                result["open_price"] = avg
                profit = yuan(mv_mills - cost_mills)
                result["position_profit"] = profit
                result["float_profit"] = profit
        return result

    def balance(self):
        return self.db.execute("SELECT balance FROM paper_cash").fetchone()[0]

    @staticmethod
    def order_view(row):
        data = dict(
            instrument={"stock_code": row["symbol"]},
            broker_order_id=row["broker"],
            side=row["side"],
            ordered_quantity=row["qty"],
            filled_quantity=row["filled"],
            status=row["status"],
            limit_price=yuan(row["price"]),
            created_at_ms=row["created"],
        )
        if row["filled"]:
            data["average_fill_price"] = format(Decimal(row["gross"]) / (MILL * row["filled"]), ".8f")
        return data

    def order(self, ident):
        return self.db.execute("SELECT * FROM paper_orders WHERE id=?", (ident,)).fetchone()

    def emit(self, row, stamp, **report):
        self.append(
            dict(
                trading_day=row["day"],
                command_id=row["id"],
                client_order_id=row["label"],
                source_time_ms=stamp,
                **report,
            )
        )

    def cancel(self, row, stamp, reason=""):
        self.db.execute("UPDATE paper_orders SET status=6 WHERE id=?", (row["id"],))
        update = dict(self.order_view(row), status=6)
        if reason:
            update["status_message"] = reason
        self.emit(row, stamp, order=update)

    def expire(self, stamp):
        local = datetime.fromtimestamp(stamp / 1000, SHANGHAI)
        date = int(local.strftime("%Y%m%d"))
        for row in self.db.execute(
            "SELECT * FROM paper_orders WHERE status IN (2,3) AND (day<? OR (day=? AND ? >=15))",
            (date, date, local.hour),
        ).fetchall():
            self.cancel(row, stamp, "当日委托到期")

    def dispatch(self, command, stamp):
        if command["operation"] == "order.cancel":
            row = self.order(command["original_command_id"])
            check(row and row["broker"] == command["broker_order_id"], "FAILED_PRECONDITION")
            if row["status"] in OPEN:
                self.cancel(row, stamp)
                return True
            return False
        symbol = command["symbol"]
        day, local = self.day(stamp)
        check(day == int(local.strftime("%Y%m%d")) and continuous(local), "FAILED_PRECONDITION")
        check(supported(symbol))
        side = 1 if command["side"] == "buy" else 2
        quantity = command["quantity"]
        amount = Decimal(command["limit_price"]) * MILL
        check(0 < amount <= 10**9 and amount == amount.to_integral_value())
        price = int(amount)
        check((is_etf(symbol) or price % 10 == 0) and quantity * price <= 10**15)
        if side == 1:
            check(quantity % 100 == 0)
            gross = quantity * price
            check(
                gross + self.fees(gross, symbol, 1) <= self.balance() - self.frozen_cash(),
                "FAILED_PRECONDITION",
            )
        else:
            check(
                self.sell_fee_reserve(price, symbol, 0, 0) <= self.balance() - self.frozen_cash(),
                "FAILED_PRECONDITION",
            )
            available = self.position(symbol, day)["sellable_quantity"]
            check(
                quantity <= available and (quantity % 100 == 0 or quantity == available),
                "FAILED_PRECONDITION",
            )
        ident = command["command_id"]
        self.db.execute(
            "INSERT INTO paper_orders(id,broker,label,symbol,day,created,side,price,qty) VALUES(?,?,?,?,?,?,?,?,?)",
            (ident, uuid.uuid4().hex, command["entrust_id"], symbol, day, stamp, side, price, quantity),
        )
        row = self.order(ident)
        self.emit(row, stamp, order=self.order_view(row))
        return None

    def fill(self, row, quantity, price, stamp):
        symbol, side, day = row["symbol"], row["side"], row["day"]
        volume = row["filled"] + quantity
        value = quantity * price
        gross = row["gross"] + value
        fee = self.fees(gross, symbol, side)
        book = self.ledger(symbol)
        book.apply_fill(symbol, day, side, quantity, price, fee - row["fee"],
                        t0=symbol in self.config["t0_etfs"])
        self.db.execute("UPDATE paper_cash SET balance=?", (book.cash,))
        lots = [(lot.day, lot.quantity, lot.cost) for lot in book.positions.get(symbol, [])]
        self.db.execute("INSERT OR REPLACE INTO paper_costs VALUES(?,?)", (symbol, json.dumps(lots)))
        self.db.execute(
            "UPDATE paper_orders SET filled=?,gross=?,fee=?,status=? WHERE id=?",
            (volume, gross, fee, 4 if volume == row["qty"] else 3, row["id"]),
        )
        new = sum(qty for _, qty, _ in lots)
        today = sum(qty for opened, qty, _ in lots if opened == day)
        self.db.execute(
            "INSERT OR REPLACE INTO paper_positions VALUES(?,?,?,?,?,?)",
            (symbol, new, today, day, price, stamp),
        )
        fill = dict(
            broker_order_id=row["broker"],
            instrument={"stock_code": symbol},
            execution_id=str(uuid.uuid4()),
            side=side,
            quantity=quantity,
            price=yuan(price),
            executed_at_ms=stamp,
        )
        self.db.execute("INSERT INTO paper_fills VALUES(?,?)", (day, json.dumps(fill)))
        self.emit(row, stamp, fill=fill)
        self.emit(row, stamp, order=self.order_view(self.order(row["id"])))

    def tick(self, tick, now):
        symbol, stamp = tick.instrument.stock_code, tick.time_ms
        if not 0 <= now - stamp <= 10000:
            return
        day, local = self.day(stamp)
        if day != tick.trading_day or day != int(local.strftime("%Y%m%d")) or not continuous(local):
            return
        old = self.db.execute("SELECT * FROM paper_book WHERE symbol=?", (symbol,)).fetchone()
        if stamp <= max(self.last_tick.get(symbol, 0), old["stamp"] if old else 0):
            return
        prior = json.loads(old["depth"]) if old and self.day(old["stamp"])[0] == day else {}
        book = {}
        for side, field in ((1, "asks"), (2, "bids")):
            previous = prior.get(str(side), {})
            depth = available_depth(getattr(tick, field).levels, previous) if tick.HasField(field) else None
            if depth is None:
                # 缺字段或坏档位不能证明此前的挂量已撤走，继续保留该侧的消耗记录。
                book[str(side)] = previous
                continue
            book[str(side)] = depth
            priority = "DESC" if side == 1 else "ASC"
            orders = self.db.execute(
                "SELECT * FROM paper_orders WHERE status IN (2,3) AND symbol=? AND side=? "
                f"AND day=? AND created<? ORDER BY price {priority},rowid",
                (symbol, side, day, stamp),
            ).fetchall()
            for row in orders:
                for price in sorted(depth, reverse=side == 2):
                    if (side == 1 and price > row["price"]) or (side == 2 and price < row["price"]):
                        break
                    quantity = min(depth[price][1], row["qty"] - row["filled"])
                    if quantity:
                        self.fill(row, quantity, price, stamp)
                        depth[price][1] -= quantity
                        row = self.order(row["id"])
                    if row["status"] == 4:
                        break
        # 持久化已消耗的深度，纯行情更新只推进内存水位。
        consumed = {
            side: {str(p): v for p, v in levels.items() if v[0] != v[1]} for side, levels in book.items()
        }
        consumed = {s: v for s, v in consumed.items() if v}
        if prior != consumed:
            self.db.execute(
                "INSERT OR REPLACE INTO paper_book VALUES(?,?,?)", (symbol, stamp, json.dumps(consumed))
            )
        self.last_tick[symbol] = stamp

    def marks(self):
        return {
            row["symbol"]: (row["qty"], row["mark"], row["marked_at"])
            for row in self.db.execute("SELECT symbol,qty,mark,marked_at FROM paper_positions WHERE qty>0")
        }

    @staticmethod
    def mark_account(data, marks, ticks):
        row = data["rows"][0]
        change = Decimal(0)
        for tick in ticks:
            symbol = tick["instrument"]["stock_code"]
            if symbol not in marks:
                continue
            price = Decimal(str(tick.get("last", 0)))
            quantity, mark, marked_at = marks[symbol]
            if (
                price.is_finite()
                and price > 0
                and marked_at <= tick.get("time_ms", 0) <= data["observed_at_ms"]
            ):
                marks.pop(symbol)
                change += quantity * (price - Decimal(mark) / MILL)
        for key in ("total_assets", "market_value", "position_profit", "float_profit"):
            if key in row:
                row[key] = format(Decimal(row[key]) + change, "f")

    @staticmethod
    def mark_positions(data, marks, ticks):
        by_symbol = {r["instrument"]["stock_code"]: r for r in data["rows"]}
        for tick in ticks:
            symbol = tick["instrument"]["stock_code"]
            if symbol not in marks:
                continue
            price = Decimal(str(tick.get("last", 0)))
            quantity, mark, marked_at = marks[symbol]
            if (
                price.is_finite()
                and price > 0
                and marked_at <= tick.get("time_ms", 0) <= data["observed_at_ms"]
            ):
                marks.pop(symbol)
                target = by_symbol.get(symbol)
                if target is None:
                    continue
                delta = quantity * (price - Decimal(mark) / MILL)
                for key in ("market_value", "position_profit", "float_profit"):
                    if key in target:
                        target[key] = format(Decimal(target[key]) + delta, "f")

    def query(self, op, stamp):
        day, _ = self.day(stamp)
        if op == "ListOrders":
            rows = [
                self.order_view(r)
                for r in self.db.execute("SELECT * FROM paper_orders WHERE day=? ORDER BY rowid", (day,))
            ]
        elif op == "ListFills":
            rows = [
                json.loads(r[0])
                for r in self.db.execute(
                    "SELECT payload FROM paper_fills WHERE day=? ORDER BY rowid", (day,)
                )
            ]
        elif op == "ListPositions":
            rows = [
                self.position(r[0], day)
                for r in self.db.execute("SELECT symbol FROM paper_positions WHERE qty>0 ORDER BY symbol")
            ]
        elif op == "GetAccount":
            frozen = self.frozen_cash()
            book = self.ledger()
            totals = book.valuation({s: mark for s, (_, mark, _) in self.marks().items()})
            row = dict(
                total_assets=yuan(totals["equity"]),
                available_cash=yuan(book.available(frozen)),
                frozen_cash=yuan(frozen),
                market_value=yuan(totals["market_value"]),
                currency_source=2,
            )
            if totals["unrealized"] is not None:
                profit = yuan(totals["unrealized"])
                row["position_profit"] = profit
                row["float_profit"] = profit
            rows = [row]
        else:
            raise SourceError("UNIMPLEMENTED")
        return dict(rows=rows, trading_day=day, observed_at_ms=stamp)
