"""Safe staging of attachment bytes: private temp file, atomic publish.

The filename is untrusted and only shapes the published name; the directory is
created when missing (0o700) and pinned by dir_fd, so symlinks fail closed.
"""

import os
import pathlib
import secrets
import stat
from contextlib import contextmanager

MAX_NAME_LEN = 96  # cap on published names; the extension is kept
FILE_MODE = 0o600  # staged and published files: owner rw, never executable
DIR_MODE = 0o700
_FILE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL


def _sanitize_filename(filename: str) -> str:
    """Reduce an untrusted suggestion to one safe name component."""
    if not isinstance(filename, str):
        raise TypeError("filename must be a str, not a path")
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(c if c.isprintable() else "_" for c in base).strip(". ")
    if len(os.fsencode(cleaned)) > MAX_NAME_LEN:
        suffix = pathlib.Path(cleaned).suffix
        if len(os.fsencode(suffix)) > 16:
            suffix = ""
        stem = cleaned.removesuffix(suffix)
        while len(os.fsencode(stem + suffix)) > MAX_NAME_LEN:
            stem = stem[:min(len(stem) - 1, MAX_NAME_LEN)]
        cleaned = (stem + suffix).strip(". ")
    if not cleaned:
        raise ValueError(f"filename has no usable safe name: {filename!r}")
    return cleaned


def _open_directory(directory: pathlib.Path, *, create: bool) -> int:
    """Open target directory, creating missing parts 0o700.

    Component-wise openat(O_NOFOLLOW) rejects symlinks anywhere in the path
    and pins later operations to the returned descriptor."""
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise NotImplementedError("Safe attachment storage requires openat and O_NOFOLLOW")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(directory.anchor or ".", flags)
    try:
        for part in directory.parts:
            if part == directory.anchor:
                continue
            if part == "..":
                raise ValueError("Parent traversal is not allowed")
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, DIR_MODE, dir_fd=fd)
                except FileExistsError:
                    pass
                nxt = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _unlink(dir_fd: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=dir_fd)
    except FileNotFoundError:
        pass


@contextmanager
def staged_attachment(directory: pathlib.Path, filename: str):
    """Stage bytes privately, then make them visible atomically.

    Yields (stream, publish): stream is a writable binary file (0o600) whose
    bytes stay invisible until publish() is called inside the with block. It
    flushes and fsyncs, links the completed bytes in under a unique sanitized
    name derived from the untrusted filename, closes the stream, and returns
    the published pathlib.Path (repeated calls return the same path). Without
    publish, the temp file is removed when the block ends; conflicting names
    get a "_N" suffix and nothing is ever overwritten or followed.
    """
    dir_path = pathlib.Path(directory)
    safe_name = _sanitize_filename(filename)
    dir_fd = _open_directory(dir_path, create=True)
    try:
        temp = f".staged-{secrets.token_hex(8)}.tmp"
        fd = os.open(temp, _FILE_FLAGS | os.O_NOFOLLOW, FILE_MODE, dir_fd=dir_fd)
        try:
            stream = os.fdopen(fd, "wb")
        except BaseException:
            os.close(fd)
            _unlink(dir_fd, temp)
            raise
        published, final_name, done = False, "", False

        def publish() -> pathlib.Path:
            nonlocal published, final_name
            if published:
                return dir_path / final_name
            if done or stream.closed:
                raise RuntimeError("publish() requires the open staged stream")
            stream.flush()
            os.fsync(stream.fileno())
            current = _open_directory(dir_path, create=False)
            try:
                if not os.path.sameopenfile(dir_fd, current):
                    raise OSError("Attachment directory changed during transfer")
            finally:
                os.close(current)
            owned = os.fstat(stream.fileno())
            stem, dot, ext = safe_name.rpartition(".")
            stem, ext = (stem, f".{ext}") if dot else (safe_name, "")
            stem = stem[: max(1, MAX_NAME_LEN - len(ext) - 5)]
            for attempt in range(1, 1000):
                candidate = safe_name if attempt == 1 else f"{stem}_{attempt}{ext}"
                try:
                    os.link(temp, candidate, src_dir_fd=dir_fd, dst_dir_fd=dir_fd,
                            follow_symlinks=False)
                except FileExistsError:
                    continue
                claimed = os.stat(candidate, dir_fd=dir_fd, follow_symlinks=False)
                if not stat.S_ISREG(claimed.st_mode) or (
                    claimed.st_dev, claimed.st_ino) != (owned.st_dev, owned.st_ino):
                    _unlink(dir_fd, candidate)
                    raise OSError(f"staged file tampered with; refusing {candidate!r}")
                published, final_name = True, candidate
                _unlink(dir_fd, temp)
                stream.close()
                return dir_path / candidate
            raise FileExistsError(f"no unique name available for {safe_name!r}")

        try:
            yield stream, publish
        finally:
            done = True
            try:
                stream.close()
            finally:
                if not published:
                    _unlink(dir_fd, temp)
    finally:
        os.close(dir_fd)
