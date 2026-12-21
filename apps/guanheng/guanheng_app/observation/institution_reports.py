"""机构原报告的数字生产；报告期、分母及公布日由各来源独立解释。"""
from calendar import monthrange
from datetime import date
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit

from .source_errors import SourceFailure

PBC_URL = 'https://www.pbc.gov.cn/jinrongshichangsi/147160/147173/index.html'
WEALTH_URL = 'https://www.chinawealth.com.cn/lc_lcsj/lcbg/'
CITIC_URL = 'https://www.cninfo.com.cn/new/hisAnnouncement/query'


class ReportHTML(HTMLParser):
    """公开目录的标题链接和正文；不执行脚本或加载页面依赖。"""
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.links = []  # (href, 标题)；只含本次页面字符串，地址后续按官方主机准入。
        self.text = []  # 页面可见文本片段；报告身份与数值由具体解析器核实。
        self.attachments = []  # 官方data-recurl附件地址；不作内容或权限资格推断。
        self._anchor = None  # 正在读取的链接及片段，生命周期限定在feed调用内。
        self._skip = 0  # script/style嵌套深度；其文字不参与报告数值解析。
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ('script', 'style'):
            self._skip += 1
        if tag == 'a' and attrs.get('href'):
            self._anchor = [attrs['href'], []]
        if attrs.get('data-recurl'):
            self.attachments.append(attrs['data-recurl'])

    def handle_endtag(self, tag):
        if tag in ('script', 'style'):
            self._skip = max(0, self._skip - 1)
        if tag == 'a' and self._anchor is not None:
            self.links.append((self._anchor[0], ''.join(self._anchor[1]).strip()))
            self._anchor = None

    def handle_data(self, value):
        if self._skip:
            return
        self.text.append(value)
        if self._anchor is not None:
            self._anchor[1].append(value)


def _html(body):
    try:
        return ReportHTML(body.decode('utf8'))
    except (ValueError, UnicodeError):
        raise SourceFailure('institution_html_schema') from None


def _official(base, link, host, prefix):
    url = urljoin(base, unescape(link))
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != host or not parsed.path.startswith(prefix) or parsed.fragment:
        raise SourceFailure('institution_attachment_identity')
    return url


def _period(year, month):
    try:
        return date(year, month, monthrange(year, month)[1]).isoformat()
    except (ValueError, OverflowError):
        raise SourceFailure('institution_report_period') from None


def _published(text, end):
    values = set(re.findall(r'(?<!\d)(20\d{2}-\d{2}-\d{2})(?:[ T\u00a0]|$)', text))
    if len(values) != 1:
        raise SourceFailure('institution_publication_date')
    value = values.pop()
    try:
        date.fromisoformat(value)
    except ValueError:
        raise SourceFailure('institution_publication_date') from None
    return value if value <= end else None


