"""Copy mailboxes over IMAP and keep them in step until the old one goes quiet.

Every message is known by (folder, UID) on each side, never by Message-ID: real mailboxes have messages that share one,
and spam often has none. The journal remembers the flags both sides had at the last pass, so a flag set on the old
server is carried over as a change and doesn't wipe what the owner did on the new one since.
"""
import base64, hashlib, imaplib, re, socket, ssl
from . import MoveError
from .files import too_many

imaplib._MAXLINE = max(imaplib._MAXLINE, 20_000_000)
BATCH_BYTES, BATCH = 8_000_000, 100
SPECIAL = {"\\sent", "\\drafts", "\\trash", "\\junk", "\\archive"}
IGNORED = {"\\recent", "$hasattachment", "$hasnoattachment"}       # set by servers on their own
FLAG = re.compile(r"\\?[^\x00-\x20\x7f-\xff(){ %*\"\\\]]+\Z")


def utf7_decode(name):
    """IMAP's own UTF-7 for folder names -> text."""
    def part(m):
        if not m.group(1):
            return "&"
        b = m.group(1).replace(",", "/")
        try:
            return base64.b64decode(b + "=" * (-len(b) % 4), validate=True).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError) as e:
            raise MoveError(f"folder name {name!r} has invalid IMAP UTF-7 encoding") from e
    return re.sub(r"&([^-]*)-", part, name)


def utf7_encode(text):
    def part(m):
        if m.group(0) == "&":
            return "&-"
        return "&" + base64.b64encode(m.group(0).encode("utf-16-be")).decode().rstrip("=").replace("/", ",") + "-"
    return re.sub(r"&|[^\x20-\x7e]+", part, text)


def quote(name):
    if re.search(r"[\r\n\0]", name):
        raise MoveError(f"folder name {name!r} can't be sent over IMAP")
    return '"' + utf7_encode(name).replace("\\", "\\\\").replace('"', '\\"') + '"'


