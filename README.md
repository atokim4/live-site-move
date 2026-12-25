# livemove

Moves a PHP/MySQL site to another host while people keep ordering, uploading and sending mail to it. It takes the files, the database, the
cron jobs, the DNS records and the mailboxes, and if you want also changes the domain name. If the new host turns out bad, it goes back and brings the new orders along.

The usual way is to copy everything once and then change the name servers. DNS answers are cached, so for hours some visitors land on the old host
and some on the new one. Orders end up in two databases, and mail in two mailboxes.

livemove puts a small PHP file, the gate, in front of the site on both hosts. At any moment only one host takes writes, and the gate on the
old host decides which. During the switch, requests wait. After it, the old host passes every request on, so it no longer matters which DNS answer a visitor has.

In 300 simulated moves with orders, uploads and mail coming in all the time, nothing was lost or doubled. The copy-once way lost orders in all 25 simulated moves.
I built this as a personal project with made-up data. It has not moved a client's site yet.

## What a move looks like

| Step | What happens | Visitors |
|---|---|---|
| check | Reads the site, the database, DNS and both mail logins. Stops on things that would break | notice nothing |
| install | Gate on both hosts, cron jobs behind it | notice nothing |
| ttl | DNS answers get a short life; the new name server gets the whole zone | notice nothing |
| copy, rehearse | Copies everything, opens your pages on the new host and compares | notice nothing |
| switch | Writes wait, the last changes are copied, every table and file is compared, the old host starts passing requests on | wait some seconds |
| dns, mail | Records change. Mail that still arrives at the old server is fetched for `drain` seconds | notice nothing |
| nameservers | Long DNS answers again, name servers at the registrar | notice nothing |

Every step can be killed and run again. If the tool dies during the switch, the old site opens again by itself after `pause_max` seconds. If it dies in the
moment right after, the first request the old host passes on opens the new one. A request waits up to 25 seconds; after that the visitor gets a 503 page that asks to try again.

## Use it

It runs on your own computer: Python 3.11+, `pip install --require-hashes -r requirements.txt`. The hosts need PHP 8.1+ with curl
running as FPM or CGI (it must read `.user.ini`), `tar`, `mysqldump` and `mysql`. Mail goes over IMAP and needs UIDPLUS on both servers.

```
python -m livemove plan.json check       # reads only
python -m livemove plan.json run         # the whole move; again after a stop
python -m livemove plan.json run --until rehearse
python -m livemove plan.json status
python -m livemove plan.json mail        # one more mail pass
python -m livemove plan.json rollback    # back to the old host with everything new
python -m livemove plan.json finish      # days later: take the gate off the host the site is on now
```

`run` stops when a lot is suddenly gone from the old side: a disk that is not mounted looks just like an owner who deleted everything. If it was the owner, add `--allow-deletes`.

What it knows is in `plan.state/` next to the plan. Keep that folder. To go on from another computer, copy it over.

### The plan

```json
{
  "domain": "shop.example",
  "old": {
    "ssh": ["ssh", "-o", "BatchMode=yes", "me@old.example"],
    "site_root": "/home/me/shop", "docroot": "public", "control_dir": "/home/me/livemove",
    "php": ["php"],
    "mysql": {"defaults_file": "/home/me/.my.cnf", "database": "shop"},
    "crontab": {"read": ["crontab", "-l"], "write": ["crontab", "-"]},
    "web": {"ip": "192.0.2.4", "port": 443, "scheme": "https"},
    "imap": {"host": "mail.old.example", "port": 993}
  },
  "new": { "the same keys": "for the new host" },
  "exclude": ["public/config.php"],
  "pages": ["/", "/shop"], "must_contain": {"/": ["Add to cart"]},
  "mailboxes": [{"user": "info@shop.example", "old_password_file": "old.pw", "new_password_file": "new.pw"}],
  "dns": {"old": {"server": "192.0.2.53"}, "new": {"server": "198.51.100.53"}, "names": ["track", "crm"]},
  "timing": {"low_ttl": 60, "pause_max": 120, "drain": 259200}
}
```

- **site_root** is the folder that moves, **docroot** the web folder in it (`"."` when they are the same). **control_dir** must be outside the web
  folder; the web server's user has to be able to read it.
- **exclude**: files each host has its own version of, usually the one with the database password. Put that file on the new host first.
- Paths and domain names inside the database are rewritten, also in PHP-serialized values and JSON. **Files are not.** `check` lists files that hold the old path.
- **replace**: more pairs to rewrite in the database, `[["old text", "new text"]]`.
- **cron_ours**, **cron_others**: a job that names the site's folder is found by itself. For any other job `check` asks whether it belongs to the site; put a part of its line in one of these lists.
- **web**: optional `ip6`. With `https` the new host needs a valid certificate before the move. `ca_file`, here and under `imap`, is for a private certificate authority. Mail
  servers without TLS need `"tls": false`.
