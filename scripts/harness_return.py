"""Worker-side return writer. Run with -I -B from the assigned worktree only."""

import hashlib
from pathlib import Path
import re
import stat
import sys


def _hash(root, name):
    parts = name.split("/")
    if (not re.fullmatch(r"[A-Za-z0-9_./-]+", name) or len(parts) < 2
            or any(not p or p.startswith(".") or p.endswith(".") for p in parts)):
        raise ValueError
    path = root
    for part in parts:
        path /= part
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_return(token, job, paths):
    root = Path.cwd().resolve()
    if (not re.fullmatch("[a-f0-9]{32}", token) or not re.fullmatch("[a-z][a-z0-9_-]{0,23}", job)
            or root.name != "job-" + job or root.parent.name != "wt-" + token
            or root.parent.parent.name != ".agent-local" or not paths or paths != sorted(set(paths))):
        raise ValueError
    data = " ".join([token, job, *(_hash(root, name) for name in paths)])
    with (root / ".harness-return").open("xb") as output:
        output.write(data.encode("ascii"))


def main(args):
    try:
        token, job, *paths = args
        write_return(token, job, paths)
    except (OSError, ValueError):
        print("Check the assigned worktree, files and prior return.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
