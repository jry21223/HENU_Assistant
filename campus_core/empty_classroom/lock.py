"""文件锁模块（兼容重导出）。"""

from __future__ import annotations

from campus_core.file_lock import FileLock, lock_path_for

__all__ = ["FileLock", "lock_path_for"]
