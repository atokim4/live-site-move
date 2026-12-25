"""The DNS "panels" of the test world. livemove calls this as its hook: python dnsctl.py old|new|registrar < change.json"""
import json, os, sys, time
from pathlib import Path

RUN = Path(os.environ.get("LSM_RUN", "/tmp/lsm-run"))


def write_zone(side, zone, records):
    """records: {"name type": [ttl, [values]]}"""
    store = RUN / side / "zones" / f"{zone}.json"
    store.write_text(json.dumps(records))
    lines = [f"$ORIGIN {zone}.", f"@ 60 IN SOA ns.{zone}. admin.{zone}. {int(time.time() * 1000) % 4000000000} 60 60 600 1",
             f"@ 60 IN NS ns.{zone}."]
    for key, (ttl, values) in records.items():
        name, typ = key.split()
        lines += [f"{name} {ttl} IN {typ} {v}" for v in values]
    tmp = RUN / side / f"{zone}.tmp"
    tmp.write_text("\n".join(lines) + "\n")
    tmp.rename(RUN / side / "zones" / f"{zone}.zone")


def read_zone(side, zone):
    f = RUN / side / "zones" / f"{zone}.json"
    return json.loads(f.read_text()) if f.exists() else {}


def delegate(zone, side):
    (RUN / "registry").mkdir(exist_ok=True)
    f = RUN / "registry" / zone
    f.with_suffix(".tmp").write_text(side)
    f.with_suffix(".tmp").rename(f)


if __name__ == "__main__":
    change = json.load(sys.stdin)
    if sys.argv[1] == "registrar":
        delegate(change["zone"], change["set"][0]["values"][0])
    else:
        recs = read_zone(sys.argv[1], change["zone"])
        for r in change["set"]:
            recs[f"{r['name']} {r['type']}"] = [r["ttl"], r["values"]]
        write_zone(sys.argv[1], change["zone"], recs)