- **dns**: without `apply` it prints the records to change and waits until the name server shows them. `apply` is a command that gets them as JSON
  on its input. `names` are extra subdomains (a zone can't be listed from outside, so take them from the DNS panel). `keep` are names that stay on their old address. `change`
  sets records in full, for example `[{"name": "@", "type": "MX", "values": ["10 mx.newmail.example."]}]`. `registrar` takes `apply` and `servers`; leave it out to change the name servers by hand.
- **new_domain**: the site gets this name. The new host must answer to both names, and its mail server must take mail for both. Old links lead to
  the new name. Mailboxes with another login there get `new_user`.
- **timing** (seconds): `finish_requests` 20 is how long the pause waits for pages that are still running, `mail_every` 300, `dns_wait` 3600.

## What it can't do

- PHP that ignores `.user.ini` (Apache's own mod_php). `run` finds out before it changes anything that visitors see.
- Writes that don't go through PHP or cron on the old host, such as another program connected to the database. The move notices and stops, and the old site stays open.
- Files that your web server hands out without PHP come from whichever host the visitor reached. A visitor with an old DNS answer can get an old image until that answer runs out.
- Big databases: every table is read in full during the switch. Measure it with a trial copy before you promise a pause length.
- MariaDB to MySQL with generated columns, MariaDB sequences, tables with system versioning, MySQL events that are still on. `check` stops there.
- A folder with its own `auto_prepend_file` (some security plugins do that): the gate would not stand in front of it. `check` stops there too.
- FLOAT columns arrive with the six digits MySQL shows for them. `check` names them.
- After the switch a late visitor's request comes from the old host's address. The real one is in `X-Forwarded-For`; a site that stores or blocks addresses sees the old host's.
- Upload limits: after the switch a late visitor's upload passes through both hosts, so the smaller limit counts. `run` prints both.
- DKIM keys for a changed domain name: the new mail server makes them, you add the record.
- If the owner changes the same message on both mail servers within the seconds between two passes, one of the two changes can win or the message can come back. No message is lost.
- After a rollback, text in the database that named the new domain before the move names the old one.

## The test

Nothing here touches a real domain. `world/` starts two hosts on `127.0.0.2` and `127.0.0.3`, each with real servers: Caddy, PHP-FPM, MySQL 8.4,
CoreDNS, Stalwart mail and sshd, plus MariaDB 10.11 in another time zone on the old one. A made-up shop takes orders with photos. Its settings are serialized PHP with
absolute paths in them, one table is latin1, and one has no key.

During the move three visitors, two mail senders, the owner of a mailbox and two cron daemons go on working. Each has its own DNS cache. Some keep an answer 2.4 times longer than
allowed, and in about half of the moves one visitor never asks DNS again. Half of the moves change the domain name, half go from MariaDB to MySQL, a third run over SSH and a third over HTTPS.
Afterwards a checker that shares no code with the tool compares the database, files and mailboxes with what every client was promised.

| What ran | Moves | Orders, photos, emails | Lost, doubled or changed | Writes waited, median / longest |
|---|---|---|---|---|
| livemove | 300 | 43,766 / 18,943 / 77,209 | 0 | 3.13 s / 12.52 s |
| livemove, then back to the old host | 30 | 6,636 / 2,860 / 10,862 | 0 | 2.95 s / 10.20 s |
| livemove, killed 300 times and started again | 60 | 11,164 / 4,782 / 19,859 | 0 | |
| copy once, then change the name servers | 25 | 2,447 / 1,100 / 4,740 | in every move | |
| both ways with nobody on the site | 12 each | 413 / 206 / 1,496 each | 0 | |

The copy-once row is a shortcut people take, not the advice of any host. Across the 25 moves it lost 1,308 orders, 217 order notes, 26 uploaded photos and 913 emails, sent 239 cron text messages twice, and brought back 28 deleted photos and 53 deleted emails.
The waiting times are for a tiny shop on one computer. They say nothing about yours.

**Two sites it had not seen.** A separate AI agent built a WooCommerce shop and a print shop's customer portal, each with its own checker. Each was moved once and scored:

- WooCommerce, MariaDB to MySQL, new domain name: every order, upload and email arrived. But visitors on the old name were sent to the new one with a wrong port and could not go on shopping.
- Portal: the move stopped while copying. The tool took two spellings of the same column definition for a difference. The old site stayed open and nothing was lost.

Both causes are fixed. On the next try the portal went through, except for one link that still named the old host's folder; that is fixed too. After that both sites moved with nothing wrong, but by then
they were no longer unseen. The kill test found one more on the way: a tool that dies while it writes a crontab could leave it empty, and the next start took that for a site without jobs. All numbers above are from the code after these fixes.

89 automated tests. To see that they mean something, `tests.mutants` takes out 75 protections one by one, and each time a test fails.

```
python3 -m venv .venv && .venv/bin/pip install --require-hashes -r requirements-dev.txt
.venv/bin/python -m world.fetch                          # about 190 MB, checksums verified, no root, no Docker
.venv/bin/python -m world.servers up tool:1-25 test:1-99
.venv/bin/python -m world.run tool 1 25                  # about a minute and a half on 4 cores
.venv/bin/python -m tests
.venv/bin/python -m tests.mutants                        # takes out each protection, a test must fail
.venv/bin/python -m world.servers down
```

`world.run` also knows `kill`, `rollback`, `shortcut`, `control-tool` and `control-shortcut`; start the servers with the same words.
Not covered: real hosting panels, a real registrar, power cuts (the test servers skip disk flushes), sites with gigabytes of data.
