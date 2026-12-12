"""从已核实的交易所工作日休市表生成日历版本，指定路径发布或回滚。"""
import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src/QmtAdapters'))
from proxy.exchange_calendar import calendar_version, load_calendar


def export(source, output, title):
    doc = json.loads(source.read_bytes())
    product = dict(source=title, version=calendar_version(doc), calendar_coverage=doc['calendar_coverage'],
                   calendar_weekday_closures=doc['calendar_weekday_closures'])
    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output.parent) as work:
        path = Path(work)/'calendar.json'
        path.write_text(json.dumps(product, indent=2, ensure_ascii=False), encoding='utf-8')
        load_calendar(path)
        os.replace(path, output)
    return product['version']


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', type=Path, default=ROOT/'src/QmtAdapters/proxy/readonly.example.json')
    parser.add_argument('--output', type=Path, default=ROOT/'build/calendar.json')
    parser.add_argument('--source', help='交易所公告或复核记录')
    args = parser.parse_args()
    if args.input != parser.get_default('input') and not args.source:
        parser.error('自定义日历须通过 --source 标明复核依据')
    print(export(args.input, args.output, args.source or '随工程发布的沪深休市表'))
