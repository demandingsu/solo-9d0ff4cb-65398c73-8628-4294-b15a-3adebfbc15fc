"""备用检定台 —— 旧版曲线库写前日志恢复台。

仅依赖 Python 标准库，模块划分：
- models:   WAL 备份段的校验、规范化哈希、操作套用（纯函数）
- storage:  崩溃安全的文件存储（temp + fsync + 原子 rename）
- recovery: 恢复状态机与后台套用线程
- server:   HTTP 路由与网页
"""

__version__ = "1.0.0"
