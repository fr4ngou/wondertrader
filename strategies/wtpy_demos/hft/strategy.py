import json
from pathlib import Path

from HftStraDemo import HftStraDemo


def create_strategy(settings=None):
    manifest = json.loads(Path(__file__).with_name("strategy.json").read_text(encoding="utf-8"))
    values = settings if settings is not None else {
        "instruments": manifest["instruments"],
        "parameters": {key: field["default"] for key, field in manifest["parameters"].items()},
    }
    code, = values["instruments"]
    return HftStraDemo(name=manifest["id"], code=code, **values["parameters"])
