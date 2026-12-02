"""原WT查看器的配置启动入口；保留原程序、CWD工作区与原日志。"""
import argparse
import os
from pathlib import Path
import runpy
import sys
import traceback

from storage import StorageLayout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--storage-config', required=True, type=Path)
    parser.add_argument('--log-file', required=True, type=Path)
    args = parser.parse_args()
    if not sys.flags.utf8_mode:
        raise ValueError('storage_viewer_utf8_interpreter_required')
    layout = StorageLayout.load(args.storage_config)
    root = layout.path('runtime.viewer_root')
    log = args.log_file.resolve(strict=True)
    if not args.log_file.is_absolute():
        raise ValueError('storage_viewer_absolute_log_required')
    with log.open('a', encoding='utf-8', buffering=1) as output:
        sys.stdout = sys.stderr = output
        try:
            os.chdir(root)
            runpy.run_path(str(root / 'serve.py'), run_name='__main__')
        except BaseException:
            traceback.print_exc()
            raise


if __name__ == '__main__':
    main()
