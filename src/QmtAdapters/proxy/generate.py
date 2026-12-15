"""用相同的 SDK v1 描述生成 Python 消息类、客户端和服务端注册函数。"""
import argparse
from importlib.resources import files
from pathlib import Path

from grpc_tools import protoc


def generate(output):
    root = Path(__file__).resolve().parents[3] / "proto"
    output.mkdir(parents=True, exist_ok=True)
    sources = sorted(root.glob("qmt/proxy/v1/*.proto"))
    return protoc.main(["protoc", "-I" + str(root), "-I" + str(files("grpc_tools") / "_proto"),
                        "--python_out=" + str(output), "--grpc_python_out=" + str(output),
                        *map(str, sources)])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    raise SystemExit(generate(parser.parse_args().output))
