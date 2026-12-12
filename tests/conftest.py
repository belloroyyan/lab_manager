import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import pytest
from labmanager.context import AppContext
from labmanager.identity import PlainProtector
from labmanager.paths import AppPaths


@pytest.fixture
def ctx(tmp_path):
    """A complete application context living entirely inside a temp folder."""
    paths = AppPaths(tmp_path, tmp_path / "ws", tmp_path / "ad", tmp_path / "id")
    c = AppContext.create(paths, protector=PlainProtector(), home=tmp_path)
    c.identity.create("pw", "UNI", "Lab", "039")
    c.identity.generate_key()
    return c
