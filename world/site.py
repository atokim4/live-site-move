"""Build one made-up shop with data, mail and DNS on the old host, and an empty place for it on the new host."""
import base64, dataclasses, hashlib, imaplib, json, os, random, shutil, smtplib, socket, subprocess, sys, time
from pathlib import Path
from . import dnsctl
from .servers import CA, DB, DNS, HTTP, HTTPS, IMAP, IP, MARIA, RUN, SIDES, SMTP, TOOLS, env

SHOP = Path(__file__).with_name("shop")
PASSWORD = "made-up-Mailbox-pass-71"
USERS = ("info", "sales", "boss")
A_TTL, NS_TTL = 2, 3                  # seconds; real zones have hours, the order of events is the same
FILES = ["photo.jpg", "фото заказа.jpg", "-rf.jpg", "a 'b' \"c\".png", "写真.webp", "über $HOME;x.jpg", "..hidden.jpg", "100%.gif"]
NOTES = ["Grüße aus Köln", "café à la crème", "50 £ über", "plain text", "naïve ¿qué?"]


PHP = TOOLS / "php/php"
SHORT = {"tool": "t", "shortcut": "s", "control-tool": "ct", "control-shortcut": "cs", "rollback": "r", "kill": "k", "test": "u"}


@dataclasses.dataclass(frozen=True)
class Setup:
    """What is special about one move. Every seed has its own mix, always the same one for the same seed."""
    domain: str                      # the old address, also the name of this move's folders
    rename: bool = False             # the site gets a new domain name as well
    ssh: bool = False                # livemove reaches both hosts over SSH
    tls: bool = False                # livemove and the gate reach the sites over HTTPS
    maria: bool = False              # MariaDB 10.11 on the old host, MySQL 8.4 on the new one

    @property
    def db(self):
        return self.domain.split(".")[0]

    def name(self, side):
        return f"{self.db}-new.test" if self.rename and side == "new" else self.domain

    def root(self, side):
        return RUN / side / "www" / self.name(side)

    def port(self, side):
        return MARIA if self.maria and side == "old" else DB + SIDES.index(side)

    def mix(self):
        return "+".join(f.name for f in dataclasses.fields(self)[1:] if getattr(self, f.name)) or "plain"


