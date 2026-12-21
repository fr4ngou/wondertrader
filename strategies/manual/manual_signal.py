"""单信号槽。仅接收外部已确认的限价单，交易计划和成交仍由分账通道持有。"""
from hashlib import sha256
import json
import re
from pathlib import Path
from time import time_ns
from uuid import UUID

from account_allocation import mills
from host.process_identity import atomic_write_json


class ManualStrategy:
    def __init__(self, name, instruments, signal_path, result_path, lot):
        self._name = name
        self.signal = Path(signal_path)
        self.result = Path(result_path)
        if not (self.signal.is_absolute() and self.result.is_absolute()) or self.signal.resolve() == self.result.resolve():
            raise ValueError("信号和回执须配置不同的绝对路径")
        self.last = None

    def name(self):
        return self._name

    def bind_host(self, host):
        self.host = host

    def on_idle(self):
        if not getattr(self, "host", None) or not self.host.execution_enabled():
            return
        try:
            with self.signal.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                self._warn("信号超过 4096 字节，忽略且保留上一条回执")
                return
            fingerprint = sha256(raw).hexdigest()
            if self.last == fingerprint:
                return
            # 非原子写入时跳过空文件及半截 JSON，不覆盖上一条有效回执。
            signal = json.loads(raw)
            if not isinstance(signal, dict) or not isinstance(signal.get("id"), str):
                return
            key = str(UUID(signal["id"]))
            previous = {}
            if self.result.exists():
                previous = json.loads(self.result.read_bytes())
                if not isinstance(previous, dict) or not all(
                    isinstance(previous.get(field), str) and previous[field] for field in ("digest", "state", "id")
                ):
                    raise ValueError("回执内容异常")
        except FileNotFoundError:
            return
        except (OSError, ValueError, RecursionError) as exc:
            self._warn(exc)
            return

        receipt = dict(id=key, digest=fingerprint)
        try:
            cancel = signal.get("side") == "cancel"
            required = {"id", "account", "side", "expires_ms"}
            if not cancel:
                required.update(("symbol", "quantity", "price"))
            if not required <= signal.keys() or signal.keys() - required - {"note", "comment", "reason"}:
                raise ValueError("信号字段缺失或包含未知指令")
            if signal["account"] != self.host.account_id:
                raise ValueError("账户或路由不符")
            status = self.host.status(key)
            if status and (not cancel or status["state"] in ("cancel_pending", "filled", "unfilled", "partial_closed")):
                receipt.update(status)
            elif previous.get("digest") == fingerprint and previous.get("state") != "retrying":
                # 已消费的撤单只更新原单状态，不因撤单号被核销而重发。
                if cancel and status and previous["state"] != "rejected":
                    receipt.update(status)
                else:
                    receipt = previous
            else:
                expiry = signal["expires_ms"]
                if type(expiry) is not int or expiry <= time_ns() // 1000000:
                    raise ValueError("指令已过期或时间无效")
                if cancel:
                    receipt.update(self.host.cancel(key, expiry))
                else:
                    qty = signal["quantity"]
                    if not re.fullmatch(r"[0-9]{1,9}(?:[.][0-9]{1,3})?", str(signal["price"])):
                        raise ValueError("限价精度最多三位小数")
                    price = mills(signal["price"])
                    receipt.update(self.host.place(key, signal["symbol"], signal["side"], qty, price, expiry))
        except (ValueError, TypeError, ArithmeticError) as error:
            receipt.update(state="rejected", reason=str(error))
        except Exception:
            # 只有宿主确认的瞬时故障才允许重试，未知异常不得自行补发。
            try:
                receipt.update(self.host.status(key) or dict(state="unknown", reason="结果待核对，禁止重复发送"))
            except Exception:
                receipt.update(state="unknown", reason="结果待核对，禁止重复发送")
        if receipt != previous:
            try:
                atomic_write_json(self.result, receipt)
            except OSError as exc:
                self._warn(exc)
                return
        if receipt["state"] in {"filled", "unfilled", "partial_closed", "rejected"}:
            self.last = fingerprint

    def _warn(self, exc):
        reason = exc if isinstance(exc, str) else type(exc).__name__
        if getattr(self, "_last_warning", None) != reason:
            print("手动信号或回执无法读写", reason, flush=True)
            self._last_warning = reason
