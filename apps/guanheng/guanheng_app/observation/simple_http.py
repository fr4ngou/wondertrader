"""为观察任务提供带超时和有限重试的 HTTP GET。"""

from functools import lru_cache
import ssl
from time import sleep

import httpx

DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)


@lru_cache(maxsize=1)
def _default_ssl_context():
    """加载系统信任库并合并 certifi，兼容缺失中间证书的站点。"""
    context = ssl.create_default_context()
    try:
        import certifi
    except ImportError:
        return context
    context.load_verify_locations(certifi.where())
    return context


class SimpleHttpClient:
    """调用方持有客户端，并在采集结束时关闭连接池。"""

    def __init__(self, request_timeout_sec=20.0, *, headers=None, user_agent=None, transport=None):
        """为连接和读取使用同一个秒数配置，允许注入来源请求头与测试传输。"""
        request_headers = httpx.Headers(headers)
        if user_agent is not None:
            request_headers['User-Agent'] = user_agent
        options = dict(timeout=request_timeout_sec, headers=request_headers,
                       transport=transport, follow_redirects=True)
        if transport is None:
            options['verify'] = _default_ssl_context()
        self.client = httpx.Client(**options)

    def __enter__(self):
        """允许任务用 with 管理连接池。"""
        return self

    def __exit__(self, *_):
        """退出任务时释放连接池。"""
        self.close()

    def close(self):
        """释放客户端持有的网络连接。"""
        self.client.close()

    def _request(self, method, url, **kwargs):
        """对传输错误、429 和服务端错误最多重试两次。"""
        for attempt in range(3):
            try:
                response = self.client.request(method, url, **kwargs)
                response.raise_for_status()
                return response
            except httpx.HTTPStatusError as exc:
                if attempt == 2 or (exc.response.status_code != 429 and exc.response.status_code < 500):
                    raise
            except httpx.TransportError:
                if attempt == 2:
                    raise
            sleep(0.25 * 2 ** attempt)

    def get_response(self, url, **kwargs):
        """返回完整响应对象，供分片下载读取状态码和范围头。"""
        return self._request("GET", url, **kwargs)

    def get_bytes(self, url, **kwargs):
        """返回本次响应的原始字节供任务解析。"""
        return self._request("GET", url, **kwargs).content

    def get_text(self, url, **kwargs):
        """按响应编码读取文本。"""
        return self._request("GET", url, **kwargs).text

    def get_json(self, url, **kwargs):
        """解析本次响应的 JSON。"""
        return self._request("GET", url, **kwargs).json()

    def post_text(self, url, **kwargs):
        """提交表单并按响应编码读取文本。"""
        return self._request('POST', url, **kwargs).text

    def post_json(self, url, **kwargs):
        """提交请求并解析响应中的 JSON。"""
        return self._request('POST', url, **kwargs).json()
