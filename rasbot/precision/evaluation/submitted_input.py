"""Read an ATK input on the queue host only if it still predates submission."""
from datetime import datetime
import hashlib
import os
from pathlib import Path
import sys


def read_at_submission(workspace, relative, submitted):
    workspace = workspace.resolve()
    path = workspace / relative
    try:
        cutoff = datetime.fromisoformat(submitted).timestamp()
        if not path.is_relative_to(workspace) or path.resolve() != path:
            return b''
        with path.open('rb') as stream:
            before = os.fstat(stream.fileno())
            if max(before.st_ctime, before.st_mtime) >= cutoff:
                return b''
            raw = stream.read()
            after = os.fstat(stream.fileno())
            if (not os.path.samestat(after, path.stat()) or before.st_ctime_ns != after.st_ctime_ns
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size):
                return b''
            return raw
    except (FileNotFoundError, NotADirectoryError, ValueError, OverflowError):
        return b''


if __name__ == '__main__':
    raw = read_at_submission(Path(sys.argv[1]), sys.argv[2], sys.argv[3])
    if raw:
        sys.stdout.buffer.write(hashlib.sha256(raw).hexdigest().encode() if sys.argv[4] == 'digest' else raw)
