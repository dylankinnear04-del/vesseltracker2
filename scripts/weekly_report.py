"""The weekly "This week" update (the briefing's step 2) as {"title", "body"} JSON for a GitHub issue.

    python scripts/weekly_report.py [group] [window] > report.json

Reads the prebuilt console data (all ships, last 30 days by default), adds today's ISA contract areas the way the
website does when it serves the page (they are never stored), and runs the console's own engine on it with node
(scripts/weekly_report.js), so tiers and places match the site. The body is empty when nothing happened."""
from __future__ import annotations

import gzip
import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def report(group: str = "all", window: str = "30d", zones: list | None = None, node: str | None = None,
           path: Path | None = None) -> dict:
    from webapp import data
    from webapp import seatrace_export as sx
    meta = json.loads(gzip.decompress((path or data.prebuilt_path(group, window)).read_bytes()))
    blob = meta["blob"]
    if blob is None:
        return {"title": "", "body": ""}
    blob["zones"] = sx.zones_list(data.isa_zones() if zones is None else zones)
    node = node or shutil.which("node")
    if not node:
        raise SystemExit("node is needed to run the console engine (scripts/weekly_report.js)")
    out = subprocess.run([node, str(ROOT / "scripts" / "weekly_report.js"), "-"], input=sx.to_json(blob),
                         capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


if __name__ == "__main__":
    print(json.dumps(report(*sys.argv[1:3])))
