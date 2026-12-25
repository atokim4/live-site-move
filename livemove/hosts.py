"""Run commands on the two hosts. A command is always a list of arguments, never a shell string."""
import json, re, secrets, shlex, subprocess, threading
from . import MoveError
from pathlib import Path

REMOTE = Path(__file__).with_name("remote")


class Host:
    def __init__(self, name, conf):
        self.name, self.conf = name, conf
        self.root = conf["site_root"].rstrip("/")          # the folder that is moved
        self.docroot = f"{self.root}/{conf.get('docroot', 'public')}".rstrip("/")
        self.control = conf["control_dir"].rstrip("/")     # outside the web folder
        self.php = conf.get("php", ["php"])
        self.ssh = conf.get("ssh")                         # e.g. ["ssh", "-o", "BatchMode=yes", "user@host"]
        self.proc = None
        if self.control.startswith(self.docroot + "/") or self.control == self.docroot:
            raise MoveError(f"{name}: control_dir must be outside the web folder")

    def argv(self, args):
        args = [str(a) for a in args]
        return [*self.ssh, "--", shlex.join(args)] if self.ssh else args

    def run(self, args, data=None, ok=(0,)):
        r = subprocess.run(self.argv(args), input=data, capture_output=True)
        if r.returncode not in ok:
            raise MoveError(f"{self.name}: {args[0]} failed ({r.returncode}): {r.stderr.decode('utf8', 'replace')[-600:]}")
        return r.stdout

    def helper(self, command, **data):
        """One command for helper.php. The process stays open, so the write pause has no start-up or SSH log-in in it."""
        if self.proc is None:
            self.proc = subprocess.Popen(self.argv([*self.php, f"{self.control}/helper.php"]), stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            self.proc.stdin.write(json.dumps({"command": command, "data": data or {}}).encode() + b"\n")
            self.proc.stdin.flush()
            while (line := self.proc.stdout.readline()) and not line.startswith(b"{"):
                pass                                           # a warning PHP prints when it starts
        except BrokenPipeError:
            line = b""
        if not line:
            err = self.proc.stderr.read().decode("utf8", "replace")[-600:]
            self.close()
            raise MoveError(f"{self.name}: the helper stopped during {command!r}: {err}")
        out = json.loads(line)
        if "error" in out:
            raise MoveError(f"{self.name}: {command}: {out['error']}")
        return out

    def close(self):
        if self.proc:
            self.proc.stdin.close()
            self.proc.wait()
            self.proc.stdout.close(), self.proc.stderr.close()
            self.proc = None

    def write(self, path, data, mode="644"):
        """Write next to the target and rename, so nobody ever reads half a file."""
        if self.is_link(path):
            raise MoveError(f"{self.name}: refuses to overwrite symlink {path}")
        tmp = f"{path}.livemove-{secrets.token_hex(8)}"
        self.run(["dd", "status=none", "conv=excl", f"of={tmp}"], data)
        self.run(["chmod", mode, "--", tmp])
        self.run(["mv", "-fT", "--", tmp, path])

    def read(self, path):
        """The file's bytes, or None when it is not there."""
        if self.is_link(path):
            raise MoveError(f"{self.name}: refuses to read symlink {path}")
        if not self.exists(path):
            return None
        return self.run(["dd", "status=none", "iflag=nofollow", f"if={path}"])

    def is_link(self, path):
        r = subprocess.run(self.argv(["test", "-L", path]), capture_output=True)
        if r.returncode > 1:
            raise MoveError(f"{self.name}: can't look at {path}: {r.stderr.decode('utf8', 'replace')[-300:]}")
        return r.returncode == 0

    def exists(self, path):
        r = subprocess.run(self.argv(["test", "-e", path]), capture_output=True)
        if r.returncode > 1:
            raise MoveError(f"{self.name}: can't look at {path}: {r.stderr.decode('utf8', 'replace')[-300:]}")
        return r.returncode == 0

    def install(self):
        self.close()
        self.run(["mkdir", "-p", "--", self.control])
        self.run(["touch", "--", f"{self.control}/lock"])     # the web server may run as another user: it only reads this
        for f in ("helper.php", "gate.php", "cronrun.php"):
            self.write(f"{self.control}/{f}", (REMOTE / f).read_bytes())


def pipe(src, src_args, dst, dst_args, data=None, src_ok=(0,), skip_first=None):
    """src command | dst command, across hosts, without a temporary file. src_ok: exit codes of src that are fine.
    skip_first: leave the first line out when it matches."""
    a = subprocess.Popen(src.argv(src_args), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    b = subprocess.Popen(dst.argv(dst_args), stdin=subprocess.PIPE if skip_first else a.stdout,
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    errors = []
    reader = threading.Thread(target=lambda: errors.append(a.stderr.read()))
    reader.start()
    if skip_first:
        def feed():
            try:
                with b.stdin as to:
                    line = a.stdout.readline()
                    if not re.search(skip_first, line):
                        to.write(line)
                    while block := a.stdout.read(1 << 18):
                        to.write(block)
            except BrokenPipeError:
                pass
            a.stdout.close()
        threading.Thread(target=feed).start()
    else:
        a.stdout.close()
    try:
        a.stdin.write(data or b"")
        a.stdin.close()
    except BrokenPipeError:
        pass
    err_b = b.stderr.read()
    reader.join()
    if (a.wait() not in src_ok) | (b.wait() != 0):
        raise MoveError(f"copy {src.name} -> {dst.name} failed: {(errors[0] + err_b).decode('utf8', 'replace')[-600:]}")
