"""高管职务和买卖事由分类。"""

import re

EXECUTIVE_ROLES = {'高管', '高级管理人员', '总经理', '副总经理', '总裁', '副总裁', '董秘',
                   '董事会秘书', '财务总监', '财务负责人', '总会计师', '首席执行官', '首席财务官'}


OTHER_ROLES = {'董事', '董事长', '副董事长', '独立董事', '职工董事', '监事', '监事会主席',
               '职工监事', '核心技术人员'}


PAID_REASONS = {'集中竞价', '竞价交易', '二级市场买卖', '大宗交易', '协议转让', '盘后定价', '询价转让'}


NONCASH_REASONS = {'送转', '送股', '转增', '继承', '赠与', '无偿划转', '股权激励', '股权激励实施', '限制性股票授予'}


def executive_role(value):
    """识别明确的高管职务，混合或未知名称留空。"""
    if type(value) is not str or not value or len(value) > 200:
        return None
    roles = set(re.split('[,，、;；]', value))
    if roles & EXECUTIVE_ROLES:
        return True
    return False if roles <= OTHER_ROLES else None
