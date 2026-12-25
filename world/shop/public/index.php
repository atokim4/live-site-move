<?php
// A small made-up shop. It behaves like the sites people ask to move: absolute paths in the database,
// serialized settings, an old latin1 table, uploads on disk, a log table without a primary key.
declare(strict_types=1);
$c = require __DIR__ . '/config.php';
$db = new PDO("mysql:unix_socket={$c['socket']};dbname={$c['db']};charset=utf8mb4", $c['user'], '');
$path = parse_url($_SERVER['REQUEST_URI'], PHP_URL_PATH);
$settings = unserialize($db->query("SELECT v FROM settings WHERE k='site'")->fetch(PDO::FETCH_NUM)[0]);

function out(array $data, int $code = 200): never {
    http_response_code($code);
    header('Content-Type: application/json');
    echo json_encode($data, JSON_UNESCAPED_UNICODE);
    exit;
}

if ($_SERVER['REQUEST_METHOD'] === 'POST') {
    $token = (string)($_POST['token'] ?? '');
    if ($path === '/order') {
        $db->beginTransaction();
        $q = $db->prepare('INSERT INTO orders (token, customer, total) VALUES (?,?,?)');
        $q->execute([$token, $_POST['customer'], $_POST['total']]);
        $id = $db->lastInsertId();
        foreach ($_POST['items'] ?? [] as $sku => $qty) {
            $db->prepare('INSERT INTO order_items (order_id, sku, qty) VALUES (?,?,?)')->execute([$id, $sku, $qty]);
        }
        usleep(random_int(0, 40000));          // a slow payment call: the request is in flight for a while
        if (isset($_FILES['photo']) && $_FILES['photo']['error'] === UPLOAD_ERR_OK) {
            $dir = $settings['upload_dir'] . '/' . date('Y/m');
            is_dir($dir) || @mkdir($dir, 0755, true);
            $file = $dir . '/' . $token . '-' . preg_replace('~^.*[/\\\\]~s', '', $_FILES['photo']['name']);
            if (!move_uploaded_file($_FILES['photo']['tmp_name'], $file)) out(['error' => 'upload'], 500);
            $db->prepare('INSERT INTO uploads (order_id, path) VALUES (?,?)')->execute([$id, $file]);
        }
        $db->commit();
        out(['id' => (int)$id, 'token' => $token]);
    }
    if ($path === '/note') {
        $db->prepare('INSERT INTO notes (token, body) VALUES (?,?)')->execute([$token, $_POST['body']]);
        out(['token' => $token]);
    }
    if ($path === '/delete-photo') {
        $q = $db->prepare('SELECT u.id, u.path FROM uploads u JOIN orders o ON o.id=u.order_id WHERE o.token=?');
        $q->execute([$token]);
        $row = $q->fetch(PDO::FETCH_NUM);
        if (!$row) out(['deleted' => false]);
        $db->prepare('DELETE FROM uploads WHERE id=?')->execute([$row[0]]);
        @unlink($row[1]);
        out(['deleted' => true, 'token' => $token]);
    }
    out(['error' => 'unknown'], 404);
}
if ($path !== '/') out(['error' => 'not found'], 404);
$db->query('INSERT INTO visits (page) VALUES ("/")');
$n = $db->query('SELECT COUNT(*) FROM orders')->fetch(PDO::FETCH_NUM)[0];
echo '<!doctype html><title>', htmlspecialchars($settings['title']), '</title><p>Orders so far: ', $n, '</p>',
     is_dir($settings['upload_dir']) && is_writable($settings['upload_dir']) ? '<p>Uploads: ready</p>' : '<p>Uploads: BROKEN</p>';
