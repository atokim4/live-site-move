"""Copy the database table by table and prove every table is the same on both sides."""
import hashlib, re
from . import MoveError
from .files import too_many
from .hosts import pipe
from .serialized import compile_pairs, rewrite

TEXT = {"char", "varchar", "tinytext", "text", "mediumtext", "longtext", "json", "tinyblob", "blob", "mediumblob",
        "longblob", "varbinary"}
# Newer MariaDB dumps start with a line that the MySQL client can't read.
SANDBOX = rb"^/\*M?!999999"


def ident(name):
    return "`" + name.replace("`", "``") + "`"


class Database:
    def __init__(self, host):
        self.host, c = host, host.conf["mysql"]
        self.name = c["database"]
        login = [f"--defaults-file={c['defaults_file']}"]          # the password stays in that file, on that host
        # The named lock: when a run is killed, its import can still be busy on the server. The next one waits for it.
        self.cli = [c.get("mysql", "mysql"), *login, "--binary-mode", "--default-character-set=utf8mb4",
                    f"--init-command=DO GET_LOCK('livemove-{hashlib.sha1(self.name.encode()).hexdigest()[:16]}', 300)", self.name]
        # "loose": older and MariaDB versions of mysqldump don't know these two and go on without them.
        self.dump = [c.get("mysqldump", "mysqldump"), *login, "--default-character-set=utf8mb4",
                     "--loose-set-gtid-purged=OFF", "--loose-column-statistics=0"]

    def rows(self, sql):
        """Rows as lists of text. Ask for HEX() when a value can hold anything special."""
        out = self.host.run([*self.cli, "--batch", "--skip-column-names"], sql.encode())
        return [line.split("\t") for line in out.decode("utf8").split("\n")[:-1]]

    def execute(self, sql):
        self.host.run(self.cli, sql if isinstance(sql, bytes) else sql.encode())

    def version(self):
        return self.rows("SELECT VERSION()")[0][0]

    def names(self, kind):
        # HEX, because a table name can hold a tab or a line break
        return [bytes.fromhex(h).decode() for (h,) in self.rows(
            "SELECT HEX(CONVERT(table_name USING utf8mb4)) FROM information_schema.tables "
            f"WHERE table_schema=DATABASE() AND table_type='{kind}' ORDER BY table_name")]

    def tables(self):
        return self.names("BASE TABLE")

    def columns(self):
        cols = {}
        for t, c, typ, extra, cs in self.rows(
                "SELECT HEX(CONVERT(table_name USING utf8mb4)), HEX(CONVERT(column_name USING utf8mb4)), data_type, "
                "HEX(CONCAT(extra,'')), IFNULL(character_set_name,'') FROM information_schema.columns "
                "WHERE table_schema=DATABASE() ORDER BY table_name, ordinal_position"):
            cols.setdefault(bytes.fromhex(t).decode(), []).append(
                (bytes.fromhex(c).decode(), typ.lower(), bytes.fromhex(extra).decode().lower(), cs))
        return cols

    def fingerprints(self):
        """{table: (content, structure, next id)}. The content part is a sum over row hashes: it does not depend on
        row order, needs no primary key, and unlike XOR two equal rows don't cancel out."""
        cols = self.columns()
        tables = self.tables()
        if not tables:
            return {}
        q = []
        for i, t in enumerate(tables):
            parts = []
            for c, typ, _, _ in cols[t]:
                v = f"CAST({ident(c)} AS CHAR)" if typ == "json" else ident(c)
                v = f"CAST({v} AS BINARY)"
                parts.append(f"IFNULL(CONCAT(LENGTH({v}),':',{v}),'-')")
            q.append(f"SELECT {i}, COUNT(*), IFNULL(SUM(CAST(CONV(LEFT(h,15),16,10) AS UNSIGNED)),0), "
                     f"IFNULL(SUM(CAST(CONV(SUBSTRING(h,16,15),16,10) AS UNSIGNED)),0) FROM "
                     f"(SELECT SHA1(CONCAT_WS(',',{','.join(parts)})) AS h FROM {ident(t)}) x;")
            q.append(f"SHOW CREATE TABLE {ident(t)};")
        q.append("SELECT HEX(CONVERT(table_name USING utf8mb4)), GROUP_CONCAT(IFNULL(collation_name,'-') ORDER BY ordinal_position) "
                 "FROM information_schema.columns WHERE table_schema=DATABASE() GROUP BY table_name;")
        # Times are read in UTC, because the two servers may live in different time zones.
        out = self.rows("SET SESSION time_zone='+00:00', SESSION group_concat_max_len=1000000;\n" + "\n".join(q))
        sorts = {bytes.fromhex(t).decode(): c for t, c in out[2 * len(tables):]}
        res = {}
        for t, content, create in zip(tables, out[0:2 * len(tables):2], out[1:2 * len(tables):2]):
            text = create[1]
            auto = re.search(r"\) ENGINE=.* AUTO_INCREMENT=(\d+)", text)
            text = re.sub(r" AUTO_INCREMENT=\d+(?=[^)]*$)", "", text)
            # Whether it names a column's character set depends on the words the table was made with, so ask the server.
            text = re.sub(r" CHARACTER SET \w+| COLLATE \w+", "", text) + " " + sorts[t]
            res[t] = ("/".join(content[1:]), text, int(auto.group(1)) if auto else 0)
        return res


