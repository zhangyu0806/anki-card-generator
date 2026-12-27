"""一批输出全部写好后才保存到目标目录。"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory


def publish_files(sources, output, *, place):
    """按指定顺序保存。失败时只回收本次已移出且未被改动的文件。"""
    published = []
    try:
        for source in sources:
            target = output / source.name
            if target.exists() or target.is_symlink():
                raise FileExistsError("目标文件已存在。请换用空目录或重试。")
            identity = source.stat()
            place(source, target)
            published.append((target, identity))
    except (OSError, KeyboardInterrupt):
        for target, identity in reversed(published):
            try:
                current = target.lstat()
                if (os.path.samestat(identity, current) and identity.st_size == current.st_size
                        and identity.st_mtime_ns == current.st_mtime_ns):
                    target.unlink()
            except OSError:
                # 文件已被移走或锁定。继续回收其他文件，保留原始失败原因。
                continue
        raise


def write_new_files(paths, contents):
    """分份文件暂存于同一卷，主文件最后出现。不得覆盖并发新建的同名文件。"""
    if any(path.exists() or path.is_symlink() for path in paths):
        raise FileExistsError
    output = paths[0].parent
    with TemporaryDirectory(dir=output) as folder:
        staged = []
        for target, content in zip(paths, contents, strict=True):
            source = Path(folder) / target.name
            with source.open("xb") as stream:
                stream.write(content)
            staged.append(source)
        # Windows rename 拒绝覆盖，POSIX rename 会覆盖，改用同卷硬链接独占新建。
        publish_files(reversed(staged), output, place=Path.rename if os.name == "nt" else os.link)
