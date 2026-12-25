"""What has been done so far, in one SQLite file, so a killed run can go on where it stopped."""
import json, re, sqlite3, time

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS log (at REAL, what TEXT);
CREATE TABLE IF NOT EXISTS copied_file (side TEXT, path TEXT, PRIMARY KEY (side, path));
CREATE TABLE IF NOT EXISTS copied_table (direction TEXT, name TEXT, src TEXT, dst TEXT, PRIMARY KEY (direction, name));
CREATE TABLE IF NOT EXISTS mail_folder (box TEXT, side TEXT, folder TEXT, uidvalidity INTEGER, PRIMARY KEY (box, side, folder));
CREATE TABLE IF NOT EXISTS mail_map (id INTEGER PRIMARY KEY, box TEXT, digest TEXT,
  old_folder TEXT, old_uid INTEGER, old_flags TEXT, new_folder TEXT, new_uid INTEGER, new_flags TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS mail_old ON mail_map (box, old_folder, old_uid);
CREATE UNIQUE INDEX IF NOT EXISTS mail_new ON mail_map (box, new_folder, new_uid);
CREATE TABLE IF NOT EXISTS mail_intent (box TEXT, side TEXT, src_folder TEXT, src_uid INTEGER, src_flags TEXT,
  dst_folder TEXT, uidnext INTEGER, digest TEXT, PRIMARY KEY (box, side, src_folder, src_uid));
"""


def clean(text):
    """File names and server answers may hold codes that drive a terminal."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", lambda m: f"\\x{ord(m.group(0)):02x}", text)


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=20, check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.quiet = False

    def get(self, k, default=None):
        r = self.db.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def set(self, k, v):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (k, json.dumps(v)))

    def say(self, text):
        text = clean(text)
        self.db.execute("INSERT INTO log VALUES (?,?)", (time.time(), text))
        if not self.quiet:
            print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)
