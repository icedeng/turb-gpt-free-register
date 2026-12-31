"""收集 service.sh 启动的 WebUI 输出，按本地日期和字节数分卷。"""

import fcntl
import os
import sys
from datetime import date
from pathlib import Path
from typing import BinaryIO


def _last_number(directory: Path, day: str) -> int:
    prefix = f"webui-{day}."
    numbers = (path.stem[len(prefix):] for path in directory.glob(f"{prefix}*.log"))
    return max((int(n) for n in numbers if n.isdecimal()), default=1)


def _open_volume(directory: Path, day: str, number: int, capacity: int, needed: int):
    while True:
        path = directory / f"webui-{day}.{number:03d}.log"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        stream = os.fdopen(fd, "ab")
        try:
            # 同一项目有多个运行实例时，不共用正在写入的分卷。
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            stream.close()
        else:
            size = os.fstat(fd).st_size
            if size + needed <= capacity:
                link = directory / f".webui-current.{os.getpid()}"
                link.unlink(missing_ok=True)
                link.symlink_to(path.name)
                link.replace(directory / "webui-current.log")
                return stream, number, size
            stream.close()
        number += 1


def write_logs(source: BinaryIO, directory: Path, capacity: int, console: BinaryIO | None = None):
    day = ""
    number = size = 0
    stream = None
    try:
        for line in source:
            today = date.today().isoformat()
            if day != today:
                day = today
                number = _last_number(directory, day)
                if stream is not None:
                    stream.close()
                    stream = None

            # 普通行整体换卷。只有单行本身超限时才分段，避开 UTF-8 续字节。
            start = 0
            while start < len(line):
                end = min(len(line), start + capacity)
                while start < end < len(line) and line[end] & 0xC0 == 0x80:
                    end -= 1
                if end == start:
                    end = start + capacity
                length = end - start
                if stream is None or size + length > capacity:
                    if stream is not None:
                        stream.close()
                        number += 1
                    stream, number, size = _open_volume(directory, day, number, capacity, length)
                stream.write(line[start:end])
                stream.flush()
                size += length
                start = end
            if console is not None:
                console.write(line)
                console.flush()
    finally:
        if stream is not None:
            stream.close()


if __name__ == "__main__":
    folder, megabytes = sys.argv[1:]
    write_logs(sys.stdin.buffer, Path(folder), int(megabytes) * 1024**2, sys.stdout.buffer)