class Box:
    def __init__(self, side, conf, user, password):
        self.side, self.user, self.known = side, user, {}
        try:
            if conf.get("tls", True):                          # without a context Python would accept any certificate
                self.c = imaplib.IMAP4_SSL(conf["host"], conf.get("port", 993), timeout=60,
                                           ssl_context=ssl.create_default_context(cafile=conf.get("ca_file")))
            else:
                self.c = imaplib.IMAP4(conf["host"], conf.get("port", 143), timeout=60)
            # Without this every message waits about 40 ms for a delayed network answer.
            self.c.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.c.login(user, password)
        except (OSError, imaplib.IMAP4.error) as e:
            if hasattr(self, "c"):
                self.c.shutdown()
            raise MoveError(f"mailbox {user} on the {side} server: {e}") from e
        self.caps = {c.upper() for c in self.c.capability()[1][0].decode().split()}
        if "UIDPLUS" not in self.caps:
            raise MoveError(f"the {side} mail server has no UIDPLUS; without it a copy can't be proven")

    def ok(self, reply):
        typ, data = reply
        if typ != "OK":
            raise MoveError(f"{self.side} mail server said {typ}: {data!r:.300}")
        return data

    def folders(self):
        """{name: special use or ''} and the separator."""
        out, self.sep = {}, "/"
        for row in self.ok(self.c.list()):
            if not row:
                continue
            raw = b"".join(row) if isinstance(row, tuple) else row
            m = re.match(rb'\((.*?)\) (?:"((?:\\.|[^"])*)"|NIL) (.*)$', raw, re.S)
            if not m:
                raise MoveError(f"the {self.side} mail server sent an unreadable folder line: {raw!r:.200}")
            attrs = m.group(1).decode().lower().split()
            if m.group(2):
                self.sep = m.group(2).decode().replace("\\\\", "\\")
            name = m.group(3).decode()
            if isinstance(row, tuple):
                name = row[1].decode()
            elif name.startswith('"'):
                name = re.sub(r"\\(.)", r"\1", name[1:-1])
            if "\\noselect" in attrs or "\\nonexistent" in attrs:
                continue
            out[utf7_decode(name)] = next((a for a in attrs if a in SPECIAL), "")
        return out

    def select(self, folder, readonly):
        self.ok(self.c.select(quote(folder), readonly))
        return int(self.c.response("UIDVALIDITY")[1][0]), int(self.c.response("UIDNEXT")[1][0] or 0)

    def flags(self):
        """{uid: flags} of the open folder."""
        out = {}
        for row in self.ok(self.c.uid("FETCH", "1:*", "(UID FLAGS)")):
            if isinstance(row, bytes):
                uid, fl = re.search(rb"UID (\d+)", row), re.search(rb"FLAGS \((.*?)\)", row)
                if uid and fl:
                    tokens = [f for f in fl.group(1).decode().split() if f.lower() not in IGNORED]
                    for f in tokens:
                        if not FLAG.match(f):
                            raise MoveError(f"the {self.side} mail server sent an unsafe IMAP flag {f!r}")
                    out[int(uid.group(1))] = frozenset(tokens)
        return out

    def sizes(self, uids):
        out = {}
        for part in chunks(uids, 500):
            for row in self.ok(self.c.uid("FETCH", ",".join(map(str, part)), "(UID RFC822.SIZE)")):
                if isinstance(row, bytes):
                    out[int(re.search(rb"UID (\d+)", row).group(1))] = int(re.search(rb"SIZE (\d+)", row).group(1))
        return out

    def bodies(self, uids):
        """Yields (uid, date, raw message), a few megabytes at a time."""
        size, part, total = self.sizes(uids), [], 0
        parts = [part]
        for u in uids:
            if u not in size:
                continue                                    # deleted meanwhile
            if part and (total + size[u] > BATCH_BYTES or len(part) >= BATCH):
                part, total = [], 0
                parts.append(part)
            part.append(u)
            total += size[u]
        for part in filter(None, parts):
            data = self.ok(self.c.uid("FETCH", ",".join(map(str, part)), "(UID INTERNALDATE BODY.PEEK[])"))
            left = set(part)
            for i, row in enumerate(data):
                if isinstance(row, tuple):
                    tail = data[i + 1] if i + 1 < len(data) and isinstance(data[i + 1], bytes) else b""
                    meta = row[0] + b" " + tail             # servers may put UID before or after the text
                    d = re.search(rb'INTERNALDATE ("[^"\r\n\0]+")', meta)
                    if not d:
                        raise MoveError(f"the {self.side} mail server sent an invalid INTERNALDATE")
                    left.discard(int(re.search(rb"UID (\d+)", meta).group(1)))
                    yield (int(re.search(rb"UID (\d+)", meta).group(1)),
                           d.group(1).decode(), row[1])

            if left and (left := left & set(self.flags())):
                raise MoveError(f"the {self.side} mail server did not hand out messages {sorted(left)[:5]} in a form this tool reads")

    def append(self, folder, flags, date, raw):
        self.c.literal = None
        data = self.ok(self.c.append(quote(folder), "(" + " ".join(sorted(flags)) + ")", date, raw))
        m = re.search(rb"APPENDUID \d+ (\d+)", data[0] or b"")
        if not m:
            raise MoveError(f"the {self.side} mail server did not say where it put a message")
        return int(m.group(1))

    def store(self, uid, sign, flags):
        if flags:
            self.ok(self.c.uid("STORE", str(uid), f"{sign}FLAGS.SILENT", "(" + " ".join(sorted(flags)) + ")"))

    def expunge(self, uids):
        for part in chunks(uids, 500):
            s = ",".join(map(str, part))
            self.ok(self.c.uid("STORE", s, "+FLAGS.SILENT", "(\\Deleted)"))
            self.ok(self.c.uid("EXPUNGE", s))               # only these, never a plain EXPUNGE

    def close(self):
        try:
            self.c.logout()
        except (OSError, imaplib.IMAP4.error):
            pass


