"""Read DNS straight from the name servers. Changes are made by a hook command or by hand, then checked here."""
import json, re, subprocess, time
import dns.exception, dns.flags, dns.message, dns.query, dns.rcode, dns.rdatatype
from . import MoveError

NAMES = ["@", "*", "www", "mail", "smtp", "imap", "pop", "webmail", "ftp", "shop", "blog", "autodiscover", "autoconfig", "_dmarc",
         "default._domainkey", "google._domainkey", "selector1._domainkey", "selector2._domainkey", "mail._domainkey",
         "k1._domainkey", "s1._domainkey", "s2._domainkey", "dkim._domainkey", "_autodiscover._tcp", "_imaps._tcp",
         "_submission._tcp", "_mta-sts", "_smtp._tls"]
TYPES = ["A", "AAAA", "CNAME", "MX", "TXT", "SRV", "CAA"]


def fqdn(name, zone):
    return zone + "." if name == "@" else f"{name}.{zone}."


def ask(server, name, rtype):
    """(ttl, sorted values) or None. server: "ip" or "ip:port"."""
    ip, _, port = server.partition(":")
    q = dns.message.make_query(name, rtype, flags=0)
    for left in (2, 1, 0):
        try:
            r, _ = dns.query.udp_with_fallback(q, ip, timeout=3, port=int(port or 53))
            break
        except (OSError, dns.exception.DNSException) as e:
            if not left:
                raise MoveError(f"name server {server}: {e or type(e).__name__}") from e
    if r.rcode() not in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN):
        raise MoveError(f"name server {server} answered {dns.rcode.to_text(r.rcode())} for {name}")
    for rr in r.answer:
        if rr.rdtype == dns.rdatatype.from_text(rtype) and rr.name.to_text().lower() == name.lower():
            return rr.ttl, sorted(x.to_text() for x in rr)
    return None


def zone(server, domain, names):
    """{(name, type): (ttl, values)} for every name worth asking. A zone can't be listed from outside, so names the
    owner knows of (from the panel or a zone export) belong in the plan file."""
    out = {}
    for n in dict.fromkeys(NAMES + list(names)):
        for t in TYPES:
            r = ask(server, fqdn(n, domain), t)
            if r:
                out[(n, t)] = r
    return out


def moved(records, ips, keep=(), change=()):
    """The records as they should be after the move: addresses swapped ({old: new}), SPF allows both hosts for now.
    keep: names that stay as they are. change: records the plan gives in full, for example MX to another mail provider."""
    out = {}
    for (n, t), (ttl, values) in records.items():
        if n not in keep and t in ("A", "AAAA"):
            values = sorted({ips.get(v, v) for v in values})
        elif n not in keep and t == "TXT":
            values = [_spf(v, ips) if "v=spf1" in v else v for v in values]
        out[(n, t)] = (ttl, values)
    for c in change:
        k = (c["name"], c["type"])
        out[k] = (records[k][0] if k in records else c.get("ttl", 3600), sorted(c["values"]))
    return out


def _spf(text, ips):
    for old, new in ips.items():
        kind = "ip6" if ":" in old else "ip4"
        # The whole address only: 192.0.2.4 is not a part of 192.0.2.40.
        if not re.search(rf"{kind}:{re.escape(new)}(?![\d.:a-fA-F/])", text):
            text = re.sub(rf"({kind}:{re.escape(old)})(?![\d.:a-fA-F/])", rf"\1 {kind}:{new}", text)
    return text


def renamed(records, old, new):
    """The same zone for another domain name. DKIM keys are left out: the new mail server makes its own for a new domain."""
    out = {}
    for (n, t), (ttl, values) in records.items():
        if not n.endswith("._domainkey"):
            dot = "\\." if t != "TXT" else r"\b"
            out[(n, t)] = (ttl, sorted(re.sub(rf"(?<![\w-]){re.escape(old)}{dot}", new + ("." if t != "TXT" else ""), v)
                                       for v in values))
    return out


def differ(want, have):
    return {k: (want.get(k), have.get(k)) for k in want if have.get(k) != want[k]}


def apply(conf, domain, records, say):
    """records: {(name, type): (ttl, values)}. Uses the hook, or prints what to change in the provider's panel."""
    if not records:
        return
    rows = [{"name": n, "type": t, "ttl": ttl, "values": v} for (n, t), (ttl, v) in sorted(records.items())]
    if conf.get("apply"):
        r = subprocess.run(conf["apply"], input=json.dumps({"zone": domain, "set": rows}).encode(), capture_output=True)
        if r.returncode:
            raise MoveError(f"DNS hook failed: {r.stderr.decode('utf8', 'replace')[-400:]}")
    else:
        say("Change these records in the DNS panel, this run goes on when the name server shows them:")
        for x in rows:
            say(f"  {x['name']:<24} {x['type']:<6} TTL {x['ttl']:<6} {' | '.join(x['values'])}")


def wait_for(server, domain, records, seconds):
    """Until the name server itself gives these answers."""
    end = time.time() + seconds
    while True:
        bad = [k for k, (ttl, v) in records.items() if (ask(server, fqdn(k[0], domain), k[1]) or (0, None)) != (ttl, v)]
        if not bad:
            return
        if time.time() > end:
            raise MoveError(f"name server {server} still has the old answer for {bad[:5]}; run again when it is changed")
        time.sleep(0.1)
