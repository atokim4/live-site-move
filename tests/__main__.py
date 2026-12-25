"""python -m tests [WORD ...]     Every test, several at a time. With words: only tests whose name holds one of them.

The test servers must be up: python -m world.servers up test:1-99
"""
import subprocess, sys, time, unittest
from concurrent.futures import ThreadPoolExecutor


def names(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from names(t)
        else:
            yield t.id()


def groups():
    out = {}
    for n in names(unittest.defaultTestLoader.discover("tests", top_level_dir=".")):
        cls = n.rsplit(".", 1)[0]
        out.setdefault(n if "test_world_move" in n else cls, []).append(n)
    return list(out.values())


def run(tests):
    r = subprocess.run([sys.executable, "-W", "ignore", "-m", "unittest", *tests], capture_output=True, text=True)
    return r.returncode, len(tests), f"{tests} -> exit {r.returncode}\n{r.stdout}{r.stderr}"


def main():
    t0 = time.time()
    todo = [g for g in ([n for n in g if not sys.argv[1:] or any(w in n for w in sys.argv[1:])] for g in groups()) if g]
    todo.sort(key=lambda g: "world" not in g[0])
    with ThreadPoolExecutor(6) as pool:
        got = list(pool.map(run, todo))
    for code, _, text in got:
        if code:
            print(text)
    bad = sum(code != 0 for code, _, _ in got)
    print(f"{sum(n for _, n, _ in got)} tests in {time.time() - t0:.0f} s, {bad} groups failed" if bad else
          f"{sum(n for _, n, _ in got)} tests in {time.time() - t0:.0f} s, all passed")
    return bool(bad) or not got


if __name__ == "__main__":
    sys.exit(main())