def chunks(items, n):
    items = list(items)
    return [items[i:i + n] for i in range(0, len(items), n)]


def digest(raw):
    return hashlib.sha256(re.sub(rb"\r\n|\r|\n", b"\r\n", raw)).hexdigest()


def _target(name, use, src_sep, dst_sep, dst_folders):
    """INBOX and the sent/drafts/junk/trash folders go to their counterpart, whatever the other server calls it."""
    if name.upper() == "INBOX":
        return "INBOX"
    if use:
        for n, u in dst_folders.items():
            if u == use:
                return n
    if src_sep != dst_sep:
        name = name.replace(dst_sep, "_").replace(src_sep, dst_sep)
    return name


def sync(journal, src, dst, allow_deletes=False):
    """One pass from src to dst. Safe to stop at any point and to run again."""
    db, box = journal.db, src.user
    s, d = src.side, dst.side                                # "old" and "new", or the other way round for a rollback
    done = {"copied": 0, "flags": 0, "removed": 0, "moved": 0}
    sf, df = src.folders(), dst.folders()
    known = {f for (f,) in db.execute(f"SELECT DISTINCT {s}_folder FROM mail_map WHERE box=?", (box,))}
    fresh, changes, vanished = [], {}, {}

    for side_box, side, names in ((src, s, sf), (dst, d, df)):
        _renumbered(db, box, side, side_box, names)

    # First look at every folder, because a message missing in one may just have been moved to another.
    for name in sorted(set(sf) | known, key=lambda n: (n.upper() != "INBOX", n)):
        now = {}
        if name in sf:
            target = _target(name, sf[name], src.sep, dst.sep, df)
            if target not in df:
                dst.ok(dst.c.create(quote(target)))
                dst.c.subscribe(quote(target))
                df[target] = ""
            _settle(db, box, s, d, name, dst)
            src.select(name, True)
            now = src.flags()
        rows = db.execute(f"SELECT id,{s}_uid,{s}_flags,{d}_folder,{d}_uid,{d}_flags,digest FROM mail_map "
                          f"WHERE box=? AND {s}_folder=?", (box, name)).fetchall()
        for i, uid, was, dfold, duid, dwas, dig in rows:
            if uid not in now:
                vanished.setdefault(dig, []).append((i, dfold, duid))
            elif now[uid] != frozenset(was.split()):
                changes.setdefault(dfold, []).append((i, duid, frozenset(was.split()), now[uid], frozenset(dwas.split())))
        new = sorted(set(now) - {r[1] for r in rows})
        if new:
            fresh.append((name, target, new, now))

    for name, target, uids, now in fresh:
        _copy(db, box, s, d, name, target, uids, now, src, dst, vanished, done)
    for dfold, items in changes.items():
        if dfold not in df:
            continue
        dst.select(dfold, False)
        for i, duid, was, cur, dwas in items:
            plus, minus = cur - was, was - cur
            if duid is not None:
                dst.store(duid, "+", plus)
                dst.store(duid, "-", minus)
            # What the owner changed on dst since the last pass stays unrecorded, so a rollback still sees it.
            db.execute(f"UPDATE mail_map SET {s}_flags=?, {d}_flags=? WHERE id=?",
                       (" ".join(sorted(cur)), " ".join(sorted((dwas | plus) - minus)), i))
            done["flags"] += 1
    done["removed"] = _remove(db, box, s, [v for vs in vanished.values() for v in vs], dst, allow_deletes)
    return done


