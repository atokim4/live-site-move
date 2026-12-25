"""The gate in front of a page, over real HTTP: two of PHP's own small servers pass requests to each other."""
import base64, gzip, hashlib, http.client, json, os, socket, subprocess, threading, time
from .common import PHP, TwoFolders

PAGE = r"""<?php
header('X-From: ' . basename(dirname(__DIR__, 2)));
header('Set-Cookie: a=1'); header('Set-Cookie: b=2', false);
if (isset($_GET['slow'])) { file_put_contents(__DIR__ . '/slow', 'x'); usleep(400000); }
if (isset($_GET['many'])) { header('Cache-Control: private, no-store'); header('Cache-Control: max-age=600', false); header('Vary: Cookie'); header('Vary: Accept', false); }
if (isset($_GET['gzip'])) { if (ini_get('zlib.output_compression')) exit('packed'); header('Content-Encoding: gzip'); exit(gzencode('packed')); }
if (isset($_GET['where'])) { header('Location: /x'); }
if (isset($_GET['code'])) http_response_code((int)$_GET['code']);
$files = array_map(fn($f) => is_array($f['error']) ? array_map(fn($t, $n, $e) => [$n, $e, $e ? '' : sha1_file($t)], $f['tmp_name'], $f['name'], $f['error'])
    : [$f['name'], $f['error'], $f['error'] ? '' : sha1_file($f['tmp_name'])], $_FILES);
echo json_encode(['uri' => $_SERVER['REQUEST_URI'], 'method' => $_SERVER['REQUEST_METHOD'], 'post' => $_POST, 'files' => $files,
    'raw' => base64_encode(file_get_contents('php://input')), 'host' => $_SERVER['HTTP_HOST'], 'type' => $_SERVER['CONTENT_TYPE'] ?? '',
    'for' => $_SERVER['HTTP_X_FORWARDED_FOR'] ?? '', 'key' => $_SERVER['HTTP_X_LIVEMOVE_KEY'] ?? '', 'cookie' => $_SERVER['HTTP_COOKIE'] ?? '']);
"""


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class GateOverHttp(TwoFolders):
    ini = ()

    def setUp(self):
        super().setUp()
        self.port = {}
        for h in self.hosts:
            h.write(f"{h.control}/key", hashlib.sha256(b"secret").hexdigest().encode())
            with open(f"{h.docroot}/index.php", "w") as f:
                f.write(PAGE)
            port = self.port[h.name] = free_port()
            p = subprocess.Popen([PHP, "-d", f"auto_prepend_file={h.control}/gate.php", "-d", "display_errors=0", *self.ini, "-d", "upload_max_filesize=3M", "-d",
                                  "post_max_size=4M", "-S", f"127.0.0.1:{port}", "-t", h.docroot, f"{h.docroot}/index.php"],
                                 env={**os.environ, "PHP_CLI_SERVER_WORKERS": "4"}, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            self.addCleanup(lambda p=p: (os.killpg(p.pid, 9), p.wait()))
            for _ in range(200):
                try:
                    socket.create_connection(("127.0.0.1", port), 0.2).close()
                    break
                except OSError:
                    time.sleep(0.02)

    def ask(self, host, method="GET", path="/", body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port[host], timeout=30)
        c.putrequest(method, path, skip_host="Host" in headers, skip_accept_encoding=True)
        if body is not None:
            headers["Content-Length"] = str(len(body))
        for k, v in headers.items():
            c.putheader(k if "-" in k else k.replace("_", "-"), v)
        c.endheaders(body)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r, json.loads(data)
        except ValueError:
            return r, data

    def forward(self, **more):
        self.new.helper("set", mode="open")
        self.old.helper("set", mode="forward", to={"ip": "127.0.0.1", "port": self.port["new"], "scheme": "http", **more})

    def test_forward_keeps_the_request(self):
        self.forward()
        r, d = self.ask("old", "POST", "/a/../b%2Fc?x=1&y[]=%20#z", b'{"q": "\xc3\xbc"}', Host="shop.test", Content_Type="application/json",
                        Cookie="s=1", X_Livemove_Key="wrong")
        self.assertEqual((r.status, r.getheader("X-From")), (200, "new"))
        self.assertEqual((d["uri"].split("#")[0], d["method"], d["host"], d["type"]), ("/a/../b%2Fc?x=1&y[]=%20", "POST", "shop.test", "application/json"))
        self.assertEqual((d["raw"], d["for"], d["cookie"], d["key"]), ("eyJxIjogIsO8In0=", "127.0.0.1", "s=1", ""))
        self.assertEqual(r.headers.get_all("Set-Cookie"), ["a=1", "b=2"])
        self.assertEqual(self.ask("old", path="/?code=404")[0].status, 404)
        r, d = self.ask("old", "HEAD")
        self.assertEqual((r.status, d), (200, b""))
        self.forward(host="other.test")
        self.assertEqual(self.ask("old", Host="shop.test")[1]["host"], "other.test")

    def test_forward_puts_a_form_with_files_together_again(self):
        self.forward()
        part = lambda name, value, extra="": f'--B\r\nContent-Disposition: form-data; name="{name}"{extra}\r\n\r\n'.encode() + value + b"\r\n"
        big = os.urandom(2_500_000)
        body = (part("a", b"1") + part("list[k][]", b"@/etc/passwd") + part("list[k][]", b"") + part("t", "ü\r\n--B".encode())
                + part("both", b"text") + part("both", b"file", '; filename="q\\"\\\\2.txt"')
                + part("one", big, '; filename="фото \'1\'.jpg"') + part("many[x]", b"q", '; filename="q.txt"') + part("none", b"", '; filename=""')
                + b"--B--\r\n")
        kind = "multipart/form-data; boundary=B"
        direct, sent = (self.ask(h, "POST", "/", body, Host="shop.test", Content_Type=kind)[1] for h in ("new", "old"))
        self.assertEqual(sent["post"], direct["post"])
        self.assertEqual(sent["files"], direct["files"])
        self.assertEqual(sent["files"]["one"], ["фото '1'.jpg", 0, hashlib.sha1(big).hexdigest()])
        self.assertEqual((len(sent["files"]), sent["post"]["both"]), (4, "text"))
        empty = b"--B--\r\n"
        self.assertEqual(self.ask("old", "POST", "/", empty, Content_Type=kind)[0].status, 200)
        r, d = self.ask("old", "PUT", "/", body[:900], Content_Type=kind)       # PHP leaves forms sent with PUT alone, and so do we
        self.assertEqual((r.status, d["raw"], d["type"]), (200, base64.b64encode(body[:900]).decode(), kind))

    def test_too_large_is_refused_not_cut(self):
        self.forward()
        kind = "multipart/form-data; boundary=B"
        for size in (3_500_000, 5_000_000):                      # over the limit for one file, over the limit for a request
            body = b'--B\r\nContent-Disposition: form-data; name="f"; filename="f"\r\n\r\n' + b"x" * size + b"\r\n--B--\r\n"
            self.assertEqual(self.ask("old", "POST", "/", body, Content_Type=kind)[0].status, 413)
        self.assertEqual(self.ask("old", "PUT", "/", b"x" * 5_000_000, Content_Type="application/octet-stream")[0].status, 413)

    def test_answers_arrive_as_they_were_sent(self):
        self.forward()
        for h in ("new", "old"):
            r, d = self.ask(h, path="/?many=1")
            self.assertEqual((r.headers.get_all("Cache-Control"), r.headers.get_all("Vary")), (["private, no-store", "max-age=600"], ["Cookie", "Accept"]), h)
            r, d = self.ask(h, path="/?gzip=1", Accept_Encoding="gzip")
            self.assertEqual((gzip.decompress(d), r.getheader("Content-Encoding")), (b"packed", "gzip"), h)
            self.assertEqual(self.ask(h, path="/?where=1&code=202")[0].status, 202)
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            self.assertEqual(self.ask("old", method, "/", b"")[1]["method"], method)
        self.assertEqual(self.ask("old", "DELETE", "/", b"x")[1]["raw"], "eA==")

    def test_a_download_that_breaks_off_does_not_look_complete(self):
        s = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(s.close)

        def serve():
            c, _ = s.accept()
            c.recv(65536)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\npartial")
            c.close()
        threading.Thread(target=serve).start()
        self.old.helper("set", mode="forward", to={"ip": "127.0.0.1", "port": s.getsockname()[1], "scheme": "http"})
        with self.assertRaises(http.client.IncompleteRead):
            self.ask("old")

    def test_the_tool_dies_right_after_the_commit(self):
        """Nobody has told the new host yet that it is its turn. The first request passed on does."""
        proof = "p" * 20
        self.new.helper("set", mode="standby", then={"mode": "open"}, proof=hashlib.sha256(proof.encode()).hexdigest())
        self.old.helper("set", mode="open")
        self.old.helper("pause", id="a", seconds=9, drain=1)
        self.old.helper("commit", id="a", to={"ip": "127.0.0.1", "port": self.port["new"], "scheme": "http", "proof": proof})
        r, _ = self.ask("old", "POST", "/", b"", **{"X-Livemove-Proof": "mine", "X-Livemove_Proof": "bad"})
        self.assertEqual((r.status, r.getheader("X-From")), (200, "new"))
        got = []
        t = threading.Thread(target=lambda: got.append(self.ask("new", "POST", "/", b"", X_Livemove_Proof="guess")[0].status))
        t.start()
        time.sleep(0.3)
        self.assertEqual(got, [])
        self.new.helper("set", mode="open")
        t.join()

    def test_waiting_requests_come_back_in_a_rollback(self):
        self.forward()
        self.new.helper("pause", id="a", seconds=9, drain=1)
        got = []
        t = threading.Thread(target=lambda: got.append(self.ask("old", "POST", "/", b"x")))
        t.start()
        time.sleep(0.3)
        self.old.helper("set", mode="standby")
        self.new.helper("commit", id="a", to={"ip": "127.0.0.1", "port": self.port["old"], "scheme": "http"})
        time.sleep(0.1)
        self.old.helper("set", mode="open")
        t.join()
        r, d = got[0]
        self.assertEqual((r.status, r.getheader("X-From"), r.getheader("X-Livemove-Loop"), d["raw"]), (200, "old", None, "eA=="))

    def test_a_held_lock_does_not_hold_visitors_for_ever(self):
        import fcntl
        self.old.helper("set", mode="open")
        with open(f"{self.old.control}/lock") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            t0 = time.time()
            self.assertEqual(self.ask("old")[0].status, 503)
            self.assertLess(time.time() - t0, 28)

    def test_no_endless_loop(self):
        for h, o in (("old", "new"), ("new", "old")):
            dict(old=self.old, new=self.new)[h].helper("set", mode="forward", to={"ip": "127.0.0.1", "port": self.port[o], "scheme": "http"})
        self.assertEqual(self.ask("old", X_Livemove_Hop="1")[0].status, 508)

    def test_other_host_down(self):
        self.old.helper("set", mode="forward", to={"ip": "127.0.0.1", "port": free_port(), "scheme": "http"})
        self.assertEqual(self.ask("old")[0].status, 502)

    def test_pause_holds_requests_and_opens_by_itself(self):
        self.old.helper("set", mode="open")
        self.old.helper("pause", id="a", seconds=0.7, drain=1)
        t = time.time()
        r, _ = self.ask("old", "POST", "/", b"")
        self.assertEqual(r.status, 200)
        self.assertGreater(time.time() - t, 0.5)

    def test_waiting_requests_go_to_the_new_host_after_the_switch(self):
        self.old.helper("set", mode="open")
        self.new.helper("set", mode="standby")
        self.old.helper("pause", id="a", seconds=9, drain=1)
        got = []
        ts = [threading.Thread(target=lambda: got.append(self.ask("old")[0].getheader("X-From"))) for _ in range(3)]
        for t in ts:
            t.start()
        time.sleep(0.2)
        self.assertEqual(got, [])
        self.assertTrue(self.old.helper("commit", id="a", to={"ip": "127.0.0.1", "port": self.port["new"], "scheme": "http"})["ok"])
        self.new.helper("set", mode="open")
        for t in ts:
            t.join()
        self.assertEqual(got, ["new"] * 3)

    def test_pause_waits_for_a_page_that_is_still_busy(self):
        self.old.helper("set", mode="open")
        t = threading.Thread(target=lambda: self.ask("old", path="/?slow=1"))
        t.start()
        while not os.path.exists(f"{self.old.docroot}/slow"):
            time.sleep(0.005)
        t0 = time.time()
        self.assertTrue(self.old.helper("pause", id="a", seconds=5, drain=3)["ok"])
        self.assertGreater(time.time() - t0, 0.2)
        t.join()

    def test_rehearsal_needs_the_key(self):
        self.new.helper("set", mode="standby")
        self.assertEqual(self.ask("new", X_Livemove_Key="secret")[0].status, 200)
        got = []
        t = threading.Thread(target=lambda: got.append(self.ask("new", X_Livemove_Key="guess")[0].status))
        t.start()
        time.sleep(0.3)
        self.assertEqual(got, [])
        self.new.helper("set", mode="open")
        t.join()

    def test_broken_state_lets_nobody_write(self):
        with open(f"{self.old.control}/state.json", "w") as f:
            f.write("{")
        self.assertEqual(self.ask("old", "POST", "/", b"")[0].status, 503)

    def test_old_name_leads_to_the_new_one(self):
        self.new.helper("set", mode="open", moved={"from": ["old.test", "www.old.test"], "to": "https://new.test"})
        r, _ = self.ask("new", path="/p?q=1", Host="WWW.old.test:80")
        self.assertEqual((r.status, r.getheader("Location")), (302, "https://new.test/p?q=1"))
        self.assertEqual(self.ask("new", Host="old.test:8080")[0].getheader("Location"), "https://new.test:8080/")
        self.assertEqual(self.ask("new", Host="old.test:x.evil.test")[0].getheader("Location"), "https://new.test/")
        self.assertEqual(self.ask("new", path="http://evil.test/x", Host="old.test")[0].status, 400)
        self.assertEqual(self.ask("new", "POST", "/", b"", Host="old.test")[0].status, 200)
        self.assertEqual(self.ask("new", Host="new.test")[0].status, 200)

    def test_cron_runs_only_where_the_site_is_open(self):
        import base64
        cmd = base64.b64encode(b"echo ran; exit 3").decode()
        run = lambda: subprocess.run([PHP, f"{self.old.control}/cronrun.php", cmd], capture_output=True)
        for state, want in ((dict(mode="open"), (3, b"ran\n")), (dict(mode="standby"), (0, b"")), (dict(mode="forward", to={}), (0, b"")),
                            (dict(mode="paused", id="a", until=time.time() + 9), (0, b"")), (dict(mode="paused", id="a", until=1), (3, b"ran\n"))):
            self.old.helper("set", **state)
            r = run()
            self.assertEqual((r.returncode, r.stdout), want, state)


class GateOnAStrictHost(GateOverHttp):
    """The same with what some shared hosts set."""
    ini = ("-d", "disable_functions=set_time_limit,ignore_user_abort", "-d", "zlib.output_compression=On", "-d", "output_buffering=4096")
