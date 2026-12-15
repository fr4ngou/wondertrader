"""独立的同步 Python SDK。每个策略系统保存自己的身份、订阅意图与已消费游标。"""
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import threading
import uuid

import grpc
from cryptography import x509
from cryptography.x509.oid import NameOID
from qmt.proxy.v1 import accounts_pb2_grpc, history_pb2_grpc, market_pb2 as market, market_pb2_grpc
from qmt.proxy.v1 import orders_pb2_grpc, reference_pb2_grpc, reports_pb2_grpc


def symbols(codes, markets=None):
    if markets is not None:
        selected = sorted(set(markets))
        if codes is not None or not selected or not set(selected) <= {'SH', 'SZ'}:
            raise ValueError('specify instruments or markets (SH, SZ)')
        return json.dumps({'markets': selected}, separators=(',', ':'))
    if codes is None:
        raise ValueError('missing subscription scope')
    selected = sorted(set(codes))
    if not selected or not all(isinstance(code,str) and re.fullmatch(r'[0-9]{6}\.(SH|SZ)',code) for code in selected):
        raise ValueError('expected one or more full QMT stock codes')
    return json.dumps(selected,separators=(',',':'))


class Client:
    """应用负责处理一整帧。处理函数正常返回后，SDK 才保存游标，重连可能重复投递。"""

    def __init__(self, config_file):
        config = json.loads(Path(config_file).read_bytes())
        path = Path(config['client_id_file'])
        ident = path.read_text(encoding='ascii').strip()
        self.identity = str(uuid.UUID(ident))
        if self.identity != ident or uuid.UUID(ident).version != 4:
            raise ValueError('invalid persistent client identity')
        ca = Path(config['ca_file']).read_bytes()
        cert = Path(config['cert_file']).read_bytes()
        names = x509.load_pem_x509_certificate(cert).subject.get_attributes_for_oid(NameOID.COMMON_NAME)
        if len(names)!=1 or names[0].value != self.identity:
            raise ValueError('certificate not bound to local client identity')
        self.timeout = config['timeout_ms']/1000.
        if self.timeout <= 0:
            raise ValueError('timeout must be positive')
        creds = grpc.ssl_channel_credentials(ca,Path(config['key_file']).read_bytes(),cert)
        self.channel = grpc.secure_channel(config['endpoint'],creds)
        self.market = market_pb2_grpc.MarketDataServiceStub(self.channel)
        self.history = history_pb2_grpc.HistoryServiceStub(self.channel)
        self.reference = reference_pb2_grpc.ReferenceDataServiceStub(self.channel)
        self.orders = orders_pb2_grpc.OrderServiceStub(self.channel)
        self.accounts = accounts_pb2_grpc.AccountQueryServiceStub(self.channel)
        self.reports = reports_pb2_grpc.TradeReportServiceStub(self.channel)
        # 端点改名或证书重签时，同一个签发 CA 仍代表同一份配对。
        scope = hashlib.sha256(ca + ident.encode('ascii')).hexdigest()
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path.parent/('subscriptions-'+scope+'.sqlite3'),check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.execute('CREATE TABLE IF NOT EXISTS desired('
                        'id TEXT PRIMARY KEY, remote TEXT NOT NULL, revision INTEGER NOT NULL, '
                        'confirmed INTEGER NOT NULL, codes TEXT NOT NULL, closing INTEGER NOT NULL, cursor BLOB NOT NULL)')

    def close(self):
        self.channel.close()
        with self.lock:
            self.db.close()

    def intents(self):
        with self.lock:
            return [r[0] for r in self.db.execute('SELECT id FROM desired ORDER BY id')]

    def subscribe(self, instruments=None, *, markets=None):
        key = str(uuid.uuid4())
        with self.lock, self.db:
            self.db.execute("INSERT INTO desired VALUES(?,?,1,0,?,0,X'')",(key,key,symbols(instruments, markets)))
        self._apply(key)
        return key

    def _row(self, key):
        row = self.db.execute('SELECT * FROM desired WHERE id=?',(key,)).fetchone()
        if not row:
            raise KeyError('unknown local subscription')
        return row

    def _handle(self, row, revision=None):
        return market.Subscription(subscription_id=row['remote'],client_id=self.identity,
                                   revision=revision if revision is not None else row['revision'])

    def replace(self, key, instruments=None, *, markets=None):
        selected = symbols(instruments, markets)
        with self.lock:
            while True:
                row = self._row(key)
                if row['closing']:
                    raise RuntimeError('subscription closing')
                if row['codes'] == selected:
                    self._apply(key)
                    return
                if row['revision'] != row['confirmed']:
                    self._apply(key)
                    continue
                # 其他 SDK 实例可共用该意图库；仅在已登记的原版本上创建下一版。
                with self.db:
                    changed = self.db.execute("UPDATE desired SET revision=revision+1,codes=?,cursor=X'' "
                                              "WHERE id=? AND remote=? AND revision=? AND confirmed=? AND closing=0",
                                              (selected,key,row['remote'],row['revision'],row['revision'])).rowcount
                if changed:
                    self._apply(key)
                    return

    def _apply(self,key):
        with self.lock:
            row = self._row(key)
            if row['closing'] or row['revision'] == row['confirmed']:
                return
            request = market.SetSubscriptionRequest(subscription=self._handle(row))
            scope = json.loads(row['codes'])
            if isinstance(scope, dict):
                request.markets.extend(scope['markets'])
            else:
                for code in scope:
                    request.instruments.add(stock_code=code)
            result = self.market.SetSubscription(request,timeout=self.timeout)
            if result != request.subscription:
                raise RuntimeError('Proxy returned a different subscription handle')
            with self.db:
                self.db.execute('UPDATE desired SET confirmed=? WHERE id=? AND remote=? AND revision=?',
                                (result.revision,key,result.subscription_id,result.revision))

    def _renew(self, key, row):
        with self.lock, self.db:
            self.db.execute("UPDATE desired SET remote=?,revision=1,confirmed=0,cursor=X'' "
                            "WHERE id=? AND remote=? AND revision=? AND closing=0",
                            (str(uuid.uuid4()),key,row['remote'],row['revision']))

    def _close_one(self,key):
        with self.lock:
            row = self._row(key)
            if not row['closing']:
                raise RuntimeError('subscription still desired')
            try:
                self.market.CloseSubscription(self._handle(row),timeout=self.timeout)
            except grpc.RpcError as exc:
                if exc.code() == grpc.StatusCode.FAILED_PRECONDITION and 0 < row['confirmed'] < row['revision']:
                    self.market.CloseSubscription(self._handle(row,row['confirmed']),timeout=self.timeout)
                elif exc.code() != grpc.StatusCode.NOT_FOUND:
                    raise
            with self.db:
                self.db.execute('DELETE FROM desired WHERE id=? AND remote=? AND revision=? AND closing=1',
                                (key,row['remote'],row['revision']))

    def unsubscribe(self,key):
        with self.lock, self.db:
            self._row(key)
            self.db.execute('UPDATE desired SET closing=1 WHERE id=?',(key,))
        self._close_one(key)

    def unsubscribe_all(self):
        with self.lock, self.db:
            self.db.execute('UPDATE desired SET closing=1')
            to_close = self.intents()
        failure = None
        for key in to_close:
            try:
                self._close_one(key)
            except KeyError:
                continue  # 同一实例的另一调用者已经完成该关闭。
            except grpc.RpcError as exc:
                failure = failure or exc
        if failure is not None:
            raise failure

    def watch(self,key,consume,on_gap,stop):
        """持续读取一份逻辑订阅；on_gap(reason) 在新基线之前调用。stop 是线程 Event。"""
        delay = .25
        while not stop.is_set():
            with self.lock:
                try:
                    row = self._row(key)
                except KeyError:
                    return
            try:
                if row['closing']:
                    self._close_one(key)
                    return
                try:
                    self._apply(key)
                except grpc.RpcError as exc:
                    if exc.code() != grpc.StatusCode.FAILED_PRECONDITION or not row['confirmed']:
                        raise
                    # 未确认修订可能跨过 Proxy 重启；旧句柄的 NOT_FOUND 才证明必须重建。
                    probe = self.market.WatchTicks(market.WatchTicksRequest(
                        subscription=self._handle(row,row['confirmed'])),timeout=self.timeout)
                    try:
                        next(probe)
                    finally:
                        probe.cancel()
                    raise
                with self.lock:
                    row = self._row(key)
                request = market.WatchTicksRequest(subscription=self._handle(row),after_cursor=row['cursor'])
                stream = self.market.WatchTicks(request)
                try:
                    for frame in stream:
                        if stop.is_set():
                            return
                        with self.lock:
                            latest = self.db.execute('SELECT * FROM desired WHERE id=?',(key,)).fetchone()
                        if not latest or latest['closing']:
                            return
                        if latest['remote'] != row['remote'] or latest['revision'] != row['revision']:
                            break
                        delay = .25
                        if frame.WhichOneof('payload') == 'batch':
                            consume(frame.batch)
                            with self.lock, self.db:
                                self.db.execute('UPDATE desired SET cursor=? WHERE id=? AND remote=? AND revision=? AND closing=0',
                                                (frame.batch.cursor,key,row['remote'],row['revision']))
                finally:
                    stream.cancel()
            except grpc.RpcError as exc:
                code = exc.code()
                with self.lock:
                    latest = self.db.execute('SELECT * FROM desired WHERE id=?',(key,)).fetchone()
                if latest is None:
                    return
                if latest['closing'] and not row['closing']:
                    continue
                if latest['remote'] != row['remote'] or latest['revision'] != row['revision']:
                    continue
                if row['closing'] and code not in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                    raise
                if code == grpc.StatusCode.OUT_OF_RANGE:
                    on_gap('cursor_expired')
                    with self.lock, self.db:
                        self.db.execute("UPDATE desired SET cursor=X'' WHERE id=? AND remote=? AND revision=?",
                                        (key,row['remote'],row['revision']))
                elif code == grpc.StatusCode.NOT_FOUND:
                    on_gap('subscription_expired')
                    self._renew(key,row)
                elif code not in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED):
                    raise
            stop.wait(delay)
            delay = min(delay*2, min(10.,self.timeout))
