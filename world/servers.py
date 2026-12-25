"""Start and stop the private servers of the test world. No root, no Docker, nothing outside loopback.

old host = 127.0.0.2, new host = 127.0.0.3. Each has its own Caddy, PHP-FPM, MySQL, CoreDNS, Stalwart
and sshd. The old host also has a MariaDB, in another time zone, for the moves that change the database server as well.
"""
import base64, hashlib, json, os, signal, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RUN = Path(os.environ.get("LSM_RUN", "/tmp/lsm-run"))
TOOLS = Path(os.environ.get("LSM_TOOLS", Path(__file__).resolve().parents[1] / ".tools"))
MYSQL = Path(os.environ.get("LSM_MYSQL", TOOLS / "mysql"))
IP = {"old": "127.0.0.2", "new": "127.0.0.3"}
HTTP, HTTPS, DNS, SMTP, IMAP, ADMIN, DB, SSH = 8088, 8443, 5353, 2525, 1143, 8081, 33070, 2222
MARIA = 33075                          # on the old host only
MAIL_ADMIN = "admin:local-test-only"
SIDES = ("old", "new")


NOSYNC = RUN / "nosync.so"
CA = RUN / "ca.pem"


def libs(folder):
    return ":".join(str(TOOLS / folder / p / "x86_64-linux-gnu") for p in ("usr/lib", "lib"))


def env():
    e = dict(os.environ)
    e["LD_LIBRARY_PATH"] = str(MYSQL / "lib")
    e["TZ"] = "UTC"
    e["LD_PRELOAD"] = str(NOSYNC)
    return e


def _spawn(name, argv, extra=None):
    log = open(RUN / f"{name}.log", "ab")
    e = env(); e.update(extra or {})
    p = subprocess.Popen([str(a) for a in argv], stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=e,
                         start_new_session=True, cwd=RUN)
    (RUN / f"{name}.pid").write_text(str(p.pid))
    return p


