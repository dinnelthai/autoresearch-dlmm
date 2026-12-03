#!/usr/bin/env bash
# One-command unattended health, stream freshness, Paper experiment & disk inspector.
set -eu
cd "$(dirname "$0")/.."

LIVE_PORT="${LIVE_PORT:-8788}"
EXTRA_LIVE_PORT="${EXTRA_LIVE_PORT:-8789}"
WEB_PORT="${WEB_PORT:-8790}"

python3 - "$LIVE_PORT" "$EXTRA_LIVE_PORT" "$WEB_PORT" << 'PYEOF'
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

live_port, extra_port, web_port = [int(x) for x in sys.argv[1:4]]
root = Path.cwd()
data_dir = root / "data"
now_ms = int(time.time() * 1000)

def http_get(port: int, path: str):
    url = f"http://127.0.0.1:{port}{path}"
    req = urllib.request.Request(url, headers={"Host": f"127.0.0.1:{port}"})
    try:
        with urllib.request.urlopen(req, timeout=2.5) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except Exception as e:
        return None, str(e)

print("=" * 72)
print(f"autoresearch-dlmm Live Operations Status  ({time.strftime('%Y-%m-%d %H:%M:%S %Z')})")
print("=" * 72)

# 1. Endpoint & Lock Health
print("\n[1] HTTP Services & Writer Locks")
for label, port in [("Collector #1", live_port), ("Collector #2 (optional)", extra_port), ("Flow Terminal", web_port)]:
    code, payload = http_get(port, "/health")
    if code == 200 and isinstance(payload, dict):
        pool = payload.get("pool", "-")
        seq = payload.get("sequence", payload.get("apiVersion", "-"))
        print(f"  UP    127.0.0.1:{port:<5d} | {label:<23s} | pool={pool} | seq/ver={seq}")
    else:
        tag = "IDLE " if "optional" in label else "DOWN "
        print(f"  {tag} 127.0.0.1:{port:<5d} | {label:<23s} | ({payload})")

locks = sorted(data_dir.glob("live/*/writer.lock")) + sorted(data_dir.glob("paper-auto/*/writer.lock"))
if locks:
    for lk in locks:
        pid_txt = lk.read_text(encoding="utf-8", errors="ignore").strip()
        alive = False
        if pid_txt.isdigit():
            try:
                os.kill(int(pid_txt), 0)
                alive = True
            except OSError:
                alive = False
        state_str = "ALIVE" if alive else "STALE_LOCK!"
        print(f"  LOCK  {lk.relative_to(root)} -> PID {pid_txt or '?'} [{state_str}]")

# 2. Per-Pool Collector Streams & Paper Experiments
pools = []
code_p, paper_pools = http_get(web_port, "/api/terminal/paper-pools")
if code_p == 200 and isinstance(paper_pools, dict):
    pools = paper_pools.get("pools") or []
if not pools and (data_dir / "live").is_dir():
    pools = sorted(p.name for p in (data_dir / "live").iterdir() if (p / "state.json").is_file())

if pools:
    print("\n[2] Pool Streams & Paper Experiment Diagnostics")
