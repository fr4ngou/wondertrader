"""等待原生回测子进程退出，并留下可跨观衡重启读取的最终状态。"""
import json
import os
import shutil
from pathlib import Path
import subprocess
import sys


def main():
    directory = Path.cwd()
    try:
        code = subprocess.run(sys.argv[1:], stdin=subprocess.DEVNULL, check=False).returncode
        receipt = directory/'archive.txt'
        if code or not receipt.is_file():
            raise RuntimeError(f'wtpy 退出码 {code}，请核对回测输出')
        result = {'state': 'completed', 'relative': receipt.read_text(encoding='utf-8')}
    except (OSError, RuntimeError) as error:
        print(error, file=sys.stderr)
        result = {'state': 'failed'}
    # 只清理本次复制的示例输入；保留任务回执、日志和归档。
    if (directory/'work').is_dir():
        shutil.rmtree(directory/'work', ignore_errors=True)
    temporary = directory/'finished.tmp'
    temporary.write_text(json.dumps(result), encoding='utf-8')
    os.replace(temporary, directory/'finished.json')


if __name__ == '__main__':
    main()