def doubts(src, dst):
    """What can't be copied between these two servers."""
    a, b, out = src.version(), dst.version(), []
    odd = src.rows("SELECT HEX(CONVERT(table_name USING utf8mb4)), table_type FROM information_schema.tables "
                   "WHERE table_schema=DATABASE() AND table_type NOT IN ('BASE TABLE', 'VIEW')")
    if odd:
        out.append("this tool can't copy " + ", ".join(f"{bytes.fromhex(h).decode()} ({t.lower()})" for h, t in odd))
    if "MariaDB" in a and "MariaDB" not in b:
        made = sorted({t for t, cols in src.columns().items() for _, _, extra, _ in cols if "generated" in extra})
        if made:
            out.append(f"tables {', '.join(made)} have generated columns, and MySQL can't read those from a MariaDB dump. "
                       "Use MariaDB on the new host too")
    return out


def _shape(db, tables):
    """What a table looks like, in words both MySQL and MariaDB use: columns, kinds, character sets."""
    same = {"json": "longtext", "utf8": "utf8mb3"}
    cols = db.columns()
    return {t: [(c, same.get(typ, typ), re.sub(r"default_generated|[() ]", "", extra).replace("current_timestamp", "now"),
                 "" if typ in ("json", "longtext") else same.get(cs, cs)) for c, typ, extra, cs in cols[t]] for t in tables}


def copy(journal, src_host, dst_host, pairs, allow_deletes=False):
    """Bring dst up to date. Only tables that changed since the last pass are copied. Returns the source fingerprints."""
    src, dst = Database(src_host), Database(dst_host)
    direction = f"{src_host.name}>{dst_host.name}"
    before, there = src.fingerprints(), dst.fingerprints()
    known = {n: (s, d) for n, s, d in journal.db.execute(
        "SELECT name, src, dst FROM copied_table WHERE direction=?", (direction,))}
    key = lambda f: "\n".join(map(str, f)) if f else ""
    # A table is up to date only when BOTH sides still look as they did after the last copy. A test order made on the
    # new host while rehearsing changes its side, so that table is copied again and the test order is gone.
    stale = [t for t in before if known.get(t) != (key(before[t]), key(there.get(t)))]
    journal.db.execute("DELETE FROM copied_table WHERE direction<>?", (direction,))
    dropped = [t for t in there if t not in before and t in known]
    too_many(len(dropped), len(there), allow_deletes, f"tables are gone from the {src_host.name} database", few=2)
    if stale:
        for t in stale:
            journal.db.execute("DELETE FROM copied_table WHERE name=?", (t,))
        pipe(src_host, [*src.dump, "--single-transaction", "--quick", "--hex-blob", "--skip-triggers",
                        "--no-tablespaces", "--skip-comments", src.name, "--", *stale], dst_host, dst.cli, skip_first=SANDBOX)
    if dropped:
        dst.execute("SET FOREIGN_KEY_CHECKS=0;" + "".join(f"DROP TABLE {ident(t)};" for t in dropped))
        for t in dropped:
            journal.db.execute("DELETE FROM copied_table WHERE name=?", (t,))
    if stale:
        copied, now = dst.fingerprints(), src.fingerprints()
        # SHOW CREATE TABLE reads differently in another version, so there the columns are compared instead.
        same = src.version() == dst.version()
        a, b = ({}, {}) if same else (_shape(src, stale), _shape(dst, stale))
        for t in stale:
            # Compared before addresses are changed. A live source may have moved on meanwhile; the next pass sees that.
            if now.get(t) == before[t] and (copied[t][0] != before[t][0] or same and copied[t][1] != before[t][1]
                                            or a.get(t) != b.get(t)):
                raise MoveError(f"table {t} is not the same after copying")
        if _rewrite(dst, stale, pairs):
            copied = dst.fingerprints()
        for t in stale:
            if now.get(t) == before[t]:
                journal.db.execute("INSERT OR REPLACE INTO copied_table VALUES (?,?,?,?)",
                                   (direction, t, key(before[t]), key(copied[t])))
    _code(src, dst)
    return {"tables": len(before), "copied": stale, "source": before}


