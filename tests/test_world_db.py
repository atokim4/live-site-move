import subprocess, threading, time, unittest
from livemove import MoveError, database
from livemove.hosts import Host
from livemove.journal import Journal
from livemove.serialized import compile_pairs
from world import site
from world.servers import RUN, env

ODD = r"""
SET time_zone='+00:00'; SET sql_mode='';
CREATE TABLE `odd ``name	x` (`a b` INT, `c``d` VARCHAR(50), KEY (`c``d`)) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
INSERT INTO `odd ``name	x` VALUES (1,'same'),(1,'same'),(NULL,NULL),(0,''),(2,'/OLD/x');
CREATE TABLE kinds (id INT PRIMARY KEY, b BLOB, bits BIT(9), d DATE, dt DATETIME(6), ts TIMESTAMP(3) NULL, f DOUBLE, n DECIMAL(30,10),
  j JSON, e ENUM('ä','b'), s SET('x','y'), g VARCHAR(80) AS (CONCAT(id,'/OLD')) STORED, y YEAR, l LONGTEXT, u INT UNSIGNED ZEROFILL) DEFAULT CHARSET=utf8mb4;
INSERT INTO kinds (id,b,bits,d,dt,ts,f,n,j,e,s,y,l,u) VALUES
 (1,0x00FF0A0D275C1A,b'101010101','0000-00-00','2024-02-29 23:59:59.123456','2024-10-27 02:30:00.5',0.1,12345678901234567890.0123456789,
  '{"dir": "/OLD/up", "n": 1.0}','ä','x,y',2024,'👍 "/OLD"',7),
 (2,CONCAT(0x00,'/OLD/bin',0xFF),NULL,NULL,NULL,NULL,1e300,-0.0000000001,NULL,NULL,'',NULL,REPEAT('é',70000),0);
CREATE TABLE late (id INT AUTO_INCREMENT PRIMARY KEY, v VARCHAR(90) CHARACTER SET latin1, ch TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP) AUTO_INCREMENT=500;
INSERT INTO late (v, ch) VALUES ('Zürich /OLD/é','2020-01-01 00:00:00');
CREATE TABLE empty_one (id INT);
CREATE VIEW v_odd AS SELECT COUNT(*) AS n FROM `odd ``name	x`;
CREATE FUNCTION twice(a INT) RETURNS INT DETERMINISTIC RETURN a*2;
CREATE TRIGGER late_ai BEFORE INSERT ON late FOR EACH ROW SET NEW.v = CONCAT(NEW.v, ';');
"""


