"""Choice 按公告日整理的已回购金额；原件与日汇总归观衡采集所有。"""
from datetime import date
from decimal import Decimal, InvalidOperation
import json
import re

from .source_errors import SourceFailure

TABLE = 'source.buyback_announced'
URL = 'https://np-tjxg-g.eastmoney.com/api/smart-tag/stock/v3/pw/search-code'
BASIS = 'choice_announced_date_checked'


def _money(value):
    try:
        text = str(value).replace(',','').strip()
        match = re.fullmatch(r'(\d+(?:\.\d+)?)(亿|万|元)?',text)
        if not match:
            raise ValueError()
        amount = Decimal(match[1])*{'亿':100_000_000,'万':10_000,'元':1,None:1}[match[2]]
        if not amount.is_finite() or amount < 0:
            raise ValueError()
        return amount
    except (ValueError,InvalidOperation):
        raise SourceFailure('choice_buyback_amount_invalid') from None


def public_query(first, last, page, client_id):
    """官网公开选股查询；随机匿名客户端编号仅用于本次请求分页。"""
    fmt=lambda day:date.fromisoformat(day).strftime('%Y年%m月%d日')
    return dict(gids=[],matchWord='',timestamp='',shareToGuba=False,needAmbiguousSuggest=True,
        requestId='',product='',needCorrect=True,removedConditionIdList=[],client='WEB',ownSelectAll=False,
        dxInfo=[],biz='web_ai_select_stocks',customData='',
        keyWord=fmt(first)+'至'+fmt(last)+'已回购金额合计',pageSize=500,pageNo=page,fingerprint=client_id)


def parse_public(columns, rows, total, days):
    """日期来自已核查询列及每项最新公告日，金额沿供应商显示精度。"""
    try:
        selected=[c for c in columns if c.get('title')=='回购' and c.get('key','').startswith('DIM{')]
        column,=selected;key=column['key']
        bounds=re.findall(r'\d{4}-\d{2}-\d{2}',key)
        if len(days)==1 and len(bounds)==1:bounds*=2
        if bounds!=[min(days),max(days)] or '已回购金额'not in key or len(rows)!=total:raise ValueError()
        amounts={day:Decimal(0)for day in days};issuers={day:set()for day in days};seen=set()
        for row in rows:
            code=row['SECURITY_CODE']
            if not re.fullmatch(r'\d{6}',code) or code in seen:raise ValueError()
            seen.add(code)
            groups=json.loads(row['MTM_EXTRA|'+key])
            if not groups:raise ValueError()
            for group in groups:
                heads={h['colProp']:h for h in group['colHeads']}
                if heads['DIM_REPURAMOUNT']['unit']!='元' or 'DIM_UPDATEDATE'not in heads:raise ValueError()
                items=group['data']
                if not items:raise ValueError()
                # 官网嵌套表可能只预览部分方案；供应商区间总额独立核覆盖。
                controls={Decimal(str(item['SUM']))for item in items}
                if len(controls)!=1:raise ValueError()
                control=controls.pop()
                if not control.is_finite() or control<0:raise ValueError()
                observed=sum(_money(item['DIM_REPURAMOUNT'])for item in items)
                rounding=Decimal(0)
                for item in items:
                    match=re.fullmatch(r'(\d+(?:\.\d+)?)(亿|万|元)?',str(item['DIM_REPURAMOUNT']).replace(',',''))
                    digits=len(match[1].partition('.')[2])
                    rounding+=Decimal(10)**(-digits)*{'亿':100_000_000,'万':10_000,'元':1,None:1}[match[2]]/2
                if abs(observed-control)>rounding+Decimal('.01'):raise ValueError()
                for item in items:
                    day=item['DIM_UPDATEDATE'];date.fromisoformat(day)
                    if not min(days)<=day<=max(days):raise ValueError()
                    amount=_money(item['DIM_REPURAMOUNT'])
                    if code.startswith(('00','30','60','68')) and day in amounts:
                        amounts[day]+=amount;issuers[day].add(code)
                if len(days)==1 and code.startswith(('00','30','60','68')):
                    # 单日SUM包含同股票的全部方案，无需从预览逐项相加推断总额。
                    amounts[days[0]]+=control-observed
        return [dict(date=day,  # 供应商当前记录的最新公告日。
                     amount_cny=float(amounts[day]),  # 已回购公告金额，人民币元。
                     announcement_count=len(issuers[day]))  # 有相关公告的沪深发行人数。
                for day in sorted(days) if amounts[day]>0 or total==0 or len(days)==1]
    except (ValueError,KeyError,TypeError,AttributeError,InvalidOperation):
        raise SourceFailure('choice_public_query_incomplete') from None
