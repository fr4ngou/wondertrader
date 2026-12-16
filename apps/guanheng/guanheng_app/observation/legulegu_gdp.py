"""原乐咕公开页面全A市值/GDP快照；保留展示值与独立页面百分数。"""
from datetime import date
from decimal import Context, Decimal, localcontext
from html.parser import HTMLParser
import math
import re

from .source_errors import SourceFailure


METRIC = 'valuation_marketcap_gdp_latest'
URL = 'https://legulegu.com/stockdata/marketcap-gdp'
FORMULA = '公开页面总市值/GDP百分数 / 100；不以舍入分子分母重算'
BOUNDARY = '仅原归档和实际采集到的页面快照；缺失日期不插补。沪深含B月末模型独立保留。'


class _Page(HTMLParser):
    """只提取固定页面节点文本；不执行脚本、图表请求或访问配额操作。"""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []  # 当前非空元素，含目标键及其局部文本；由本解析器拥有。
        self.values = {}  # 每种目标节点的实际出现次数与完整文本；重复由领域准入拒绝。

    def handle_starttag(self, tag, attributes):
        if tag in {'area','base','br','col','embed','hr','img','input','link','meta','param','source','track','wbr'}:
            return
        attrs = dict(attributes)
        classes = set(attrs.get('class', '').split())
        keys = [key for key in ('metric-market-cap','metric-gdp','metric-ratio','data-view-head-updated-time')
                if key in classes]
        if attrs.get('id') == 'data-description':
            keys.append('description')
        if tag == 'p':
            keys.append('paragraph')
        self.stack.append([tag, keys, []])

    def handle_endtag(self, tag):
        for index in range(len(self.stack)-1, -1, -1):
            if self.stack[index][0] == tag:
                for _, keys, text in self.stack[index:]:
                    for key in keys:
                        self.values.setdefault(key, []).append(''.join(text))
                del self.stack[index:]
                break

    def handle_data(self, value):
        for _, keys, parts in self.stack:
            if keys:
                parts.append(value)


def _single(values, key):
    result = values.get(key, [])
    if len(result) != 1:
        raise SourceFailure('legu_gdp_page_schema')
    return re.sub(r'\s+', '', result[0])


def page_snapshot(body):
    """返回页面观察日、万亿舍入原值及百分数换算；不构造历史或同日指数事实。"""
    try:
        parser = _Page()
        parser.feed(body.decode('utf8'))
        parser.close()
        values = parser.values
        day = _single(values, 'data-view-head-updated-time')
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError('date')
        numeric = r'(\d{1,20}(?:\.\d{1,12})?)'
        market = re.fullmatch('总市值'+numeric+r'万亿(?:元)?', _single(values, 'metric-market-cap'))
        gdp = re.fullmatch('GDP'+numeric+r'万亿(?:元)?', _single(values, 'metric-gdp'))
        percent = re.fullmatch('总市值/GDP'+numeric+'%', _single(values, 'metric-ratio'))
        description = re.fullmatch(r'(\d{4})年(\d{2})月(\d{2})日，总市值比GDP值为：'+numeric+'%',
                                   _single(values, 'description'))
        if not all((market, gdp, percent, description)):
            raise SourceFailure('legu_gdp_page_schema')
        if (f'{description[1]}-{description[2]}-{description[3]}' != day
                or Decimal(description[4]) != Decimal(percent[1])):
            raise SourceFailure('legu_gdp_page_identity')
        notes = [re.sub(r'\s+', '', text) for text in values.get('paragraph', [])]
        if not any(text.startswith('∑A股市值（上交所、深交所、北交所已上市股票）') for text in notes):
            raise SourceFailure('legu_gdp_market_scope')
        if '上年度国内生产总值（GDP），采用上一年度的全年GDP数值进行计算。' not in notes:
            raise SourceFailure('legu_gdp_denominator_definition')
        # 三个数分别来自页面；舍入后的分子/分母不参与ratio计算。
        with localcontext(Context(prec=40)):
            market_value, gdp_value = float(Decimal(market[1])), float(Decimal(gdp[1]))
            ratio = float(Decimal(percent[1])/Decimal(100))
        if (not all(math.isfinite(value) for value in (market_value, gdp_value, ratio))
                or gdp_value <= 0 or market_value < 0 or ratio < 0):
            raise SourceFailure('legu_gdp_page_values')
        return dict(date=day, ratio=ratio, marketcap_trillion=market_value,
                    gdp_trillion=gdp_value, gdp_year=date.fromisoformat(day).year-1, available_at=None)
    except SourceFailure:
        raise
    except (ValueError, TypeError, UnicodeError, ArithmeticError):
        raise SourceFailure('legu_gdp_page_schema') from None
