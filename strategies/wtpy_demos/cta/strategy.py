import json
from pathlib import Path

from DualThrust import StraDualThrust


def create_strategy(settings=None, *, lot=100):
    manifest = json.loads(Path(__file__).with_name("strategy.json").read_text(encoding="utf-8"))
    values = settings if settings is not None else {
        "instruments": manifest["instruments"],
        "parameters": {key: field["default"] for key, field in manifest["parameters"].items()},
    }
    code, = values["instruments"]
    return StraDualThrust(name=values.get("instance_name", manifest["id"]), code=code, lot=lot, **{k:v for k,v in values["parameters"].items() if k != "initial_cash"})
