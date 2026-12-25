import base64, multiprocessing, os, time, unittest
from livemove import MoveError, files
from livemove.hosts import Host
from .common import TwoFolders

ODD = ["-rf", "--checkpoint-action=exec=touch pwned", "$(touch pwned)", "a\nb", "\t", "фото.jpg", "a'b\"c", "*", "\\", " ",
       "..x", "x;touch pwned"]


class Files(TwoFolders):
    def tree(self, host):
        out = {}
        for d, dirs, names in os.walk(os.fsencode(host.root)):
            for n in dirs + names:
                p = os.path.join(d, n)
                out[os.path.relpath(p, os.fsencode(host.root))] = os.readlink(p) if os.path.islink(p) else \
                    None if os.path.isdir(p) else open(p, "rb").read()
        return out

    def test_odd_names_links_and_rights(self):
        root = os.fsencode(self.old.root)
        for i, n in enumerate([os.fsencode(n) for n in ODD] + [b"latin1-\xfc.jpg"]):
            os.mkdir(os.path.join(root, b"d" + n))
            for p in (os.path.join(root, n), os.path.join(root, b"d" + n, n)):
                with open(p, "wb") as f:
                    f.write(b"%d" % i)
        os.symlink("/etc", f"{self.old.root}/outside")
        os.symlink("nowhere", f"{self.old.root}/broken")
        os.chmod(f"{self.old.root}/public", 0o750)
        files.sync(self.journal, self.old, self.new, [])
        self.assertEqual(self.tree(self.old), self.tree(self.new))
        self.assertEqual(os.stat(f"{self.new.root}/public").st_mode & 0o777, 0o750)
        self.assertEqual(files.differences(self.old, self.new, []), ([], []))
        self.assertFalse(os.path.exists("pwned"))
        # deleting them again must not follow the link either
        for p in sorted(self.tree(self.old), key=len, reverse=True):
            full = os.path.join(root, p)
            os.unlink(full) if os.path.islink(full) or not os.path.isdir(full) else os.rmdir(full)
        with self.assertRaisesRegex(MoveError, "allow-deletes"):       # an empty site may also be a disk that is not mounted
            files.sync(self.journal, self.old, self.new, [])
        self.assertGreater(len(self.tree(self.new)), 20)
        files.sync(self.journal, self.old, self.new, [], allow_deletes=True)
        self.assertEqual(self.tree(self.new), {})
        self.assertTrue(os.path.exists("/etc/passwd"))

    def test_a_link_with_the_full_path_of_the_site(self):
        """Frameworks make links like public/storage -> /home/me/shop/storage/public."""
        os.makedirs(f"{self.old.root}/storage/ü")
        for name, to in (("in", "/storage/ü"), ("top", ""), ("next", "2/x")):
            os.symlink(self.old.root + to, f"{self.old.root}/public/{name}")
        files.sync(self.journal, self.old, self.new, [])
        at = lambda h, n: os.readlink(f"{h.root}/public/{n}")
        self.assertEqual([at(self.new, n) for n in ("in", "top", "next")],
                         [f"{self.new.root}/storage/ü", self.new.root, self.old.root + "2/x"])
        self.assertEqual(files.differences(self.old, self.new, []), ([], []))
        self.assertEqual(files.sync(self.journal, self.old, self.new, [])["copied"], 0)
        os.unlink(f"{self.new.root}/public/in")                        # and back, after a change on the new host
        os.symlink(f"{self.new.root}/public", f"{self.new.root}/public/in")
        files.sync(self.journal, self.new, self.old, [])
        self.assertEqual(at(self.old, "in"), f"{self.old.root}/public")
        os.symlink("/tmp", f"{self.new.root}/out")
        with self.assertRaisesRegex(MoveError, "leaves the site"):
            self.new.helper("relink", root=self.new.root, links=[[base64.b64encode(b"out/x").decode(), ""]])

    def test_same_size_and_time_but_other_content(self):
        for h, text in ((self.old, "one"), (self.new, "two")):
            with open(f"{h.root}/a", "w") as f:
                f.write(text)
            os.utime(f"{h.root}/a", (1e9, 1e9))
        files.sync(self.journal, self.old, self.new, [])
        self.assertEqual(open(f"{self.new.root}/a").read(), "one")

    def test_files_of_the_new_host_are_never_deleted(self):
        open(f"{self.new.root}/theirs", "w").close()
        files.sync(self.journal, self.old, self.new, [])
        self.assertTrue(os.path.exists(f"{self.new.root}/theirs"))

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_is_an_error_not_a_silent_gap(self):
        for make in (lambda p: open(p, "w").close(), os.mkdir):
            p = f"{self.old.root}/secret"
            make(p)
            os.chmod(p, 0)
            with self.assertRaisesRegex(MoveError, "can't be read.*secret"):
                files.sync(self.journal, self.old, self.new, [])
            os.chmod(p, 0o700)
            os.unlink(p) if os.path.isfile(p) else os.rmdir(p)

    def test_remove_stays_inside(self):
        victim = self.tmp / "victim"
        victim.write_text("x")
        os.symlink(self.tmp, f"{self.new.root}/up")
        for bad in (b"../victim", b"up/victim", b"/etc/passwd", b"a/../../victim", b""):
            with self.assertRaisesRegex(MoveError, "path"):
                self.new.helper("remove", root=self.new.root, paths=[base64.b64encode(bad).decode()])
        self.assertTrue(victim.exists())

    def test_symlinks_and_uploaded_inis_cannot_escape_or_bypass(self):
        secret = self.tmp / "secret.cnf"
        secret.write_text("password=keep")
        ini = f"{self.old.docroot}/.user.ini"
        os.symlink(secret, f"{ini}.livemove-tmp")
        self.old.write(ini, b"ok=1\n")
        self.assertEqual(secret.read_text(), "password=keep")
        os.unlink(ini)
        os.symlink(secret, ini)
        with self.assertRaisesRegex(MoveError, "symlink"):
            self.old.read(ini)
        with self.assertRaisesRegex(MoveError, "symlink"):
            self.old.write(ini, b"overwrite")
        self.assertEqual(secret.read_text(), "password=keep")
        os.unlink(ini)
        os.mkdir(f"{self.old.docroot}/uploads")
        os.mkfifo(f"{self.tmp}/fifo")
        os.symlink(f"{self.tmp}/fifo", f"{self.old.docroot}/uploads/.htaccess")
        with self.assertRaisesRegex(MoveError, "symlink"):
            files.sync(self.journal, self.old, self.new, [])
        os.unlink(f"{self.old.docroot}/uploads/.htaccess")
        with open(f"{self.old.docroot}/uploads/.user.ini", "w") as f:
            f.write("auto_prepend_file = none\n")
        with self.assertRaisesRegex(MoveError, "auto_prepend_file"):
            files.sync(self.journal, self.old, self.new, [])


