from celery import Celery
import subprocess
import logging
import json
import os
import time
# 1. 导入 random 模块用于生成随机数
import random

from utils.util import retry
from utils.trash import move_to_trash


class SourceGone(BaseException):
    """源文件已不存在，重试没有任何意义。

    故意继承 BaseException：utils.util.retry 只捕获 Exception，
    所以它会直接穿透重试装饰器 —— 不消耗 15 次重试、不 sleep 5~30 分钟、
    立即把 -c 1 的唯一 worker 槽位让给下一个任务。
    """


def media_paths(cmd):
    """从 biliup 的 argv 里取出真正的文件参数。

    cmd 形如 ['biliup','upload','/a.mp4','/b.mp4','--title=x','-l=qn']：
    前两个是程序名与子命令，其余以 '-' 开头的都是参数（-l=qn 是单横线）。
    """
    return [str(x) for x in cmd[2:] if not str(x).startswith('-')]



import glob
import re

"""加固 ensure_media：目录被改名时自动找回，而不是直接放弃任务。

背景：upload_requeue.py 为避免重复上传，会把 inaupload/<名> 改名成
inaupload/<名>.retry<epoch>。改名后队列里的旧任务 cmd.txt 仍指向旧路径，
ensure_media 用精确路径判断会误判 SourceGone，日志打「源文件已不在，放弃」。

这是设计上的取舍（让旧任务快速失败），但它会误伤：
- 正常排队的任务，在 requeue 改名后被当成文件丢失
- 竞态窗口内 worker 刚取走的任务，文件已被移走

本加固做的事：路径找不到时，尝试在同级目录里找 <basename>.retry* 或
<basename>.resume*，找到就把 cmd 内所有路径就地改写为新路径，任务继续跑。

这样即使 requeue 与 worker 撞车，任务也不会被无谓丢弃，而是接着传。
仍保留 SourceGone：只有「改名后也找不到」才真放弃（那才是文件真没了）。
"""

import glob
import os
import re


# 与 upload_requeue.py / upload_resume.py 保持一致的改名后缀
_SUFFIX_RE = re.compile(r'(\.(?:retry|resume)\d+)+$')


def _strip_suffix(name):
    """去掉 .retry<epoch> / .resume<epoch> 后缀。"""
    return _SUFFIX_RE.sub('', name)


def _find_relocated(old_dir):
    """旧目录不存在时，找它的改名版本。返回新路径或 None。"""
    parent = os.path.dirname(old_dir)
    base = os.path.basename(old_dir)
    if not parent or not base:
        return None

    # 先看自己是不是已经带后缀（重复 requeue 的情形）
    stripped = _strip_suffix(base)
    pattern = os.path.join(parent, stripped + '.retry*')
    cands = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    if cands:
        return cands[0]

    pattern = os.path.join(parent, stripped + '.resume*')
    cands = sorted(glob.glob(pattern), key=os.path.getmtime, reverse=True)
    if cands:
        return cands[0]
    return None


def relocate_cmd(cmd):
    """把 cmd 里指向已改名目录的路径改写到新位置。

    返回 (new_cmd, moved)：
      new_cmd 是改写后的命令（可能原样返回）
      moved   是 {旧目录: 新目录} 的映射，空表示没改动
    """
    paths = [str(x) for x in cmd[2:] if not str(x).startswith('-')]
    if not paths:
        return cmd, {}

    # 收集需要搬迁的旧目录 -> 新目录
    moved = {}
    for p in paths:
        d = os.path.dirname(p)
        if not d or os.path.isdir(d):
            continue
        if d in moved:
            continue
        newd = _find_relocated(d)
        if newd:
            moved[d] = newd

    if not moved:
        return cmd, {}

    # 改写命令里所有受影响的路径
    new_cmd = []
    for x in cmd:
        sx = str(x)
        for oldd, newd in moved.items():
            if sx.startswith(oldd + '/'):
                sx = newd + sx[len(oldd):]
                break
        new_cmd.append(sx)
    return new_cmd, moved


def ensure_media(cmd):
    """校验文件是否都在。

    找不到时先尝试在改名后的目录（.retry* / .resume*）里找回 ——
    upload_requeue.py 为避免重复上传会改名，旧任务 cmd 指向旧路径，
    若直接判 SourceGone 会把仍存在的文件误判为丢失。
    返回可能被改写过的 cmd（调用方需用返回值）。
    """
    paths = media_paths(cmd)
    if not paths:
        raise SourceGone('cmd 里没有文件参数')

    missing = [p for p in paths if not os.path.isfile(p)]
    if not missing:
        return cmd

    # 尝试找回改名后的目录
    new_cmd, moved = relocate_cmd(cmd)
    if moved:
        new_paths = [str(x) for x in new_cmd[2:] if not str(x).startswith('-')]
        still = [p for p in new_paths if not os.path.isfile(p)]
        if not still:
            logging.warning([
                '目录已改名，任务已就地切换路径继续',
                {os.path.basename(k): os.path.basename(v)
                 for k, v in moved.items()}])
            return list(new_cmd)

    raise SourceGone('%d/%d 个文件已不存在（例：%s）'
                     % (len(missing), len(paths), missing[0]))


