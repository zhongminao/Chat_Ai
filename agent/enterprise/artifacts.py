"""Workspace-relative artifact names and bounded, descriptor-based Pod reads."""
import os
import stat
from contextlib import ExitStack

MAX_FILE_BYTES = 4 * 1024 * 1024


class ArtifactTooLarge(ValueError):
    pass


def artifact_parts(path):
    if path.startswith('/workspace/'):
        path = path[len('/workspace/'):]
    parts = path.split('/')
    if (len(path.encode()) > 1024 or any(not part or part in ('.', '..') or len(part.encode()) > 255
                                         for part in parts)
            or '\\' in path or any(not char.isprintable() for char in path)):
        raise ValueError('Invalid artifact path')
    return parts


def read_artifact(root, path):
    parts = artifact_parts(path)
    # Directory descriptors pin each parent; never resolve or follow a symlink.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open(root, directory_flags)
        stack.callback(os.close, directory)
        for part in parts[:-1]:
            directory = os.open(part, directory_flags, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=directory)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise FileNotFoundError('Not an ordinary artifact')
            if info.st_size > MAX_FILE_BYTES:
                raise ArtifactTooLarge
            data = stream.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                raise ArtifactTooLarge
            return data
