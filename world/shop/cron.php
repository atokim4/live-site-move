<?php
// Runs every minute on a real host: sends one text message per new order through an outside service (here a log file).
$c = require __DIR__ . '/public/config.php';
$db = new PDO("mysql:unix_socket={$c['socket']};dbname={$c['db']};charset=utf8mb4", $c['user'], '');
foreach ($db->query('SELECT id, token FROM orders WHERE reminded=0 ORDER BY id LIMIT 500')->fetchAll(PDO::FETCH_NUM) as [$id, $token]) {
    file_put_contents($c['gateway'], "$token\n", FILE_APPEND | LOCK_EX);
    $db->prepare('UPDATE orders SET reminded=1 WHERE id=?')->execute([$id]);
}
