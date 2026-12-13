"""The weekly GitHub issue (scripts/weekly_report.py) runs the console engine on the prebuilt data."""
import shutil

import pytest

node = shutil.which("node") or (shutil.which("node", path="/opt/anaconda3/bin"))


@pytest.mark.skipif(not node, reason="node not installed")
def test_weekly_report_matches_the_briefing_step():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import weekly_report
    path = Path(__file__).resolve().parent.parent / "prebuilt" / "all_30d.json.gz"
    if not path.exists():
        pytest.skip("no prebuilt console data")
    r = weekly_report.report(zones=[], node=node, path=path)       # no ISA call in tests
    assert r["title"].startswith("This week: ") and "(week to " in r["title"]
    if r["body"]:
        assert "detection" in r["body"] and "vesseltracker-v2.streamlit.app" in r["body"]
        assert "undefined" not in r["body"] and "NaN" not in r["body"]
