from __future__ import annotations

import sys
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1] / "app"
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))

# The independent routing workflow keeps its own copy of panel_release_guard.py.
# Extend only its legacy, local GitHub HTTP simulator with newer release API calls.
import pytest


@pytest.fixture(autouse=True, scope="module")
def draft_release_endpoints(request):
    if request.module.__name__.split(".")[-1] != "panel_release_guard":
        yield
        return
    from github_draft_fixture import add_draft_endpoints
    with pytest.MonkeyPatch.context() as patch:
        add_draft_endpoints(patch, request.module.GitHub)
        yield
