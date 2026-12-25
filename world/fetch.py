"""python -m world.fetch     Downloads the servers of the test world into .tools and checks every file's SHA-256.

About 190 MB to download, 900 MB unpacked. Nothing is installed: no root, no Docker. Linux x86-64 with glibc 2.36 or newer
(Debian 12, Ubuntu 24.04), plus gcc, tar, xz and dpkg-deb.

The sums are the publisher's own where there is one: GitHub release assets, Debian's package index. For MySQL the file
matches the MD5 its download server gives. static-php.dev publishes none, so for PHP they only prove that you get the
file this was tested with.
"""
import hashlib, os, shutil, subprocess, sys, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TOOLS = Path(os.environ.get("LSM_TOOLS", Path(__file__).resolve().parents[1] / ".tools"))
GH, DEB = "https://github.com/", "https://snapshot.debian.org/archive/debian/20261218T000000Z/pool/main/"
PHP = "https://dl.static-php.dev/static-php-cli/common/"
FILES = [   # folder, url, sha256
    ("caddy", GH + "caddyserver/caddy/releases/download/v2.11.9/caddy_2.11.9_linux_amd64.tar.gz",
     "5b8cb7faf8726a2028ad96a66e54e6e81e8f361bc6175e5d22bbd997cc5177fb"),
    ("coredns", GH + "coredns/coredns/releases/download/v1.15.0/coredns_1.15.0_linux_amd64.tgz",
     "2495c5b8f3fab6d0a336c397f1227b75406d86e6ec7125744a29df9e936ab8cd"),
    ("stalwart", GH + "stalwartlabs/stalwart/releases/download/v1.3.2/stalwart-x86_64-unknown-linux-gnu.tar.gz",
     "93f67daa04f446db3ed077549e116f0aa8cd25e23fc8d26616fcfcdc5c56aa45"),
    ("cli", GH + "stalwartlabs/cli/releases/download/v2.0.2/stalwart-cli-x86_64-unknown-linux-gnu.tar.xz",
     "ec7ccb20e18d3ab734bcb385b5bb42e844da86910e2ed89b1f95ca7c08181f6f"),
    ("upx", GH + "upx/upx/releases/download/v5.3.1/upx-5.3.1-amd64_linux.tar.xz", 
     "a559745c9de96101f77cab4a71c396556181b748fcade73e51cc5a6268dcecad"),
    ("php", PHP + "php-8.4.23-cli-linux-x86_64.tar.gz", 
     "1aeed5bc7967977ca5b1da7163acd91bf9ba3ac56037045d4e91ee2ff2712bb7"),
    ("php", PHP + "php-8.4.23-fpm-linux-x86_64.tar.gz", 
     "baa5ddcf2f9aabff78848cb6851bb104a4c0873347b8ee65eb9bcf4760a4d31a"),
    ("mysql", "https://cdn.mysql.com/archives/mysql-8.4/mysql-8.4.7-linux-glibc2.28-x86_64-minimal.tar.xz", 
     "543ec7d310c4f0786344d243663e5db9e985b03e741ee935370ab08b3274f05a"),
    ("mysql/lib", DEB + "liba/libaio/libaio1_0.3.113-4_amd64.deb",
     "d1476e4beab3d85f8a7d31de94c27472711ed3ef399ce70708e24b259426125b"),
    ("mariadb", DEB + "m/mariadb/mariadb-server-core_10.11.18-0+deb12u1_amd64.deb",
     "46de441b75f8c10b6ca6c9f03335749b20b583f26737e51fecc9820b6bf24576"),
    ("mariadb", DEB + "m/mariadb/mariadb-client-core_10.11.18-0+deb12u1_amd64.deb",
     "8e8ebbffc4fc875430f55db426316df265bb8e6e69d11cae1a68d84e703cde3d"),
    ("mariadb", DEB + "m/mariadb/mariadb-client_10.11.18-0+deb12u1_amd64.deb",
     "29a815c47f69cac22e6a91e2f8ba8abfbdcf4c703df0c9f7d4977d29013489ad"),
    ("mariadb", DEB + "m/mariadb/libmariadb3_10.11.18-0+deb12u1_amd64.deb",
     "85a6c4f9aa64a1878a494c7c54419a543a0568d5333a90f55bd28e5e8d73bff2"),
    ("mariadb", DEB + "liba/libaio/libaio1_0.3.113-4_amd64.deb",
     "d1476e4beab3d85f8a7d31de94c27472711ed3ef399ce70708e24b259426125b"),
    ("mariadb", DEB + "libu/liburing/liburing2_2.3-3_amd64.deb",
     "c23077e3640e6cb4b819c134b3f41d5cf21b3edac099654b1b4142c3069a39a3"),
    ("mariadb", DEB + "n/ncurses/libncurses6_6.4-4_amd64.deb",
     "72300f09f02669c06c99b641ea795d52300ec7eb65eaccddf7bc3b72934f0ef5"),
    ("ssh", DEB + "o/openssh/openssh-server_9.2p1-2+deb12u10_amd64.deb",
     "933cd92a2329f9bf26d22660a834ae18ebdbe8df9c6127e4d9fcb098dac9cf72"),
    ("ssh", DEB + "o/openssh/openssh-client_9.2p1-2+deb12u10_amd64.deb",
     "42c250b8b9110382488c53c066a960bc564ddac2cb9e449f47b6cdbb5fc1cb60"),
    ("ssh", DEB + "t/tcp-wrappers/libwrap0_7.6.q-32_amd64.deb",
     "cbce2669a3ba4d74cfdc52b14f38014893e23d85a33d109a3422c342eefc55f8"),
]


