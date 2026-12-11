"""从检出的工程启动新接入，旧配对模块仅作为只读库依赖。"""
from pathlib import Path
import sys

def main():
    adapter = Path(__file__).resolve().parent
    connector = adapter.parents[1] / 'connectors' / 'qmt_shm'
    # 配对冻结的 Agent 和服务端必须来自同一份源码；部署环境可能另外装有旧版包。
    sys.path[:0] = [str(adapter), str(connector / 'agent'), str(connector / 'host')]
    if sys.argv[1:2] == ['collection']:
        from manager.collection import main as collection
        sys.argv.pop(1)
        return collection()
    if sys.argv[1:2] == ['start-managed']:
        from manager.runtime import start_cli
        sys.argv.pop(1)
        start_cli()
        return
    if len(sys.argv) > 1 and sys.argv[1] in ('client-init','client-issue','client-activate'):
        from proxy.identity import cli
        cli(sys.argv.pop(1))
        return
    if len(sys.argv) < 2 or sys.argv[1] not in ('pair','serve','history-evidence','market-evidence','account-evidence'):
        raise SystemExit('usage: qmt_proxy.py {pair|serve|collection|start-managed|history-evidence|market-evidence|account-evidence|client-init|client-issue|client-activate} [options]')
    action = sys.argv.pop(1)
    if action == 'pair':
        from proxy.pair import main as entry
    elif action == 'account-evidence':
        from proxy.account_evidence import main as entry
    elif action == 'market-evidence':
        from proxy.market_evidence import main as entry
    elif action == 'history-evidence':
        from proxy.history_evidence import main as entry
    else:
        from proxy.server import main as entry
    return entry()

if __name__ == '__main__':
    sys.exit(main())
