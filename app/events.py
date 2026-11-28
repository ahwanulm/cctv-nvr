#!/usr/bin/env python3
"""Motion/alarm events helper: python3 events.py [limit]  -> JSON list"""
import datetime
import json
import os
import sys

CREDS = os.environ.get("EZVIZ_ENV_FILE", "/opt/cctv/ezviz.env")


def load():
    d = {}
    with open(CREDS, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            d[k.strip()] = v.strip().strip('"').strip("'")
    return d


def main():
    limit = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    cfg = load()
    from pyezviz import EzvizClient

    c = EzvizClient(cfg["EZVIZ_USER"], cfg["EZVIZ_PASS"])
    c.login()
    raw = c.get_alarminfo(cfg["EZVIZ_SN"], limit=limit)

    alarms = (raw or {}).get("alarms") or []
    out = []
    for a in alarms[:limit]:
        pic = a.get("picUrl") or ""
        tm = a.get("alarmStartTime") or a.get("startTime") or ""
        out.append({
            "time": tm,
            "type": a.get("alarmType"),
            "name": a.get("alarmName") or a.get("relationName") or "",
            "pic": pic,
        })
    print(json.dumps(out, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print(json.dumps([{"error": str(e)[:200]}]))
