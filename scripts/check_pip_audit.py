"""Verify pip-audit's report and exit code, including the temporary Pillow exception."""
import argparse
import json
from pathlib import Path
import re


CVE = "CVE-2026-137940"
ADVISORY_IDS = {CVE, "GHSA-rr9w-vmjp-9cg9"}


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._+!-]+", value):
        raise ValueError("Malformed package, version or advisory identifier")
    return value


def check_report(text, status):
    """Return True only for the one warning. Fail closed on incomplete results."""
    if status not in (0, 1):
        raise ValueError(f"pip-audit failed with exit code {status}")
    report = json.loads(text, object_pairs_hook=_unique_keys)
    if not isinstance(report, dict) or set(report) != {"dependencies", "fixes"} or report["fixes"] != []:
        raise ValueError("Unexpected pip-audit report format or fixes")
    dependencies = report["dependencies"]
    if not isinstance(dependencies, list) or not dependencies:
        raise ValueError("No dependencies audited")
    seen = set()
    warning = False
    for package in dependencies:
        if not isinstance(package, dict) or set(package) != {"name", "version", "vulns"}:
            raise ValueError("Skipped or incomplete dependency in pip-audit report")
        name = _identifier(package["name"]).lower()
        version = _identifier(package["version"])
        if name in seen or not isinstance(package["vulns"], list):
            raise ValueError(f"Duplicate or invalid dependency record for {name}")
        seen.add(name)
        for finding in package["vulns"]:
            if not isinstance(finding, dict) or set(finding) - {"id", "aliases", "fix_versions", "description"}:
                raise ValueError(f"Malformed advisory for {name}")
            identifier = _identifier(finding.get("id"))
            aliases = finding.get("aliases")
            if not isinstance(aliases, list) or not all(isinstance(item, str) for item in aliases):
                raise ValueError(f"Missing or invalid aliases for {identifier}")
            if (warning or (name, version) != ("pillow", "13.0.0")
                    or not {identifier, *aliases} <= ADVISORY_IDS):
                raise ValueError(f"Blocking advisory for {name} {version}: {identifier}")
            if finding.get("fix_versions") != []:
                raise ValueError(f"Review {CVE}: a fix is available or fix information is missing")
            warning = True
    if status != int(warning):
        raise ValueError("pip-audit exit code does not match the report")
    return warning


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("status", type=int)
    args = parser.parse_args()
    try:
        warning = check_report(args.report.read_text(encoding="utf-8"), args.status)
    except (ValueError, OSError) as error:
        print(f"::error title=pip-audit::{error}")
        return 1
    if warning:
        print(f"::warning title=pip-audit::Pillow 13.0.0 — {CVE}. "
              "ImageMath is unused. CI requires an update as soon as a fix is listed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
