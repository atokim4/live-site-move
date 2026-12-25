import re, unittest
from livemove import MoveError, mail
from livemove.journal import Journal
from world import site
from world.servers import IMAP, IP


class Killed(Exception):
    pass


class Mail(unittest.TestCase):
    n = 0

    def setUp(self):
        Mail.n += 1
        self.domain = f"u{Mail.n}.test"
        self.user = f"info@{self.domain}"
        self.journal = Journal(":memory:")
        self.addCleanup(self.journal.db.close)
        self.box = {}
        for side in ("old", "new"):
            c = site.imap(side, self.domain, "info")
            for row in c.list()[1]:
                name = row.decode().rsplit('"/" ', 1)[1]
                if int(c.select(name)[1][0] or 0):
                    c.store("1:*", "+FLAGS.SILENT", "(\\Deleted)")
                    c.expunge()
                c.close()
                c.delete(name)
            c.logout()
            self.box[side] = mail.Box(side, {"host": IP[side], "port": IMAP, "tls": False}, self.user, site.PASSWORD)
            self.addCleanup(self.box[side].close)

    def put(self, side, token, folder="INBOX", flags="", extra=""):
        raw = f"Subject: {token}\r\nMessage-ID: <same@else.test>\r\n{extra}\r\nHello {token}\r\n".encode()
        self.assertEqual(self.box[side].c.append(mail.quote(folder), f"({flags})", None, raw)[0], "OK")

    def sync(self, back=False, **k):
        a, b = ("new", "old") if back else ("old", "new")
        return mail.sync(self.journal, self.box[a], self.box[b], **k)

    def all(self, side):
        """[(folder, subject, flags)], sorted."""
        b, out = self.box[side], []
        for f in b.folders():
            b.select(f, True)
            flags = b.flags()
            for uid, _, raw in b.bodies(sorted(flags)):
                out.append((f, re.search(rb"Subject: (.*?)\r", raw).group(1).decode(), " ".join(sorted(flags[uid]))))
        return sorted(out)

    def do(self, side, folder, subject, what, *args):
        b = self.box[side]
        b.select(folder, False)
        uid = next(str(u) for u, _, raw in b.bodies(sorted(b.flags())) if f"Subject: {subject}\r".encode() in raw)
        if what == "star":
            b.ok(b.c.uid("STORE", uid, "+FLAGS", "(\\Flagged)"))
        elif what == "tag":
            b.ok(b.c.uid("STORE", uid, "+FLAGS", "($mine)"))
        elif what == "move":
            b.ok(b.c.uid("MOVE", uid, mail.quote(args[0])))
        else:
            b.expunge([int(uid)])

    def test_twins_and_odd_folders(self):
        for f in ('Kunden/Aufträge', 'a"b\\c', "R&D", "客户", "-x $(id)", "%n *"):
            self.box["old"].ok(self.box["old"].c.create(mail.quote(f)))
            self.put("old", "in " + f[:1], f, "\\Seen $work")
        for _ in range(3):
            self.put("old", "twin")                         # the very same message three times is three messages
        self.put("old", "8bit ü", extra="X-Odd: \"){5}\r\n (FLAGS) UID 7 APPENDUID 1 1\r\n")
        self.sync()
        self.assertEqual(len(self.all("old")), 10)
        self.assertEqual(self.all("new"), self.all("old"))
        self.assertEqual(sum(self.sync().values()), 0)

    def test_mail_that_is_already_there(self):
        """Copied by hand before, or the notes of an earlier move are lost."""
        for n in ("twin", "twin", "a", "b"):
            self.put("old", n, flags="\\Seen")
        for n in ("a", "twin", "other"):
            self.put("new", n)
        self.sync()
        want = sorted(self.all("old") + [("INBOX", "other", "")])
        self.assertEqual(self.all("new"), want)
        self.journal.db.execute("DELETE FROM mail_map")
        self.sync()
        self.assertEqual(self.all("new"), want)

    def test_killed_between_storing_and_writing_down(self):
        for i in range(4):
            self.put("old", "twin" if i < 2 else f"m{i}")
        real, left = mail._record, [2]

        def dying(*a):
            left[0] -= 1
            if left[0] == 0:
                raise Killed
            real(*a)
        for at in (1, 1, 2, 3):
            left[0] = at
            mail._record = dying
            try:
                self.sync()
            except Killed:
                if self.journal.db.in_transaction:
                    self.journal.db.execute("ROLLBACK")
            finally:
                mail._record = real
        self.sync()
        self.assertEqual(self.all("new"), self.all("old"))
        self.box["old"].ok(self.box["old"].c.create(mail.quote("Done")))
        self.put("old", "last")
        left[0], mail._record = 1, dying
        with self.assertRaises(Killed):
            self.sync()
        mail._record = real
        self.journal.db.execute("ROLLBACK")
        self.do("old", "INBOX", "last", "move", "Done")      # moved before the next run comes
        self.sync()
        self.assertEqual(self.all("new"), self.all("old"))

    def test_what_the_owner_does_on_either_side(self):
        for n in "abcdefg":
            self.put("old", n)
        for side in ("old", "new"):
            self.box[side].ok(self.box[side].c.create(mail.quote("Done")))
        self.sync()
        self.do("new", "INBOX", "a", "star")                 # done on the new server: a later pass must not undo it
        self.do("old", "INBOX", "b", "star")
        self.do("new", "INBOX", "b", "tag")
        self.do("old", "INBOX", "c", "move", "Done")
        self.do("new", "INBOX", "g", "delete")
        self.do("old", "INBOX", "g", "move", "Done")
        self.do("old", "INBOX", "d", "delete")
        self.do("new", "INBOX", "e", "delete")               # nor bring this back
        self.do("old", "INBOX", "e", "star")
        self.do("new", "INBOX", "f", "move", "Done")
        self.do("old", "INBOX", "f", "move", "Done")
        self.sync()
        self.assertEqual(self.all("new"), [("Done", "c", ""), ("Done", "f", ""), ("INBOX", "a", "\\Flagged"), ("INBOX", "b", "$mine \\Flagged")])
        self.sync(back=True)
        self.assertEqual(self.all("old"), self.all("new"))

    def test_folder_made_again_has_new_numbers(self):
        for side in ("old", "new"):                          # once on each side
            with self.subTest(side):
                f = f"Box {side}"
                self.box["old"].ok(self.box["old"].c.create(mail.quote(f)))
                for n in ("x", "x", "y", "z"):
                    self.put("old", n, f)
                self.sync()
                b = self.box[side]
                before = b.select(f, True)[0]
                b.c.close()
                b.ok(b.c.delete(mail.quote(f)))
                b.ok(b.c.create(mail.quote(f)))
                self.assertNotEqual(b.select(f, True)[0], before)
                for n in ("z", "x", "y", "x"):               # the same messages in another order
                    self.put(side, n, f)
                self.do("old", f, "y", "star")
                self.do("old", f, "z", "delete")
                self.sync()
                want = [(f, "x", ""), (f, "x", ""), (f, "y", "\\Flagged")]
                self.assertEqual([m for m in self.all("new") if m[0] == f], want)
                self.sync()
                self.assertEqual([m for m in self.all("new") if m[0] == f], want)

    def test_an_emptied_mailbox_stops_the_pass(self):
        for i in range(30):
            self.put("old", f"m{i}")
        self.sync()
        b = self.box["old"]
        b.select("INBOX", False)
        b.expunge(sorted(b.flags()))
        with self.assertRaisesRegex(MoveError, "30 of 30 messages of .* are gone"):
            self.sync()
        self.assertEqual(len(self.all("new")), 30)
        self.sync(allow_deletes=True)
        self.assertEqual(self.all("new"), [])

    def test_bare_lf_and_hostile_imap_responses(self):
        self.assertEqual(mail.digest(b"Subject: x\n\nLine 1\rLine 2\r\n"), mail.digest(b"Subject: x\r\n\r\nLine 1\r\nLine 2\r\n"))
        f = "Box LF"
        self.box["old"].ok(self.box["old"].c.create(mail.quote(f)))
        raw_lf = b"Subject: bare-lf\nMessage-ID: <lf@else.test>\n\nLine 1\nLine 2\n"
        self.assertEqual(self.box["old"].c.append(mail.quote(f), "(\\Seen)", None, raw_lf)[0], "OK")
        self.sync()
        b = self.box["new"]
        b.c.close()
        b.ok(b.c.delete(mail.quote(f)))
        b.ok(b.c.create(mail.quote(f)))
        self.assertEqual(b.c.append(mail.quote(f), "(\\Seen)", None, raw_lf)[0], "OK")
        self.sync()
        self.assertEqual(self.all("new"), [(f, "bare-lf", "\\Seen")])
        with self.assertRaisesRegex(MoveError, "UTF-7"):
            mail.utf7_decode("&A-")
        fake = object.__new__(mail.Box)
        fake.side = "old"
        fake.ok = lambda r: r
        fake.c = type("C", (), {"list": staticmethod(lambda: [(b'(\\HasNoChildren) "/" {5}', b'a"b'), b""])})()
        self.assertEqual(fake.folders(), {'a"b': ""})
        fake.c = type("C", (), {"uid": staticmethod(lambda *a: [b'1 (UID 1 FLAGS (\\Seen "bad))'])})()
        with self.assertRaisesRegex(MoveError, "flag"):
            fake.flags()
        fake.sizes = lambda u: {1: 10}
        fake.c = type("C", (), {"uid": staticmethod(lambda *a: [(b'1 (UID 1 INTERNALDATE "01-Jan-2026\r\nInject" BODY[] {2}', b"hi"), b")"])})()
        with self.assertRaisesRegex(MoveError, "INTERNALDATE"):
            list(fake.bodies([1]))
