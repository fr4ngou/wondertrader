"""在独立进程内运行 BaoStock SDK 的一组只读查询。"""

from contextlib import redirect_stdout
import json
import sys


def read_table(result):
    """将供应商游标展开为原字段和字符串记录。"""
    values = []
    while result.error_code == '0' and result.next():
        values.append(result.get_row_data())
    if result.error_code != '0':
        raise ValueError(f'BaoStock {result.error_code} {result.error_msg}')
    return result.fields, values


def main():
    """从标准输入读取一次查询计划，标准输出只返回 JSON。"""
    import baostock

    plan = json.load(sys.stdin)
    actions = {
        'listed': baostock.query_stock_basic,
        'daily': baostock.query_daily_history_k_AStock,
        'qfq': baostock.query_history_k_data_plus,
    }
    results, errors = {}, {}
    with redirect_stdout(sys.stderr):
        login = baostock.login()
        if login.error_code != '0':
            raise ValueError(f'BaoStock {login.error_code} {login.error_msg}')
        try:
            for identity, operation, args in plan:
                try:
                    try:
                        results[identity] = read_table(actions[operation](*args))
                    except ValueError as error:
                        if '10001001' not in str(error):
                            raise
                        relogin = baostock.login()
                        if relogin.error_code != '0':
                            raise ValueError(f'BaoStock {relogin.error_code} {relogin.error_msg}')
                        results[identity] = read_table(actions[operation](*args))
                except Exception as error:
                    errors[identity] = f'{type(error).__name__}: {error}'
        finally:
            baostock.logout()
    sys.stdout.write(json.dumps(dict(results=results, errors=errors), ensure_ascii=True))


if __name__ == '__main__':
    main()