def cleanup_dir(cmd):
    """只在目录里一个 mp4 都不剩时才删，避免误删还没处理完的内容。"""
    paths = media_paths(cmd)
    if not paths:
        return
    d = os.path.dirname(paths[0])
    if not os.path.isdir(d):
        return
    left = [n for n in os.listdir(d) if n.lower().endswith('.mp4')]
    if left:
        logging.warning(['目录里还有 %d 个 mp4，不清理' % len(left), d])
        return
    try:
        move_to_trash(d, '上传完成-清理目录')
    except Exception as e:
        logging.error(['清理目录失败', d, repr(e)])

app = Celery('tasks', broker='sqla+sqlite:///celerydb.sqlite')

# 两次上传之间的间隔（秒）。原来这 38 分钟是 sleep 在 utils/process.py 里、
# 挡在分割之前的，等于每场白白浪费 38 分钟；现在改成上一场传完之后再等，
# 分割/切片照常跑，不占用机器时间。可用环境变量 UPLOAD_INTERVAL 覆盖。
UPLOAD_INTERVAL = int(os.environ.get('UPLOAD_INTERVAL', '2400'))

# 单次 biliup 上传的硬超时（秒）。
# 原来 subprocess.run 没有 timeout：网络僵死时 biliup 会永久阻塞在
# futex 等待，retry 装饰器根本得不到执行机会，整个 worker 卡死。
# 实测 2026-12-04 卡了 8 小时，两个 TCP 连接 tx_queue 积压 700KB/1.8MB 不动。
# 默认 3 小时（正常一场 30 个切片约 20~40 分钟，3 小时足够宽松）。
UPLOAD_TIMEOUT = int(os.environ.get('UPLOAD_TIMEOUT', str(3 * 3600)))

# 2. 生成 5分钟(300秒) 到 30分钟(1800秒) 之间的随机秒数
#    random.randint(a, b) 会返回 [a, b] 区间内的整数（包含边界值）
random_timeout = random.randint(300, 1800)

# 3. 将随机秒数传入 retry 装饰器的 timeout 参数
@retry(times=15, timeout=random_timeout, exceptions=(Exception,))  # 注意：Exception 后加逗号，避免被当作单个元素而非元组
def retry_upload(cmd):
    # 每次重试前都校验：文件没了就没必要重试。
    # 返回的 cmd 可能已改写（目录被 requeue 改名时）。
    cmd = ensure_media(cmd)
    # timeout 必须有：biliup 在网络僵死时会永久阻塞，没有超时则 worker 死住。
    # 超时抛 TimeoutExpired，被 retry 装饰器当普通 Exception 捕获后重试。
    try:
        result = subprocess.run(cmd, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT,
                                timeout=UPLOAD_TIMEOUT)
    except subprocess.TimeoutExpired:
        logging.warning([
            'biliup 上传超时（%d 秒），杀掉子进程并重试' % UPLOAD_TIMEOUT,
            os.path.basename(os.path.dirname(cmd[2])) if len(cmd) > 2 else ''
        ])
        # subprocess.run 超时会自动 kill 子进程，这里只需抛出以触发 retry
        raise Exception('upload timeout after %d s' % UPLOAD_TIMEOUT)
    if result.returncode != 0:
        logging.warning('biliup failed... retrying.')
        raise Exception('upload failed.')
    

@app.task
def add(cmd):
    cmd = json.loads(cmd)
    try:
        retry_upload(cmd)
    except SourceGone as e:
        # 跳过：不重试、不 sleep(UPLOAD_INTERVAL)，立刻把 worker 让给下一个任务
        logging.warning(['skip: 源文件已不在，放弃这个任务', str(e)])
        cleanup_dir(cmd)
        return
    logging.info([cmd, 'completed.'])
    logging.info(['moving to trash', cmd[2]])
    # 上传成功的切片移入回收站，不直接删除（万一下错稿件还能找回来）
    try:
        move_to_trash(os.path.dirname(cmd[2]), '上传成功')
    except Exception as e:
        logging.error(f'Failed to move directory to trash {os.path.dirname(cmd[2])}: {str(e)}')
    # 这一场传完之后再等 UPLOAD_INTERVAL，然后才轮到下一场。
    # celery worker 是 -c 1 串行的，所以这就是「上一场传完 → 等 40 分钟 → 传下一场」。
    logging.info([
        'upload done, waiting', UPLOAD_INTERVAL,
        'seconds before the next upload'])
    time.sleep(UPLOAD_INTERVAL)