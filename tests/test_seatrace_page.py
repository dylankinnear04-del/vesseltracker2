"""The SeaTrace console files and the page that shows them."""
import pytest

from tests import seatrace_ref as ref

needs_original = pytest.mark.skipif(not ref.available(), reason="SeaTrace.html not in ~/Downloads")


@needs_original
def test_markup_and_styles_unchanged():
    """SeaTrace's markup and CSS (everything before its data) are untouched, apart from the two text slots.
    The engine and UI scripts carry small, committed changes (git log views/seatrace/)."""
    from webapp import console
    page = console.assemble(ref.blob(), raw=True)
    cut = '<script type="application/json" id="seatrace-data">'
    assert page.split(cut)[0] == ref.original().split(cut)[0]


def test_assemble_escapes_script_end():
    from webapp.console import assemble
    html = assemble('{"name": "</script><b>x"}')
    data = html.split('id="seatrace-data">', 1)[1].split("</script>", 1)[0]
    assert "\\u003c/script>" in data and "{{" not in html


def test_console_files_reread_after_a_change(tmp_path, monkeypatch):
    """A deploy that changes ui.js must show up without restarting the server (no stale in-memory copy)."""
    import os
    import shutil
    from webapp import console
    for f in ("console.html", "engine.js", "ui.js", "addons.js"):
        shutil.copy(console.DIR / f, tmp_path / f)
    monkeypatch.setattr(console, "DIR", tmp_path)
    assert "MARKER-OLD" not in console.assemble('{"events":[],"vessels":[]}')
    ui = tmp_path / "ui.js"
    ui.write_text(ui.read_text() + "\n/* MARKER-NEW */\n")
    st = ui.stat()
    os.utime(ui, (st.st_atime, st.st_mtime + 5))
    assert "MARKER-NEW" in console.assemble('{"events":[],"vessels":[]}')


def test_console_credits_global_fishing_watch_on_the_map_and_method_sheet():
    """GFW's licence (CC BY-NC 4.0) asks for 'Powered by Global Fishing Watch' where its data is shown."""
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / "views" / "seatrace"
    addons, ui = (root / "addons.js").read_text(), (root / "ui.js").read_text()
    assert "L.control.attribution(" in addons and "Powered by Global Fishing Watch" in addons
    assert "Powered by Global Fishing Watch" in ui


def test_console_priority_leaves_out_absent_boosters_like_intel():
    """The console engine scores priority itself: it must follow intel.priority_score (boosters only when present)."""
    import json
    import re
    import shutil
    import subprocess
    from pathlib import Path
    import pytest
    import intel
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    src = (Path(__file__).resolve().parent.parent / "views" / "seatrace" / "engine.js").read_text()
    fn = re.search(r"^  function priScoreOf\(c\) \{.*\}$", src, re.M)
    assert fn, "engine.js has no priScoreOf"
    assert "e.priScore = Math.round(priScoreOf(e.pri) * 100) / 100" in src
    vals = {"resource": 0.9, "capability": 0.75, "strategic": 0.4, "depth": 1.0, "pattern": 1.0,
            "coord": 0.0, "dark": 0.0, "recency": 1.0}
    cases = [vals, {**vals, "coord": 1.0}, {**vals, "dark": 1.0, "coord": 1.0}]
    comps = [[{"key": k, "v": c[k], "w": w} for k, _, w in intel.FACTORS] for c in cases]
    helper = re.search(r"^  function scoreOf\(c\) \{.*\}$", src, re.M).group(0)
    js = helper + "\n" + fn.group(0) + "\nconsole.log(JSON.stringify(" + json.dumps(comps) + ".map(function (c) { return Math.round(priScoreOf(c) * 100) / 100; })));"
    out = json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True, check=True).stdout)
    assert out == [intel.priority_score(c) for c in cases]
