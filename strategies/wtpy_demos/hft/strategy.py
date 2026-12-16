import json
from pathlib import Path

from HftStraDemo import HftStraDemo


def create_strategy(settings=None, *, stock_lot=None, observe_only=False):
    manifest = json.loads(Path(__file__).with_name("strategy.json").read_text(encoding="utf-8"))
    values = settings if settings is not None else {
        "instruments": manifest["instruments"],
        "parameters": {key: field["default"] for key, field in manifest["parameters"].items()},
    }
    code, = values["instruments"]
    return HftStraDemo(name=values.get("instance_name", manifest["id"]), code=code, stock_lot=stock_lot, observe_only=observe_only, **values["parameters"])
