"""仅供本机 mTLS 测试用的模拟账本与交易身份。"""
import grpc
from qmt.proxy.v1 import accounts_pb2, common_pb2, reference_pb2, reference_pb2_grpc


class MockTradeRuntime(reference_pb2_grpc.ReferenceDataServiceServicer):
    route = dict(binding_id='offline-test', active_trade_route='local_paper', route_epoch=7,
                 paper_ledger_generation='mock-ledger')
    identity = dict(source_id='offline', **route)
    generation = 'mock-process'
    allow_commands = True

    def GetRuntimeInfo(self, request, context):
        return reference_pb2.RuntimeInfo(
            api_version=2, role='business', source_id=self.identity['source_id'],
            agent_ready=True, process_generation=self.generation, capabilities=['bound_commands'],
            account=reference_pb2.RuntimeAccount(**self.route, account_environment='simulation',
                route_committed=True, writes_enabled=self.allow_commands))

    def account_info(self, request, day, stamp):
        assert request.binding_id == self.identity['binding_id']
        return accounts_pb2.AccountObservation(**self.identity, process_generation=self.generation,
            account_environment='simulation', trading_day=day, observed_at_ms=stamp)

    def check_target(self, request, context):
        if (request.binding_id != self.identity['binding_id']
                or request.expected != common_pb2.TradeIdentity(**self.identity)):
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'stale mock trading identity')
