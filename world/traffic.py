"""Visitors, mail senders, the mailbox owner and cron, all at the same time as the move, each with its own DNS cache."""
import hashlib, http.client, json, random, re, smtplib, subprocess, threading, time, urllib.parse
import dns.exception, dns.message, dns.query
from .servers import DNS, HTTP, IP, RUN, SIDES, SMTP, env
from .site import FILES, NS_TTL, NOTES, USERS, _sha, body_of, imap, message


class Log:
    def __init__(self, path):
        self.f, self.lock = open(path, "w"), threading.Lock()

    def __call__(self, kind, **facts):
        with self.lock:
            self.f.write(json.dumps({"kind": kind, "at": time.time(), **facts}, ensure_ascii=False) + "\n")
            self.f.flush()


class Resolver:
    """Keeps an answer for TTL x factor. Real ones are often late, some never ask again until a restart."""
    def __init__(self, domain, factor):
        self.domain, self.factor, self.cache = domain, factor, {}

    def _get(self, key, ttl_of):
        hit = self.cache.get(key)
        if hit and time.time() < hit[1]:
            return hit[0]
        value, ttl = ttl_of()
        self.cache[key] = (value, time.time() + ttl * self.factor)
        return value

    def ip(self, name):
        side = self._get("ns", lambda: ((RUN / "registry" / self.domain).read_text(), NS_TTL))

        def ask():
            q = dns.message.make_query(f"{name}.{self.domain}." if name else self.domain + ".", "A")
            for left in (4, 3, 2, 1, 0):                         # a busy machine loses packets, real resolvers ask again
                try:
                    r = dns.query.udp(q, IP[side], port=DNS, timeout=2)
                    break
                except dns.exception.Timeout:
                    if not left:
                        raise
            return r.answer[0][0].to_text(), r.answer[0].ttl
        return self._get(name, ask)