class Db(unittest.TestCase):
    maria = False
    seed = 91

    def setUp(self):
        self.s = site.Setup(f"u{self.seed}.test", maria=self.maria)
        folder = RUN / "seeds" / f"db{self.seed}"
        folder.mkdir(parents=True, exist_ok=True)
        self.old, self.new = (Host(n, site.conf(self.s, n, folder)) for n in ("old", "new"))
        for n in ("old", "new"):
            site.sql(n, f"DROP DATABASE IF EXISTS {self.s.db}; CREATE DATABASE {self.s.db} CHARACTER SET utf8mb4;", maria=self.maria and n == "old")
        self.a, self.b = database.Database(self.old), database.Database(self.new)
        self.journal = Journal(":memory:")
        self.addCleanup(self.journal.db.close)

    def copy(self, back=False, pairs=(("/OLD", "/a/new/place"),)):
        return database.copy(self.journal, *((self.new, self.old) if back else (self.old, self.new)), [p[::-1] if back else p for p in pairs])

    def test_odd_tables_there_and_back(self):
        self.a.execute(ODD)
        if self.maria:
            self.assertIn("kinds", database.doubts(self.a, self.b)[0])
            self.a.execute("ALTER TABLE kinds MODIFY g VARCHAR(80); UPDATE kinds SET g=NULL")
        self.assertEqual(database.doubts(self.a, self.b), [])
        first = self.a.fingerprints()
        self.assertEqual(len(self.copy()["copied"]), 4)
        self.assertEqual(self.copy()["copied"], [])                               # nothing changed: nothing to do
        self.assertEqual(self.b.rows("SELECT `c``d` FROM `odd ``name\tx` WHERE `a b`=2"), [["/a/new/place/x"]])
        self.assertEqual(self.b.rows("SELECT b=CONCAT(0x00,'/a/new/place/bin',0xFF), LENGTH(l) FROM kinds WHERE id=2"), [["1", "140000"]])
        self.assertEqual(self.b.rows("SELECT g, l FROM kinds WHERE id=1"), [["NULL" if self.maria else "1/OLD", '👍 "/a/new/place"']])
        self.assertEqual(self.b.rows("SELECT JSON_UNQUOTE(JSON_EXTRACT(j,'$.dir')) FROM kinds WHERE id=1"), [["/a/new/place/up"]])
        self.assertEqual(self.b.rows("SET time_zone='+00:00'; SELECT v, ch FROM late"), [["Zürich /a/new/place/é", "2020-01-01 00:00:00"]])
        self.assertEqual(self.b.rows("SELECT n, twice(4) FROM v_odd"), [["5", "8"]])
        self.b.execute("INSERT INTO late (v) VALUES ('on new')")
        self.assertEqual(self.b.rows("SELECT id, v FROM late WHERE id>500"), [["501", "on new;"]])
        self.assertEqual(self.copy(back=True)["copied"][-1:], ["odd `name\tx"])
        self.b.execute("DROP TABLE empty_one")
        self.copy(back=True)
        self.assertNotIn("empty_one", self.a.tables())
        back = self.a.fingerprints()
        self.assertEqual(self.a.rows("SELECT v FROM late WHERE id=501"), [["on new;"]])
        for t in ("kinds", "odd `name\tx"):
            self.assertEqual(back[t][0], first[t][0], t)

    def test_character_sets_written_in_other_words(self):
        """SHOW CREATE TABLE names the character set of a column or leaves it out, depending on how the table was made."""
        self.a.execute("""CREATE TABLE w (a VARCHAR(9) NOT NULL, b ENUM('x','ü') DEFAULT 'x', c TEXT CHARACTER SET latin1, d VARCHAR(5) CHARACTER SET utf8mb4 COLLATE utf8mb4_bin,
            e INT COMMENT 'COLLATE me') DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci; INSERT INTO w (a, c) VALUES ('é', 'é');""")
        self.assertEqual(self.copy()["copied"], ["w"])
        self.assertEqual(self.copy()["copied"], [])
        before = self.a.fingerprints()["w"]
        self.a.execute("ALTER TABLE w MODIFY d VARCHAR(5) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        self.assertNotEqual(self.a.fingerprints()["w"], before)
        self.assertEqual(self.copy()["copied"], ["w"])

    def test_test_orders_on_the_new_host_are_gone(self):
        self.a.execute("CREATE TABLE o (id INT AUTO_INCREMENT PRIMARY KEY); INSERT INTO o VALUES (1),(2);")
        self.copy()
        self.b.execute("INSERT INTO o VALUES (3)")
        self.assertEqual(self.copy()["copied"], ["o"])
        self.assertEqual(self.b.rows("SELECT COUNT(*) FROM o"), [["2"]])

    def test_a_row_that_does_not_arrive_is_noticed(self):
        self.a.execute("CREATE TABLE o (id INT); INSERT INTO o VALUES (1),(1),(2);")
        real = database.pipe

        def lossy(*a, **k):
            real(*a, **k)
            self.b.execute("DELETE FROM o LIMIT 1")
        database.pipe = lossy
        self.addCleanup(setattr, database, "pipe", real)
        with self.assertRaisesRegex(MoveError, "not the same"):
            self.copy()

    def test_tables_that_are_gone(self):
        for t in "abc":
            self.a.execute(f"CREATE TABLE {t} (id INT PRIMARY KEY); INSERT INTO {t} VALUES (1);")
        self.copy()
        self.a.execute("DROP TABLE a, b, c")
        with self.assertRaisesRegex(MoveError, "3 of 3 tables are gone"):
            self.copy()
        self.assertEqual(self.b.tables(), ["a", "b", "c"])
        database.copy(self.journal, self.old, self.new, [], allow_deletes=True)
        self.assertEqual(self.b.tables(), [])

    def test_a_path_that_no_longer_fits_is_an_error(self):
        self.a.execute("CREATE TABLE o (id INT PRIMARY KEY, v VARCHAR(18)); INSERT INTO o VALUES (1, '/OLD/1'), (2, '/OLD/1234567');")
        with self.assertRaisesRegex(MoveError, "too long"):
            self.copy()
        self.assertEqual(self.b.rows("SELECT v FROM o ORDER BY id"), [["/OLD/1"], ["/OLD/1234567"]])      # all or nothing

    def test_many_rows_with_the_old_path(self):
        """Without the way through the primary key every changed row would read the whole table."""
        limit = "max_recursive_iterations" if self.maria else "cte_max_recursion_depth"
        self.a.execute(f"CREATE TABLE o (id INT, k VARCHAR(20), v VARCHAR(90), PRIMARY KEY (id, k)); SET {limit}=20000; INSERT INTO o "
                       "WITH RECURSIVE n (i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<12000) SELECT i, CONCAT('u-', i%7), CONCAT('/OLD/', i) FROM n;")
        t0 = time.time()
        self.copy()
        self.assertLess(time.time() - t0, 12)
        self.assertEqual(self.b.rows("SELECT COUNT(*) FROM o WHERE v=CONCAT('/a/new/place/', id) AND k=CONCAT('u-', id%7)"), [["12000"]])

    def test_an_import_of_a_killed_run_is_waited_for(self):
        self.a.execute("CREATE TABLE o (id INT); INSERT INTO o VALUES (1);")
        busy = subprocess.Popen(self.b.host.argv(self.b.cli), stdin=subprocess.PIPE)
        busy.stdin.write(b"DO SLEEP(1); CREATE TABLE IF NOT EXISTS o (id INT); INSERT INTO o VALUES (9);\n")
        busy.stdin.close()
        time.sleep(0.4)
        self.copy()
        busy.wait()
        self.assertEqual(self.b.rows("SELECT id FROM o"), [["1"]])


class DbFromMaria(Db):
    maria = True
    seed = 92

    def test_sequences_and_history_are_found(self):
        self.a.execute("CREATE SEQUENCE numbers; CREATE TABLE hist (id INT) WITH SYSTEM VERSIONING;")
        got = "".join(database.doubts(self.a, self.b))
        self.assertIn("numbers (sequence)", got)
        self.assertIn("hist (system versioned)", got)
