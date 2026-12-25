"""python -m tests.mutants [WORD ...]     Takes each protection out, one at a time, and expects the named test to fail.

First the unchanged code runs through the same path: every named test has to pass there.
"""
import collections, os, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
F, G, D, M = "tests.test_files.", "tests.test_gate.GateOverHttp.", "tests.test_world_db.Db.", "tests.test_world_mail.Mail."
W, S, N = "tests.test_world_move.WholeMove.", "tests.test_serialized.Serialized.", "tests.test_dns.Records."
T = "tests.test_tls.Certificate.test_a_mail_server_with_a_wrong_certificate_gets_no_password"
HELP, GATE = "livemove/remote/helper.php", "livemove/remote/gate.php"
LIST = [   # what is taken out, file, text, replacement, the test that has to notice
    ("commit without looking at the lease", HELP, "|| !lease_ok(state(), $in['id'])) return ['ok' => false, 'why' => 'the pause ran", ") return ['ok' => false, 'why' => 'the pause ran", F + "Gate.test_commit_only_while_the_pause_lasts"),
    ("pause without waiting for pages", HELP, "if (!exclusive((float)$in['drain']))", "if (false)", F + "Gate.test_pause_waits_for_running_pages"),
    ("pages hold no lock", GATE, "$GLOBALS['__livemove_lock'] = $lock;", "flock($lock, LOCK_UN);", G + "test_pause_waits_for_a_page_that_is_still_busy"),
    ("state changes without taking turns", HELP, "    $turn = turn();\n    $was = state();", "    $was = state(); usleep(50000); $turn = turn();", F + "Gate.test_two_processes_one_pause"),
    ("anyone may reopen", HELP, "$s['mode'] === 'paused' && $s['id'] === $in['id']) put", "$s['mode'] === 'paused') put", F + "Gate.test_commit_only_while_the_pause_lasts"),
    ("several operators", HELP, "$who !== '' && $who !== $in['id']", "false", W + "test_second_operator"),
    ("a pause that never ends", GATE, "if ($s['mode'] === 'paused' && microtime(true) >= $s['until']) $s['mode'] = 'open';", "", G + "test_pause_holds_requests_and_opens_by_itself"),
    ("no hop header check", GATE, "if (isset($_SERVER['HTTP_X_LIVEMOVE_HOP']))", "if (false)", G + "test_no_endless_loop"),
    ("broken state counts as open", GATE, "return ['mode' => 'broken'];", "return ['mode' => 'open'];", G + "test_broken_state_lets_nobody_write"),
    ("a cut upload is passed on", GATE, "$refuse(413, 'The upload did not arrive complete.');", "$body[$name] = '';", G + "test_too_large_is_refused_not_cut"),
    ("an emptied form is passed on", GATE, "if (!$_POST && !$_FILES && $limit > 0 && $length > $limit)", "if (false)", G + "test_too_large_is_refused_not_cut"),
    ("paths tidied up on the way", GATE, "        CURLOPT_PATH_AS_IS => true,\n", "", G + "test_forward_keeps_the_request"),
    ("rehearsal without a key", GATE, "if ($with_key && ($s['mode'] === 'standby'", "if (($s['mode'] === 'standby'", G + "test_rehearsal_needs_the_key"),
    ("cron runs on both hosts", "livemove/remote/cronrun.php", "if (!$open()) exit(0);\n", "", G + "test_cron_runs_only_where_the_site_is_open"),
    ("unreadable files skipped in silence", HELP, "if (file_exists($full)) $unreadable[]", "if (false) $unreadable[]", F + "Files.test_unreadable_is_an_error_not_a_silent_gap"),
    ("unreadable folders skipped in silence", HELP, "if (is_dir($full)) $unreadable[]", "if (false) $unreadable[]", F + "Files.test_unreadable_is_an_error_not_a_silent_gap"),
    ("delete through links and ..", HELP, "if ($parent !== $root && !str_starts_with($parent, \"$root/\")) throw", "if (false) throw", F + "Files.test_remove_stays_inside"),
    ("links go on naming the old host's folder", "livemove/files.py", "        if links:\n", "        if False:\n", F + "Files.test_a_link_with_the_full_path_of_the_site"),
    ("a link to the old folder counts as equal", HELP, "base64_encode(own_folder(readlink($full), $root))", "base64_encode(readlink($full))", F + "Files.test_a_link_with_the_full_path_of_the_site"),
    ("compare without content", HELP, "try { $h = hash_file('sha256', $full); }", "try { $h = (string)filesize($full); }", F + "Files.test_same_size_and_time_but_other_content"),
    ("delete what the tool did not copy", "livemove/files.py", "if p not in a and p in ours)", "if p not in a)", F + "Files.test_files_of_the_new_host_are_never_deleted"),
    ("serialized length not updated", "livemove/serialized.py", "return b's:%d:\"%s\";' % (len(s), s), end + 1", "return b[i:i + 2] + _until(b, i + 2, b':')[0] + b':\"' + s + b'\";', end + 1", S + "test_php_reads_every_rewritten_value"),
    ("no boundary after a path", "livemove/serialized.py", 'rb")(?![A-Za-z0-9_-]|\\.[A-Za-z0-9])"', 'rb")"', S + "test_boundaries"),
    ("tables not compared after copying", "livemove/database.py", "if now.get(t) == before[t] and (copied", "if False and (copied", D + "test_a_row_that_does_not_arrive_is_noticed"),
    ("the new side not looked at", "livemove/database.py", "if known.get(t) != (key(before[t]), key(there.get(t)))]", "if known.get(t, ('',))[0] != key(before[t])]", D + "test_test_orders_on_the_new_host_are_gone"),
    ("no lock for imports", "livemove/database.py", "DO GET_LOCK('livemove-", "DO CONCAT(2, 'livemove-", D + "test_an_import_of_a_killed_run_is_waited_for"),
    ("dates change when a path is rewritten", "livemove/database.py", 'for c, _, extra, _ in cols[t] if "on update" in extra)', 'for c, _, extra, _ in [])', D + "test_odd_tables_there_and_back"),
    ("source not checked again in the pause", "livemove/steps.py", 'if database.Database(src).fingerprints() != got["source"]:', "if False:", W + "test_a_writer_that_ignores_the_gate_stops_the_move"),
    ("files not checked again in the pause", "livemove/steps.py", "            if missing:\n", "            if False:\n", W + "test_a_writer_that_ignores_the_gate_stops_the_move"),
    ("run goes on during a rollback", "livemove/steps.py", 'if self.j.get("done:back-start"):\n            raise MoveError("a rollback', 'if False:\n            raise MoveError("a rollback', W + "test_run_refuses_during_a_rollback"),
    ("folder numbers not checked", "livemove/mail.py", "if was.get(folder, validity) != validity:", "if False:", M + "test_folder_made_again_has_new_numbers"),
    ("mass delete goes through", "livemove/files.py", " and not allow:\n", " and False:\n", M + "test_an_emptied_mailbox_stops_the_pass"),
    ("files: mass delete goes through", "livemove/files.py", "    too_many(len(gone)", "    0 and too_many(len(gone)", F + "Files.test_odd_names_links_and_rights"),
    ("tables: mass delete goes through", "livemove/database.py", "    too_many(len(dropped)", "    0 and too_many(len(dropped)", D + "test_tables_that_are_gone"),
    ("a path too long for its column is cut", "livemove/database.py", "sql_mode='STRICT_ALL_TABLES'", "sql_mode=''", D + "test_a_path_that_no_longer_fits_is_an_error"),
    ("half of the rewritten rows stay", "livemove/database.py", "START TRANSACTION;", "", D + "test_a_path_that_no_longer_fits_is_an_error"),
    ("rewriting reads the table once per row", "livemove/database.py", "cols, keys = db.columns(), _keys(db)", "cols, keys = db.columns(), {}", D + "test_many_rows_with_the_old_path"),
    ("sequences and history not looked at", "livemove/database.py", "    if odd:\n", "    if False:\n", "tests.test_world_db.DbFromMaria.test_sequences_and_history_are_found"),
    ("any mail certificate is good", "livemove/mail.py", 'ssl_context=ssl.create_default_context(cafile=conf.get("ca_file"))', "ssl_context=ssl._create_unverified_context()", T),
    ("the new host waits for word from the tool", GATE, "if ($s['mode'] === 'standby' && isset($s['proof'])", "if (false && isset($s['proof'])", G + "test_the_tool_dies_right_after_the_commit"),
    ("any proof opens the new host", GATE, "hash_equals($s['proof'], hash('sha256', $_SERVER['HTTP_X_LIVEMOVE_PROOF'] ?? ''))", "isset($_SERVER['HTTP_X_LIVEMOVE_PROOF'])", G + "test_the_tool_dies_right_after_the_commit"),
    ("visitors' own livemove headers go through", GATE, " && !preg_match('~^x[-_]livemove[-_]~i', $k)", "", G + "test_the_tool_dies_right_after_the_commit"),
    ("non-multipart body fills disk", GATE, "            if ($limit > 0 && ($length > $limit || ftell($body) > $limit)) $refuse(413, 'The upload is too large.');\n", "", G + "test_too_large_is_refused_not_cut"),
    ("a request between two switches is lost", GATE, "if ($loop && microtime(true) < $give_up)", "if (false)", G + "test_waiting_requests_come_back_in_a_rollback"),
    ("the second header of a name replaces the first", GATE, "!isset($seen[$name]), $code", "true, $code", G + "test_answers_arrive_as_they_were_sent"),
    ("packed answers are packed again", GATE, "while (ob_get_level() > 0 && @ob_end_clean());", "", "tests.test_gate.GateOnAStrictHost.test_answers_arrive_as_they_were_sent"),
    ("no length on a download", GATE, "['transfer-encoding', 'connection',", "['transfer-encoding', 'content-length', 'connection',", G + "test_a_download_that_breaks_off_does_not_look_complete"),
    ("a forbidden PHP function stops the page", GATE, "if (function_exists('set_time_limit')) ", "", "tests.test_gate.GateOnAStrictHost.test_forward_keeps_the_request"),
    ("visitors wait for a lock without end", GATE, "LOCK_SH | LOCK_NB", "LOCK_SH", G + "test_a_held_lock_does_not_hold_visitors_for_ever"),
    ("a lost answer undoes the switch", "livemove/steps.py", 'if state["mode"] == "forward" and state["id"] == run:', "if False:", W + "test_the_answer_to_the_commit_is_lost"),
    ("a character set in other words stops the move", "livemove/database.py", 'text = re.sub(r" CHARACTER SET \\w+| COLLATE \\w+", "", text) + " " + sorts[t]', "pass", D + "test_character_sets_written_in_other_words"),
    ("another collation goes unseen", "livemove/database.py", '"", text) + " " + sorts[t]', '"", text)', D + "test_character_sets_written_in_other_words"),
    ("the redirect names the port of the plan", "livemove/steps.py", '{self.new_domain}"}}', '{self.new_domain}:8443"}}', W + "test_there_and_back_and_there_and_finished"),
    ("the visitor's own port is forgotten", GATE, "$s['moved']['to'] . $port . $uri", "$s['moved']['to'] . $uri", G + "test_old_name_leads_to_the_new_one"),
    ("unknown cron jobs are passed over", "livemove/steps.py", "        if others:\n", "        if False:\n", W + "test_check_stops"),
    ("a crontab cut short counts as the owner's", "livemove/steps.py", "        if was and have != was", "        if False and have != was", W + "test_a_crontab_that_was_being_written_when_the_tool_died"),
    ("the crontab comes over the connection", "livemove/steps.py", """host.run(["sh", "-c", 'exec "$@" < "$0"', f"{host.control}/crontab", *host.conf["crontab"]["write"]])""", """host.run(host.conf["crontab"]["write"], text.encode())""", W + "test_a_crontab_that_was_being_written_when_the_tool_died"),
    ("a second .user.ini is passed over", "livemove/steps.py", "        if inis:\n", "        if False:\n", W + "test_check_stops"),
    ("check forgets the first DNS records", "livemove/steps.py", "            if keep:  ", "            if True:  ", W + "test_check_stops"),
    ("finish before the end", "livemove/steps.py", 'if self.j.get("finish_ttl") is None:\n            if', 'if self.j.get("finish_ttl") is None:\n            if False and', W + "test_finish_after_a_rollback"),
    ("mail already there is added again", "livemove/mail.py", "        if strangers.get(dig):", "        if False:", M + "test_mail_that_is_already_there"),
    ("moved mail copied a second time", "livemove/mail.py", "        if vanished.get(dig):\n", "        if False:\n", M + "test_what_the_owner_does_on_either_side"),
    ("DNSSEC not looked at", "livemove/steps.py", 'if d.get("registrar") and dns.ask', "if False and dns.ask", W + "test_dns_that_would_break"),
    ("IPv6 left behind", "livemove/steps.py", 'if t == "AAAA" and after', "if False and after", W + "test_dns_that_would_break"),
    ("SPF address as a prefix", "livemove/dns.py", r"({kind}:{re.escape(old)})(?![\d.:a-fA-F/])", r"({kind}:{re.escape(old)})", N + "test_moved"),
    ("the owner's star on the new server is lost", "livemove/mail.py", "plus, minus = cur - was, was - cur", "plus, minus = cur, dst.flags().get(duid, frozenset()) - cur", M + "test_what_the_owner_does_on_either_side"),
    ("no look for stored messages after a kill", "livemove/mail.py", "    for (dfold, uidnext), rows in by_folder.items():\n", "    for (dfold, uidnext), rows in []:\n", M + "test_killed_between_storing_and_writing_down"),
    ("negative length in custom serialized object", "livemove/serialized.py", "if n < 0 or b[end:end + 1]", "if b[end:end + 1]", S + "test_nested_without_end"),
    ("overwrite through a symlink", "livemove/hosts.py", 'if self.is_link(path):\n            raise MoveError(f"{self.name}: refuses to overwrite', 'if False:\n            raise MoveError(f"{self.name}: refuses to overwrite', F + "Files.test_symlinks_and_uploaded_inis_cannot_escape_or_bypass"),
    ("read through a symlink", "livemove/hosts.py", 'if self.is_link(path):\n            raise MoveError(f"{self.name}: refuses to read', 'if False:\n            raise MoveError(f"{self.name}: refuses to read', F + "Files.test_symlinks_and_uploaded_inis_cannot_escape_or_bypass"),
    ("uploaded .user.ini bypasses the gate", "livemove/files.py", 'if p.rsplit(b"/", 1)[-1] in (b".user.ini", b".htaccess"):', "if False:", F + "Files.test_symlinks_and_uploaded_inis_cannot_escape_or_bypass"),
    ("bare LF changes mail digest", "livemove/mail.py", 're.sub(rb"\\r\\n|\\r|\\n", b"\\r\\n", raw)', "raw", M + "test_bare_lf_and_hostile_imap_responses"),
    ("newline in INTERNALDATE", "livemove/mail.py", 'rb\'INTERNALDATE ("[^"\\r\\n\\0]+")\'', 'rb\'INTERNALDATE ("[^"]+")\'', M + "test_bare_lf_and_hostile_imap_responses"),
    ("unsafe IMAP flag", "livemove/mail.py", "if not FLAG.match(f):", "if False:", M + "test_bare_lf_and_hostile_imap_responses"),
    ("redirect target not starting with slash", GATE, "if ($uri === '' || $uri[0] !== '/' || preg_match('~[\\r\\n\\0]~', $uri)) $refuse(400, 'Bad request target.');", "", G + "test_old_name_leads_to_the_new_one"),
]


