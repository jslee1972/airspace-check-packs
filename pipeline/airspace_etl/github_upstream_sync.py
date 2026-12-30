"""Automated upstream GitHub repository monitor & official-endpoint discovery.

Tracks key open-source drone airspace repositories on GitHub during the weekly
scheduled workflow to maximize coverage while strictly respecting commercial
licensing:
  - UASGeoZones/ED-318 (MIT): tracks schema updates
  - xelemir/safeFLY (Apache-2.0): extracts official European NAA endpoint URLs
  - mradeck/skycheck-project (monitor-only, no code copied): tracks official EU URL changes
  - openAIP/openaip-openair-parser (MIT): tracks parser releases
  - planeur-net/airspace (monitor-only): tracks French AIRAC update cadence

Outputs `upstream_sync_report.json` and a Markdown summary for GitHub Actions.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

UA = "AirspaceCheckUpstreamSync/1.0 (+com.jsleex95.drone)"

TRACKED_REPOS = [
    {
        "repo": "UASGeoZones/ED-318",
        "license": "MIT",
        "mode": "schema_sync",
        "purpose": "EUROCAE ED-318 official GeoZones JSON schema",
    },
    {
        "repo": "xelemir/safeFLY",
        "license": "Apache-2.0",
        "mode": "endpoint_discovery",
        "purpose": "22 European national aviation authority official API endpoints",
    },
    {
        "repo": "mradeck/skycheck-project",
        "license": "NONE (monitor only — no code/data copied)",
        "mode": "url_change_monitor",
        "purpose": "Detects when European government UAS feed URLs change",
    },
    {
        "repo": "openAIP/openaip-openair-parser",
        "license": "MIT",
        "mode": "tool_monitor",
        "purpose": "OpenAIR parser releases (note: OpenAIP data itself is CC BY-NC-SA and excluded)",
    },
    {
        "repo": "planeur-net/airspace",
        "license": "NONE (monitor only)",
        "mode": "airac_cadence_monitor",
        "purpose": "French AIRAC airspace update date reference",
    },
]

_URL_RE = re.compile(r'https://[A-Za-z0-9._~:/?#\[\]@!$&()*+,;=%-]+')


def _gh_get(path: str) -> Any:
    headers = {"User-Agent": UA, "Accept": "application/vnd.github+json"}
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(f"https://api.github.com/{path}", headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _raw_get(repo: str, path: str) -> str:
    req = urllib.request.Request(
        f"https://raw.githubusercontent.com/{repo}/HEAD/{path}",
        headers={"User-Agent": UA},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _discover_safefly_endpoints() -> Dict[str, List[str]]:
    """Extract official government endpoint URLs from Apache-2.0 xelemir/safeFLY."""
    discovered: Dict[str, List[str]] = {}
    try:
        tree = _gh_get("repos/xelemir/safeFLY/git/trees/HEAD?recursive=1")
        services = [
            t["path"]
            for t in tree.get("tree", [])
            if t["path"].startswith("safeFLY/Services/")
            and t["path"].endswith("Service.swift")
            and not any(
                skip in t["path"]
                for skip in ("Weather", "KpIndex", "DIPUL", "Network", "ProtectedAreas")
            )
        ]
        for svc_path in sorted(services):
            country = Path(svc_path).stem.replace("Service", "")
            try:
                src = _raw_get("xelemir/safeFLY", svc_path)
                urls = sorted({
                    u.rstrip('",);\\')
                    for u in _URL_RE.findall(src)
                    if not any(
                        bad in u.lower()
                        for bad in ("github.com", "apple.com", "w3.org", "opengis.net")
                    )
                })
                if urls:
                    discovered[country] = urls
            except Exception:
                continue
    except Exception as exc:
        discovered["_error"] = [str(exc)]
    return discovered


def run_sync(out_path: Path, summary_path: Path | None = None) -> Dict[str, Any]:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    repo_states: List[Dict[str, Any]] = []

    for entry in TRACKED_REPOS:
        repo = entry["repo"]
        info: Dict[str, Any] = dict(entry)
        try:
            meta = _gh_get(f"repos/{repo}")
            commits = _gh_get(f"repos/{repo}/commits?per_page=1")
            latest_sha = commits[0]["sha"][:10] if isinstance(commits, list) and commits else None
            latest_msg = (
                commits[0]["commit"]["message"].splitlines()[0][:100]
                if isinstance(commits, list) and commits
                else None
            )
            info.update({
                "pushed_at": meta.get("pushed_at"),
                "latest_sha": latest_sha,
                "latest_commit_msg": latest_msg,
                "status": "ok",
            })
        except Exception as exc:
            info.update({"status": "error", "error": str(exc)})
        repo_states.append(info)

    safefly_endpoints = _discover_safefly_endpoints()

    report = {
        "checked_at_utc": now_iso,
        "tracked_repos": repo_states,
        "discovered_official_endpoints": safefly_endpoints,
        "commercial_compliance_note": (
            "OpenAIP (CC BY-NC-SA) and DFS dipul (CC BY-ND 4.0) are excluded from "
            "redistributed packs. Only commercial-safe official government endpoints "
            "registered in config/sources.yaml are built into signed packs."
        ),
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[UPSTREAM-SYNC] Checked {len(repo_states)} repos, discovered "
        f"{len([k for k in safefly_endpoints if not k.startswith('_')])} EU official service endpoints -> {out_path}"
    )

    if summary_path is not None:
        lines = [
            "## Upstream GitHub Airspace Sync Report",
            f"Checked at: `{now_iso}`",
            "",
            "| Repository | License | Latest Commit | Last Push | Mode |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
        for r in repo_states:
            lines.append(
                f"| `{r['repo']}` | {r['license']} | `{r.get('latest_sha', '-')}` | "
                f"{r.get('pushed_at', '-')} | `{r['mode']}` |"
            )
        lines.append("")
        lines.append(
            f"Discovered official EU NAA endpoints from `xelemir/safeFLY` (Apache-2.0): "
            f"**{len([k for k in safefly_endpoints if not k.startswith('_')])} countries**"
        )
        with open(summary_path, "a", encoding="utf-8") as sf:
            sf.write("\n".join(lines) + "\n")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync & monitor upstream GitHub airspace repos")
    parser.add_argument("--out", default="dist/release_packs/upstream_sync_report.json")
    args = parser.parse_args()
    repo_root = Path(__file__).resolve().parents[2]
    summary_env = os.environ.get("GITHUB_STEP_SUMMARY")
    run_sync(
        out_path=repo_root / args.out,
        summary_path=Path(summary_env) if summary_env else None,
    )


if __name__ == "__main__":
    main()