def wealth_text(pages, period, published):
    """从原报告页面解析债券及存单占比。"""
    text = re.sub(r'\s+', '', ''.join(pages))
    year, month = int(period[:4]), int(period[5:7])
    quarter = month // 3
    period_labels = [f'{year}年{label}季度末' for label in [str(quarter), '一二三四'[quarter-1]]]
    if month == 6:
        period_labels += [f'{year}年6月末', f'{year}年上半年末']
    if month == 12:
        period_labels += [f'{year}年末', f'{year}年12月末']
    if '银行业理财市场' not in text or not any(label in text for label in period_labels):
        raise SourceFailure('wealth_report_identity')
    total_matches = re.findall(r'理财产品投资资产合计(\d+(?:\.\d+)?)万亿元', text)
    if len(total_matches) != 1:
        raise SourceFailure('wealth_report_denominator')
    total = Decimal(total_matches[0])
    pattern = (r'投向债券、现金及银行存款、同业存单余额分别为(\d+(?:\.\d+)?)万亿元、(\d+(?:\.\d+)?)万亿元、'
               r'(\d+(?:\.\d+)?)万亿元[，,]分别占总投资资产的(\d+(?:\.\d+)?)%[、,，](\d+(?:\.\d+)?)%[、,，](\d+(?:\.\d+)?)%')
    matches = re.findall(pattern, text)
    if len(matches) == 1:
        bond, cash, cd, bond_pct, cash_pct, cd_pct = map(Decimal, matches[0])
        if (any(not v.is_finite() or v < 0 for v in [bond, cash, cd, bond_pct, cash_pct, cd_pct, total])
                or total <= 0 or bond_pct + cash_pct + cd_pct > 100):
            raise SourceFailure('wealth_report_value')
        # 金额以0.01万亿元、比例以0.1个百分点披露；两者舍入独立，不能强制相等。
        if any(abs(amount / total * 100 - pct) > Decimal('0.08') for amount, pct in [(bond,bond_pct),(cash,cash_pct),(cd,cd_pct)]):
            raise SourceFailure('wealth_report_ratio')
    else:
        semi_pattern = (r'投向债券类[、,，]非标准化债权类\d*资产[、,，]权益类资产\d*余额分别为(\d+(?:\.\d+)?)万亿元'
                        r'[、,，]\d+(?:\.\d+)?万亿元[、,，]\d+(?:\.\d+)?万亿元[，,]分别占总投资资产的(\d+(?:\.\d+)?)%')
        semi_matches = re.findall(semi_pattern, text)
        if len(semi_matches) != 1:
            raise SourceFailure('wealth_report_schema_or_unit')
        bond_class, bond_class_pct = map(Decimal, semi_matches[0])
        chart_pairs = []
        for chart in re.findall(r'理财产品资产配置情况(.{0,300})', text):
            b_list = re.findall(r'(?<![非准化])债券[,，](\d+(?:\.\d+)?)%', chart)
            c_list = re.findall(r'同业存单[,，](\d+(?:\.\d+)?)%', chart)
            if b_list and c_list:
                chart_pairs.append((b_list, c_list))
        if len(chart_pairs) != 1 or len(chart_pairs[0][0]) != 1 or len(chart_pairs[0][1]) != 1:
            raise SourceFailure('wealth_report_schema_or_unit')
        bond_pct, cd_pct = Decimal(chart_pairs[0][0][0]), Decimal(chart_pairs[0][1][0])
        if (any(not v.is_finite() or v < 0 for v in [bond_class, bond_class_pct, bond_pct, cd_pct, total])
                or total <= 0 or bond_pct + cd_pct > 100):
            raise SourceFailure('wealth_report_value')
        if abs(bond_class / total * 100 - bond_class_pct) > Decimal('0.08'):
            raise SourceFailure('wealth_report_ratio')
        if abs((bond_pct + cd_pct) - bond_class_pct) > Decimal('0.12'):
            raise SourceFailure('wealth_report_ratio')
    return dict(
        date=period,  # 理财市场报告期末，ISO日期；实际公布日另存available_at。
        direct_pct=float(bond_pct),  # 债券单项占投资资产，百分数；同业存单独立列示。
        cd_pct=float(cd_pct),  # 同业存单占投资资产，百分数；取原文披露值。
        broad_pct=float(bond_pct+cd_pct),  # 两个已舍入分项之和，百分数；不声称正文精确广义比例。
        broad_status='rounded_components_sum',  # 显式标识广义数值来自舍入分项相加。
        available_at=published)  # 官网报告公布日期，日精度；不把PDF元数据当首次可知时刻。