def _wait(ip, port, proc, name, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        try:
            socket.create_connection((ip, port), 0.3).close()
            return
        except OSError:
            if proc.poll() is not None:
                break
            time.sleep(0.05)
    raise SystemExit(f"{name} did not start, see {RUN}/{name}.log")


def stop(name):
    f = RUN / f"{name}.pid"
    if not f.exists():
        return
    pid = int(f.read_text())
    try:
        os.kill(pid, signal.SIGTERM)
        for _ in range(100):
            os.kill(pid, 0)
            try:
                os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                pass
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    f.unlink(missing_ok=True)


def mysql_up(side):
    data, port = RUN / side / "db", DB + SIDES.index(side)
    if not data.exists():
        subprocess.run([MYSQL / "bin/mysqld", "--no-defaults", "--initialize-insecure", f"--datadir={data}",
                        f"--basedir={MYSQL}"], check=True, env=env(), stderr=open(RUN / f"mysql-init-{side}.log", "wb"))
    sock = RUN / side / "mysql.sock"
    p = _spawn(f"mysql-{side}", [MYSQL / "bin/mysqld", "--no-defaults", f"--basedir={MYSQL}", f"--datadir={data}",
        f"--socket={sock}", f"--port={port}", f"--bind-address={IP[side]}", "--mysqlx=0", "--performance-schema=OFF",
        "--innodb-buffer-pool-size=96M", "--skip-log-bin", "--innodb-flush-log-at-trx-commit=2",
        "--max-connections=200", "--max-allowed-packet=64M", "--log-bin-trust-function-creators=1"])
    return p, port


def maria_up():
    data, base = RUN / "old/maria", TOOLS / "mariadb/usr"
    lib = {"LD_LIBRARY_PATH": libs("mariadb")}
    common = ["--no-defaults", f"--basedir={base}", f"--datadir={data}", f"--lc-messages-dir={base}/share/mysql"]
    if not data.exists():
        subprocess.run([base / "bin/mariadb-install-db", *common, "--auth-root-authentication-method=normal",
                        "--skip-test-db"], check=True, env=env() | lib, stdout=open(RUN / "maria-init.log", "wb"),
                       stderr=subprocess.STDOUT)
    return _spawn("maria-old", [base / "sbin/mariadbd", *common, f"--socket={RUN}/old/maria.sock", f"--port={MARIA}",
        f"--bind-address={IP['old']}", "--innodb-buffer-pool-size=64M", "--innodb-flush-log-at-trx-commit=2",
        "--max-connections=200", "--max-allowed-packet=64M", "--default-time-zone=+05:00",
        "--character-set-server=utf8mb4"], lib)


def ssh_up(side):
    """A real sshd for this side, as an ordinary user, with keys made for this run."""
    d, keys = RUN / side, RUN / "ssh"
    (d / "sshd.conf").write_text(f"""ListenAddress {IP[side]}:{SSH}
HostKey {keys}/host
AuthorizedKeysFile {keys}/user.pub
PidFile none
StrictModes no
UsePAM no
PasswordAuthentication no
MaxStartups 500
MaxSessions 100
""")
    return _spawn(f"ssh-{side}", [TOOLS / "ssh/usr/sbin/sshd", "-D", "-e", "-f", d / "sshd.conf"],
                  {"LD_LIBRARY_PATH": libs("ssh")})


def shared_files():
    """Keys, and small start scripts so each database program finds its own libraries, over SSH too."""
    keys, bin_ = RUN / "ssh", RUN / "bin"
    keys.mkdir(exist_ok=True, mode=0o700), bin_.mkdir(exist_ok=True)
    for n in ("host", "user"):
        if not (keys / n).exists():
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", n, "-f", keys / n], check=True)
    (keys / "config").write_text("".join(f"""Host {s}
  HostName {IP[s]}
  Port {SSH}
  IdentityFile {keys}/user
  IdentitiesOnly yes
  UserKnownHostsFile {keys}/known
  StrictHostKeyChecking accept-new
  LogLevel ERROR
  ControlMaster auto
  ControlPersist 20
""" for s in SIDES))
    for name, real, lib in (("mysql", MYSQL / "bin/mysql", MYSQL / "lib"), ("mysqldump", MYSQL / "bin/mysqldump", MYSQL / "lib"),
                            ("mariadb", TOOLS / "mariadb/usr/bin/mariadb", libs("mariadb")),
                            ("mariadb-dump", TOOLS / "mariadb/usr/bin/mariadb-dump", libs("mariadb"))):
        (bin_ / name).write_text(f'#!/bin/sh\nLD_LIBRARY_PATH="{lib}" exec "{real}" "$@"\n')
        (bin_ / name).chmod(0o755)


def write_configs(side):
    d = RUN / side
    (d / "www").mkdir(parents=True, exist_ok=True)
    (d / "zones").mkdir(exist_ok=True)
    (d / "tmp").mkdir(exist_ok=True)
    ip = IP[side]
    (d / "Caddyfile").write_text(f"""{{
	admin off
	auto_https off
	persist_config off
	storage file_system {d}/caddy
	skip_install_trust
	on_demand_tls {{
		ask http://{ip}:{HTTP}/ask-ok
	}}
}}
(site) {{
	bind {ip}
	root * {d}/www/{{host}}/public
	php_fastcgi unix/{d}/fpm.sock
	file_server
}}
http://:{HTTP} {{
	import site
	respond /ask-ok 200
}}
https://:{HTTPS} {{
	tls internal {{
		on_demand
	}}
	import site
}}
""")
    (d / "fpm.conf").write_text(f"""[global]
daemonize = no
error_log = {RUN}/fpm-{side}.err
[www]
listen = {d}/fpm.sock
pm = static
pm.max_children = 40
clear_env = no
catch_workers_output = yes
php_admin_value[upload_tmp_dir] = {d}/tmp
php_admin_value[session.save_path] = {d}/tmp
php_admin_value[upload_max_filesize] = 25M
php_admin_value[post_max_size] = 30M
php_admin_value[memory_limit] = 128M
""")
    (d / "php.ini").write_text("user_ini.cache_ttl = 1\ndisplay_errors = Off\nlog_errors = On\n")
    (d / "Corefile").write_text(f""".:{DNS} {{
	bind {ip}
	auto {{
		directory {d}/zones (.*)\\.zone {{1}}
		reload 100ms
	}}
}}
""")
    (d / "my.cnf").write_text(f"[client]\nuser=root\nsocket={d}/mysql.sock\n")
    (d / "maria.cnf").write_text(f"[client]\nuser=root\nsocket={d}/maria.sock\n")


def mail_settings(side):
    off = lambda v: {"else": v, "match": {}}
    http = {"description": "Sender IP throttle", "enable": False, "key": {"remoteIp": True},
            "match": off("true"), "rate": {"count": 100000, "period": 1000}}
    yield {"@type": "upsert", "object": "Application", "matchOn": ["description"], "value": {"app": {
        "description": "Stalwart Web Interface", "enable": False, "urlPrefix": {"/admin": True},
        "resourceUrl": "http://127.0.0.1:9/none.zip"}}}
    yield {"@type": "upsert", "object": "MtaInboundThrottle", "matchOn": ["description"], "value": {"t": http}}
    ip = IP[side]
    yield {"@type": "upsert", "object": "NetworkListener", "matchOn": ["name"], "value": {
        n: {"name": n, "bind": {f"{ip}:{p}": True}, "protocol": n, "useTls": False}
        for n, p in (("smtp", SMTP), ("imap", IMAP), ("http", ADMIN))}}
    yield {"@type": "update", "object": "MtaStageAuth", "value": {"require": off("false")}}
    yield {"@type": "update", "object": "MtaStageEhlo", "value": {"rejectNonFqdn": off("false")}}
    yield {"@type": "update", "object": "MtaStageData", "value": {"addReceivedHeader": off("true"),
           "enableSpamFilter": off("false"), "maxMessages": off("1000")}}
    yield {"@type": "update", "object": "SenderAuth", "value": {"dkimVerify": off("disable")}}
    # No search index: the test never searches text.
    yield {"@type": "update", "object": "Search", "value": {"indexEmail": False}}
    yield {"@type": "update", "object": "SpamSettings", "value": {"enable": False, "spamFilterRulesUrl": None}}
    yield {"@type": "update", "object": "Security", "value": {k: None for k in
           ("abuseBanRate", "authBanRate", "loiterBanRate", "scanBanRate")}}
    yield {"@type": "update", "object": "Imap", "value": {"allowPlainTextAuth": True, "rateLimit": None,
           "maxConcurrentConnections": None}}
    yield {"@type": "update", "object": "DnsResolver", "value": {"@type": "Custom", "servers": {"0": {
           "address": ip, "port": DNS, "protocol": "udp"}}, "attempts": 1, "timeout": 1000, "enableEdns": True,
           "maxConcurrentRequests": 1, "preserveIntermediates": True, "tcpOnError": False}}


def mail_boxes(domains, password):
    # Stored as a light hash: the test logs in thousands of times and the default takes 40 ms of CPU for each.
    secret = "{SHA256}" + base64.b64encode(hashlib.sha256(password.encode()).digest()).decode()
    for i, (dom, also) in enumerate(domains):
        yield {"@type": "upsert", "object": "Domain", "matchOn": ["name"], "value": {f"d{i}": {"name": dom, "aliases": {a: True for a in also},
               "certificateManagement": {"@type": "Manual"}, "dkimManagement": {"@type": "Manual"},
               "dnsManagement": {"@type": "Manual"}, "subAddressing": {"@type": "Enabled"}}}}
        yield {"@type": "upsert", "object": "Account", "matchOn": ["name", "domainId"], "value": {
            f"a{i}-{u}": {"@type": "User", "name": u, "domainId": f"#d{i}",
                          "credentials": {"0": {"@type": "Password", "secret": secret}}}
            for u in ("info", "sales", "boss")}}


def mail_apply(url, side, name, plan):
    f = RUN / side / f"{name}.ndjson"
    f.write_text("".join(json.dumps(x) + "\n" for x in plan))
    user, pw = MAIL_ADMIN.split(":")
    r = subprocess.run([TOOLS / "cli/stalwart-cli", "--url", url, "--user", user, "--password", pw, "apply", "--file", f],
                       capture_output=True, text=True)
    if r.returncode:
        raise SystemExit("mail setup failed:\n" + r.stdout[-2000:] + r.stderr[-2000:])


def mail_up(side):
    """First start in recovery mode to load the settings, then the normal start."""
    d = RUN / side
    (d / "mail").mkdir(exist_ok=True)
    conf = d / "mail.json"
    conf.write_text(json.dumps({"@type": "RocksDb", "path": f"{d}/mail"}))
    p = _spawn(f"mail-{side}", [TOOLS / "stalwart/stalwart", "--config", conf],
               {"STALWART_RECOVERY_MODE": "1", "STALWART_RECOVERY_ADMIN": MAIL_ADMIN})
    _wait("127.0.0.1", 8080, p, f"mail-{side}")
    mail_apply("http://127.0.0.1:8080", side, "settings", mail_settings(side))
    stop(f"mail-{side}")
    p = _spawn(f"mail-{side}", [TOOLS / "stalwart/stalwart", "--config", conf], {"STALWART_RECOVERY_ADMIN": MAIL_ADMIN})
    _wait(IP[side], IMAP, p, f"mail-{side}")
    _wait(IP[side], ADMIN, p, f"mail-{side}")


def mailboxes(domains, password="made-up-Mailbox-pass-71"):
    """Three mailboxes per move on both running servers. domains: (name on the old host, name on the new one). When the
    two differ, the new server takes mail for both."""
    lists = {"old": [(a, []) for a, _ in domains], "new": [(b, [a] if a != b else []) for a, b in domains]}
    parts = [(s, i, lists[s][i::2]) for s in SIDES for i in range(2)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(lambda a: mail_apply(f"http://{IP[a[0]]}:{ADMIN}", a[0], f"boxes{a[1]}", mail_boxes(a[2], password)),
                      [x for x in parts if x[2]]))


def up(domains=()):
    RUN.mkdir(parents=True, exist_ok=True)
    subprocess.run(["gcc", "-shared", "-fPIC", "-O2", "-o", NOSYNC, Path(__file__).with_name("nosync.c")], check=True)
    shared_files()
    for side in SIDES:
        write_configs(side)

    def web_and_db(side):
        d = RUN / side
        _spawn(f"fpm-{side}", [TOOLS / "php/php-fpm", "-F", "-c", d / "php.ini", "-y", d / "fpm.conf"])
        _spawn(f"dns-{side}", [TOOLS / "coredns/coredns", "-quiet", "-conf", d / "Corefile"])
        caddy = _spawn(f"caddy-{side}", [TOOLS / "caddy/caddy", "run", "--config", d / "Caddyfile", "--adapter",
                                         "caddyfile"])
        ssh = ssh_up(side)
        if side == "old":
            _wait(IP[side], MARIA, maria_up(), "maria-old")
        db, port = mysql_up(side)
        _wait(IP[side], SSH, ssh, f"ssh-{side}")
        _wait(IP[side], HTTP, caddy, f"caddy-{side}")
        _wait(IP[side], port, db, f"mysql-{side}")

    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(web_and_db, s) for s in SIDES]
        # The mail servers share one recovery port, so these two go one after the other.
        jobs.append(pool.submit(lambda: [mail_up(s) for s in SIDES]))
        for j in jobs:
            j.result()
    CA.write_bytes(b"".join((RUN / s / "caddy/pki/authorities/local/root.crt").read_bytes() for s in SIDES))
    mailboxes(list(domains))


def down():
    with ThreadPoolExecutor(10) as pool:
        list(pool.map(stop, [f"{n}-{s}" for s in SIDES for n in ("caddy", "fpm", "dns", "mail", "mysql", "ssh", "maria")]))


if __name__ == "__main__":
    if sys.argv[1] == "up":             # up tool:1-25 kill:1-10
        from . import site
        t = time.time()
        up([p for r in sys.argv[2:] for p in site.pairs(r)])
        print(f"up in {time.time() - t:.1f} s")
    else:
        down()