def _renumbered(db, box, side, at, names):
    """A folder that was deleted and made again, or repaired by the provider, has new UIDs. The recorded ones then name
    other messages: flags or a delete would hit the wrong mail. So find every message again by its content."""
    was = dict(db.execute("SELECT folder, uidvalidity FROM mail_folder WHERE box=? AND side=?", (box, side)))
    for folder in names:
        validity, _ = at.select(folder, True)
        if was.get(folder, validity) != validity:
            rows = {}
            for i, dig in db.execute(f"SELECT id, digest FROM mail_map WHERE box=? AND {side}_folder=?", (box, folder)):
                rows.setdefault(dig, []).append(i)
            found = [(uid, digest(raw)) for uid, _, raw in at.bodies(sorted(at.flags()))]
            db.execute("BEGIN IMMEDIATE")
            # Those not found again have no UID any more, so the pass sees them as gone.
            db.execute(f"UPDATE mail_map SET {side}_uid=NULL WHERE box=? AND {side}_folder=?", (box, folder))
            for uid, dig in found:
                if rows.get(dig):
                    db.execute(f"UPDATE mail_map SET {side}_uid=? WHERE id=?", (uid, rows[dig].pop()))
            # Messages a killed run was busy with: look for them in the whole folder, or under their new number.
            db.execute("UPDATE mail_intent SET uidnext=1 WHERE box=? AND side<>? AND dst_folder=?", (box, side, folder))
            left = {dig: uid for uid, dig in found if not db.execute(
                f"SELECT 1 FROM mail_map WHERE box=? AND {side}_folder=? AND {side}_uid=?", (box, folder, uid)).fetchone()}
            for uid, dig in db.execute("SELECT src_uid, digest FROM mail_intent WHERE box=? AND side=? AND src_folder=?",
                                       (box, side, folder)).fetchall():
                db.execute("UPDATE OR REPLACE mail_intent SET src_uid=? WHERE box=? AND side=? AND src_folder=? AND src_uid=?",
                           (left.pop(dig, -uid), box, side, folder, uid))
            db.execute("UPDATE mail_folder SET uidvalidity=? WHERE box=? AND side=? AND folder=?", (validity, box, side, folder))
            db.execute("COMMIT")
        db.execute("INSERT OR IGNORE INTO mail_folder VALUES (?,?,?,?)", (box, side, folder, validity))


def _settle(db, box, s, d, name, dst):
    """A run killed between "message stored" and "written down" leaves an open intent. Look whether it arrived."""
    open_ = db.execute("SELECT src_uid, src_flags, dst_folder, uidnext, digest FROM mail_intent "
                       "WHERE box=? AND side=? AND src_folder=?", (box, s, name)).fetchall()
    by_folder = {}
    for row in open_:
        by_folder.setdefault((row[2], row[3]), []).append(row)
    for (dfold, uidnext), rows in by_folder.items():
        dst.select(dfold, True)
        taken = {u for (u,) in db.execute(f"SELECT {d}_uid FROM mail_map WHERE box=? AND {d}_folder=?", (box, dfold))}
        there = {}
        for uid, _, raw in dst.bodies(sorted(u for u in dst.flags() if u >= uidnext and u not in taken)):
            there.setdefault(digest(raw), []).append(uid)
        for src_uid, flags, _, _, dig in rows:
            if there.get(dig):
                _record(db, box, s, d, dig, name, src_uid, flags, dfold, there[dig].pop(0))
    db.execute("DELETE FROM mail_intent WHERE box=? AND side=? AND src_folder=?", (box, s, name))


def _record(db, box, s, d, dig, sfold, suid, flags, dfold, duid):
    db.execute(f"INSERT INTO mail_map (box,digest,{s}_folder,{s}_uid,{s}_flags,{d}_folder,{d}_uid,{d}_flags) "
               "VALUES (?,?,?,?,?,?,?,?)", (box, dig, sfold, suid, flags, dfold, duid, flags))


