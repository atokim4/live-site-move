"""Reads the final host directly (files, MySQL, IMAP) and compares it with what clients were promised.

Shares no code with livemove on purpose.
"""
import collections, hashlib, imaplib, json, os, re, subprocess, time
import pymysql
from .servers import IMAP, IP, RUN
from .site import PASSWORD, PHP, USERS


def check(s, side, log_path):
    domain = s.domain
    promised = [json.loads(l) for l in open(log_path)]
    by = collections.defaultdict(list)
    for p in promised:
        by[p["kind"]].append(p)
    bad = collections.defaultdict(list)
    site = f"{RUN}/{side}/www/{s.name(side)}"
    con = pymysql.connect(host=IP[side], port=s.port(side), user="root", database=s.db, charset="utf8mb4",
                          init_command="SET time_zone='+00:00'")
    cur = con.cursor()

    def rows(q):
        cur.execute(q)
        return cur.fetchall()

    # orders, their items and photos
    have = collections.Counter(t for (t,) in rows("SELECT token FROM orders"))
    want = {p["token"]: p for p in by["order"]}
    bad["orders_lost"] = [t for t in want if have[t] == 0]
    bad["orders_doubled"] = [t for t, n in have.items() if n > 1]
    unsure = {p["token"] for p in by["unknown"]}
    bad["orders_unexplained"] = [t for t in have if t not in want and t not in unsure]
    bad["unknown"] = [p["token"] + " " + p["why"] for p in by["unknown"]] + [p["token"] + " gave up" for p in by["gave_up"]]
    bad["crash"] = [p["who"] for p in by["crash"]]
    items = {t: n for t, n in rows("SELECT o.token, COUNT(i.id) FROM orders o LEFT JOIN order_items i ON i.order_id=o.id GROUP BY o.token")}
    bad["items_wrong"] = [t for t, p in want.items() if t in items and items[t] != (1 if p.get("seeded") else 2)]
    logged = {t: n for t, n in rows("SELECT o.token, COUNT(l.id) FROM orders o LEFT JOIN order_log l ON l.order_id=o.id GROUP BY o.token")}
    bad["trigger_wrong"] = [t for t, n in logged.items() if n != have[t]]
    paths = collections.defaultdict(list)
    for t, p in rows("SELECT o.token, u.path FROM uploads u JOIN orders o ON o.id=u.order_id"):
        paths[t].append(p)
    deleted = {p["token"] for p in by["photo_deleted"] if p["found"]}
    for t, p in want.items():
        if not p["photo"] or t in deleted:
            if paths[t]:
                bad["photos_back"].append(t)
            continue
        if t not in have:
            continue
        ok = len(paths[t]) == 1 and paths[t][0].startswith(site + "/") and os.path.isfile(paths[t][0])
        if not ok or hashlib.sha256(open(paths[t][0], "rb").read()).hexdigest() != p["photo"]:
            bad["photos_lost"].append(t)
    notes = collections.defaultdict(list)
    for t, b in rows("SELECT token, body FROM notes"):
        notes[t].append(b)
    for p in by["note"]:
        got = notes[p["token"]]
        if not got:
            bad["notes_lost"].append(p["token"])
        elif got != [p["body"]]:
            bad["notes_wrong"].append((p["token"], got))
    sms = collections.Counter(open(f"{RUN}/sms-{domain}.log").read().split())
    bad["sms_missing"] = [t for t, p in want.items() if not p.get("seeded") and have[t] and not sms[t]]
    bad["sms_doubled"] = [t for t, n in sms.items() if n > 1]

    # the serialized settings must still open in PHP, with every path pointing here
    val = rows("SELECT v FROM settings WHERE k='site'")[0][0]
    code = ('$v=unserialize(stream_get_contents(STDIN));$t=$v?unserialize($v["theme"]):0;'
            'echo json_encode([$v["upload_dir"]??0,$t["logo"]??0,$t["deep"]["path"]??0,$t["note"]??0,$v["url"]??0]);')
    out = json.loads(subprocess.run([PHP, "-r", code], input=val.encode(), capture_output=True).stdout)
    if out != [f"{site}/public/uploads", f"{site}/public/uploads/лого.png", site, "it's 5€", f"http://{s.name(side)}/"]:
        bad["settings_broken"].append(out)
    # changing addresses in a row must not touch its "last changed" time, whatever time zone the servers live in
    bad["dates_wrong"] = [t for t, a, b in rows("SELECT o.token, o.updated_at, u.touched FROM orders o LEFT JOIN uploads u ON u.order_id=o.id")
                          if t in want and want[t].get("seeded") and {str(x)[:19] for x in (a, b) if x} != {"2024-11-05 10:00:00"}]
    con.close()

    # mail
    gone = {p["token"] for p in by["mail_deleting"]}         # may be gone
    deleted_mail = {p["token"] for p in by["mail_deleted"]}  # must be gone
    for u in USERS:
        c = imaplib.IMAP4(IP[side], IMAP, timeout=60)
        c.login(f"{u}@{s.name(side)}", PASSWORD)
        where, facts = collections.defaultdict(list), {}
        for row in c.list()[1]:
            name = re.search(rb'"/" (.*)$', row).group(1).decode()
            c.select(name, True)
            typ, data = c.fetch("1:*", "(FLAGS INTERNALDATE BODY.PEEK[])")
            for r in data:
                if isinstance(r, tuple):
                    head, body = r[1].split(b"\r\n\r\n", 1)
                    token = re.search(rb"X-Token: (\S+)", head).group(1).decode()
                    where[token].append((name, b"\\Flagged" in r[0]))
                    facts[token] = (hashlib.sha256(body).hexdigest(), time.mktime(imaplib.Internaldate2tuple(r[0])),
                                    sorted(f.decode() for f in re.search(rb"FLAGS \((.*?)\)", r[0]).group(1).split()
                                           if f.lower() not in (b"\\recent", b"\\flagged", b"$hasattachment", b"$hasnoattachment")))
        c.logout()
        for p in by["mail"]:
            if p["user"] != u:
                continue
            n = len(where[p["token"]])
            if n == 0 and p["token"] not in gone:
                bad["mail_lost"].append(p["token"])
            if n and facts[p["token"]][0] != p["body"]:
                bad["mail_text_wrong"].append(p["token"])
            if n and "when" in p and facts[p["token"]][1] != p["when"]:
                bad["mail_date_wrong"].append(p["token"])
            if n and "flags" in p and facts[p["token"]][2] != [f for f in p["flags"] if f != "\\Flagged"]:
                bad["mail_flags_wrong"].append((p["token"], facts[p["token"]][2]))
            if n > 1:
                bad["mail_doubled"].append((p["token"], where[p["token"]]))
            if n and p["token"] in deleted_mail:
                bad["mail_back"].append(p["token"])
        if u == "info":
            last = {}
            for p in by["star"]:
                last[p["token"]] = p["on"]
            bad["star_wrong"] = [t for t, on in last.items() if t not in gone and where[t] and where[t][0][1] != on]
            last = {p["token"]: p["folder"] for p in by["filed"]}
            bad["folder_wrong"] = [t for t, f in last.items() if t not in gone and where[t] and where[t][0][0].strip('"') != f.strip('"')]
    waits = [p["seconds"] for p in by["wait"]]
    counts = {"orders": len(want), "live_orders": sum(not p.get("seeded") for p in by["order"]), "photos": sum(bool(p["photo"]) for p in by["order"]),
              "mail": len(by["mail"]), "pages": len(by["page"]), "refused": len(by["refused"]), "longest_wait": max(waits, default=0)}
    return {k: v for k, v in bad.items() if v}, counts
