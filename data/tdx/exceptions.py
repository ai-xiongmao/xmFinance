"""模块异常体系。"""

from __future__ import annotations


class TdxError(Exception):
    """所有异常的基类。"""


class TdxNotInstalled(TdxError):
    """通达信目录不存在或不是有效安装目录。"""


class DataFileMissing(TdxError):
    """请求的证券在本地没有对应数据文件（未下载/已退市）。"""


class SymbolError(TdxError, ValueError):
    """证券代码无法解析或市场推断失败。"""


class ParseError(TdxError):
    """文件内容不符合预期格式。"""