class World:
    def __init__(self, setup, seed, log, gap=0.35):
        self.setup, self.domain, self.seed, self.log, self.gap = setup, setup.domain, seed, log, gap
        self.stop, self.stop_cron = threading.Event(), threading.Event()
        self.threads, self.crons = [], []
        rng = random.Random(f"world-{seed}")
        for i in range(3):
            self.threads.append((self.shopper, i, rng.choice([1, 1, 1.6, 2.4]) if i else rng.choice([1, 10000])))
        for i in range(2):
            self.threads.append((self.sender, i, rng.choice([1, 1.5, 2.4])))
        self.threads.append((self.owner, 0, rng.choice([1, 1.5, 2.4])))
        self.big = seed % 10 == 0

    def start(self):
        self.running = [threading.Thread(target=self._run, args=t, daemon=True) for t in self.threads]
        self.crons = [threading.Thread(target=self.cron, args=(s,), daemon=True) for s in SIDES]
        for t in self.running + self.crons:
            t.start()

    def finish(self):
        self.stop.set()
        for t in self.running:
            t.join(60)
            if t.is_alive():
                self.log("crash", who="a client thread did not end")

    def finish_cron(self):
        self.stop_cron.set()
        for t in self.crons:
            t.join(30)

    def _run(self, fn, i, factor):
        rng = random.Random(f"{fn.__name__}-{self.seed}-{i}")
        res = Resolver(self.domain, factor)
        try:
            n = 0
            while not self.stop.wait(rng.uniform(0.3, 1.7) * self.gap):
                n += 1
                fn(f"{fn.__name__[0]}{self.seed}-{i}-{n}", rng, res, i)
        except Exception as e:
            self.log("crash", who=f"{fn.__name__} {type(e).__name__}: {e}")

    # ---- web

    def post(self, res, path, fields, file=None):
        """Sends until the shop says yes. A 503 or a refused connection means "not taken", so trying again is safe."""
        b = "xBOUNDARYx"
        parts = [f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
        if file:
            name = file[0].replace('"', "%22")
            parts.append(f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="{name}"\r\n'
                         "Content-Type: image/jpeg\r\n\r\n".encode() + file[1] + b"\r\n")
        body = b"".join(parts) + f"--{b}--\r\n".encode()
        head = {"Host": self.domain, "Content-Type": f"multipart/form-data; boundary={b}"}
        if not file and path != "/order":
            body = urllib.parse.urlencode(fields).encode()
            head["Content-Type"] = "application/x-www-form-urlencoded"
        t0 = time.time()
        for _ in range(60):
            con = http.client.HTTPConnection(res.ip(""), HTTP, timeout=60)
            try:
                con.request("POST", path, body, head)
                r = con.getresponse()
                data = r.read()
            except ConnectionRefusedError:
                self.log("refused", path=path)
                time.sleep(0.2)
                continue
            except OSError as e:
                self.log("unknown", token=fields["token"], why=str(e))
                return None
            finally:
                con.close()
            if r.status == 503:
                self.log("refused", path=path)
                time.sleep(0.2)
                continue
            if r.status != 200:
                self.log("unknown", token=fields["token"], why=f"{r.status} {data[:200]!r}")
                return None
            self.log("wait", seconds=round(time.time() - t0, 3))
            return json.loads(data)
        self.log("gave_up", token=fields["token"])

    def look(self, res):
        """Opens the front page. After a change of name the old address has to lead to the new one."""
        ip, host = res.ip(""), self.domain
        for _ in range(3):
            con = http.client.HTTPConnection(ip, HTTP, timeout=60)
            try:
                con.request("GET", "/", headers={"Host": host})
                r = con.getresponse()
                body = r.read()
            except ConnectionRefusedError:
                return self.log("refused", path="/")
            finally:
                con.close()
            if r.status == 503:
                return self.log("refused", path="/")
            if r.status == 200 and b"Uploads: ready" in body and host.encode() in body:
                return self.log("page", host=host)
            to = urllib.parse.urlsplit(r.getheader("Location") or "").netloc   # with a port it is no address of the site
            if r.status != 302 or to != self.setup.name("new"):
                break
            ip, host = IP["new"], to
        self.log("crash", who=f"page on {ip} for {host}: {r.status} {body[:200]!r}")

    def shopper(self, token, rng, res, i):
        if rng.random() < 0.3:
            self.look(res)
        what = rng.random()
        mine = self.__dict__.setdefault(f"photos{i}", [])
        if what < 0.8:
            photo = None
            if rng.random() < 0.4 or self.big and i == 1:
                big = self.big and i == 1 and rng.random() < 0.15
                photo = (rng.choice(FILES), rng.randbytes(24_000_000 if big else rng.randint(1000, 150_000)))
            got = self.post(res, "/order", {"token": token, "customer": "Łukasz 'O' 客", "total": rng.randint(5, 300),
                                            "items[a.b]": 1, "items[c d]": 2}, photo)
            if got:
                self.log("order", token=got["token"], id=got["id"], photo=photo and hashlib.sha256(photo[1]).hexdigest())
                if photo:
                    mine.append(token)
        elif what < 0.92 or not mine:
            body = rng.choice(NOTES)
            if self.post(res, "/note", {"token": token, "body": body}):
                self.log("note", token=token, body=body)
        else:
            gone = mine.pop(rng.randrange(len(mine)))
            got = self.post(res, "/delete-photo", {"token": gone})
            if got is not None:
                self.log("photo_deleted", token=gone, found=got["deleted"])

    # ---- mail

    def sender(self, token, rng, res, i):
        user = rng.choice(USERS)
        raw = message(token, rng, "<same@else.test>" if rng.random() < 0.2 else None)
        for _ in range(60):
            try:
                with smtplib.SMTP(res.ip("mail"), SMTP, local_hostname="client.test", timeout=30) as s:
                    s.sendmail("bob@else.test", [f"{user}@{self.domain}"], raw)
                self.log("mail", token=token, user=user, body=_sha(body_of(raw)))
                return
            except (smtplib.SMTPException, ConnectionRefusedError):
                time.sleep(0.2)
        self.log("gave_up", token=token)

    def owner(self, token, rng, res, i):
        """Reads, stars, files and deletes mail, and saves sent messages, on whichever server DNS gives."""
        ip = res.ip("mail")
        if getattr(self, "mailbox", (None, None))[0] != ip:       # a mail program stays logged in until DNS moves it
            if hasattr(self, "mailbox"):
                self.mailbox[1].logout()
            side = "old" if ip == IP["old"] else "new"
            self.mailbox = (ip, imap(side, self.setup.name(side), "info"))
        c = self.mailbox[1]
        if True:
            if rng.random() < 0.25:
                raw = message(token, rng)
                if c.append('"Sent Items"', "(\\Seen)", None, raw)[0] == "OK":
                    self.log("mail", token=token, user="info", body=_sha(body_of(raw)))
                return
            folder = rng.choice(["INBOX", "INBOX", '"Kunden/A&AOQ-rzte"'])
            c.select(folder)
            uids = c.uid("SEARCH", "ALL")[1][0].split()
            if not uids:
                return
            uid = rng.choice(uids).decode()
            got = c.uid("FETCH", uid, "(BODY.PEEK[HEADER.FIELDS (X-Token)])")[1]
            m = re.search(rb"X-Token: (\S+)", got[0][1]) if got and got[0] else None
            if not m:
                return
            tok, act = m.group(1).decode(), rng.random()
            if act < 0.5:
                sign = rng.choice("+-")
                if c.uid("STORE", uid, sign + "FLAGS", "(\\Flagged)")[1][0]:
                    self.log("star", token=tok, on=sign == "+")
            elif act < 0.8:
                to = '"Kunden/A&AOQ-rzte"' if folder == "INBOX" else "INBOX"
                c.uid("MOVE", uid, to)
                if c.response("COPYUID")[1][0]:
                    self.log("filed", token=tok, folder=to)
            else:
                self.log("mail_deleting", token=tok)
                if c.uid("STORE", uid, "+FLAGS", "(\\Deleted)")[1][0]:
                    c.uid("EXPUNGE", uid)
                    self.log("mail_deleted", token=tok)

    # ---- cron

    def cron(self, side):
        rng = random.Random(f"cron-{side}-{self.seed}")
        while not self.stop_cron.wait(rng.uniform(2, 6)):
            self.run_cron(side)

    def run_cron(self, side):
        for line in (RUN / side / "cron" / self.domain).read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                r = subprocess.run(["sh", "-c", line.split(None, 5)[5]], capture_output=True, env=env())
                if r.returncode:
                    self.log("crash", who=f"cron {side}: {r.stdout.decode()[-200:]}{r.stderr.decode()[-200:]}")
