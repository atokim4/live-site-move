"""Whole moves inside the test world, each with one thing out of the ordinary."""
import contextlib, io, json, os, shutil, subprocess, sys, threading, time, unittest
from livemove import MoveError, database, files
from livemove.steps import Move
from world import dnsctl, site
from world.servers import RUN, env
from world.traffic import Resolver, World



class WholeMove(unittest.TestCase):
    def setUp(self):                                             # own test sites for every test, so they can run side by side
        tests = unittest.defaultTestLoader.getTestCaseNames(type(self))
        self.number = iter(range(10 + 5 * tests.index(self._testMethodName), 1000))

    def begin(self, change=None, drain=0.2, **kinds):
        n = next(n for n in self.number if n % 2 or not kinds.get("rename"))      # odd test sites have a second name
        self.s = site.Setup(f"u{n}.test", **kinds)
        self.folder = RUN / "seeds" / self.s.domain
        shutil.rmtree(self.folder, ignore_errors=True)
        self.folder.mkdir(parents=True)
        self.promised = []
        site.build(self.s, n, lambda kind, **f: self.promised.append((kind, f)), orders=4, mails=3)
        self.plan = site.plan(self.s, self.folder, drain=drain)
        if change:
            p = json.loads(self.plan.read_text())
            change(p)
            self.plan.write_text(json.dumps(p))
        self.world = World(self.s, n, lambda kind, **f: self.promised.append((kind, f)))
        return self.move()

    def move(self, state="state"):
        d = self.folder / state
        d.mkdir(exist_ok=True)
        m = Move(json.loads(self.plan.read_text()), d)
        m.j.quiet = True
        self.addCleanup(m.j.db.close)
        self.addCleanup(m.close)
        return m

    def said(self, m):
        return "\n".join(t for (t,) in m.j.db.execute("SELECT what FROM log ORDER BY at"))

    def order(self, token):
        return self.world.post(Resolver(self.s.domain, 1), "/order", {"token": token, "customer": "x", "total": 1})

    def orders(self, side):
        d = database.Database(self.move("look").old if side == "old" else self.move("look").new)
        return [t for (t,) in d.rows("SELECT token FROM orders ORDER BY id")]

    def test_a_writer_that_ignores_the_gate_stops_the_move(self):
        for kind in ("table", "file"):
            with self.subTest(kind):
                m = self.begin()
                m.run("wait")
                old, real = database.Database(m.old), files.differences

                def differences(*a):                             # the last thing before the final look at the source
                    if kind == "table":
                        old.execute("INSERT INTO orders (token, customer, total) VALUES ('sneaky', 'x', 1)")
                    else:
                        open(f"{m.old.root}/public/uploads/sneaky", "w").close()
                    return real(*a)
                files.differences = differences
                try:
                    with self.assertRaisesRegex(MoveError, "past the gate|outside the site"):
                        m.run()
                finally:
                    files.differences = real
                self.assertEqual((m.old.helper("state")["mode"], m.new.helper("state")["mode"]), ("open", "standby"))
                self.assertTrue(self.order("after"))
                m.run()                                          # found and stopped: now it goes through
                self.assertEqual(m.old.helper("state")["mode"], "forward")
                self.assertEqual(self.orders("new")[-2:] if kind == "table" else self.orders("new")[-1:],
                                 ["sneaky", "after"] if kind == "table" else ["after"])

    def test_a_pause_that_runs_out(self):
        m = self.begin(lambda p: p["timing"].update(pause_max=0.5))
        m.run("wait")
        real = files.differences
        files.differences = lambda *a: (time.sleep(0.6), real(*a))[1]
        try:
            with self.assertRaisesRegex(MoveError, "not switched"):
                m.run()
        finally:
            files.differences = real
        self.assertTrue(self.order("meanwhile"))
        self.assertIn("meanwhile", self.orders("old"))

    def test_second_operator(self):
        m = self.begin()
        m.run("copy")
        run = lambda *a: subprocess.run([sys.executable, "-m", "livemove", other, *a], capture_output=True, text=True, env=env())
        other = str(self.folder / "copy-of-plan.json")
        shutil.copy(self.plan, other)
        for command in ("run", "mail", "rollback"):
            r = run(command)
            self.assertEqual((r.returncode, "from another computer" in r.stderr), (1, True), r.stderr)
        m.close()
        shutil.rmtree(self.folder / "copy-of-plan.state")
        shutil.copytree(self.folder / "state", self.folder / "copy-of-plan.state")      # with its notes it may go on
        r = run("run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nameservers", run("status").stdout)
        self.assertEqual(self.orders("new"), self.orders("old"))

    def test_dns_that_would_break(self):
        def zone(name, extra, change=None):
            m = self.begin(change)
            z = dnsctl.read_zone("old", self.s.domain) | extra
            dnsctl.write_zone("old", self.s.domain, {k: v for k, v in z.items() if v})
            end, got = time.time() + 3, None
            while time.time() < end:                             # the name server looks for new files every 0.1 s
                time.sleep(0.15)
                got = "\n".join(m.inventory()["stop"])
                if name in got:
                    break
            self.assertIn(name, got)
        mx = lambda p: p.update(mailboxes=[])
        zone("IPv6", {"@ AAAA": [2, ["2001:db8::1"]]})
        zone("dns.change", {"@ MX": [2, ["10 in.else.test."]]})
        zone("dns.keep", {}, mx)
        zone("DNSSEC", {"@ DNSKEY": [2, ["257 3 13 mdsswUyr3DPW132mOi8V9xESWE8jTo0dxCjjnopKl+GqJxpVXckHAeF+KkxLbxILfDLUT0rAK9iUzy1L53eKGQ=="]]})
        m = self.begin(lambda p: (mx(p), p["dns"].update(keep=["mail"])))
        self.assertEqual(m.inventory()["stop"], [])

    def test_there_and_back_and_there_and_finished(self):
        """Also a site that has its own auto_prepend_file, and a cron job with a % in it."""
        m = self.begin(lambda p: p.update(cron_others=["/not/ours"]), rename=True, tls=True)
        root = m.old.root
        with open(f"{root}/guard.php", "w") as f:
            f.write("<?php header('X-Guard: ' . __DIR__);")
        with open(f"{root}/public/.user.ini", "w") as f:
            f.write(f'auto_prepend_file = "{root}/guard.php" ; security\nupload_max_filesize = 20M\n')
        with open(RUN / "old/cron" / self.s.domain, "a") as f:
            f.write(f"5 4 * * * date +\\%Y > {root}/year\n1 1 * * * /not/ours {root}2/x\n")
        before = open(RUN / "old/cron" / self.s.domain).read()
        m.run()
        self.assertEqual(m.old.helper("state")["mode"], "forward")
        self.order("on-new")
        # a visitor who still has the old answer and asks under the old name is led to the new name
        old_way = lambda: m.fetch(m.old, "/")
        self.assertEqual(old_way()[0], 302)
        self.assertEqual(m.opened(m.new)["moved"]["to"], f"https://{self.s.name('new')}")
        m.rollback()
        self.order("back-on-old")
        self.assertEqual(m.new.helper("state")["mode"], "forward")
        self.assertEqual(old_way()[0], 200)
        m.run()
        self.order("on-new-again")
        self.assertEqual(self.orders("new")[4:], ["on-new", "back-on-old", "on-new-again"])
        with self.assertRaisesRegex(MoveError, "permanent redirect"):
            m.finish()
        real = m.fetch                                           # as if the owner had set that redirect up
        m.fetch = lambda host, path, headers=None: (301, b"") if (headers or {}).get("Host") == self.s.domain else real(host, path, headers)
        m.finish()
        m.fetch = real
        self.assertEqual(os.listdir(m.new.control), ["operator"] if os.path.exists(f"{m.new.control}/operator") else [])
        self.assertEqual(m.fetch(m.new, "/")[0], 200)
        self.assertEqual(open(f"{m.new.root}/public/.user.ini").read(),
                         f'auto_prepend_file = "{m.new.root}/guard.php" ; security\nupload_max_filesize = 20M\n')
        have = open(RUN / "new/cron" / self.s.domain).read()
        self.assertEqual(have.splitlines(), [l.replace(root, m.new.root) for l in before.splitlines() if root in l and "/not/ours" not in l])
        self.order("without-gate")
        self.assertIn("without-gate", self.orders("new"))

    def test_run_refuses_during_a_rollback(self):
        m = self.begin()
        m.run()
        m.once("back-start", lambda: None)
        m.once("back-switch", lambda: m.switch(True))            # killed here
        with self.assertRaisesRegex(MoveError, "rollback is half done"):
            m.run()
        m.rollback()
        self.assertEqual(m.old.helper("state")["mode"], "open")

    def test_finish_after_a_rollback(self):
        m = self.begin()
        with self.assertRaisesRegex(MoveError, "not finished"):
            m.finish()
        m.run("switch")
        with self.assertRaisesRegex(MoveError, "not finished"):
            m.finish()
        m.rollback()
        m.finish()
        self.assertFalse(os.path.exists(f"{m.old.control}/gate.php"))
        self.assertEqual(m.new.helper("state")["mode"], "forward")
        self.assertEqual(m.fetch(m.old, "/")[0], 200)
        self.assertTrue(self.order("without-gate"))
        self.assertIn("without-gate", self.orders("old"))
        self.assertEqual(dnsctl.read_zone("old", self.s.domain)["@ A"][1], [m.old.conf["web"]["ip"]])

    def test_the_answer_to_the_commit_is_lost(self):
        class Dead(BaseException):
            pass
        for error in (MoveError, Dead):                          # the line drops, or the tool dies at that moment
            with self.subTest(error.__name__):
                m = self.begin()
                m.run("wait")
                real = m.old.helper

                def helper(command, **k):
                    got = real(command, **k)
                    if command == "commit":
                        m.old.helper = real
                        raise error("line dropped")
                    return got
                m.old.helper = helper
                if error is Dead:
                    with self.assertRaises(Dead):
                        m.run()
                    self.assertEqual(m.new.helper("state")["mode"], "standby")
                    self.assertTrue(self.order("in-between"))        # runs on the new host although nobody told it
                m.run()
                self.assertTrue(self.order("after"))
                self.assertEqual(m.new.helper("state")["mode"], "open")
                self.assertEqual(self.orders("new")[4:], ["in-between", "after"] if error is Dead else ["after"])

    def test_check_stops(self):
        m = self.begin()
        os.mkdir(f"{m.old.root}/public/blog")
        with open(f"{m.old.root}/outside-ini", "w") as f:
            f.write("php_admin_value auto_prepend_file none\n")
        os.symlink(f"{m.old.root}/outside-ini", f"{m.old.root}/public/blog/.htaccess")
        with open(RUN / "old/cron" / self.s.domain, "a") as f:
            f.write(f"MAILTO=x\n# {m.old.root}/x\n@daily /opt/report\n1 2 * * * php {m.old.root}2/cron.php\n")
        got = "\n".join(m.inventory()["stop"])
        self.assertIn("public/blog/.htaccess", got)
        self.assertRegex(got, "@daily /opt/report; 1 2 .*2/cron.php")
        self.assertNotIn("MAILTO", got)
        with self.assertRaisesRegex(MoveError, "solved first"):
            m.run()
        shutil.rmtree(f"{m.old.root}/public/blog")
        os.unlink(f"{m.old.root}/outside-ini")
        p = json.loads(self.plan.read_text()) | {"cron_ours": ["/opt/report"], "cron_others": ["2/cron.php"]}
        self.plan.write_text(json.dumps(p))
        m = self.move()
        m.run("switch")
        self.assertEqual(m.crontab(m.old).count("cronrun.php"), m.crontab(m.new).count("cronrun.php"))
        self.assertIn("@daily", m.crontab(m.new))
        self.assertNotIn("2/cron.php", m.crontab(m.new))
        m.run("dns")
        m.inventory()                                            # a look now must not forget what the zone was before
        m.rollback()
        self.assertEqual(m.fetch(m.old, "/")[0], 200)
        self.assertEqual(dnsctl.read_zone("old", self.s.domain)["@ A"][1], [m.old.conf["web"]["ip"]])

    def test_a_crontab_that_was_being_written_when_the_tool_died(self):
        m = self.begin()
        jobs = {h: m.crontab(h) + "7 7 * * * /not/ours\n" for h in (m.old, m.new)}
        for h in jobs:
            (RUN / h.name / "cron" / self.s.domain).write_text(jobs[h])
        self.plan.write_text(json.dumps(json.loads(self.plan.read_text()) | {"cron_others": ["/not/ours"]}))
        for side, left in (("old", "0"), ("old", "20"), ("new", "0"), ("new", "30")):
            m = self.move()                                      # the crontab is emptied or cut short, then everything stops
            file = str(RUN / side / "cron" / self.s.domain)
            getattr(m, side).conf["crontab"]["write"] = ["sh", "-c", 'head -c "$1" > "$0"; exit 1', file, left]
            with self.assertRaisesRegex(MoveError, f"{side}: sh failed"):
                m.run("install")
            self.assertEqual(os.path.getsize(file), int(left))
        m = self.move()
        from_file = ["sh", "-c", 'test -f /dev/stdin && cat > "$0"']  # not from the connection, which can break
        for h in (m.old, m.new):
            h.conf["crontab"]["write"] = [*from_file, str(RUN / h.name / "cron" / self.s.domain)]
        m.run("install")
        for h in (m.old, m.new):
            now = m.crontab(h)
            self.assertEqual((now.count("cronrun.php"), now.count("/not/ours")), (1, 1), f"{h.name}: {now}")
            self.assertFalse(h.exists(f"{h.control}/crontab"))

    def test_check_changes_nothing(self):
        m = self.begin()
        look = lambda: sorted((str(p), p.stat().st_mtime_ns) for d in ("old", "new") for sub in ("www", "control", "cron", "zones")
                              for p in (RUN / d / sub).rglob("*") if self.s.db + "." in str(p))
        before = look()
        with open(f"{m.old.root}/public/hard.php", "w") as f:
            f.write(f"<?php // {m.old.root}/x")
        before = look()
        self.assertEqual(m.inventory()["stop"], [])
        self.assertIn("public/hard.php", self.said(m))
        self.assertEqual(look(), before)