def citic_text(pages, year, published, *, annual=False):
    """按月末口径读取原财务报表附注。"""
    title = re.sub(r'\s+', '', ''.join(pages[:12]))
    financial_period = f'截至{year}年12月31日止年度财务报表' if annual else f'{year}年1月1日至6月30日止期间财务报表'
    if ('中信证券' not in title or ('年度报告' if annual else '半年度报告') not in title or '600030' not in title
            or not any(financial_period in re.sub(r'\s+', '', page) for page in pages)):
        raise SourceFailure('citic_report_identity')
    if not any(all(label in re.sub(r'\s+','',page) for label in
                   ['合并资产负债表','本集团','金额单位均为人民币元']) for page in pages):
        raise SourceFailure('citic_report_scope_or_unit')
    result = {}
    document='\n'.join(pages)
    sections=list(re.finditer(r'(?m)^[ \t]*8[ \t]+金融投资[：:][ \t]*交易性金融资产.*$',document))
    current_period=_period(year,12 if annual else 6)
    for index,section in enumerate(sections):
        stop=sections[index+1].start() if index+1<len(sections) else len(document)
        block=document[section.end():stop]
        next_note=re.search(r'(?m)^[ \t]*9[ \t]+金融投资[：:]',block)
        if next_note is not None:block=block[:next_note.start()]
        compact=re.sub(r'\s+','',block)
        if '公允价值合计' not in compact or '初始投资成本合计' not in compact:
            continue
        headers = list(re.finditer(r'(20\d{2})\s*年\s*(\d+)\s*月\s*(\d+)\s*日\s+(?:项目\s+)?公允价值\s+初始投资成本',block))
        if not headers:
            raise SourceFailure('citic_table_period_or_columns')
        for header in headers:
            period = date(*map(int,header.groups())).isoformat()
            if period not in [current_period,_period(year-1,12)]:
                raise SourceFailure('citic_table_period_or_columns')
            values = _citic_amounts(block[header.end():])
            bonds, stocks, total = (values[k] for k in ['债券','股票','合计'])
            if not 0 < bonds+stocks <= total or min(bonds,stocks)<=0:
                raise SourceFailure('citic_table_denominator')
            row = dict(
                date=period,  # 合并附注8列头对应期末；同一半年报含本期及上年末比较数。
                trading_bonds_cny=float(bonds),  # 交易性金融资产债券公允价值合计，人民币元。
                trading_stocks_cny=float(stocks),  # 同表股票公允价值合计，人民币元。
                trading_assets_cny=float(total),  # 同表全部交易性金融资产公允价值合计，人民币元。
                bond_pct=float(100*bonds/total),  # 债券占同表总额，百分数；延续原指标分母。
                within_pct=float(100*bonds/(bonds+stocks)),  # 债券占债券加股票，百分数；不作全行业推断。
                available_at=published)  # 本份半年报公布日期；比较数同样来自本份报告。
            # PDF共享内容流可跨裁切页面重复出现；同一表身份只接受逐字段相同的重复。
            if period in result and result[period]!=row:
                raise SourceFailure('citic_conflicting_table')
            result[period]=row
        if len(result)==2:
            break
    if set(result)!= {current_period,_period(year-1,12)}:
        raise SourceFailure('citic_table_missing')
    return list(result.values())


def _citic_amounts(text):
    """每个日期表从六列读到本表合计；随后同页其它附注不进入这一事实。"""
    values = {}
    for line in text.splitlines():
        match = re.fullmatch(r'\s*(债券|股票|合计)\s+(.+?)\s*',line)
        if match is None:
            continue
        numbers = match[2].split()
        if len(numbers)!=6 or any(re.fullmatch(r'(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}|-',v) is None for v in numbers):
            raise SourceFailure('citic_table_columns')
        amounts = [Decimal(v.replace(',','')) if v!='-' else Decimal(0) for v in numbers]
        if amounts[0]+amounts[1]!=amounts[2] or amounts[3]+amounts[4]!=amounts[5]:
            raise SourceFailure('citic_table_totals')
        if match[1] in values:
            raise SourceFailure('citic_duplicate_row')
        values[match[1]]=amounts[2]
        if set(values)=={'债券','股票','合计'}:
            return values
    raise SourceFailure('citic_table_rows')
