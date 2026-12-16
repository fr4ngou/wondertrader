from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from qmt_online import run


if __name__ == '__main__':
    run(HERE, runtime_assets=HERE.parent/'cta', read_only=True)