def _pause(conf, who, start, out):
    host = Host("old", conf)
    try:
        host.helper("state")
        start.wait()
        out.put((who, host.helper("pause", id=who, seconds=5, drain=2)["ok"]))
    finally:
        host.close()


class Gate(TwoFolders):
    TO = {"ip": "127.0.0.1", "port": 1, "scheme": "http"}

    def test_commit_only_while_the_pause_lasts(self):
        h = self.old
        h.helper("set", mode="open")
        self.assertTrue(h.helper("pause", id="a", seconds=0.2, drain=1)["ok"])
        time.sleep(0.25)
        self.assertFalse(h.helper("commit", id="a", to=self.TO)["ok"])           # orders may have come in
        self.assertTrue(h.helper("pause", id="b", seconds=5, drain=1)["ok"])
        self.assertFalse(h.helper("commit", id="a", to=self.TO)["ok"])           # that pause is not a's
        self.assertFalse(h.helper("pause", id="a", seconds=5, drain=1)["ok"])
        h.helper("reopen", id="a")
        self.assertEqual(h.helper("state")["mode"], "paused")
        self.assertTrue(h.helper("commit", id="b", to=self.TO)["ok"])
        self.assertFalse(h.helper("pause", id="b", seconds=5, drain=1)["ok"])    # gone is gone

    def test_pause_waits_for_running_pages(self):
        import fcntl
        self.old.helper("set", mode="open")
        with open(f"{self.old.control}/lock") as page:
            fcntl.flock(page, fcntl.LOCK_SH)
            got = self.old.helper("pause", id="a", seconds=5, drain=0.2)
            self.assertFalse(got["ok"])
            self.assertEqual(self.old.helper("state")["mode"], "open")
        self.assertTrue(self.old.helper("pause", id="a", seconds=5, drain=0.2)["ok"])

    def test_two_processes_one_pause(self):
        for _ in range(15):
            self.old.helper("set", mode="open")
            self.old.close()
            start, out = multiprocessing.Event(), multiprocessing.Queue()
            ps = [multiprocessing.Process(target=_pause, args=(self.old.conf, w, start, out)) for w in "ab"]
            for p in ps:
                p.start()
            start.set()
            got = dict(out.get(timeout=10) for _ in ps)
            for p in ps:
                p.join()
            self.assertEqual(sorted(got.values()), [False, True])
            self.assertTrue(got[self.old.helper("state")["id"]])

    def test_one_operator(self):
        self.assertTrue(self.old.helper("claim", id="me")["ok"])
        self.assertTrue(self.old.helper("claim", id="me")["ok"])
        self.assertFalse(self.old.helper("claim", id="you")["ok"])
