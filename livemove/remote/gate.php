<?php
// livemove gate. PHP runs this file before every page of the site (auto_prepend_file in .user.ini).
// state.json next to it is the one source of truth for which host may take writes:
//   open     pages run here, each one holding a shared lock until it ends; with "moved" the old address leads to the new one
//   paused   requests wait; after "until" the site opens again by itself, so a dead tool can't leave it stuck
//   standby  requests wait
//   forward  every request is passed to the other host, for visitors whose DNS answer is old
// On standby and forward a rehearsal request, one with the tool's key, runs here. The file "key" holds only its hash.
(static function (): void {
    $dir = __DIR__;
    $read = static function () use ($dir): array {
        $s = json_decode((string)@file_get_contents("$dir/state.json"), true);
        if (!is_array($s) || !isset($s['mode'])) return ['mode' => 'broken'];
        if ($s['mode'] === 'paused' && microtime(true) >= $s['until']) $s['mode'] = 'open';
        // The other host passes requests on, so the switch has happened, even if the tool died before it could tell us.
        if ($s['mode'] === 'standby' && isset($s['proof']) && hash_equals($s['proof'], hash('sha256', $_SERVER['HTTP_X_LIVEMOVE_PROOF'] ?? ''))) {
            return $s['then'];
        }
        return $s;
    };
    $refuse = static function (int $code, string $text): never {
        header_remove();
        http_response_code($code);
        header('Retry-After: 5');
        header('Cache-Control: no-store');
        if ($code === 508) header('X-Livemove-Loop: 1');
        echo $text;
        exit;
    };
    $key = trim((string)@file_get_contents("$dir/key"));
    $with_key = $key !== '' && hash_equals($key, hash('sha256', $_SERVER['HTTP_X_LIVEMOVE_KEY'] ?? ''));
    if ($with_key && isset($_SERVER['HTTP_X_LIVEMOVE_PROBE'])) {     // the tool asks: is the gate in place here?
        header('Content-Type: application/json');
        echo json_encode(['mode' => $read()['mode'], 'ini_ttl' => (int)ini_get('user_ini.cache_ttl')]);
        exit;
    }
    $method = $_SERVER['REQUEST_METHOD'];
    $uri = $_SERVER['REQUEST_URI'] ?? '/';
    if ($uri === '' || $uri[0] !== '/' || preg_match('~[\r\n\0]~', $uri)) $refuse(400, 'Bad request target.');
    $lock = fopen("$dir/lock", 'r');
    $give_up = microtime(true) + 25;

    /** Sends the request to the other host and its answer to the visitor. False: nobody has run it, ask again. */
    $forward = static function (array $to) use ($method, $uri, $refuse, $give_up): bool {
        if (function_exists('ignore_user_abort')) ignore_user_abort(true);
        if (function_exists('set_time_limit')) set_time_limit(0);
        while (ob_get_level() > 0 && @ob_end_clean());         // PHP's own compression too: the answer arrives compressed already
        $type = preg_replace('~[\r\n\0]~', '', $_SERVER['CONTENT_TYPE'] ?? '');
        $length = (int)($_SERVER['CONTENT_LENGTH'] ?? 0);
        $limit = trim((string)ini_get('post_max_size'));
        $limit = (int)$limit * (['k' => 1 << 10, 'm' => 1 << 20, 'g' => 1 << 30][strtolower(substr($limit, -1))] ?? 1);
        $form = $method === 'POST' && stripos($type, 'multipart/form-data') === 0;
        $headers = ['X-Livemove-Hop: 1', 'X-Livemove-Proof: ' . ($to['proof'] ?? ''), 'Expect:'];
        $skip = ['host', 'content-length', 'content-type', 'connection', 'expect', 'transfer-encoding', 'x-forwarded-for'];
        foreach (getallheaders() as $k => $v) {
            if (!in_array(strtolower($k), $skip, true) && !preg_match('~^x[-_]livemove[-_]~i', $k) && !preg_match('~[\r\n\0]~', "$k$v")) {
                $headers[] = $v === '' ? "$k;" : "$k: $v";
            }
        }
        $from = preg_replace('~[\r\n\0]~', '', $_SERVER['REMOTE_ADDR'] ?? '');
        if (($_SERVER['HTTP_X_FORWARDED_FOR'] ?? '') !== '') $from = preg_replace('~[\r\n\0]~', '', $_SERVER['HTTP_X_FORWARDED_FOR']) . ', ' . $from;
        $headers[] = "X-Forwarded-For: $from";
        if ($form) {
            // PHP has already taken the form apart, so it is written again from its parts, on disk when it is large.
            if (!$_POST && !$_FILES && $limit > 0 && $length > $limit) $refuse(413, 'The upload is too large.');
            $body = fopen('php://temp', 'w+');
            $mark = 'livemove' . bin2hex(random_bytes(12));
            $type = "multipart/form-data; boundary=$mark";
            $quote = static fn(string $s): string => '"' . str_replace(['\\', '"', "\r", "\n", "\0"], ['\\\\', '\\"', ' ', ' ', ' '], $s) . '"';
            $flat = static function ($value, string $name) use (&$flat, $body, $mark, $quote): void {
                if (is_array($value)) foreach ($value as $k => $v) $flat($v, $name . "[$k]");
                else fwrite($body, "--$mark\r\nContent-Disposition: form-data; name={$quote($name)}\r\n\r\n$value\r\n");
            };
            foreach ($_POST as $k => $v) $flat($v, (string)$k);
            $file = static function ($f, string $name) use (&$file, $body, $mark, $quote, $refuse): void {
                if (is_array($f['error'])) {
                    foreach ($f['error'] as $k => $_) $file(array_map(static fn($p) => $p[$k] ?? '', $f), $name . "[$k]");
                    return;
                }
                if ($f['error'] !== UPLOAD_ERR_OK && $f['error'] !== UPLOAD_ERR_NO_FILE) $refuse(413, 'The upload did not arrive complete.');
                $kind = preg_replace('~[\r\n\0]~', '', $f['type'] ?: 'application/octet-stream');
                fwrite($body, "--$mark\r\nContent-Disposition: form-data; name={$quote($name)}; filename={$quote(($f['full_path'] ?? '') ?: $f['name'])}\r\nContent-Type: $kind\r\n\r\n");
                if ($f['error'] === UPLOAD_ERR_OK) {
                    $in = fopen($f['tmp_name'], 'r');
                    if (stream_copy_to_stream($in, $body) !== $f['size']) $refuse(507, 'The upload could not be passed on.');
                    fclose($in);
                }
                fwrite($body, "\r\n");
            };
            foreach ($_FILES as $k => $f) $file($f, (string)$k);
            if (fwrite($body, "--$mark--\r\n") === false) $refuse(507, 'The upload could not be passed on.');
        } else {
            $body = fopen('php://temp', 'w+');
            if ($limit <= 0 || $length <= $limit) stream_copy_to_stream(fopen('php://input', 'r'), $body, $limit > 0 ? $limit + 1 : -1);
            if ($limit > 0 && ($length > $limit || ftell($body) > $limit)) $refuse(413, 'The upload is too large.');
            if (ftell($body) < $length) $refuse(400, 'The request did not arrive complete.');
        }
        if ($type !== '') $headers[] = "Content-Type: $type";
        $targetHost = $to['host'] ?? $_SERVER['HTTP_HOST'] ?? 'localhost';
        if (!preg_match('~^(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::\d+)?$~', $targetHost)) $refuse(400, 'Bad host.');
        $curl = curl_init($to['scheme'] . '://' . $targetHost . $uri);
        $code = 502;
        $sent = $loop = false;
        $seen = [];
        $opts = [
            CURLOPT_CONNECT_TO => ['::' . $to['ip'] . ':' . $to['port']],
            CURLOPT_PROXY => '',
            CURLOPT_PATH_AS_IS => true,
            CURLOPT_CONNECTTIMEOUT => 10,
            CURLOPT_TIMEOUT => 300,
            CURLOPT_HEADERFUNCTION => static function ($c, string $line) use (&$code, &$loop, &$seen): int {
                if (preg_match('~^HTTP/\S+ (\d+)~', $line, $m)) {
                    [$code, $seen] = [(int)$m[1], []];
                    http_response_code($code);
                } elseif (preg_match('~^([^:\s]+):~', $line, $m)) {
                    $name = strtolower($m[1]);
                    if ($name === 'x-livemove-loop') $loop = $code === 508;
                    elseif (!in_array($name, ['transfer-encoding', 'connection', 'keep-alive', 'server', 'date'], true)) {
                        header(rtrim($line, "\r\n"), !isset($seen[$name]), $code);      // a second one of the same name is added
                        $seen[$name] = true;
                    }
                }
                return strlen($line);
            },
            CURLOPT_WRITEFUNCTION => static function ($c, string $chunk) use (&$sent, &$loop): int {
                if (!$loop) {
                    $sent = true;
                    echo $chunk;
                }
                return strlen($chunk);
            },
        ];
        if (($size = ftell($body)) > 0 || !in_array($method, ['GET', 'HEAD', 'OPTIONS', 'DELETE'], true)) {
            rewind($body);
            $opts += [CURLOPT_UPLOAD => true, CURLOPT_INFILE => $body, CURLOPT_INFILESIZE => $size];
        }
        $opts[CURLOPT_CUSTOMREQUEST] = $method;
        if ($method === 'HEAD') $opts[CURLOPT_NOBODY] = true;
        if (is_file(__DIR__ . '/ca.pem')) $opts[CURLOPT_CAINFO] = __DIR__ . '/ca.pem';
        curl_setopt_array($curl, [CURLOPT_HTTPHEADER => $headers] + $opts);
        $ok = curl_exec($curl);
        if ($loop && microtime(true) < $give_up) {             // it changed its mind just now: no page ran there
            header_remove();
            http_response_code(200);
            return false;
        }
        if ($loop) $refuse(508, 'Both hosts forward to each other.');
        // Never sent again after any other error: a request that may have reached the other host must not run twice.
        if ($ok === false && !$sent) $refuse(502, 'The other host did not answer.');
        return true;
    };

    while (true) {
        $s = $read();
        if ($with_key && ($s['mode'] === 'standby' || $s['mode'] === 'forward')) return;
        if ($s['mode'] === 'open' && flock($lock, LOCK_SH | LOCK_NB)) {
            $s = $read();                                      // the state may have changed while we waited for the lock
            if ($s['mode'] === 'open') {
                [$host, $port] = explode(':', strtolower($_SERVER['HTTP_HOST'] ?? '') . ':');
                $port = preg_match('~^\d{1,5}$~', $port) && $port !== '80' && $port !== '443' ? ":$port" : '';   // the visitor's, not ours
                if (!$with_key && isset($s['moved']) && in_array($host, $s['moved']['from'], true) && in_array($method, ['GET', 'HEAD'], true)) {
                    header('Location: ' . $s['moved']['to'] . $port . $uri, true, 302);   // not 301: a rollback must stay possible
                    exit;
                }
                $GLOBALS['__livemove_lock'] = $lock;           // PHP releases it when the request is over
                return;
            }
            flock($lock, LOCK_UN);
            continue;
        }
        if ($s['mode'] === 'forward') {
            if (isset($_SERVER['HTTP_X_LIVEMOVE_HOP'])) $refuse(508, 'Both hosts forward to each other.');
            if ($forward($s['to'])) exit;
        }
        if ($s['mode'] === 'broken' || microtime(true) > $give_up) {
            $refuse(503, 'The site is being moved. Please try again in a moment.');
        }
        usleep(15000);
    }
})();
if (is_file(__DIR__ . '/chain.php')) require __DIR__ . '/chain.php';
