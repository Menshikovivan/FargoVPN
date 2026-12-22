"""Verify the CI exception with synthetic reports and no network calls."""
import importlib.util
import json
from pathlib import Path
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_pip_audit.py"
spec = importlib.util.spec_from_file_location("check_pip_audit", SCRIPT)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)
CVE = "CVE-2026-137940"
GHSA = "GHSA-rr9w-vmjp-9cg9"


def report(**changes):
    finding = {"id": CVE, "aliases": [GHSA], "fix_versions": []}
    package = {"name": "pillow", "version": "13.0.0", "vulns": [finding]}
    package.update(changes)
    return {"dependencies": [package], "fixes": []}


@pytest.mark.parametrize("identifier,alias", [(CVE, GHSA), (GHSA, CVE)])
def test_unfixed_pillow_warning_is_visible(tmp_path, monkeypatch, capsys, identifier, alias):
    data = report(vulns=[{"id": identifier, "aliases": [alias], "fix_versions": []}])
    path = tmp_path / "report.json"
    path.write_text(json.dumps(data))
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), str(path), "1"])
    assert audit.main() == 0
    log = capsys.readouterr().out
    assert "::warning" in log and CVE in log and "Pillow 13.0.0" in log


def test_complete_clean_report_passes_without_a_warning():
    assert audit.check_report(json.dumps(report(vulns=[])), 0) is False


@pytest.mark.parametrize("data,status", [
    (report(), 0),
    (report(), 2),
    (report(vulns=[]), 1),
    (report(name="other"), 1),
    (report(version="13.0.1"), 1),
    (report(skip_reason="unavailable"), 1),
    (report(vulns=[{"id": CVE, "aliases": [], "fix_versions": ["13.0.1"]}]), 1),
    (report(vulns=[{"id": CVE, "aliases": []}]), 1),
    (report(vulns=[{"id": CVE, "aliases": [], "fix_versions": None}]), 1),
    (report(vulns=[{"id": CVE, "aliases": ["CVE-2026-99999"], "fix_versions": []}]), 1),
    (report(vulns=[{"id": "CVE-2026-99999", "aliases": [], "fix_versions": []}]), 1),
    (report(vulns=report()["dependencies"][0]["vulns"] * 2), 1),
    ({"dependencies": [{"name": "pillow", "skip_reason": "unavailable"}], "fixes": []}, 0),
    ({"dependencies": [], "fixes": []}, 0),
])
def test_every_other_finding_or_audit_error_blocks(data, status):
    with pytest.raises(ValueError):
        audit.check_report(json.dumps(data), status)


@pytest.mark.parametrize("raw", ["", "not-json", '{"dependencies": [], "dependencies": [], "fixes": []}'])
def test_malformed_report_blocks(raw):
    with pytest.raises(ValueError):
        audit.check_report(raw, 1)
