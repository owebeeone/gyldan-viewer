"""File helpers shared by the build tools."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat


def remove_tree(path: Path):
    """Remove a build directory, including read-only files such as Git objects.

    Links and Windows junctions inside it are removed, never followed. A file
    that still cannot be removed raises, so a build never runs over leftovers.
    """
    if not path.exists() and not path.is_symlink():
        return

    def clear_read_only(function, name, _error):
        os.chmod(name, stat.S_IWRITE)
        function(name)

    shutil.rmtree(path, onexc=clear_read_only)