def download(item):
    folder, url, want = item
    f = TOOLS / "downloads" / f"{want[:12]}-{url.rsplit('/', 1)[1]}"
    for attempt in range(3):
        if not f.exists():
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "live-site-move test setup"})
                with urllib.request.urlopen(req, timeout=120) as r, open(f"{f}.part", "wb") as out:
                    shutil.copyfileobj(r, out)
                os.replace(f"{f}.part", f)
            except OSError as e:
                if attempt == 2:
                    raise SystemExit(f"{url}: {e}")
                continue
        got = hashlib.sha256(f.read_bytes()).hexdigest()
        if got == want:
            return folder, f
        f.unlink()
    raise SystemExit(f"{url}: SHA-256 is {got}, expected {want}")


def unpack(folder, f):
    to = TOOLS / folder
    to.mkdir(parents=True, exist_ok=True)
    if f.suffix == ".deb":
        subprocess.run(["dpkg-deb", "-x", f, to], check=True)
        return
    subprocess.run(["tar", "-C", to, "--no-same-owner", "-xf", f], check=True)
    inner = [p for p in to.iterdir() if p.is_dir() and p.name.startswith(("mysql-8", "upx-", "stalwart-cli-"))]
    for d in inner:                                    # these archives hold one folder with a long name
        for p in d.iterdir():
            os.replace(p, to / p.name)
        d.rmdir()


def main():
    if (TOOLS / "ready").exists():
        return print(f"{TOOLS} is complete")
    if TOOLS.exists():
        for p in TOOLS.iterdir():                      # a half-finished run: keep the downloads, unpack again
            if p.is_dir() and p.name != "downloads":
                shutil.rmtree(p)
    (TOOLS / "downloads").mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(5) as pool:
        got = list(pool.map(download, FILES))
    for folder, f in got:
        unpack(folder, f)
    for n in ("php", "php-fpm"):                       # packed programs unpack themselves at every start: 180 ms instead of 20
        subprocess.run([TOOLS / "upx/upx", "-q", "-d", TOOLS / "php" / n], check=True, stdout=subprocess.DEVNULL)
    (TOOLS / "stalwart/stalwart").chmod(0o755)          # its archive forgets that
    lib = TOOLS / "mysql/lib"
    for p in (lib / "usr/lib/x86_64-linux-gnu").iterdir():
        os.replace(p, lib / p.name)
    shutil.rmtree(lib / "usr")
    # Not needed here, 250 MB.
    for p in [*lib.glob("*.a"), *(TOOLS / "mysql/bin").glob("mysqlslap")]:
        p.unlink()
    shutil.rmtree(TOOLS / "downloads")
    (TOOLS / "ready").touch()
    print("all files checked and unpacked in", TOOLS)


if __name__ == "__main__":
    sys.exit(main())
