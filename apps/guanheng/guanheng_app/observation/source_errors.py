"""公开来源无法提供所需业务字段时的错误。"""


class SourceFailure(ValueError):
    """用固定错误码描述响应或字段问题。"""

    @property
    def code(self):
        """返回调用者可用于区分缺页等情况的错误码。"""
        return str(self)
