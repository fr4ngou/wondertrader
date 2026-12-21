"""央行、金融监管总局、理财与券商的公开定期披露任务。"""

from io import BytesIO
import re
import calendar
import math
from urllib.parse import urljoin, urlsplit

import httpx

from .. import institution_reports as reports, nfra_source
from ..source_errors import SourceFailure
from .common import number, task, window

PBC_BANK_URL = 'https://www.pbc.gov.cn/diaochatongjisi/116219/116319/{year}ntjsj/jrjgxdsztj/index.html'


def pdf_text(raw, *, layout=True):
    """按原页面布局保留报表列号及原金额单位；空白无内容流页返回空串。"""
    from pypdf import PdfReader

    with BytesIO(raw) as stream, PdfReader(stream) as report:
        pages = []
        for page in report.pages:
            if '/Contents' not in page:
                pages.append('')
            elif layout:
                pages.append(page.extract_text(extraction_mode='layout') or '')
            else:
                pages.append(page.extract_text() or '')
        return pages


def bank_rows(http, first, last):
    """从央行大型银行信贷收支报告读取实际公布的月度表。"""
    rows, errors = [], []
    for year in range(int(first[:4]), int(last[:4])+1):
        try:
            url = PBC_BANK_URL.format(year=year)
            source = http.get_text(url)
            title = source.find('中资全国性大型银行人民币信贷收支表')
            if title < 0:
                raise ValueError('央行目录缺大型银行收支表')
            pdf = re.search(r"""href=["']([^"']+\.pdf)["']""", source[title:], re.I)
            if not pdf:
                raise ValueError('央行目录缺收支表 PDF')
            target = urljoin(url, pdf[1])
            if urlsplit(target).netloc != 'www.pbc.gov.cn':
                raise ValueError('央行报告附件主机变化')
            observations, _ = bank_text('\n'.join(pdf_text(http.get_bytes(target))), year, first, last)
            rows.extend(observations)
        except Exception as error:
            errors.append(f'{year} 人民银行银行收支表 {error}')
    return {'holdings_bank': rows}, errors


def custody_rows(http, first, last):
    """按央行金融市场运行月报的月末余额提取债券托管额。"""
    raw = reports._html(http.get_bytes(reports.PBC_URL))
    result, errors = [], []
    for href, title in raw.links:
        match = re.fullmatch(r'(20\d{2})年(\d{1,2})月(?:份)?金融市场运行情况', title)
        if not match:
            continue
        year, month = map(int, match.groups())
        period = reports._period(year, month)
        if not first <= period <= last:
            continue
        try:
            url = reports._official(reports.PBC_URL, href, 'www.pbc.gov.cn', '/jinrongshichangsi/147160/147173/')
            document = reports._html(http.get_bytes(url))
            published = reports._published(' '.join(document.text), last)
            if not published or published < period:
                continue
            content = re.sub(r'\s+', '', ''.join(document.text))
            value = re.search(rf'{year}年{month}月末[，,]?债券市场托管余额(\d+(?:\.\d+)?)万亿元', content)
            if value:
                result.append(dict(date=period, custody=number(value[1]), available_at=published))
            else:
                errors.append(f'{period} 托管余额列未找到')
        except Exception as error:
            errors.append(f'{period} {error}')
    return {'bond.custody': result}, errors


def wealth_rows(http, first, last):
    """从中国理财网季度和年度报告提取债券及同业存单占比。"""
    directory = reports._html(http.get_bytes(reports.WEALTH_URL))
    rows, errors = [], []
    for href, title in directory.links:
        match = re.fullmatch(r'中国银行业理财市场(?:季度|半年|年度)报告[（(](20\d{2})年(.*?)[）)]', title)
        if not match:
            continue
        month = {'一季度':3, '二季度':6, '三季度':9, '四季度':12, '上':6, '上半年':6, '':12}.get(match[2])
        if month is None:
            continue
        period = reports._period(int(match[1]), month)
        if not first <= period <= last:
            continue
        try:
            url = reports._official(reports.WEALTH_URL, href, 'www.chinawealth.com.cn', '/lc_lcsj/lcbg/')
            document = reports._html(http.get_bytes(url))
            published = reports._published(' '.join(document.text), last)
            if not published or published < period:
                continue
            attachment, = {reports._official(url, link, 'www.chinawealth.com.cn', '/lc_lcsj/lcbg/')
                           for link in document.attachments if link.lower().endswith('.pdf')}
            raw_pdf = http.get_bytes(attachment)
            try:
                rows.append(reports.wealth_text(pdf_text(raw_pdf, layout=True), period, published))
            except SourceFailure:
                rows.append(reports.wealth_text(pdf_text(raw_pdf, layout=False), period, published))
        except Exception as error:
            errors.append(f'{period} {error}')
    return {'holdings_wealth': rows}, errors


