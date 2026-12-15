import importlib.util
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("verify_setup", ROOT / "app/services/postgresql_setup.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_packaged_setup_is_identical():
    module.verify_postgresql_setup(lambda name: (ROOT / name).read_bytes())


@pytest.mark.parametrize("name", ["scripts/setup_postgresql.sh", "app/scripts/setup_postgresql.sh"])
@pytest.mark.parametrize("failure", ["missing", "changed", "empty"])
def test_postgresql_setup_rejects_mismatch(name, failure):
    pair = {"scripts/setup_postgresql.sh": b"demo\n", "app/scripts/setup_postgresql.sh": b"demo\n"}
    if failure == "missing":
        del pair[name]
    else:
        pair[name] = b"demo\r\n" if failure == "changed" else b""
    with pytest.raises(ValueError, match="setup_postgresql"):
        module.verify_postgresql_setup(pair.__getitem__)
