"""Linux file grants. Only the local UI chooses the directory and rights."""

import os
import secrets
import stat
from dataclasses import dataclass
from pathlib import Path

LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True)
class FileGrant:
    directory: str = ""
    read: bool = False
    write: bool = False

    def access(self, operation: str, name: str, content: str = "") -> str:
        if not self.directory or not {"read": self.read, "write": self.write}.get(
            operation
        ):
            raise PermissionError("请先在应用权限中授权此操作")
        path = Path(name)
        if path.is_absolute() or not path.name or ".." in path.parts:
            raise PermissionError("文件路径必须相对于授权目录且不能包含 ..")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(self.directory, flags)
        try:
            for part in path.parts[:-1]:
                child = os.open(part, flags, dir_fd=directory)
                os.close(directory)
                directory = child
            if operation == "read":
                fd = os.open(
                    path.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                with os.fdopen(fd, "rb") as stream:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise PermissionError("只允许读取普通文件")
                    data = stream.read(LIMIT + 1)
                if len(data) > LIMIT:
                    raise ValueError("文件超过 4 MiB")
                return data.decode("utf-8")

            data = content.encode("utf-8")
            if len(data) > LIMIT:
                raise ValueError("文件超过 4 MiB")
            # Replace a directory entry atomically. Never follow or truncate a linked target.
            temp = ".dify-" + secrets.token_hex(16)
            fd = os.open(
                temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory
            )
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                os.replace(temp, path.name, src_dir_fd=directory, dst_dir_fd=directory)
            except BaseException:
                os.unlink(temp, dir_fd=directory)
                raise
            return name
        finally:
            os.close(directory)
