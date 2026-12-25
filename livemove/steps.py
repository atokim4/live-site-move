"""The move itself. Every step can be stopped at any point and run again."""
import base64, hashlib, http.client, json, os, re, secrets, socket, ssl, time
from concurrent.futures import ThreadPoolExecutor
from . import MoveError, database, dns, files, mail
from .hosts import Host
from .journal import Journal
from .serialized import compile_pairs

# "PATH=..." and "MAILTO=..." are lines too, but no jobs.
CRON = re.compile(r"\s*(@\w+|(?![A-Za-z_]+\s*=)(?:[^\s#]\S*\s+)(?:\S+\s+){3}\S+)\s+(.*)$")
NEEDS = ("curl_exec", "curl_setopt_array", "flock", "usleep", "hash_equals", "getallheaders", "random_bytes", "stream_copy_to_stream")
WAS = "; livemove keeps this for later: "


class Move:
    def __init__(self, plan, state_dir):
        self.plan = plan
        self.domain = plan["domain"]
        self.old, self.new = Host("old", plan["old"]), Host("new", plan["new"])
        self.state_dir = state_dir
        self.j = Journal(f"{state_dir}/journal.db")
        self.say = self.j.say
        self.open_boxes = {}
        self.allow_deletes, self.homes = False, {}
        t = plan.get("timing", {})
        self.low_ttl = t.get("low_ttl", 60)
        self.lease = t.get("pause_max", 120)           # after this the old site opens again by itself
        self.drain_requests = t.get("finish_requests", 20)
        self.drain = t.get("drain", 3 * 86400)         # how long to keep collecting mail from the old server
        self.every = t.get("mail_every", 300)
        self.dns_wait = t.get("dns_wait", 3600)
        self.new_domain = plan.get("new_domain")
        self.pairs = [(self.old.root, self.new.root), *map(tuple, plan.get("replace", []))]
        if self.new_domain:
            self.pairs += [(self.domain, self.new_domain), (f"www.{self.domain}", f"www.{self.new_domain}")]
        a, b = self.old.conf["web"], self.new.conf["web"]
        self.ips = {a["ip"]: b["ip"]}
        if a.get("ip6") and b.get("ip6"):
            self.ips[a["ip6"]] = b["ip6"]

    # ---- small helpers

    def once(self, name, fn):
        if self.j.get(f"done:{name}") is None:
            fn()
            self.j.set(f"done:{name}", time.time())

    def claim(self):
        """Two people must not run the same move from two computers: each has its own notes of what is done."""
        me = self.j.get("operator") or secrets.token_hex(8)
        self.j.set("operator", me)
        if not self.old.helper("claim", id=me)["ok"]:
            raise MoveError("this site is being moved from another computer or another plan file. To go on from here, copy its "
                            ".state folder next to this plan: it knows which messages and tables are already over")

    def reset(self):
        self.j.db.execute("DELETE FROM kv WHERE k LIKE 'done:%'")

    def excluded(self, host):
        inner = os.path.relpath(host.docroot, host.root)
        ini = ".user.ini" if inner == "." else f"{inner}/.user.ini"
        return [ini, *self.plan.get("exclude", [])]

    def excludes(self):
        return sorted(set(self.excluded(self.old)) | set(self.excluded(self.new)))

    def name_on(self, host):
        return self.new_domain if self.new_domain and host is self.new else self.plan.get("host", self.domain)

    def address(self, host):
        """For the gate on the other side: where to pass requests on to."""
        w = host.conf["web"]
        ip = f"[{w['ip']}]" if ":" in w["ip"] else w["ip"]
        return {"ip": ip, "port": w["port"], "scheme": w.get("scheme", "https")}

    def _files(self, src, dst, ex):
        return files.sync(self.j, src, dst, ex, self.allow_deletes)

    def _tables(self, src, dst, pairs):
        return database.copy(self.j, src, dst, pairs, self.allow_deletes)

    def opened(self, host):
        """The gate state of the host that takes over. With a new domain name, pages asked under the old one lead to it."""
        if not self.new_domain or host is not self.new:
            return {"mode": "open"}
        scheme = host.conf["web"].get("scheme", "https")       # the port there is how WE reach the host, not what visitors see
        return {"mode": "open", "moved": {"from": [self.domain, f"www.{self.domain}"], "to": f"{scheme}://{self.new_domain}"}}

    def fetch(self, host, path, headers=None):
        """One page straight from this host, whatever DNS says."""
        w = host.conf["web"]
        cls = http.client.HTTPConnection
        con = cls(w["ip"], w["port"], timeout=30)
        if w.get("scheme", "https") == "https":
            sock = socket.create_connection((w["ip"], w["port"]), 30)
            con.sock = ssl.create_default_context(cafile=w.get("ca_file")).wrap_socket(sock, server_hostname=self.name_on(host))
        con.request("GET", path, headers={"Host": self.name_on(host), **(headers or {})})
        r = con.getresponse()
        body = r.read()
        con.close()
        return r.status, body

    def key(self):
        k = self.j.get("key")
        if not k:
            k = secrets.token_hex(24)
            self.j.set("key", k)
        return k

    def _box_pair(self, m):
        """Both ends of one mailbox. They stay open between passes: many providers limit how often one may log in."""
        user = m["user"]
        if user not in self.open_boxes:
            pw = lambda side: open(m[f"{side}_password_file"]).read().strip()
            old = mail.Box("old", self.plan["old"]["imap"], user, pw("old"))
            new = mail.Box("new", self.plan["new"]["imap"], m.get("new_user", user), pw("new"))
            new.user = user
            self.open_boxes[user] = (Journal(f"{self.state_dir}/journal.db"), old, new)
        return self.open_boxes[user]

    def _drop_box(self, user):
        j, old, new = self.open_boxes.pop(user, (None, None, None))
        if j:
            old.close(), new.close(), j.db.close()

    def mail_pass(self, back=False):
        def one(m):
            for attempt in (1, 2):
                try:
                    j, old, new = self._box_pair(m)
                    return mail.sync(j, *((new, old) if back else (old, new)), allow_deletes=self.allow_deletes)
                except (OSError, mail.imaplib.IMAP4.error) as e:      # a dropped connection: once more from the journal
                    self._drop_box(m["user"])
                    if attempt == 2:
                        raise MoveError(f"mailbox {m['user']}: {e}") from e
        with ThreadPoolExecutor(4) as pool:
            got = list(pool.map(one, self.plan.get("mailboxes", [])))
        return {k: sum(g[k] for g in got) for k in ("copied", "flags", "removed", "moved")}

    def close(self):
        for user in list(self.open_boxes):
            self._drop_box(user)
        self.old.close(), self.new.close()

    # ---- steps before the switch

    def inventory(self, keep=False):
        """Reads only. Returns {"facts": [...], "stop": [...]}: what is there, and what blocks a safe move."""
        facts, stop = [], []
        db = database.Database(self.old)
        rows = db.rows("SELECT HEX(CONVERT(table_name USING utf8mb4)), IFNULL(engine,''), IFNULL(table_collation,''), "
                       "IFNULL(data_length+index_length,0) FROM information_schema.tables "
                       "WHERE table_schema=DATABASE() AND table_type='BASE TABLE'")
        size = sum(int(r[3]) for r in rows)
        facts.append(f"database: {len(rows)} tables, {size / 1e6:.1f} MB, collations {sorted({r[2] for r in rows})}")
        events = db.rows("SELECT COUNT(*) FROM information_schema.events WHERE event_schema=DATABASE()")[0][0]
        if events != "0":
            stop.append(f"{events} MySQL events write to the database by themselves; switch them off for the move")
        there = database.Database(self.new)                    # also shows that the login on the new host works
        facts.append(f"database servers: {db.version()} -> {there.version()}")
        stop += database.doubts(db, there)
        man = files.manifest(self.old, self.excludes()) if self.old.exists(f"{self.old.control}/helper.php") else None
        if man is not None:
            facts.append(f"files: {sum(e[0] == 'f' for e in man.values())}")
        cron = self.crontab(self.old) if "crontab" in self.old.conf else ""
        jobs = [l for l in cron.splitlines() if CRON.match(l)]
        facts.append(f"cron jobs of this site: {sum(self._is_ours(l, self.old) for l in jobs)}")
        others = [l for l in jobs if not self._is_ours(l, self.old) and not any(x in l for x in self.plan.get("cron_others", []))]
        if others:
            stop.append("do these cron jobs belong to the site? One that does would go on writing on the old host. Put a part of each "
                        f"line under cron_ours or cron_others in the plan: {'; '.join(others)}")
        inis = self.old.run(["grep", "-RalZiE", "--include=.user.ini", "--include=.htaccess",
                             r"""(^|[;{\s])(php_(admin_)?value\s+)?["']?auto_prepend_file\b""",
                             "--", self.old.root], ok=(0, 1, 2)).decode("utf8", "replace").split("\0")
        inis = [os.path.relpath(f, self.old.root) for f in inis if f and os.path.dirname(f) != self.old.docroot]      # there the gate looks after it
        if inis:
            stop.append(f"{', '.join(inis)} set auto_prepend_file for a part of the site, so the gate would not stand in front of it. "
                        "Take that line out for the time of the move")
        floats = [t for t, cs in db.columns().items() if any(c[1] == "float" for c in cs)]
        if floats:
            facts.append(f"NOTE: FLOAT columns in {', '.join(floats)}. They arrive as MySQL shows them, with six digits")
        d = self.plan.get("dns")
        if d:
            recs = dns.zone(d["old"]["server"], self.domain, d.get("names", []))
            old_ip = self.old.conf["web"]["ip"]
            facts.append(f"DNS records found: {len(recs)}: " + ", ".join(f"{n} {t}" for n, t in sorted(recs)))
            if not any(old_ip in v for (n, t), (_, v) in recs.items() if t == "A"):
                stop.append(f"no DNS record points to the old host {old_ip}: is this the right name server?")
            if keep:                                           # a later look would see the changed records
                self.j.set("dns_found", [[n, t, ttl, v] for (n, t), (ttl, v) in recs.items()])
            stop += self._dns_doubts(recs)
        for m in self.plan.get("mailboxes", []):               # a wrong password is better found now than in the pause
            self._box_pair(m)
        also = ["-e", self.domain] if self.new_domain else []
        found = self.old.run(["grep", "-rIlF", "-e", self.old.root, *also, "--", self.old.root], ok=(0, 1, 2))
        found = [os.path.relpath(f, self.old.root) for f in found.decode("utf8", "replace").splitlines()]
        found = [f for f in found if f not in self.excludes()]
        if found:
            facts.append(f"NOTE: {len(found)} files hold the old {'folder or domain' if self.new_domain else 'folder'} in their "
                         f"text. Files are moved unchanged, so look at them: {', '.join(found[:8])}")
        for l in facts:
            self.say(l)
        for l in stop:
            self.say("STOP: " + l)
        return {"facts": facts, "stop": stop}

    def _dns_doubts(self, recs):
        out, d = [], self.plan["dns"]
        after = self.records(recs)
        for (n, t), (_, v) in recs.items():
            if t == "AAAA" and after[(n, t)][1] == v and recs.get((n, "A")) and after[(n, "A")] != recs[(n, "A")]:
                out.append(f"{n} also has the IPv6 address {', '.join(v)}, which would stay on the old host. "
                           "Give web.ip6 for both hosts, or the new record under dns.change")
        mx = [x.split()[-1].rstrip(".").lower() for x in recs.get(("@", "MX"), (0, []))[1]]
        inside = {self.domain: "@", **{f"{n}.{self.domain}": n for n, _ in recs}}
        moves = [x for x in mx if x in inside and after.get((inside[x], "A")) != recs.get((inside[x], "A"))]
        if self.plan.get("mailboxes") and mx and not moves and after[("@", "MX")] == recs[("@", "MX")]:
            out.append(f"the plan moves mailboxes, but mail goes to {', '.join(mx)} and no record of that changes. "
                       "Put the new MX under dns.change")
        if moves and not self.plan.get("mailboxes"):
            out.append(f"mail goes to {', '.join(moves)} on the host that changes, but the plan has no mailboxes. "
                       "Add them, or list the name under dns.keep so mail stays where it is")
        if d.get("registrar") and dns.ask(d["old"]["server"], self.domain + ".", "DNSKEY"):
            out.append("the domain is signed (DNSSEC). Remove the DS record at the registrar and wait for its TTL "
                       "before the name servers change, or the domain stops working")
        return out

    def records(self, recs):
        d = self.plan["dns"]
        return dns.moved(recs, self.ips, d.get("keep", []), d.get("change", []))

    def found(self):
        return {(n, t): (ttl, v) for n, t, ttl, v in self.j.get("dns_found")}

    def crontab(self, host):
        have = host.run(host.conf["crontab"]["read"], ok=(0, 1))
        was = self.j.get(f"crontab:{host.name}")
        if was and have != was["after"].encode() and was["after"].encode().startswith(have):
            return was["before"]                               # we were killed while it was written: empty or cut short
        return have.decode()

    def write_crontab(self, host, text):
        """crontab takes what has arrived when the connection breaks, even nothing. So all of it goes to the host first,
        and the journal keeps the jobs until the new list is in place."""
        self.j.set(f"crontab:{host.name}", {"before": self.crontab(host), "after": text})
        host.write(f"{host.control}/crontab", text.encode(), "600")
        host.run(["sh", "-c", 'exec "$@" < "$0"', f"{host.control}/crontab", *host.conf["crontab"]["write"]])
        host.run(["rm", "-f", "--", f"{host.control}/crontab"])
        self.j.set(f"crontab:{host.name}", None)

    def _is_ours(self, line, host):
        if line.lstrip().startswith("#"):
            return False
        return bool(re.search("|".join(rf"(?<![\w./-]){re.escape(p)}(?![\w.-])" for p in [*self._roots(host), host.control]), line)) \
            or any(x in line for x in self.plan.get("cron_ours", []))

    def _roots(self, host):
        """The site's folder as a cron line may write it."""
        if host.name not in self.homes:
            self.homes[host.name] = host.run(["sh", "-c", 'printf %s "$HOME"']).decode().rstrip("/")
        home = self.homes[host.name]
        rest = host.root[len(home):] if home and host.root.startswith(home + "/") else None
        return [host.root] + ([x + rest for x in ("~", "$HOME", "${HOME}")] if rest else [])

    def _wrap_cron(self, text, host):
        out = []
        for l in text.splitlines():
            m = CRON.match(l)
            if m and self._is_ours(l, host) and "/cronrun.php " not in l:
                if re.search(r"(?<!\\)%", m.group(2)):
                    raise MoveError(f"this cron job uses % for its input, which can't be passed on; put it in a script: {l}")
                cmd = base64.b64encode(m.group(2).replace("\\%", "%").encode()).decode()      # cron reads \% as %
                l = f"{m.group(1)} {' '.join(host.php)} {host.control}/cronrun.php {cmd}"
            out.append(l)
        return "\n".join(out) + "\n" if out else ""

    def install(self):
        """Put the gate in front of the site on both hosts. Nothing changes for visitors yet."""
        for h in (self.old, self.new):
            if h.docroot != h.root and h.is_link(h.docroot):
                raise MoveError(f"{h.name}: {h.docroot} must not be a symlink")
        self.old.install()
        self.claim()
        self.new.install()
        self.new.run(["mkdir", "-p", "--", self.new.docroot])
        php = {h: self._ask_php(h) for h in (self.old, self.new)}
        self._compare(php[self.old], php[self.new])
        for h in php:                                          # when pages run as our own user, nobody else needs to look in
            if php[h]["uid"] == int(h.run(["id", "-u"])):
                h.run(["chmod", "700", "--", h.control])
        ini = self._site_ini(self.old)
        for host, mode in ((self.old, "open"), (self.new, "standby")):
            other = self.new if host is self.old else self.old
            if other.conf["web"].get("ca_file"):               # to reach the OTHER host; both may use the same private one
                host.write(f"{host.control}/ca.pem", open(other.conf["web"]["ca_file"], "rb").read())
            else:
                host.run(["rm", "-f", "--", f"{host.control}/ca.pem"])
            host.write(f"{host.control}/key", hashlib.sha256(self.key().encode()).hexdigest().encode())
            if host.helper("state")["mode"] == "none":
                host.helper("set", mode=mode)
            out, chain, sectioned = [], php[host]["prepend"], False  # set for the whole server
            for l in ini.replace(self.old.root, host.root).splitlines():
                if re.match(r"\s*\[", l):
                    sectioned = True
                m = re.match(r"""\s*auto_prepend_file\s*=\s*(?:"([^"\n]*)"|'([^'\n]*)'|([^;\n]*))""", l)
                if m:                                          # a security plugin already uses this hook: run it after ours
                    val = next(g for g in m.groups() if g is not None).strip()
                    if val[:1] in ('"', "'"):
                        raise MoveError(f"{host.name}: unclosed quote in .user.ini auto_prepend_file")
                    chain = "" if val.lower() == "none" else val
                out.append(WAS + l if m else l)
            if chain and chain != f"{host.control}/gate.php":
                host.write(f"{host.control}/chain.php", ("<?php require %s;\n" % _php(chain)).encode())
            else:
                host.run(["rm", "-f", "--", f"{host.control}/chain.php"])
            tail = (["[PHP] ; livemove"] if sectioned else []) + [f'auto_prepend_file = "{host.control}/gate.php"', ""]
            host.write(f"{host.docroot}/.user.ini", "\n".join([*out, *tail]).encode())
        if "crontab" in self.old.conf:
            cron = self.crontab(self.old)
            wrapped = self._wrap_cron(cron, self.old)
            if wrapped != cron:
                self.write_crontab(self.old, wrapped)
            swap = compile_pairs([*self.pairs, *((r, self.new.root) for r in self._roots(self.old)[1:])])
            ours = [swap(l.encode()).decode() for l in (self._unwrap_cron(x, self.old) for x in cron.splitlines())
                    if self._is_ours(l, self.old)]
            have = self.crontab(self.new)
            lines = [l for l in self._wrap_cron("\n".join(ours), self.new).splitlines() if l not in have.splitlines()]
            if lines:
                self.write_crontab(self.new, have + "\n".join(lines) + "\n")
        self._gate_live(self.old, "open")
        self.say("gate in place on both hosts")

    def _site_ini(self, host):
        """The site's own .user.ini, without what install() added."""
        text = (host.read(f"{host.docroot}/.user.ini") or b"").decode("utf8", "surrogateescape")
        skip = {f'auto_prepend_file = "{host.control}/gate.php"', "[PHP] ; livemove"}
        return "\n".join(l.removeprefix(WAS) for l in text.splitlines() if l not in skip)

    def _ask_php(self, host):
        """Let the web server run one small page of ours, before anything stands in front of the site."""
        name = f"livemove-{secrets.token_hex(12)}.php"
        host.write(f"{host.docroot}/{name}", (
            "<?php $d = %s; $f = @fopen(\"$d/lock\", 'r'); echo json_encode(['php' => PHP_VERSION, 'read' => $f && "
            "is_readable(\"$d/gate.php\"), 'ini' => ini_get('user_ini.filename'), 'prepend' => ini_get('auto_prepend_file'), "
            "'uid' => function_exists('posix_geteuid') ? posix_geteuid() : -1, "
            "'missing' => array_values(array_filter(explode(' ', '%s'), fn($f) => !function_exists($f))), 'ext' => get_loaded_extensions(), 'limits' => array_map('ini_get', ['upload_max_filesize', 'post_max_size', "
            "'max_file_uploads', 'max_input_vars', 'memory_limit'])]);" % (_php(host.control), " ".join(NEEDS))).encode())
        try:
            code, body = self.fetch(host, f"/{name}", {"X-Livemove-Key": self.key()})      # on a second move the gate is there
            got = json.loads(body)
        except (OSError, http.client.HTTPException, ValueError) as e:
            raise MoveError(f"{host.name}: the web server did not run a test page in {host.docroot}: {e}") from e
        finally:
            host.run(["rm", "-f", "--", f"{host.docroot}/{name}"])
        if not got["read"]:
            raise MoveError(f"{host.name}: the web server's user can't read {host.control}. Let it enter that folder (chmod 755)")
        if got["ini"] != ".user.ini":
            raise MoveError(f"{host.name}: this PHP does not read .user.ini files, so the gate can't stand in front of the site")
        if got["missing"]:
            raise MoveError(f"{host.name}: PHP on this host has no {', '.join(got['missing'])}; the gate needs them (is the curl extension on?)")
        return got

    def _compare(self, a, b):
        self.say(f"PHP {a['php']} on the old host, {b['php']} on the new one")
        if missing := sorted(set(a["ext"]) - set(b["ext"])):
            self.say(f"NOTE: PHP extensions only the old host has: {', '.join(missing)}")
        if a["limits"] != b["limits"]:
            self.say(f"NOTE: upload_max_filesize, post_max_size, max_file_uploads, max_input_vars, memory_limit: {a['limits']} on the old host, {b['limits']} on the new one")

    def _gate_live(self, host, mode):
        """PHP caches .user.ini for some minutes, in every worker on its own. So one good answer proves nothing: wait that long."""
        end, ttl, seen = time.time() + 400, None, None
        while time.time() < end:
            code, body = self.fetch(host, "/?livemove", {"X-Livemove-Key": self.key(), "X-Livemove-Probe": "1"})
            try:
                got = json.loads(body)
                ttl = got["ini_ttl"]
            except (ValueError, KeyError, TypeError):
                time.sleep(0.2)
                continue
            seen = seen or time.time()
            if got["mode"] != mode:
                raise MoveError(f"{host.name}: gate says {got['mode']}, expected {mode}")
            if time.time() - seen > ttl:
                return
            time.sleep(min(ttl, 5) / 4 or 0.05)
        raise MoveError(f"{host.name}: the gate does not run in front of the site. Does this PHP read .user.ini files?")

    def lower_ttl(self):
        d = self.plan.get("dns")
        if not d:
            return
        recs = self.found()
        want = self.records(recs)
        ours = {k: (min(self.low_ttl, ttl), v) for k, (ttl, v) in recs.items() if want[k] != recs[k]}
        self.j.set("ttl_was", max((recs[k][0] for k in ours), default=0))
        dns.apply(d["old"], self.domain, {k: v for k, v in ours.items() if v != recs[k]}, self.say)
        dns.wait_for(d["old"]["server"], self.domain, ours, self.dns_wait)
        self.j.set("ttl_low_at", time.time())
        if d.get("new"):       # the new name server gets every record we found, so nothing is missing after the change
            zones = {self.domain: want}
            if self.new_domain:
                zones[self.new_domain] = dns.renamed(want, self.domain, self.new_domain)
                self.say(f"DKIM for {self.new_domain}: take the key record from the new mail server and add it by hand")
            for domain, z in zones.items():
                have = dns.zone(d["new"]["server"], domain, d.get("names", []))
                dns.apply(d["new"], domain, {k: z[k] for k in dns.differ(z, have)}, self.say)
                dns.wait_for(d["new"]["server"], domain, z, self.dns_wait)
        self.say(f"DNS answers now live {self.low_ttl} s instead of {self.j.get('ttl_was')} s")

    def copy(self):
        ex = self.excludes()
        with ThreadPoolExecutor(1) as pool:
            m = pool.submit(self.mail_pass)
            f = self._files(self.old, self.new, ex)
            t = self._tables(self.old, self.new, self.pairs)
            m = m.result()
        self.say(f"copied {f['copied']} files, {len(t['copied'])} of {t['tables']} tables, {m['copied']} messages")

    def rehearse(self):
        """Open the site's pages on the new host while the old one is still live, and compare."""
        self._gate_live(self.new, self.new.helper("state")["mode"])
        swap = compile_pairs(self.pairs)                       # a title may hold the domain name
        for page in self.plan.get("pages", ["/"]):
            a = self.fetch(self.old, page)
            b = self.fetch(self.new, page, {"X-Livemove-Key": self.key()})
            title = lambda r: re.search(rb"<title>(.*?)</title>", r[1], re.S | re.I)
            ta, tb = title(a), title(b)
            if a[0] != b[0] or (ta and swap(ta.group(1))) != (tb and tb.group(1)):
                raise MoveError(f"rehearsal: {page} is {a[0]} on the old host and {b[0]} on the new one, or has another title")
            for text in self.plan.get("must_contain", {}).get(page, []):
                if text.encode() not in b[1]:
                    raise MoveError(f"rehearsal: {page} on the new host does not show {text!r}")
        self.say("rehearsal pages are the same on both hosts")

    def wait_ttl(self):
        if self.plan.get("dns"):
            left = self.j.get("ttl_low_at") + self.j.get("ttl_was") - time.time()
            if left > 0:
                self.say(f"waiting {left:.0f} s until the old, long DNS answers have run out")
                time.sleep(left)

    # ---- the switch, in either direction

    def switch(self, back=False):
        src, dst = (self.new, self.old) if back else (self.old, self.new)
        pairs = [(b, a) for a, b in self.pairs] if back else self.pairs
        ex, to = self.excludes(), self.address(dst)
        if back and self.new_domain:
            to["host"] = self.name_on(self.old)                # the old host never heard of the new name
        # The gate on the source host decides, not our notes: once it forwards, orders may exist on dst,
        # and copying src over it again would destroy them.
        if src.helper("state")["mode"] != "forward":
            self._files(src, dst, ex)
            self._tables(src, dst, pairs)                      # warm pass, so the pause has little left to copy
            self.mail_pass(back)
            run = self.j.get("pause_id") or secrets.token_hex(8)
            self.j.set("pause_id", run)
            for attempt in range(1, 4):
                if self._locked(src, dst, pairs, ex, to, run, back):
                    break
                self.say(f"the pause ran out before everything was copied (try {attempt}); the site stayed open where it was")
            else:
                raise MoveError(f"not switched: the last copy needs more than {self.lease} s. Raise timing.pause_max")
        dst.helper("set", **self.opened(dst))
        self.j.db.execute("DELETE FROM kv WHERE k='pause_id'")
        if self.j.get("pause_from"):
            self.j.set("paused_for", round(time.time() - self.j.get("pause_from"), 3))
            self.say(f"switched to the {dst.name} host, writes waited {self.j.get('paused_for')} s")

    def _locked(self, src, dst, pairs, ex, to, run, back):
        # Where dst goes back to when this fails. Not read from dst: a killed run may have left it on standby.
        before = {"mode": "forward", "to": self.address(src)} if back else {"mode": "standby"}
        self.j.set("pause_from", time.time())
        r = src.helper("pause", id=run, seconds=self.lease, drain=self.drain_requests)
        if not r["ok"]:
            raise MoveError(f"could not pause the {src.name} site: {r['why']}")
        # "then" and "proof": if the tool dies right after the commit, dst can tell from the first request src passes on.
        proof = secrets.token_hex(24)
        dst.helper("set", mode="standby", then=self.opened(dst), proof=hashlib.sha256(proof.encode()).hexdigest())
        to = {**to, "proof": proof}
        try:
            self._files(src, dst, ex)
            got = self._tables(src, dst, pairs)
            missing, _ = files.differences(src, dst, ex)
            if missing:
                raise MoveError(f"files still differ after the last copy, something writes outside the site: {missing[:3]}")
            if database.Database(src).fingerprints() != got["source"]:
                raise MoveError(f"the {src.name} database changed during the pause: a job or program writes past the gate. "
                                "Find it and stop it, then run again")
            if src.helper("commit", id=run, to=to)["ok"]:
                return True
        except MoveError:
            state = src.helper("state")
            if state["mode"] == "forward" and state["id"] == run:
                return True                      # committed, only the answer got lost on the way
            ran_out = (state["mode"] != "paused" or time.time() > self.j.get("pause_from") + self.lease)
            src.helper("reopen", id=run)
            dst.helper("set", **before)
            if ran_out:                          # the site opened again by itself, so of course things changed
                return False
            raise
        except BaseException:
            if src.helper("state")["mode"] == "forward":
                raise
            src.helper("reopen", id=run)
            dst.helper("set", **before)
            raise
        src.helper("reopen", id=run)
        dst.helper("set", **before)
        return False

    # ---- after the switch

    def point_dns(self, back=False):
        d = self.plan.get("dns")
        if not d:
            return
        self.mail_pass(back)                 # mailbox owners change servers now: let them find everything as they left it
        want = {k: (min(self.low_ttl, ttl), v) for k, (ttl, v) in self.changing(back).items()}
        for side in ("old", "new"):
            if d.get(side):
                dns.apply(d[side], self.domain, want, self.say)
        for side in ("old", "new"):
            if d.get(side):
                dns.wait_for(d[side]["server"], self.domain, want, self.dns_wait)
        self.j.set("dns_at", time.time())
        self.say(f"DNS points to the {'old' if back else 'new'} host")

    def changing(self, back=False):
        """The records this move changes, as they should be on the host we go to."""
        recs = self.found()
        after = self.records(recs)
        return {k: recs[k] if back else after[k] for k in after if after[k] != recs.get(k) and (k in recs or not back)}

    def collect_mail(self, back=False):
        """Senders with an old DNS answer still deliver to the server we left. Fetch that mail until the time is up."""
        start = self.j.get("dns_at") or time.time()
        total, last = 0, None
        while True:
            final = time.time() >= start + self.drain
            got = self.mail_pass(back)
            if got["copied"]:
                total += got["copied"]
                last = time.time() - start
            if final and not any(got.values()):
                break
            time.sleep(0 if final else min(self.every, max(0.0, start + self.drain - time.time())))
        self.say(f"mail that still came to the server we left: {total}"
                 + (f", the last one {last:.0f} s after the DNS change" if last else ""))

    def long_ttl(self, back=False):
        d = self.plan.get("dns") or {}
        for side in ("old", "new"):
            if d.get(side):
                dns.apply(d[side], self.domain, self.changing(back), self.say)
                dns.wait_for(d[side]["server"], self.domain, self.changing(back), self.dns_wait)

    def nameservers(self):
        """Last of all: DNS answers may live long again, and both name servers give the same ones."""
        self.long_ttl()
        d = self.plan.get("dns") or {}
        if d.get("registrar"):
            dns.apply(d["registrar"], self.domain, {("@", "NS"): (0, d["registrar"]["servers"])}, self.say)
            self.say("name servers changed at the registrar")

    def run(self, until=None):
        if self.j.get("done:back-start"):
            raise MoveError("a rollback is half done; run rollback again to finish it")
        steps = [("inventory", self.check), ("install", self.install), ("ttl", self.lower_ttl), ("copy", self.copy),
                 ("rehearse", self.rehearse), ("wait", self.wait_ttl), ("switch", self.switch), ("dns", self.point_dns),
                 ("mail", self.collect_mail), ("nameservers", self.nameservers)]
        for name, fn in steps:
            self.once(name, fn)
            if name == "switch":
                self.j.set("rolled_back", False)
            if name == until:
                return
        self.say("move finished")

    def check(self):
        if self.inventory(keep=True)["stop"]:
            raise MoveError("the inventory found something that has to be solved first")

    def rollback(self):
        """Back to the old host, with everything that happened on the new one since."""
        if self.new.helper("state")["mode"] not in ("open", "forward", "paused"):
            raise MoveError("the site is not on the new host, there is nothing to roll back")
        self.once("back-start", lambda: None)
        self.once("back-switch", lambda: self.switch(True))
        self.once("back-dns", lambda: self.point_dns(True))
        self.once("back-mail", lambda: self.collect_mail(True))
        self.once("back-ttl", lambda: self.long_ttl(True))
        self.reset()
        self.j.set("rolled_back", True)
        self.say("rolled back")

    def finish(self):
        """Take the gate off the host the site is on now. After this there is no way back."""
        new, other = (self.old, self.new) if self.j.get("rolled_back") else (self.new, self.old)
        if self.j.get("finish_ttl") is None:
            if not self.j.get("rolled_back") and not self.j.get("done:nameservers") or self.j.get("done:back-start") \
                    or (new.helper("state")["mode"], other.helper("state")["mode"]) != ("open", "forward"):
                raise MoveError("the move is not finished yet; run it to the end first")
        if self.new_domain and new is self.new:
            code, _ = self.fetch(self.new, "/", {"Host": self.domain, "X-Livemove-Key": self.key()})
            if code not in (301, 308):
                raise MoveError(f"without the gate nothing leads visitors from {self.domain} to {self.new_domain} ({code}). "
                                "Add a permanent redirect to the web server of the new host first")
        if new.docroot != new.root and new.is_link(new.docroot):
            raise MoveError(f"{new.name}: {new.docroot} must not be a symlink")
        ini = self._site_ini(new)
        ttl = self.j.get("finish_ttl")                         # known already when an earlier try was stopped half way
        if ttl is None:
            ttl = json.loads(self.fetch(new, "/?livemove", {"X-Livemove-Key": self.key(), "X-Livemove-Probe": "1"})[1])["ini_ttl"]
            self.j.set("finish_ttl", ttl)
        if ini:
            new.write(f"{new.docroot}/.user.ini", (ini + "\n").encode())
        else:
            new.run(["rm", "-f", "--", f"{new.docroot}/.user.ini"])
        if "crontab" in new.conf:
            lines = [self._unwrap_cron(l, new) for l in self.crontab(new).splitlines()]
            self.write_crontab(new, "".join(l + "\n" for l in lines))
        self.say(f"waiting {ttl + 5} s until every PHP worker has forgotten the gate")
        time.sleep(ttl + 5)
        new.close()
        for f in ("gate.php", "chain.php", "cronrun.php", "helper.php", "state.json", "key", "ca.pem", "hashes.json", "lock", "change", "crontab"):
            new.run(["rm", "-f", "--", f"{new.control}/{f}"])
        self.j.set("done:finish", time.time())
        self.say(f"the gate is off the {new.name} host. The {other.name} one still passes late visitors on; "
                 "switch it off when none come any more")

    def _unwrap_cron(self, line, host):
        m = re.match(r"(.*?) " + re.escape(f"{' '.join(host.php)} {host.control}/cronrun.php ") + r"(\S+)$", line)
        return f"{m.group(1)} {base64.b64decode(m.group(2)).decode().replace('%', chr(92) + '%')}" if m else line


def _php(text):
    return "'" + text.replace("\\", "\\\\").replace("'", "\\'") + "'"
