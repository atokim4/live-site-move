"""python -m world.run MODE FIRST LAST [--workers N]     MODE: tool, shortcut, control-tool, control-shortcut

tool      the move with livemove, while visitors, senders, the mailbox owner and cron go on
shortcut  what is often done instead: copy everything once, then change the name servers. No host recommends it in this form.
control-  the same with nobody using the site during the move
rollback  the move, then back to the old host while new orders and mail keep coming
kill      the move, with the tool killed (SIGKILL) up to five times at random moments and started again
"""
import argparse, json, os, random, re, shutil, signal, sqlite3, subprocess, sys, threading, time, traceback
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path
from . import checker, dnsctl, site
from .servers import RUN, env
from .traffic import Log, World

ROOT = Path(__file__).resolve().parents[1]
MODES = [m for m in site.SHORT if m != "test"]


def livemove(plan, folder, command, on_dns=None, kill=None):
    """Runs the tool once. kill = (when, seconds): SIGKILL that long after so many lines of output, or after the old
    site's gate went into the write pause ("paused"). Returns its output, or None when it was killed."""
    p = subprocess.Popen([sys.executable, "-m", "livemove", str(plan), command], cwd=ROOT, env=env(), stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True, start_new_session=True)
    # The whole group: a lost connection takes the remote commands with it as well.
    timer = kill and threading.Timer(kill[1], lambda: p.poll() is None and os.killpg(p.pid, signal.SIGKILL))
    if kill and kill[0] == 0:
        timer.start()
    if kill and kill[0] == "paused":
        def watch():
            gate = RUN / "old/control" / plan.parent.name / "state.json"
            while p.poll() is None:
                if gate.exists() and json.loads(gate.read_text())["mode"] == "paused":
                    return timer.start()
                time.sleep(0.005)
        threading.Thread(target=watch, daemon=True).start()
    out = []
    for line in p.stdout:
        out.append(line)
        if kill and len(out) == kill[0]:
            timer.start()
        if on_dns and "DNS points to" in line:
            threading.Thread(target=on_dns).start()
    with open(folder / "livemove.log", "a") as f:
        f.write("".join(out))
    code = p.wait()
    if timer:
        timer.cancel()                                   # does nothing when it has fired or was never started
    if code == -signal.SIGKILL:
        with open(folder / "livemove.log", "a") as f:
            f.write("--- killed\n")
        return None
    if code:
        raise RuntimeError("livemove: " + "".join(out[-3:]))
    return "".join(out)


def with_tool(plan, folder, on_dns, command="run"):
    return float(re.search(r"writes waited ([\d.]+) s", livemove(plan, folder, command, on_dns)).group(1))


STEPS = ["inventory", "install", "ttl", "copy", "rehearse", "wait", "switch", "dns", "mail", "nameservers"]


def with_kills(plan, folder, seed, on_dns):
    """Returns the step each kill landed in."""
    rng, hit = random.Random(f"kill-{seed}"), []
    # Two at random moments, two inside the write pause, one shortly after a line of output (often after the switch).
    for when, longest in ((0, 3.5), (1, 3), ("paused", 1.2), ("paused", 1.8), (1, 2)):
        if livemove(plan, folder, "run", on_dns, (when, rng.uniform(0, longest))) is not None:
            return hit
        if not (plan.with_suffix(".state") / "journal.db").exists():
            hit.append("start")
            continue
        db = sqlite3.connect(plan.with_suffix(".state") / "journal.db")
        done = {k[5:] for (k,) in db.execute("SELECT k FROM kv WHERE k LIKE 'done:%'")}
        db.close()
        step = next((s for s in STEPS if s not in done), "end")
        gate = RUN / "old/control" / plan.parent.name / "state.json"
        mode = json.loads(gate.read_text())["mode"] if gate.exists() else ""
        hit.append(f"switch, gate {mode}" if step == "switch" else step)
        if seed % 3 == 0 and mode == "paused" and "then open again" not in hit:
            time.sleep(8.3)                              # nobody comes back in time: the shop opens and takes orders
            hit.append("then open again")
    livemove(plan, folder, "run", on_dns)
    return hit


def with_shortcut(plan, folder, name):
    """One copy of files, database, mail, cron and DNS records, then the name servers. Uses livemove's own copy code,
    so the difference is the order of work, not the quality of the copy."""
    sys.path.insert(0, str(ROOT))
    from livemove import database, dns, files
    from livemove.steps import Move
    state = folder / "shortcut.state"
    state.mkdir()
    m = Move(json.loads(plan.read_text()), state)
    m.j.quiet = True
    m.new.install(), m.old.install()
    ex = m.excludes()
    files.sync(m.j, m.old, m.new, ex)
    database.copy(m.j, m.old, m.new, m.pairs)
    m.mail_pass()
    cron = (RUN / "old/cron" / name).read_text().replace(m.old.root, m.new.root)
    (RUN / "new/cron" / name).write_text(cron)
    recs = dns.zone(m.plan["dns"]["old"]["server"], name, [])
    dns.apply(m.plan["dns"]["new"], name, m.records(recs), print)
    time.sleep(0.3)
    dnsctl.delegate(name, "new")