def insurance_rows(http, first, last):
    """按监管总局季度 XLS 逐期更新寿险与财险债券持仓。"""
    collection = {metric: [] for metric in nfra_source.METRICS.values()}
    page = 1
    errors = []
    while True:
        prefix = nfra_source.LIST_URL
        try:
            listing = http.get_json(prefix + f'data_itemId=954,pageIndex={page},pageSize=18.json')['data']
        except httpx.HTTPStatusError as error:
            if page > 1 and error.response.status_code == 404:
                return collection, errors
            raise
        records = listing['rows']
        for row in records:
            title, published = row['docTitle'], row['publishDate']
            period = nfra_source._period(title)
            if not period or not first <= period <= last or not period <= published[:10] <= last:
                continue
            try:
                info_url = nfra_source.BASE + f'/cn/static/data/DocInfo/SelectByDocId/data_docId={row["docId"]}.json'
                detail = http.get_json(info_url)['data']
                artifact, = [a for a in detail['attachmentInfoVOList'] if a.get('title') == title + '.xls']
                path = artifact['urlOtherName']
                if not re.fullmatch(r'/chinese/docfile/\d{4}/[a-f0-9]{32}\.xls', path):
                    raise ValueError('金融监管总局原表附件地址变化')
                values = nfra_source.parse_workbook(http.get_bytes(nfra_source.BASE + path), title, published)
                for metric, value in values.items():
                    collection[metric].append(value)
            except Exception as error:
                errors.append(f'{period} {error}')
        if not records or page * 18 >= int(listing['total']) or records[-1]['publishDate'][:10] < first:
            return collection, errors
        page += 1


def broker_rows(http, first, last):
    """在巨潮目录定位中信证券原半年报、年报和比较数据。"""
    query = 'https://www.cninfo.com.cn/new/information/topSearch/query'
    issuer, = [row['orgId'] for row in http.post_json(query, data=dict(keyWord='600030', maxNum='10'))
               if row.get('code') == '600030']
    seen, errors = {}, []
    page = 1
    while True:
        params = dict(pageNum=page, pageSize=50, column='sse', tabName='fulltext', stock='600030,'+issuer,
                      searchkey='年度报告', secid='', plate='', category='', trade='', sortName='', sortType='',
                      seDate=first[:4]+'-01-01~'+last, isHLtitle='false')
        raw = http.post_json(reports.CITIC_URL, data=params)
        for record in raw.get('announcements') or []:
            title = re.fullmatch(r'中信证券股份有限公司(20\d{2})年(半年度|年度)报告', record['announcementTitle'])
            if record.get('secCode') != '600030' or record.get('orgId') != issuer or not title:
                continue
            year, annual = int(title[1]), title[2] == '年度'
            period = reports._period(year, 12 if annual else 6)
            if not first <= period <= last:
                continue
            try:
                url = reports._official('https://static.cninfo.com.cn/', record['adjunctUrl'],
                                        'static.cninfo.com.cn', '/finalpage/')
                stamp = re.search(r'/finalpage/(20\d{2}-\d{2}-\d{2})/', url)
                if not stamp or not period <= stamp[1] <= last:
                    continue
                raw_pdf = http.get_bytes(url)
                try:
                    rows = reports.citic_text(pdf_text(raw_pdf, layout=True), year, stamp[1], annual=annual)
                except SourceFailure:
                    rows = reports.citic_text(pdf_text(raw_pdf, layout=False), year, stamp[1], annual=annual)
                for row in rows:
                    old = seen.get(row['date'])
                    if row['date'] >= first and (old is None or row['available_at'] > old['available_at']):
                        seen[row['date']] = row
            except Exception as error:
                errors.append(f'{period} {error}')
        if not raw.get('hasMore'):
            return {'holdings_broker': list(seen.values())}, errors
        page += 1


