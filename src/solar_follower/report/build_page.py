#!/usr/bin/env python3
"""
Assemble the strategy report page: the three template parts + the exported dataset.

Kept in the repo rather than generated ad hoc so the page is reproducible -- the exporter
emitting JSON is useless on its own if the thing that renders it lives in a scratch
directory. `page/` holds the parts (styles, markup, charts); this stitches them around the
JSON that solar_follower.report.strategy_viz produces.

  python3 -m solar_follower.report.strategy_viz --out viz.json
  python3 -m solar_follower.report.build_page --data viz.json --out report.html
"""
from __future__ import annotations
import argparse, os

HERE = os.path.dirname(os.path.abspath(__file__))
PARTS = ("head.html", "body.html", "script.html")


def build(data_path: str, page_dir: str | None = None) -> str:
    page_dir = page_dir or os.path.join(HERE, "page")
    with open(data_path) as f:
        data = f.read()
    parts = []
    for name in PARTS:
        with open(os.path.join(page_dir, name)) as f:
            parts.append(f.read())
    head, body, script = parts
    # the dataset goes between the markup and the charts that read it
    return (head + body
            + '<script type="application/json" id="vizdata">' + data + "</script>\n"
            + script)


def main():
    ap = argparse.ArgumentParser(description="Assemble the strategy report HTML")
    ap.add_argument("--data", required=True, help="JSON from solar_follower.report.strategy_viz")
    ap.add_argument("--page-dir", default=None)
    ap.add_argument("--out", default="report.html")
    args = ap.parse_args()
    html = build(args.data, args.page_dir)
    with open(args.out, "w") as f:
        f.write(html)
    print(f"wrote {args.out} ({len(html) / 1e6:.2f} MB)")


if __name__ == "__main__":
    main()
