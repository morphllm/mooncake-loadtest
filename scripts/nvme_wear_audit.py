#!/usr/bin/env python3
"""Read-only NVMe provenance audit: evidence that wear or usage counters were reset or firmware reflashed."""
import glob
import json
import os
import subprocess
import sys

PEL_TYPES = {1: "smart-snapshot", 2: "fw-commit", 3: "timestamp-change", 4: "power-on-reset", 5: "nss-hw-error",
             6: "ns-change", 7: "format-start", 8: "format-done", 9: "sanitize-start", 10: "sanitize-done",
             11: "set-feature", 12: "telemetry", 13: "thermal-excursion"}


def nvme(*args):
    r = subprocess.run(["nvme", *args, "-o", "json"], capture_output=True, text=True)
    try:
        return json.loads(r.stdout)
    except ValueError:
        return {"error": (r.stderr or r.stdout).strip()[:160]}


def find(obj, *names):
    """First value whose key matches one of names, searching nested dicts/lists (nvme-cli renames keys across versions)."""
    want = {n.lower().replace(" ", "_") for n in names}
    stack = [obj]
    while stack:
        o = stack.pop()
        if isinstance(o, dict):
            for k, v in o.items():
                if k.lower().replace(" ", "_") in want:
                    return v
                stack.append(v)
        elif isinstance(o, list):
            stack.extend(o)
    return None


def audit(ctrl, out):
    dev = f"/dev/{ctrl}"
    report = {"ctrl": ctrl}
    smart = nvme("smart-log", dev)
    poh = smart.get("power_on_hours")
    host_tb = round(smart.get("data_units_written", 0) * 512e3 / 1e12, 1)
    report["smart"] = {k: smart.get(k) for k in ("power_on_hours", "power_cycles", "unsafe_shutdowns", "percent_used",
                                                 "avail_spare", "media_errors", "num_err_log_entries", "controller_busy_time")}
    report["smart"]["host_written_tb"] = host_tb
    report["smart"]["host_read_tb"] = round(smart.get("data_units_read", 0) * 512e3 / 1e12, 1)
    idc = nvme("id-ctrl", dev)
    report["id"] = {k: idc.get(k) for k in ("mn", "sn", "fr", "vid", "ssvid", "ver")}
    fw = nvme("fw-log", dev)
    report["fw_slots"] = fw
    st = nvme("self-test-log", dev)
    entries = [e for e in (find(st, "result", "list") or []) if isinstance(e, dict)]
    hours = [find(e, "power_on_hours", "poh") for e in entries if (find(e, "self_test_result", "result") or 15) & 0xF != 0xF]
    hours = [h for h in hours if isinstance(h, int)]
    report["self_tests"] = {"count": len(hours), "max_poh": max(hours) if hours else None,
                            "poh_above_current": [h for h in hours if poh is not None and h > poh]}
    en = nvme("endurance-log", dev, "--group-id=1")
    if "error" in en:
        report["endurance"] = en
    else:
        media = en.get("media_units_written") or 0
        report["endurance"] = {"percent_used": en.get("percent_used"), "endurance_estimate_gb": en.get("endurance_estimate"),
                               "host_written_tb": round((en.get("data_units_written") or 0) * 512e3 / 1e12, 1),
                               "media_written_tb": round(media * 512e3 / 1e12, 1)}
    raw = os.path.join(out, f"{ctrl}-pel.bin")
    subprocess.run(["nvme", "persistent-event-log", dev, "--action=1", "-b"], stdout=open(raw, "wb"), stderr=subprocess.DEVNULL)
    pel = nvme("persistent-event-log", dev, "--action=0")
    events = find(pel, "events", "event_list") or []
    counts, notable = {}, []
    for e in events if isinstance(events, list) else []:
        t = find(e, "event_type", "type")
        name = PEL_TYPES.get(t, str(t))
        counts[name] = counts.get(name, 0) + 1
        if name in ("fw-commit", "format-start", "format-done", "sanitize-start", "sanitize-done", "timestamp-change"):
            notable.append({"type": name, "poh": find(e, "power_on_hours", "poh"), "timestamp": find(e, "event_timestamp", "timestamp")})
    report["persistent_events"] = {"counts": counts, "notable": notable[-12:]} if counts else (pel if "error" in pel else {"raw_bin": raw})
    json.dump({"smart": smart, "fw": fw, "self_test": st, "endurance": en, "pel": pel}, open(os.path.join(out, f"{ctrl}-raw.json"), "w"), indent=1)
    return report


def main():
    out = sys.argv[1] if len(sys.argv) > 1 else "/var/tmp/nvme-wear-audit"
    os.makedirs(out, exist_ok=True)
    reports = [audit(os.path.basename(c), out) for c in sorted(glob.glob("/sys/class/nvme/nvme*"))]
    json.dump(reports, open(os.path.join(out, "summary.json"), "w"), indent=1)
    for r in reports:
        s, e, t = r["smart"], r["endurance"], r["self_tests"]
        print(f"{r['ctrl']} {r['id'].get('sn')} fw {r['id'].get('fr')} poh {s['power_on_hours']} used {s['percent_used']}% "
              f"hostW {s['host_written_tb']}TB mediaW {e.get('media_written_tb')}TB endur% {e.get('percent_used')} "
              f"selftests {t['count']} maxPOH {t['max_poh']} rollback {t['poh_above_current'] or 'none'}")
        print(f"   events {r['persistent_events'].get('counts', r['persistent_events'])} notable {r['persistent_events'].get('notable', '')}")
    print(f"raw: {out}")


if __name__ == "__main__":
    main()
