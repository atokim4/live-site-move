"""livemove PLAN.json COMMAND

  check      read only: what is there and what blocks a safe move
  run        do the whole move, or go on where the last run stopped (--until STEP to stop after a step)
  mail       one more mail pass from the old server to the new one
  rollback   go back to the old host and take new orders, files and mail along
  finish     some days later: take the gate off the host the site is on now. No way back after this
  status     which host is live and what is done
"""
import argparse, fcntl, json, sys
from pathlib import Path
from . import MoveError
from .journal import clean
from .steps import Move


def main():
    a = argparse.ArgumentParser(prog="livemove", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("plan")
    a.add_argument("command", choices=["check", "run", "mail", "rollback", "finish", "status"])
    a.add_argument("--until")
    a.add_argument("--allow-deletes", action="store_true", help="when it stopped because a lot is gone from one side")
    a = a.parse_args()
    state = Path(a.plan).resolve().with_suffix(".state")
    state.mkdir(mode=0o700, exist_ok=True)
    with open(state / "lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit("another livemove run is working on this plan")
        m = None
        try:
            m = Move(json.loads(Path(a.plan).read_text()), state)
            m.allow_deletes = a.allow_deletes
            if a.command in ("run", "mail", "rollback", "finish") and m.old.exists(f"{m.old.control}/helper.php"):
                m.claim()
            if a.command in ("run", "rollback", "finish") and m.j.get("done:finish"):
                sys.exit("this move is finished and the gate is gone")
            if a.command == "check":
                return 1 if m.inventory()["stop"] else 0
            if a.command == "run":
                m.run(a.until)
            elif a.command == "mail":
                m.say(str(m.mail_pass()))
            elif a.command == "rollback":
                m.rollback()
            elif a.command == "finish":
                m.finish()
            else:
                for h in (m.old, m.new):
                    there = h.exists(f"{h.control}/helper.php")
                    print(f"{h.name}: {h.helper('state')['mode'] if there else 'gate not installed'}")
                print("done:", ", ".join(k[5:] for (k,) in m.j.db.execute("SELECT k FROM kv WHERE k LIKE 'done:%' ORDER BY v")))
        except MoveError as e:
            sys.exit(clean(f"livemove: {e}"))
        finally:
            if m:
                m.close()


if __name__ == "__main__":
    sys.exit(main())
