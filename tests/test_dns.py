import unittest
from livemove import dns

IPS = {"192.0.2.4": "198.51.100.7", "2001:db8::4": "2001:db8::7"}


class Records(unittest.TestCase):
    def test_moved(self):
        recs = {("@", "A"): (60, ["192.0.2.4"]), ("shop", "A"): (60, ["192.0.2.40"]), ("@", "AAAA"): (60, ["2001:db8::4"]),
                ("mail", "A"): (60, ["192.0.2.4"]), ("@", "MX"): (60, ["10 mail.x.test."]),
                ("@", "TXT"): (60, ['"v=spf1 ip4:192.0.2.40 ip4:192.0.2.4 ip6:2001:db8::4 -all"', '"site=192.0.2.4"'])}
        got = dns.moved(recs, IPS, keep=["mail"], change=[{"name": "@", "type": "MX", "values": ["5 in.else.test."]}])
        self.assertEqual(got[("@", "A")][1], ["198.51.100.7"])
        self.assertEqual(got[("shop", "A")][1], ["192.0.2.40"])
        self.assertEqual(got[("@", "AAAA")][1], ["2001:db8::7"])
        self.assertEqual(got[("mail", "A")][1], ["192.0.2.4"])
        self.assertEqual(got[("@", "MX")], (60, ["5 in.else.test."]))
        self.assertEqual(got[("@", "TXT")][1], ['"v=spf1 ip4:192.0.2.40 ip4:192.0.2.4 ip4:198.51.100.7 ip6:2001:db8::4 '
                                                'ip6:2001:db8::7 -all"', '"site=192.0.2.4"'])
        self.assertEqual(dns.moved(got, IPS)[("@", "TXT")], got[("@", "TXT")])        # a second time changes nothing

    def test_renamed(self):
        recs = {("@", "MX"): (60, ["10 mail.x.test."]), ("www", "CNAME"): (60, ["x.test."]), ("a", "CNAME"): (60, ["max.test."]),
                ("k._domainkey", "TXT"): (60, ['"p=1"']), ("_dmarc", "TXT"): (60, ['"v=DMARC1; rua=mailto:a@x.test"'])}
        self.assertEqual(dns.renamed(recs, "x.test", "y.test"), {
            ("@", "MX"): (60, ["10 mail.y.test."]), ("www", "CNAME"): (60, ["y.test."]), ("a", "CNAME"): (60, ["max.test."]),
            ("_dmarc", "TXT"): (60, ['"v=DMARC1; rua=mailto:a@y.test"'])})