def _copy(db, box, s, d, name, target, uids, flags, src, dst, vanished, done):
    src.select(name, True)
    validity, uidnext = dst.select(target, True)
    db.execute("INSERT OR IGNORE INTO mail_folder VALUES (?,?,?,?)", (box, d, target, validity))
    # Mail somebody copied by hand before, or an earlier move whose notes are lost: take it as it is, don't add it again.
    ours = {u for (u,) in db.execute(f"SELECT {d}_uid FROM mail_map WHERE box=? AND {d}_folder=?", (box, target))}
    strangers = {}
    others = sorted(set(dst.flags()) - ours)
    seen = dst.known.setdefault((target, validity), {})       # each is read only once per run
    seen.update((u, digest(raw)) for u, _, raw in dst.bodies([u for u in others if u not in seen]))
    for u in others:
        if u in seen:
            strangers.setdefault(seen[u], []).append(u)
    for uid, date, raw in src.bodies(uids):
        fl, dig = " ".join(sorted(flags[uid])), digest(raw)
        if vanished.get(dig):
            _follow(db, s, d, vanished[dig].pop(), name, uid, target, dst)
            _, uidnext = dst.select(target, True)
            done["moved"] += 1
            continue
        if strangers.get(dig):
            duid = strangers[dig].pop(0)
            dst.select(target, False)
            dst.store(duid, "+", flags[uid])
            _record(db, box, s, d, dig, name, uid, fl, target, duid)
            continue
        db.execute("INSERT OR REPLACE INTO mail_intent VALUES (?,?,?,?,?,?,?,?)", (box, s, name, uid, fl, target, uidnext, dig))
        duid = dst.append(target, flags[uid], date, raw)
        db.execute("BEGIN IMMEDIATE")
        _record(db, box, s, d, dig, name, uid, fl, target, duid)
        db.execute("DELETE FROM mail_intent WHERE box=? AND side=? AND src_folder=? AND src_uid=?", (box, s, name, uid))
        db.execute("COMMIT")
        done["copied"] += 1


def _follow(db, s, d, row, name, uid, target, dst):
    """The owner moved a message on src: move its copy too. If the copy is no longer where we put it, the owner has
    already moved or deleted it on dst; that is the later wish, so it is left alone and not copied a second time."""
    i, dfold, duid = row
    new_uid = None
    if dfold == target:                                      # moved away and back again: the copy is already in place
        new_uid = duid
    elif duid is not None and dfold in dst.folders():
        dst.select(dfold, False)
        if duid in dst.flags():
            if "MOVE" in dst.caps:
                typ, _ = dst.c.uid("MOVE", str(duid), quote(target))
                data = dst.c.response("COPYUID")[1]
            else:
                typ, _ = dst.c.uid("COPY", str(duid), quote(target))
                data = dst.c.response("COPYUID")[1]
            if typ != "OK":
                raise MoveError(f"{dst.user}: could not move a message from {dfold!r} to {target!r} on the {d} server")
            m = re.search(rb"\d+ \S+ (\d+)$", data[0] or b"") if data else None
            new_uid = int(m.group(1)) if m else None
            if "MOVE" not in dst.caps:
                dst.expunge([duid])
    # The recorded flags stay as they were: if they changed along with the move, the next pass sees the difference.
    db.execute(f"UPDATE mail_map SET {s}_folder=?, {s}_uid=?, {d}_folder=?, {d}_uid=? WHERE id=?",
               (name, uid, target, new_uid, i))


def _remove(db, box, s, vanished, dst, allow):
    """Messages the owner deleted on src."""
    if not vanished:
        return 0
    total = db.execute("SELECT COUNT(*) FROM mail_map WHERE box=?", (box,)).fetchone()[0]
    too_many(len(vanished), total, allow, f"messages of {box} are gone from the {s} server")
    by_folder = {}
    for i, dfold, duid in vanished:
        by_folder.setdefault(dfold, []).append((i, duid))
    n = 0
    folders = dst.folders()
    for dfold, items in by_folder.items():
        if dfold in folders:
            dst.select(dfold, False)
            there = dst.flags()
            uids = [u for _, u in items if u in there]
            if uids:
                dst.expunge(uids)
            n += len(uids)
        db.executemany("DELETE FROM mail_map WHERE id=?", [(i,) for i, _ in items])
    return n