def one(mode, seed):
    s, t0 = site.setup(mode, seed), time.time()
    if "shortcut" in mode:                           # that way of moving has no answer for a new name: leave it out
        s = site.Setup(s.domain, maria=s.maria)
    name = s.domain
    folder = RUN / "seeds" / name
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    log = Log(folder / "promised.jsonl")
    res = {"seed": seed, "mode": mode, "mix": s.mix()}
    w = None
    try:
        site.build(s, seed, log)
        plan = site.plan(s, folder, drain=0.5 if mode.startswith("control") else 3.6)
        res["built"] = round(time.time() - t0, 1)
        if mode == "kill" and seed % 3 == 0:
            p = json.loads(plan.read_text())
            p["timing"]["pause_max"] = 8
            plan.write_text(json.dumps(p))
        w = World(s, seed, log)
        w.start()
        time.sleep(0.8)
        if mode.startswith("control"):
            w.finish()
            w.run_cron("old")                        # every order handled: the site is really idle
            if mode == "control-tool":
                res["pause"] = with_tool(plan, folder, lambda: None)
            else:
                with_shortcut(plan, folder, name)
        elif mode == "rollback":
            with_tool(plan, folder, None)
            time.sleep(0.5)
            res["pause"] = with_tool(plan, folder, lambda: (time.sleep(2.6), w.finish()), "rollback")
        elif mode == "kill":
            once = threading.Lock()                  # the DNS line can come up again after a kill; stop visitors once
            res["killed_in"] = with_kills(plan, folder, seed, lambda: once.acquire(False) and (time.sleep(2.6), w.finish()))
        elif mode == "tool":
            # Visitors go on for 2.6 s after the DNS change: longer than the slowest cache of 2.4 x 1 s.
            res["pause"] = with_tool(plan, folder, lambda: (time.sleep(2.6), w.finish()))
        else:
            with_shortcut(plan, folder, name)
            time.sleep(4)
            w.finish()
        w.finish()
        w.finish_cron()
        for side in ("old", "new"):
            w.run_cron(side)
        res["bad"], res["counts"] = checker.check(s, "old" if mode == "rollback" else "new", folder / "promised.jsonl")
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {e}"
        res["trace"] = traceback.format_exc()[-1500:]
    finally:
        if w:
            w.stop.set(), w.stop_cron.set()
    res["took"] = round(time.time() - t0, 1)
    print("x" if "error" in res else "!" if res["bad"] else ".", end="", file=sys.stderr, flush=True)
    return res


def group(args):
    mode, seeds, threads = args
    with ThreadPoolExecutor(threads) as pool:
        return list(pool.map(lambda s: one(mode, s), seeds))


def main():
    a = argparse.ArgumentParser()
    a.add_argument("mode", choices=MODES)
    a.add_argument("first", type=int)
    a.add_argument("last", type=int)
    a.add_argument("--workers", type=int, default=3)
    a.add_argument("--threads", type=int, default=3)
    a = a.parse_args()
    seeds, t0 = list(range(a.first, a.last + 1)), time.time()
    with ProcessPoolExecutor(a.workers) as pool:
        results = [r for g in pool.map(group, [(a.mode, seeds[i::a.workers], a.threads) for i in range(a.workers)]) for r in g]
    results.sort(key=lambda r: r["seed"])
    (RUN / f"result-{a.mode}-{a.first}-{a.last}.json").write_text(json.dumps(results, indent=1, ensure_ascii=False))
    total, sums = {}, {}
    for r in results:
        for k, v in r.get("bad", {}).items():
            total.setdefault(k, [0, 0])
            total[k][0] += len(v)
            total[k][1] += 1
        for k, v in r.get("counts", {}).items():
            sums[k] = max(sums.get(k, 0), v) if k == "longest_wait" else sums.get(k, 0) + v
    errors = [r for r in results if "error" in r]
    pauses = sorted(r["pause"] for r in results if "pause" in r)
    print(f"{a.mode}: {len(results)} moves in {time.time() - t0:.0f} s, {len(errors)} stopped with an error")
    print("  handled:", sums)
    print("  wrong:", {k: f"{n} in {m} moves" for k, (n, m) in sorted(total.items())} or "nothing")
    if pauses:
        print(f"  write pause: median {pauses[len(pauses) // 2]:.2f} s, longest {pauses[-1]:.2f} s")
    kills = Counter(k for r in results for k in r.get("killed_in", []))
    if kills:
        print(f"  {sum(n for k, n in kills.items() if not k.startswith('then'))} kills, by step:", dict(kills.most_common()))
    for r in errors[:4]:
        print("  error in seed", r["seed"], r["error"][:600])
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
