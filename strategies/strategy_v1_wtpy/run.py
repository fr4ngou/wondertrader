"""八 ETF 在线 CTA 启动器（薄转发至通用宿主 strategies.host）。"""
import json
from pathlib import Path
import sys

HERE = Path(__file__).resolve().parent
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))
for parent in HERE.parents:
    if (parent / 'strategies' / 'host' / '__init__.py').is_file():
        sys.path.insert(0, str(parent))
        break
from strategies.host.__main__ import forward_script_online
from strategies.host.runner import OnlineRunner


class Journal:
    def __init__(self, db):
        self.db = db
        db.execute('CREATE TABLE IF NOT EXISTS state (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')

    def read(self, key='plan'):
        row = self.db.execute('SELECT payload FROM state WHERE id=?', (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def save(self, value, key='plan'):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO state VALUES (?,?)', (key, json.dumps(value)))


def run(deployment, settings):
    run_id = settings.get('run_id') if isinstance(settings, dict) else None
    state_root = (
        Path(settings['runs_root']).resolve().parent
        if isinstance(settings, dict) and settings.get('runs_root')
        else None
    )
    launch_source = settings.get('launch_source', 'cli') if isinstance(settings, dict) else 'cli'
    return OnlineRunner().run(
        strategy_id='resonance_v1',
        params=settings,
        deployment_path=Path(deployment).resolve(strict=True),
        state_root=state_root,
        run_id=run_id,
        launch_source=launch_source,
    )


if __name__ == '__main__':
    sys.exit(forward_script_online(HERE))