def institutional_specs(store, config):
    """各机构和报告页面拥有各自读取时间及回执。"""
    specs = (
        ('pbc.large-bank', '央行大型银行资产负债', ('holdings_bank',), bank_rows),
        ('pbc.disclosures', '央行债券托管余额', ('bond.custody',), custody_rows),
        ('nfra.disclosures', '监管总局两类保险资金运用', ('holdings_life','holdings_property'), insurance_rows),
        ('wealth.disclosures', '中国理财市场报告', ('holdings_wealth',), wealth_rows),
        ('fund.disclosures', '中信证券披露交易性资产配置', ('holdings_broker',), broker_rows),
    )

    def register(identity, label, outputs, parse):
        """确定报告回看起点并构造独立 HTTP 来源。"""
        def collect(http):
            """季频及年频按上次报告所在年份重读已发布原件。"""
            days, first = window(store, config, outputs)
            if not days:
                return {}, ['请求区间内无交易日']
            return parse(http, first[:4]+'-01-01', days[-1])

        return task(store, config, identity, label, outputs, collect, timeout=300)

    return [register(*spec) for spec in specs]


def bank_text(text,year,start,end):
    """布局月列决定金额归属，空白尾月保留未披露，内部空列拒绝。"""
    if not any(title in text for title in ('中资大型银行人民币信贷收支表','中资全国性大型银行人民币信贷收支表')):
        raise SourceFailure('pbc_report_identity')
    if re.search(r'单位\s*[:：]\s*亿元',text) is None:raise SourceFailure('pbc_report_unit')
    lines=text.splitlines()
    headers=[list(re.finditer(r'(?<!\d)(\d{4})\.(0[1-9]|1[0-2])(?!\d)',line))
        for line in lines if '项目' in line and re.search(r'\bItem\b',line)]
    headers=[items for items in headers if items]
    if len(headers)!=1 or [(int(item[1]),int(item[2])) for item in headers[0]]!=[(year,month) for month in range(1,13)]:
        raise SourceFailure('pbc_report_year_or_months')
    centers=[(item.start()+item.end())/2 for item in headers[0]]
    left=math.floor(centers[0]-(centers[1]-centers[0])/2)
    def amounts(label):
        candidates=[line for line in lines if label in line]
        if len(candidates)!=1:raise SourceFailure('pbc_report_schema_changed')
        line=candidates[0];values={}
        for item in re.finditer(r'\S+',line):
            if item.end()<=left:continue
            if item.start()<left:raise SourceFailure('pbc_report_columns_changed')
            # 校验完整金额，拒绝括号/未知符号/尾注及不规则千分位，避免截出正数。
            if re.fullmatch(r'-?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?',item[0]) is None:
                raise SourceFailure('pbc_report_amount_format')
            center=(item.start()+item.end())/2
            distances=[abs(center-location) for location in centers];column=min(range(12),key=distances.__getitem__)
            width=(centers[min(column+1,11)]-centers[max(column-1,0)])/(2 if 0<column<11 else 1)
            if distances[column]>=width/2 or column in values:raise SourceFailure('pbc_report_columns_changed')
            value=float(item[0].replace(',',''))
            if not math.isfinite(value):raise SourceFailure('pbc_report_denominator_invalid')
            values[column]=value
        if not values or sorted(values)!=list(range(len(values))):raise SourceFailure('pbc_report_columns_changed')
        return values
    bonds,totals=amounts('二、债券投资'),amounts('资金运用总计')
    if bonds.keys()!=totals.keys():raise SourceFailure('pbc_report_columns_changed')
    rows=[]
    for column in sorted(bonds):
        bond,total=bonds[column],totals[column]
        if not 0<=bond<=total or total<=0:raise SourceFailure('pbc_report_denominator_invalid')
        month=column+1;day=f'{year:04}-{month:02}-{calendar.monthrange(year,month)[1]:02}'
        if start<=day<=end:rows.append(dict(date=day,bonds=bond,total=total,bond_pct=100*bond/total,available_at=None))
    return rows,[column+1 for column in sorted(bonds)]
