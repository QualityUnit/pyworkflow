"""
File-system helpers for the local storage backends (file, SQLite).

Workflow data (inputs, results, hook payloads, hook token digests) must not be
readable by other local users, and a directory another user can write to must
not let them redirect our writes with planted symlinks. These helpers:

- create directories with mode 0700 and refuse an existing directory owned by
  another (non-root) user;
- create files with mode 0600;
- write whole files atomically (temporary file + ``os.replace``), which
  replaces a planted symlink instead of writing through it;
- append without following a symlink (``O_NOFOLLOW``).

Existing files and directories keep their permissions; a directory that other
users can access gets a warning.
"""

import contextlib
import os
import stat
import tempfile
from pathlib import Path
from typing import IO

from loguru import logger

PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)


def _check_dir_owner(path: Path) -> None:
    """Refuse a directory owned by another user (root is trusted)."""
    if not hasattr(os, "getuid"):
        return  # no POSIX ownership (Windows)
    st = path.stat()
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(f"Storage path is not a directory: {path}")
    uid = os.getuid()
    if st.st_uid not in (uid, 0):
        raise PermissionError(
            f"Storage directory {path} is owned by another user (uid {st.st_uid}); "
            "refusing to use it. Use a directory owned by the current user."
        )
    if st.st_mode & 0o077:
        logger.warning(
            f"Storage directory {path} is accessible to other users "
            f"(mode {stat.S_IMODE(st.st_mode):o}); consider chmod 700"
        )


def ensure_private_dir(path: Path) -> None:
    """Create ``path`` (and missing parents) with mode 0700, or check an existing one.

    Missing parent directories are created with mode 0700 as well. An existing
    ``path`` must be a directory owned by the current user or root.

    Raises:
        PermissionError: If ``path`` is owned by another user
        NotADirectoryError: If ``path`` exists but is not a directory
    """
    path = Path(path)
    missing: list[Path] = []
    current = path
    while not current.exists() and current != current.parent:
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        with contextlib.suppress(FileExistsError):
            directory.mkdir(mode=PRIVATE_DIR_MODE)
    _check_dir_owner(path)


def ensure_private_file(path: Path) -> None:
    """Create ``path`` as an empty file with mode 0600 if it does not exist.

    Does not follow a symlink at ``path``. An existing file is left as is.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC
    try:
        fd = os.open(path, flags, PRIVATE_FILE_MODE)
    except FileExistsError:
        return
    os.close(fd)


def atomic_write_text(path: Path, text: str) -> None:
    """Replace the contents of ``path`` with ``text`` atomically, mode 0600.

    The text goes to a new temporary file (created ``O_EXCL``, mode 0600) in
    the same directory, which is then renamed over ``path``. Readers never see
    a partial file, and a symlink at ``path`` is replaced, not followed.
    """
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def open_private_append(path: Path) -> IO[str]:
    """Open ``path`` for appending text, creating it with mode 0600.

    Raises:
        OSError: If ``path`` is a symlink (``ELOOP``), on platforms with
            ``O_NOFOLLOW``
    """
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | _O_NOFOLLOW | _O_CLOEXEC
    fd = os.open(path, flags, PRIVATE_FILE_MODE)
    return os.fdopen(fd, "a", encoding="utf-8")