def _rewrite(db, tables, pairs):
    """Change old paths and addresses inside values. Runs before triggers exist, and leaves "updated at" columns alone."""
    replace = compile_pairs(pairs)
    cols, keys = db.columns(), _keys(db)
    find, where = [], []
    for t in tables:
        stay = "".join(f", {ident(c)}={ident(c)}" for c, _, extra, _ in cols[t] if "on update" in extra)
        texts = [(c, typ, cs) for c, typ, extra, cs in cols[t] if typ in TEXT and "generated" not in extra]
        by_key = keys.get(t, [])
        for c, typ, charset in texts if pairs else []:
            v = f"CAST({ident(c)} AS CHAR)" if typ == "json" else ident(c)
            hit = " OR ".join(f"INSTR(CAST({v} AS BINARY), 0x{o.encode().hex()})" for old, _ in pairs
                              for o in {old, old.replace('/', chr(92) + '/')})
            ids = "".join(f", {ident(k)}" if kind == "int" else f", HEX(CAST({ident(k)} AS BINARY))" for k, kind in by_key)
            find.append(f"SELECT {'' if by_key else 'DISTINCT '}{len(where)}, HEX(CAST({v} AS BINARY)){ids} FROM {ident(t)} WHERE {hit};")
            where.append((t, c, typ, charset, v, stay, by_key))
    changed, updates = set(), []
    for n, h, *ids in db.rows("\n".join(find)) if find else []:
        t, c, typ, charset, v, stay, by_key = where[int(n)]
        old = bytes.fromhex(h)
        new = rewrite(old, replace)
        if new == old:
            continue
        charset = "utf8mb4" if typ == "json" else charset
        val = f"CAST(0x{new.hex()} AS CHAR CHARACTER SET {charset})" if charset else f"0x{new.hex()}"
        # By primary key where the table has one. Otherwise by value: slower, every value reads the table once.
        rows = " AND ".join(_key_eq(k, kind, i) for (k, kind), i in zip(by_key, ids)) or f"CAST({v} AS BINARY)=0x{h}"
        updates.append(f"UPDATE {ident(t)} SET {ident(c)}={val}{stay} WHERE {rows};")
        changed.add(t)
    if updates:                                              # one connection for all: this runs inside the write pause
        # Strict, or a new path that is too long for its column would be cut without a word.
        db.execute("SET SESSION sql_mode='STRICT_ALL_TABLES';\nSTART TRANSACTION;\n" + "\n".join(updates) + "\nCOMMIT;")
    return changed


def _key_eq(col, kind, raw):
    if kind == "int":
        return f"{ident(col)}={int(raw)}"
    lit = f"0x{raw}" if raw else "''"
    if kind:
        cs, coll = kind
        return f"{ident(col)}=CAST({lit} AS CHAR CHARACTER SET {cs}) COLLATE {coll}"
    return f"{ident(col)}={lit}"


def _keys(db):
    """{table: [(column, 'int' | (charset, collation) | '')]} for its primary key."""
    out = {}
    for t, c, typ, cs, coll in db.rows(
            "SELECT HEX(CONVERT(k.table_name USING utf8mb4)), HEX(CONVERT(k.column_name USING utf8mb4)), "
            "c.data_type, IFNULL(c.character_set_name,''), IFNULL(c.collation_name,'') "
            "FROM information_schema.key_column_usage k JOIN information_schema.columns c ON c.table_schema=k.table_schema "
            "AND c.table_name=k.table_name AND c.column_name=k.column_name "
            "WHERE k.table_schema=DATABASE() AND k.constraint_name='PRIMARY' ORDER BY k.ordinal_position"):
        typ = typ.lower()
        kind = "int" if typ.endswith("int") else (cs, coll) if typ in ("char", "varchar") and cs and coll else "" if typ in ("binary", "varbinary") else None
        out.setdefault(bytes.fromhex(t).decode(), []).append((bytes.fromhex(c).decode(), kind))
    return {t: cs for t, cs in out.items() if all(kind is not None for _, kind in cs)}


def _dumped(db, flags, names=()):
    text = db.host.run([*db.dump, *flags, "--no-tablespaces", "--skip-comments", db.name, "--", *names])
    return text.split(b"\n", 1)[1] if re.search(SANDBOX, text.split(b"\n", 1)[0]) else text


def _code(src, dst):
    """Views, triggers and stored routines: always taken fresh, after the data is in."""
    views = src.names("VIEW")
    text = _dumped(src, ["--no-data", "--no-create-info", "--no-create-db", "--triggers", "--routines"])
    if views:
        text += _dumped(src, ["--no-data", "--skip-triggers"], views)
    text = re.sub(rb"(CREATE|/\*!\d+)( )DEFINER=`(?:[^`]|``)*`@`(?:[^`]|``)*`", rb"\1", text)    # that user may not exist there
    if "MariaDB" not in dst.version():
        # MariaDB and MySQL 5.7 write this mode with every trigger. MySQL 8 dropped it and refuses the whole line.
        text = re.sub(rb"(?m)^/\*!\d+ SET sql_mode\s+= '[^'\n]*' \*/ ;$",
                      lambda m: re.sub(rb",?NO_AUTO_CREATE_USER", b"", m.group(0)).replace(b"= ',", b"= '"), text)
    drop = "".join(f"DROP TRIGGER IF EXISTS {ident(bytes.fromhex(h).decode())};" for (h,) in dst.rows(
        "SELECT HEX(CONVERT(trigger_name USING utf8mb4)) FROM information_schema.triggers WHERE trigger_schema=DATABASE()"))
    dst.execute(drop.encode() + b"\n" + text)
