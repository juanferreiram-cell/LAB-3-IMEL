<?php
header('Content-Type: application/json; charset=utf-8');
header('Cache-Control: no-store');
ini_set('display_errors', '0');

require_once __DIR__ . '/config.php';
date_default_timezone_set('UTC');

/*
 * API privada del dashboard web.
 * No reemplaza api.php: utiliza la misma base MySQL y una sesión de navegador.
 * El sincronizador conserva su autenticación Bearer y sus rutas actuales.
 */

$https = (!empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off');
$directorio = str_replace('\\', '/', dirname($_SERVER['SCRIPT_NAME'] ?? '/'));
$ruta_cookie = rtrim($directorio, '/') . '/';
if ($ruta_cookie === '//') {
    $ruta_cookie = '/';
}

session_name('IMEL_DASH_SESSION');
session_set_cookie_params([
    'lifetime' => 0,
    'path' => $ruta_cookie,
    'secure' => $https,
    'httponly' => true,
    'samesite' => 'Strict'
]);

if (session_status() !== PHP_SESSION_ACTIVE) {
    session_start();
}

function responder($codigo, $datos) {
    http_response_code($codigo);
    echo json_encode($datos, JSON_UNESCAPED_UNICODE | JSON_INVALID_UTF8_SUBSTITUTE);
    exit;
}

function error_dashboard($codigo, $mensaje) {
    responder($codigo, ['ok' => false, 'error' => $mensaje]);
}

function conexion_dashboard() {
    static $pdo = null;

    if ($pdo === null) {
        try {
            $pdo = new PDO(
                'mysql:host=' . DB_HOST . ';dbname=' . DB_NAME . ';charset=utf8mb4',
                DB_USER,
                DB_PASS,
                [
                    PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
                    PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
                    PDO::ATTR_EMULATE_PREPARES => false
                ]
            );
        } catch (PDOException $e) {
            error_log('Dashboard MySQL: ' . $e->getMessage());
            error_dashboard(500, 'No se pudo conectar con la base de datos.');
        }
    }

    return $pdo;
}

function exigir_sesion() {
    if (empty($_SESSION['imel_dashboard_ok'])) {
        error_dashboard(401, 'La sesión no está iniciada.');
    }

    // Cierre automático después de 12 horas de inactividad.
    $ultima = (int)($_SESSION['imel_dashboard_actividad'] ?? 0);
    if ($ultima > 0 && (time() - $ultima) > 43200) {
        $_SESSION = [];
        session_destroy();
        error_dashboard(401, 'La sesión expiró. Volvé a ingresar.');
    }

    $_SESSION['imel_dashboard_actividad'] = time();
}

function leer_json_dashboard() {
    $datos = json_decode(file_get_contents('php://input'), true);
    if (!is_array($datos)) {
        error_dashboard(400, 'El cuerpo de la solicitud no contiene JSON válido.');
    }
    return $datos;
}

function fecha_local_utc($fecha, $sumar_dia = false) {
    if (!is_string($fecha) || !preg_match('/^\d{4}-\d{2}-\d{2}$/', $fecha)) {
        error_dashboard(400, 'Fecha inválida.');
    }

    $zona = new DateTimeZone('America/Montevideo');
    $valor = DateTimeImmutable::createFromFormat('!Y-m-d', $fecha, $zona);

    if (!$valor || $valor->format('Y-m-d') !== $fecha) {
        error_dashboard(400, 'La fecha no existe.');
    }

    if ($sumar_dia) {
        $valor = $valor->modify('+1 day');
    }

    return $valor->setTimezone(new DateTimeZone('UTC'))->format('Y-m-d H:i:s');
}

function rango_fechas_dashboard() {
    $zona = new DateTimeZone('America/Montevideo');
    $hoy = (new DateTimeImmutable('now', $zona))->format('Y-m-d');

    $desde = $_GET['desde'] ?? $hoy;
    $hasta = $_GET['hasta'] ?? $hoy;

    if ($desde > $hasta) {
        error_dashboard(400, 'La fecha inicial no puede ser posterior a la final.');
    }

    return [
        fecha_local_utc($desde, false),
        fecha_local_utc($hasta, true)
    ];
}

$accion = $_GET['action'] ?? '';
$metodo = $_SERVER['REQUEST_METHOD'] ?? 'GET';

/* Consulta de sesión: permite que la página sepa si ya se inició sesión. */
if ($accion === 'session' && $metodo === 'GET') {
    responder(200, [
        'ok' => true,
        'autenticado' => !empty($_SESSION['imel_dashboard_ok'])
    ]);
}

/* Inicio de sesión: la contraseña nunca se envía ni se guarda en el HTML. */
if ($accion === 'login' && $metodo === 'POST') {
    if (!defined('DASHBOARD_PASSWORD') || strlen((string)DASHBOARD_PASSWORD) < 12) {
        error_dashboard(503, 'Falta configurar DASHBOARD_PASSWORD en config.php (mínimo 12 caracteres).');
    }

    $datos = leer_json_dashboard();
    $clave = (string)($datos['password'] ?? '');

    if (!hash_equals((string)DASHBOARD_PASSWORD, $clave)) {
        error_dashboard(401, 'Contraseña incorrecta.');
    }

    session_regenerate_id(true);
    $_SESSION['imel_dashboard_ok'] = true;
    $_SESSION['imel_dashboard_actividad'] = time();

    responder(200, ['ok' => true, 'mensaje' => 'Sesión iniciada.']);
}

/* Cierre de sesión. */
if ($accion === 'logout' && $metodo === 'POST') {
    $_SESSION = [];
    session_destroy();
    responder(200, ['ok' => true]);
}

/* Todas las acciones siguientes requieren sesión. */
exigir_sesion();
$db = conexion_dashboard();

try {
    if ($accion === 'measurements' && $metodo === 'GET') {
        [$inicio, $fin] = rango_fechas_dashboard();
        $limite = (int)($_GET['limite'] ?? 1500);
        $limite = max(1, min(5000, $limite));

        $sql = "
            SELECT
                id, origen_id, fecha_hora,
                humedad_suelo_adc, luminosidad_adc,
                temperatura_suelo, temperatura_aire,
                humedad_aire, intervalos_s
            FROM mediciones
            WHERE fecha_hora >= ? AND fecha_hora < ?
            ORDER BY fecha_hora DESC
            LIMIT " . $limite;

        $stmt = $db->prepare($sql);
        $stmt->execute([$inicio, $fin]);
        $filas = $stmt->fetchAll();

        responder(200, ['ok' => true, 'cantidad' => count($filas), 'datos' => $filas]);
    }

    if ($accion === 'batches' && $metodo === 'GET') {
        [$inicio, $fin] = rango_fechas_dashboard();
        $limite = (int)($_GET['limite'] ?? 2000);
        $limite = max(1, min(5000, $limite));

        // Las mediciones se guardan individualmente con fecha UTC.
        // Se agrupan por bloques de 600 segundos sin promediar sus valores.
        $sql = "
            SELECT
                FLOOR(TIMESTAMPDIFF(SECOND, '1970-01-01 00:00:00', fecha_hora) / 600) * 600 AS inicio_epoch,
                COUNT(*) AS cantidad_registros,
                MIN(fecha_hora) AS primera_lectura,
                MAX(fecha_hora) AS ultima_lectura,
                MIN(origen_id) AS primer_origen_id,
                MAX(origen_id) AS ultimo_origen_id
            FROM mediciones
            WHERE fecha_hora >= ? AND fecha_hora < ?
            GROUP BY inicio_epoch
            ORDER BY inicio_epoch DESC
            LIMIT " . $limite;

        $stmt = $db->prepare($sql);
        $stmt->execute([$inicio, $fin]);
        $filas = $stmt->fetchAll();

        foreach ($filas as &$fila) {
            $fila['inicio_epoch'] = (int)$fila['inicio_epoch'];
            $fila['cantidad_registros'] = (int)$fila['cantidad_registros'];
            $fila['primer_origen_id'] = (int)$fila['primer_origen_id'];
            $fila['ultimo_origen_id'] = (int)$fila['ultimo_origen_id'];
        }
        unset($fila);

        responder(200, ['ok' => true, 'cantidad' => count($filas), 'datos' => $filas]);
    }

    if ($accion === 'batch_measurements' && $metodo === 'GET') {
        $inicio_epoch = filter_var($_GET['inicio_epoch'] ?? null, FILTER_VALIDATE_INT);

        if ($inicio_epoch === false || $inicio_epoch === null || $inicio_epoch < 0 || $inicio_epoch % 600 !== 0) {
            error_dashboard(400, 'La ventana de 10 minutos no es válida.');
        }

        $inicio = gmdate('Y-m-d H:i:s', $inicio_epoch);
        $fin = gmdate('Y-m-d H:i:s', $inicio_epoch + 600);

        $stmt = $db->prepare("
            SELECT
                id, origen_id, fecha_hora,
                humedad_suelo_adc, luminosidad_adc,
                temperatura_suelo, temperatura_aire,
                humedad_aire, intervalos_s
            FROM mediciones
            WHERE fecha_hora >= ? AND fecha_hora < ?
            ORDER BY fecha_hora ASC, origen_id ASC
        ");
        $stmt->execute([$inicio, $fin]);
        $filas = $stmt->fetchAll();

        responder(200, [
            'ok' => true,
            'inicio_epoch' => $inicio_epoch,
            'cantidad' => count($filas),
            'datos' => $filas
        ]);
    }

    if ($accion === 'commands' && $metodo === 'GET') {
        $stmt = $db->query("
            SELECT id, sensor, segundos, estado, creado_utc, confirmado_utc, detalle
            FROM comandos
            ORDER BY creado_utc DESC
            LIMIT 20
        ");

        responder(200, ['ok' => true, 'datos' => $stmt->fetchAll()]);
    }

    if ($accion === 'command' && $metodo === 'POST') {
        $datos = leer_json_dashboard();

        $sensor = filter_var($datos['sensor'] ?? null, FILTER_VALIDATE_INT);
        $segundos = filter_var($datos['segundos'] ?? null, FILTER_VALIDATE_INT);

        if ($sensor === false || $sensor === null || $sensor < 1 || $sensor > 4) {
            error_dashboard(400, 'Sensor inválido. Debe estar entre 1 y 4.');
        }

        if ($segundos === false || $segundos === null || $segundos < 1 || $segundos > 60) {
            error_dashboard(400, 'El intervalo debe estar entre 1 y 60 segundos.');
        }

        if ($sensor === 4 && $segundos < 3) {
            error_dashboard(400, 'El HW-507 requiere un intervalo mínimo de 3 segundos.');
        }

        $id = bin2hex(random_bytes(16));
        $stmt = $db->prepare("
            INSERT INTO comandos (id, sensor, segundos, estado, creado_utc)
            VALUES (?, ?, ?, 'pendiente', UTC_TIMESTAMP())
        ");
        $stmt->execute([$id, $sensor, $segundos]);

        responder(201, [
            'ok' => true,
            'id' => $id,
            'sensor' => $sensor,
            'segundos' => $segundos,
            'estado' => 'pendiente'
        ]);
    }

    error_dashboard(404, 'Acción de dashboard no encontrada.');
} catch (Throwable $e) {
    error_log('Dashboard API: ' . $e->getMessage());
    error_dashboard(500, 'No se pudo completar la consulta. Revisá el registro del servidor.');
}
