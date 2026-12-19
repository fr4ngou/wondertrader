from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
for parent in HERE.parents:
    if (parent / 'strategies' / 'host' / '__init__.py').is_file():
        sys.path.insert(0, str(parent))
        break
from strategies.host.__main__ import forward_script_backtest


def main():
    forward_script_backtest(HERE)


if __name__ == '__main__':
    main()