def setup(mode, seed):
    return Setup(f"{SHORT[mode]}{seed}.test", seed % 2 == 1, seed % 3 == 0, seed % 3 == 1, seed // 2 % 2 == 1)


def pairs(text):
    """"tool:1-25" -> (old name, new name) for each of these moves."""
    mode, _, r = text.partition(":")
    a, _, b = r.partition("-")
    return [(s.name("old"), s.name("new")) for s in (setup(mode, n) for n in range(int(a), int(b or a) + 1))]


def conf(s, side, folder):
    d, maria = RUN / side, s.maria and side == "old"
    c = {"site_root": str(s.root(side)), "docroot": "public", "control_dir": str(d / "control" / s.domain), "php": [str(PHP)],
         "mysql": {"mysql": str(RUN / "bin" / ("mariadb" if maria else "mysql")),
                   "mysqldump": str(RUN / "bin" / ("mariadb-dump" if maria else "mysqldump")),
                   "defaults_file": str(d / ("maria.cnf" if maria else "my.cnf")), "database": s.db},
         "crontab": {"read": ["cat", str(d / "cron" / s.domain)], "write": ["tee", str(d / "cron" / s.domain)]},
         "web": {"ip": IP[side], "port": HTTP, "scheme": "http"},
         "imap": {"host": IP[side], "port": IMAP, "tls": False}}
    if s.tls:
        c["web"] = {"ip": IP[side], "port": HTTPS, "scheme": "https", "ca_file": str(CA)}
    if s.ssh:
        c["ssh"] = ["ssh", "-F", str(RUN / "ssh/config"), "-o", f"ControlPath={folder}/ssh-{side}", side]
    return c


def plan(s, folder, drain):
    domain = s.domain
    hook = lambda who: [sys.executable, str(Path(__file__).with_name("dnsctl.py")), who]
    pw = folder / "mailbox-password"
    pw.write_text(PASSWORD)
    p = {"domain": domain, "old": conf(s, "old", folder), "new": conf(s, "new", folder), "exclude": ["public/config.php"],
         "pages": ["/"], "must_contain": {"/": ["Uploads: ready"]},
         "mailboxes": [{"user": f"{u}@{domain}", "old_password_file": str(pw), "new_password_file": str(pw)} for u in USERS],
         "dns": {"old": {"server": f"{IP['old']}:{DNS}", "apply": hook("old")},
                 "new": {"server": f"{IP['new']}:{DNS}", "apply": hook("new")},
                 "registrar": {"apply": hook("registrar"), "servers": ["new"]}},
         "timing": {"low_ttl": 1, "pause_max": 20, "finish_requests": 10, "drain": drain, "mail_every": 0.5, "dns_wait": 15}}
    if s.rename:
        p["new_domain"] = s.name("new")
        for m in p["mailboxes"]:
            m["new_user"] = m["user"].replace(domain, s.name("new"))
    f = folder / "plan.json"
    f.write_text(json.dumps(p, indent=1))
    return f


def sql(side, text, db=None, maria=False):
    args = [str(RUN / "bin" / ("mariadb" if maria else "mysql")), f"--defaults-file={RUN / side}/{'maria' if maria else 'my'}.cnf", "--default-character-set=utf8mb4"] + ([db] if db else [])
    r = subprocess.run(args, input=text.encode(), capture_output=True, env=env())
    if r.returncode:
        raise RuntimeError(r.stderr.decode()[-500:])


def php_ser(v):
    if isinstance(v, bool):
        return f"b:{int(v)};"
    if isinstance(v, int):
        return f"i:{v};"
    if isinstance(v, str):
        return f's:{len(v.encode())}:"{v}";'
    return "a:%d:{%s}" % (len(v), "".join(php_ser(k) + php_ser(x) for k, x in v.items()))


def message(token, rng, mid=None):
    who = rng.choice(["Анна <anna@else.test>", "Bob <bob@else.test>", "山田 <yamada@else.test>"])
    body = "Hello, this is made up.\r\n" * rng.randint(1, 40)
    if rng.random() < 0.15:
        body += base64.encodebytes(rng.randbytes(57 * rng.randint(100, 2000))).decode().replace("\n", "\r\n")
    mid = mid or f"<{token}@else.test>"
    return (f"From: =?utf-8?q?{'x'}?= <{who.split('<')[1]}\r\nSubject: token {token}\r\nMessage-ID: {mid}\r\n"
            f"X-Token: {token}\r\n\r\n{body}\r\n").encode()


def body_of(raw):
    """Servers add lines on top of a message, never below its first empty line."""
    return raw.split(b"\r\n\r\n", 1)[1]


def imap(side, name, user):
    """name: the domain as that server knows it."""
    c = imaplib.IMAP4(IP[side], IMAP, timeout=30)
    c.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    c.login(f"{user}@{name}", PASSWORD)
    return c


def empty(c):
    """Clears a test mailbox that an earlier run used."""
    for row in c.list()[1]:
        name = row.decode().rsplit('"/" ', 1)[1]
        if int(c.select(name)[1][0] or 0):
            c.store("1:*", "+FLAGS.SILENT", "(\\Deleted)")
            c.expunge()
    c.logout()


def build(s, seed, log, orders=30, mails=40):
    """log(kind, **facts) writes what a client was promised, so the checker knows it."""
    rng = random.Random(f"site-{seed}")
    domain, db = s.domain, s.db
    for side in SIDES:
        d, site = RUN / side, s.root(side)
        (d / "www").mkdir(exist_ok=True)
        if site.name != domain:                      # the new host answers to both names
            (d / "www" / domain).unlink(missing_ok=True)
            (d / "www" / domain).symlink_to(site.name)
        for f in (site, d / "control" / domain):
            shutil.rmtree(f, ignore_errors=True)
        (site / "public").mkdir(parents=True)
        (d / "cron").mkdir(exist_ok=True)
        (d / "cron" / domain).write_text("")
        (site / "public" / "config.php").write_text("<?php return " + "['user'=>'root','db'=>'%s','socket'=>'%s','gateway'=>'%s'];" % (
            db, d / ("maria.sock" if s.maria and side == "old" else "mysql.sock"), RUN / f"sms-{domain}.log"))
    old = s.root("old")
    shutil.copy(SHOP / "public/index.php", old / "public")
    shutil.copy(SHOP / "cron.php", old)
    up = old / "public" / "uploads"
    (up / "2024" / "11").mkdir(parents=True)
    os.symlink("2024/11", up / "latest")
    (RUN / "old" / "cron" / domain).write_text(f"# made-up crontab\n* * * * * {PHP} {old}/cron.php\n")
    (RUN / f"sms-{domain}.log").write_text("")
    settings = {"title": "Shop «%s»" % domain, "upload_dir": str(up), "url": f"http://{domain}/", "size": rng.randint(1, 9),
                "theme": php_ser({"logo": str(up / "лого.png"), "note": "it's 5€", "deep": {"path": str(old), "other": str(old) + "2"}})}
    q = ["SET time_zone='+00:00';", (SHOP / "schema.sql").read_text(),
         "INSERT INTO settings VALUES ('site', 0x%s), ('plain', '%s/tmp');" % (php_ser(settings).encode().hex(), old)]
    for n in range(1, orders + 1):
        t = f"s{seed}-{n}"
        q.append(f"INSERT INTO orders (token, customer, total, reminded, updated_at) VALUES ('{t}', 'Покупатель {n}', {rng.randint(5, 300)}, 1, '2024-11-05 10:00:00');")
        q.append(f"INSERT INTO order_items (order_id, sku, qty) VALUES ({n}, 'sku{n}', 1);")
        photo = None
        if rng.random() < 0.5:
            name = f"{t}-{rng.choice(FILES)}"
            data = rng.randbytes(rng.randint(500, 60000))
            (up / "2024/11" / name).write_bytes(data)
            path = str(up / "2024/11" / name).encode().hex()
            q.append(f"INSERT INTO uploads (order_id, path, touched) VALUES ({n}, CONVERT(0x{path} USING utf8mb4), '2024-11-05 10:00:00');")
            photo = _sha(data)
        log("order", token=t, photo=photo, seeded=True)
    for i, b in enumerate(NOTES):
        q.append(f"INSERT INTO notes (token, body) VALUES ('n{seed}-{i}', '{b}');")
        log("note", token=f"n{seed}-{i}", body=b)
    for side in SIDES:
        sql(side, f"DROP DATABASE IF EXISTS {db}; CREATE DATABASE {db} CHARACTER SET utf8mb4;", maria=s.maria and side == "old")
    sql("old", "\n".join(q), db, s.maria)

    zone = {"@ A": [A_TTL, [IP["old"]]], "www CNAME": [A_TTL, [f"{domain}."]], "mail A": [A_TTL, [IP["old"]]],
            "@ MX": [A_TTL, [f"10 mail.{domain}."]], "@ TXT": [A_TTL, [f'"v=spf1 ip4:{IP["old"]} -all"']],
            "_dmarc TXT": [A_TTL, ['"v=DMARC1; p=quarantine"']], "default._domainkey TXT": [A_TTL, ['"v=DKIM1; k=rsa; p=MIIBmadeup"']],
            "autodiscover CNAME": [A_TTL, [f"mail.{domain}."]]}
    dnsctl.write_zone("old", domain, zone)
    for name in {domain, s.name("new")}:
        dnsctl.write_zone("new", name, {})
    if s.rename:
        dnsctl.delegate(s.name("new"), "new")
    dnsctl.delegate(domain, "old")

    used = RUN / "used" / domain
    if used.exists():
        for side in SIDES:
            for u in USERS:
                empty(imap(side, s.name(side), u))
    used.parent.mkdir(exist_ok=True)
    used.touch()
    for u in USERS:
        c = imap("old", domain, u)
        c.create('"Kunden/A&AOQ-rzte"')
        for n in range(mails):
            t = f"m{seed}-{u}-{n}"
            mid = "<same@else.test>" if n % 8 == 0 else None
            box = rng.choice(["INBOX", "INBOX", '"Sent Items"', '"Kunden/A&AOQ-rzte"'])
            flags = rng.choice(["", "(\\Seen)", "(\\Seen \\Flagged)", "(\\Answered $work)"])
            raw, when = message(t, rng, mid), 1700000000 + n * 5000
            typ, r = c.append(box, flags or None, imaplib.Time2Internaldate(when), raw)
            assert typ == "OK", r
            log("mail", token=t, user=u, body=_sha(body_of(raw)), when=when, flags=sorted(flags.strip("()").split()))
        c.logout()


def _sha(b):
    return hashlib.sha256(b).hexdigest()
