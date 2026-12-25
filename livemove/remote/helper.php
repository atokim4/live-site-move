<?php
// livemove helper. Runs on a host for as long as the tool works: one JSON command per line in, one JSON answer per line out.
declare(strict_types=1);
error_reporting(E_ALL);
ini_set('display_errors', 'stderr');
ini_set('memory_limit', '-1');                  // a list of some hundred thousand files
set_error_handler(static function (int $n, string $m, string $f, int $l): never { throw new ErrorException($m, 0, $n, $f, $l); });

/** The real place of a path in the site, or null when its folder is gone. Never outside the site, also not through a link. */
function inside(string $root, string $b): ?string {
    $root = realpath($root);
    $p = base64_decode($b, true);
    if ($p === false || $p === '' || $p[0] === '/' || in_array('..', explode('/', $p), true)) throw new RuntimeException('unsafe path');
    $cut = strrpos("/$p", '/');                  // not basename(): it depends on the locale and can eat non-Latin letters
    $parent = realpath($root . '/' . substr($p, 0, max(0, $cut - 1)));
    if ($parent === false) return null;
    if ($parent !== $root && !str_starts_with($parent, "$root/")) throw new RuntimeException('path leaves the site folder');
    return $parent . '/' . substr("/$p", $cut + 1);
}

/** A link target in the site's own folder reads the same on both hosts: a zero byte, which no target can hold, stands for the folder. */
function own_folder(string $target, string $root): string {
    foreach ([$root, (string)realpath($root)] as $r) {
        if ($r !== '' && ($target === $r || str_starts_with($target, "$r/"))) return "\0" . substr($target, strlen($r));
    }
    return $target;
}

function put(string $file, string $data): void {
    $tmp = $file . '.' . bin2hex(random_bytes(4));
    file_put_contents($tmp, $data);
    rename($tmp, $file);
}
function state(): array {
    $f = __DIR__ . '/state.json';
    return is_file($f) ? json_decode(file_get_contents($f), true, 64, JSON_THROW_ON_ERROR) : ['mode' => 'none'];
}
/** Waits until no page and no cron job of the site is running, at most $seconds. */
function exclusive(float $seconds): mixed {
    $lock = fopen(__DIR__ . '/lock', 'c');
    $end = microtime(true) + $seconds;
    while (!flock($lock, LOCK_EX | LOCK_NB)) {
        if (microtime(true) > $end) return null;
        usleep(3000);
    }
    return $lock;
}
/** Reading the state and writing the next one must be one step, also when two helpers do it at the same moment. */
function turn(): mixed {
    $f = fopen(__DIR__ . '/change', 'c');
    flock($f, LOCK_EX);
    return $f;
}
function lease_ok(array $s, string $id): bool {
    return $s['mode'] === 'paused' && $s['id'] === $id && microtime(true) < $s['until'];
}

