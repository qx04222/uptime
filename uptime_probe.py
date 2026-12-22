#!/usr/bin/env python3
"""uptime_probe — fleet uptime monitoring (10-min cron, public repo).

This repo is PUBLIC so its GHA minutes are free. Privacy model:
- Probe targets come from the MONITOR_TARGETS secret (JSON, same schema as
  monitor_targets.json), never committed. A local monitor_targets.json
  (gitignored) works as fallback for dev runs.
- Logs print labels only, never URLs — public run logs carry no infra info.
- The rolling "[Uptime] sites down" issue lives in the PRIVATE repo named by
  ISSUE_REPO, written via the fine-grained PAT in GH_TOKEN (issues r/w on that
  repo only). Without the token, issue tracking is skipped and only Lark fires.

A site is UP only on a 2xx/3xx final status (redirects are followed). A 4xx is DOWN:
a stopped or unbound service answers 404. A failed probe is retried once.
Outages and recoveries are announced per site; which sites are already down is kept
in the rolling issue's body. Always exits 0 — outages are reported
via issue/Lark, not run status, so the public run history reveals nothing.
"""
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
TARGETS_FILE = os.path.join(HERE, "monitor_targets.json")
ISSUE_TITLE = "[Uptime] sites down"
REPO = os.environ.get("ISSUE_REPO", "qx04222/railway-audit")
TIMEOUT = 15
RETRY_DELAY = 5
STATE_PREFIX = "<!-- uptime-down:"
STATE_SUFFIX = " -->"


def load_targets():
    raw = os.environ.get("MONITOR_TARGETS", "").strip()
    if raw:
        return json.loads(raw).get("uptime_urls", [])
    if os.path.exists(TARGETS_FILE):
        return json.load(open(TARGETS_FILE)).get("uptime_urls", [])
    print("no MONITOR_TARGETS secret and no local monitor_targets.json — nothing to probe")
    return []


def probe_once(url):
    """Return (ok, detail)."""
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "fleet-uptime/1.0"})
    try:
        r = urllib.request.urlopen(req, timeout=TIMEOUT)
        code = r.status
    except urllib.error.HTTPError as e:
        code = e.code
    except Exception as e:  # noqa: BLE001 — any connection/timeout error = down
        return (False, type(e).__name__)
    return (200 <= code < 400, f"HTTP {code}")


def probe(url):
    """probe_once, retried once after RETRY_DELAY before a site counts as down."""
    ok, detail = probe_once(url)
    if ok:
        return ok, detail
    time.sleep(RETRY_DELAY)
    return probe_once(url)


def gh(args, capture=True):
    try:
        p = subprocess.run(["gh"] + args, capture_output=capture, text=True, timeout=30)
        return p.returncode, (p.stdout or "").strip()
    except (subprocess.TimeoutExpired, OSError):
        return 1, ""


def have_issue_token():
    return bool(os.environ.get("GH_TOKEN", "").strip())


def find_open_issue():
    """Return (number, body) of the rolling issue, or (None, "")."""
    rc, out = gh(["issue", "list", "--repo", REPO, "--state", "open",
                  "--search", f'"{ISSUE_TITLE}" in:title', "--json", "number,title,body",
                  "--jq", f'[.[] | select(.title=="{ISSUE_TITLE}")][0] // empty'])
    if rc != 0 or not out:
        return None, ""
    issue = json.loads(out)
    return str(issue["number"]), issue.get("body") or ""


def issue_body(down):
    lines = [f"🔴 {lbl} — {detail}\n  {url}" for lbl, url, detail in down]
    state = json.dumps([lbl for lbl, _u, _d in down], ensure_ascii=False)
    return ("**站点不可达**（自动探活，恢复后自动关闭）：\n\n" + "\n".join(lines)
            + f"\n\n{STATE_PREFIX}{state}{STATE_SUFFIX}")


def down_labels(body):
    """Labels the rolling issue already reports as down."""
    for line in body.splitlines():
        if line.startswith(STATE_PREFIX) and line.endswith(STATE_SUFFIX):
            try:
                return json.loads(line[len(STATE_PREFIX):-len(STATE_SUFFIX)])
            except ValueError:
                break
    # Issues written before the state marker existed: "🔴 label — detail".
    return [line[2:].rsplit(" — ", 1)[0] for line in body.splitlines() if line.startswith("🔴 ")]


def notify(title, lines, color, url=None):
    try:
        sys.path.insert(0, HERE)
        import lark_notify
        lark_notify._send_card(lark_notify._build_card(title, lines, color=color, url=url))
    except Exception as e:  # noqa: BLE001
        print("notify skipped:", e)


def create_issue(body):
    args = ["issue", "create", "--repo", REPO, "--title", ISSUE_TITLE, "--body", body,
            "--label", "uptime"]
    rc, url = gh(args)
    if rc != 0:
        gh(["label", "create", "uptime", "--repo", REPO, "--color", "B60205"])
        rc, url = gh(args)
    return url if rc == 0 else None


def main():
    dry = "--dry-run" in sys.argv
    urls = load_targets()
    down, up_labels = [], set()
    for u in urls:
        ok, detail = probe(u["url"])
        status = "UP" if ok else "DOWN"
        # label only — this log is public
        print(f"  {status:4} {u['label']:20} ({detail})")
        if ok:
            up_labels.add(u["label"])
        else:
            down.append((u["label"], u["url"], detail))

    if dry:
        print("\n--- would report as down ---\n" + ("\n".join(f"{l} — {d}" for l, _u, d in down) or "none"))
        return

    use_issues = have_issue_token()
    if not use_issues:
        print("no GH_TOKEN — skipping issue tracking (notification only, repeats every run)")
    existing, old_body = find_open_issue() if use_issues else (None, "")
    previous = down_labels(old_body)
    new = [(lbl, detail) for lbl, _u, detail in down if lbl not in previous]
    recovered = [lbl for lbl in previous if lbl in up_labels]

    issue_url = None
    if use_issues:
        if new and existing:
            gh(["issue", "comment", existing, "--repo", REPO,
                "--body", "\n".join(f"🔴 新增宕机：{lbl} — {detail}" for lbl, detail in new)])
        if recovered:
            gh(["issue", "comment", existing, "--repo", REPO,
                "--body", "\n".join(f"✅ 已恢复：{lbl}" for lbl in recovered)])
        if down and existing:
            gh(["issue", "edit", existing, "--repo", REPO, "--body", issue_body(down)])
        elif down:
            issue_url = create_issue(issue_body(down))
        elif existing:
            gh(["issue", "close", existing, "--repo", REPO, "--reason", "completed"])

    if new:
        notify("🔴 站点宕机", [f"{lbl} — {detail}" for lbl, detail in new], "red", issue_url)
    if recovered:
        notify("✅ 站点恢复", recovered, "green")
    print(f"{len(down)} down, {len(new)} newly down, {len(recovered)} recovered")


if __name__ == "__main__":
    main()
