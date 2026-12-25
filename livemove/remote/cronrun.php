<?php
// livemove cron wrapper: php cronrun.php <base64 of the original command>. Runs it only where the site is open.
$dir = __DIR__;
$open = static function () use ($dir): bool {
    $s = json_decode((string)@file_get_contents("$dir/state.json"), true);
    return is_array($s) && ($s['mode'] === 'open' || ($s['mode'] === 'paused' && microtime(true) >= $s['until']));
};
$lock = fopen("$dir/lock", 'r');
flock($lock, LOCK_SH);
if (!$open()) exit(0);
passthru(base64_decode($argv[1], true) ?: 'false', $code);
exit($code);