def try_one(change, tests):
    with tempfile.TemporaryDirectory(prefix="lsm-mutant-") as tmp:
        for d in ("livemove", "tests", "world"):
            shutil.copytree(ROOT / d, Path(tmp) / d, ignore=shutil.ignore_patterns("__pycache__"))
        if change:
            f, old, new = change
            text = (Path(tmp) / f).read_text()
            if text.count(old) != 1:
                return f"the text is there {text.count(old)} times"
            (Path(tmp) / f).write_text(text.replace(old, new))
        e = dict(os.environ, LSM_TOOLS=os.environ.get("LSM_TOOLS", str(ROOT / ".tools")))
        try:
            r = subprocess.run([sys.executable, "-W", "ignore", "-m", "unittest", *tests], cwd=tmp, env=e, capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            return "FAILED (timeout)"
        return "" if r.returncode == 0 else r.stderr.strip().splitlines()[-1] if "Ran " in r.stderr else r.stderr[-300:]


def main():
    t0 = time.time()
    LIST[:] = [m for m in LIST if not sys.argv[1:] or any(w in m[0] for w in sys.argv[1:])]
    lanes = collections.defaultdict(list)                    # the same test never runs twice at once: it uses the same test site
    for m in LIST:
        lanes["mail" if "world_mail" in m[4] else "db" if "world_db" in m[4] else m[4]].append(m)
    with ThreadPoolExecutor(6) as pool:
        control = dict(zip(lanes, pool.map(lambda ms: try_one(None, sorted({m[4] for m in ms})), lanes.values())))
        if any(control.values()):
            print("the unchanged code fails:", {k: v for k, v in control.items() if v})
            return 1
        print(f"control: the unchanged code passes, {time.time() - t0:.0f} s", flush=True)
        got = [x for r in pool.map(lambda ms: [(m[0], try_one(m[1:4], [m[4]])) for m in ms], lanes.values()) for x in r]
    for name, r in sorted(got, key=lambda x: "FAILED" in x[1]):
        print(f"  {'noticed' if 'FAILED' in r else 'MISSED ' + r:<10} {name}")
    missed = [n for n, r in got if "FAILED" not in r]
    print(f"{len(got) - len(missed)} of {len(got)} noticed, {time.time() - t0:.0f} s")
    return bool(missed)


if __name__ == "__main__":
    sys.exit(main())
