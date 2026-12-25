import json, unittest
from livemove.serialized import compile_pairs, rewrite
from .common import php

OLD, NEW = "/srv/shop", "/home/new/web/shop-ünï"
swap = compile_pairs([(OLD, NEW), ("old.test", "a-new.test")])


class Serialized(unittest.TestCase):
    def test_php_reads_every_rewritten_value(self):
        """Values written by PHP itself: rewritten here, they must be what PHP gets by changing the live objects."""
        code = r'''
        enum Size: string { case Big = 'b'; }
        class Theme { public $dir; protected $logo; private $deep; public ?Theme $self = null;
            function __construct($p) { $this->dir = "$p/x"; $this->logo = "$p/лого.png"; $this->deep = [1.5, true, null, "$p"]; } }
        function make($p, $d) { $t = new Theme($p); $t->self = $t; $a = ['k' => "$p/a"]; $a['ref'] = &$a['k'];
            return ['paths' => ["$p/up", "$p-2/keep", "x$p"], $p => 1, 'nested' => serialize(['in' => serialize(["$p/z"])]),
                    'json' => json_encode(['dir' => "$p/j"], JSON_UNESCAPED_UNICODE), 'obj' => $t, 'size' => Size::Big, 'refs' => $a, 'quote' => "\";s:3:\"$p\";",
                    'url' => "https://$d/?a=1", 'mail' => "info@$d", 'other' => "https://sub.$d/ my$d $d.br", 'n' => -5, 'e' => ''];
        }
        '''
        before = php(code + "echo serialize(make('%s', 'old.test'));" % OLD)
        # The two places PHP would change and we must not: another folder, another domain.
        want = php(code + "$v = make('%s', 'a-new.test'); $v['paths'][1] = '%s-2/keep'; $v['paths'][2] = 'x%s';"
                          "$v['other'] = 'https://sub.old.test/ myold.test old.test.br'; echo serialize($v);" % (NEW, OLD, OLD))
        self.assertEqual(rewrite(before, swap).decode(), want.decode())

    def test_json_slashes(self):
        got = rewrite(json.dumps({"p": OLD + "/a"}).replace("/", "\\/").encode(), swap)
        self.assertEqual(json.loads(got)["p"], NEW + "/a")

    def test_boundaries(self):
        for text in ("/srv/shop2", "/x/srv/shop", "/srv/shop-old", "/srv/shop.bak", "notold.test", "old.test.org"):
            self.assertEqual(rewrite(text.encode(), swap), text.encode())
        for text in ("/srv/shop", "'/srv/shop'", "see /srv/shop.", "/srv/shop/", "http://old.test:80"):
            self.assertNotEqual(rewrite(text.encode(), swap), text.encode())

    def test_text_that_only_looks_serialized(self):
        for text in (b's:9:"/srv/shop', b'a:1:{s:99:"/srv/shop";}', b"a:-1:{/srv/shop}", b"s:x:/srv/shop",
                     b'a:1:{i:0;s:9:"/srv/shop";', b"i:/srv/shop;" * 30, b"a:1:{" * 5000 + b"/srv/shop"):
            self.assertEqual(rewrite(text, swap), text.replace(OLD.encode(), NEW.encode()))

    def test_nested_without_end(self):
        """Made by an attacker: it has to come out quickly, and unharmed."""
        import time
        v = b"/old/x"
        for _ in range(3000):
            v = b's:%d:"%s";' % (len(v), v) if len(v) < 60000 else v
        many = b"a:1:{i:0;" * 5000 + b"/old/x"
        back = b"/old"
        for _ in range(9):
            elem = b's:%d:"%s";' % (len(back), back)
            for d in (2, 3, 4, 5):
                n = 11 + len(elem) + d
                if len(b"-%d" % n) == d:
                    break
            back = b"a:5:{a:0:{}" + elem + (b'C:1:"X":-%d:{}' % n) + b"}"
        t0 = time.time()
        for text in (v, many, back):
            self.assertIsInstance(rewrite(text, compile_pairs([("/old", "/new")])), bytes)
        self.assertLess(time.time() - t0, 0.3)

    def test_custom_format_is_left_alone(self):
        text = b'C:3:"Foo":9:{/srv/shop}'
        self.assertEqual(rewrite(text, swap), text)
