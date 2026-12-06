"""Pinned, execution-scoped POSIX directory traversal and LocalWorkspaceFiles adapter."""

import asyncio
import hashlib
import os
import stat
import uuid
from pathlib import Path, PurePosixPath


class WorkspacePaths:
    """Execution-scoped POSIX workspace path resolver with O_NOFOLLOW containment."""

    def __init__(self, root: Path) -> None:
        if not root.is_absolute():
            raise ValueError("Workspace root must be absolute")
        self._root = root

    def open_dir(self, parts: tuple[str, ...], *, create: bool) -> int:
        if create:
            self._root.mkdir(parents=True, exist_ok=True, mode=0o700)
        current = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, mode=0o700, dir_fd=current)
                    except FileExistsError:
                        pass
                following = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
                )
                os.close(current)
                current = following
            return current
        except BaseException:
            os.close(current)
            raise

    def parent(self, relative: str, root_execution: str, *, create: bool) -> tuple[int, str]:
        path = PurePosixPath(relative)
        parts = path.parts
        if (
            not root_execution
            or path.is_absolute()
            or len(parts) < 2
            or ".." in parts
            or "\\" in relative
            or "\0" in relative
            or parts[0] != hashlib.sha256(root_execution.encode()).hexdigest()
        ):
            raise PermissionError("Workspace does not belong to this execution")
        return self.open_dir(parts[:-1], create=create), parts[-1]


class LocalWorkspaceFiles:
    """Attempt-scoped WorkspaceFiles adapter with O_NOFOLLOW containment and atomic writes."""

    def __init__(
        self,
        root: Path,
        root_execution_id: str,
        *,
        max_file_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self._paths = WorkspacePaths(root)
        self._root = root
        self._root_execution_id = root_execution_id
        self._prefix = hashlib.sha256(root_execution_id.encode()).hexdigest()
        self._max_file_bytes = max_file_bytes

    def _scoped_relative(self, relative_path: str) -> str:
        cleaned = relative_path.strip()
        if not cleaned or cleaned in {".", "./"}:
            raise PermissionError("File path must name a file inside the execution workspace")
        if cleaned.startswith("/") or "\\" in cleaned or "\0" in cleaned:
            raise PermissionError("Workspace path must be a relative POSIX path")
        posix = PurePosixPath(cleaned)
        if ".." in posix.parts:
            raise PermissionError("Workspace path cannot traverse parent directories")
        return f"{self._prefix}/{posix.as_posix()}"

    def _read_sync(self, relative_path: str) -> bytes:
        scoped = self._scoped_relative(relative_path)
        dir_fd, name = self._paths.parent(scoped, self._root_execution_id, create=False)
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as handle:
                data = handle.read(self._max_file_bytes + 1)
            if len(data) > self._max_file_bytes:
                raise ValueError("Workspace file exceeds configured byte limit")
            return data
        finally:
            os.close(dir_fd)

    def _write_sync(self, relative_path: str, data: bytes) -> None:
        if len(data) > self._max_file_bytes:
            raise ValueError("Workspace file exceeds configured byte limit")
        scoped = self._scoped_relative(relative_path)
        dir_fd, name = self._paths.parent(scoped, self._root_execution_id, create=True)
        tmp_name = f".lumora-tmp-{uuid.uuid4().hex}"
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise
        finally:
            os.close(dir_fd)

    def _walk_dir_fd(self, dir_fd: int, prefix: str, out: list[str]) -> None:
        for entry in sorted(os.listdir(dir_fd)):
            if entry.startswith(".lumora-tmp-"):
                continue
            st = os.lstat(entry, dir_fd=dir_fd)
            if stat.S_ISLNK(st.st_mode):
                continue
            rel = f"{prefix}/{entry}" if prefix else entry
            if stat.S_ISDIR(st.st_mode):
                sub_fd = os.open(entry, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
                try:
                    self._walk_dir_fd(sub_fd, rel, out)
                finally:
                    os.close(sub_fd)
            elif stat.S_ISREG(st.st_mode):
                out.append(rel)

    def _list_sync(self, relative_dir: str) -> tuple[str, ...]:
        cleaned = relative_dir.strip()
        if cleaned in {"", ".", "./"}:
            parts: tuple[str, ...] = (self._prefix,)
            prefix = ""
        else:
            scoped = self._scoped_relative(cleaned)
            parts = PurePosixPath(scoped).parts
            prefix = "/".join(parts[1:])
        try:
            dir_fd = self._paths.open_dir(parts, create=False)
        except FileNotFoundError:
            return ()
        try:
            files: list[str] = []
            self._walk_dir_fd(dir_fd, prefix, files)
            return tuple(sorted(files))
        finally:
            os.close(dir_fd)

    async def read_bytes(self, relative_path: str) -> bytes:
        return await asyncio.to_thread(self._read_sync, relative_path)

    async def write_bytes(self, relative_path: str, data: bytes) -> None:
        await asyncio.to_thread(self._write_sync, relative_path, data)

    async def list_files(self, relative_dir: str = ".") -> tuple[str, ...]:
        return await asyncio.to_thread(self._list_sync, relative_dir)


__all__ = ["LocalWorkspaceFiles", "WorkspacePaths"]