function handle(string $command, array $in): array {
$dir = __DIR__;
switch ($command) {
case 'state':
    return state();

case 'set':        // {mode, ...}: used where no page can be writing (install, standby, open after commit)
    $turn = turn();
    put("$dir/state.json", json_encode($in));
    return ['ok' => true];

case 'claim':      // {id}: one move at a time, also when two people start it on two computers
    $f = fopen("$dir/operator", 'c+');
    flock($f, LOCK_EX);
    $who = trim((string)stream_get_contents($f));
    if ($who !== '' && $who !== $in['id']) return ['ok' => false];
    ftruncate($f, 0);
    rewind($f);
    fwrite($f, $in['id']);
    return ['ok' => true];

case 'pause':      // {id, seconds, drain}
    $turn = turn();
    $was = state();
    if (!in_array($was['mode'], ['open', 'paused'], true)) return ['ok' => false, 'why' => "gate is {$was['mode']}, not open"];
    if ($was['mode'] === 'paused' && microtime(true) < $was['until'] && $was['id'] !== $in['id']) {
        return ['ok' => false, 'why' => 'another run holds the pause'];
    }
    put("$dir/state.json", json_encode(['mode' => 'paused', 'id' => $in['id'], 'until' => microtime(true) + $in['seconds']]));
    flock($turn, LOCK_UN);                   // not held while waiting for the pages, that can take a while
    if (!exclusive((float)$in['drain'])) {
        flock($turn, LOCK_EX);
        if (lease_ok(state(), $in['id'])) put("$dir/state.json", json_encode(['mode' => 'open']));
        return ['ok' => false, 'why' => 'a page or cron job was still running after ' . $in['drain'] . ' s; the site is open again'];
    }
    return ['ok' => true];

case 'commit':     // {id, to}: the moment the move happens. Refused when the pause ran out, because orders may have come in.
    $lock = exclusive(5.0);
    $turn = turn();
    if (!$lock || !lease_ok(state(), $in['id'])) return ['ok' => false, 'why' => 'the pause ran out or was taken over'];
    put("$dir/state.json", json_encode(['mode' => 'forward', 'id' => $in['id'], 'to' => $in['to']]));
    return ['ok' => true];

case 'reopen':     // {id}
    $turn = turn();
    $s = state();
    if ($s['mode'] === 'paused' && $s['id'] === $in['id']) put("$dir/state.json", json_encode(['mode' => 'open']));
    return ['ok' => state()['mode'] === 'open'];

case 'manifest':   // {root, exclude: [relative paths]}
    $root = rtrim($in['root'], '/');
    $skip = array_flip($in['exclude']);
    $cacheFile = "$dir/hashes.json";
    $cache = is_file($cacheFile) ? json_decode((string)file_get_contents($cacheFile), true) ?: [] : [];
    $next = [];
    $list = [];
    $unreadable = [];
    $walk = static function (string $rel) use (&$walk, &$list, &$next, &$unreadable, $root, $skip, $cache): void {
        foreach (scandir($rel === '' ? $root : "$root/$rel") as $n) {
            if ($n === '.' || $n === '..') continue;
            $p = $rel === '' ? $n : "$rel/$n";
            if (isset($skip[$p])) continue;
            $full = "$root/$p";
            try { $st = lstat($full); } catch (ErrorException) { continue; }   // removed while we were reading
            $type = $st['mode'] & 0170000;
            $e = ['p' => base64_encode($p), 'm' => $st['mode'] & 07777];
            if ($type === 0040000) {
                $list[] = $e + ['t' => 'd'];
                try { $walk($p); } catch (ErrorException) {
                    clearstatcache();
                    if (is_dir($full)) $unreadable[] = base64_encode($p);      // not just deleted while we were reading
                }
            } elseif ($type === 0120000) {
                $list[] = $e + ['t' => 'l', 'h' => base64_encode(own_folder(readlink($full), $root))];
            } elseif ($type === 0100000) {
                $key = $st['size'] . ':' . $st['mtime'] . ':' . $st['ctime'] . ':' . $st['ino'];
                $old = $cache[base64_encode($p)] ?? null;
                if ($old && $old[0] === $key) {
                    $h = $old[1];
                } else {
                    $now = time();
                    try { $h = hash_file('sha256', $full); } catch (ErrorException) {
                        clearstatcache();
                        if (file_exists($full)) $unreadable[] = base64_encode($p);
                        continue;
                    }
                    // Times have whole seconds: a file changed this second may change again unseen, so don't remember it yet.
                    if ($st['ctime'] >= $now - 1) $key = '';
                }
                if ($key !== '') $next[base64_encode($p)] = [$key, $h];
                $list[] = $e + ['t' => 'f', 's' => $st['size'], 'h' => $h];
            }
        }
    };
    $walk('');
    put($cacheFile, json_encode($next));
    return ['list' => $list, 'unreadable' => $unreadable];

case 'relink':     // {root, links: [[base64 path, base64 target inside the site]]}: links that named the other host's folder
    foreach ($in['links'] as [$b, $to]) {
        $full = inside($in['root'], $b);
        if ($full === null || !is_link($full)) throw new RuntimeException('a link is gone');
        $tmp = $full . '.livemove-' . bin2hex(random_bytes(8));
        symlink(rtrim($in['root'], '/') . base64_decode($to, true), $tmp);
        rename($tmp, $full);
    }
    return ['ok' => true];

case 'remove':     // {root, paths: [base64]}: files the source no longer has
    $n = 0;
    foreach ($in['paths'] as $b) {
        $full = inside($in['root'], $b);
        if ($full === null) continue;
        if (is_link($full) || is_file($full)) { unlink($full); $n++; }
        elseif (is_dir($full) && count(scandir($full)) === 2) { rmdir($full); $n++; }
    }
    return ['removed' => $n];
}
throw new RuntimeException('unknown command');
}

while (($line = fgets(STDIN)) !== false) {
    try {
        clearstatcache();
        $in = json_decode($line, true, 512, JSON_THROW_ON_ERROR);
        $out = handle($in['command'], $in['data']);      // locks taken inside are released when it returns
    } catch (Throwable $e) {
        $out = ['error' => $e->getMessage()];
    }
    echo json_encode($out, JSON_THROW_ON_ERROR | JSON_INVALID_UTF8_SUBSTITUTE), "\n";
    flush();
}
