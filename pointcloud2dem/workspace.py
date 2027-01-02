"""Keep staged outputs on the destination filesystem with normal access after publication."""

import os
import shutil
import tempfile
from contextlib import contextmanager
from uuid import uuid4


@contextmanager
def workspace(parent, prefix):
    # On Windows TemporaryDirectory uses a private ACL. A renamed child keeps
    # it, preventing QGIS or a container running as the destination user from
    # opening the verified files. Inherit the destination's ACL at creation.
    if os.name != "nt":
        with tempfile.TemporaryDirectory(dir=parent, prefix=prefix) as tmp:
            yield tmp
        return
    path = parent / (prefix + uuid4().hex)
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path)
