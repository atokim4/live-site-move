"""Copy the site's files. What is on the other side is compared by content hash, never by time or size."""
import base64, re
from concurrent.futures import ThreadPoolExecutor
from . import MoveError
from .hosts import pipe


def manifest(host, exclude):
    got = host.helper("manifest", root=host.root, exclude=exclude)
    if got["unreadable"]:
        names = [base64.b64decode(p).decode("utf8", "replace") for p in got["unreadable"]]
        raise MoveError(f"{host.name}: {len(names)} files or folders can't be read by this login, so they can't be moved: "
                        f"{names[:5]}. Fix their rights, or list them under exclude in the plan")
    rows = got["list"]
    return {base64.b64decode(r["p"]): (r["t"], r.get("h"), r["m"]) for r in rows}


def both(src, dst, exclude):
    with ThreadPoolExecutor(2) as pool:
        return pool.map(lambda h: manifest(h, exclude), (src, dst))


def sync(journal, src, dst, exclude, allow_deletes=False):
    """Make dst equal to src. Only files this tool copied before are ever deleted. Returns what it did."""
    a, b = both(src, dst, exclude)
    want = [p for p, e in a.items() if b.get(p) != e]
    for p in want:
        if p in b and b[p][0] != a[p][0] and "d" in (b[p][0], a[p][0]):
            raise MoveError(f"{dst.name}: {p!r} is a folder on one side and a file on the other; sort it out by hand")
        if p.rsplit(b"/", 1)[-1] in (b".user.ini", b".htaccess"):
            if a[p][0] == "l":
                raise MoveError(f"{src.name}: {p.decode('utf8', 'replace')} is a symlink, which could bypass the gate")
            if a[p][0] == "f":
                raw = src.run(["dd", "status=none", "iflag=nofollow", f"if={src.root}/{p.decode('utf8', 'surrogateescape')}"], ok=(0, 1))
                if re.search(rb"""(?im)(?:^|[;{\s])(?:php_(?:admin_)?value\s+)?["']?auto_prepend_file\b""", raw):
                    raise MoveError(f"{src.name}: {p.decode('utf8', 'replace')} sets auto_prepend_file, so the gate would not stand in front of it")
    db = journal.db
    ours = {bytes(p) for (p,) in db.execute("SELECT path FROM copied_file WHERE side=?", (dst.name,))}
    gone = sorted((p for p in b if p not in a and p in ours), key=len, reverse=True)         # deepest first
    too_many(len(gone), len(b), allow_deletes, f"files and folders are gone from the {src.name} host")
    if want:
        # Names go in as a zero-separated list, so spaces, line breaks or a leading "-" in a name mean nothing.
        # With --no-recursion a folder brings only itself and its rights.
        pipe(src, ["tar", "-C", src.root, "--null", "--verbatim-files-from", "--no-recursion", "--ignore-failed-read",
                   "-cf", "-", "-T", "-"],
             dst, ["tar", "-C", dst.root, "--no-same-owner", "--delay-directory-restore", "-xpf", "-"], b"\0".join(want),
             src_ok=(0, 1))          # 1: a visitor's upload changed while tar read it. The hashes of the next pass see that.
        links = [(p, to) for p in want if a[p][0] == "l" and (to := base64.b64decode(a[p][1])).startswith(b"\0")]
        if links:
            dst.helper("relink", root=dst.root, links=[[base64.b64encode(p).decode(), base64.b64encode(to[1:]).decode()] for p, to in links])
    db.execute("BEGIN")
    db.executemany("INSERT OR IGNORE INTO copied_file VALUES (?,?)", [(dst.name, p) for p in a])
    db.executemany("INSERT OR IGNORE INTO copied_file VALUES (?,?)", [(src.name, p) for p in a])
    db.execute("COMMIT")
    if gone:
        dst.helper("remove", root=dst.root, paths=[base64.b64encode(p).decode() for p in gone])
    return {"copied": len(want), "removed": len(gone)}


def too_many(gone, total, allow, what, few=20):
    """A disk that is not mounted or a restored empty site looks the same as "the owner deleted everything"."""
    if (gone > max(few, total // 4) or gone == total and gone >= min(few, 5)) and not allow:
        raise MoveError(f"{gone} of {total} {what}. If they were really deleted, run again with --allow-deletes; "
                        "nothing was removed on the other side")


def differences(src, dst, exclude):
    """Paths that are missing or different on dst, and paths only dst has."""
    a, b = both(src, dst, exclude)
    return [p for p in a if b.get(p) != a[p]], [p for p in b if p not in a]
