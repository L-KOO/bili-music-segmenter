"""把文件/目录移入回收站，而不是直接删除。

设计目标：
- 删除是不可逆的，切歌流程会删源录播和切片，一旦有 bug 就永久丢失
- 回收站目录保留最近 N 天的内容，超期自动清理，不会无限增长

配置（环境变量，可放在 .env）：
    TRASH_DIR       回收站根目录，默认 /inaseg/.trash
    TRASH_KEEP_DAYS 保留天数，默认 3；设为 0 表示永久保留
    TRASH_ENABLED   设为 0 可关闭（退回直接删除），默认开启

用法：
    from utils.trash import move_to_trash, move_files_to_trash
    move_to_trash('/path/to/file.mp4')
    move_files_to_trash(['/a.mp4', '/b.mp4'])
"""

import logging
import os
import shutil
import time

# 默认值与 .env.example 保持一致
DEFAULT_TRASH_DIR = '/inaseg/.trash'
DEFAULT_KEEP_DAYS = 3


def _enabled() -> bool:
    return os.environ.get('TRASH_ENABLED', '1').strip() not in ('0', 'false', 'False', 'no')


def _trash_root() -> str:
    return os.environ.get('TRASH_DIR', DEFAULT_TRASH_DIR)


def _keep_days() -> int:
    try:
        return int(os.environ.get('TRASH_KEEP_DAYS', str(DEFAULT_KEEP_DAYS)))
    except ValueError:
        return DEFAULT_KEEP_DAYS


def _dated_dir() -> str:
    """按天分目录，方便按时间找回来，也方便过期清理。"""
    return os.path.join(_trash_root(), time.strftime('%Y-%m-%d'))


def _unique_path(dst: str) -> str:
    """目标已存在时加序号，避免覆盖同名旧文件。"""
    if not os.path.exists(dst):
        return dst
    base, ext = os.path.splitext(dst)
    n = 1
    while True:
        cand = f'{base}.{n}{ext}'
        if not os.path.exists(cand):
            return cand
        n += 1


def purge_expired() -> None:
    """清理超过保留天数的回收站目录。失败不影响主流程。"""
    keep = _keep_days()
    if keep <= 0:
        return
    root = _trash_root()
    if not os.path.isdir(root):
        return
    cutoff = time.time() - keep * 86400
    for name in os.listdir(root):
        p = os.path.join(root, name)
        if not os.path.isdir(p):
            continue
        try:
            # 目录名是 YYYY-MM-DD，直接解析比看 mtime 可靠
            day = time.mktime(time.strptime(name, '%Y-%m-%d'))
        except (ValueError, OverflowError):
            continue
        if day < cutoff:
            try:
                shutil.rmtree(p)
                logging.info(['回收站已过期清理', p])
            except Exception as e:
                logging.warning(['回收站清理失败', p, repr(e)])


def move_to_trash(path: str, reason: str = '') -> bool:
    """把单个文件/目录移入回收站。

    返回 True 表示已处理（移入成功或本来就不存在）。
    失败时返回 False，由调用方决定是否退回删除。
    """
    if not path or not os.path.exists(path):
        return True

    if not _enabled():
        # 显式关闭时保持原行为
        try:
            if os.path.isdir(path):
                shutil.rmtree(path)
            else:
                os.remove(path)
            return True
        except Exception as e:
            logging.error(['删除失败', path, repr(e)])
            return False

    try:
        dest_dir = _dated_dir()
        os.makedirs(dest_dir, exist_ok=True)
        dst = _unique_path(os.path.join(dest_dir, os.path.basename(path.rstrip('/'))))
        # 同分区是 rename（瞬间完成）；跨分区 shutil.move 会自动 copy+delete
        shutil.move(path, dst)
        logging.info(['已移入回收站', path, '->', dst, reason])
        purge_expired()
        return True
    except Exception as e:
        logging.error(['移入回收站失败', path, repr(e)])
        return False


def move_files_to_trash(paths, reason: str = '') -> int:
    """批量移入回收站，返回成功数量。"""
    ok = 0
    for p in paths:
        if move_to_trash(p, reason):
            ok += 1
    return ok