for p in pools:
    print(f"\n  --- Pool: {p} ---")
    st_file = data_dir / "live" / p / "state.json"
    if st_file.is_file():
        try:
            st = json.loads(st_file.read_text(encoding="utf-8"))
            streams = st.get("streams") or {}
            for sname, s in sorted(streams.items()):
                status = s.get("status", "UNKNOWN")
                rec = s.get("receivedAt")
                age = f"{(now_ms - rec)/1000:.0f}s ago" if isinstance(rec, int) else "n/a"
                ev = s.get("evidence") or {}
                slot = ev.get("slot") or "-"
                extra = ""
                if status in ("BLOCKED", "PARTIAL"):
                    reason = s.get("reason") or ev.get("historyStatus") or "UNKNOWN"
                    script = s.get("failedScript")
                    detail = s.get("detail")
                    extra = f" | reason={reason}"
                    if script:
                        extra += f" ({script})"
                    if detail:
                        extra += f" | detail={detail}"
                print(f"    stream {sname:<22s}: {status:<20s} | age={age:<9s} | slot={slot}{extra}")
        except Exception as e:
            print(f"    [warn] could not read {st_file}: {e}")
    else:
        print(f"    [warn] no state.json yet at data/live/{p}/state.json")

    code_d, diag = http_get(web_port, f"/api/terminal/diagnostics?pool={p}")
    if code_d == 200 and isinstance(diag, dict) and isinstance(diag.get("paper"), dict):
        pd = diag["paper"]
        act = pd.get("active")
        exp = pd.get("experiment")
        if not act or not exp:
            print("    paper: NO_EXPERIMENT")
        else:
            dec_y = exp.get("decimalsY") or 9
            unit = "USDC" if dec_y == 6 else "SOL"
            scale = 10 ** dec_y
            last_rec = ((exp.get("last") or {}).get("proof") or {}).get("receivedAt")
            gap_budget = (exp.get("policy") or {}).get("maxGapSeconds", 180)
            age_s = None
            if isinstance(last_rec, str):
                try:
                    from datetime import datetime
                    ts = datetime.fromisoformat(last_rec.replace("Z", "+00:00")).timestamp()
                    age_s = max(0.0, time.time() - ts)
                except Exception:
                    pass
            grace_str = f"{max(0.0, gap_budget - age_s):.0f}s left of {gap_budget}s maxGap" if age_s is not None else f"maxGap={gap_budget}s"
            print(f"    paper: id={exp.get('id')} | running={act.get('running')} | snaps={exp.get('snapshotCount')} | gaps={exp.get('gapCount',0)} | {grace_str}")
            for row in exp.get("rows") or []:
                pt = row.get("latest") or {}
                nav = int(pt.get("navYRaw", "0")) / scale if str(pt.get("navYRaw", "")).lstrip("-").isdigit() else 0.0
                fees = int(pt.get("totalFeeMarkYRaw", "0")) / scale if str(pt.get("totalFeeMarkYRaw", "")).lstrip("-").isdigit() else 0.0
                rsn = row.get("adaptiveReason") or row.get("reason") or "-"
                print(f"      row {row.get('mode', '?'):<9s}: status={row.get('status','?'):<12s} | NAV={nav:,.4f} {unit} | fees={fees:,.4f} {unit} | note={rsn}")
            if pd.get("lastFeatureError"):
                fe = pd["lastFeatureError"]
                print(f"      [feature-warn] reason={fe.get('reason')} detail={fe.get('detail')}")

# 3. Storage & Recent Blocked Events
print("\n[3] Disk Footprint & Recent Blocked Log Events")
raw_dir = data_dir / "raw"
if raw_dir.is_dir():
    sub_count = sum(1 for _ in raw_dir.iterdir())
    du = subprocess.run(["du", "-sh", str(raw_dir)], capture_output=True, text=True, timeout=10)
    size_human = du.stdout.split()[0] if du.returncode == 0 and du.stdout.strip() else "?"
    warn = "  [WARN: >50,000 capture dirs — export Parquet & archive old captures soon]" if sub_count > 50000 else ""
    print(f"  data/raw : {size_human} across {sub_count:,} capture items{warn}")
else:
    print("  data/raw : (not created yet)")

latest_log = data_dir / "run-logs" / "latest"
if latest_log.exists():
    blocked_lines = []
    for lf in sorted(latest_log.glob("*.log")):
        try:
            lines = lf.read_text(encoding="utf-8", errors="ignore").splitlines()[-200:]
            for ln in lines:
                if '"BLOCKED"' in ln or '"FAILED"' in ln or "Error" in ln:
                    blocked_lines.append((lf.name, ln[:200]))
        except Exception:
            pass
    print(f"  latest logs: {latest_log.resolve().relative_to(root)} ({len(blocked_lines)} recent alert lines)")
    for fname, ln in blocked_lines[-5:]:
        print(f"    [{fname}] {ln}")
print("=" * 72)
PYEOF
