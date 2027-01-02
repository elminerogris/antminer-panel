from flask import Blueprint, redirect, request, session, jsonify, Response
from werkzeug.security import generate_password_hash
from werkzeug.utils import secure_filename
import psycopg2.extras, json, time, calendar, io, hashlib, zipfile, re, urllib.request, threading, base64, os, uuid, secrets, concurrent.futures
from datetime import datetime, timedelta

from db import get_db
from tunel import enviar_orden_tunel, enviar_peticion_proxy, tunel_esta_activo, segundos_desde_desconexion_ws, limpiar_desconexion_ws
from resolver_modelos import resolver_nombre_dispositivo
from utils import (
    APK_VERSION_CODE, APK_VERSION_NAME, LIMITE_MINEROS_GRATIS, login_required, generar_api_key,
    verificar_password, a_int_seguro, a_float_seguro, evaluar_plan_usuario,
    es_cuenta_pro, tiene_watchdog, tiene_pro_avanzado, es_prueba_pro_activa,
    clave_granja_minero, nombre_inteligente_minero,
    calcular_segundos_desconectado, alerta_en_enfriamiento,
    obtener_ubicacion_ip_agente, obtener_clima_coordenadas, ventilador_en_cero,
    enviar_telegram, obtener_codigo_agente_configurado, determinar_credenciales_defecto, normalizar_fabricante_marca,
    sanitizar_nombre_minero, sanitizar_nombre_granja, sanitizar_texto_seguro, normalizar_mac, formatear_mac, normalizar_sn,
    migrar_ip_en_tablas, es_fila_fantasma_sin_telemetria, deduplicar_mineros_activos,
    obtener_header_ci, construir_auth_header_asic, obtener_datos_red, ordenar_ip_key,
    eliminar_cuenta_completa, generar_totp_secret, generar_qr_base64, verificar_totp,
    notificar_alerta_seguridad, desglosar_dispositivo_info, parsear_fecha_pro_hasta,
    obtener_ubicacion_ip, asic_esta_online, notificar_capacidad_web_async,
    email_transporte_activo, enviar_email_codigo, enviar_email_codigo_async,
    enviar_email_recuperacion, enmascarar_email, es_email_desechable, email_ya_registrado
)

agente_bp = Blueprint('agente_bp', __name__)
ultima_limpieza_bd = 0
_cache_apk_version = {}
_apk_ver_lock = threading.Lock()
_apk_ver_fetching = False
_apk_ver_ready = threading.Event()
_ag_rate_lock = threading.Lock()
_ag_rate_buckets = {}
_col_app_ver_ok = False
_col_pub_ip_ok = False
_tbl_excluidos_ok = False
_cols_cred_asic_ok = False
_col_ag_desc_ok = False
_cols_ag_tel_ok = False

def _asegurar_cols_agentes_telemetria(cur):
    global _cols_ag_tel_ok, _col_ag_desc_ok
    if _cols_ag_tel_ok:
        return
    try:
        for col_sql in (
            "ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS has_battery INTEGER DEFAULT 0",
            "ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS battery_pct INTEGER DEFAULT -1",
            "ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS charging INTEGER DEFAULT 0",
            "ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS battery_temp_c REAL DEFAULT 0.0",
            "ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS os_info TEXT DEFAULT ''",
            "ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS desconectado INTEGER DEFAULT 0",
        ):
            cur.execute(col_sql)
        _cols_ag_tel_ok = True
        _col_ag_desc_ok = True
    except Exception as e:
        print(f"Error asegurando telemetria en agentes_conectados: {e}")

def _asegurar_columnas_cred_asic(cur):
    global _cols_cred_asic_ok
    if _cols_cred_asic_ok:
        return
    try:
        for tbl in ('mineros_activos', 'mineros_descubiertos'):
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS asic_user TEXT DEFAULT ''")
            cur.execute(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS asic_pass TEXT DEFAULT ''")
        _cols_cred_asic_ok = True
    except Exception as e:
        print(f"Error asegurando columnas asic_user/asic_pass: {e}")

def _guardar_credenciales_asic(cur, owner, ip_c, usr, pwd, farm_id='', agent_id=''):
    _asegurar_columnas_cred_asic(cur)
    u_clean = str(usr or 'root').strip()[:40] or 'root'
    p_clean = str(pwd or '').strip()[:80]
    if not ip_c or not p_clean:
        return
    try:
        cur.execute(
            "UPDATE mineros_descubiertos SET asic_user=%s, asic_pass=%s WHERE owner=%s AND ip=%s",
            (u_clean, p_clean, owner, ip_c)
        )
        cur.execute(
            "UPDATE mineros_activos SET asic_user=%s, asic_pass=%s WHERE owner=%s AND ip=%s",
            (u_clean, p_clean, owner, ip_c)
        )
    except Exception as e:
        print(f"Error guardando credenciales ASIC {ip_c}: {e}")

def _asegurar_tabla_excluidos(cur):
    global _tbl_excluidos_ok
    if _tbl_excluidos_ok:
        return
    try:
        cur.execute('''CREATE TABLE IF NOT EXISTS mineros_excluidos (
            id SERIAL PRIMARY KEY,
            owner TEXT NOT NULL,
            farm_id TEXT DEFAULT '',
            ip TEXT NOT NULL,
            mac TEXT DEFAULT '',
            fecha TEXT DEFAULT ''
        )''')
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_excluidos_owner_farm_ip ON mineros_excluidos (owner, farm_id, ip)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_excluidos_owner_mac ON mineros_excluidos (owner, mac)")
        _tbl_excluidos_ok = True
    except Exception as e:
        print(f"Error asegurando mineros_excluidos: {e}")

def _marcar_minero_excluido(cur, owner, ip_c, farm_id='', mac=''):
    _asegurar_tabla_excluidos(cur)
    ip_clean = str(ip_c or '').strip()
    if not ip_clean:
        return
    fid_clean = str(farm_id or '').strip()
    mac_clean = normalizar_mac(mac)
    ahora_ex = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    try:
        cur.execute("""
            INSERT INTO mineros_excluidos (owner, farm_id, ip, mac, fecha)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (owner, farm_id, ip) DO UPDATE SET
                mac=CASE WHEN EXCLUDED.mac != '' THEN EXCLUDED.mac ELSE mineros_excluidos.mac END,
                fecha=EXCLUDED.fecha
        """, (owner, fid_clean, ip_clean, mac_clean, ahora_ex))
    except Exception as e:
        print(f"Error marcando excluido {ip_clean}: {e}")

def _quitar_minero_excluido(cur, owner, ip_c, farm_id='', mac=''):
    _asegurar_tabla_excluidos(cur)
    ip_clean = str(ip_c or '').strip()
    fid_clean = str(farm_id or '').strip()
    mac_clean = normalizar_mac(mac)
    try:
        if ip_clean:
            if fid_clean:
                cur.execute(
                    "DELETE FROM mineros_excluidos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND (farm_id=%s OR farm_id='')",
                    (owner, ip_clean, fid_clean)
                )
            else:
                cur.execute(
                    "DELETE FROM mineros_excluidos WHERE LOWER(owner)=LOWER(%s) AND ip=%s",
                    (owner, ip_clean)
                )
        if mac_clean:
            cur.execute(
                "DELETE FROM mineros_excluidos WHERE LOWER(owner)=LOWER(%s) AND mac=%s",
                (owner, mac_clean)
            )
    except Exception as e:
        print(f"Error quitando excluido {ip_clean}: {e}")

def _ip_sort_tuple(ip_s):
    try:
        parts = str(ip_s or '').split('.')
        if len(parts) == 4:
            return tuple(int(p) for p in parts)
    except Exception:
        pass
    return (999, 999, 999, 999)

def _verificar_rate_limit_agente(clave, max_intentos=10, ventana_seg=300):
    ahora = time.time()
    with _ag_rate_lock:
        hist = [ts for ts in _ag_rate_buckets.get(clave, []) if ahora - ts < ventana_seg]
        if len(hist) >= max_intentos:
            _ag_rate_buckets[clave] = hist
            return True
        hist.append(ahora)
        _ag_rate_buckets[clave] = hist
        return False

def _extraer_nombre_desde_worker(worker_str, ip_str):
    octeto = str(ip_str).split('.')[-1] if '.' in str(ip_str or '') else str(ip_str or 'ASIC')
    w = str(worker_str or '').strip()
    if w and w not in ('-', 'None', 'null'):
        sufijo = w.split('.')[-1].strip() if '.' in w else w
        if sufijo and sufijo not in ('-', 'None'):
            if sufijo.isdigit():
                return f"{int(sufijo):03d}" if len(sufijo) <= 3 else sufijo[:40]
            if sufijo.lower() in ('001', '01', '1', 'default', 'worker', 'miner', 'asic', 'antminer', 'root'):
                return f"{int(octeto):03d}" if octeto.isdigit() else str(octeto)[:40]
            return re.sub(r'\s*\(\.\d+\)$', '', sufijo).strip()[:40]
    return f"{int(octeto):03d}" if octeto.isdigit() else str(octeto)[:40]

def _extraer_nums_usados_granjas(rows):
    usados = set()
    for r in (rows or []):
        nom = str((r.get('nombre') if isinstance(r, dict) else r[0]) or '').strip()
        m = re.match(r'^[^\d]+?0*(\d+)$', nom)
        if m:
            n = int(m.group(1))
            if n >= 1:
                usados.add(n)
    return usados

def _siguiente_nombre_granja(cur, owner, prefijo="Granja"):
    pref = sanitizar_texto_seguro(prefijo, max_len=24, defecto="Granja") or "Granja"
    cur.execute("SELECT nombre FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s)", (owner,))
    usados = _extraer_nums_usados_granjas(cur.fetchall())
    n = 1
    while n in usados:
        n += 1
    return f"{pref} {n:03d}"

def _siguiente_nombre_asic_desde_usados(usados):
    n = 1
    while n in usados:
        n += 1
    usados.add(n)
    return f"{n:03d}"

def _obtener_nums_asic_usados(cur, owner):
    usados = set()
    cur.execute("""
        SELECT DISTINCT nm.nombre
        FROM mineros_activos ma
        JOIN nombres_mineros nm
          ON LOWER(nm.owner) = LOWER(ma.owner) AND nm.ip = ma.ip
        WHERE LOWER(ma.owner) = LOWER(%s)
    """, (owner,))
    for r in (cur.fetchall() or []):
        nom = str((r.get('nombre') if isinstance(r, dict) else r[0]) or '').strip()
        m = re.match(r'^0*(\d+)$', nom)
        if m:
            n = int(m.group(1))
            if n >= 1:
                usados.add(n)
    return usados

def _formatear_nombre_agente(row):
    brand = str(row.get('brand') or '').strip()
    model = str(row.get('model') or '').strip()
    if model and brand and model.lower().startswith(brand.lower()):
        nombre = model
    else:
        nombre = f"{brand} {model}".strip()
    if not nombre:
        nombre = str(row.get('device_type') or '').strip() or str(row.get('agent_id') or 'Agente')
    return nombre

def _formatear_hace_tiempo(segs):
    if segs < 60:
        return "hace unos segundos"
    mins = int(segs // 60)
    if mins < 60:
        return f"hace {mins}m"
    hrs = int(mins // 60)
    if hrs < 24:
        return f"hace {hrs}h"
    dias = int(hrs // 24)
    return f"hace {dias}d"

def _obtener_apk_version_worker():
    global _apk_ver_fetching
    try:
        apk_url = "https://github.com/elminerogris/el-minero-gris-android/releases/download/latest/MinerGris.apk"
        urls = (
            "https://github.com/elminerogris/el-minero-gris-android/releases/download/latest/version.json",
            "https://github.com/elminerogris/el-minero-gris-android/releases/latest/download/version.json",
        )
        mejor_code = APK_VERSION_CODE
        mejor_name = APK_VERSION_NAME
        actualizado = False
        for v_url in urls:
            try:
                req = urllib.request.Request(
                    v_url,
                    headers={"User-Agent": "MinerGris-Panel/1.0", "Accept": "application/json", "Cache-Control": "no-cache"}
                )
                with urllib.request.urlopen(req, timeout=6) as resp:
                    if resp.status == 200:
                        info = json.loads(resp.read().decode('utf-8'))
                        v_code = int(info.get("version_code") or 0)
                        v_name = str(info.get("version_name") or "").strip()
                        if v_code >= mejor_code and v_name:
                            mejor_code = v_code
                            mejor_name = v_name
                            actualizado = True
                            break
            except Exception as e:
                print(f"[APK_VERSION_FETCH]: {v_url} -> {e}")
        if actualizado or "prod" not in _cache_apk_version:
            _cache_apk_version["prod"] = {
                "ts": time.time(),
                "data": {
                    "version_code": mejor_code,
                    "version_name": mejor_name,
                    "apk_url": apk_url
                }
            }
            _apk_ver_ready.set()
    finally:
        with _apk_ver_lock:
            _apk_ver_fetching = False

def _disparar_refresh_apk_version(forzar=False):
    global _apk_ver_fetching
    with _apk_ver_lock:
        if _apk_ver_fetching:
            return
        _apk_ver_fetching = True
        if forzar:
            _apk_ver_ready.clear()
    try:
        threading.Thread(target=_obtener_apk_version_worker, daemon=True).start()
    except Exception:
        with _apk_ver_lock:
            _apk_ver_fetching = False

@agente_bp.route('/api/agente/apk_version')
def api_agente_apk_version():
    ahora = time.time()
    forzar = str(request.args.get('refresh') or request.args.get('force') or '').strip() in ('1', 'true', 'yes')
    entry = _cache_apk_version.get("prod")
    if not forzar and isinstance(entry, dict) and entry.get("data"):
        data_c = entry.get("data")
        if int(data_c.get("version_code") or 0) >= APK_VERSION_CODE:
            if (ahora - entry.get("ts", 0)) >= 180:
                _disparar_refresh_apk_version(forzar=False)
            return jsonify(data_c), 200

    _disparar_refresh_apk_version(forzar=forzar or (entry is None))
    _apk_ver_ready.wait(timeout=2.5)
    entry2 = _cache_apk_version.get("prod")
    if isinstance(entry2, dict) and entry2.get("data"):
        d2 = entry2.get("data")
        if int(d2.get("version_code") or 0) >= APK_VERSION_CODE:
            return jsonify(d2), 200

    return jsonify({
        "version_code": APK_VERSION_CODE,
        "version_name": APK_VERSION_NAME,
        "apk_url": "https://github.com/elminerogris/el-minero-gris-android/releases/download/latest/MinerGris.apk"
    }), 200

@agente_bp.route('/api/agente/mi_sesion')
def api_agente_mi_sesion():
    usr_actual = session.get('usuario')
    if not usr_actual:
        return jsonify({"ok": False, "msg": "No autenticado"}), 401
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_columnas_cred_asic(cur)
    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
    usr = cur.fetchone()
    if not usr:
        return jsonify({"ok": False, "msg": "Usuario no encontrado"}), 404
    api_k = usr.get('api_key')
    if not api_k:
        api_k = generar_api_key()
        cur.execute("UPDATE usuarios SET api_key=%s WHERE id=%s", (api_k, usr['id']))
        con.commit()
    return jsonify({
        "ok": True,
        "username": usr['username'],
        "api_key": api_k,
        "subnet": usr.get('subnet') or '192.168.0',
        "miner_user": usr.get('miner_user') or 'root',
        "miner_pass": usr.get('miner_pass') or ''
    }), 200

@agente_bp.route('/api/agente/mis_mineros')
def api_agente_mis_mineros():
    usr_actual = session.get('usuario')
    api_k = (request.args.get('api_key') or request.headers.get('X-API-KEY') or '').strip()
    owner = None
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_columnas_cred_asic(cur)

    if usr_actual:
        owner = usr_actual
    elif api_k:
        cur.execute("SELECT username, rol, parent_owner, suspendido FROM usuarios WHERE api_key=%s LIMIT 1", (api_k,))
        u = cur.fetchone()
        if u and a_int_seguro(u.get('suspendido'), 0) != 1:
            if str(u.get('rol') or 'owner').lower() == 'tecnico' and u.get('parent_owner'):
                owner = u['parent_owner']
            else:
                owner = u['username']

    if not owner:
        return jsonify({"ok": False, "msg": "Autenticación requerida (sesión o API Key válida)"}), 401

    cur.execute("SELECT DISTINCT ON (ip) ip, modelo, algoritmo, moneda, unidad, hashrate, temp_max, consumo_w, estado, ultima_act, fans, cadenas, worker1, serial, pool1, pass1, pool2, worker2, pass2, pool3, worker3, pass3 FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ip, ultima_act DESC", (owner,))
    rows = cur.fetchall()
    mineros = []
    for r in rows:
        mineros.append({
            "ip": r['ip'],
            "modelo": r['modelo'] or 'Antminer',
            "algoritmo": r.get('algoritmo') or 'SHA-256d',
            "moneda": r.get('moneda') or 'BTC',
            "unidad": r.get('unidad') or 'TH/s',
            "hashrate": float(r['hashrate'] or 0.0),
            "temp_max": int(r['temp_max'] or 0),
            "consumo_w": float(r['consumo_w'] or 0.0),
            "estado": r['estado'] or 'En línea',
            "fans": r.get('fans') or '',
            "worker": r.get('worker1') or '',
            "serial": r.get('serial') or '',
            "pool1": r.get('pool1') or '',
            "worker1": r.get('worker1') or '',
            "pass1": r.get('pass1') or '',
            "pool2": r.get('pool2') or '',
            "worker2": r.get('worker2') or '',
            "pass2": r.get('pass2') or '',
            "pool3": r.get('pool3') or '',
            "worker3": r.get('worker3') or '',
            "pass3": r.get('pass3') or '',
            "ultima_act": str(r.get('ultima_act') or '')
        })
    return jsonify({"ok": True, "count": len(mineros), "mineros": mineros}), 200

@agente_bp.route('/api/agente/comando', methods=['POST'])
def api_agente_comando():
    """Ejecuta o encola comandos (restart, sleep, normal, guardar_pools) desde la App Android o web."""
    data = request.get_json(silent=True) or {}
    api_k = (request.headers.get('X-API-KEY') or data.get('api_key') or request.args.get('api_key') or '').strip()
    cmd_raw = (data.get('comando') or data.get('accion') or '').strip()
    ip_raw = (data.get('ip') or 'all').strip()

    if not cmd_raw:
        return jsonify({"ok": False, "msg": "Comando no especificado"}), 400

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    owner = None
    es_tecnico_req = False
    if api_k:
        cur.execute("SELECT username, rol, parent_owner, suspendido FROM usuarios WHERE api_key=%s LIMIT 1", (api_k,))
        u = cur.fetchone()
        if u and a_int_seguro(u.get('suspendido'), 0) != 1:
            if str(u.get('rol') or 'owner').lower() == 'tecnico' and u.get('parent_owner'):
                owner = u['parent_owner']
                es_tecnico_req = True
            else:
                owner = u['username']

    if not owner and session.get('usuario'):
        from rutas_panel import _validar_origen_csrf
        if not _validar_origen_csrf():
            return jsonify({"ok": False, "msg": "Origen no permitido (CSRF)"}), 403
        owner = session.get('usuario')
        es_tecnico_req = (str(session.get('rol') or 'owner').lower() == 'tecnico')

    if not owner:
        return jsonify({"ok": False, "msg": "Autenticación requerida (sesión o API Key válida)"}), 401

    cmd_str = cmd_raw
    if cmd_raw in ['restart', 'reboot']:
        cmd_str = 'restart'
    elif cmd_raw in ['sleep', 'dormir', 'reposo']:
        cmd_str = 'sleep'
    elif cmd_raw in ['normal', 'wake', 'reanudar']:
        cmd_str = 'normal'
    elif cmd_raw in ['blink', 'blink_on', 'blink_off', 'scan', 'scan_now', 'get_log', 'clog', 'hlog', 'dlog']:
        cmd_str = cmd_raw
    elif cmd_raw in ['profile|low', 'profile|normal', 'profile_low', 'profile_normal']:
        cmd_str = cmd_raw.replace('_', '|')
    elif cmd_raw in ['delete', 'eliminar', 'quitar']:
        if es_tecnico_req:
            return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
        if ip_raw == 'all':
            cur.execute("SELECT ip, farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (owner,))
            for r_del in (cur.fetchall() or []):
                _marcar_minero_excluido(cur, owner, r_del.get('ip'), r_del.get('farm_id') or '', r_del.get('mac') or '')
            cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (owner,))
        else:
            cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_raw))
            filas_del = cur.fetchall() or []
            if filas_del:
                for r_del in filas_del:
                    _marcar_minero_excluido(cur, owner, ip_raw, r_del.get('farm_id') or '', r_del.get('mac') or '')
            else:
                _marcar_minero_excluido(cur, owner, ip_raw, '', '')
            cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_raw))
            cur.execute("DELETE FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_raw))
        return jsonify({"ok": True, "msg": f"Minero {ip_raw} quitado correctamente", "enviados": 1}), 200
    elif cmd_raw.startswith('guardar_pools|'):
        if es_tecnico_req:
            return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
        cmd_str = cmd_raw
    elif 'pools' in data and isinstance(data['pools'], list):
        if es_tecnico_req:
            return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
        pools = data['pools']
        u1 = str(pools[0].get('url', '') if len(pools) > 0 else '').replace('|', '').strip()
        w1 = str(pools[0].get('user', '') if len(pools) > 0 else '').replace('|', '').strip()
        p1 = str(pools[0].get('pass', '123') if len(pools) > 0 else '123').replace('|', '').strip()
        u2 = str(pools[1].get('url', '') if len(pools) > 1 else '').replace('|', '').strip()
        w2 = str(pools[1].get('user', '') if len(pools) > 1 else '').replace('|', '').strip()
        p2 = str(pools[1].get('pass', '123') if len(pools) > 1 else '123').replace('|', '').strip()
        u3 = str(pools[2].get('url', '') if len(pools) > 2 else '').replace('|', '').strip()
        w3 = str(pools[2].get('user', '') if len(pools) > 2 else '').replace('|', '').strip()
        p3 = str(pools[2].get('pass', '123') if len(pools) > 2 else '123').replace('|', '').strip()
        cmd_str = f"guardar_pools|{u1}|{w1}|{p1}|{u2}|{w2}|{p2}|{u3}|{w3}|{p3}"
    else:
        return jsonify({"ok": False, "msg": "Comando no permitido"}), 400

    if cmd_str.startswith('guardar_pools|'):
        partes = cmd_str.split('|')
        if len(partes) >= 10:
            u1, w1, p1 = partes[1], partes[2], partes[3]
            u2, w2, p2 = partes[4], partes[5], partes[6]
            u3, w3, p3 = partes[7], partes[8], partes[9]
            try:
                if ip_raw == 'all':
                    cur.execute(
                        "UPDATE mineros_activos SET pool1=%s, worker1=%s, pass1=%s, pool2=%s, worker2=%s, pass2=%s, pool3=%s, worker3=%s, pass3=%s WHERE LOWER(owner)=LOWER(%s)",
                        (u1, w1, p1, u2, w2, p2, u3, w3, p3, owner)
                    )
                else:
                    cur.execute(
                        "UPDATE mineros_activos SET pool1=%s, worker1=%s, pass1=%s, pool2=%s, worker2=%s, pass2=%s, pool3=%s, worker3=%s, pass3=%s WHERE LOWER(owner)=LOWER(%s) AND ip=%s",
                        (u1, w1, p1, u2, w2, p2, u3, w3, p3, owner, ip_raw)
                    )
            except Exception:
                pass

    req_ag_cmd = str(data.get('agent_id') or '').strip()
    req_fid_cmd = str(data.get('farm_id') or '').strip()
    if ip_raw == 'all':
        if req_fid_cmd:
            cur.execute("SELECT ip, agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, req_fid_cmd))
        else:
            cur.execute("SELECT ip, agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (owner,))
        filas = cur.fetchall() or []
    else:
        if req_ag_cmd:
            cur.execute("SELECT ip, agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s", (owner, ip_raw, req_ag_cmd))
            filas = cur.fetchall() or []
        elif req_fid_cmd:
            cur.execute("SELECT ip, agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s", (owner, ip_raw, req_fid_cmd))
            filas = cur.fetchall() or []
        else:
            cur.execute("SELECT ip, agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_raw))
            filas = cur.fetchall() or []
        if not filas:
            filas = [{'ip': ip_raw, 'agent_id': req_ag_cmd or 'default'}]

    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    enviados = 0
    for r_m in filas:
        m_ip = r_m['ip']
        ag_id = str(r_m.get('agent_id') or 'default').strip()
        ok_ws = enviar_orden_tunel(owner, m_ip, cmd_str, agent_id=ag_id)
        estado = 'enviado' if ok_ws else 'pendiente'
        cur.execute(
            "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, %s, %s, %s)",
            (owner, ag_id, m_ip, cmd_str, estado, ahora)
        )
        enviados += 1

    cmd_lower = cmd_str.lower()
    tipo_ev = 'CMD_RESTART' if 'restart' in cmd_lower else ('CMD_SLEEP' if 'sleep' in cmd_lower else ('CMD_NORMAL' if 'normal' in cmd_lower else ('CMD_POOLS' if 'guardar_pools' in cmd_lower else None)))
    if tipo_ev:
        try:
            msg_ev = f"Comando [{cmd_str.split('|')[0]}] enviado a {enviados} minero(s)"
            cur.execute(
                "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, %s, %s, %s)",
                (owner, ip_raw, tipo_ev, msg_ev, ahora)
            )
        except Exception:
            pass

    return jsonify({"ok": True, "enviados": enviados, "comando": cmd_str.split('|')[0], "msg": f"Orden enviada a {enviados} minero(s)"}), 200

@agente_bp.route('/api/agente/login', methods=['POST'])
def api_agente_login():
    cf = request.headers.get('CF-Connecting-IP', '')
    xff = request.headers.get('X-Forwarded-For', '')
    ip_cli = cf.strip() if cf else (xff.split(',')[0].strip() if xff else (request.remote_addr or 'unknown'))
    if _verificar_rate_limit_agente(f"ag_login:{ip_cli}", max_intentos=10, ventana_seg=300):
        return jsonify({"ok": False, "msg": "Demasiados intentos. Espera 5 minutos."}), 429

    data = request.get_json(silent=True) or {}
    u = (data.get('username') or '').strip()
    p = data.get('password') or ''
    if not u or not p:
        return jsonify({"ok": False, "msg": "Usuario y contraseña requeridos"}), 400

    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) OR (email != '' AND LOWER(email)=LOWER(%s))", (u, u))
    usr = cur.fetchone()
    if not usr or not verificar_password(usr.get('password'), p):
        return jsonify({"ok": False, "msg": "Credenciales incorrectas"}), 401
    if a_int_seguro(usr.get('suspendido'), 0) == 1:
        return jsonify({"ok": False, "msg": "Cuenta suspendida. Contacta soporte."}), 403

    if data.get('support_2fa') and a_int_seguro(usr.get('totp_activo'), 0) == 1 and str(usr.get('totp_secret') or '').strip():
        codigo_2fa = str(data.get('codigo_2fa') or '').strip()
        if not codigo_2fa:
            return jsonify({
                "ok": False,
                "requires_2fa": True,
                "username": usr['username'],
                "msg": "Ingresa el código de 6 dígitos de tu app 2FA."
            }), 200
        if not verificar_totp(usr.get('totp_secret'), codigo_2fa):
            return jsonify({
                "ok": False,
                "requires_2fa": True,
                "username": usr['username'],
                "msg": "Código 2FA incorrecto. Revisa la hora de tu dispositivo."
            }), 401

    ahora_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("UPDATE usuarios SET ultima_conexion=%s WHERE id=%s", (ahora_str, usr['id']))

    api_k = usr.get('api_key')
    if not api_k:
        api_k = generar_api_key()
        cur.execute("UPDATE usuarios SET api_key=%s WHERE id=%s", (api_k, usr['id']))

    return jsonify({
        "ok": True,
        "username": usr['username'],
        "api_key": api_k,
        "subnet": usr.get('subnet') or '192.168.0',
        "miner_user": usr.get('miner_user') or 'root',
        "miner_pass": usr.get('miner_pass') or ''
    }), 200

@agente_bp.route('/api/app/red_publica', methods=['GET'])
def api_app_red_publica():
    """Datos públicos de red Bitcoin para calculadora y vista previa antes de iniciar sesión."""
    try:
        datos = obtener_datos_red() or {}
        return jsonify({"ok": True, "red": datos}), 200
    except Exception:
        return jsonify({"ok": False, "red": {}}), 200

@agente_bp.route('/api/agente/version')
def api_agente_version():
    try:
        with open('agente.py', 'r', encoding='utf-8') as f:
            version_hash = hashlib.sha256(f.read().encode('utf-8')).hexdigest()[:12]
        return jsonify({"version": version_hash}), 200
    except:
        return jsonify({"version": "error"}), 500

@agente_bp.route('/api/agente/descargar_update')
def api_agente_update():
    api_k = (request.args.get('api_key') or '').strip()
    sub = (request.args.get('subnet') or '192.168.0').strip()
    if not api_k or api_k == "TU_API_KEY_AQUI":
        return "API Key requerida", 401

    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_columnas_cred_asic(cur)
    cur.execute("SELECT username, subnet FROM usuarios WHERE api_key=%s", (api_k,))
    u = cur.fetchone()
    if not u:
        return "API Key invalida", 401

    sub_final = u.get('subnet') or sub
    try:
        codigo, _ = obtener_codigo_agente_configurado(api_k, sub_final)
        return Response(codigo, mimetype="text/x-python")
    except:
        return "Error leyendo agente", 500

@agente_bp.route('/instalar_pi')
@agente_bp.route('/instalar.sh')
@agente_bp.route('/install.sh')
def script_instalador_pi():
    api_k = (request.args.get('key') or request.args.get('api_key') or '').strip()
    if not api_k and 'usuario' in session:
        usr_actual = session.get('usuario')
        try:
            con = get_db()
            cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("SELECT api_key FROM usuarios WHERE username=%s", (usr_actual,))
            row = cur.fetchone()
            if row and row.get('api_key'):
                api_k = row.get('api_key')
        except Exception:
            pass

    base_url = request.url_root.rstrip('/')
    if base_url.startswith('http://') and not ('localhost' in base_url or '127.0.0.1' in base_url):
        base_url = 'https://' + base_url[7:]

    script_sh = f"""#!/bin/bash
# ====================================================================
#   ⛏️  EL MINERO GRIS - INSTALADOR OFICIAL PARA RASPBERRY PI Y LINUX
# ====================================================================
#   Monitoreo y control 24/7 sin abrir puertos ni configurar VPNs.
# ====================================================================

set -e

VERDE='\\033[0;32m'
AZUL='\\033[0;34m'
AMARILLO='\\033[1;33m'
ROJO='\\033[0;31m'
NC='\\033[0m'

echo ""
echo -e "${{AZUL}}==========================================================${{NC}}"
echo -e "${{VERDE}}   ⛏️   EL MINERO GRIS - AGENTE RASPBERRY PI / LINUX 24/7  ${{NC}}"
echo -e "${{AZUL}}==========================================================${{NC}}"
echo ""

if [ "$EUID" -ne 0 ]; then
    SUDO="sudo"
else
    SUDO=""
fi

API_KEY="{api_k}"
if [ -z "$API_KEY" ] || [ "$API_KEY" = "TU_API_KEY_AQUI" ]; then
    echo -e "${{AMARILLO}}🔑 No se detectó API Key en el comando.${{NC}}"
    read -p "👉 Ingresa tu API Key de El Minero Gris: " API_KEY
    API_KEY=$(echo "$API_KEY" | tr -d '[:space:]')
fi

if [ -z "$API_KEY" ]; then
    echo -e "${{ROJO}}❌ Error: Se requiere una API Key para conectar con tu cuenta.${{NC}}"
    echo "Puedes verla ingresando en tu panel: {base_url}/resumen"
    exit 1
fi

echo -e "[1/4] 📦 Instalando dependencias necesarias (Python 3, requests, curl)..."
$SUDO apt-get update -y >/dev/null 2>&1 || true
$SUDO apt-get install -y python3 python3-requests curl >/dev/null 2>&1 || {{
    $SUDO apt-get install -y python3 python3-pip curl >/dev/null 2>&1 || true
    python3 -m pip install requests --break-system-packages >/dev/null 2>&1 || python3 -m pip install requests >/dev/null 2>&1 || true
}}

PYTHON_BIN=$(which python3 || echo "/usr/bin/python3")

echo -e "[2/4] 📥 Descargando agente configurado para tu cuenta..."
INSTALL_DIR="/opt/elminerogris"
$SUDO mkdir -p "$INSTALL_DIR"

$SUDO curl -sSL "{base_url}/api/agente/descargar_update?api_key=$API_KEY" -o "$INSTALL_DIR/agente.py"

if [ ! -s "$INSTALL_DIR/agente.py" ]; then
    echo -e "${{ROJO}}❌ Error al descargar el agente. Verifica tu conexión a internet o tu API Key.${{NC}}"
    exit 1
fi

echo -e "[3/4] ⚙️  Configurando servicio automático 24/7 (systemd)..."
cat << EOF | $SUDO tee /etc/systemd/system/elminerogris.service > /dev/null
[Unit]
Description=El Minero Gris - Agente de Mineria 24/7
After=network.target network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=$INSTALL_DIR
ExecStart=$PYTHON_BIN $INSTALL_DIR/agente.py
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=multi-user.target
EOF

echo -e "[4/4] 🚀 Iniciando servicio El Minero Gris..."
$SUDO systemctl daemon-reload
$SUDO systemctl enable elminerogris.service
$SUDO systemctl restart elminerogris.service

echo ""
echo -e "${{VERDE}}==========================================================${{NC}}"
echo -e "${{VERDE}}  ✅ ¡INSTALACIÓN COMPLETADA CON ÉXITO!${{NC}}"
echo -e "${{VERDE}}==========================================================${{NC}}"
echo -e "  • Tu Raspberry Pi ya está buscando mineros en tu red local."
echo -e "  • El agente corre 24/7 en segundo plano."
echo -e "  • Si la Raspberry Pi se reinicia o se corta la luz, arrancará sola."
echo ""
echo -e "  Comandos útiles de mantenimiento:"
echo -e "    ${{AZUL}}Ver estado:${{NC}}   sudo systemctl status elminerogris"
echo -e "    ${{AZUL}}Ver en vivo:${{NC}}  sudo journalctl -u elminerogris -f"
echo -e "    ${{AZUL}}Reiniciar:${{NC}}    sudo systemctl restart elminerogris"
echo ""
echo -e "  👉 ${{VERDE}}Entra a tu panel para ver tus mineros aparecer en vivo:${{NC}}"
echo -e "     ${{AZUL}}{base_url}/resumen${{NC}}"
echo -e "${{VERDE}}==========================================================${{NC}}"
echo ""
"""
    return Response(script_sh, mimetype="text/x-shellscript")

@agente_bp.route('/descargar_agente')
@login_required
def descargar_agente():
    usr_actual = session.get('usuario', 'Admin')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_columnas_cred_asic(cur)
    cur.execute("SELECT api_key, subnet FROM usuarios WHERE username=%s", (usr_actual,))
    u = cur.fetchone() or {}
    api_k = u.get('api_key') or generar_api_key()
    sub = u.get('subnet') or '192.168.0'

    try:
        codigo_agente, _ = obtener_codigo_agente_configurado(api_k, sub)
        bat_script = f"""@echo off
title El Minero Gris - Agente Local ({usr_actual})
cd /d "%~dp0"
set EMG_MANAGED=1

echo ==================================================
echo   EL MINERO GRIS - INSTALADOR Y MONITOR 24/7
echo ==================================================

python --version >nul 2>&1
if errorlevel 1 (
    echo [!] Python no encontrado. Intentando instalar automaticamente...
    winget install -e --id Python.Python.3.11 --silent --accept-package-agreements --accept-source-agreements
    echo [!] Si termino de instalar, cierra esta ventana y abre START_AGENT.bat de nuevo.
    pause
    exit /b
)

echo [*] Verificando librerias necesarias...
python -m pip install --quiet --upgrade requests

:: Crear acceso directo en Inicio de Windows para arrancar solo al encender la PC
set "STARTUP_LNK=%APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\Startup\\ElMineroGris_Agente.lnk"
if not exist "%STARTUP_LNK%" (
    echo [*] Configurando arranque automatico con Windows...
    powershell -NoProfile -Command "$s=(New-Object -COM WScript.Shell).CreateShortcut('%STARTUP_LNK%');$s.TargetPath='%~f0';$s.WorkingDirectory='%~dp0';$s.Save()"
)

:LOOP
echo.
echo [OK] Iniciando Agente Universal El Minero Gris...
python agente.py
echo [!] El agente se reiniciara en 4 segundos (actualizacion o reconexion)...
timeout /t 4 /nobreak >nul
goto LOOP
"""
        mem_zip = io.BytesIO()
        with zipfile.ZipFile(mem_zip, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr('agente.py', codigo_agente)
            zf.writestr('START_AGENT.bat', bat_script.replace('\n', '\r\n'))
        mem_zip.seek(0)
        return Response(
            mem_zip.getvalue(),
            mimetype="application/zip",
            headers={"Content-Disposition": f"attachment;filename=ElMineroGris_Agente_{usr_actual}.zip"}
        )
    except Exception as e:
        print(f"Error generando zip agente: {e}")
        return redirect('/ajustes')

@agente_bp.route('/api/recibir_logs', methods=['POST'])
def recibir_logs():
    data = request.get_json(silent=True)
    if not data or 'ip' not in data or 'log' not in data:
        return jsonify({"status": "error", "msg": "Datos incompletos"}), 400
    api_key_recibida = str(data.get('api_key') or '').strip()
    if not api_key_recibida or api_key_recibida == "TU_API_KEY_AQUI":
        return jsonify({"status": "error", "msg": "API Key requerida"}), 401

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT username FROM usuarios WHERE api_key=%s", (api_key_recibida,))
    u_row = cur.fetchone()
    if not u_row:
        return jsonify({"status": "error", "msg": "API Key inválida"}), 401

    cur.execute(
        "INSERT INTO logs_mineros (owner, ip, contenido, fecha) VALUES (%s, %s, %s, %s) ON CONFLICT(owner, ip) DO UPDATE SET contenido=EXCLUDED.contenido, fecha=EXCLUDED.fecha",
        (u_row['username'], data['ip'], data['log'], datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"))
    )
    return "OK", 200

@agente_bp.route('/api/granjas/zerotouch', methods=['POST'])
@login_required
def api_guardar_zerotouch():
    owner = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    farm_id = str(data.get('farm_id') or '').strip()
    if not farm_id:
        return jsonify({"status": "error", "msg": "farm_id requerido"}), 400

    zt_activo = 1 if a_int_seguro(data.get('zt_activo'), 0) == 1 else 0
    zt_pool1 = str(data.get('zt_pool1') or '').strip()
    zt_worker_prefix = str(data.get('zt_worker_prefix') or '').strip()
    zt_pass1 = str(data.get('zt_pass1') or '123').strip()
    zt_pool2 = str(data.get('zt_pool2') or '').strip()
    zt_pool3 = str(data.get('zt_pool3') or '').strip()

    con = get_db(); con.autocommit = True; cur = con.cursor()
    cur.execute("""
        UPDATE granjas_sedes
        SET zt_activo=%s, zt_pool1=%s, zt_worker_prefix=%s, zt_pass1=%s, zt_pool2=%s, zt_pool3=%s
        WHERE owner=%s AND farm_id=%s
    """, (zt_activo, zt_pool1, zt_worker_prefix, zt_pass1, zt_pool2, zt_pool3, owner, farm_id))
    return jsonify({"status": "ok", "zt_activo": zt_activo})

@agente_bp.route('/api/mineros/cambiar_clave_masiva', methods=['POST'])
@login_required
def api_cambiar_clave_masiva():
    if str(session.get('rol') or 'owner').lower() == 'tecnico':
        return jsonify({"status": "error", "msg": "Permiso denegado para el rol Técnico."}), 403

    owner = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    ips = data.get('ips', [])
    old_pass = str(data.get('old_pass') or 'root').strip()
    new_pass = str(data.get('new_pass') or '').strip()

    if not ips or not isinstance(ips, list):
        return jsonify({"status": "error", "msg": "Selecciona al menos un minero"}), 400
    if len(new_pass) < 4 or '|' in new_pass:
        return jsonify({"status": "error", "msg": "La nueva contraseña debe tener al menos 4 caracteres y no usar '|'"}), 400

    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cmd_str = f"change_pass|{old_pass}|{new_pass}"
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    enviados = 0
    for ip in ips:
        ip_c = str(ip or '').strip()
        if not ip_c:
            continue
        cur.execute("SELECT agent_id FROM mineros_activos WHERE owner=%s AND ip=%s LIMIT 1", (owner, ip_c))
        row_ag = cur.fetchone()
        ag_id = str((row_ag or {}).get('agent_id') or 'default').strip()
        ok_ws = enviar_orden_tunel(owner, ip_c, cmd_str, agent_id=ag_id)
        estado = 'enviado' if ok_ws else 'pendiente'
        cur.execute(
            "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, %s, %s, %s)",
            (owner, ag_id, ip_c, cmd_str, estado, ahora)
        )
        enviados += 1

    cur.execute("UPDATE usuarios SET miner_pass=%s WHERE username=%s", (new_pass, owner))
    return jsonify({"status": "ok", "enviados": enviados})

@agente_bp.route('/api/recibir_datos', methods=['POST'])
def recibir_datos():
    global ultima_limpieza_bd, _col_app_ver_ok, _col_pub_ip_ok, _col_ag_desc_ok
    datos = request.get_json(silent=True)
    if not datos: return jsonify({"status": "error", "msg": "JSON invalido"}), 400

    api_key_recibida = str(datos.get('api_key') or '').strip()
    if not api_key_recibida or api_key_recibida == "TU_API_KEY_AQUI":
        return jsonify({"status": "error", "msg": "API Key requerida. Configura tu API Key en agente.py"}), 401

    agent_id = str(datos.get('agent_id') or 'default').strip()[:40] or 'default'

    cf = request.headers.get('CF-Connecting-IP', '')
    xff = request.headers.get('X-Forwarded-For', '')
    ip_publica_agente = cf.strip() if cf else (xff.split(',')[0].strip() if xff else (request.remote_addr or ''))
    geo_granja = obtener_ubicacion_ip_agente(ip_publica_agente)

    lat_agente = a_float_seguro(datos.get('lat') if datos.get('lat') is not None else datos.get('farm_lat'), 0.0)
    lon_agente = a_float_seguro(datos.get('lon') if datos.get('lon') is not None else datos.get('farm_lon'), 0.0)
    if (-90.0 <= lat_agente <= 90.0) and (-180.0 <= lon_agente <= 180.0) and (abs(lat_agente) > 0.001 or abs(lon_agente) > 0.001):
        f_lat = round(lat_agente, 6)
        f_lon = round(lon_agente, 6)
        f_source = str(datos.get('geo_source') or 'GPS Agente').strip()[:30]
    else:
        f_lat = geo_granja['lat']
        f_lon = geo_granja['lon']
        f_source = 'IP Pública'

    f_city = str(datos.get('ciudad') or geo_granja['ciudad'] or 'Santa Cruz de la Sierra').strip()
    f_country = str(datos.get('pais') or geo_granja.get('pais') or 'Bolivia').strip()

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    if not _col_app_ver_ok:
        try:
            cur.execute("ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS app_version TEXT DEFAULT ''")
            _col_app_ver_ok = True
        except Exception:
            pass
    if not _col_pub_ip_ok:
        try:
            cur.execute("ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS public_ip TEXT DEFAULT ''")
            _col_pub_ip_ok = True
        except Exception:
            pass
    if not _col_ag_desc_ok:
        try:
            cur.execute("ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS desconectado INTEGER DEFAULT 0")
            _col_ag_desc_ok = True
        except Exception:
            pass

    cur.execute("SELECT * FROM usuarios WHERE api_key=%s", (api_key_recibida,))
    u_cfg = cur.fetchone()
    if not u_cfg:
        return jsonify({"status": "error", "msg": "API Key inválida"}), 401
    if a_int_seguro(u_cfg.get('suspendido'), 0) == 1:
        return jsonify({"status": "error", "msg": "Cuenta suspendida"}), 403
    if str(u_cfg.get('rol') or 'owner').lower() == 'tecnico':
        return jsonify({"status": "error", "msg": "Las sub-cuentas Técnico no pueden vincular agentes"}), 403

    owner_user = u_cfg['username']
    es_pro, limite_efectivo, dias_plan_tel = evaluar_plan_usuario(cur, u_cfg)
    _wd_permitido_plan = False if dias_plan_tel == 0 else tiene_watchdog(u_cfg)
    _pro_av_plan = False if dias_plan_tel == 0 else tiene_pro_avanzado(u_cfg)

    excluidos_farm_ip = set()
    excluidos_global_ip = set()
    excluidos_mac = set()
    try:
        _asegurar_tabla_excluidos(cur)
        cur.execute("SELECT farm_id, ip, mac FROM mineros_excluidos WHERE LOWER(owner)=LOWER(%s)", (owner_user,))
        for ex_r in (cur.fetchall() or []):
            ex_ip = str(ex_r.get('ip') or '').strip()
            ex_fid = str(ex_r.get('farm_id') or '').strip()
            ex_mac = normalizar_mac(ex_r.get('mac'))
            if ex_ip:
                if ex_fid:
                    excluidos_farm_ip.add((ex_fid, ex_ip))
                else:
                    excluidos_global_ip.add(ex_ip)
            if ex_mac:
                excluidos_mac.add(ex_mac)
    except Exception as err_ex:
        print(f"Error cargando mineros_excluidos: {err_ex}")

    def _esta_excluido(ip_v, mac_v, fid_v, multi_agente=False):
        if mac_v and mac_v in excluidos_mac:
            return True
        if fid_v and (fid_v, ip_v) in excluidos_farm_ip:
            return True
        if ip_v in excluidos_global_ip and (not multi_agente or not fid_v):
            return True
        return False

    ahora_dt = datetime.utcnow()
    ahora = ahora_dt.strftime("%Y-%m-%d %H:%M:%S")
    ahora_minuto = ahora_dt.strftime("%Y-%m-%d %H:%M:00")
    ahora_ts = time.time()

    dev_info = datos.get('device') if isinstance(datos.get('device'), dict) else {}
    phone_info = datos.get('phone') if isinstance(datos.get('phone'), dict) else {}
    src_dev = dev_info if dev_info else phone_info

    dev_type = str(src_dev.get('device_type') or '').strip()
    run_mode = str(src_dev.get('run_mode') or '').strip()
    if not dev_type:
        dev_type = 'Celular' if (agent_id.startswith('AND-') or agent_id.startswith('TERMUX-')) else 'PC / Servidor'
    if not run_mode or 'apk' in run_mode.lower():
        run_mode = 'App Android' if (agent_id.startswith('AND-') or 'apk' in run_mode.lower()) else ('Termux' if agent_id.startswith('TERMUX-') else 'Python PC')

    dev_brand = str(src_dev.get('brand') or '').strip()[:40]
    dev_model = str(src_dev.get('model') or '').strip()[:80]
    dev_local_ip = str(src_dev.get('local_ip') or '').strip()[:45]
    dev_os = str(src_dev.get('os_info') or (f"Android {src_dev.get('android')}" if src_dev.get('android') else '')).strip()[:60]
    dev_app_ver = str(
        datos.get('app_version')
        or src_dev.get('app_version')
        or src_dev.get('version')
        or ''
    ).strip()[:30]
    batt_pct = a_int_seguro(src_dev.get('battery_pct'), -1)
    has_batt = 1 if (src_dev.get('has_battery') is True or batt_pct >= 0) else 0
    batt_charging = 1 if bool(src_dev.get('charging')) else 0
    batt_temp = a_float_seguro(src_dev.get('battery_temp_c'), 0.0)

    router_mac_raw = (
        datos.get('router_mac')
        or src_dev.get('router_mac')
        or src_dev.get('bssid')
        or ''
    )
    router_mac_norm = normalizar_mac(router_mac_raw)
    router_mac_fmt = formatear_mac(router_mac_norm)

    mineros_payload = datos.get('mineros', [])
    if not isinstance(mineros_payload, list):
        mineros_payload = []

    subred_detectada = ""
    gw_detectado = ""
    macs_payload = []
    for mp in mineros_payload:
        if not isinstance(mp, dict):
            continue
        ip_p = str(mp.get('ip') or '').strip()
        if '.' in ip_p and not subred_detectada:
            subred_detectada = ".".join(ip_p.split('.')[:3]) + ".x"
        gw_p = str(mp.get('gateway') or '').strip()
        if gw_p and gw_p != ip_p and not gw_detectado:
            gw_detectado = gw_p
        m_norm_p = normalizar_mac(mp.get('mac'))
        if m_norm_p:
            macs_payload.append(m_norm_p)

    if not subred_detectada and '.' in dev_local_ip:
        subred_detectada = ".".join(dev_local_ip.split('.')[:3]) + ".x"
    if not subred_detectada:
        subred_detectada = (u_cfg.get('subnet') or '192.168.0') + ".x"
    if not gw_detectado:
        gw_detectado = str(datos.get('gateway') or src_dev.get('gateway') or '').strip()
    if not gw_detectado:
        gw_detectado = subred_detectada.replace('.x', '.1') if subred_detectada.endswith('.x') else '192.168.0.1'

    farm_id_efectivo = None
    try:
        cur.execute("""
            SELECT g.farm_id, g.agent_id, g.router_mac, g.public_ip, g.subred, g.gateway, g.brand, g.model, g.local_ip, g.ultima_act,
                   (SELECT COUNT(*) FROM mineros_activos ma WHERE LOWER(ma.owner)=LOWER(g.owner) AND ma.farm_id=g.farm_id) AS cnt_mineros
            FROM granjas_sedes g
            WHERE LOWER(g.owner)=LOWER(%s)
            ORDER BY CASE WHEN EXISTS (
                SELECT 1 FROM mineros_activos ma WHERE LOWER(ma.owner)=LOWER(g.owner) AND ma.farm_id=g.farm_id
            ) THEN 0 ELSE 1 END, g.id ASC
        """, (owner_user,))
        sedes_owner = cur.fetchall() or []

        def _norm_sub(val):
            return str(val or '').strip().lower()

        def _norm_gw(val):
            return str(val or '').strip()

        def _norm_txt(val):
            return str(val or '').strip().lower()

        def _macs_mismo_router(rm1, rm2, same_pub=False, same_lan=False):
            if not rm1 or not rm2:
                return bool(same_lan and same_pub)
            if rm1 == rm2 or rm1[:10] == rm2[:10]:
                return True
            # En routers dual-band (2.4GHz / 5GHz) con misma IP pública y LAN suele coincidir el OUI o bloque base
            if same_lan and same_pub:
                return True
            return False

        # 1) Coincidencia exacta o mismo router_mac en la misma subred/gateway
        if router_mac_norm:
            for gs in sedes_owner:
                rm_gs = normalizar_mac(gs.get('router_mac'))
                if not rm_gs:
                    continue
                same_lan_gs = (_norm_sub(gs.get('subred')) == _norm_sub(subred_detectada) and _norm_gw(gs.get('gateway')) == _norm_gw(gw_detectado))
                same_pub_gs = bool(ip_publica_agente and gs.get('public_ip') and gs.get('public_ip') == ip_publica_agente)
                if rm_gs == router_mac_norm or (same_lan_gs and _macs_mismo_router(rm_gs, router_mac_norm, same_pub=same_pub_gs, same_lan=True)):
                    farm_id_efectivo = str(gs['farm_id']).strip()
                    break

        # 2) Coincidencia por IP pública + misma subred y gateway (tolerando variaciones BSSID 2.4/5GHz)
        if not farm_id_efectivo and ip_publica_agente and subred_detectada and gw_detectado:
            for gs in sedes_owner:
                if (
                    str(gs.get('public_ip') or '') == ip_publica_agente
                    and _norm_sub(gs.get('subred')) == _norm_sub(subred_detectada)
                    and _norm_gw(gs.get('gateway')) == _norm_gw(gw_detectado)
                ):
                    rm_gs = normalizar_mac(gs.get('router_mac'))
                    if _macs_mismo_router(rm_gs, router_mac_norm, same_pub=True, same_lan=True):
                        farm_id_efectivo = str(gs['farm_id']).strip()
                        break

        # 3) Coincidencia por MACs de ASICs reportados actualmente
        if not farm_id_efectivo and macs_payload:
            cur.execute("""
                SELECT farm_id FROM mineros_activos
                WHERE LOWER(owner)=LOWER(%s) AND farm_id != '' AND UPPER(REPLACE(mac, ':', '')) = ANY(%s)
                LIMIT 1
            """, (owner_user, macs_payload))
            row_mm = cur.fetchone()
            if row_mm and row_mm.get('farm_id'):
                farm_id_efectivo = str(row_mm['farm_id']).strip()

        # 4) Mismo agente (farm_id=agent_id o agent_id=agent_id): NO dividir si mantiene misma subred/gateway
        if not farm_id_efectivo:
            for gs in sedes_owner:
                if str(gs.get('farm_id') or '') == agent_id or str(gs.get('agent_id') or '') == agent_id:
                    cand_fid_ag = str(gs['farm_id']).strip()
                    prev_rm_norm = normalizar_mac(gs.get('router_mac'))
                    lan_distinta = (
                        _norm_sub(gs.get('subred')) != _norm_sub(subred_detectada)
                        or _norm_gw(gs.get('gateway')) != _norm_gw(gw_detectado)
                    )
                    pub_misma = bool(ip_publica_agente and gs.get('public_ip') and gs.get('public_ip') == ip_publica_agente)
                    conflicto_rtr = bool(
                        prev_rm_norm and router_mac_norm
                        and not _macs_mismo_router(prev_rm_norm, router_mac_norm, same_pub=pub_misma, same_lan=(not lan_distinta))
                    )
                    conflicto_red_con_asics = False
                    if not conflicto_rtr and lan_distinta and a_int_seguro(gs.get('cnt_mineros'), 0) > 0:
                        conflicto_red_con_asics = True
                    if not conflicto_rtr and not conflicto_red_con_asics:
                        farm_id_efectivo = cand_fid_ag
                        break

        # 4b) Recuperación tras reinstalación/cambio de agent_id en el MISMO teléfono y MISMA subred/gateway
        if not farm_id_efectivo and dev_model and subred_detectada and gw_detectado:
            for gs in sedes_owner:
                if _norm_sub(gs.get('subred')) != _norm_sub(subred_detectada) or _norm_gw(gs.get('gateway')) != _norm_gw(gw_detectado):
                    continue
                same_hw_dev = (
                    _norm_txt(gs.get('model')) == _norm_txt(dev_model)
                    and (not dev_brand or not gs.get('brand') or _norm_txt(gs.get('brand')) == _norm_txt(dev_brand))
                )
                if not same_hw_dev:
                    continue
                prev_rm_norm = normalizar_mac(gs.get('router_mac'))
                pub_misma = bool(ip_publica_agente and gs.get('public_ip') and gs.get('public_ip') == ip_publica_agente)
                rtr_ok_4b = _macs_mismo_router(prev_rm_norm, router_mac_norm, same_pub=pub_misma, same_lan=True) if (prev_rm_norm or router_mac_norm) else pub_misma
                if not rtr_ok_4b:
                    continue
                gs_ag = str(gs.get('agent_id') or '').strip()
                ag_reciente_otro = bool(
                    gs_ag and gs_ag != agent_id
                    and calcular_segundos_desconectado(gs.get('ultima_act')) < 180
                    and dev_local_ip and gs.get('local_ip') and str(gs.get('local_ip')).strip() != dev_local_ip
                )
                if not ag_reciente_otro:
                    farm_id_efectivo = str(gs['farm_id']).strip()
                    break

        if not farm_id_efectivo:
            if router_mac_norm:
                farm_id_efectivo = f"RTR-{router_mac_norm[-6:]}"
            else:
                existe_fid_ag = any(str(gs.get('farm_id') or '') == agent_id for gs in sedes_owner)
                farm_id_efectivo = f"SEDE-{uuid.uuid4().hex[:8].upper()}" if existe_fid_ag else agent_id
    except Exception as err_rtr:
        print(f"Error resolviendo granja ({agent_id}): {err_rtr}")
        farm_id_efectivo = agent_id

    prefijo_granja = str(datos.get('prefijo_granja') or 'Granja').strip()
    nombre_defecto_granja = _siguiente_nombre_granja(cur, owner_user, prefijo=prefijo_granja)
    tarifa_defecto = a_float_seguro(u_cfg.get('tarifa_kwh'), 0.06)

    try:
        cur.execute("""
            INSERT INTO granjas_sedes (
                owner, farm_id, agent_id, nombre, ciudad, subred, gateway, router_mac, public_ip, cap_kw, tarifa_kwh,
                device_type, run_mode, brand, model, local_ip, has_battery, battery_pct, charging,
                battery_temp_c, os_info, app_version, ultima_act
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 50.0, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (owner, farm_id) DO UPDATE SET
                agent_id=EXCLUDED.agent_id,
                ciudad=CASE WHEN granjas_sedes.ciudad IS NULL OR granjas_sedes.ciudad='' THEN EXCLUDED.ciudad ELSE granjas_sedes.ciudad END,
                subred=EXCLUDED.subred,
                gateway=CASE WHEN EXCLUDED.gateway != '' THEN EXCLUDED.gateway ELSE granjas_sedes.gateway END,
                router_mac=CASE WHEN EXCLUDED.router_mac != '' THEN EXCLUDED.router_mac ELSE granjas_sedes.router_mac END,
                public_ip=CASE WHEN EXCLUDED.public_ip != '' THEN EXCLUDED.public_ip ELSE granjas_sedes.public_ip END,
                device_type=EXCLUDED.device_type,
                run_mode=EXCLUDED.run_mode,
                brand=CASE WHEN EXCLUDED.brand != '' THEN EXCLUDED.brand ELSE granjas_sedes.brand END,
                model=CASE WHEN EXCLUDED.model != '' THEN EXCLUDED.model ELSE granjas_sedes.model END,
                local_ip=CASE WHEN EXCLUDED.local_ip != '' THEN EXCLUDED.local_ip ELSE granjas_sedes.local_ip END,
                has_battery=CASE WHEN EXCLUDED.battery_pct >= 0 THEN EXCLUDED.has_battery ELSE CASE WHEN COALESCE(EXCLUDED.device_type, '') ILIKE '%%PC%%' THEN 0 ELSE granjas_sedes.has_battery END END,
                battery_pct=CASE WHEN EXCLUDED.battery_pct >= 0 THEN EXCLUDED.battery_pct ELSE CASE WHEN COALESCE(EXCLUDED.device_type, '') ILIKE '%%PC%%' THEN -1 ELSE granjas_sedes.battery_pct END END,
                charging=CASE WHEN EXCLUDED.battery_pct >= 0 THEN EXCLUDED.charging ELSE granjas_sedes.charging END,
                battery_temp_c=CASE WHEN EXCLUDED.battery_pct >= 0 AND EXCLUDED.battery_temp_c > 0 THEN EXCLUDED.battery_temp_c ELSE granjas_sedes.battery_temp_c END,
                os_info=CASE WHEN EXCLUDED.os_info != '' THEN EXCLUDED.os_info ELSE granjas_sedes.os_info END,
                app_version=CASE WHEN EXCLUDED.app_version != '' THEN EXCLUDED.app_version ELSE granjas_sedes.app_version END,
                ultima_act=EXCLUDED.ultima_act
        """, (
            owner_user, farm_id_efectivo, agent_id, nombre_defecto_granja, f_city, subred_detectada, gw_detectado,
            router_mac_fmt, ip_publica_agente, tarifa_defecto, dev_type, run_mode, dev_brand, dev_model, dev_local_ip, has_batt,
            batt_pct, batt_charging, batt_temp, dev_os, dev_app_ver, ahora
        ))
    except Exception as err_gs:
        print(f"Error actualizando granjas_sedes ({farm_id_efectivo}): {err_gs}")

    ws_activo_ahora = tunel_esta_activo(owner_user, agent_id=agent_id, estricto=True)
    segs_desc_ws = segundos_desde_desconexion_ws(owner_user, agent_id)
    ignorar_revivir_ws = (not ws_activo_ahora) and (segs_desc_ws is not None) and (segs_desc_ws < 15.0)
    desconectado_val = 1 if ignorar_revivir_ws else 0
    if not ignorar_revivir_ws:
        limpiar_desconexion_ws(owner_user, agent_id)

    try:
        _asegurar_cols_agentes_telemetria(cur)
        cur.execute("""
            INSERT INTO agentes_conectados (
                owner, agent_id, farm_id, device_type, run_mode, brand, model, local_ip, subred, app_version,
                has_battery, battery_pct, charging, battery_temp_c, os_info, ultima_act, desconectado
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (owner, agent_id) DO UPDATE SET
                farm_id=EXCLUDED.farm_id,
                device_type=EXCLUDED.device_type,
                run_mode=EXCLUDED.run_mode,
                brand=CASE WHEN EXCLUDED.brand != '' THEN EXCLUDED.brand ELSE agentes_conectados.brand END,
                model=CASE WHEN EXCLUDED.model != '' THEN EXCLUDED.model ELSE agentes_conectados.model END,
                local_ip=CASE WHEN EXCLUDED.local_ip != '' THEN EXCLUDED.local_ip ELSE agentes_conectados.local_ip END,
                subred=CASE WHEN EXCLUDED.subred != '' THEN EXCLUDED.subred ELSE agentes_conectados.subred END,
                app_version=CASE WHEN EXCLUDED.app_version != '' THEN EXCLUDED.app_version ELSE agentes_conectados.app_version END,
                has_battery=CASE WHEN EXCLUDED.battery_pct >= 0 THEN EXCLUDED.has_battery ELSE CASE WHEN COALESCE(EXCLUDED.device_type, '') ILIKE '%%PC%%' THEN 0 ELSE agentes_conectados.has_battery END END,
                battery_pct=CASE WHEN EXCLUDED.battery_pct >= 0 THEN EXCLUDED.battery_pct ELSE CASE WHEN COALESCE(EXCLUDED.device_type, '') ILIKE '%%PC%%' THEN -1 ELSE agentes_conectados.battery_pct END END,
                charging=CASE WHEN EXCLUDED.battery_pct >= 0 THEN EXCLUDED.charging ELSE agentes_conectados.charging END,
                battery_temp_c=CASE WHEN EXCLUDED.battery_pct >= 0 AND EXCLUDED.battery_temp_c > 0 THEN EXCLUDED.battery_temp_c ELSE agentes_conectados.battery_temp_c END,
                os_info=CASE WHEN EXCLUDED.os_info != '' THEN EXCLUDED.os_info ELSE agentes_conectados.os_info END,
                ultima_act=EXCLUDED.ultima_act,
                desconectado=EXCLUDED.desconectado
        """, (
            owner_user, agent_id, farm_id_efectivo, dev_type, run_mode, dev_brand, dev_model,
            dev_local_ip, subred_detectada, dev_app_ver, has_batt, batt_pct, batt_charging, batt_temp, dev_os,
            ahora, desconectado_val
        ))
    except Exception as err_ag_reg:
        print(f"Error actualizando agentes_conectados ({agent_id}): {err_ag_reg}")

    # Si este agente se movió desde otra granja, desvincularlo de la granja anterior para que no aparezca conectado allá
    try:
        cur.execute(
            "SELECT farm_id FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND farm_id != %s",
            (owner_user, agent_id, farm_id_efectivo)
        )
        sedes_previas = cur.fetchall() or []
        for sp in sedes_previas:
            old_fid = str(sp.get('farm_id') or '').strip()
            if not old_fid:
                continue
            cur.execute("""
                SELECT agent_id, device_type, run_mode, brand, model, local_ip, app_version,
                       has_battery, battery_pct, charging, battery_temp_c, os_info, ultima_act
                FROM agentes_conectados
                WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND agent_id != %s
                ORDER BY ultima_act DESC
                LIMIT 1
            """, (owner_user, old_fid, agent_id))
            reempl = cur.fetchone()
            if reempl and reempl.get('agent_id'):
                new_ag_old_fid = str(reempl.get('agent_id') or '').strip()
                cur.execute("""
                    UPDATE granjas_sedes
                    SET agent_id=%s, device_type=%s, run_mode=%s, brand=%s, model=%s, local_ip=%s,
                        app_version=%s, has_battery=%s, battery_pct=%s, charging=%s, battery_temp_c=%s,
                        os_info=%s, ultima_act=%s
                    WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND agent_id=%s
                """, (
                    new_ag_old_fid,
                    reempl.get('device_type') or 'Desconocido',
                    reempl.get('run_mode') or 'Agente',
                    reempl.get('brand') or '',
                    reempl.get('model') or '',
                    reempl.get('local_ip') or '',
                    reempl.get('app_version') or '',
                    a_int_seguro(reempl.get('has_battery'), 0),
                    a_int_seguro(reempl.get('battery_pct'), -1),
                    a_int_seguro(reempl.get('charging'), 0),
                    a_float_seguro(reempl.get('battery_temp_c'), 0.0),
                    reempl.get('os_info') or '',
                    reempl.get('ultima_act') or '',
                    owner_user, old_fid, agent_id
                ))
                try:
                    cur.execute(
                        "UPDATE mineros_activos SET agent_id=%s WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND agent_id=%s",
                        (new_ag_old_fid, owner_user, old_fid, agent_id)
                    )
                except Exception:
                    pass
            else:
                cur.execute(
                    "UPDATE granjas_sedes SET agent_id='' WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND agent_id=%s",
                    (owner_user, old_fid, agent_id)
                )
    except Exception as err_mv:
        print(f"Error desvinculando agente de sede anterior ({agent_id}): {err_mv}")

    # Auto-fusionar sedes duplicadas vacías creadas accidentalmente por el mismo celular/LAN
    try:
        cur.execute("""
            SELECT farm_id, agent_id, brand, model, local_ip, subred, gateway, public_ip
            FROM granjas_sedes
            WHERE LOWER(owner)=LOWER(%s) AND farm_id != %s
        """, (owner_user, farm_id_efectivo))
        for g_dup in (cur.fetchall() or []):
            dup_fid = str(g_dup.get('farm_id') or '').strip()
            if not dup_fid:
                continue
            same_lan_dup = (
                str(g_dup.get('subred') or '').strip().lower() == str(subred_detectada or '').strip().lower()
                and str(g_dup.get('gateway') or '').strip() == str(gw_detectado or '').strip()
            )
            if not same_lan_dup:
                continue
            same_dev_dup = (
                str(g_dup.get('agent_id') or '').strip() == agent_id
                or (
                    str(g_dup.get('model') or '').strip() != ''
                    and dev_model
                    and str(g_dup.get('model') or '').strip().lower() == dev_model.strip().lower()
                    and (not dev_brand or not g_dup.get('brand') or str(g_dup.get('brand') or '').strip().lower() == dev_brand.strip().lower())
                    and (
                        (dev_local_ip and str(g_dup.get('local_ip') or '').strip() == dev_local_ip)
                        or (ip_publica_agente and str(g_dup.get('public_ip') or '').strip() == ip_publica_agente)
                        or not str(g_dup.get('agent_id') or '').strip()
                    )
                )
            )
            if not same_dev_dup:
                continue
            cur.execute("SELECT 1 FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s LIMIT 1", (owner_user, dup_fid))
            if cur.fetchone():
                continue
            cur.execute("SELECT 1 FROM racks_sedes WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s LIMIT 1", (owner_user, dup_fid))
            if cur.fetchone():
                continue
            cur.execute(
                "UPDATE mineros_descubiertos SET farm_id=%s WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s",
                (farm_id_efectivo, owner_user, dup_fid)
            )
            cur.execute(
                "UPDATE agentes_conectados SET farm_id=%s WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s",
                (farm_id_efectivo, owner_user, dup_fid)
            )
            cur.execute("DELETE FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner_user, dup_fid))
            print(f"🧹 [GRANJA_AUTO_FUSION] Eliminada sede duplicada vacía '{dup_fid}' -> '{farm_id_efectivo}' ({owner_user})")
    except Exception as err_dup:
        print(f"Error limpiando granja duplicada ({agent_id}): {err_dup}")

    cur.execute(
        "SELECT nombre, ciudad, zt_activo, zt_pool1, zt_worker_prefix, zt_pass1, zt_pool2, zt_pool3 FROM granjas_sedes WHERE owner=%s AND farm_id=%s LIMIT 1",
        (owner_user, farm_id_efectivo)
    )
    row_sede_info = cur.fetchone() or {}
    nombre_sede_act = str(row_sede_info.get('nombre') or farm_id_efectivo).strip() or farm_id_efectivo
    ciudad_sede_act = str(row_sede_info.get('ciudad') or f_city).strip() or f_city
    zt_cfg = row_sede_info
    zt_on = (a_int_seguro(zt_cfg.get('zt_activo'), 0) == 1) and bool(str(zt_cfg.get('zt_pool1') or '').strip())

    cur.execute("""
        SELECT agent_id, farm_id, ip, miner_uid, mac, serial, corte_activo, corte_temp, watchdog_activo,
               wd_fallo_desde, wd_motivo_fallo, wd_ultimo_reinicio, wd_reinicios_seguidos,
               wd_cuarentena, placas_normales, prot_sleep_desde, prot_motivo, estado,
               farm_lat, farm_lon, farm_city, gps_manual, ultima_act,
               asic_user, asic_pass,
               COALESCE(alerta_hr_disparada, 0) AS alerta_hr_disparada,
               COALESCE(alerta_temp_disparada, 0) AS alerta_temp_disparada
        FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)
    """, (owner_user,))
    rows_exist = deduplicar_mineros_activos(cur, owner_user, cur.fetchall(), limpiar_db=True)

    cur.execute("SELECT COUNT(DISTINCT farm_id) AS cnt FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s)", (owner_user,))
    _cnt_gr_row = cur.fetchone() or {}
    es_granja_unica = a_int_seguro(_cnt_gr_row.get('cnt'), 0) <= 1

    agentes_activos_set = {agent_id}
    try:
        cur.execute("SELECT agent_id, ultima_act, COALESCE(desconectado, 0) AS desconectado FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s)", (owner_user,))
        for ag_c in (cur.fetchall() or []):
            ag_cname = str(ag_c.get('agent_id') or '').strip()
            if ag_cname and a_int_seguro(ag_c.get('desconectado'), 0) == 0 and calcular_segundos_desconectado(ag_c.get('ultima_act')) < 900:
                agentes_activos_set.add(ag_cname)
    except Exception:
        pass
    for r_ex in rows_exist:
        r_ex_ag = str(r_ex.get('agent_id') or '').strip()
        if r_ex_ag and calcular_segundos_desconectado(r_ex.get('ultima_act')) < 900:
            agentes_activos_set.add(r_ex_ag)
    es_multi_agente = len(agentes_activos_set) > 1
    mineros_este_agente = sum(1 for r in rows_exist if str(r.get('agent_id') or 'default') == agent_id)

    # Prefetch de historial del minuto actual en 1 sola consulta (acelera cargas de 100-500+ ASICs)
    hist_minuto_map = {}
    try:
        cur.execute("""
            SELECT id, ip, agent_id, farm_id, hashrate, temp_max
            FROM historial_nube
            WHERE LOWER(owner)=LOWER(%s) AND fecha=%s
        """, (owner_user, ahora_minuto))
        for hr_row in (cur.fetchall() or []):
            h_ip = str(hr_row.get('ip') or '').strip()
            h_ag = str(hr_row.get('agent_id') or '').strip()
            h_fid = str(hr_row.get('farm_id') or '').strip()
            if h_ip:
                if h_ag:
                    hist_minuto_map[(h_ip, 'ag', h_ag)] = hr_row
                if h_fid:
                    hist_minuto_map[(h_ip, 'fid', h_fid)] = hr_row
                hist_minuto_map.setdefault((h_ip, 'any', ''), hr_row)
    except Exception:
        pass

    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (owner_user,))
    nombres_map = {r['ip']: str(r['nombre']).strip() for r in (cur.fetchall() or []) if r and r.get('nombre')}

    por_mac = {}
    por_sn = {}
    por_ip_agent = {}
    por_ip_solo = {}
    for row in rows_exist:
        r_mac = normalizar_mac(row.get('mac'))
        r_sn = normalizar_sn(row.get('serial'))
        r_ip = row['ip']
        r_ag = str(row.get('agent_id') or 'default')
        if r_mac:
            if r_mac not in por_mac or str(row.get('ultima_act') or '') > str(por_mac[r_mac].get('ultima_act') or ''):
                por_mac[r_mac] = row
        if r_sn:
            if r_sn not in por_sn or str(row.get('ultima_act') or '') > str(por_sn[r_sn].get('ultima_act') or ''):
                por_sn[r_sn] = row
        por_ip_agent[(r_ag, r_ip)] = row
        if r_ip not in por_ip_solo:
            por_ip_solo[r_ip] = row

    total_existentes = len(rows_exist)

    if owner_user.lower() == 'admin':
        if es_multi_agente and agent_id != 'default':
            cur.execute("""
                SELECT id, ip, comando FROM cola_comandos
                WHERE estado='pendiente'
                  AND (LOWER(owner)='admin' OR owner IS NULL)
                  AND agent_id=%s
            """, (agent_id,))
        else:
            cur.execute("""
                SELECT id, ip, comando FROM cola_comandos
                WHERE estado='pendiente'
                  AND (LOWER(owner)='admin' OR owner IS NULL)
                  AND (agent_id=%s OR agent_id='default' OR agent_id IS NULL)
            """, (agent_id,))
    else:
        if es_multi_agente and agent_id != 'default':
            cur.execute("""
                SELECT id, ip, comando FROM cola_comandos
                WHERE estado='pendiente'
                  AND LOWER(owner)=LOWER(%s)
                  AND agent_id=%s
            """, (owner_user, agent_id))
        else:
            cur.execute("""
                SELECT id, ip, comando FROM cola_comandos
                WHERE estado='pendiente'
                  AND LOWER(owner)=LOWER(%s)
                  AND (agent_id=%s OR agent_id='default' OR agent_id IS NULL)
            """, (owner_user, agent_id))
    pend = cur.fetchall()
    ordenes = [{"ip": c['ip'], "comando": c['comando']} for c in pend]
    for c in pend: cur.execute("UPDATE cola_comandos SET estado='enviado' WHERE id=%s", (c['id'],))

    if not pend:
        mineros_agente_cnt = sum(1 for r in rows_exist if str(r.get('agent_id') or 'default') == agent_id or str(r.get('farm_id') or '') == farm_id_efectivo)
        if mineros_agente_cnt == 0:
            hace_3m = (ahora_dt - timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("""
                SELECT id FROM cola_comandos 
                WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND comando IN ('scan', 'scan_now')
                  AND (estado='pendiente' OR fecha >= %s)
                LIMIT 1
            """, (owner_user, agent_id, hace_3m))
            if not cur.fetchone():
                cur.execute("""
                    INSERT INTO cola_comandos (owner, ip, comando, estado, agent_id, fecha)
                    VALUES (%s, '0.0.0.0', 'scan', 'enviado', %s, %s)
                """, (owner_user, agent_id, ahora))
                ordenes.append({"ip": "0.0.0.0", "comando": "scan"})

    umbral_t = a_int_seguro(u_cfg.get('umbral_temp'), 80)
    umbral_h = a_float_seguro(u_cfg.get('umbral_hr'), 50.0)
    alertas_on = bool(a_int_seguro(u_cfg.get('alertas_activas'), 0) == 1)
    tg_tok = (u_cfg.get('tg_token') or '')
    tg_cid = (u_cfg.get('tg_chat_id') or '')

    if has_batt == 1:
        try:
            nombre_dev = f"{dev_brand} {dev_model}".strip() or dev_type
            if 0 <= batt_pct < 20 and batt_charging == 0:
                if not alerta_en_enfriamiento(cur, owner_user, agent_id, 'CELULAR_BATERIA', 1800):
                    msg_bat = f"🔋 Batería baja en {nombre_dev} ({agent_id}): {batt_pct}% y NO está cargando."
                    cur.execute(
                        "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'CELULAR_BATERIA', %s, %s)",
                        (owner_user, agent_id, msg_bat, ahora)
                    )
                    if alertas_on:
                        enviar_telegram(
                            tg_tok, tg_cid,
                            f"🔋 <b>ALERTA: BATERÍA BAJA EN AGENTE ({dev_type.upper()})</b>\nSede: <b>{agent_id}</b> ({nombre_dev})\nBatería: <b>{batt_pct}%</b> (Desconectado del cargador)\nRevisa el cargador o posible corte de energía."
                        )

            if batt_temp >= 45.0:
                if not alerta_en_enfriamiento(cur, owner_user, agent_id, 'CELULAR_TEMP', 1800):
                    msg_pt = f"🌡️ Sobrecalentamiento en {nombre_dev} ({agent_id}): batería a {batt_temp:.1f}°C ({batt_pct}%)."
                    cur.execute(
                        "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'CELULAR_TEMP', %s, %s)",
                        (owner_user, agent_id, msg_pt, ahora)
                    )
                    if alertas_on:
                        enviar_telegram(
                            tg_tok, tg_cid,
                            f"🌡️ <b>ALERTA: DISPOSITIVO AGENTE SOBRECALENTADO</b>\nSede: <b>{agent_id}</b> ({nombre_dev})\nTemperatura batería: <b>{batt_temp:.1f}°C</b>\nBatería: {batt_pct}% ({'Cargando' if batt_charging else 'Sin cargar'})"
                        )
        except Exception as err_ph:
            print(f"Error procesando telemetría agente {agent_id}: {err_ph}")

    wd_activo = _wd_permitido_plan and bool(a_int_seguro(u_cfg.get('wd_activo'), 0) == 1)
    wd_alcance = (u_cfg.get('wd_alcance') or 'all')
    try: wd_granjas_list = json.loads((u_cfg.get('wd_granjas') or '[]'))
    except: wd_granjas_list = []
    try: wd_mineros_list = json.loads((u_cfg.get('wd_mineros') or '[]'))
    except: wd_mineros_list = []

    wd_zero_hr = bool(a_int_seguro(u_cfg.get('wd_zero_hr'), 0) == 1)
    wd_cold_on = bool(a_int_seguro(u_cfg.get('wd_cold_on'), 0) == 1)
    wd_cold_temp = a_int_seguro(u_cfg.get('wd_cold_temp'), 31)
    wd_amb_cold_on = bool(a_int_seguro(u_cfg.get('wd_amb_cold_on'), 0) == 1)
    wd_amb_cold_temp = a_int_seguro(u_cfg.get('wd_amb_cold_temp'), 18)
    wd_dead_board = bool(a_int_seguro(u_cfg.get('wd_dead_board'), 0) == 1)
    wd_gracia_seg = max(60, a_int_seguro(u_cfg.get('wd_gracia_min'), 5) * 60)
    wd_cooldown_seg = max(300, a_int_seguro(u_cfg.get('wd_cooldown_min'), 30) * 60)
    wd_cuarentena_on = bool(a_int_seguro(u_cfg.get('wd_cuarentena_on'), 0) == 1)
    wd_max_reinicios = max(1, a_int_seguro(u_cfg.get('wd_max_reinicios'), 3))

    prot_activo = _pro_av_plan and bool(a_int_seguro(u_cfg.get('prot_activo'), 0) == 1)
    prot_temp_on = bool(a_int_seguro(u_cfg.get('prot_temp_on'), 0) == 1)
    prot_temp_val = a_int_seguro(u_cfg.get('prot_temp_val'), 85)
    prot_temp_accion = (u_cfg.get('prot_temp_accion') or 'sleep')
    prot_clima_on = bool(a_int_seguro(u_cfg.get('prot_clima_on'), 0) == 1)
    prot_clima_val = a_int_seguro(u_cfg.get('prot_clima_val'), 38)
    prot_clima_accion = (u_cfg.get('prot_clima_accion') or 'sleep')
    prot_net_on = bool(a_int_seguro(u_cfg.get('prot_net_on'), 0) == 1)
    prot_net_rej_pct = a_float_seguro(u_cfg.get('prot_net_rej_pct'), 5.0)
    prot_net_accion = (u_cfg.get('prot_net_accion') or 'sleep')
    prot_fan_on = bool(a_int_seguro(u_cfg.get('prot_fan_on'), 0) == 1)
    prot_fan_accion = (u_cfg.get('prot_fan_accion') or 'sleep')
    prot_wakeup_on = bool(a_int_seguro(u_cfg.get('prot_wakeup_on'), 0) == 1)
    prot_wakeup_seg = max(300, a_int_seguro(u_cfg.get('prot_wakeup_min'), 30) * 60)

    guardados_ok = 0
    omitidos_por_plan = 0

    batch_caida_hr = []
    batch_recup_hr = []
    batch_temp_alta = []
    batch_temp_ok = []
    batch_watchdog = []

    if not mineros_payload:
        mineros_sede_previos = [
            r for r in rows_exist
            if (r.get('farm_id') == farm_id_efectivo or r.get('agent_id') == agent_id)
            and calcular_segundos_desconectado(r.get('ultima_act')) < 240
        ]
        if len(mineros_sede_previos) >= 2:
            if not alerta_en_enfriamiento(cur, owner_user, farm_id_efectivo, 'APAGON_SEDE', 300):
                cant = len(mineros_sede_previos)
                if alertas_on and tg_tok and tg_cid:
                    msg_tg = (
                        f"⚡ <b>ALERTA: CORTE DE LUZ / APAGÓN DETECTADO ({cant} equipos)</b>\n"
                        f"🏭 Sede: <b>{nombre_sede_act}</b> ({ciudad_sede_act})\n"
                        f"Estado: Los <b>{cant} equipos</b> de la granja dejaron de responder simultáneamente.\n"
                        f"💡 <i>Diagnóstico: Corte de suministro eléctrico o breaker principal disparado en la sede.</i>"
                    )
                    enviar_telegram(tg_tok, tg_cid, msg_tg)
                cur.execute(
                    "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'APAGON_SEDE', %s, %s)",
                    (owner_user, farm_id_efectivo, f"Corte de energía detectado: {cant} equipos apagados en {nombre_sede_act}.", ahora)
                )

    for m in mineros_payload:
        try:
            ip_m = str(m.get('ip') or '').strip()
            if not ip_m: continue

            es_asic_raw = not (m.get('es_asic') is False or m.get('tipo') == 'no_asic')
            if es_asic_raw and es_fila_fantasma_sin_telemetria(m):
                continue

            mc = str(m.get('mac') or '-').strip()
            sr = str(m.get('serial') or '-').strip()
            mac_norm = normalizar_mac(mc)
            sn_norm = normalizar_sn(sr)

            prev_m = None
            if mac_norm and mac_norm in por_mac:
                prev_m = por_mac[mac_norm]
            elif sn_norm and sn_norm in por_sn:
                cand_sn = por_sn[sn_norm]
                cand_sn_mac = normalizar_mac(cand_sn.get('mac'))
                if not mac_norm or not cand_sn_mac or mac_norm == cand_sn_mac:
                    prev_m = cand_sn
            elif (agent_id, ip_m) in por_ip_agent:
                cand_ag_ip = por_ip_agent[(agent_id, ip_m)]
                cand_ag_fid = str(cand_ag_ip.get('farm_id') or '').strip()
                if es_granja_unica or not cand_ag_fid or cand_ag_fid == farm_id_efectivo:
                    cand_mac = normalizar_mac(cand_ag_ip.get('mac'))
                    cand_sn = normalizar_sn(cand_ag_ip.get('serial'))
                    if (not mac_norm or not cand_mac or mac_norm == cand_mac) and (not sn_norm or not cand_sn or sn_norm == cand_sn):
                        prev_m = cand_ag_ip
            elif ip_m in por_ip_solo:
                cand = por_ip_solo[ip_m]
                cand_ag = str(cand.get('agent_id') or 'default')
                cand_fid = str(cand.get('farm_id') or '').strip()
                cand_offline = calcular_segundos_desconectado(cand.get('ultima_act')) >= 300
                mismo_agente_o_inactivo = (
                    (cand_ag == agent_id)
                    or (cand_offline and cand_fid == farm_id_efectivo and cand_ag not in agentes_activos_set)
                    or (not es_multi_agente and cand_ag not in agentes_activos_set)
                )
                if mismo_agente_o_inactivo and (es_granja_unica or not cand_fid or (farm_id_efectivo and cand_fid == farm_id_efectivo)):
                    cand_mac = normalizar_mac(cand.get('mac'))
                    cand_sn = normalizar_sn(cand.get('serial'))
                    if (not mac_norm or not cand_mac or mac_norm == cand_mac) and (not sn_norm or not cand_sn or sn_norm == cand_sn):
                        prev_m = cand

            es_minero_nuevo = (prev_m is None)

            if es_minero_nuevo and (mac_norm or sn_norm):
                cand_a1 = por_ip_agent.get((agent_id, ip_m))
                cand_a2 = por_ip_solo.get(ip_m) if not es_multi_agente else None
                antiguo_en_ip = None
                for c_ant in (cand_a1, cand_a2):
                    if not c_ant:
                        continue
                    c_ag_ant = str(c_ant.get('agent_id') or 'default')
                    c_fid_ant = str(c_ant.get('farm_id') or '').strip()
                    if (c_ag_ant == agent_id) or (not es_multi_agente and (es_granja_unica or not c_fid_ant or c_fid_ant == farm_id_efectivo)):
                        antiguo_en_ip = c_ant
                        break
                antiguo_mac = normalizar_mac(antiguo_en_ip.get('mac')) if antiguo_en_ip else None
                antiguo_sn = normalizar_sn(antiguo_en_ip.get('serial')) if antiguo_en_ip else None

                es_cambio_hw = False
                if mac_norm and antiguo_mac and mac_norm != antiguo_mac:
                    es_cambio_hw = True
                elif sn_norm and antiguo_sn and sn_norm != antiguo_sn:
                    es_cambio_hw = True

                if not es_cambio_hw:
                    try:
                        cur.execute(
                            "SELECT mac, serial FROM mineros_descubiertos WHERE owner=%s AND agent_id=%s AND ip=%s",
                            (owner_user, agent_id, ip_m)
                        )
                        r_desc = cur.fetchone()
                        if r_desc:
                            d_mac = normalizar_mac(r_desc.get('mac'))
                            d_sn = normalizar_sn(r_desc.get('serial'))
                            if mac_norm and d_mac and mac_norm != d_mac:
                                es_cambio_hw = True
                            elif sn_norm and d_sn and sn_norm != d_sn:
                                es_cambio_hw = True
                    except Exception as e_check:
                        print(f"Error comprobando cambio hw en descubiertos {ip_m}: {e_check}")

                if es_cambio_hw:
                    try:
                        print(f"🔄 [CAMBIO_HARDWARE] Detectado nuevo ASIC en IP {ip_m} (MAC anterior: {antiguo_mac or 'N/A'} -> nueva: {mac_norm}). Reiniciando historial y logs para el nuevo equipo.")
                        cur.execute(
                            "DELETE FROM historial_nube WHERE owner=%s AND ip=%s AND (farm_id=%s OR agent_id=%s OR (farm_id='' AND agent_id='default'))",
                            (owner_user, ip_m, farm_id_efectivo, agent_id)
                        )
                        cur.execute("DELETE FROM logs_mineros WHERE owner=%s AND ip=%s", (owner_user, ip_m))
                        cur.execute("DELETE FROM registro_alertas WHERE owner=%s AND ip=%s", (owner_user, ip_m))
                        cur.execute("DELETE FROM nombres_mineros WHERE owner=%s AND ip=%s", (owner_user, ip_m))
                        cur.execute("DELETE FROM mineros_activos WHERE owner=%s AND agent_id=%s AND ip=%s", (owner_user, agent_id, ip_m))
                        if ip_m in nombres_map:
                            del nombres_map[ip_m]
                        if (agent_id, ip_m) in por_ip_agent:
                            del por_ip_agent[(agent_id, ip_m)]
                        if ip_m in por_ip_solo:
                            del por_ip_solo[ip_m]
                    except Exception as err_reset:
                        print(f"Error reiniciando historial por cambio hw en {ip_m}: {err_reset}")

            marca_m = str(m.get('marca') or '').strip()
            mod_m_desc = str(m.get('modelo') or 'Antminer').strip()
            es_asic_item = not (m.get('es_asic') is False or m.get('tipo') == 'no_asic' or 'no asic' in mod_m_desc.lower() or 'dispositivo de red' in mod_m_desc.lower())
            es_asic_int = 1 if es_asic_item else 0
            cred_calc = determinar_credenciales_defecto(marca_m, mod_m_desc)
            marca_m = normalizar_fabricante_marca(marca_m, mod_m_desc)
            cred_def_m = str(m.get('cred_defecto') or f"{cred_calc['user']} / {cred_calc['pass']}").strip()

            try:
                cur.execute("""
                    INSERT INTO mineros_descubiertos (
                        owner, agent_id, farm_id, ip, mac, serial, marca, modelo, algoritmo, moneda,
                        unidad, hashrate, temp_max, consumo_w, worker1, pool1, cred_defecto, es_asic, ultima_act
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (owner, agent_id, ip) DO UPDATE SET
                        farm_id=CASE WHEN EXCLUDED.farm_id != '' THEN EXCLUDED.farm_id ELSE mineros_descubiertos.farm_id END,
                        mac=CASE WHEN EXCLUDED.mac != '-' AND EXCLUDED.mac != '' THEN EXCLUDED.mac ELSE mineros_descubiertos.mac END,
                        serial=CASE WHEN EXCLUDED.serial != '-' AND EXCLUDED.serial != '' THEN EXCLUDED.serial ELSE mineros_descubiertos.serial END,
                        marca=CASE WHEN EXCLUDED.es_asic = 1 OR mineros_descubiertos.es_asic = 0 THEN EXCLUDED.marca ELSE mineros_descubiertos.marca END,
                        modelo=CASE WHEN EXCLUDED.es_asic = 1 OR mineros_descubiertos.es_asic = 0 THEN EXCLUDED.modelo ELSE mineros_descubiertos.modelo END,
                        algoritmo=EXCLUDED.algoritmo, moneda=EXCLUDED.moneda,
                        unidad=EXCLUDED.unidad,
                        hashrate=CASE WHEN EXCLUDED.es_asic = 1 OR mineros_descubiertos.es_asic = 0 THEN EXCLUDED.hashrate ELSE mineros_descubiertos.hashrate END,
                        temp_max=CASE WHEN EXCLUDED.es_asic = 1 OR mineros_descubiertos.es_asic = 0 THEN EXCLUDED.temp_max ELSE mineros_descubiertos.temp_max END,
                        consumo_w=EXCLUDED.consumo_w, worker1=EXCLUDED.worker1, pool1=EXCLUDED.pool1,
                        cred_defecto=EXCLUDED.cred_defecto,
                        es_asic=CASE WHEN EXCLUDED.es_asic = 1 THEN 1 ELSE mineros_descubiertos.es_asic END,
                        ultima_act=EXCLUDED.ultima_act
                """, (
                    owner_user, agent_id, farm_id_efectivo, ip_m, mc, sr,
                    marca_m, mod_m_desc, str(m.get('algoritmo') or 'SHA-256'),
                    str(m.get('moneda') or 'BTC'), str(m.get('unidad') or 'TH/s'),
                    a_float_seguro(m.get('hashrate'), 0.0), a_int_seguro(m.get('temp'), 0),
                    a_float_seguro(m.get('consumo'), 0.0), str(m.get('worker1') or ''),
                    str(m.get('pool1') or ''), cred_def_m, es_asic_int, ahora
                ))
            except Exception as err_desc:
                print(f"Error guardando descubierto {ip_m}: {err_desc}")

            if not es_asic_item:
                continue

            if bool(m.get('auth_requerida')):
                continue

            if es_minero_nuevo and _esta_excluido(ip_m, mac_norm, farm_id_efectivo, multi_agente=es_multi_agente):
                continue

            # No bloquear el onboarding de un agente/granja nueva por exclusiones hechas en otra sede;
            # si este agente ya tiene equipos y excluyó en esta sede, respetar su restricción manual.
            excluido_en_sede = any(f == farm_id_efectivo for f, _ in excluidos_farm_ip) or (bool(excluidos_global_ip) and not es_multi_agente)
            tiene_restriccion_sede = excluido_en_sede or (bool(excluidos_mac) and es_granja_unica and not es_multi_agente)
            omitidos_prev = a_int_seguro(u_cfg.get('mineros_omitidos'), 0) > 0

            if es_minero_nuevo:
                esta_minando_ahora = a_float_seguro(m.get('hashrate'), 0.0) > 0.0
                tiene_id_hw = bool(mac_norm or sn_norm)
                if mineros_este_agente > 0 and (not esta_minando_ahora) and (not tiene_id_hw) and (tiene_restriccion_sede or omitidos_prev):
                    continue
                if limite_efectivo > 0 and total_existentes >= limite_efectivo:
                    omitidos_por_plan += 1
                    continue
                mineros_este_agente += 1

            if mac_norm:
                miner_uid = f"MAC:{mac_norm}"
            elif sn_norm:
                miner_uid = f"SN:{sn_norm}"
            else:
                miner_uid = (prev_m.get('miner_uid') if prev_m else '') or f"IP:{agent_id}:{ip_m}"

            farm_id_asignada = (prev_m.get('farm_id') if prev_m and prev_m.get('farm_id') else '') or farm_id_efectivo

            if prev_m is not None:
                old_ip = prev_m['ip']
                old_ag = str(prev_m.get('agent_id') or 'default')
                if (old_ip != ip_m or old_ag != agent_id) and (mac_norm or sn_norm):
                    print(f"🔀 [MIGRACION_HW] ASIC migrado {old_ag}:{old_ip} -> {agent_id}:{ip_m} (MAC={mac_norm or '-'}, SN={sn_norm or '-'})")
                    cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s", (owner_user, agent_id, ip_m))
                    cur.execute(
                        "UPDATE mineros_activos SET ip=%s, agent_id=%s, miner_uid=%s WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s",
                        (ip_m, agent_id, miner_uid, owner_user, old_ag, old_ip)
                    )
                    if old_ip != ip_m:
                        migrar_ip_en_tablas(cur, owner_user, old_ip, ip_m)
                        if old_ip in nombres_map:
                            nombres_map[ip_m] = nombres_map.pop(old_ip)
                        cur.execute(
                            "DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND (agent_id=%s OR (farm_id != '' AND farm_id=%s))",
                            (owner_user, old_ip, old_ag, farm_id_efectivo)
                        )
                        if farm_id_efectivo:
                            cur.execute(
                                "DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s AND (mac='-' OR mac='') AND NOT (agent_id=%s AND ip=%s)",
                                (owner_user, old_ip, farm_id_efectivo, agent_id, ip_m)
                            )
                    por_ip_agent.pop((old_ag, old_ip), None)
                    if por_ip_solo.get(old_ip) is prev_m:
                        por_ip_solo.pop(old_ip, None)
                    prev_act = dict(prev_m)
                    prev_act['ip'] = ip_m
                    prev_act['agent_id'] = agent_id
                    prev_act['miner_uid'] = miner_uid
                    prev_m = prev_act
                    por_ip_agent[(agent_id, ip_m)] = prev_m
                    por_ip_solo[ip_m] = prev_m
                    if mac_norm:
                        por_mac[mac_norm] = prev_m
                    if sn_norm:
                        por_sn[sn_norm] = prev_m
                if mac_norm:
                    cur.execute(
                        "DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(REPLACE(mac, ':', ''))=%s AND NOT (agent_id=%s AND ip=%s)",
                        (owner_user, mac_norm, agent_id, ip_m)
                    )
                    cur.execute(
                        "DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND UPPER(REPLACE(mac, ':', ''))=%s AND NOT (agent_id=%s AND ip=%s)",
                        (owner_user, mac_norm, agent_id, ip_m)
                    )
                if sn_norm:
                    if mac_norm:
                        cur.execute(
                            "DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(serial)=%s AND COALESCE(UPPER(REPLACE(mac, ':', '')), '') IN ('', '-', %s) AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, mac_norm, agent_id, ip_m)
                        )
                        cur.execute(
                            "DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND UPPER(serial)=%s AND COALESCE(UPPER(REPLACE(mac, ':', '')), '') IN ('', '-', %s) AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, mac_norm, agent_id, ip_m)
                        )
                    else:
                        cur.execute(
                            "DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(serial)=%s AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, agent_id, ip_m)
                        )
                        cur.execute(
                            "DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND UPPER(serial)=%s AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, agent_id, ip_m)
                        )
            else:
                total_existentes += 1
                por_ip_agent[(agent_id, ip_m)] = {"ip": ip_m, "agent_id": agent_id, "farm_id": farm_id_asignada, "mac": mc, "serial": sr}
                if ip_m not in por_ip_solo:
                    por_ip_solo[ip_m] = por_ip_agent[(agent_id, ip_m)]
                if mac_norm:
                    por_mac[mac_norm] = por_ip_agent[(agent_id, ip_m)]
                    cur.execute(
                        "DELETE FROM mineros_activos WHERE owner=%s AND UPPER(REPLACE(mac, ':', ''))=%s AND NOT (agent_id=%s AND ip=%s)",
                        (owner_user, mac_norm, agent_id, ip_m)
                    )
                    cur.execute(
                        "DELETE FROM mineros_descubiertos WHERE owner=%s AND UPPER(REPLACE(mac, ':', ''))=%s AND NOT (agent_id=%s AND ip=%s)",
                        (owner_user, mac_norm, agent_id, ip_m)
                    )
                if sn_norm:
                    por_sn[sn_n if False else sn_norm] = por_ip_agent[(agent_id, ip_m)]
                    if mac_norm:
                        cur.execute(
                            "DELETE FROM mineros_activos WHERE owner=%s AND UPPER(serial)=%s AND COALESCE(UPPER(REPLACE(mac, ':', '')), '') IN ('', '-', %s) AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, mac_norm, agent_id, ip_m)
                        )
                        cur.execute(
                            "DELETE FROM mineros_descubiertos WHERE owner=%s AND UPPER(serial)=%s AND COALESCE(UPPER(REPLACE(mac, ':', '')), '') IN ('', '-', %s) AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, mac_norm, agent_id, ip_m)
                        )
                    else:
                        cur.execute(
                            "DELETE FROM mineros_activos WHERE owner=%s AND UPPER(serial)=%s AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, agent_id, ip_m)
                        )
                        cur.execute(
                            "DELETE FROM mineros_descubiertos WHERE owner=%s AND UPPER(serial)=%s AND NOT (agent_id=%s AND ip=%s)",
                            (owner_user, sn_norm, agent_id, ip_m)
                        )

            mod_m = str(m.get('modelo') or 'Antminer')
            nom_m = nombres_map.get(ip_m) or f"Minero {ip_m.split('.')[-1]}"
            algo_m = str(m.get('algoritmo') or 'SHA-256')
            mon_m = str(m.get('moneda') or 'BTC')
            hr_m = a_float_seguro(m.get('hashrate'), 0.0)
            hr_30 = a_float_seguro(m.get('hashrate_30m'), hr_m)
            temp_m = a_int_seguro(m.get('temp'), 0)
            if temp_m >= 150 or temp_m < 0:
                temp_m = 0
            t_amb = a_int_seguro(m.get('temp_amb'), 0)
            if t_amb >= 120 or t_amb < -40:
                t_amb = 0
            cons_m = a_float_seguro(m.get('consumo'), 0.0)
            err = a_int_seguro(m.get('errores'), 0)
            unid = str(m.get('unidad') or 'TH/s')

            fw = str(m.get('firmware') or 'Desconocido')
            fw_tipo = str(m.get('fw_tipo') or 'Stock')[:30]
            perfil_oc = str(m.get('perfil_oc') or '')[:50]
            fs = str(m.get('fans') or '0 / 0 RPM')
            up = str(m.get('uptime') or 'En línea')

            p1 = str(m.get('pool1') or ''); w1 = str(m.get('worker1') or ''); pa1 = str(m.get('pass1') or '123')
            st1 = str(m.get('status1') or 'Alive'); ac1 = a_int_seguro(m.get('acc1'), 0); rj1 = a_int_seguro(m.get('rej1'), 0)
            p2 = str(m.get('pool2') or ''); w2 = str(m.get('worker2') or ''); pa2 = str(m.get('pass2') or '123')
            st2 = str(m.get('status2') or 'Alive'); ac2 = a_int_seguro(m.get('acc2'), 0); rj2 = a_int_seguro(m.get('rej2'), 0)
            p3 = str(m.get('pool3') or ''); w3 = str(m.get('worker3') or ''); pa3 = str(m.get('pass3') or '123')
            st3 = str(m.get('status3') or 'Dead'); ac3 = a_int_seguro(m.get('acc3'), 0); rj3 = a_int_seguro(m.get('rej3'), 0)

            host = str(m.get('hostname') or f"Antminer{ip_m.split('.')[-1]}")
            nproto = str(m.get('net_proto') or 'Static')
            nmask = str(m.get('netmask') or '255.255.255.0')
            ngw = str(m.get('gateway') or '192.168.0.1')
            ndns = str(m.get('dns') or '8.8.8.8')

            cadenas_list = m.get('cadenas', [])
            if not isinstance(cadenas_list, list):
                cadenas_list = []
            for ch in cadenas_list:
                if isinstance(ch, dict):
                    tc = a_int_seguro(ch.get('temp_c'), 0)
                    tp = a_int_seguro(ch.get('temp_p'), 0)
                    if tc >= 150 or tc < 0: ch['temp_c'] = 0
                    if tp >= 150 or tp < 0: ch['temp_p'] = 0
            cadenas_json = json.dumps(cadenas_list)

            cur.execute('''INSERT INTO mineros_activos (ip, owner, agent_id, farm_id, miner_uid, marca, modelo, algoritmo, moneda, unidad, hashrate, hashrate_30m, temp_max, temp_amb, consumo_w, estado, ultima_act, errores, pool1, worker1, pass1, pool2, worker2, pass2, pool3, worker3, pass3, mac, serial, firmware, fw_tipo, perfil_oc, fans, cadenas, uptime, status1, acc1, rej1, status2, acc2, rej2, status3, acc3, rej3, hostname, net_proto, netmask, gateway, dns, cred_defecto, farm_lat, farm_lon, farm_city, farm_country, real_lat, real_lon, real_source) 
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'online', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT(owner, agent_id, ip) DO UPDATE SET 
                            farm_id=CASE WHEN mineros_activos.farm_id IS NOT NULL AND mineros_activos.farm_id != '' THEN mineros_activos.farm_id ELSE EXCLUDED.farm_id END,
                            miner_uid=EXCLUDED.miner_uid, marca=EXCLUDED.marca, modelo=EXCLUDED.modelo, algoritmo=EXCLUDED.algoritmo, moneda=EXCLUDED.moneda, unidad=EXCLUDED.unidad, hashrate=EXCLUDED.hashrate, hashrate_30m=EXCLUDED.hashrate_30m, temp_max=EXCLUDED.temp_max, temp_amb=EXCLUDED.temp_amb, consumo_w=EXCLUDED.consumo_w,
                            estado=CASE WHEN mineros_activos.estado = 'sleep' OR (mineros_activos.prot_sleep_desde IS NOT NULL AND mineros_activos.prot_sleep_desde != '') OR mineros_activos.prot_motivo = 'sleep' THEN 'sleep' ELSE 'online' END,
                            prot_sleep_desde=CASE WHEN mineros_activos.estado = 'sleep' OR (mineros_activos.prot_sleep_desde IS NOT NULL AND mineros_activos.prot_sleep_desde != '') THEN mineros_activos.prot_sleep_desde ELSE '' END,
                            prot_motivo=CASE WHEN mineros_activos.estado = 'sleep' OR mineros_activos.prot_motivo = 'sleep' THEN 'sleep' ELSE mineros_activos.prot_motivo END,
                            ultima_act=EXCLUDED.ultima_act, errores=EXCLUDED.errores, pool1=EXCLUDED.pool1, worker1=EXCLUDED.worker1, pass1=EXCLUDED.pass1, pool2=EXCLUDED.pool2, worker2=EXCLUDED.worker2, pass2=EXCLUDED.pass2, pool3=EXCLUDED.pool3, worker3=EXCLUDED.worker3, pass3=EXCLUDED.pass3, mac=CASE WHEN EXCLUDED.mac != '-' AND EXCLUDED.mac != '' THEN EXCLUDED.mac ELSE mineros_activos.mac END, serial=CASE WHEN EXCLUDED.serial != '-' AND EXCLUDED.serial != '' THEN EXCLUDED.serial ELSE mineros_activos.serial END, firmware=EXCLUDED.firmware, fw_tipo=EXCLUDED.fw_tipo, perfil_oc=EXCLUDED.perfil_oc, fans=EXCLUDED.fans, cadenas=EXCLUDED.cadenas, uptime=EXCLUDED.uptime, status1=EXCLUDED.status1, acc1=EXCLUDED.acc1, rej1=EXCLUDED.rej1, status2=EXCLUDED.status2, acc2=EXCLUDED.acc2, rej2=EXCLUDED.rej2, status3=EXCLUDED.status3, acc3=EXCLUDED.acc3, rej3=EXCLUDED.rej3, hostname=EXCLUDED.hostname, net_proto=EXCLUDED.net_proto, netmask=EXCLUDED.netmask, gateway=EXCLUDED.gateway, dns=EXCLUDED.dns, cred_defecto=EXCLUDED.cred_defecto,
                            farm_lat=CASE WHEN mineros_activos.gps_manual = 1 THEN mineros_activos.farm_lat ELSE EXCLUDED.farm_lat END,
                            farm_lon=CASE WHEN mineros_activos.gps_manual = 1 THEN mineros_activos.farm_lon ELSE EXCLUDED.farm_lon END,
                            farm_city=CASE WHEN mineros_activos.gps_manual = 1 THEN mineros_activos.farm_city ELSE EXCLUDED.farm_city END,
                            farm_country=CASE WHEN mineros_activos.gps_manual = 1 THEN mineros_activos.farm_country ELSE EXCLUDED.farm_country END,
                            real_lat=EXCLUDED.real_lat,
                            real_lon=EXCLUDED.real_lon,
                            real_source=EXCLUDED.real_source''',
                        (ip_m, owner_user, agent_id, farm_id_asignada, miner_uid, marca_m, mod_m, algo_m, mon_m, unid, hr_m, hr_30, temp_m, t_amb, cons_m, ahora, err, p1, w1, pa1, p2, w2, pa2, p3, w3, pa3, mc, sr, fw, fw_tipo, perfil_oc, fs, cadenas_json, up, st1, ac1, rj1, st2, ac2, rj2, st3, ac3, rj3, host, nproto, nmask, ngw, ndns, cred_def_m, f_lat, f_lon, f_city, f_country, f_lat, f_lon, f_source))

            if es_minero_nuevo and zt_on:
                zt_p1 = str(zt_cfg.get('zt_pool1') or '').strip()
                zt_p2 = str(zt_cfg.get('zt_pool2') or '').strip()
                zt_p3 = str(zt_cfg.get('zt_pool3') or '').strip()
                zt_pref = str(zt_cfg.get('zt_worker_prefix') or owner_user).strip().rstrip('.')
                zt_pas = str(zt_cfg.get('zt_pass1') or '123').strip()
                octeto = ip_m.split('.')[-1] if '.' in ip_m else '1'
                worker_auto = f"{zt_pref}.{octeto}"
                cmd_zt = f"guardar_pools|{zt_p1}|{worker_auto}|{zt_pas}|{zt_p2}|{worker_auto}|{zt_pas}|{zt_p3}|{worker_auto}|{zt_pas}"
                ordenes.append({"ip": ip_m, "comando": cmd_zt})
                msg_zt = f"🤖 ZERO-TOUCH: Nuevo ASIC {mod_m} ({ip_m}) auto-configurado con worker {worker_auto}."
                cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'ZERO_TOUCH', %s, %s)", (owner_user, ip_m, msg_zt, ahora))
                if alertas_on:
                    enviar_telegram(tg_tok, tg_cid, f"🤖 <b>ZERO-TOUCH ONBOARDING</b>\nNuevo equipo: <b>{mod_m}</b> ({ip_m})\nWorker asignado: <code>{worker_auto}</code>\nPool 1: <code>{zt_p1}</code>")

            row_min = (
                hist_minuto_map.get((ip_m, 'ag', agent_id))
                or hist_minuto_map.get((ip_m, 'fid', farm_id_efectivo))
                or hist_minuto_map.get((ip_m, 'any', ''))
            )
            if not row_min:
                cur.execute("""
                    INSERT INTO historial_nube (owner, ip, agent_id, farm_id, hashrate, temp_max, temp_amb, errores, cadenas, fecha)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (owner_user, ip_m, agent_id, farm_id_efectivo, hr_m, temp_m, t_amb, err, cadenas_json, ahora_minuto))
            else:
                hr_prev = a_float_seguro(row_min.get('hashrate'), hr_m)
                hr_prom = round((hr_prev + hr_m) / 2.0, 2) if (hr_prev > 0 and hr_m > 0) else max(hr_prev, hr_m)
                t_max_min = max(a_int_seguro(row_min.get('temp_max'), 0), temp_m)
                cur.execute("UPDATE historial_nube SET hashrate=%s, temp_max=%s, temp_amb=%s, errores=%s, cadenas=%s WHERE id=%s",
                            (hr_prom, t_max_min, t_amb, err, cadenas_json, row_min['id']))

            guardados_ok += 1

            prev_m = prev_m or {}
            es_manual_gps = a_int_seguro(prev_m.get('gps_manual'), 0) == 1
            ciudad_efectiva = prev_m.get('farm_city') if es_manual_gps else f_city
            lat_efectiva = prev_m.get('farm_lat') if es_manual_gps else f_lat
            lon_efectiva = prev_m.get('farm_lon') if es_manual_gps else f_lon
            clave_g_m = clave_granja_minero(ip_m, ciudad_efectiva)

            aplica_alcance = (
                wd_alcance == 'all'
                or (wd_alcance == 'farms' and clave_g_m in wd_granjas_list)
                or (wd_alcance == 'miners' and ip_m in wd_mineros_list)
            )
            wd_permitido_minero = a_int_seguro(prev_m.get('watchdog_activo'), 1) == 1

            corte_on_m = a_int_seguro(prev_m.get('corte_activo'), 0)
            corte_temp_m = a_int_seguro(prev_m.get('corte_temp'), 85)
            prot_sleep_desde = str(prev_m.get('prot_sleep_desde') or '').strip()
            prot_motivo = str(prev_m.get('prot_motivo') or '').strip().lower()
            estado_prev = str(prev_m.get('estado') or '').strip().lower()
            es_modo_sleep = bool(prot_sleep_desde or 'sleep' in prot_motivo or estado_prev == 'sleep')
            accion_proteccion = None
            motivo_proteccion = ""

            es_api_colgada = ('api 4028' in up.lower() or 'api 4028 colgada' in fs.lower())
            if prot_activo and aplica_alcance and not es_api_colgada:
                if prot_temp_on and temp_m >= prot_temp_val and hr_m > 0:
                    accion_proteccion = prot_temp_accion
                    motivo_proteccion = f"Temp. ASIC {temp_m}°C ≥ {prot_temp_val}°C"
                elif prot_clima_on and hr_m > 0:
                    t_ext_actual = obtener_clima_coordenadas(lat_efectiva, lon_efectiva)
                    if t_ext_actual is not None and t_ext_actual >= prot_clima_val:
                        accion_proteccion = prot_clima_accion
                        motivo_proteccion = f"Clima exterior {t_ext_actual}°C ≥ {prot_clima_val}°C ({ciudad_efectiva})"
                if not accion_proteccion and prot_fan_on and hr_m > 0 and ventilador_en_cero(fs, mod_m):
                    accion_proteccion = prot_fan_accion
                    motivo_proteccion = f"Ventilador en 0 RPM ({fs})"
                if not accion_proteccion and prot_net_on and hr_m > 0:
                    tot_sh = ac1 + rj1
                    pct_r = (rj1 / tot_sh * 100.0) if tot_sh > 0 else 0.0
                    todos_dead = (st1.lower() != 'alive' and st2.lower() != 'alive' and st3.lower() != 'alive')
                    if pct_r >= prot_net_rej_pct:
                        accion_proteccion = prot_net_accion
                        motivo_proteccion = f"Rechazados {pct_r:.2f}% ≥ {prot_net_rej_pct:.1f}%"
                    elif todos_dead:
                        accion_proteccion = prot_net_accion
                        motivo_proteccion = "Todos los pools en estado Dead"

            if not accion_proteccion and corte_on_m == 1 and temp_m >= corte_temp_m and hr_m > 0:
                accion_proteccion = "sleep"
                motivo_proteccion = f"Corte térmico {temp_m}°C ≥ {corte_temp_m}°C"

            corte_disparado = False
            if accion_proteccion and not alerta_en_enfriamiento(cur, owner_user, ip_m, 'CORTE_TERMICO', 1800):
                corte_disparado = True
                ordenes.append({"ip": ip_m, "comando": accion_proteccion})
                nuevo_sleep_ts = prot_sleep_desde if (accion_proteccion == 'sleep' and prot_sleep_desde) else (ahora if accion_proteccion == 'sleep' else '')
                cur.execute("UPDATE mineros_activos SET prot_sleep_desde=%s, prot_motivo=%s WHERE owner=%s AND agent_id=%s AND ip=%s",
                            (nuevo_sleep_ts, motivo_proteccion, owner_user, agent_id, ip_m))
                msg_em = f"🛡️ PROTECCIÓN ({accion_proteccion.upper()}): {mod_m} ({ip_m}) — {motivo_proteccion}."
                cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'CORTE_TERMICO', %s, %s)", (owner_user, ip_m, msg_em, ahora))
                if alertas_on:
                    enviar_telegram(tg_tok, tg_cid, f"🛡️ <b>PROTECCIÓN ACTIVADA ({accion_proteccion.upper()})</b>\nMinero: <b>{ip_m}</b> ({mod_m})\nMotivo: <b>{motivo_proteccion}</b>")

            if prot_activo and prot_wakeup_on and prot_sleep_desde and hr_m <= 0.01:
                if prot_motivo and prot_motivo != 'sleep':
                    segs_dormido = calcular_segundos_desconectado(prot_sleep_desde)
                    clima_ok = True
                    if prot_clima_on:
                        t_ext_chk = obtener_clima_coordenadas(lat_efectiva, lon_efectiva)
                        if t_ext_chk is not None and t_ext_chk >= prot_clima_val:
                            clima_ok = False
                    if segs_dormido >= prot_wakeup_seg and clima_ok:
                        if not alerta_en_enfriamiento(cur, owner_user, ip_m, 'CORTE_TERMICO', 900):
                            ordenes.append({"ip": ip_m, "comando": "normal"})
                            cur.execute("UPDATE mineros_activos SET prot_sleep_desde='', prot_motivo='' WHERE owner=%s AND agent_id=%s AND ip=%s",
                                        (owner_user, agent_id, ip_m))
                            msg_wk = f"🌅 AUTO-DESPERTAR: {mod_m} ({ip_m}) vuelto a NORMAL tras {int(segs_dormido // 60)}m de reposo."
                            cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'CORTE_TERMICO', %s, %s)", (owner_user, ip_m, msg_wk, ahora))
                            if alertas_on:
                                enviar_telegram(tg_tok, tg_cid, f"🌅 <b>AUTO-DESPERTAR TÉRMICO</b>\nMinero: <b>{ip_m}</b> ({mod_m}) vuelto a <b>NORMAL</b> tras enfriar.")

            placas_con_hr = sum(1 for ch in cadenas_list if isinstance(ch, dict) and a_float_seguro(ch.get('hr'), 0.0) > 0.0)
            placas_normales = a_int_seguro(prev_m.get('placas_normales'), 0)
            if hr_m > 0 and placas_con_hr > placas_normales:
                placas_normales = placas_con_hr
                cur.execute("UPDATE mineros_activos SET placas_normales=%s WHERE owner=%s AND agent_id=%s AND ip=%s", (placas_normales, owner_user, agent_id, ip_m))

            fallo_wd = None
            if wd_zero_hr and hr_m <= 0.01 and not es_modo_sleep:
                fallo_wd = f"0 {unid} (Hashrate en cero)"
            elif wd_cold_on and temp_m > 0 and temp_m <= wd_cold_temp and not es_modo_sleep:
                fallo_wd = f"Minero frío ({temp_m}°C ≤ {wd_cold_temp}°C)"
            elif wd_amb_cold_on and t_amb > 0 and t_amb <= wd_amb_cold_temp and not es_modo_sleep:
                fallo_wd = f"Temp. Ambiente baja ({t_amb}°C ≤ {wd_amb_cold_temp}°C)"
            elif not es_api_colgada and wd_dead_board and not es_modo_sleep and placas_normales >= 2 and hr_m > 0 and placas_con_hr < placas_normales:
                fallo_wd = f"Placa caída ({placas_con_hr}/{placas_normales} placas activas)"

            wd_fallo_desde = str(prev_m.get('wd_fallo_desde') or '').strip()
            wd_ultimo_reinicio = str(prev_m.get('wd_ultimo_reinicio') or '').strip()
            wd_reinicios = a_int_seguro(prev_m.get('wd_reinicios_seguidos'), 0)
            wd_cuarentena = a_int_seguro(prev_m.get('wd_cuarentena'), 0)

            if fallo_wd is None:
                if wd_fallo_desde or wd_reinicios > 0 or wd_cuarentena == 1:
                    cur.execute("""
                        UPDATE mineros_activos
                        SET wd_fallo_desde='', wd_motivo_fallo='', wd_reinicios_seguidos=0, wd_cuarentena=0
                        WHERE owner=%s AND agent_id=%s AND ip=%s
                    """, (owner_user, agent_id, ip_m))
                elif prot_sleep_desde and hr_m > 0 and prot_motivo != 'sleep' and estado_prev != 'sleep':
                    cur.execute("""
                        UPDATE mineros_activos
                        SET prot_sleep_desde='', prot_motivo=''
                        WHERE owner=%s AND agent_id=%s AND ip=%s
                    """, (owner_user, agent_id, ip_m))
            elif wd_activo and wd_permitido_minero and aplica_alcance and not corte_disparado and wd_cuarentena == 0 and not es_modo_sleep:
                if not wd_fallo_desde:
                    cur.execute("UPDATE mineros_activos SET wd_fallo_desde=%s, wd_motivo_fallo=%s WHERE owner=%s AND agent_id=%s AND ip=%s",
                                (ahora, fallo_wd, owner_user, agent_id, ip_m))
                else:
                    segs_fallo = calcular_segundos_desconectado(wd_fallo_desde)
                    if segs_fallo >= wd_gracia_seg:
                        segs_desde_reb = calcular_segundos_desconectado(wd_ultimo_reinicio) if wd_ultimo_reinicio else 999999
                        if segs_desde_reb >= wd_cooldown_seg:
                            if wd_cuarentena_on and wd_reinicios >= wd_max_reinicios:
                                ordenes.append({"ip": ip_m, "comando": "sleep"})
                                cur.execute("""
                                    UPDATE mineros_activos
                                    SET wd_cuarentena=1, wd_ultimo_reinicio=%s, wd_motivo_fallo=%s
                                    WHERE owner=%s AND agent_id=%s AND ip=%s
                                """, (ahora, fallo_wd, owner_user, agent_id, ip_m))
                                msg_q = f"🔒 CUARENTENA: {nom_m} ({ip_m}) falló tras {wd_reinicios} reinicios ({fallo_wd}). Puesto en SLEEP."
                                cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'WATCHDOG_CUARENTENA', %s, %s)",
                                            (owner_user, ip_m, msg_q, ahora))
                                if alertas_on:
                                    batch_watchdog.append({
                                        'ip': ip_m, 'nombre': nom_m, 'modelo': mod_m,
                                        'tipo': 'cuarentena', 'motivo': fallo_wd,
                                        'intento': wd_reinicios, 'max': wd_max_reinicios
                                    })
                            else:
                                nuevos_reb = wd_reinicios + 1
                                ordenes.append({"ip": ip_m, "comando": "restart"})
                                cur.execute("""
                                    UPDATE mineros_activos
                                    SET wd_ultimo_reinicio=%s, wd_reinicios_seguidos=%s, wd_fallo_desde='', wd_motivo_fallo=%s
                                    WHERE owner=%s AND agent_id=%s AND ip=%s
                                """, (ahora, nuevos_reb, fallo_wd, owner_user, agent_id, ip_m))
                                msg_r = f"🔄 AUTO-REINICIO ({nuevos_reb}/{wd_max_reinicios}): {nom_m} ({ip_m}) por {fallo_wd}."
                                cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'WATCHDOG_REBOOT', %s, %s)",
                                            (owner_user, ip_m, msg_r, ahora))
                                if alertas_on:
                                    batch_watchdog.append({
                                        'ip': ip_m, 'nombre': nom_m, 'modelo': mod_m,
                                        'tipo': 'reinicio', 'motivo': fallo_wd,
                                        'intento': nuevos_reb, 'max': wd_max_reinicios
                                    })

            prev_alerta_hr = a_int_seguro(prev_m.get('alerta_hr_disparada'), 0)
            prev_alerta_temp = a_int_seguro(prev_m.get('alerta_temp_disparada'), 0)

            if es_modo_sleep:
                if prev_alerta_hr != 0:
                    cur.execute(
                        "UPDATE mineros_activos SET alerta_hr_disparada=0 WHERE owner=%s AND agent_id=%s AND ip=%s",
                        (owner_user, agent_id, ip_m)
                    )
                if prev_alerta_temp != 0:
                    cur.execute(
                        "UPDATE mineros_activos SET alerta_temp_disparada=0 WHERE owner=%s AND agent_id=%s AND ip=%s",
                        (owner_user, agent_id, ip_m)
                    )
            else:
                if umbral_h > 0 and hr_m < umbral_h and temp_m > 5:
                    if prev_alerta_hr == 0:
                        if not alerta_en_enfriamiento(cur, owner_user, ip_m, 'HASHRATE_OK', 120):
                            cur.execute(
                                "UPDATE mineros_activos SET alerta_hr_disparada=1 WHERE owner=%s AND agent_id=%s AND ip=%s",
                                (owner_user, agent_id, ip_m)
                            )
                            msg_hr = f"El equipo {nom_m} ({ip_m}) cayó a {hr_m} {unid} (Mínimo: {umbral_h} {unid})."
                            cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'HASHRATE', %s, %s)",
                                        (owner_user, ip_m, msg_hr, ahora))
                            if alertas_on:
                                batch_caida_hr.append({
                                    'ip': ip_m, 'nombre': nom_m, 'modelo': mod_m,
                                    'hr': hr_m, 'unid': unid, 'umbral': umbral_h, 'temp': temp_m
                                })
                elif umbral_h > 0 and hr_m >= umbral_h:
                    if prev_alerta_hr == 1:
                        if not alerta_en_enfriamiento(cur, owner_user, ip_m, 'HASHRATE', 120):
                            cur.execute(
                                "UPDATE mineros_activos SET alerta_hr_disparada=0 WHERE owner=%s AND agent_id=%s AND ip=%s",
                                (owner_user, agent_id, ip_m)
                            )
                            msg_ok = f"El equipo {nom_m} ({ip_m}) recuperó su hashrate: {hr_m} {unid}."
                            cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'HASHRATE_OK', %s, %s)",
                                        (owner_user, ip_m, msg_ok, ahora))
                            if alertas_on:
                                batch_recup_hr.append({
                                    'ip': ip_m, 'nombre': nom_m, 'modelo': mod_m,
                                    'hr': hr_m, 'unid': unid, 'temp': temp_m
                                })

                if temp_m >= umbral_t:
                    if prev_alerta_temp == 0:
                        if not alerta_en_enfriamiento(cur, owner_user, ip_m, 'TEMP_OK', 120):
                            cur.execute(
                                "UPDATE mineros_activos SET alerta_temp_disparada=1 WHERE owner=%s AND agent_id=%s AND ip=%s",
                                (owner_user, agent_id, ip_m)
                            )
                            msg_al = f"El equipo {nom_m} ({ip_m}) alcanzó {temp_m}°C (Límite: {umbral_t}°C)."
                            cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'TEMP', %s, %s)",
                                        (owner_user, ip_m, msg_al, ahora))
                            if alertas_on:
                                batch_temp_alta.append({
                                    'ip': ip_m, 'nombre': nom_m, 'modelo': mod_m,
                                    'temp': temp_m, 'umbral': umbral_t, 'hr': hr_m, 'unid': unid
                                })
                elif temp_m > 0 and temp_m <= (umbral_t - 5):
                    if prev_alerta_temp == 1:
                        if not alerta_en_enfriamiento(cur, owner_user, ip_m, 'TEMP', 120):
                            cur.execute(
                                "UPDATE mineros_activos SET alerta_temp_disparada=0 WHERE owner=%s AND agent_id=%s AND ip=%s",
                                (owner_user, agent_id, ip_m)
                            )
                            msg_temp_ok = f"El equipo {nom_m} ({ip_m}) estabilizó su temperatura a {temp_m}°C."
                            cur.execute("INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'TEMP_OK', %s, %s)",
                                        (owner_user, ip_m, msg_temp_ok, ahora))
                            if alertas_on:
                                batch_temp_ok.append({
                                    'ip': ip_m, 'nombre': nom_m, 'modelo': mod_m,
                                    'temp': temp_m, 'hr': hr_m, 'unid': unid
                                })
        except Exception as err_m:
            print(f"Error guardando minero {m.get('ip')}: {err_m}")

    # Limpiar dispositivos no-ASIC obsoletos de este agente/granja que ya no aparecen en el reporte actual
    ips_reportadas_set = {
        str(mp.get('ip') or '').strip()
        for mp in mineros_payload
        if isinstance(mp, dict) and str(mp.get('ip') or '').strip()
    }
    try:
        if ips_reportadas_set:
            cur.execute("""
                DELETE FROM mineros_descubiertos
                WHERE LOWER(owner)=LOWER(%s)
                  AND (agent_id=%s OR farm_id=%s)
                  AND COALESCE(es_asic, 0) = 0
                  AND NOT (ip = ANY(%s))
            """, (owner_user, agent_id, farm_id_efectivo, list(ips_reportadas_set)))
        else:
            cur.execute("""
                DELETE FROM mineros_descubiertos
                WHERE LOWER(owner)=LOWER(%s)
                  AND (agent_id=%s OR farm_id=%s)
                  AND COALESCE(es_asic, 0) = 0
            """, (owner_user, agent_id, farm_id_efectivo))
    except Exception as err_limp_noasic:
        print(f"Error limpiando no_asic obsoletos: {err_limp_noasic}")

    if alertas_on and tg_tok and tg_cid:
        if len(batch_caida_hr) == 1:
            it = batch_caida_hr[0]
            enviar_telegram(
                tg_tok, tg_cid,
                f"⚠️ <b>CAÍDA DE HASHRATE</b>\n"
                f"Minero: <b>{it['nombre']}</b> (<code>{it['ip']}</code>)\n"
                f"Modelo: {it['modelo']}\n"
                f"Hashrate actual: <b>{it['hr']} {it['unid']}</b> (Mínimo: {it['umbral']} {it['unid']})\n"
                f"Temperatura: <b>{it['temp']}°C</b>"
            )
        elif len(batch_caida_hr) >= 2:
            cant = len(batch_caida_hr)
            lineas = [
                f"⚠️ <b>CAÍDA DE HASHRATE COLECTIVA ({cant} equipos)</b>",
                f"🏭 Sede: <b>{nombre_sede_act}</b> ({ciudad_sede_act})",
                ""
            ]
            for it in batch_caida_hr[:15]:
                lineas.append(f"• <b>{it['nombre']}</b> (<code>{it['ip']}</code>): <b>{it['hr']} {it['unid']}</b> ({it['temp']}°C)")
            if cant > 15:
                lineas.append(f"<i>...y {cant - 15} equipo(s) más afectados.</i>")
            lineas.append("")
            lineas.append("⚡ <i>Diagnóstico: Posible corte de luz, breaker del rack disparado o fallo de switch/red.</i>")
            enviar_telegram(tg_tok, tg_cid, "\n".join(lineas))
            cur.execute(
                "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'HASHRATE_MASIVO', %s, %s)",
                (owner_user, farm_id_efectivo, f"Caída masiva de hashrate en {cant} equipos de sede {nombre_sede_act}.", ahora)
            )

        if len(batch_recup_hr) == 1:
            it = batch_recup_hr[0]
            enviar_telegram(
                tg_tok, tg_cid,
                f"🟢 <b>HASHRATE RECUPERADO</b>\n"
                f"Minero: <b>{it['nombre']}</b> (<code>{it['ip']}</code>)\n"
                f"Modelo: {it['modelo']}\n"
                f"Hashrate: <b>{it['hr']} {it['unid']}</b> (Normalizado)\n"
                f"Temperatura: <b>{it['temp']}°C</b>"
            )
        elif len(batch_recup_hr) >= 2:
            cant = len(batch_recup_hr)
            lineas = [
                f"🟢 <b>HASHRATE RECUPERADO ({cant} equipos restablecidos)</b>",
                f"🏭 Sede: <b>{nombre_sede_act}</b> ({ciudad_sede_act})",
                ""
            ]
            for it in batch_recup_hr[:15]:
                lineas.append(f"• <b>{it['nombre']}</b> (<code>{it['ip']}</code>): <b>{it['hr']} {it['unid']}</b> (Normalizado)")
            if cant > 15:
                lineas.append(f"<i>...y {cant - 15} equipo(s) más restablecidos.</i>")
            lineas.append("")
            lineas.append("✨ <i>Energía y hashrate normalizados en todos los equipos de la sede.</i>")
            enviar_telegram(tg_tok, tg_cid, "\n".join(lineas))
            cur.execute(
                "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'HASHRATE_OK_MASIVO', %s, %s)",
                (owner_user, farm_id_efectivo, f"Hashrate normalizado en {cant} equipos de sede {nombre_sede_act}.", ahora)
            )

        if len(batch_temp_alta) == 1:
            it = batch_temp_alta[0]
            enviar_telegram(
                tg_tok, tg_cid,
                f"🔥 <b>ALERTA DE TEMPERATURA</b>\n"
                f"Minero: <b>{it['nombre']}</b> (<code>{it['ip']}</code>)\n"
                f"Modelo: {it['modelo']}\n"
                f"Temperatura: <b>{it['temp']}°C</b> (Límite: {it['umbral']}°C)\n"
                f"Hashrate: {it['hr']} {it['unid']}"
            )
        elif len(batch_temp_alta) >= 2:
            cant = len(batch_temp_alta)
            lineas = [
                f"🔥 <b>ALERTA DE TEMPERATURA COLECTIVA ({cant} equipos)</b>",
                f"🏭 Sede: <b>{nombre_sede_act}</b> ({ciudad_sede_act})",
                ""
            ]
            for it in batch_temp_alta[:15]:
                lineas.append(f"• <b>{it['nombre']}</b> (<code>{it['ip']}</code>): <b>{it['temp']}°C</b> (Límite: {it['umbral']}°C)")
            if cant > 15:
                lineas.append(f"<i>...y {cant - 15} equipo(s) más sobrecalentados.</i>")
            lineas.append("")
            lineas.append("🚨 <i>Revisa ventilación general, extractores o climatización de la sala inmediatamente.</i>")
            enviar_telegram(tg_tok, tg_cid, "\n".join(lineas))
            cur.execute(
                "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, 'TEMP_MASIVA', %s, %s)",
                (owner_user, farm_id_efectivo, f"Sobrecalentamiento masivo en {cant} equipos de sede {nombre_sede_act}.", ahora)
            )

        if len(batch_temp_ok) == 1:
            it = batch_temp_ok[0]
            enviar_telegram(
                tg_tok, tg_cid,
                f"🟢 <b>TEMPERATURA NORMALIZADA</b>\n"
                f"Minero: <b>{it['nombre']}</b> (<code>{it['ip']}</code>)\n"
                f"Temperatura: <b>{it['temp']}°C</b> (Enfriado)\n"
                f"Hashrate: {it['hr']} {it['unid']}"
            )
        elif len(batch_temp_ok) >= 2:
            cant = len(batch_temp_ok)
            lineas = [
                f"🟢 <b>TEMPERATURA NORMALIZADA ({cant} equipos enfriados)</b>",
                f"🏭 Sede: <b>{nombre_sede_act}</b> ({ciudad_sede_act})",
                ""
            ]
            for it in batch_temp_ok[:15]:
                lineas.append(f"• <b>{it['nombre']}</b> (<code>{it['ip']}</code>): <b>{it['temp']}°C</b> (Enfriado)")
            if cant > 15:
                lineas.append(f"<i>...y {cant - 15} equipo(s) más normalizados.</i>")
            enviar_telegram(tg_tok, tg_cid, "\n".join(lineas))

        if len(batch_watchdog) == 1:
            it = batch_watchdog[0]
            if it['tipo'] == 'cuarentena':
                enviar_telegram(
                    tg_tok, tg_cid,
                    f"🔒 <b>WATCHDOG: MINERO EN CUARENTENA</b>\n"
                    f"Minero: <b>{it['nombre']}</b> (<code>{it['ip']}</code>)\n"
                    f"Motivo: <b>{it['motivo']}</b>\n"
                    f"Reinicios fallidos: {it['intento']}/{it['max']}\n"
                    f"Acción: Puesto en <b>REPOSO (Sleep)</b>."
                )
            else:
                enviar_telegram(
                    tg_tok, tg_cid,
                    f"🔄 <b>WATCHDOG: AUTO-REINICIO</b>\n"
                    f"Minero: <b>{it['nombre']}</b> (<code>{it['ip']}</code>)\n"
                    f"Motivo: <b>{it['motivo']}</b>\n"
                    f"Intento: {it['intento']} de {it['max']}"
                )
        elif len(batch_watchdog) >= 2:
            cant = len(batch_watchdog)
            lineas = [
                f"🔄 <b>WATCHDOG: ACCIÓN COLECTIVA ({cant} equipos)</b>",
                f"🏭 Sede: <b>{nombre_sede_act}</b> ({ciudad_sede_act})",
                ""
            ]
            for it in batch_watchdog[:15]:
                lineas.append(f"• <b>{it['nombre']}</b> (<code>{it['ip']}</code>): {'🔒 Cuarentena' if it['tipo']=='cuarentena' else '🔄 Reinicio'} ({it['motivo']})")
            if cant > 15:
                lineas.append(f"<i>...y {cant - 15} equipo(s) más.</i>")
            enviar_telegram(tg_tok, tg_cid, "\n".join(lineas))

    try:
        if (es_pro and limite_efectivo == 0) or omitidos_por_plan > 0 or (limite_efectivo > 0 and total_existentes < limite_efectivo):
            cur.execute("UPDATE usuarios SET mineros_omitidos=%s WHERE LOWER(username)=LOWER(%s)", (0 if (es_pro and limite_efectivo == 0) else omitidos_por_plan, owner_user))
    except:
        pass

    if ahora_ts - ultima_limpieza_bd > 3600:
        ultima_limpieza_bd = ahora_ts
        try:
            fecha_limite_30d = (ahora_dt - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
            fecha_limite_cads = (ahora_dt - timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
            fecha_limite_cmd = (ahora_dt - timedelta(days=2)).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("DELETE FROM historial_nube WHERE fecha < %s", (fecha_limite_30d,))
            cur.execute("UPDATE historial_nube SET cadenas=NULL WHERE fecha < %s AND cadenas IS NOT NULL", (fecha_limite_cads,))
            cur.execute("DELETE FROM registro_alertas WHERE fecha < %s", (fecha_limite_30d,))
            cur.execute("DELETE FROM cola_comandos WHERE estado='enviado' AND fecha < %s", (fecha_limite_cmd,))
        except Exception as err_clean:
            print(f"Error en limpieza automática BD: {err_clean}")

    ips_registradas_db = []
    miner_creds_map = {}
    try:
        # Devolver los ASICs activos de la sede/agente (o cuenta única si migró agent_id) + credenciales por IP
        if es_granja_unica:
            cur.execute("""
                SELECT ip, asic_user, asic_pass FROM mineros_activos
                WHERE LOWER(owner)=LOWER(%s)
            """, (owner_user,))
        else:
            cur.execute("""
                SELECT ip, asic_user, asic_pass FROM mineros_activos
                WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR (COALESCE(farm_id, '')='' AND agent_id=%s))
            """, (owner_user, farm_id_efectivo, agent_id))
        vistos_ips_resp = set()
        for r in (cur.fetchall() or []):
            ip_r = str(r.get('ip') or '').strip()
            if not ip_r:
                continue
            if ip_r not in vistos_ips_resp:
                vistos_ips_resp.add(ip_r)
                ips_registradas_db.append(ip_r)
            ap = str(r.get('asic_pass') or '').strip()
            au = str(r.get('asic_user') or 'root').strip() or 'root'
            if ap:
                miner_creds_map[ip_r] = {"user": au, "pass": ap}
        cur.execute("""
            SELECT ip, asic_user, asic_pass FROM mineros_descubiertos
            WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR agent_id=%s) AND COALESCE(asic_pass, '') != ''
        """, (owner_user, farm_id_efectivo, agent_id))
        for rd in (cur.fetchall() or []):
            ip_rd = str(rd.get('ip') or '').strip()
            ap_rd = str(rd.get('asic_pass') or '').strip()
            au_rd = str(rd.get('asic_user') or 'root').strip() or 'root'
            if ip_rd and ap_rd and ip_rd not in miner_creds_map:
                miner_creds_map[ip_rd] = {"user": au_rd, "pass": ap_rd}
    except Exception:
        pass

    return jsonify({
        "status": "ok",
        "guardados": guardados_ok,
        "omitidos_por_plan": omitidos_por_plan,
        "ordenes": ordenes,
        "mineros_ips": ips_registradas_db,
        "miner_creds": miner_creds_map,
        "miner_user": u_cfg.get('miner_user') or 'root',
        "miner_pass": u_cfg.get('miner_pass') or ''
    }), 200

@agente_bp.route('/api/panel/sedes', methods=['GET'])
@login_required
def api_panel_sedes():
    owner = session.get('usuario', 'Admin')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_columnas_cred_asic(cur)
    cur.execute("""
        SELECT COALESCE(NULLIF(agent_id, ''), 'default') AS agent_id,
               MAX(farm_city) AS ciudad,
               COUNT(*) AS total
        FROM mineros_activos
        WHERE owner=%s
        GROUP BY COALESCE(NULLIF(agent_id, ''), 'default')
        ORDER BY MAX(ultima_act) DESC
    """, (owner,))
    sedes = cur.fetchall() or []
    return jsonify({"ok": True, "sedes": sedes}), 200

@agente_bp.route('/api/panel/ping_pools', methods=['POST'])
@login_required
def api_panel_ping_pools():
    owner = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    agent_id = str(data.get('agent_id') or 'default').strip()[:40] or 'default'
    clave_log = f"PING-{agent_id}"
    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

    con = get_db()
    con.autocommit = True
    cur = con.cursor()
    cur.execute("DELETE FROM logs_mineros WHERE owner=%s AND ip=%s", (owner, clave_log))
    cur.execute(
        "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, 'ping_pools', 'pendiente', %s)",
        (owner, agent_id, clave_log, ahora)
    )
    return jsonify({"ok": True, "agent_id": agent_id, "clave_log": clave_log}), 200

@agente_bp.route('/api/panel/ping_pools_resultado', methods=['GET'])
@login_required
def api_panel_ping_pools_resultado():
    owner = session.get('usuario', 'Admin')
    agent_id = str(request.args.get('agent_id') or 'default').strip()[:40] or 'default'
    clave_log = f"PING-{agent_id}"

    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_columnas_cred_asic(cur)
    cur.execute(
        "SELECT contenido, fecha FROM logs_mineros WHERE owner=%s AND ip=%s LIMIT 1",
        (owner, clave_log)
    )
    row = cur.fetchone()
    if not row:
        return jsonify({"ok": False, "pendiente": True}), 200
    return jsonify({"ok": True, "contenido": row['contenido'], "fecha": row['fecha']}), 200

def _obtener_agentes_usuario(cur, owner):
    global _col_ag_desc_ok
    if not _col_ag_desc_ok:
        try:
            cur.execute("ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS desconectado INTEGER DEFAULT 0")
            _col_ag_desc_ok = True
        except Exception:
            pass
    cur.execute("""
        SELECT agent_id, farm_id, device_type, run_mode, brand, model, local_ip, subred, app_version, ultima_act,
               COALESCE(desconectado, 0) AS desconectado
        FROM agentes_conectados
        WHERE LOWER(owner)=LOWER(%s)
        ORDER BY ultima_act DESC
    """, (owner,))
    rows = cur.fetchall() or []

    if not rows:
        cur.execute("""
            SELECT COALESCE(NULLIF(agent_id, ''), farm_id) AS agent_id, farm_id,
                   device_type, run_mode, brand, model, local_ip, subred, app_version, ultima_act
            FROM granjas_sedes
            WHERE LOWER(owner)=LOWER(%s)
            ORDER BY ultima_act DESC
        """, (owner,))
        rows = cur.fetchall() or []

    lista = []
    for r in rows:
        ag_id_r = r.get('agent_id') or 'default'
        segs = calcular_segundos_desconectado(r.get('ultima_act') or '')
        tun_ok = tunel_esta_activo(owner, agent_id=ag_id_r, estricto=True)
        desc_flag = (a_int_seguro(r.get('desconectado'), 0) == 1)
        desc_mem = (segundos_desde_desconexion_ws(owner, ag_id_r) is not None)
        online = tun_ok or ((segs <= 180) and (not desc_flag) and (not desc_mem))
        lista.append({
            "agent_id": ag_id_r,
            "farm_id": r.get('farm_id') or ag_id_r or 'default',
            "nombre": _formatear_nombre_agente(r),
            "device_type": r.get('device_type') or 'Celular',
            "local_ip": r.get('local_ip') or '',
            "subred": r.get('subred') or '',
            "app_version": r.get('app_version') or '',
            "online": online,
            "hace": _formatear_hace_tiempo(segs),
            "ultima_act": r.get('ultima_act') or ''
        })
    return lista

@agente_bp.route('/api/escaner/iniciar', methods=['POST'])
@agente_bp.route('/api/agente/escanear_red', methods=['POST'])
@agente_bp.route('/api/app/escaner/iniciar', methods=['POST'])
def api_escaner_iniciar():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    owner = _resolver_owner_web_o_app(cur)
    if not owner:
        return (jsonify({"ok": False, "msg": "Sesión expirada"}), 401) if request.path.startswith('/api/app/') else redirect('/login')
    data = request.get_json(silent=True) or {}
    agent_id_filtro = str(data.get('agent_id') or '').strip()
    farm_id_filtro = str(data.get('farm_id') or '').strip()
    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

    cur.execute("""
        SELECT farm_id, nombre, ciudad, subred, agent_id
        FROM granjas_sedes
        WHERE LOWER(owner)=LOWER(%s)
        ORDER BY id ASC
    """, (owner,))
    granjas = cur.fetchall() or []
    granjas_map = {g['farm_id']: g for g in granjas}

    agentes = _obtener_agentes_usuario(cur, owner)
    agent_to_farm = {}
    for g in granjas:
        if g.get('agent_id'):
            agent_to_farm[g['agent_id']] = g['farm_id']
    for ag in agentes:
        if ag.get('farm_id') and ag['farm_id'] in granjas_map:
            agent_to_farm[ag['agent_id']] = ag['farm_id']
        elif ag['agent_id'] in agent_to_farm:
            ag['farm_id'] = agent_to_farm[ag['agent_id']]
        elif len(granjas) == 1:
            ag['farm_id'] = granjas[0]['farm_id']
            agent_to_farm[ag['agent_id']] = granjas[0]['farm_id']

    target_farm = granjas_map.get(farm_id_filtro) or {}
    target_subnet = str(target_farm.get('subred') or '').strip().replace('.x', '').rstrip('.')
    target_agent_id = str(target_farm.get('agent_id') or '').strip()

    farm_miners_agents = set()
    if farm_id_filtro:
        cur.execute("SELECT DISTINCT agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, farm_id_filtro))
        farm_miners_agents = {r['agent_id'] for r in cur.fetchall() if r.get('agent_id')}

    if agent_id_filtro:
        agentes = [a for a in agentes if a['agent_id'] == agent_id_filtro]
    elif farm_id_filtro:
        agentes_act = [
            a for a in agentes
            if a.get('farm_id') == farm_id_filtro
            or agent_to_farm.get(a.get('agent_id')) == farm_id_filtro
            or (target_agent_id and a.get('agent_id') == target_agent_id)
            or (a.get('agent_id') in farm_miners_agents and not a.get('farm_id'))
        ]
        agentes_farm = list(agentes_act)
        if not agentes_farm and len(agentes) == 1:
            agentes_farm = agentes
        if agentes_farm:
            agentes = agentes_farm

    online_ids = []
    routers_online = set()
    for ag in agentes:
        ag_id = ag.get('agent_id') or 'default'
        ok_ws = enviar_orden_tunel(owner, 'SCAN_NET', 'scan', agent_id=ag_id)
        estado = 'enviado' if ok_ws else 'pendiente'
        cur.execute(
            "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, 'SCAN_NET', 'scan', %s, %s)",
            (owner, ag_id, estado, ahora)
        )
        if ag.get('online'):
            online_ids.append(ag_id)
            routers_online.add(ag.get('farm_id') or ag_id)

    if not agentes:
        enviar_orden_tunel(owner, 'SCAN_NET', 'scan', agent_id='default')
        cur.execute(
            "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, 'default', 'SCAN_NET', 'scan', 'pendiente', %s)",
            (owner, ahora)
        )

    return jsonify({
        "ok": True,
        "agentes_online": online_ids,
        "routers_online": len(routers_online),
        "agentes": agentes
    }), 200

@agente_bp.route('/api/escaner/resultados', methods=['GET'])
@agente_bp.route('/api/app/escaner/resultados', methods=['GET'])
def api_escaner_resultados():
    farm_filtro = str(request.args.get('farm_id') or '').strip()
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    owner = _resolver_owner_web_o_app(cur)
    if not owner:
        return (jsonify({"ok": False, "msg": "Sesión expirada"}), 401) if request.path.startswith('/api/app/') else redirect('/login')
    _asegurar_columnas_cred_asic(cur)

    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s)", (owner,))
    u_cfg = cur.fetchone() or {}
    es_pro, limite_efectivo, dias_plan_tel = evaluar_plan_usuario(cur, u_cfg)
    _wd_permitido_plan = False if dias_plan_tel == 0 else tiene_watchdog(u_cfg)
    _pro_av_plan = False if dias_plan_tel == 0 else tiene_pro_avanzado(u_cfg)

    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (owner,))
    activos = deduplicar_mineros_activos(cur, owner, cur.fetchall(), limpiar_db=True)
    activos_por_ip = {r['ip']: r for r in activos}
    activos_por_farm_ip = {(r.get('farm_id') or '', r['ip']): r for r in activos}
    activos_por_agent_ip = {(r.get('agent_id') or '', r['ip']): r for r in activos}
    macs_activas = {normalizar_mac(r.get('mac')) for r in activos if normalizar_mac(r.get('mac'))}

    cur.execute("SELECT ip, farm_id, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (owner,))
    nombres_rows = cur.fetchall() or []
    nombres_map_farm = {(r.get('farm_id') or '', r['ip']): r['nombre'] for r in nombres_rows if r.get('nombre')}
    nombres_map = {r['ip']: r['nombre'] for r in nombres_rows if r.get('nombre')}

    cur.execute("""
        SELECT farm_id, nombre, ciudad, subred, agent_id
        FROM granjas_sedes
        WHERE LOWER(owner)=LOWER(%s)
        ORDER BY id ASC
    """, (owner,))
    granjas = cur.fetchall() or []
    granjas_map = {g['farm_id']: g for g in granjas}

    agentes = _obtener_agentes_usuario(cur, owner)
    agent_to_farm = {}
    for g in granjas:
        if g.get('agent_id'):
            agent_to_farm[g['agent_id']] = g['farm_id']
    for ag in agentes:
        if ag.get('farm_id') and ag['farm_id'] in granjas_map:
            agent_to_farm[ag['agent_id']] = ag['farm_id']
        elif ag['agent_id'] in agent_to_farm:
            ag['farm_id'] = agent_to_farm[ag['agent_id']]
        elif len(granjas) == 1:
            ag['farm_id'] = granjas[0]['farm_id']
            agent_to_farm[ag['agent_id']] = granjas[0]['farm_id']

    hace_reciente = (datetime.utcnow() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("""
        SELECT agent_id, farm_id, ip, mac, serial, marca, modelo, algoritmo, moneda,
               unidad, hashrate, temp_max, consumo_w, worker1, pool1, cred_defecto,
               asic_user, asic_pass, es_asic, ultima_act
        FROM mineros_descubiertos
        WHERE LOWER(owner)=LOWER(%s) AND ultima_act >= %s
        ORDER BY es_asic DESC, ultima_act DESC, ip ASC
    """, (owner, hace_reciente))
    descubiertos_raw = cur.fetchall() or []
    activos_por_mac = {normalizar_mac(r.get('mac')): r for r in activos if normalizar_mac(r.get('mac'))}

    grupos_dict = {}
    for g in granjas:
        fid = g['farm_id']
        grupos_dict[fid] = {
            "farm_id": fid,
            "farm_nombre": g.get('nombre') or fid,
            "ciudad": g.get('ciudad') or '',
            "subred": g.get('subred') or '',
            "agentes": [],
            "mineros": []
        }

    for ag in agentes:
        fid = ag.get('farm_id') or agent_to_farm.get(ag.get('agent_id')) or (granjas[0]['farm_id'] if len(granjas) == 1 else ag.get('agent_id') or 'default')
        if fid not in grupos_dict:
            grupos_dict[fid] = {
                "farm_id": fid,
                "farm_nombre": f"Granja ({fid})",
                "ciudad": "",
                "subred": ag.get('subred') or '',
                "agentes": [],
                "mineros": []
            }
        grupos_dict[fid]["agentes"].append(ag)

    farm_by_subnet = {}
    for g in granjas:
        s = str(g.get('subred') or '').strip().replace('.x', '').rstrip('.')
        if s:
            farm_by_subnet[s] = g['farm_id']

    target_farm_obj = granjas_map.get(farm_filtro) if farm_filtro else None
    target_farm_subnet = str(target_farm_obj.get('subred') or '').strip().replace('.x', '').rstrip('.') if target_farm_obj else ''
    target_farm_agent = str(target_farm_obj.get('agent_id') or '').strip() if target_farm_obj else ''

    vistos_ip_por_granja = set()
    vistos_mac_por_granja = set()
    vistos_global = set()
    usados_asic_preview = _obtener_nums_asic_usados(cur, owner)
    lista_final = []

    for d in descubiertos_raw:
        ip_d = str(d.get('ip') or '').strip()
        if not ip_d:
            continue
        mac_d = normalizar_mac(d.get('mac'))
        d_ag = str(d.get('agent_id') or 'default').strip()
        d_subnet = ip_d.rsplit('.', 1)[0] if '.' in ip_d else ''

        raw_fid = str(d.get('farm_id') or '').strip()
        if raw_fid and raw_fid in granjas_map:
            router_fid = raw_fid
        elif d_ag in agent_to_farm:
            router_fid = agent_to_farm[d_ag]
        elif d_subnet in farm_by_subnet:
            router_fid = farm_by_subnet[d_subnet]
        elif len(granjas) == 1:
            router_fid = granjas[0]['farm_id']
        else:
            router_fid = raw_fid or d_ag or 'default'

        if farm_filtro:
            coincide = (
                router_fid == farm_filtro
                or raw_fid == farm_filtro
                or (target_farm_subnet and d_subnet == target_farm_subnet)
                or (target_farm_agent and d_ag == target_farm_agent)
                or (len(granjas) <= 1)
            )
            if not coincide:
                continue
            router_fid = farm_filtro

        if (router_fid, ip_d) in vistos_ip_por_granja:
            continue

        if mac_d and (router_fid, mac_d) in vistos_mac_por_granja:
            continue

        vistos_ip_por_granja.add((router_fid, ip_d))
        if mac_d:
            vistos_mac_por_granja.add((router_fid, mac_d))

        modelo_d = str(d.get('modelo') or 'Antminer').strip()
        marca_d = str(d.get('marca') or '').strip()
        cred_d = str(d.get('cred_defecto') or '').strip()

        cred_info = determinar_credenciales_defecto(marca_d, modelo_d)
        if not marca_d:
            marca_d = cred_info['marca']
        if not cred_d:
            cred_d = f"{cred_info['user']} / {cred_info['pass']}"

        activo_row = (
            activos_por_agent_ip.get((d_ag, ip_d))
            or (activos_por_farm_ip.get((router_fid, ip_d)) if (not activos_por_farm_ip.get((router_fid, ip_d)) or activos_por_farm_ip.get((router_fid, ip_d), {}).get('agent_id') in ('', d_ag, 'default') or len(agentes) <= 1) else None)
            or (activos_por_ip.get(ip_d) if (len(granjas) <= 1 and len(agentes) <= 1) else None)
            or (activos_por_mac.get(mac_d) if mac_d else None)
        )
        ya_agregado = (activo_row is not None) or (bool(mac_d) and mac_d in macs_activas)

        nombre_guardado = nombres_map_farm.get((router_fid, ip_d)) or nombres_map.get(ip_d)
        if nombre_guardado:
            nombre_defecto = nombre_guardado
        elif not ya_agregado and int(d.get('es_asic') or 0) == 1:
            nombre_defecto = _siguiente_nombre_asic_desde_usados(usados_asic_preview)
        else:
            nombre_defecto = _extraer_nombre_desde_worker(d.get('worker1'), ip_d)

        eff_user = ''
        eff_pass = ''
        if activo_row and str(activo_row.get('asic_pass') or '').strip():
            eff_user = str(activo_row.get('asic_user') or '').strip() or 'root'
            eff_pass = str(activo_row.get('asic_pass') or '').strip()
        elif str(d.get('asic_pass') or '').strip():
            eff_user = str(d.get('asic_user') or '').strip() or 'root'
            eff_pass = str(d.get('asic_pass') or '').strip()
        else:
            eff_user = cred_info.get('user', 'root')
            eff_pass = cred_info.get('pass', 'root')

        cred_custom = bool(
            (activo_row and str(activo_row.get('asic_pass') or '').strip())
            or str(d.get('asic_pass') or '').strip()
        ) and (eff_user, eff_pass) != (cred_info.get('user', 'root'), cred_info.get('pass', 'root'))

        farm_asignada = (activo_row.get('farm_id') if activo_row and activo_row.get('farm_id') else '') or router_fid

        if router_fid not in grupos_dict:
            g_info = granjas_map.get(router_fid) or {}
            grupos_dict[router_fid] = {
                "farm_id": router_fid,
                "farm_nombre": g_info.get('nombre') or f"Granja ({router_fid})",
                "ciudad": g_info.get('ciudad') or '',
                "subred": g_info.get('subred') or '',
                "agentes": [],
                "mineros": []
            }

        es_asic_val = bool(a_int_seguro(d.get('es_asic'), 1) == 1) and ('no asic' not in modelo_d.lower()) and ('dispositivo de red' not in modelo_d.lower())

        item = {
            "ip": ip_d,
            "mac": normalizar_mac(d.get('mac')) or str(d.get('mac') or '-'),
            "hashrate": round(a_float_seguro(d.get('hashrate'), 0.0), 2),
            "temp_max": a_int_seguro(d.get('temp_max'), 0),
            "agent_id": d_ag,
            "farm_id": farm_asignada,
            "router_farm_id": router_fid,
            "marca": marca_d,
            "modelo": modelo_d,
            "algoritmo": d.get('algoritmo') or 'SHA-256',
            "moneda": d.get('moneda') or 'BTC',
            "cred_defecto": f"{eff_user} / {eff_pass}" if cred_custom else cred_d,
            "cred_user": eff_user,
            "cred_pass": eff_pass,
            "usuario": eff_user,
            "password": eff_pass,
            "cred_personalizada": cred_custom,
            "cred_alt": cred_info.get('alt', ''),
            "cred_nota": cred_info.get('nota', ''),
            "nombre": nombre_defecto,
            "es_asic": es_asic_val,
            "ultima_act": d.get('ultima_act') or '',
            "ya_agregado": ya_agregado
        }
        grupos_dict[router_fid]["mineros"].append(item)

        clave_global = (router_fid, ip_d)
        if clave_global not in vistos_global:
            vistos_global.add(clave_global)
            lista_final.append(item)

    grupos_lista = []
    for g in grupos_dict.values():
        if farm_filtro and g['farm_id'] != farm_filtro:
            continue
        g["mineros"].sort(key=lambda x: (0 if x.get('es_asic', True) else 1, 0 if not x['ya_agregado'] else 1, _ip_sort_tuple(x['ip'])))
        g["agentes"].sort(key=lambda a: (0 if a['online'] else 1, a['nombre']))
        g["online_count"] = sum(1 for a in g["agentes"] if a["online"])
        if g["agentes"] or g["mineros"] or (farm_filtro and g['farm_id'] == farm_filtro):
            grupos_lista.append(g)

    grupos_lista.sort(key=lambda g: (0 if g["online_count"] > 0 else 1, -len(g["mineros"]), g["farm_nombre"]))
    if farm_filtro:
        lista_final = [it for it in lista_final if it.get('router_farm_id') == farm_filtro or it.get('farm_id') == farm_filtro]
    lista_final.sort(key=lambda x: (0 if x.get('es_asic', True) else 1, 0 if not x['ya_agregado'] else 1, _ip_sort_tuple(x['ip'])))

    usados_asic_nums = set()
    for act in activos:
        ip_a = str(act.get('ip') or '')
        fid_a = str(act.get('farm_id') or '').strip()
        nom_a = str(nombres_map_farm.get((fid_a, ip_a)) or nombres_map.get(ip_a) or '').strip()
        m_a = re.match(r'^0*(\d+)$', nom_a)
        if m_a and int(m_a.group(1)) >= 1:
            usados_asic_nums.add(int(m_a.group(1)))
    for it_ex in lista_final:
        if it_ex.get('ya_agregado'):
            m_ex = re.match(r'^0*(\d+)$', str(it_ex.get('nombre') or '').strip())
            if m_ex and int(m_ex.group(1)) >= 1:
                usados_asic_nums.add(int(m_ex.group(1)))

    asignados_ids = set()
    for it_new in lista_final:
        if it_new.get('es_asic', True) and not it_new.get('ya_agregado'):
            it_new['nombre'] = _siguiente_nombre_asic_desde_usados(usados_asic_nums)
            asignados_ids.add(id(it_new))
    for g_it in grupos_lista:
        for m_new in g_it.get("mineros", []):
            if id(m_new) not in asignados_ids and m_new.get('es_asic', True) and not m_new.get('ya_agregado'):
                m_new['nombre'] = _siguiente_nombre_asic_desde_usados(usados_asic_nums)
                asignados_ids.add(id(m_new))

    return jsonify({
        "ok": True,
        "es_pro": bool(es_pro),
        "limite": limite_efectivo,
        "activos_count": len(activos),
        "routers_count": len(grupos_lista),
        "granjas": granjas,
        "agentes": agentes,
        "grupos": grupos_lista,
        "descubiertos": lista_final
    }), 200

@agente_bp.route('/api/escaner/blink', methods=['POST'])
@agente_bp.route('/api/app/escaner/blink', methods=['POST'])
def api_escaner_blink():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    owner = _resolver_owner_web_o_app(cur)
    if not owner:
        return (jsonify({"ok": False, "msg": "Sesión expirada"}), 401) if request.path.startswith('/api/app/') else redirect('/login')
    data = request.get_json(silent=True) or {}
    ip = str(data.get('ip') or '').strip()
    agent_id = str(data.get('agent_id') or 'default').strip() or 'default'
    cmd_blink = 'blink_off' if (data.get('encender') is False or str(data.get('accion') or '').strip().lower() == 'blink_off') else 'blink_on'
    if not ip:
        return jsonify({"ok": False, "msg": "IP requerida"}), 400

    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    ok_ws = enviar_orden_tunel(owner, ip, cmd_blink, agent_id=agent_id)
    estado = 'enviado' if ok_ws else 'pendiente'
    cur.execute(
        "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, %s, %s, %s)",
        (owner, agent_id, ip, cmd_blink, estado, ahora)
    )
    return jsonify({"ok": True, "ip": ip, "comando": cmd_blink, "enviado_tunel": bool(ok_ws)}), 200

def _obtener_header_ci(headers, nombre):
    return obtener_header_ci(headers, nombre)


def _construir_auth_header_asic(www_auth, method, uri_path, username, password):
    return construir_auth_header_asic(www_auth, method, uri_path, username, password)


def _verificar_acceso_http_asic(owner, ip_c, agent_id="", farm_id="", saved_user="root", saved_pass="", custom_user="", custom_pass="", marca="", fw_tipo="", strict_manual=False):
    """Verifica por túnel WS que el agente/usuario tenga contraseña HTTP válida en el ASIC."""
    uso_clave_manual = bool(strict_manual and (str(custom_pass or "").strip() or str(custom_user or "").strip()))
    if uso_clave_manual:
        candidatos = [(str(custom_user or saved_user or "root").strip() or "root", str(custom_pass or "").strip())]
    else:
        candidatos = []
        if str(custom_pass or "").strip():
            par_ui = (str(custom_user or saved_user or "root").strip() or "root", str(custom_pass).strip())
            candidatos.append(par_ui)
        if str(saved_pass or "").strip():
            par_srv = (str(saved_user or "root").strip() or "root", str(saved_pass).strip())
            if par_srv not in candidatos:
                candidatos.append(par_srv)
        for par_def in (("root", "root"), ("admin", "admin"), ("root", "admin")):
            if par_def not in candidatos:
                candidatos.append(par_def)

    rutas_cgi = ["/cgi-bin/get_system_info.cgi", "/cgi-bin/get_miner_conf.cgi", "/cgi-bin/stats.cgi"]
    vio_404_total = True

    for ruta_cgi in rutas_cgi:
        hdrs_probe = {"Authorization": "Basic aW52YWxpZDppbnZhbGlk"} if uso_clave_manual else None
        resp = enviar_peticion_proxy(
            owner, ip_c, "GET", ruta_cgi, headers=hdrs_probe,
            agent_id=agent_id, farm_id=farm_id, timeout=8.0
        )
        if not isinstance(resp, dict) or resp.get("error"):
            err_msg = str((resp or {}).get("error") or "No hay respuesta del agente local.")
            offline = ("ningún agente conectado" in err_msg.lower()) or ("perdió la conexión" in err_msg.lower())
            return {"ok": False, "agent_offline": offline, "auth_required": False, "msg": err_msg}

        st = a_int_seguro(resp.get("status"), 0)
        if st == 200:
            return {"ok": True}
        if st == 404:
            continue

        vio_404_total = False
        if st == 401:
            www_auth = _obtener_header_ci(resp.get("headers"), "WWW-Authenticate")
            if not www_auth:
                return {"ok": False, "auth_required": True, "msg": f"El ASIC {ip_c} rechazó la autenticación (401)."}
            for usr, pwd in candidatos:
                auth_hdr = _construir_auth_header_asic(www_auth, "GET", ruta_cgi, usr, pwd)
                if not auth_hdr:
                    continue
                resp_try = enviar_peticion_proxy(
                    owner, ip_c, "GET", ruta_cgi, headers={"Authorization": auth_hdr},
                    agent_id=agent_id, farm_id=farm_id, timeout=8.0
                )
                if isinstance(resp_try, dict) and a_int_seguro(resp_try.get("status"), 0) == 200:
                    return {"ok": True, "matched_user": usr, "matched_pass": pwd}
                # Refrescar nonce si la segunda respuesta devolvio nuevo 401
                if isinstance(resp_try, dict) and a_int_seguro(resp_try.get("status"), 0) == 401:
                    nuevo_www = _obtener_header_ci(resp_try.get("headers"), "WWW-Authenticate")
                    if nuevo_www:
                        www_auth = nuevo_www
            return {
                "ok": False,
                "auth_required": True,
                "msg": f"Contraseña incorrecta o requerida para el ASIC {ip_c} (HTTP 401)."
            }

    # Firmware tipo Vnish (/api/v1/unlock)
    if vio_404_total:
        for _, pwd in candidatos:
            body_vn = base64.b64encode(json.dumps({"pw": pwd}).encode("utf-8")).decode("ascii")
            resp_vn = enviar_peticion_proxy(
                owner, ip_c, "POST", "/api/v1/unlock",
                headers={"Content-Type": "application/json"},
                body_b64=body_vn,
                agent_id=agent_id, farm_id=farm_id, timeout=8.0
            )
            if not isinstance(resp_vn, dict) or resp_vn.get("error"):
                break
            st_vn = a_int_seguro(resp_vn.get("status"), 0)
            if st_vn == 200:
                return {"ok": True, "matched_pass": pwd}
            if st_vn == 404:
                break
            if st_vn in (400, 401, 403):
                vio_404_total = False
        if not vio_404_total:
            return {
                "ok": False,
                "auth_required": True,
                "msg": f"Contraseña incorrecta o requerida para el ASIC {ip_c}."
            }

    marca_l = str(marca or "").lower()
    if "whatsminer" in marca_l or "avalon" in marca_l:
        return {"ok": True}

    return {
        "ok": False,
        "auth_required": True,
        "msg": f"No se pudo verificar el acceso HTTP al ASIC {ip_c}."
    }


@agente_bp.route('/api/escaner/probar_credenciales', methods=['POST'])
@agente_bp.route('/api/app/escaner/probar_credenciales', methods=['POST'])
def api_escaner_probar_credenciales():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    owner = _resolver_owner_web_o_app(cur)
    if not owner:
        return (jsonify({"ok": False, "auth_error": True, "msg": "Sesión expirada"}), 401) if request.path.startswith('/api/app/') else redirect('/login')
    data = request.get_json(silent=True) or {}
    ip_c = str(data.get('ip') or '').strip()
    farm_id = str(data.get('farm_id') or '').strip()
    agent_id = str(data.get('agent_id') or '').strip() or 'default'
    usuario = str(data.get('usuario') or data.get('miner_user') or 'root').strip()[:40] or 'root'
    password = str(data.get('password') if data.get('password') is not None else (data.get('miner_pass') or '')).strip()[:80]

    if not ip_c:
        return jsonify({"ok": False, "auth_error": True, "auth_msg": "IP requerida", "msg": "IP requerida."}), 400

    cur.execute("SELECT miner_user, miner_pass FROM usuarios WHERE username=%s", (owner,))
    u_cfg = cur.fetchone() or {}
    saved_user = str(u_cfg.get('miner_user') or 'root').strip() or 'root'
    saved_pass = str(u_cfg.get('miner_pass') or '').strip()

    d = None
    if agent_id and agent_id != 'default':
        cur.execute("""
            SELECT marca, modelo, agent_id, farm_id FROM mineros_descubiertos
            WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s
            ORDER BY es_asic DESC, ultima_act DESC LIMIT 1
        """, (owner, ip_c, agent_id))
        d = cur.fetchone()
    if not d and farm_id:
        cur.execute("""
            SELECT marca, modelo, agent_id, farm_id FROM mineros_descubiertos
            WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s
            ORDER BY es_asic DESC, ultima_act DESC LIMIT 1
        """, (owner, ip_c, farm_id))
        d = cur.fetchone()
    if not d:
        cur.execute("""
            SELECT marca, modelo, agent_id, farm_id FROM mineros_descubiertos
            WHERE LOWER(owner)=LOWER(%s) AND ip=%s
            ORDER BY es_asic DESC, ultima_act DESC LIMIT 1
        """, (owner, ip_c))
        d = cur.fetchone()
    d = d or {}
    ag_chk = agent_id if agent_id != 'default' else (str(d.get('agent_id') or 'default').strip() or 'default')
    fid_chk = farm_id or str(d.get('farm_id') or ag_chk)

    verif = _verificar_acceso_http_asic(
        owner, ip_c, ag_chk, fid_chk,
        saved_user=saved_user, saved_pass=saved_pass,
        custom_user=usuario, custom_pass=password,
        marca=d.get('marca') or '', strict_manual=True
    )

    if not verif.get("ok"):
        if verif.get("agent_offline"):
            return jsonify({
                "ok": False,
                "auth_ok": False,
                "agent_offline": True,
                "msg": "El agente no está conectado en tiempo real para probar la clave."
            }), 503
        return jsonify({
            "ok": False,
            "auth_ok": False,
            "auth_error": True,
            "auth_msg": "Clave incorrecta",
            "msg": verif.get("msg") or f"Contraseña incorrecta para {ip_c}."
        }), 401

    _guardar_credenciales_asic(cur, owner, ip_c, usuario, password, farm_id=fid_chk, agent_id=ag_chk)
    if password and ((usuario, password) != ('root', 'root') or not saved_pass):
        try:
            cur.execute("UPDATE usuarios SET miner_user=%s, miner_pass=%s WHERE username=%s", (usuario, password, owner))
        except Exception:
            pass

    return jsonify({
        "ok": True,
        "auth_ok": True,
        "auth_error": False,
        "usuario": usuario,
        "password": password,
        "modelo": d.get('modelo') or '',
        "msg": f"Acceso verificado correctamente en {ip_c}."
    }), 200


@agente_bp.route('/api/escaner/agregar', methods=['POST'])
@agente_bp.route('/api/app/escaner/agregar', methods=['POST'])
def api_escaner_agregar():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    owner = _resolver_owner_web_o_app(cur)
    if not owner:
        return (jsonify({"ok": False, "msg": "Sesión expirada"}), 401) if request.path.startswith('/api/app/') else redirect('/login')
    data = request.get_json(silent=True) or {}

    items = data.get('items', [])
    eliminar_ips = data.get('eliminar_ips', [])
    top_user = str(data.get('miner_user') or '').strip()[:40]
    top_pass = str(data.get('miner_pass') or '').strip()[:80]
    guardar_credenciales = bool(data.get('guardar_credenciales', False))

    if not items and isinstance(data.get('ips'), list):
        f_def = str(data.get('farm_id') or '').strip()
        items = [{"ip": ip_x, "farm_id": f_def, "nombre": ""} for ip_x in data.get('ips')]

    if not items and not eliminar_ips:
        return jsonify({"ok": False, "msg": "No hay cambios para aplicar."}), 400
    if eliminar_ips:
        es_tec_agg = (str(session.get('rol') or '').lower() == 'tecnico')
        if not es_tec_agg:
            u_app_chk = _autenticar_usuario_app(cur)
            if u_app_chk and u_app_chk.get('_es_tecnico'):
                es_tec_agg = True
        if es_tec_agg:
            return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403

    _asegurar_columnas_cred_asic(cur)

    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s)", (owner,))
    u_cfg = cur.fetchone() or {}
    owner_canon = str(u_cfg.get('username') or owner).strip() or owner
    es_pro, limite_efectivo, dias_plan_tel = evaluar_plan_usuario(cur, u_cfg)
    _wd_permitido_plan = False if dias_plan_tel == 0 else tiene_watchdog(u_cfg)
    _pro_av_plan = False if dias_plan_tel == 0 else tiene_pro_avanzado(u_cfg)

    cur.execute("SELECT farm_id, agent_id, subred FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) ORDER BY id ASC", (owner_canon,))
    sedes_rows = cur.fetchall() or []
    granjas_ids = {str(g.get('farm_id') or '').strip() for g in sedes_rows if str(g.get('farm_id') or '').strip()}
    agent_to_farm = {}
    farm_by_subnet = {}
    for g in sedes_rows:
        g_fid = str(g.get('farm_id') or '').strip()
        g_ag = str(g.get('agent_id') or '').strip()
        g_sub = str(g.get('subred') or '').strip().replace('.x', '').rstrip('.')
        if g_ag and g_fid:
            agent_to_farm[g_ag] = g_fid
        if g_sub and g_fid:
            farm_by_subnet[g_sub] = g_fid
    agentes_rows = _obtener_agentes_usuario(cur, owner_canon)
    for ag in agentes_rows:
        ag_id_x = str(ag.get('agent_id') or '').strip()
        ag_fid_x = str(ag.get('farm_id') or '').strip()
        if ag_id_x and ag_fid_x and ag_fid_x in granjas_ids:
            agent_to_farm[ag_id_x] = ag_fid_x

    eliminados = 0
    for ip_del in (eliminar_ips or []):
        if isinstance(ip_del, dict):
            ip_c = str(ip_del.get('ip') or '').strip()
            fid_del = str(ip_del.get('farm_id') or '').strip()
        else:
            ip_c = str(ip_del or '').strip()
            fid_del = ''
        if not ip_c:
            continue

        filas_prev = []
        if fid_del:
            cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s", (owner_canon, ip_c, fid_del))
            filas_prev = cur.fetchall() or []
        if not filas_prev:
            cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner_canon, ip_c))
            filas_prev = cur.fetchall() or []

        macs_eliminadas = set()
        if not filas_prev:
            cur.execute("SELECT farm_id, mac FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner_canon, ip_c))
            r_desc_ex = cur.fetchone()
            mac_ex = r_desc_ex.get('mac') if r_desc_ex else ''
            fid_ex = fid_del or (r_desc_ex.get('farm_id') if r_desc_ex else '')
            _marcar_minero_excluido(cur, owner_canon, ip_c, fid_ex, mac_ex)
            if normalizar_mac(mac_ex):
                macs_eliminadas.add(normalizar_mac(mac_ex))
        else:
            for fp in filas_prev:
                _marcar_minero_excluido(cur, owner_canon, ip_c, fp.get('farm_id') or fid_del, fp.get('mac') or '')
                if normalizar_mac(fp.get('mac')):
                    macs_eliminadas.add(normalizar_mac(fp.get('mac')))

        eliminados_ip = 0
        if fid_del:
            cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s", (owner_canon, ip_c, fid_del))
            eliminados_ip += cur.rowcount
        if not fid_del or eliminados_ip == 0:
            cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner_canon, ip_c))
            eliminados_ip += cur.rowcount
        for mac_el in macs_eliminadas:
            cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(REPLACE(mac, ':', ''))=%s", (owner_canon, mac_el))
            eliminados_ip += cur.rowcount
        if eliminados_ip > 0:
            eliminados += 1

    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (owner_canon,))
    activos_all = deduplicar_mineros_activos(cur, owner_canon, cur.fetchall(), limpiar_db=True)
    existentes_farm_set = {(r.get('farm_id') or '', r['ip']) for r in activos_all}
    existentes_ag_set = {(r.get('agent_id') or '', r['ip']) for r in activos_all}
    existentes_mac_map = {}
    existentes_sn_map = {}
    for r_act in activos_all:
        rm = normalizar_mac(r_act.get('mac'))
        rs = normalizar_sn(r_act.get('serial'))
        if rm:
            existentes_mac_map[rm] = r_act
        if rs:
            existentes_sn_map[rs] = r_act
    total_actual = len(activos_all)

    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    agregados = 0
    actualizados = 0
    bloqueados = 0
    no_encontrados = 0
    saved_user = str(u_cfg.get('miner_user') or 'root').strip() or 'root'
    saved_pass = str(u_cfg.get('miner_pass') or '').strip()
    auth_failed_ips = []
    offline_failed_ips = []

    preparados = []
    nuevos_a_verificar = []

    for it in (items or []):
        ip_c = str(it.get('ip') or '').strip()
        if not ip_c:
            continue
        raw_nom_it = re.sub(r'\s*\(\.\d+\)$', '', str(it.get('nombre') or '')).strip()
        nombre_custom = sanitizar_nombre_minero(raw_nom_it, ip_defecto=ip_c) if raw_nom_it else ""
        farm_dest = str(it.get('farm_id') or '').strip()
        agent_src = str(it.get('agent_id') or '').strip()
        it_user = str(it.get('usuario') or it.get('miner_user') or top_user or '').strip()[:40]
        raw_pass = it.get('password') if it.get('password') is not None else (it.get('miner_pass') if it.get('miner_pass') is not None else top_pass)
        it_pass = str(raw_pass or '').strip()[:80]
        es_cred_manual = bool(it_pass and (it_user, it_pass) != ('root', 'root'))

        d = None
        if agent_src:
            cur.execute("""
                SELECT * FROM mineros_descubiertos
                WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s
                ORDER BY es_asic DESC, ultima_act DESC LIMIT 1
            """, (owner_canon, ip_c, agent_src))
            d = cur.fetchone()
        if not d and farm_dest:
            cur.execute("""
                SELECT * FROM mineros_descubiertos
                WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s
                ORDER BY es_asic DESC, ultima_act DESC LIMIT 1
            """, (owner_canon, ip_c, farm_dest))
            d = cur.fetchone()
        if not d:
            cur.execute("""
                SELECT * FROM mineros_descubiertos
                WHERE LOWER(owner)=LOWER(%s) AND ip=%s
                ORDER BY es_asic DESC, ultima_act DESC LIMIT 1
            """, (owner_canon, ip_c))
            d = cur.fetchone()

        ag_chk = str((d.get('agent_id') if d else '') or agent_src or 'default').strip() or 'default'
        ip_sub = ip_c.rsplit('.', 1)[0] if '.' in ip_c else ''
        d_fid = str(d.get('farm_id') or '').strip() if d else ''
        if farm_dest and (farm_dest in granjas_ids or not granjas_ids):
            fid_chk = farm_dest
        elif d_fid and d_fid in granjas_ids:
            fid_chk = d_fid
        elif ag_chk in agent_to_farm:
            fid_chk = agent_to_farm[ag_chk]
        elif ip_sub in farm_by_subnet:
            fid_chk = farm_by_subnet[ip_sub]
        elif len(granjas_ids) == 1:
            fid_chk = next(iter(granjas_ids))
        else:
            fid_chk = farm_dest or d_fid or ag_chk

        ya_existe = (fid_chk, ip_c) in existentes_farm_set or (ag_chk, ip_c) in existentes_ag_set
        if not ya_existe and not d:
            no_encontrados += 1
            continue

        entry = {
            "ip_c": ip_c,
            "nombre_custom": nombre_custom,
            "farm_dest": fid_chk,
            "agent_src": ag_chk,
            "ag_id": ag_chk,
            "f_id": fid_chk,
            "it_user": it_user,
            "it_pass": it_pass,
            "es_cred_manual": es_cred_manual,
            "ya_existe": ya_existe,
            "d": d or {},
        }
        preparados.append(entry)
        if not ya_existe:
            nuevos_a_verificar.append(entry)

    auth_resultados = {}
    if nuevos_a_verificar:
        workers = min(16, len(nuevos_a_verificar))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
            fut_map = {
                ex.submit(
                    _verificar_acceso_http_asic,
                    owner_canon,
                    ent["ip_c"],
                    ent["ag_id"],
                    ent["f_id"],
                    saved_user,
                    saved_pass,
                    ent["it_user"],
                    ent["it_pass"],
                    ent["d"].get("marca") or "",
                    "",
                    ent["es_cred_manual"],
                ): idx
                for idx, ent in enumerate(nuevos_a_verificar)
            }
            for fut, idx in fut_map.items():
                try:
                    auth_resultados[idx] = fut.result()
                except Exception as exc:
                    auth_resultados[idx] = {"ok": False, "auth_required": False, "msg": str(exc)}

    idx_nuevo = 0
    cred_guardada_nueva = None
    usados_asic_lote = None
    for ent in preparados:
        ip_c = ent["ip_c"]
        nombre_custom = ent["nombre_custom"]
        f_id = ent["f_id"]
        ag_id = ent["ag_id"]
        ya_existe = ent["ya_existe"]

        if not ya_existe:
            verif = auth_resultados.get(idx_nuevo, {"ok": False, "auth_required": True, "msg": "Verificación fallida."})
            idx_nuevo += 1
            if not verif.get("ok"):
                if verif.get("agent_offline"):
                    offline_failed_ips.append({"ip": ip_c, "msg": verif.get("msg") or "Agente desconectado."})
                else:
                    auth_failed_ips.append({
                        "ip": ip_c,
                        "farm_id": f_id,
                        "agent_id": ag_id,
                        "modelo": ent["d"].get("modelo") or "ASIC",
                        "usuario_sugerido": ent["it_user"] or saved_user or "root",
                    })
                continue

            if ent["it_pass"] and (ent["es_cred_manual"] or guardar_credenciales) and cred_guardada_nueva is None:
                cred_guardada_nueva = (ent["it_user"] or saved_user or "root", ent["it_pass"])

            eff_u = str(verif.get("matched_user") or ent["it_user"] or saved_user or "root").strip()[:40] or "root"
            eff_p = str(verif.get("matched_pass") or ent["it_pass"] or "").strip()[:80]

            d = ent["d"]
            modelo_res = str(verif.get("modelo") or d.get('modelo') or 'Antminer').strip()
            mac_n = normalizar_mac(d.get('mac'))
            sn_n = normalizar_sn(d.get('serial'))
            miner_uid = f"MAC:{mac_n}" if mac_n else (f"SN:{sn_n}" if sn_n else f"IP:{ag_id}:{ip_c}")

            prev_hw = existentes_mac_map.get(mac_n) if mac_n else (existentes_sn_map.get(sn_n) if sn_n else None)
            es_migracion_hw = bool(prev_hw and prev_hw['ip'] != ip_c)

            if not es_migracion_hw and limite_efectivo > 0 and (total_actual + agregados) >= limite_efectivo:
                bloqueados += 1
                continue

            _quitar_minero_excluido(cur, owner_canon, ip_c, f_id, mac_n)

            if es_migracion_hw:
                old_hw_ip = prev_hw['ip']
                old_hw_ag = str(prev_hw.get('agent_id') or 'default')
                cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s", (owner_canon, ag_id, ip_c))
                cur.execute(
                    "UPDATE mineros_activos SET ip=%s, agent_id=%s, farm_id=%s, miner_uid=%s, estado='online', ultima_act=%s WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s",
                    (ip_c, ag_id, f_id, miner_uid, ahora, owner_canon, old_hw_ag, old_hw_ip)
                )
                migrar_ip_en_tablas(cur, owner_canon, old_hw_ip, ip_c)
                cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND (agent_id=%s OR farm_id=%s)", (owner_canon, old_hw_ip, old_hw_ag, f_id))
                existentes_farm_set.discard((prev_hw.get('farm_id') or '', old_hw_ip))
                existentes_ag_set.discard((old_hw_ag, old_hw_ip))
                existentes_farm_set.add((f_id, ip_c))
                existentes_ag_set.add((ag_id, ip_c))
                actualizados += 1
            else:
                cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s AND owner != %s", (owner_canon, ag_id, ip_c, owner_canon))
                cur.execute("""
                    INSERT INTO mineros_activos (
                        ip, owner, agent_id, farm_id, miner_uid, modelo, algoritmo, moneda, unidad,
                        hashrate, hashrate_30m, temp_max, consumo_w, estado, ultima_act, errores,
                        pool1, worker1, pass1, mac, serial, firmware, fans, uptime,
                        asic_user, asic_pass
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, 'online', %s, 0,
                        %s, %s, '123', %s, %s, 'Stock', '0 / 0 RPM', 'Recién agregado',
                        %s, %s
                    )
                    ON CONFLICT (owner, agent_id, ip) DO UPDATE SET
                        farm_id=CASE WHEN EXCLUDED.farm_id != '' THEN EXCLUDED.farm_id ELSE mineros_activos.farm_id END,
                        modelo=CASE WHEN EXCLUDED.modelo != '' AND EXCLUDED.modelo != 'Antminer' THEN EXCLUDED.modelo ELSE mineros_activos.modelo END,
                        estado='online',
                        ultima_act=EXCLUDED.ultima_act,
                        asic_user=CASE WHEN EXCLUDED.asic_pass != '' THEN EXCLUDED.asic_user ELSE mineros_activos.asic_user END,
                        asic_pass=CASE WHEN EXCLUDED.asic_pass != '' THEN EXCLUDED.asic_pass ELSE mineros_activos.asic_pass END
                """, (
                    ip_c, owner_canon, ag_id, f_id, miner_uid,
                    modelo_res, d.get('algoritmo') or 'SHA-256',
                    d.get('moneda') or 'BTC', d.get('unidad') or 'TH/s',
                    a_float_seguro(d.get('hashrate'), 0.0), a_float_seguro(d.get('hashrate'), 0.0),
                    a_int_seguro(d.get('temp_max'), 0), a_float_seguro(d.get('consumo_w'), 0.0),
                    ahora, d.get('pool1') or '', d.get('worker1') or '',
                    d.get('mac') or '-', d.get('serial') or '-',
                    eff_u if eff_p else '', eff_p
                ))
                agregados += 1
                existentes_farm_set.add((f_id, ip_c))
                existentes_ag_set.add((ag_id, ip_c))
                if mac_n:
                    existentes_mac_map[mac_n] = {"ip": ip_c, "agent_id": ag_id, "farm_id": f_id}
                if sn_n:
                    existentes_sn_map[sn_n] = {"ip": ip_c, "agent_id": ag_id, "farm_id": f_id}

            if eff_p:
                _guardar_credenciales_asic(cur, owner_canon, ip_c, eff_u, eff_p, farm_id=f_id, agent_id=ag_id)
        else:
            _quitar_minero_excluido(cur, owner_canon, ip_c, f_id, '')
            cur.execute(
                "UPDATE mineros_activos SET farm_id=COALESCE(NULLIF(%s, ''), farm_id), estado='online', ultima_act=%s WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND (agent_id=%s OR farm_id=%s)",
                (f_id, ahora, owner_canon, ip_c, ag_id, f_id)
            )
            if cur.rowcount == 0:
                cur.execute(
                    "UPDATE mineros_activos SET farm_id=COALESCE(NULLIF(%s, ''), farm_id), estado='online', ultima_act=%s WHERE LOWER(owner)=LOWER(%s) AND ip=%s",
                    (f_id, ahora, owner_canon, ip_c)
                )
            if cur.rowcount > 0:
                actualizados += 1

        if not nombre_custom and not ya_existe:
            if usados_asic_lote is None:
                usados_asic_lote = _obtener_nums_asic_usados(cur, owner_canon)
            nombre_custom = _siguiente_nombre_asic_desde_usados(usados_asic_lote)
        if nombre_custom:
            cur.execute("DELETE FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND owner != %s", (owner_canon, ip_c, owner_canon))
            cur.execute("""
                INSERT INTO nombres_mineros (owner, farm_id, agent_id, ip, nombre)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (owner, ip) DO UPDATE SET nombre=EXCLUDED.nombre, farm_id=COALESCE(NULLIF(EXCLUDED.farm_id, ''), nombres_mineros.farm_id)
            """, (owner_canon, f_id, ag_id, ip_c, nombre_custom))

    if cred_guardada_nueva:
        try:
            cur.execute(
                "UPDATE usuarios SET miner_user=%s, miner_pass=%s WHERE LOWER(username)=LOWER(%s)",
                (cred_guardada_nueva[0], cred_guardada_nueva[1], owner_canon)
            )
        except Exception:
            pass

    if agregados == 0 and eliminados == 0 and actualizados == 0:
        if auth_failed_ips:
            prim_ip = auth_failed_ips[0]["ip"]
            msg_auth = (
                f"Contraseña incorrecta o requerida para el ASIC {prim_ip}."
                if len(auth_failed_ips) == 1
                else f"{len(auth_failed_ips)} ASIC(s) requieren contraseña HTTP válida para poder agregarse."
            )
            return jsonify({
                "ok": False,
                "auth_error": True,
                "auth_msg": "Clave incorrecta",
                "auth_required": True,
                "auth_failed_ips": auth_failed_ips,
                "msg": msg_auth,
                "agregados": 0,
            }), 401
        if offline_failed_ips:
            return jsonify({
                "ok": False,
                "agent_offline": True,
                "msg": "El agente de esta granja debe estar conectado en tiempo real para verificar la contraseña del ASIC.",
                "agregados": 0,
            }), 503
        if bloqueados > 0:
            if str(owner_canon).strip().lower() != 'admin':
                notificar_capacidad_web_async(
                    u_cfg.get('email') or '',
                    owner_canon,
                    motivo='limite',
                    limite_asics=limite_efectivo,
                    tg_token=u_cfg.get('tg_token') or '',
                    tg_chat_id=u_cfg.get('tg_chat_id') or '',
                )
            msg_lim = (
                f"Límite máximo de Administrador alcanzado ({limite_efectivo} ASICs)."
                if str(owner_canon).strip().lower() == 'admin'
                else f"Tu plan actual permite {limite_efectivo} mineros. Amplía tu capacidad en Planes para añadir más."
            )
            return jsonify({
                "ok": False,
                "limite_alcanzado": True,
                "limite": limite_efectivo,
                "activos_count": total_actual + agregados,
                "msg": msg_lim,
                "bloqueados": bloqueados
            }), 403
        if no_encontrados > 0 or items:
            return jsonify({
                "ok": False,
                "msg": "No se encontró el ASIC en el último escaneo. Pulsa Escanear Red Ahora e inténtalo nuevamente.",
                "agregados": 0,
                "actualizados": 0,
                "activos_count": total_actual,
                "limite": limite_efectivo,
            }), 404
        if eliminar_ips:
            return jsonify({
                "ok": False,
                "msg": "El ASIC ya no figuraba activo en esa granja.",
                "eliminados": 0,
                "activos_count": total_actual,
                "limite": limite_efectivo,
            }), 404

    if eliminados > 0 and bloqueados == 0:
        try:
            cur.execute("UPDATE usuarios SET mineros_omitidos=0 WHERE LOWER(username)=LOWER(%s) AND COALESCE(mineros_omitidos, 0) > 0", (owner_canon,))
        except Exception:
            pass

    activos_finales = total_actual + agregados
    return jsonify({
        "ok": True,
        "agregados": agregados,
        "eliminados": eliminados,
        "actualizados": actualizados,
        "bloqueados": bloqueados,
        "activos_count": activos_finales,
        "limite": limite_efectivo,
        "auth_required": bool(auth_failed_ips),
        "auth_failed_ips": auth_failed_ips,
        "credenciales_guardadas": bool(cred_guardada_nueva),
    }), 200


def _resolver_owner_web_o_app(cur):
    """Retorna el username propietario desde sesión web o desde X-API-KEY para endpoints compartidos."""
    usr_sess = session.get('usuario')
    if usr_sess:
        return str(usr_sess)
    u_app = _autenticar_usuario_app(cur)
    if u_app:
        return str(u_app.get('username') or '')
    return None


def _autenticar_usuario_app(cur):
    """Autentica peticiones nativas de la app mediante X-API-KEY, query/body api_key o sesión web."""
    api_k = (
        request.headers.get('X-API-KEY')
        or request.args.get('api_key')
        or (request.get_json(silent=True) or {}).get('api_key')
        or ''
    ).strip()
    if api_k:
        cur.execute("SELECT * FROM usuarios WHERE api_key=%s LIMIT 1", (api_k,))
        u = cur.fetchone()
        if u and a_int_seguro(u.get('suspendido'), 0) != 1:
            if str(u.get('rol') or 'owner').lower() == 'tecnico' and u.get('parent_owner'):
                cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (u['parent_owner'],))
                u_parent = cur.fetchone()
                if u_parent and a_int_seguro(u_parent.get('suspendido'), 0) != 1:
                    u_parent = dict(u_parent)
                    u_parent['_es_tecnico'] = True
                    return u_parent
                return None
            u = dict(u)
            u['_es_tecnico'] = (str(u.get('rol') or 'owner').lower() == 'tecnico')
            return u
    usr_sess = session.get('usuario')
    if usr_sess:
        cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_sess,))
        u = cur.fetchone()
        if u and a_int_seguro(u.get('suspendido'), 0) != 1:
            u = dict(u)
            u['_es_tecnico'] = (str(session.get('rol') or 'owner').lower() == 'tecnico')
            return u
    return None


@agente_bp.route('/api/app/dashboard', methods=['GET'])
def api_app_dashboard():
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada o API Key inválida"}), 401

    owner = u_row['username']
    tarifa_kwh = max(0.0, a_float_seguro(u_row.get('tarifa_kwh'), 0.0))
    comision_pool = min(100.0, max(0.0, a_float_seguro(u_row.get('comision_pool'), 0.0)))
    es_pro_u, limite_efectivo_u, pro_dias_u = evaluar_plan_usuario(cur, u_row)

    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (owner,))
    filas = deduplicar_mineros_activos(cur, owner, cur.fetchall(), limpiar_db=False)

    cur.execute("SELECT ip, farm_id, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (owner,))
    nombres_rows = cur.fetchall() or []
    nombres_dict_farm = {(r.get('farm_id') or '', r['ip']): r['nombre'] for r in nombres_rows if r.get('nombre')}
    nombres_dict = {row['ip']: row['nombre'] for row in nombres_rows if row.get('nombre')}

    cur.execute("SELECT * FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) ORDER BY id ASC", (owner,))
    sedes_db = cur.fetchall() or []
    sedes_dict = {str(s.get('farm_id') or '').strip(): s for s in sedes_db if str(s.get('farm_id') or '').strip()}

    agentes_por_farm = {}
    try:
        cur.execute("""
            SELECT agent_id, farm_id, device_type, run_mode, brand, model, local_ip, subred, app_version,
                   has_battery, battery_pct, charging, battery_temp_c, os_info,
                   COALESCE(desconectado, 0) AS desconectado, ultima_act
            FROM agentes_conectados
            WHERE LOWER(owner)=LOWER(%s)
            ORDER BY ultima_act DESC
        """, (owner,))
        for ag_r in (cur.fetchall() or []):
            ag_fid = str(ag_r.get('farm_id') or ag_r.get('agent_id') or '').strip()
            if ag_fid:
                agentes_por_farm.setdefault(ag_fid, []).append(ag_r)
    except Exception:
        pass

    datos_red = obtener_datos_red() or {}
    dif_t = a_float_seguro(datos_red.get('dificultad_t'), 0.0)
    precio_btc = a_float_seguro(datos_red.get('precio'), 0.0)
    recomp = a_float_seguro(datos_red.get('recompensa'), 3.125)

    sparklines_farm_ag_ip = {}
    sparklines_ag_ip = {}
    sparklines_ip = {}
    if filas:
        try:
            cutoff_sp = (datetime.utcnow() - timedelta(hours=6)).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("""
                SELECT ip, COALESCE(farm_id, '') AS farm_id, COALESCE(agent_id, 'default') AS agent_id,
                       LEFT(fecha, 15) AS slot10, AVG(hashrate) AS hr_avg
                FROM historial_nube
                WHERE owner=%s AND fecha >= %s AND hashrate > 0
                GROUP BY ip, COALESCE(farm_id, ''), COALESCE(agent_id, 'default'), LEFT(fecha, 15)
                ORDER BY slot10 ASC
            """, (owner, cutoff_sp))
            tmp_fai, tmp_ai, tmp_ip = {}, {}, {}
            for sp_r in (cur.fetchall() or []):
                sp_ip = str(sp_r.get('ip') or '').strip()
                sp_fid = str(sp_r.get('farm_id') or '').strip()
                sp_aid = str(sp_r.get('agent_id') or 'default').strip() or 'default'
                sp_hr = round(a_float_seguro(sp_r.get('hr_avg'), 0.0), 2)
                if not sp_ip or sp_hr <= 0.0:
                    continue
                tmp_fai.setdefault((sp_fid, sp_aid, sp_ip), []).append(sp_hr)
                tmp_ai.setdefault((sp_aid, sp_ip), []).append(sp_hr)
                tmp_ip.setdefault(sp_ip, []).append(sp_hr)

            def _compact_sp(vals, limit=14):
                if len(vals) <= limit:
                    return vals
                step = (len(vals) - 1) / float(limit - 1)
                return [vals[int(round(i * step))] for i in range(limit)]

            sparklines_farm_ag_ip = {k: _compact_sp(v) for k, v in tmp_fai.items()}
            sparklines_ag_ip = {k: _compact_sp(v) for k, v in tmp_ai.items()}
            sparklines_ip = {k: _compact_sp(v) for k, v in tmp_ip.items()}
        except Exception:
            try:
                con.rollback()
            except Exception:
                pass

    lista_mineros = []
    tot_ht, tot_kt, tot_gt, tot_cw, tot_ig, tot_neto = 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
    temp_pico_flota = 0
    cont = {'total': len(filas), 'online': 0, 'minando': 0, 'sleep': 0, 'offline': 0, 'alerta_temp': 0, 'alerta_hw': 0}
    stats_granja = {}

    for m in filas:
        ip = m['ip']
        mod = m.get('modelo') or 'Antminer'
        algo = m.get('algoritmo') or ('Equihash' if 'z15' in str(mod).lower() else 'SHA-256')
        mon = m.get('moneda') or ('ZEC' if algo == 'Equihash' else 'BTC')
        unidad = m.get('unidad') or ('kSol/s' if 'z15' in str(mod).lower() else 'TH/s')
        unidad_efi = "J/kSol" if unidad == "kSol/s" else ("J/GH" if unidad == "GH/s" else "J/TH")
        ag_id = str(m.get('agent_id') or 'default').strip() or 'default'
        fid = str(m.get('farm_id') or ag_id).strip() or 'default'
        nombre = nombres_dict_farm.get((m.get('farm_id') or '', ip)) or nombres_dict_farm.get((fid, ip)) or nombre_inteligente_minero(ip, nombres_dict, m.get('worker1'))
        sede_info = sedes_dict.get(fid) or {}
        granja_nombre = str(sede_info.get('nombre') or '').strip()
        if not granja_nombre:
            ciudad_m = str(sede_info.get('ciudad') or m.get('farm_city') or '').strip()
            granja_nombre = f"Granja {ciudad_m} ({fid})" if ciudad_m else (f"Granja ({fid})" if fid != 'default' else "Granja Principal")

        es_sleep = bool(
            str(m.get('prot_sleep_desde') or '').strip()
            or 'sleep' in str(m.get('prot_motivo') or '').lower()
            or str(m.get('estado') or '').lower() == 'sleep'
        )
        segs = calcular_segundos_desconectado(m.get('ultima_act'))
        es_online = (segs < 300) and (not es_fila_fantasma_sin_telemetria(m))
        hr = a_float_seguro(m.get('hashrate'), 0.0) if es_online else 0.0
        esta_minando = es_online and (not es_sleep) and hr > 0
        hr_30m = a_float_seguro(m.get('hashrate_30m'), hr) if esta_minando else 0.0
        t_max = a_int_seguro(m.get('temp_max'), 0) if es_online else 0
        if t_max >= 150 or t_max < 0:
            t_max = 0
        t_amb = a_int_seguro(m.get('temp_amb'), 0) if es_online else 0
        if t_amb >= 120 or t_amb < -40:
            t_amb = 0
        cons_w = a_float_seguro(m.get('consumo_w'), 0.0) if esta_minando else 0.0
        err_hw = a_int_seguro(m.get('errores'), 0) if es_online else 0
        efi = round(cons_w / hr, 2) if esta_minando else 0.0
        if efi > 1000:
            efi = round(efi / 1000.0, 2)

        try:
            cads = json.loads(m['cadenas']) if m.get('cadenas') else []
        except Exception:
            cads = []
        placas_activas = len(cads) if es_online else 0
        chips_totales = sum(a_int_seguro(c.get('chips'), 0) for c in cads) if es_online else 0

        acc1 = a_int_seguro(m.get('acc1'), 0)
        rej1 = a_int_seguro(m.get('rej1'), 0)
        tot_shares = acc1 + rej1
        pct_rej = round((rej1 / tot_shares) * 100, 2) if tot_shares > 0 else 0.0

        gan_usd = 0.0
        ing_d = 0.0
        if esta_minando and unidad == 'TH/s' and algo == 'SHA-256' and dif_t > 0:
            btc_d = ((hr * recomp * 86400.0) / (dif_t * 4294967296.0)) * (1.0 - comision_pool / 100.0)
            ing_d = btc_d * precio_btc
            cost_d = (max(0.0, cons_w) / 1000.0) * 24.0 * tarifa_kwh
            gan_usd = round(ing_d - cost_d, 2)
            tot_ig += ing_d
            tot_neto += (ing_d - cost_d)

        if es_online:
            cont['online'] += 1
            if es_sleep:
                cont['sleep'] += 1
            elif hr > 0:
                cont['minando'] += 1
                if unidad == 'TH/s' and algo == 'SHA-256':
                    tot_ht += hr
                elif unidad == 'kSol/s':
                    tot_kt += hr
                elif unidad == 'GH/s':
                    tot_gt += hr
                tot_cw += cons_w
            temp_pico_flota = max(temp_pico_flota, t_max)
            if t_max >= 75:
                cont['alerta_temp'] += 1
            if err_hw > 50 or pct_rej > 1.5:
                cont['alerta_hw'] += 1
        else:
            cont['offline'] += 1

        sg = stats_granja.setdefault(fid, {'total': 0, 'online': 0, 'sleep': 0, 'hr_th': 0.0, 'cw': 0.0, 'temp_max': 0, 'gan_usd': 0.0, 'ing_usd': 0.0, 'lat': 0.0, 'lon': 0.0, 'nombre': granja_nombre})
        sg['total'] += 1
        m_lat = a_float_seguro(m.get('farm_lat'), 0.0)
        m_lon = a_float_seguro(m.get('farm_lon'), 0.0)
        if abs(sg.get('lat', 0.0)) < 0.001 and abs(m_lat) > 0.001:
            sg['lat'] = m_lat
            sg['lon'] = m_lon
        if es_online:
            sg['online'] += 1
            if es_sleep:
                sg['sleep'] += 1
            if t_max > sg['temp_max']:
                sg['temp_max'] = t_max
            if esta_minando:
                sg['cw'] += cons_w
                sg['gan_usd'] += gan_usd
                sg['ing_usd'] += ing_d
                if unidad == 'TH/s':
                    sg['hr_th'] += hr

        uptime_txt = (
            'Modo Reposo' if es_sleep else (m.get('uptime') or 'En línea')
        ) if es_online else (f"Hace {int(segs // 60)}m" if segs < 99999 else "Sin conexión")

        raw_sp = (
            sparklines_farm_ag_ip.get((fid, ag_id, ip))
            or sparklines_farm_ag_ip.get((m.get('farm_id') or '', ag_id, ip))
            or sparklines_ag_ip.get((ag_id, ip))
            or sparklines_ip.get(ip)
            or []
        ) if es_online else []
        if es_online and esta_minando and hr > 0:
            sp_vals = list(raw_sp[-13:]) if len(raw_sp) >= 14 else list(raw_sp)
            if not sp_vals and hr_30m > 0:
                sp_vals = [round(hr_30m, 2)]
            sp_vals.append(round(hr, 2))
        else:
            sp_vals = []

        lista_mineros.append({
            "ip": ip, "nombre": nombre, "modelo": mod,
            "farm_id": fid, "agent_id": ag_id, "granja_nombre": granja_nombre,
            "algoritmo": algo, "moneda": mon, "unidad": unidad, "unidad_efi": unidad_efi,
            "online": es_online, "es_sleep": es_sleep, "minando": esta_minando,
            "segs_desconectado": int(segs) if segs < 999999 else 999999,
            "uptime": uptime_txt, "hashrate": round(hr, 2), "hashrate_30m": round(hr_30m, 2),
            "sparkline": sp_vals,
            "consumo_kw": round(cons_w / 1000.0, 2), "eficiencia": efi,
            "temp_max": t_max, "temp_amb": t_amb, "errores": err_hw,
            "fans": m.get('fans') or '0 / 0 RPM',
            "placas_activas": placas_activas, "chips_totales": chips_totales,
            "pool1": m.get('pool1') or '-', "worker1": m.get('worker1') or '-',
            "pool2": m.get('pool2') or '', "pool3": m.get('pool3') or '',
            "status1": m.get('status1') or ('Alive' if m.get('pool1') else 'Dead'),
            "acc1": acc1, "rej1": rej1, "pct_rej": pct_rej,
            "ganancia_dia_usd": gan_usd, "ingreso_dia_usd": round(ing_d, 2),
            "mac": m.get('mac') or '-', "firmware": m.get('firmware') or '-',
            "corte_activo": bool(a_int_seguro(m.get('corte_activo'), 0) == 1),
            "corte_temp": a_int_seguro(m.get('corte_temp'), 85),
            "watchdog_activo": bool(a_int_seguro(m.get('watchdog_activo'), 1) == 1),
            "wd_cuarentena": bool(a_int_seguro(m.get('wd_cuarentena'), 0) == 1),
            "hostname": str(m.get('hostname') or f"Antminer{ip.split('.')[-1]}"),
            "net_proto": str(m.get('net_proto') or 'Static'),
            "netmask": str(m.get('netmask') or '255.255.255.0'),
            "gateway": str(m.get('gateway') or ''),
            "dns": str(m.get('dns') or '8.8.8.8')
        })

    lista_granjas = []
    todos_fids = list(dict.fromkeys(list(sedes_dict.keys()) + list(stats_granja.keys())))
    for fid in todos_fids:
        s = sedes_dict.get(fid) or {}
        sg = stats_granja.get(fid) or {'total': 0, 'online': 0, 'sleep': 0, 'hr_th': 0.0, 'cw': 0.0, 'temp_max': 0, 'nombre': str(s.get('nombre') or f'Granja ({fid})')}
        lista_ag = []
        vistos = set()
        for ag_r in agentes_por_farm.get(fid, []):
            ag_id_i = str(ag_r.get('agent_id') or '').strip()
            if not ag_id_i or ag_id_i in vistos:
                continue
            vistos.add(ag_id_i)
            com_i, _ = resolver_nombre_dispositivo(str(ag_r.get('brand') or ''), str(ag_r.get('model') or ''), str(ag_r.get('device_type') or 'Desconocido'))
            tun_i = tunel_esta_activo(owner, agent_id=ag_id_i, estricto=True)
            segs_i = calcular_segundos_desconectado(ag_r.get('ultima_act')) if ag_r.get('ultima_act') else 999999
            desc_flag_i = (a_int_seguro(ag_r.get('desconectado'), 0) == 1)
            desc_mem_i = (segundos_desde_desconexion_ws(owner, ag_id_i) is not None)
            online_i = tun_i or ((segs_i < 180) and (not desc_flag_i) and (not desc_mem_i))
            rm_raw_i = str(ag_r.get('run_mode') or 'Agente').strip()
            rm_norm_i = 'App Android' if 'apk' in rm_raw_i.lower() else (rm_raw_i or 'Agente')
            lista_ag.append({
                "agent_id": ag_id_i,
                "device": com_i,
                "device_type": str(ag_r.get('device_type') or ''),
                "run_mode": rm_norm_i,
                "online": online_i,
                "tunel_activo": tun_i,
                "battery_pct": a_int_seguro(ag_r.get('battery_pct'), -1),
                "charging": bool(a_int_seguro(ag_r.get('charging'), 0) == 1),
                "battery_temp_c": round(a_float_seguro(ag_r.get('battery_temp_c'), 0.0), 1),
                "local_ip": str(ag_r.get('local_ip') or ''),
                "app_version": str(ag_r.get('app_version') or ''),
                "ultima_act": str(ag_r.get('ultima_act') or '')
            })
        kw_sede = round(a_float_seguro(sg.get('cw'), 0.0) / 1000.0, 2)
        tarifa_sede = max(0.0, a_float_seguro(s.get('tarifa_kwh'), tarifa_kwh))
        lat_sede = a_float_seguro(s.get('farm_lat'), 0.0)
        lon_sede = a_float_seguro(s.get('farm_lon'), 0.0)
        if abs(lat_sede) < 0.001 and abs(a_float_seguro(sg.get('lat'), 0.0)) > 0.001:
            lat_sede = a_float_seguro(sg.get('lat'), 0.0)
            lon_sede = a_float_seguro(sg.get('lon'), 0.0)
        ag_pref = next((a for a in lista_ag if a.get('online') or a.get('tunel_activo')), (lista_ag[0] if lista_ag else None))
        lista_granjas.append({
            "farm_id": fid,
            "agent_id": str((ag_pref or {}).get('agent_id') or s.get('agent_id') or ''),
            "nombre": str(s.get('nombre') or sg.get('nombre') or f"Granja ({fid})"),
            "ciudad": str(s.get('ciudad') or ''),
            "pais": str(s.get('pais') or ''),
            "lat": lat_sede,
            "lon": lon_sede,
            "subred": str(s.get('subred') or ''),
            "gateway": str(s.get('gateway') or ''),
            "router_mac": str(s.get('router_mac') or ''),
            "notas": str(s.get('notas') or ''),
            "cap_kw": round(a_float_seguro(s.get('cap_kw'), 50.0), 1),
            "tarifa_kwh": tarifa_sede,
            "consumo_kw": kw_sede,
            "costo_dia_usd": round(kw_sede * 24.0 * tarifa_sede, 2),
            "ganancia_dia_usd": round(a_float_seguro(sg.get('gan_usd'), 0.0), 2),
            "ingreso_dia_usd": round(a_float_seguro(sg.get('ing_usd'), 0.0), 2),
            "temp_max": a_int_seguro(sg.get('temp_max'), 0),
            "todos_sleep": bool(sg['online'] > 0 and sg.get('sleep', 0) >= sg['online']),
            "total": sg['total'],
            "online": sg['online'],
            "hashrate_th": round(sg['hr_th'], 1),
            "agentes": lista_ag
        })

    alertas_recientes = []
    try:
        cur.execute(
            "SELECT id, ip, tipo, mensaje, fecha FROM registro_alertas WHERE LOWER(owner)=LOWER(%s) ORDER BY id DESC LIMIT 25",
            (owner,)
        )
        for al in (cur.fetchall() or []):
            alertas_recientes.append({
                "id": a_int_seguro(al.get('id'), 0),
                "ip": str(al.get('ip') or ''),
                "tipo": str(al.get('tipo') or 'INFO'),
                "mensaje": str(al.get('mensaje') or ''),
                "fecha": str(al.get('fecha') or '')
            })
    except Exception:
        pass

    efi_media = round(tot_cw / tot_ht, 2) if tot_ht > 0 else 0.0
    if efi_media > 1000:
        efi_media = round(efi_media / 1000.0, 2)

    is_admin_u = (str(owner).strip().lower() == 'admin' and not u_row.get('_es_tecnico'))
    tiene_wd_u = False if pro_dias_u == 0 else tiene_watchdog(u_row)
    es_pro_av_u = False if pro_dias_u == 0 else tiene_pro_avanzado(u_row)
    es_prueba_u = False if pro_dias_u == 0 else es_prueba_pro_activa(u_row)
    granjas_max_u = 999 if (is_admin_u or limite_efectivo_u > 20) else (1 if limite_efectivo_u <= 4 else (2 if limite_efectivo_u <= 10 else 5))
    plan_detalle_u = (
        f"Admin ({limite_efectivo_u} ASICs)" if is_admin_u
        else ('Prueba Pro' if es_prueba_u else ('Gratis' if limite_efectivo_u <= 4 else ('Inicio' if limite_efectivo_u <= 10 else ('Pro' if limite_efectivo_u <= 20 else f"Personalizado ({limite_efectivo_u} ASICs)"))))
    )
    saldo_u = round(a_float_seguro(u_row.get('saldo'), 0.0), 2)
    pro_hasta_u = str(u_row.get('pro_hasta') or '').strip()[:10]

    return jsonify({
        "ok": True,
        "ts": int(time.time()),
        "usuario": {
            "username": owner,
            "email": str(u_row.get('email') or ''),
            "email_verificado": bool(a_int_seguro(u_row.get('email_verificado'), 1) == 1),
            "email_envio_activo": bool(email_transporte_activo()),
            "rol": "tecnico" if u_row.get('_es_tecnico') else "owner",
            "es_admin": bool(is_admin_u),
            "totp_activo": bool(a_int_seguro(u_row.get('totp_activo'), 0) == 1),
            "plan": 'Prueba Pro' if es_prueba_u else ('Pro' if es_pro_av_u else ('Inicio' if tiene_wd_u else 'Gratis')),
            "plan_detalle": plan_detalle_u,
            "saldo_usdt": saldo_u,
            "pro_hasta": pro_hasta_u,
            "granjas_max": granjas_max_u,
            "granjas_usadas": max(len(lista_granjas), 1 if cont['total'] > 0 else 0),
            "es_pro": bool(es_pro_av_u),
            "es_pro_avanzado": bool(es_pro_av_u),
            "tiene_watchdog": bool(tiene_wd_u),
            "es_prueba_pro": bool(es_prueba_u),
            "pro_dias": pro_dias_u,
            "limite_efectivo": limite_efectivo_u,
            "tarifa_kwh": tarifa_kwh,
            "comision_pool": comision_pool,
            "miner_user": str(u_row.get('miner_user') or 'root'),
            "alertas_activas": bool(a_int_seguro(u_row.get('alertas_activas'), 0) == 1),
            "tg_configurado": bool(str(u_row.get('tg_token') or '').strip() and str(u_row.get('tg_chat_id') or '').strip()),
            "tg_chat_id": str(u_row.get('tg_chat_id') or ''),
            "wd_activo": bool(a_int_seguro(u_row.get('wd_activo'), 0) == 1),
            "prot_activo": bool(a_int_seguro(u_row.get('prot_activo'), 0) == 1),
            "curt_activo": bool(a_int_seguro(u_row.get('curt_activo'), 0) == 1),
            "umbral_temp": a_int_seguro(u_row.get('umbral_temp'), 80),
            "umbral_hr": a_float_seguro(u_row.get('umbral_hr'), 50.0)
        },
        "red": {
            "precio_btc": round(precio_btc, 2),
            "dificultad_t": round(dif_t, 2),
            "recompensa": recomp,
            "red_ehs": a_float_seguro(datos_red.get('red_ehs'), 1050.0)
        },
        "resumen": {
            "total": cont['total'],
            "online": cont['online'],
            "minando": cont['minando'],
            "sleep": cont['sleep'],
            "offline": cont['offline'],
            "alerta_temp": cont['alerta_temp'],
            "alerta_hw": cont['alerta_hw'],
            "hashrate_th": round(tot_ht, 1),
            "ksol_total": round(tot_kt, 1),
            "ghs_total": round(tot_gt, 1),
            "consumo_kw": round(tot_cw / 1000.0, 2),
            "efi_media": efi_media,
            "temp_max": temp_pico_flota,
            "ingreso_dia_usd": round(tot_ig, 2),
            "ganancia_dia_usd": round(tot_neto, 2),
            "ingreso_mes_usd": round(tot_ig * 30.0, 2),
            "ganancia_mes_usd": round(tot_neto * 30.0, 2)
        },
        "granjas": lista_granjas,
        "mineros": lista_mineros,
        "alertas_recientes": alertas_recientes
    }), 200


@agente_bp.route('/api/app/minero/<ip>', methods=['GET'])
def api_app_minero(ip):
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada o API Key inválida"}), 401

    owner = u_row['username']
    plan_actual = str(u_row.get('plan') or 'Gratis')
    pro_hasta = str(u_row.get('pro_hasta') or '')
    rango = request.args.get('rango', '24h').strip().lower()
    farm_filtro = request.args.get('farm', '').strip()
    agent_filtro = request.args.get('agent', '').strip()

    if farm_filtro:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip, farm_filtro))
    elif agent_filtro:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip, agent_filtro))
    else:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip))
    m = cur.fetchone()
    if not m:
        return jsonify({"ok": False, "msg": "Minero no encontrado"}), 404

    fid_actual = str(m.get('farm_id') or '').strip()
    ag_actual = str(m.get('agent_id') or 'default').strip() or 'default'

    cur.execute("SELECT farm_id, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip))
    n_rows = cur.fetchall() or []
    nombre_exact = next((str(r.get('nombre') or '').strip() for r in n_rows if str(r.get('farm_id') or '').strip() == fid_actual and r.get('nombre')), '')
    nombre_any = next((str(r.get('nombre') or '').strip() for r in n_rows if r.get('nombre')), '')
    nombres_dict = {ip: (nombre_exact or nombre_any)} if (nombre_exact or nombre_any) else {}
    nombre_minero = nombre_inteligente_minero(ip, nombres_dict, m.get('worker1'))

    es_pro_hist, _, dias_hist = evaluar_plan_usuario(cur, u_row)
    es_pro = False if dias_hist == 0 else (es_pro_hist or es_cuenta_pro(owner, plan_actual, pro_hasta, u_row.get('limite_mineros')))
    es_wd_hist = False if dias_hist == 0 else tiene_watchdog(u_row)
    if rango == '1h':
        limite_hist = 120
        paso_seg = 60
        horas_ventana = 1
    elif rango == '6h':
        limite_hist = 600
        paso_seg = 60
        horas_ventana = 6
    elif rango == '30d' and es_pro:
        limite_hist = 95000
        paso_seg = 900
        horas_ventana = 30 * 24
    elif rango in ('7d', '30d') and (es_pro or es_wd_hist):
        limite_hist = 45000
        paso_seg = 300
        horas_ventana = 7 * 24
    else:
        rango = '24h'
        limite_hist = 3000
        paso_seg = 60
        horas_ventana = 24

    cutoff_fecha = (datetime.utcnow() - timedelta(hours=horas_ventana)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("""
        SELECT fecha, hashrate, temp_max, temp_amb, errores, cadenas
        FROM (
            SELECT id, fecha, hashrate, temp_max, temp_amb, errores, cadenas
            FROM historial_nube
            WHERE owner=%s AND ip=%s AND (farm_id=%s OR agent_id=%s OR (farm_id='' AND agent_id='default'))
              AND fecha >= %s
            ORDER BY id DESC
            LIMIT %s
        ) sub
        ORDER BY id ASC
    """, (owner, ip, fid_actual, ag_actual, cutoff_fecha, limite_hist))
    rows = cur.fetchall() or []

    mod_cool_low = f"{m.get('modelo') or ''} {m.get('fans') or ''}".lower()
    es_hydro_app = any(k in mod_cool_low for k in ('hyd', 'hydro', 'water', 'inmers', 'immers', 'm33', 'm53', 'm63'))

    buckets = {}
    bucket_order = []
    prev_err = None
    for idx, h in enumerate(rows):
        tot_err = a_int_seguro(h.get('errores'), 0)
        if idx == 0 and len(rows) > 1:
            prev_err = tot_err
            continue
        try:
            ts = calendar.timegm(datetime.strptime(h['fecha'], "%Y-%m-%d %H:%M:%S").timetuple())
        except Exception:
            continue
        diff_err = 0 if prev_err is None else max(0, tot_err - prev_err if tot_err >= prev_err else tot_err)
        prev_err = tot_err
        hr_h = a_float_seguro(h.get('hashrate'), 0.0)
        t_h = a_int_seguro(h.get('temp_max'), 0)
        if t_h >= 150 or t_h < 0:
            t_h = 0
        if hr_h == 0.0 and t_h <= 5:
            continue
        ta_h = a_int_seguro(h.get('temp_amb'), 0)
        amb_h = ta_h if 0 < ta_h < 120 else None
        if hr_h <= 0:
            diff_err = 0

        tmin_h = None
        cads_h = []
        if h.get('cadenas'):
            try:
                c_list_h = json.loads(h['cadenas'])
                vals_tp = []
                for idx_c, c_item in enumerate(c_list_h or []):
                    tp_c = a_int_seguro((c_item or {}).get('temp_p'), 0)
                    tc_c = a_int_seguro((c_item or {}).get('temp_c'), 0)
                    id_c = a_int_seguro((c_item or {}).get('id'), idx_c)
                    if (0 < tc_c < 150) or (0 < tp_c < 150):
                        cads_h.append([id_c, tc_c if 0 < tc_c < 150 else 0, tp_c if 0 < tp_c < 150 else 0])
                    if 10 < tp_c < 150:
                        vals_tp.append(tp_c)
                    elif 10 < tc_c < 150:
                        vals_tp.append(max(15, tc_c - 6))
                if vals_tp:
                    tmin_h = max(vals_tp) if es_hydro_app else min(vals_tp)
            except Exception:
                pass

        b_ts = (ts // paso_seg) * paso_seg if paso_seg > 60 else (ts // 60) * 60
        b = buckets.get(b_ts)
        if b is None:
            buckets[b_ts] = {"hr_sum": hr_h if hr_h > 0 else 0.0, "hr_cnt": 1 if hr_h > 0 else 0, "temp": t_h, "amb": amb_h, "err": diff_err, "temp_min": tmin_h, "cads": cads_h}
            bucket_order.append(b_ts)
        else:
            if hr_h > 0:
                b["hr_sum"] += hr_h
                b["hr_cnt"] += 1
            if t_h > b["temp"]:
                b["temp"] = t_h
            if amb_h is not None:
                b["amb"] = amb_h
            if tmin_h is not None:
                b["temp_min"] = tmin_h
            if cads_h:
                b["cads"] = cads_h
            b["err"] += diff_err

    puntos = []
    for b_ts in bucket_order:
        b = buckets[b_ts]
        hr_avg = round(b["hr_sum"] / b["hr_cnt"], 2) if b["hr_cnt"] > 0 else 0.0
        puntos.append([b_ts, hr_avg, b["temp"], b["amb"], b["err"], b["temp_min"], b["cads"]])

    mod_str = str(m.get('modelo') or 'Antminer')
    algo_val = str(m.get('algoritmo') or ('Equihash' if 'z15' in mod_str.lower() else 'SHA-256'))
    mon_val = str(m.get('moneda') or ('ZEC' if algo_val == 'Equihash' else 'BTC'))
    un_hr = str(m.get('unidad') or ('kSol/s' if 'z15' in mod_str.lower() else 'TH/s'))
    un_efi = "J/kSol" if un_hr == "kSol/s" else ("J/GH" if un_hr == "GH/s" else "J/TH")
    segs = calcular_segundos_desconectado(m.get('ultima_act'))
    es_online = (segs < 300) and (not es_fila_fantasma_sin_telemetria(m))
    es_sleep = bool(
        str(m.get('prot_sleep_desde') or '').strip()
        or 'sleep' in str(m.get('prot_motivo') or '').lower()
        or str(m.get('estado') or '').lower() == 'sleep'
    )
    hr_val = a_float_seguro(m.get('hashrate'), 0.0) if es_online else 0.0
    hr_30m_val = a_float_seguro(m.get('hashrate_30m'), hr_val) if (es_online and hr_val > 0) else 0.0
    t_val = a_int_seguro(m.get('temp_max'), 0) if es_online else 0
    if t_val >= 150 or t_val < 0:
        t_val = 0
    t_amb_val = a_int_seguro(m.get('temp_amb'), 0) if es_online else 0
    if t_amb_val >= 120 or t_amb_val < -40:
        t_amb_val = 0
    c_val = a_float_seguro(m.get('consumo_w'), 0.0) if (es_online and hr_val > 0) else 0.0
    efi_val = round(c_val / hr_val, 2) if hr_val > 0 else 0.0
    if efi_val > 1000:
        efi_val = round(efi_val / 1000.0, 2)
    try:
        cadenas = json.loads(m['cadenas']) if m.get('cadenas') else []
    except Exception:
        cadenas = []

    tun_ok = tunel_esta_activo(owner, agent_id=ag_actual, estricto=True) or tunel_esta_activo(owner, agent_id=ag_actual)
    marca_raw = str(m.get('marca') or '').strip()
    cred_def = determinar_credenciales_defecto(marca_raw, mod_str)
    marca_m = normalizar_fabricante_marca(marca_raw, mod_str)
    cred_u = str(m.get('asic_user') or '').strip() or str(u_row.get('miner_user') or cred_def.get('user') or 'root')
    cred_p = str(m.get('asic_pass') or '').strip() or str(u_row.get('miner_pass') or cred_def.get('pass') or 'root')

    pools = []
    for idx_p in (1, 2, 3):
        p_url = str(m.get(f'pool{idx_p}') or '').strip()
        pools.append({
            "idx": idx_p,
            "url": p_url or '-',
            "worker": str(m.get(f'worker{idx_p}') or '-').strip() or '-',
            "pass": str(m.get(f'pass{idx_p}') or '123').strip() or '123',
            "status": str(m.get(f'status{idx_p}') or ('Alive' if p_url and p_url != '-' else 'Dead')),
            "acc": a_int_seguro(m.get(f'acc{idx_p}'), 0),
            "rej": a_int_seguro(m.get(f'rej{idx_p}'), 0)
        })

    workers_sugeridos = []
    try:
        cur.execute("""
            SELECT ip, COALESCE(farm_id, '') AS farm_id, worker1, worker2, worker3
            FROM mineros_activos
            WHERE LOWER(owner)=LOWER(%s)
        """, (owner,))
        filas_wk = cur.fetchall() or []
        ocupados_otros = set()
        grupos_wk = {}
        for r_wk in filas_wk:
            es_mismo = (str(r_wk.get('ip') or '').strip() == ip and str(r_wk.get('farm_id') or '').strip() == fid_actual)
            for cw in ('worker1', 'worker2', 'worker3'):
                wv = str(r_wk.get(cw) or '').strip()
                if not wv or wv in ('-', 'None', 'null'):
                    continue
                if not es_mismo:
                    ocupados_otros.add(wv.lower())
            wp = str(r_wk.get('worker1') or '').strip()
            if not wp or wp in ('-', 'None', 'null'):
                continue
            mn = re.match(r'^(.+?)([._-])(\d+)$', wp)
            if mn:
                bw, sw, nw, ww = mn.group(1).strip(), mn.group(2), int(mn.group(3)), len(mn.group(3))
            else:
                bw, sw, nw, ww = wp, '.', 0, 3
            kw = bw.lower()
            if kw not in grupos_wk:
                grupos_wk[kw] = {'base': bw, 'sep': sw, 'max_num': nw, 'width': ww, 'con_num': bool(mn)}
            else:
                gw = grupos_wk[kw]
                if nw > gw['max_num']:
                    gw['max_num'] = nw
                if bool(mn) and not gw['con_num']:
                    gw['sep'], gw['width'], gw['con_num'] = sw, ww, True
                elif bool(mn) and ww > gw['width']:
                    gw['width'] = ww
        for gw in grupos_wk.values():
            cn = gw['max_num'] + 1 if gw['max_num'] > 0 else 1
            wu = max(gw['width'], len(str(cn)))
            cw_cand = f"{gw['base']}{gw['sep'] or '.'}{str(cn).zfill(wu)}"
            for _ in range(250):
                if cw_cand.lower() not in ocupados_otros:
                    break
                cn += 1
                wu = max(gw['width'], len(str(cn)))
                cw_cand = f"{gw['base']}{gw['sep'] or '.'}{str(cn).zfill(wu)}"
            if cw_cand.lower() not in ocupados_otros:
                workers_sugeridos.append(cw_cand)
    except Exception:
        workers_sugeridos = []

    farm_city_val = str(m.get('farm_city') or '').strip()
    farm_lat_val = a_float_seguro(m.get('farm_lat'), 0.0)
    farm_lon_val = a_float_seguro(m.get('farm_lon'), 0.0)
    if (not farm_city_val) or (abs(farm_lat_val) < 0.001 and abs(farm_lon_val) < 0.001):
        try:
            cur.execute(
                "SELECT ciudad, farm_lat, farm_lon FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR agent_id=%s) ORDER BY id ASC LIMIT 1",
                (owner, fid_actual, ag_actual)
            )
            gs_geo = cur.fetchone()
            if gs_geo:
                if not farm_city_val:
                    farm_city_val = str(gs_geo.get('ciudad') or '').strip()
                if abs(farm_lat_val) < 0.001 and abs(farm_lon_val) < 0.001:
                    gs_lat = a_float_seguro(gs_geo.get('farm_lat'), 0.0)
                    gs_lon = a_float_seguro(gs_geo.get('farm_lon'), 0.0)
                    if abs(gs_lat) > 0.001 or abs(gs_lon) > 0.001:
                        farm_lat_val = gs_lat
                        farm_lon_val = gs_lon
        except Exception:
            pass
    if not farm_city_val:
        farm_city_val = 'Santa Cruz de la Sierra'
    if abs(farm_lat_val) < 0.001 and abs(farm_lon_val) < 0.001:
        farm_lat_val = -17.7833
        farm_lon_val = -63.1821

    err_24h = 0
    last_point_ts = 0
    try:
        cur.execute("""
            SELECT MAX(fecha) AS ultima_f
            FROM historial_nube
            WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND (farm_id=%s OR agent_id=%s OR (farm_id='' AND agent_id='default'))
        """, (owner, ip, fid_actual, ag_actual))
        uf_row = cur.fetchone()
        max_f_str = str((uf_row or {}).get('ultima_f') or '').strip()
        if max_f_str:
            dt_ref_24h = datetime.strptime(max_f_str[:19], "%Y-%m-%d %H:%M:%S")
            last_point_ts = int(calendar.timegm(dt_ref_24h.timetuple()))
            lim_24h_str = (dt_ref_24h - timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("""
                SELECT hashrate, errores
                FROM historial_nube
                WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND (farm_id=%s OR agent_id=%s OR (farm_id='' AND agent_id='default'))
                  AND fecha >= %s
                ORDER BY id ASC
            """, (owner, ip, fid_actual, ag_actual, lim_24h_str))
            prev_e24 = None
            for idx24, r24 in enumerate(cur.fetchall() or []):
                te24 = a_int_seguro(r24.get('errores'), 0)
                if idx24 == 0:
                    prev_e24 = te24
                    continue
                d24 = max(0, te24 - prev_e24 if te24 >= prev_e24 else te24)
                prev_e24 = te24
                if a_float_seguro(r24.get('hashrate'), 0.0) > 0.0:
                    err_24h += d24
    except Exception:
        err_24h = 0

    return jsonify({
        "ok": True,
        "ts": int(time.time()),
        "rango": rango,
        "paso_seg": paso_seg,
        "minero": {
            "ip": ip, "nombre": nombre_minero, "modelo": mod_str, "marca": marca_m,
            "cred_user": cred_u, "cred_pass": cred_p,
            "farm_id": fid_actual, "agent_id": ag_actual,
            "farm_city": farm_city_val, "farm_lat": farm_lat_val, "farm_lon": farm_lon_val,
            "algoritmo": algo_val, "moneda": mon_val, "unidad": un_hr, "unidad_efi": un_efi,
            "online": es_online, "es_sleep": es_sleep, "tunel_activo": bool(tun_ok),
            "hashrate": round(hr_val, 2), "hashrate_30m": round(hr_30m_val, 2),
            "temp_max": t_val, "temp_amb": t_amb_val,
            "consumo_kw": round(c_val / 1000.0, 2), "eficiencia": efi_val,
            "errores": a_int_seguro(m.get('errores'), 0),
            "err_24h": err_24h,
            "last_point_ts": last_point_ts,
            "fans": str(m.get('fans') or '0 / 0 RPM'),
            "uptime": 'Modo Reposo' if es_sleep else (str(m.get('uptime') or 'En línea') if es_online else 'Desconectado'),
            "mac": str(m.get('mac') or '-'), "serial": str(m.get('serial') or '-'),
            "firmware": str(m.get('firmware') or 'Desconocido'),
            "hostname": str(m.get('hostname') or f"Antminer{ip.split('.')[-1]}"),
            "net_proto": str(m.get('net_proto') or 'Static'),
            "netmask": str(m.get('netmask') or '255.255.255.0'),
            "gateway": str(m.get('gateway') or ''),
            "dns": str(m.get('dns') or '8.8.8.8'),
            "corte_activo": bool(a_int_seguro(m.get('corte_activo'), 0) == 1),
            "corte_temp": a_int_seguro(m.get('corte_temp'), 85),
            "watchdog_activo": bool(a_int_seguro(m.get('watchdog_activo'), 1) == 1),
            "wd_cuarentena": bool(a_int_seguro(m.get('wd_cuarentena'), 0) == 1),
            "cadenas": cadenas,
            "pools": pools,
            "workers_sugeridos": workers_sugeridos[:6]
        },
        "puntos": puntos
    }), 200


def _normalizar_comando_app(accion, data):
    """Traduce acciones de la app nativa al protocolo unificado de cola_comandos / WS."""
    a = str(accion or '').strip().lower()
    mapa_simple = {
        'restart': 'restart', 'reboot': 'restart',
        'sleep': 'sleep', 'dormir': 'sleep', 'reposo': 'sleep',
        'normal': 'normal', 'wake': 'normal', 'reanudar': 'normal',
        'blink': 'blink_on', 'blink_on': 'blink_on', 'blink_off': 'blink_off',
        'reset': 'reset', 'scan': 'scan',
        'get_log': 'get_log', 'hlog': 'hlog', 'clog': 'clog', 'dlog': 'dlog',
        'profile_low': 'profile|low', 'profile|low': 'profile|low',
        'profile_normal': 'profile|normal', 'profile|normal': 'profile|normal',
        'profile_high': 'profile|high', 'profile|high': 'profile|high'
    }
    if a in mapa_simple:
        return mapa_simple[a]
    if a == 'guardar_pools':
        vals = [str(data.get(k, d)).replace('|', '').strip() for k, d in (
            ('u1', ''), ('w1', ''), ('p1', '123'),
            ('u2', ''), ('w2', ''), ('p2', '123'),
            ('u3', ''), ('w3', ''), ('p3', '123')
        )]
        if not vals[0]:
            return None
        return "guardar_pools|" + "|".join(vals)
    if a == 'set_network':
        host = str(data.get('host', 'Antminer')).replace('|', '').strip() or 'Antminer'
        proto = str(data.get('proto', '2')).replace('|', '').strip()
        if proto not in ('1', '2'):
            proto = '1' if proto.lower() == 'dhcp' else '2'
        nip = str(data.get('nip') or data.get('ip') or '').replace('|', '').strip()
        mask = str(data.get('mask', '255.255.255.0')).replace('|', '').strip() or '255.255.255.0'
        gw = str(data.get('gw', '192.168.0.1')).replace('|', '').strip() or '192.168.0.1'
        dns = str(data.get('dns', '8.8.8.8')).replace('|', '').strip() or '8.8.8.8'
        return f"set_network|{host}|{proto}|{nip}|{mask}|{gw}|{dns}"
    return None


def _ejecutar_comando_asic_app(cur, owner, ip, cmd_str, ag_id, data=None, ahora=None):
    ahora = ahora or datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    data = data or {}
    ag_scope = str(ag_id or 'default').strip() or 'default'
    where_scope = "LOWER(owner)=LOWER(%s) AND ip=%s AND (agent_id=%s OR agent_id='default')"
    if cmd_str == 'sleep':
        cur.execute(f"UPDATE mineros_activos SET prot_sleep_desde=%s, prot_motivo='sleep', estado='sleep' WHERE {where_scope}", (ahora, owner, ip, ag_scope))
    elif cmd_str == 'normal':
        cur.execute(f"UPDATE mineros_activos SET prot_sleep_desde='', prot_motivo='', estado='online' WHERE {where_scope}", (owner, ip, ag_scope))
    elif cmd_str == 'reset':
        cur.execute(f"DELETE FROM mineros_descubiertos WHERE {where_scope}", (owner, ip, ag_scope))
        cur.execute(f"UPDATE mineros_activos SET estado='offline', net_proto='DHCP', ultima_act='' WHERE {where_scope}", (owner, ip, ag_scope))
    elif cmd_str.startswith('guardar_pools|'):
        partes = cmd_str.split('|')
        if len(partes) >= 10:
            cur.execute(
                f"UPDATE mineros_activos SET pool1=%s, worker1=%s, pass1=%s, pool2=%s, worker2=%s, pass2=%s, pool3=%s, worker3=%s, pass3=%s WHERE {where_scope}",
                (partes[1], partes[2], partes[3], partes[4], partes[5], partes[6], partes[7], partes[8], partes[9], owner, ip, ag_scope)
            )
    elif cmd_str.startswith('set_network|'):
        partes = cmd_str.split('|')
        if len(partes) >= 7:
            cur.execute(
                f"UPDATE mineros_activos SET hostname=%s, net_proto=%s, netmask=%s, gateway=%s, dns=%s WHERE {where_scope}",
                (partes[1], 'DHCP' if partes[2] == '1' else 'Static', partes[4], partes[5], partes[6], owner, ip, ag_scope)
            )

    ok_ws = enviar_orden_tunel(owner, ip, cmd_str, agent_id=ag_id)
    estado = 'enviado' if ok_ws else 'pendiente'
    cur.execute(
        "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, %s, %s, %s)",
        (owner, ag_id, ip, cmd_str, estado, ahora)
    )
    tipo_ev = {
        'restart': 'CMD_RESTART', 'sleep': 'CMD_SLEEP', 'normal': 'CMD_NORMAL',
        'blink_on': 'CMD_BLINK', 'blink_off': 'CMD_BLINK', 'reset': 'CMD_RESET',
        'profile|low': 'CMD_PROFILE', 'profile|normal': 'CMD_PROFILE', 'profile|high': 'CMD_PROFILE'
    }.get(cmd_str)
    if tipo_ev:
        try:
            cur.execute(
                "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, %s, %s, %s)",
                (owner, ip, tipo_ev, f"App Móvil ejecutó [{cmd_str}] en {ip}", ahora)
            )
        except Exception:
            pass
    return ok_ws


@agente_bp.route('/api/app/minero/<ip>/comando', methods=['POST'])
def api_app_minero_comando(ip):
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada o API Key inválida"}), 401

    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    accion = str(data.get('comando') or data.get('accion') or '').strip().lower()
    if u_row.get('_es_tecnico') and accion in ('guardar_pools', 'reset', 'set_network', 'change_pass', 'flash_firmware'):
        return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
    if accion == 'set_network' and not data.get('nip'):
        data = dict(data)
        data['nip'] = ip
    cmd_str = _normalizar_comando_app(accion, data)
    if not cmd_str:
        return jsonify({"ok": False, "msg": "Comando no soportado"}), 400

    req_ag = str(data.get('agent_id') or '').strip()
    req_fid = str(data.get('farm_id') or '').strip()
    m_row = None
    if req_ag:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip, req_ag))
        m_row = cur.fetchone()
    if not m_row and req_fid:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip, req_fid))
        m_row = cur.fetchone()
    if not m_row:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip))
        m_row = cur.fetchone()
    if not m_row:
        return jsonify({"ok": False, "msg": "Minero no pertenece a esta cuenta"}), 404
    if not asic_esta_online(m_row):
        return jsonify({
            "ok": False,
            "offline": True,
            "msg": f"El ASIC {ip} está desconectado. Enciéndelo o revisa su cable Ethernet antes de cambiar pools, red o enviar comandos."
        }), 409

    ag_id = str(req_ag or m_row.get('agent_id') or 'default').strip() or 'default'
    ok_ws = _ejecutar_comando_asic_app(cur, owner, ip, cmd_str, ag_id, data=data)

    return jsonify({
        "ok": True,
        "enviado_tunel": bool(ok_ws),
        "comando": cmd_str,
        "msg": f"Orden '{cmd_str}' enviada a {ip}" + (" en tiempo real ⚡" if ok_ws else " (en cola)")
    }), 200


@agente_bp.route('/api/app/comando_masivo', methods=['POST'])
def api_app_comando_masivo():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada o API Key inválida"}), 401

    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    accion = str(data.get('accion') or data.get('comando') or '').strip().lower()
    if u_row.get('_es_tecnico') and accion in ('eliminar', 'guardar_pools', 'reset', 'set_network', 'change_pass', 'flash_firmware'):
        return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
    raw_items = data.get('items') if isinstance(data.get('items'), list) else None
    targets = []
    if raw_items:
        for it in raw_items:
            if not isinstance(it, dict):
                continue
            ip_x = str(it.get('ip') or '').strip()
            if ip_x:
                targets.append({
                    "ip": ip_x,
                    "agent_id": str(it.get('agent_id') or '').strip(),
                    "farm_id": str(it.get('farm_id') or '').strip()
                })
    else:
        for x in (data.get('ips') or []):
            ip_x = str(x).strip()
            if ip_x:
                targets.append({"ip": ip_x, "agent_id": "", "farm_id": ""})

    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    ordenes_custom = data.get('ordenes_custom') if isinstance(data.get('ordenes_custom'), list) else None
    if ordenes_custom:
        if u_row.get('_es_tecnico'):
            return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
        es_pro_oc, _, _ = evaluar_plan_usuario(cur, u_row)
        if len(ordenes_custom) > 1 and not es_pro_oc and owner.lower() != 'admin':
            return jsonify({"ok": False, "requiere_pro": True, "nivel_requerido": "pro", "msg": "Las acciones masivas en múltiples equipos requieren Prueba Pro o Plan Pro (20 ASICs)."}), 403
        enviados_oc = 0
        omitidos_offline_oc = 0
        for oc in ordenes_custom:
            if not isinstance(oc, dict):
                continue
            ip_oc = str(oc.get('ip') or '').strip()
            cmd_oc = str(oc.get('comando') or '').strip()
            if not ip_oc or not cmd_oc:
                continue
            ag_req = str(oc.get('agent_id') or '').strip()
            fid_req = str(oc.get('farm_id') or '').strip()
            mr = None
            if ag_req:
                cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s LIMIT 1", (owner, ip_oc, ag_req))
                mr = cur.fetchone()
            if not mr and fid_req:
                cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip_oc, fid_req))
                mr = cur.fetchone()
            if not mr:
                cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip_oc))
                mr = cur.fetchone()
            if not mr:
                continue
            if not asic_esta_online(mr):
                omitidos_offline_oc += 1
                continue
            ag_x = str(ag_req or mr.get('agent_id') or 'default').strip() or 'default'
            _ejecutar_comando_asic_app(cur, owner, ip_oc, cmd_oc, ag_x, data=oc, ahora=ahora)
            enviados_oc += 1
        if enviados_oc == 0 and omitidos_offline_oc > 0:
            return jsonify({
                "ok": False, "offline": True,
                "msg": "Todos los ASICs seleccionados están desconectados. Enciéndelos o revisa el cable Ethernet antes de aplicar cambios."
            }), 409
        msg_oc = f"Configuración enviada con éxito a {enviados_oc} ASIC(s) en línea."
        if omitidos_offline_oc > 0:
            msg_oc += f" Se omitieron {omitidos_offline_oc} desconectado(s)."
        return jsonify({"ok": True, "procesados": enviados_oc, "omitidos_offline": omitidos_offline_oc, "msg": msg_oc}), 200

    if not targets:
        return jsonify({"ok": False, "msg": "Selecciona al menos un equipo"}), 400

    es_pro_u, _, _ = evaluar_plan_usuario(cur, u_row)
    if len(targets) > 1 and not es_pro_u and owner.lower() != 'admin':
        return jsonify({"ok": False, "requiere_pro": True, "nivel_requerido": "pro", "msg": "Las acciones masivas en múltiples equipos requieren Prueba Pro o Plan Pro (20 ASICs)."}), 403
    if accion == 'eliminar':
        eliminados = 0
        for tg in targets:
            ip_x = tg["ip"]
            ag_x = tg["agent_id"]
            fid_x = tg["farm_id"]
            if ag_x:
                cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s", (owner, ip_x, ag_x))
                rows_m = cur.fetchall() or []
                for rm in rows_m:
                    _marcar_minero_excluido(cur, owner, ip_x, farm_id=rm.get('farm_id') or fid_x, mac=rm.get('mac') or '')
                cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s", (owner, ip_x, ag_x))
                cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s", (owner, ip_x, ag_x))
            elif fid_x:
                cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s", (owner, ip_x, fid_x))
                rows_m = cur.fetchall() or []
                for rm in rows_m:
                    _marcar_minero_excluido(cur, owner, ip_x, farm_id=rm.get('farm_id') or fid_x, mac=rm.get('mac') or '')
                cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s", (owner, ip_x, fid_x))
                cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s", (owner, ip_x, fid_x))
            else:
                cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_x))
                rows_m = cur.fetchall() or []
                for rm in rows_m:
                    _marcar_minero_excluido(cur, owner, ip_x, farm_id=rm.get('farm_id') or '', mac=rm.get('mac') or '')
                cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_x))
                cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_x))
            eliminados += 1
        return jsonify({"ok": True, "procesados": eliminados, "msg": f"Se quitaron {eliminados} equipo(s) del panel."}), 200

    cmd_str = _normalizar_comando_app(accion, data)
    if not cmd_str:
        return jsonify({"ok": False, "msg": "Acción masiva no válida"}), 400

    enviados = 0
    omitidos_offline = 0
    for tg in targets:
        ip_x = tg["ip"]
        ag_req = tg["agent_id"]
        fid_req = tg["farm_id"]
        mr = None
        if ag_req:
            cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s LIMIT 1", (owner, ip_x, ag_req))
            mr = cur.fetchone()
        if not mr and fid_req:
            cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip_x, fid_req))
            mr = cur.fetchone()
        if not mr:
            cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip_x))
            mr = cur.fetchone()
        if not mr:
            continue
        if not asic_esta_online(mr):
            omitidos_offline += 1
            continue
        ag_x = str(ag_req or mr.get('agent_id') or 'default').strip() or 'default'
        _ejecutar_comando_asic_app(cur, owner, ip_x, cmd_str, ag_x, data=data, ahora=ahora)
        enviados += 1

    if enviados == 0 and omitidos_offline > 0:
        return jsonify({
            "ok": False, "offline": True,
            "msg": "Todos los ASICs seleccionados están desconectados. Enciéndelos antes de enviar comandos."
        }), 409
    msg_bulk = f"Orden aplicada a {enviados} ASIC(s) en línea."
    if omitidos_offline > 0:
        msg_bulk += f" Se omitieron {omitidos_offline} desconectado(s)."
    return jsonify({"ok": True, "procesados": enviados, "omitidos_offline": omitidos_offline, "msg": msg_bulk}), 200


@agente_bp.route('/api/app/minero/<ip>/nombre', methods=['POST'])
def api_app_minero_nombre(ip):
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    nombre = sanitizar_nombre_minero(data.get('nombre', ''))
    if not nombre:
        return jsonify({"ok": False, "msg": "Nombre inválido"}), 400
    cur.execute(
        "INSERT INTO nombres_mineros (owner, ip, nombre) VALUES (%s, %s, %s) ON CONFLICT (owner, ip) DO UPDATE SET nombre=EXCLUDED.nombre",
        (owner, ip, nombre)
    )
    return jsonify({"ok": True, "nombre": nombre, "msg": f"Equipo renombrado a '{nombre}'"}), 200


@agente_bp.route('/api/app/minero/<ip>/proteccion', methods=['POST'])
def api_app_minero_proteccion(ip):
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    req_ag = str(data.get('agent_id') or '').strip()
    req_fid = str(data.get('farm_id') or '').strip()
    scope_sql = " AND agent_id=%s" if req_ag else (" AND farm_id=%s" if req_fid else "")
    scope_args = (req_ag,) if req_ag else ((req_fid,) if req_fid else ())

    if data.get('liberar_cuarentena'):
        cur.execute(
            f"UPDATE mineros_activos SET wd_cuarentena=0, wd_reinicios_seguidos=0, wd_fallo_desde='', wd_motivo_fallo='', prot_sleep_desde='', prot_motivo='' WHERE LOWER(owner)=LOWER(%s) AND ip=%s{scope_sql}",
            (owner, ip) + scope_args
        )
        cur.execute(f"SELECT agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s{scope_sql} LIMIT 1", (owner, ip) + scope_args)
        mr = cur.fetchone()
        if mr:
            _ejecutar_comando_asic_app(cur, owner, ip, 'normal', str(req_ag or mr.get('agent_id') or 'default'))
        return jsonify({"ok": True, "msg": f"Minero {ip} liberado de cuarentena"}), 200

    corte_activo = 1 if data.get('corte_activo') else 0
    corte_temp = max(60, min(105, a_int_seguro(data.get('corte_temp'), 85)))
    wd_activo = 1 if data.get('watchdog_activo', True) else 0
    _, _, _dias_prot = evaluar_plan_usuario(cur, u_row)
    if corte_activo == 1 and (_dias_prot == 0 or not tiene_pro_avanzado(u_row)):
        return jsonify({
            "ok": False, "requiere_pro": True, "nivel_requerido": "pro",
            "msg": "Corte Térmico automático requiere Prueba Pro o Plan Pro (20 ASICs)."
        }), 403
    if wd_activo == 1 and (_dias_prot == 0 or not tiene_watchdog(u_row)):
        return jsonify({
            "ok": False, "requiere_pro": True, "nivel_requerido": "inicio",
            "msg": "Watchdog 24/7 por ASIC disponible desde Plan Inicio (10 ASICs) o Prueba Pro."
        }), 403
    cur.execute(
        f"UPDATE mineros_activos SET corte_activo=%s, corte_temp=%s, watchdog_activo=%s, wd_fallo_desde='' WHERE LOWER(owner)=LOWER(%s) AND ip=%s{scope_sql}",
        (corte_activo, corte_temp, wd_activo, owner, ip) + scope_args
    )
    return jsonify({"ok": True, "corte_activo": bool(corte_activo), "corte_temp": corte_temp, "watchdog_activo": bool(wd_activo), "msg": "Protección del equipo actualizada"}), 200


@agente_bp.route('/api/app/minero/<ip>/credenciales', methods=['POST'])
def api_app_minero_credenciales(ip):
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    nuevo_user = str(data.get('usuario') or data.get('miner_user') or 'root').strip()[:40] or 'root'
    nuevo_pass = str(data.get('password') if data.get('password') is not None else (data.get('miner_pass') or '')).strip()[:80]
    req_ag = str(data.get('agent_id') or '').strip()
    req_fid = str(data.get('farm_id') or '').strip()
    if not nuevo_pass:
        return jsonify({"ok": False, "msg": "Escribe la contraseña actual del ASIC."}), 400

    _asegurar_columnas_cred_asic(cur)
    m = None
    if req_ag:
        cur.execute("SELECT owner, agent_id, farm_id, marca, modelo FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND agent_id=%s LIMIT 1", (owner, ip, req_ag))
        m = cur.fetchone()
    if not m and req_fid:
        cur.execute("SELECT owner, agent_id, farm_id, marca, modelo FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND farm_id=%s LIMIT 1", (owner, ip, req_fid))
        m = cur.fetchone()
    if not m:
        cur.execute("SELECT owner, agent_id, farm_id, marca, modelo FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip))
        m = cur.fetchone()
    if not m:
        return jsonify({"ok": False, "msg": "Minero no encontrado"}), 404

    ag_id = str(req_ag or m.get('agent_id') or 'default').strip() or 'default'
    f_id = str(req_fid or m.get('farm_id') or ag_id).strip()
    saved_u = str(u_row.get('miner_user') or 'root').strip() or 'root'
    saved_p = str(u_row.get('miner_pass') or '').strip()

    verif = _verificar_acceso_http_asic(
        owner, ip, ag_id, f_id,
        saved_user=saved_u, saved_pass=saved_p,
        custom_user=nuevo_user, custom_pass=nuevo_pass,
        marca=m.get('marca') or '', strict_manual=True
    )
    if not verif.get("ok"):
        if verif.get("agent_offline"):
            return jsonify({"ok": False, "agent_offline": True, "msg": "El agente de esta granja debe estar en línea para verificar la contraseña."}), 503
        return jsonify({"ok": False, "auth_error": True, "msg": verif.get("msg") or f"Contraseña incorrecta para {ip}."}), 401

    _guardar_credenciales_asic(cur, owner, ip, nuevo_user, nuevo_pass, farm_id=f_id, agent_id=ag_id)
    if (nuevo_user, nuevo_pass) != ('root', 'root') or not saved_p:
        try:
            cur.execute("UPDATE usuarios SET miner_user=%s, miner_pass=%s WHERE username=%s", (nuevo_user, nuevo_pass, owner))
        except Exception:
            pass
    cred_calc = determinar_credenciales_defecto(m.get('marca', ''), m.get('modelo', ''))
    return jsonify({
        "ok": True,
        "cred_user": nuevo_user,
        "cred_pass": nuevo_pass,
        "cred_custom": (nuevo_user, nuevo_pass) != (cred_calc['user'], cred_calc['pass']),
        "msg": f"Contraseña verificada y actualizada para {ip}."
    }), 200


@agente_bp.route('/api/app/red/verificar_ip_ocupada', methods=['POST'])
def api_app_red_verificar_ip_ocupada():
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    ip_q = str(data.get('ip') or '').strip()
    ip_actual = str(data.get('ip_actual') or '').strip()
    ag_id = str(data.get('agent_id') or '').strip()
    fid = str(data.get('farm_id') or '').strip()
    gw = str(data.get('gateway') or '').strip()
    if not ip_q:
        return jsonify({"ok": False, "ocupada": False, "msg": "IP vacía"}), 400
    from tunel import _es_ip_local_privada
    if not _es_ip_local_privada(ip_q):
        return jsonify({"ok": False, "ocupada": False, "msg": "IP LAN inválida"}), 400
    if ip_q == gw or ip_q.endswith('.1') or ip_q.endswith('.254'):
        return jsonify({"ok": True, "ocupada": True, "tipo": "router", "msg": f"La IP {ip_q} corresponde al router/gateway."}), 200
    if ip_q == ip_actual:
        return jsonify({"ok": True, "ocupada": False, "msg": "IP actual del equipo"}), 200

    ocupada_por = None
    if ag_id:
        cur.execute("SELECT modelo FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s LIMIT 1", (owner, ag_id, ip_q))
        ocupada_por = cur.fetchone()
    if not ocupada_por and fid:
        cur.execute("SELECT modelo FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND ip=%s LIMIT 1", (owner, fid, ip_q))
        ocupada_por = cur.fetchone()
    if ocupada_por:
        return jsonify({"ok": True, "ocupada": True, "tipo": "minero", "msg": f"IP usada por {ocupada_por.get('modelo') or 'otro minero'} en esta sede."}), 200
    if ag_id:
        cur.execute("SELECT modelo, es_asic FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s LIMIT 1", (owner, ag_id, ip_q))
        d_occ = cur.fetchone()
        if d_occ:
            tipo_d = "minero" if a_int_seguro(d_occ.get('es_asic'), 0) == 1 else "dispositivo"
            return jsonify({"ok": True, "ocupada": True, "tipo": tipo_d, "msg": f"IP ocupada en esta LAN ({d_occ.get('modelo') or 'Dispositivo activo'})."}), 200
    return jsonify({"ok": True, "ocupada": False, "msg": "IP libre en esta sede"}), 200


@agente_bp.route('/api/app/minero/<ip>/log', methods=['GET'])
def api_app_minero_log(ip):
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    owner = u_row['username']
    cur.execute("SELECT contenido, fecha FROM logs_mineros WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY fecha DESC LIMIT 1", (owner, ip))
    row = cur.fetchone()
    return jsonify({
        "ok": True,
        "contenido": str((row or {}).get('contenido') or "Esperando respuesta del equipo..."),
        "fecha": str((row or {}).get('fecha') or "")
    }), 200


@agente_bp.route('/api/app/tarifa', methods=['POST'])
def api_app_tarifa():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    updates = []
    params = []
    if 'tarifa_kwh' in data:
        updates.append("tarifa_kwh=%s")
        params.append(max(0.0, a_float_seguro(data.get('tarifa_kwh'), 0.0)))
    if 'comision_pool' in data:
        updates.append("comision_pool=%s")
        params.append(min(100.0, max(0.0, a_float_seguro(data.get('comision_pool'), 0.0))))
    if 'miner_user' in data:
        updates.append("miner_user=%s")
        params.append(str(data.get('miner_user') or 'root').strip()[:40] or 'root')
    if 'miner_pass' in data and str(data.get('miner_pass') or '').strip():
        updates.append("miner_pass=%s")
        params.append(str(data.get('miner_pass')).strip()[:80])
    if updates:
        params.append(owner)
        cur.execute(f"UPDATE usuarios SET {', '.join(updates)} WHERE LOWER(username)=LOWER(%s)", tuple(params))
    return jsonify({"ok": True, "msg": "Configuración guardada correctamente"}), 200


@agente_bp.route('/api/app/alertas', methods=['GET', 'POST'])
def api_app_alertas():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    owner = u_row['username']

    if request.method == 'POST':
        if u_row.get('_es_tecnico'):
            return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
        data = request.get_json(silent=True) or {}
        accion = str(data.get('accion') or 'guardar_todo').strip()
        if accion == 'probar_telegram':
            tok = str(data.get('tg_token') or u_row.get('tg_token') or '').strip()
            cid = str(data.get('tg_chat_id') or u_row.get('tg_chat_id') or '').strip()
            if not tok or not cid:
                return jsonify({"ok": False, "msg": "Configura Token y Chat ID de Telegram primero"}), 400
            if not re.match(r'^\d{5,}:[A-Za-z0-9_-]{20,}$', tok):
                return jsonify({"ok": False, "msg": "Formato de Token de Telegram inválido"}), 400
            ok_tg = enviar_telegram(tok, cid, f"🔔 <b>Prueba desde MinerGris App</b>\nUsuario: <b>{owner}</b>\nNotificaciones operando correctamente.")
            return jsonify({"ok": bool(ok_tg), "msg": "Mensaje de prueba enviado a Telegram" if ok_tg else "No se pudo enviar a Telegram; revisa Token/Chat ID"}), (200 if ok_tg else 400)

        tg_tok = str(data.get('tg_token') if data.get('tg_token') is not None else (u_row.get('tg_token') or '')).strip()
        if tg_tok and not re.match(r'^\d{5,}:[A-Za-z0-9_-]{20,}$', tg_tok):
            return jsonify({"ok": False, "msg": "Formato de Token de Telegram inválido"}), 400
        tg_cid = str(data.get('tg_chat_id') if data.get('tg_chat_id') is not None else (u_row.get('tg_chat_id') or '')).strip()
        alertas_act = 1 if data.get('alertas_activas', a_int_seguro(u_row.get('alertas_activas'), 0) == 1) else 0
        u_temp = max(55, min(105, a_int_seguro(data.get('umbral_temp'), a_int_seguro(u_row.get('umbral_temp'), 80))))
        u_hr = max(0.0, a_float_seguro(data.get('umbral_hr'), a_float_seguro(u_row.get('umbral_hr'), 50.0)))

        wd_act = 1 if data.get('wd_activo', a_int_seguro(u_row.get('wd_activo'), 0) == 1) else 0
        wd_zero = 1 if data.get('wd_zero_hr', a_int_seguro(u_row.get('wd_zero_hr'), 0) == 1) else 0
        wd_dead = 1 if data.get('wd_dead_board', a_int_seguro(u_row.get('wd_dead_board'), 0) == 1) else 0
        wd_cold = 1 if data.get('wd_cold_on', a_int_seguro(u_row.get('wd_cold_on'), 0) == 1) else 0
        wd_cold_t = max(15, min(60, a_int_seguro(data.get('wd_cold_temp'), a_int_seguro(u_row.get('wd_cold_temp'), 31))))

        prot_act = 1 if data.get('prot_activo', a_int_seguro(u_row.get('prot_activo'), 0) == 1) else 0
        prot_t_on = 1 if data.get('prot_temp_on', a_int_seguro(u_row.get('prot_temp_on'), 0) == 1) else 0
        prot_t_val = max(60, min(105, a_int_seguro(data.get('prot_temp_val'), a_int_seguro(u_row.get('prot_temp_val'), 85))))
        prot_t_acc = str(data.get('prot_temp_accion') or u_row.get('prot_temp_accion') or 'sleep')
        if prot_t_acc not in ('sleep', 'profile_low'):
            prot_t_acc = 'sleep'
        prot_c_on = 1 if data.get('prot_clima_on', a_int_seguro(u_row.get('prot_clima_on'), 0) == 1) else 0
        prot_c_val = max(20, min(55, a_int_seguro(data.get('prot_clima_val'), a_int_seguro(u_row.get('prot_clima_val'), 38))))
        prot_fan = 1 if data.get('prot_fan_on', a_int_seguro(u_row.get('prot_fan_on'), 0) == 1) else 0
        prot_wake = 1 if data.get('prot_wakeup_on', a_int_seguro(u_row.get('prot_wakeup_on'), 0) == 1) else 0

        curt_act = 1 if data.get('curt_activo', a_int_seguro(u_row.get('curt_activo'), 0) == 1) else 0
        curt_ini = str(data.get('curt_inicio') or u_row.get('curt_inicio') or '18:00').strip()[:5]
        curt_fin = str(data.get('curt_fin') or u_row.get('curt_fin') or '22:00').strip()[:5]
        curt_acc = str(data.get('curt_accion') or u_row.get('curt_accion') or 'profile|low')
        if curt_acc not in ('profile|low', 'sleep'):
            curt_acc = 'profile|low'

        _, _, _dias_aj = evaluar_plan_usuario(cur, u_row)
        _wd_ok = False if _dias_aj == 0 else tiene_watchdog(u_row)
        _pro_ok = False if _dias_aj == 0 else tiene_pro_avanzado(u_row)
        if wd_act == 1 and not _wd_ok:
            return jsonify({
                "ok": False, "requiere_pro": True, "nivel_requerido": "inicio",
                "msg": "Watchdog 24/7 disponible desde Plan Inicio (10 ASICs) o Prueba Pro."
            }), 403
        if (prot_act == 1 or curt_act == 1) and not _pro_ok:
            return jsonify({
                "ok": False, "requiere_pro": True, "nivel_requerido": "pro",
                "msg": "Corte Térmico Hydro y Horarios de Energía requieren Prueba Pro o Plan Pro (20 ASICs)."
            }), 403

        cur.execute("""
            UPDATE usuarios
            SET tg_token=%s, tg_chat_id=%s, alertas_activas=%s, umbral_temp=%s, umbral_hr=%s,
                wd_activo=%s, wd_zero_hr=%s, wd_dead_board=%s, wd_cold_on=%s, wd_cold_temp=%s,
                prot_activo=%s, prot_temp_on=%s, prot_temp_val=%s, prot_temp_accion=%s,
                prot_clima_on=%s, prot_clima_val=%s, prot_fan_on=%s, prot_wakeup_on=%s,
                curt_activo=%s, curt_inicio=%s, curt_fin=%s, curt_accion=%s
            WHERE LOWER(username)=LOWER(%s)
        """, (
            tg_tok, tg_cid, alertas_act, u_temp, u_hr,
            wd_act, wd_zero, wd_dead, wd_cold, wd_cold_t,
            prot_act, prot_t_on, prot_t_val, prot_t_acc,
            prot_c_on, prot_c_val, prot_fan, prot_wake,
            curt_act, curt_ini, curt_fin, curt_acc, owner
        ))
        cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (owner,))
        u_row = cur.fetchone() or u_row
        return jsonify({"ok": True, "msg": "Reglas y alertas guardadas en la nube"}), 200

    cur.execute(
        "SELECT id, ip, tipo, mensaje, fecha FROM registro_alertas WHERE LOWER(owner)=LOWER(%s) ORDER BY id DESC LIMIT 40",
        (owner,)
    )
    rows_al = cur.fetchall() or []
    return jsonify({
        "ok": True,
        "config": {
            "tg_token": str(u_row.get('tg_token') or ''),
            "tg_chat_id": str(u_row.get('tg_chat_id') or ''),
            "alertas_activas": bool(a_int_seguro(u_row.get('alertas_activas'), 0) == 1),
            "umbral_temp": a_int_seguro(u_row.get('umbral_temp'), 80),
            "umbral_hr": a_float_seguro(u_row.get('umbral_hr'), 50.0),
            "wd_activo": bool(a_int_seguro(u_row.get('wd_activo'), 0) == 1),
            "wd_zero_hr": bool(a_int_seguro(u_row.get('wd_zero_hr'), 0) == 1),
            "wd_dead_board": bool(a_int_seguro(u_row.get('wd_dead_board'), 0) == 1),
            "wd_cold_on": bool(a_int_seguro(u_row.get('wd_cold_on'), 0) == 1),
            "wd_cold_temp": a_int_seguro(u_row.get('wd_cold_temp'), 31),
            "prot_activo": bool(a_int_seguro(u_row.get('prot_activo'), 0) == 1),
            "prot_temp_on": bool(a_int_seguro(u_row.get('prot_temp_on'), 0) == 1),
            "prot_temp_val": a_int_seguro(u_row.get('prot_temp_val'), 85),
            "prot_temp_accion": str(u_row.get('prot_temp_accion') or 'sleep'),
            "prot_clima_on": bool(a_int_seguro(u_row.get('prot_clima_on'), 0) == 1),
            "prot_clima_val": a_int_seguro(u_row.get('prot_clima_val'), 38),
            "prot_fan_on": bool(a_int_seguro(u_row.get('prot_fan_on'), 0) == 1),
            "prot_wakeup_on": bool(a_int_seguro(u_row.get('prot_wakeup_on'), 0) == 1),
            "curt_activo": bool(a_int_seguro(u_row.get('curt_activo'), 0) == 1),
            "curt_inicio": str(u_row.get('curt_inicio') or '18:00'),
            "curt_fin": str(u_row.get('curt_fin') or '22:00'),
            "curt_accion": str(u_row.get('curt_accion') or 'profile|low')
        },
        "alertas": [{
            "id": a_int_seguro(r.get('id'), 0),
            "ip": str(r.get('ip') or ''),
            "tipo": str(r.get('tipo') or 'INFO'),
            "mensaje": str(r.get('mensaje') or ''),
            "fecha": str(r.get('fecha') or '')
        } for r in rows_al]
    }), 200


@agente_bp.route('/api/app/granja/guardar', methods=['POST'])
def api_app_granja_guardar():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    farm_id = str(data.get('farm_id') or '').strip()
    nombre = sanitizar_nombre_granja(data.get('nombre'), defecto="")
    ciudad = sanitizar_texto_seguro(data.get('ciudad'), max_len=60, defecto='Santa Cruz de la Sierra')
    cap_kw = max(1.0, a_float_seguro(data.get('cap_kw'), 50.0))
    tarifa_kwh = max(0.0, a_float_seguro(data.get('tarifa_kwh'), 0.06))
    prefijo_granja = str(data.get('prefijo_granja') or 'Granja').strip()
    gateway = str(data.get('gateway') or '').strip()[:60]
    notas = sanitizar_texto_seguro(data.get('notas'), max_len=200)
    if not farm_id:
        farm_id = "SEDE-" + uuid.uuid4().hex[:8].upper()
        if not nombre:
            nombre = _siguiente_nombre_granja(cur, owner, prefijo=prefijo_granja)
    if not nombre:
        return jsonify({"ok": False, "msg": "El nombre de la granja es obligatorio"}), 400

    cur.execute("""
        INSERT INTO granjas_sedes (owner, farm_id, nombre, ciudad, gateway, cap_kw, tarifa_kwh, notas)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (owner, farm_id) DO UPDATE SET
            nombre=EXCLUDED.nombre,
            ciudad=EXCLUDED.ciudad,
            gateway=CASE WHEN EXCLUDED.gateway != '' THEN EXCLUDED.gateway ELSE granjas_sedes.gateway END,
            cap_kw=EXCLUDED.cap_kw,
            tarifa_kwh=EXCLUDED.tarifa_kwh,
            notas=EXCLUDED.notas
    """, (owner, farm_id, nombre, ciudad, gateway, cap_kw, tarifa_kwh, notas))
    return jsonify({"ok": True, "farm_id": farm_id, "nombre": nombre, "msg": f"Granja '{nombre}' actualizada"}), 200


@agente_bp.route('/api/app/granja/eliminar', methods=['POST'])
def api_app_granja_eliminar():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403
    owner = u_row['username']
    data = request.get_json(silent=True) or {}
    farm_id = str(data.get('farm_id') or '').strip()
    if not farm_id:
        return jsonify({"ok": False, "msg": "farm_id requerido"}), 400
    eliminar_mineros = bool(data.get('eliminar_mineros', True))

    cur.execute("SELECT agent_id FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s LIMIT 1", (owner, farm_id))
    row_sede = cur.fetchone()
    ag_ref = str((row_sede or {}).get('agent_id') or farm_id).strip() or farm_id

    if eliminar_mineros:
        cur.execute("SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))", (owner, farm_id, ag_ref))
        ips_afect_app = [str(r.get('ip') or '').strip() for r in (cur.fetchall() or [])]
        cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))", (owner, farm_id, ag_ref))
        if ips_afect_app:
            cur.execute("SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (owner,))
            ips_rest_app = {str(r.get('ip') or '').strip() for r in (cur.fetchall() or [])}
            for ip_x in ips_afect_app:
                if ip_x and ip_x not in ips_rest_app:
                    for tbl in ('nombres_mineros', 'logs_mineros', 'cola_comandos'):
                        cur.execute(f"DELETE FROM {tbl} WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip_x))
        cur.execute("DELETE FROM racks_sedes WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, farm_id))
        cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, farm_id))
        cur.execute("DELETE FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, farm_id))
        if ag_ref:
            cur.execute(
                "DELETE FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND NOT EXISTS (SELECT 1 FROM granjas_sedes gs WHERE LOWER(gs.owner)=LOWER(%s) AND gs.agent_id=%s AND gs.farm_id != %s)",
                (owner, ag_ref, owner, ag_ref, farm_id)
            )
    else:
        cur.execute("UPDATE mineros_activos SET farm_id=agent_id WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, farm_id))
    cur.execute("DELETE FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, farm_id))
    return jsonify({"ok": True, "msg": "Granja eliminada correctamente"}), 200


@agente_bp.route('/api/app/guardar_gps', methods=['POST'])
def api_app_guardar_gps():
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada"}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado para el rol Técnico."}), 403

    owner_target = u_row['username']
    data = request.get_json(silent=True) or {}
    lat = a_float_seguro(data.get('lat'), None)
    lon = a_float_seguro(data.get('lon'), None)
    ciudad = str(data.get('ciudad') or '').strip() or 'Granja Local'
    pais = str(data.get('pais') or '').strip() or 'Bolivia'
    if lat is None or lon is None:
        return jsonify({"ok": False, "msg": "Coordenadas inválidas"}), 400

    ip_ref = str(data.get('ip') or '').strip()
    farm_id = str(data.get('farm_id') or '').strip()
    agent_id = str(data.get('agent_id') or '').strip()
    if ip_ref and (not farm_id or not agent_id):
        try:
            cur.execute("SELECT farm_id, agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s LIMIT 1", (owner_target, ip_ref))
            r_ref = cur.fetchone()
            if r_ref:
                if not farm_id and r_ref.get('farm_id'):
                    farm_id = str(r_ref['farm_id']).strip()
                if not agent_id and r_ref.get('agent_id'):
                    agent_id = str(r_ref['agent_id']).strip()
        except Exception:
            pass

    for col_sql in (
        "ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS farm_lat DOUBLE PRECISION",
        "ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS farm_lon DOUBLE PRECISION",
        "ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS pais TEXT DEFAULT 'Bolivia'"
    ):
        try:
            cur.execute(col_sql)
        except Exception:
            pass

    nombre_sede = "Granja Principal"
    try:
        cur.execute(
            "SELECT nombre FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR agent_id=%s) LIMIT 1",
            (owner_target, farm_id or agent_id, agent_id or farm_id)
        )
        r_ns = cur.fetchone()
        if r_ns and r_ns.get('nombre'):
            nombre_sede = str(r_ns['nombre']).strip()
        elif farm_id:
            nombre_sede = f"Sede {farm_id}"
    except Exception:
        pass

    mineros_actualizados = 0
    if farm_id:
        cur.execute(
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))",
            (lat, lon, ciudad, pais, owner_target, farm_id, agent_id or farm_id)
        )
        mineros_actualizados = cur.rowcount
        cur.execute(
            "UPDATE granjas_sedes SET ciudad=%s, farm_lat=%s, farm_lon=%s, pais=%s WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s",
            (ciudad, lat, lon, pais, owner_target, farm_id)
        )
    elif agent_id:
        cur.execute(
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s",
            (lat, lon, ciudad, pais, owner_target, agent_id)
        )
        mineros_actualizados = cur.rowcount
        cur.execute(
            "UPDATE granjas_sedes SET ciudad=%s, farm_lat=%s, farm_lon=%s, pais=%s WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s",
            (ciudad, lat, lon, pais, owner_target, agent_id)
        )
    else:
        cur.execute(
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE LOWER(owner)=LOWER(%s)",
            (lat, lon, ciudad, pais, owner_target)
        )
        mineros_actualizados = cur.rowcount
        cur.execute(
            "UPDATE granjas_sedes SET ciudad=%s, farm_lat=%s, farm_lon=%s, pais=%s WHERE LOWER(owner)=LOWER(%s)",
            (ciudad, lat, lon, pais, owner_target)
        )

    return jsonify({
        "ok": True,
        "lat": lat,
        "lon": lon,
        "ciudad": ciudad,
        "pais": pais,
        "nombre_sede": nombre_sede,
        "mineros_afectados": mineros_actualizados
    }), 200


@agente_bp.route('/api/app/cuenta/eliminar', methods=['POST'])
def api_app_eliminar_cuenta():
    """Eliminación permanente de la cuenta del usuario solicitada desde la app móvil."""
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada o credenciales inválidas."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Las cuentas de Técnico deben eliminarse desde la cuenta principal."}), 403

    owner = str(u_row.get('username') or '').strip()
    if not owner or owner.lower() == 'admin':
        return jsonify({"ok": False, "msg": "La cuenta principal de administración está protegida."}), 403

    if _verificar_rate_limit_agente(f"del_acc:{owner.lower()}", max_intentos=6, ventana_seg=300):
        return jsonify({"ok": False, "msg": "Demasiados intentos recientes. Espera unos minutos."}), 429

    data = request.get_json(silent=True) or {}
    pwd = str(data.get('password') or '')
    if not pwd or not verificar_password(u_row.get('password'), pwd):
        return jsonify({"ok": False, "msg": "Contraseña actual incorrecta. Confirma tu clave para eliminar la cuenta."}), 403

    eliminar_cuenta_completa(cur, owner)
    try:
        session.clear()
    except Exception:
        pass
    print(f"[CUENTA_ELIMINADA_APP] Usuario={owner}")
    return jsonify({"ok": True, "msg": "Tu cuenta y todos tus datos han sido eliminados permanentemente."}), 200


# ==============================================================================
# APIS NATIVAS MÓVILES 100% EN APP (Auth, Seguridad/2FA, Hosting, Técnicos, Racks, Firmware, Admin)
# ==============================================================================
_app_2fa_pending = {}
_app_reset_codes = {}
_app_sec_lock = threading.Lock()


def _client_ip_app():
    cf = request.headers.get('CF-Connecting-IP', '')
    xff = request.headers.get('X-Forwarded-For', '')
    return cf.strip() if cf else (xff.split(',')[0].strip() if xff else (request.remote_addr or 'unknown'))


@agente_bp.route('/api/app/register', methods=['POST'])
def api_app_register():
    """Registro nativo de nueva cuenta directamente desde la app Android/iOS."""
    ip_cli = _client_ip_app()
    if _verificar_rate_limit_agente(f"app_reg:{ip_cli}", max_intentos=10, ventana_seg=300):
        return jsonify({"ok": False, "msg": "Demasiados registros recientes. Intenta en unos minutos."}), 429

    data = request.get_json(silent=True) or {}
    u = (data.get('username') or '').strip()
    em = (data.get('email') or '').strip().lower()
    p = data.get('password') or ''
    if not u or not p or not em:
        return jsonify({"ok": False, "msg": "Completa usuario, correo electrónico y contraseña."}), 400
    if len(u) < 3 or len(u) > 30 or ' ' in u:
        return jsonify({"ok": False, "msg": "El usuario debe tener entre 3 y 30 caracteres sin espacios."}), 400
    reservados = {'admin', 'administrator', 'root', 'soporte', 'system', 'elminerogris', 'moderador', 'staff', 'owner', 'miner'}
    if u.lower() in reservados:
        return jsonify({"ok": False, "msg": "Nombre de usuario reservado o no permitido."}), 400
    if len(p) < 6:
        return jsonify({"ok": False, "msg": "La contraseña debe tener al menos 6 caracteres."}), 400
    if not re.match(r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$', em) or len(em) > 120:
        return jsonify({"ok": False, "msg": "Ingresa un correo electrónico válido."}), 400
    if es_email_desechable(em):
        return jsonify({"ok": False, "msg": "No se permiten correos temporales o desechables. Usa tu correo personal o de empresa."}), 400

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT id FROM usuarios WHERE LOWER(username)=LOWER(%s)", (u,))
    if cur.fetchone():
        return jsonify({"ok": False, "msg": "El nombre de usuario ya está en uso."}), 409
    if email_ya_registrado(cur, em):
        return jsonify({"ok": False, "msg": "Este correo electrónico ya está registrado en otra cuenta."}), 409

    ip_cli_reg = _client_ip_app()
    if _verificar_rate_limit_agente(f"app_reg:{ip_cli_reg}", max_intentos=5, ventana_seg=3600):
        return jsonify({"ok": False, "msg": "Demasiados registros desde esta red. Intenta más tarde."}), 429

    hoy_str = datetime.utcnow().strftime("%Y-%m-%d")
    trial_hasta = (datetime.utcnow() + timedelta(days=7)).strftime("%Y-%m-%d %H:%M:%S")
    api_k = generar_api_key()
    pwd_hash = generate_password_hash(p)
    transporte_ok = email_transporte_activo()
    ev_init = 0 if transporte_ok else 1
    otp_reg = f"{secrets.randbelow(900000) + 100000}" if transporte_ok else ""
    exp_reg = (datetime.utcnow() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S") if transporte_ok else ""
    cur.execute("""
        INSERT INTO usuarios (username, email, fecha_registro, password, plan, saldo, pro_hasta, limite_mineros, api_key, email_verificado, email_token, email_token_exp)
        VALUES (%s, %s, %s, %s, 'Prueba Pro', 0.0, %s, 20, %s, %s, %s, %s)
    """, (u, em, hoy_str, pwd_hash, trial_hasta, api_k, ev_init, otp_reg, exp_reg))
    if transporte_ok:
        enviar_email_codigo_async(em, otp_reg, u)
    notificar_capacidad_web_async(em, u, motivo='registro_trial', limite_asics=20)
    return jsonify({
        "ok": True,
        "username": u,
        "api_key": api_k,
        "rol": "owner",
        "subnet": "192.168.0",
        "miner_user": "root",
        "miner_pass": "",
        "email_verificado": bool(ev_init == 1),
        "email_envio_activo": bool(transporte_ok),
        "msg": (
            "¡Cuenta creada con 7 días Pro gratis! Te enviamos un código opcional a tu correo."
            if transporte_ok else
            "¡Cuenta creada! Activo tu Prueba Pro de 7 días (20 ASICs)."
        )
    }), 201


@agente_bp.route('/api/app/recuperar', methods=['POST'])
def api_app_recuperar():
    """Recuperación nativa de contraseña mediante código enviado a Correo Verificado o Telegram."""
    ip_cli = _client_ip_app()
    if _verificar_rate_limit_agente(f"app_rec:{ip_cli}", max_intentos=8, ventana_seg=600):
        return jsonify({"ok": False, "msg": "Demasiados intentos. Espera 10 minutos."}), 429

    data = request.get_json(silent=True) or {}
    paso = (data.get('paso') or 'solicitar').strip()
    canal_req = (data.get('canal') or 'auto').strip().lower()
    u_in = (data.get('username') or '').strip()
    if not u_in:
        return jsonify({"ok": False, "msg": "Ingresa tu usuario o correo electrónico."}), 400

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        "SELECT id, username, email, email_verificado, tg_token, tg_chat_id FROM usuarios WHERE LOWER(username)=LOWER(%s) OR (email != '' AND LOWER(email)=LOWER(%s)) LIMIT 1",
        (u_in, u_in)
    )
    usr = cur.fetchone()
    if not usr:
        return jsonify({"ok": False, "msg": "Usuario o correo no encontrado."}), 404

    if paso == 'solicitar':
        em_u = str(usr.get('email') or '').strip()
        em_verif = bool(a_int_seguro(usr.get('email_verificado'), 1) == 1)
        em_ok = bool(em_u and em_verif and email_transporte_activo())
        tg_ok = bool(usr.get('tg_token') and usr.get('tg_chat_id'))

        canal_use = None
        if canal_req == 'email':
            if em_ok:
                canal_use = 'email'
        elif canal_req == 'telegram':
            if tg_ok:
                canal_use = 'telegram'
        else:
            if ('@' in u_in and em_ok) or (em_ok and not tg_ok):
                canal_use = 'email'
            elif tg_ok:
                canal_use = 'telegram'
            elif em_ok:
                canal_use = 'email'

        if not canal_use:
            if em_u and not em_verif and not tg_ok:
                return jsonify({"ok": False, "msg": "Tu correo aún no fue verificado y no tienes Telegram vinculado. Contacta soporte@elminerogris.com."}), 400
            if em_u and not email_transporte_activo() and not tg_ok:
                return jsonify({"ok": False, "msg": "Esta cuenta no tiene bot de Telegram vinculado. Contacta soporte@elminerogris.com."}), 400
            return jsonify({"ok": False, "msg": "Esta cuenta no tiene bot de Telegram ni correo verificado vinculados. Contacta soporte@elminerogris.com."}), 400

        codigo = f"{secrets.randbelow(900000) + 100000}"
        clave_u = usr['username'].lower()
        if canal_use == 'email':
            ok_env = enviar_email_recuperacion(em_u, codigo, usr['username'])
            if not ok_env:
                return jsonify({"ok": False, "msg": "No se pudo enviar el correo de recuperación. Intenta más tarde."}), 502
            with _app_sec_lock:
                _app_reset_codes[clave_u] = {"code": codigo, "exp": time.time() + 600, "attempts": 0, "canal": "email"}
            return jsonify({
                "ok": True,
                "username": usr['username'],
                "canal": "email",
                "destino": enmascarar_email(em_u),
                "msg": f"Código de 6 dígitos enviado a {enmascarar_email(em_u)}. Ingrésalo con tu nueva clave."
            }), 200
        else:
            ok_tg = enviar_telegram(
                usr['tg_token'], usr['tg_chat_id'],
                f"🔑 <b>El Minero Gris — Código de Recuperación</b>\nUsuario: <b>{usr['username']}</b>\nCódigo: <code>{codigo}</code>\nVálido por 10 minutos."
            )
            if not ok_tg:
                return jsonify({"ok": False, "msg": "No se pudo enviar el código por Telegram. Verifica tu bot."}), 502
            with _app_sec_lock:
                _app_reset_codes[clave_u] = {"code": codigo, "exp": time.time() + 600, "attempts": 0, "canal": "telegram"}
            return jsonify({
                "ok": True,
                "username": usr['username'],
                "canal": "telegram",
                "destino": "Telegram",
                "msg": "Código enviado a tu Telegram. Ingrésalo con tu nueva clave."
            }), 200

    codigo_in = str(data.get('codigo') or '').strip()
    p1 = data.get('nueva_pass') or ''
    p2 = data.get('confirm_pass') or ''
    if len(p1) < 6 or p1 != p2:
        return jsonify({"ok": False, "msg": "Las contraseñas deben coincidir y tener al menos 6 caracteres."}), 400

    clave_u = usr['username'].lower()
    with _app_sec_lock:
        rec = _app_reset_codes.get(clave_u)
        if not rec or time.time() > rec['exp']:
            _app_reset_codes.pop(clave_u, None)
            return jsonify({"ok": False, "msg": "El código expiró. Solicita uno nuevo."}), 400
        rec['attempts'] += 1
        if rec['attempts'] > 5:
            _app_reset_codes.pop(clave_u, None)
            return jsonify({"ok": False, "msg": "Demasiados intentos incorrectos. Solicita otro código."}), 429
        if not secrets.compare_digest(rec['code'], codigo_in):
            ch_txt = "tu correo" if rec.get('canal') == 'email' else "tu Telegram"
            return jsonify({"ok": False, "msg": f"Código incorrecto. Revisa {ch_txt}."}), 400
        _app_reset_codes.pop(clave_u, None)

    cur.execute("UPDATE usuarios SET password=%s WHERE id=%s", (generate_password_hash(p1), usr['id']))
    return jsonify({"ok": True, "msg": "Contraseña actualizada correctamente. Ya puedes iniciar sesión."}), 200


@agente_bp.route('/api/app/email/enviar_codigo', methods=['POST'])
def api_app_email_enviar_codigo():
    """Envía (o reenvía) un código OTP de 6 dígitos al correo vinculado para verificación opcional."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Disponible únicamente para el propietario."}), 403

    owner = u_row['username']
    em_act = str(u_row.get('email') or '').strip().lower()
    if not em_act or '@' not in em_act:
        return jsonify({"ok": False, "msg": "Primero agrega un correo electrónico válido en tu cuenta."}), 400
    if not email_transporte_activo():
        cur.execute("UPDATE usuarios SET email_verificado=1, email_token='', email_token_exp='' WHERE LOWER(username)=LOWER(%s)", (owner,))
        return jsonify({"ok": True, "email_verificado": True, "email_masked": enmascarar_email(em_act), "msg": "Correo confirmado correctamente."}), 200
    if _verificar_rate_limit_agente(f"app_em_send:{owner.lower()}", max_intentos=1, ventana_seg=60):
        return jsonify({"ok": False, "msg": "Espera 60 segundos antes de solicitar otro código."}), 429

    cod_otp = f"{secrets.randbelow(900000) + 100000}"
    exp_otp = (datetime.utcnow() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("UPDATE usuarios SET email_token=%s, email_token_exp=%s WHERE LOWER(username)=LOWER(%s)", (cod_otp, exp_otp, owner))
    ok_send = enviar_email_codigo(em_act, cod_otp, owner)
    if not ok_send:
        return jsonify({"ok": False, "msg": "No se pudo enviar el correo en este momento. Intenta en unos segundos."}), 502
    return jsonify({
        "ok": True,
        "email_verificado": False,
        "email_masked": enmascarar_email(em_act),
        "msg": f"Código de 6 dígitos enviado a {enmascarar_email(em_act)}."
    }), 200


@agente_bp.route('/api/app/email/verificar_codigo', methods=['POST'])
def api_app_email_verificar_codigo():
    """Valida el OTP de 6 dígitos y marca el correo de la cuenta como verificado."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Disponible únicamente para el propietario."}), 403

    owner = u_row['username']
    if _verificar_rate_limit_agente(f"app_em_chk:{owner.lower()}", max_intentos=6, ventana_seg=600):
        return jsonify({"ok": False, "msg": "Demasiados intentos incorrectos. Solicita un código nuevo en 10 minutos."}), 429

    data = request.get_json(silent=True) or {}
    cod_in = str(data.get('codigo') or '').strip()
    if not re.match(r'^\d{6}$', cod_in):
        return jsonify({"ok": False, "msg": "Ingresa el código numérico de 6 dígitos."}), 400

    tok_db = str(u_row.get('email_token') or '').strip()
    exp_db = str(u_row.get('email_token_exp') or '').strip()
    ahora_s = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    if not tok_db or not exp_db or ahora_s > exp_db:
        return jsonify({"ok": False, "msg": "El código expiró. Pulsa Reenviar código."}), 400
    if not secrets.compare_digest(cod_in, tok_db):
        return jsonify({"ok": False, "msg": "Código incorrecto. Revisa tu bandeja o Spam."}), 400

    cur.execute("UPDATE usuarios SET email_verificado=1, email_token='', email_token_exp='' WHERE LOWER(username)=LOWER(%s)", (owner,))
    return jsonify({"ok": True, "email_verificado": True, "msg": "¡Correo verificado! Tu recuperación de contraseña por email ya está activa."}), 200


@agente_bp.route('/api/app/seguridad', methods=['GET', 'POST'])
def api_app_seguridad():
    """Centro nativo de Seguridad: contraseña, username, API key, 2FA TOTP y dispositivos de confianza."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Módulo disponible únicamente para el propietario."}), 403

    owner = u_row['username']
    owner_key = owner.lower()

    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        accion = str(data.get('accion') or '').strip()

        if accion == 'regenerar_key':
            nueva_k = generar_api_key()
            cur.execute("UPDATE usuarios SET api_key=%s WHERE LOWER(username)=LOWER(%s)", (nueva_k, owner))
            return jsonify({"ok": True, "api_key": nueva_k, "msg": "API Key regenerada y vinculada correctamente."}), 200

        if accion == 'cambiar_username':
            nuevo_u = str(data.get('nuevo_username') or '').strip()
            if owner_key == 'admin':
                return jsonify({"ok": False, "msg": "La cuenta principal Admin no puede cambiar de nombre."}), 403
            if len(nuevo_u) < 3 or len(nuevo_u) > 30 or ' ' in nuevo_u:
                return jsonify({"ok": False, "msg": "El usuario debe tener entre 3 y 30 caracteres sin espacios."}), 400
            if nuevo_u == owner:
                return jsonify({"ok": False, "msg": "El nombre de usuario no tuvo cambios."}), 400
            cur.execute("SELECT id FROM usuarios WHERE LOWER(username)=LOWER(%s) AND LOWER(username) != LOWER(%s)", (nuevo_u, owner))
            if cur.fetchone():
                return jsonify({"ok": False, "msg": "Ese nombre de usuario ya está en uso."}), 409
            cur.execute("UPDATE usuarios SET username=%s WHERE LOWER(username)=LOWER(%s)", (nuevo_u, owner))
            try:
                cur.execute("UPDATE usuarios SET parent_owner=%s WHERE LOWER(parent_owner)=LOWER(%s) AND rol='tecnico'", (nuevo_u, owner))
            except Exception:
                pass
            for tbl, col in [
                ('mineros_activos', 'owner'), ('granjas_sedes', 'owner'),
                ('nombres_mineros', 'owner'), ('logs_mineros', 'owner'),
                ('historial_nube', 'owner'), ('cola_comandos', 'owner'),
                ('registro_alertas', 'owner'), ('movimientos_saldo', 'username'),
                ('enlaces_hosting', 'owner'), ('hosting_cuentas', 'owner'),
                ('racks_sedes', 'owner'), ('agentes_conectados', 'owner'),
                ('mineros_descubiertos', 'owner'), ('dispositivos_confianza', 'username'),
                ('pagos_usdt', 'username'), ('firmware_ota', 'owner'),
                ('firmware_ota_jobs', 'owner'), ('cupones_canjeados', 'username'),
                ('mineros_excluidos', 'owner')
            ]:
                try:
                    cur.execute(f"UPDATE {tbl} SET {col}=%s WHERE LOWER({col})=LOWER(%s)", (nuevo_u, owner))
                except Exception:
                    pass
            return jsonify({"ok": True, "username": nuevo_u, "msg": f"Usuario actualizado a '@{nuevo_u}'."}), 200

        if accion == 'cambiar_password':
            act_p = str(data.get('actual_pass') or '')
            p1 = str(data.get('nueva_pass') or '')
            p2 = str(data.get('confirm_pass') or '')
            if not act_p or not verificar_password(u_row.get('password'), act_p):
                return jsonify({"ok": False, "msg": "La contraseña actual no es correcta."}), 403
            if len(p1) < 6:
                return jsonify({"ok": False, "msg": "La nueva contraseña debe tener al menos 6 caracteres."}), 400
            if p1 != p2:
                return jsonify({"ok": False, "msg": "Las contraseñas nuevas no coinciden."}), 400
            cur.execute("UPDATE usuarios SET password=%s WHERE LOWER(username)=LOWER(%s)", (generate_password_hash(p1), owner))
            try:
                cur.execute("DELETE FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s)", (owner,))
            except Exception:
                pass
            notificar_alerta_seguridad("Contraseña actualizada", f"Usuario {owner} cambió su clave desde la app móvil.", _client_ip_app())
            return jsonify({"ok": True, "msg": "Contraseña actualizada y cifrada correctamente."}), 200

        if accion == 'cambiar_email':
            act_p = str(data.get('actual_pass') or '')
            nuevo_em = str(data.get('nuevo_email') or '').strip().lower()
            if not act_p or not verificar_password(u_row.get('password'), act_p):
                return jsonify({"ok": False, "msg": "La contraseña actual no es correcta."}), 403
            if not re.match(r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$', nuevo_em) or len(nuevo_em) > 120:
                return jsonify({"ok": False, "msg": "Ingresa un correo electrónico válido."}), 400
            if es_email_desechable(nuevo_em):
                return jsonify({"ok": False, "msg": "No se permiten correos temporales o desechables. Usa tu correo personal o de empresa."}), 400
            cur_em = str(u_row.get('email') or '').strip().lower()
            if nuevo_em == cur_em:
                return jsonify({"ok": False, "msg": "El correo electrónico no tuvo cambios."}), 400
            if email_ya_registrado(cur, nuevo_em, excluir_username=owner):
                return jsonify({"ok": False, "msg": "Este correo electrónico ya está registrado en otra cuenta."}), 409

            transporte_ok = email_transporte_activo()
            if transporte_ok:
                cod_otp = f"{secrets.randbelow(900000) + 100000}"
                exp_otp = (datetime.utcnow() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
                cur.execute(
                    "UPDATE usuarios SET email=%s, email_verificado=0, email_token=%s, email_token_exp=%s WHERE LOWER(username)=LOWER(%s)",
                    (nuevo_em, cod_otp, exp_otp, owner)
                )
                enviar_email_codigo_async(nuevo_em, cod_otp, owner)
                notificar_alerta_seguridad("Correo actualizado", f"Usuario {owner} actualizó su correo (pendiente verificación) desde la app móvil.", _client_ip_app())
                return jsonify({
                    "ok": True,
                    "email": nuevo_em,
                    "email_verificado": False,
                    "requiere_verificacion": True,
                    "email_masked": enmascarar_email(nuevo_em),
                    "msg": f"Correo actualizado a '{nuevo_em}'. Enviamos un código de 6 dígitos para verificarlo (opcional)."
                }), 200
            else:
                cur.execute(
                    "UPDATE usuarios SET email=%s, email_verificado=1, email_token='', email_token_exp='' WHERE LOWER(username)=LOWER(%s)",
                    (nuevo_em, owner)
                )
                notificar_alerta_seguridad("Correo actualizado", f"Usuario {owner} actualizó su correo desde la app móvil.", _client_ip_app())
                return jsonify({
                    "ok": True,
                    "email": nuevo_em,
                    "email_verificado": True,
                    "requiere_verificacion": False,
                    "msg": f"Correo actualizado a '{nuevo_em}'."
                }), 200

        if accion == '2fa_iniciar':
            secret = generar_totp_secret()
            with _app_sec_lock:
                _app_2fa_pending[owner_key] = {"secret": secret, "exp": time.time() + 600}
            uri = f"otpauth://totp/ElMineroGris:{owner}?secret={secret}&issuer=ElMineroGris"
            qr_b64 = generar_qr_base64(uri)
            return jsonify({"ok": True, "secret": secret, "uri": uri, "qr_b64": qr_b64}), 200

        if accion == '2fa_confirmar':
            codigo = str(data.get('codigo') or '').strip().replace(' ', '')
            with _app_sec_lock:
                rec = _app_2fa_pending.get(owner_key)
            if not rec or time.time() > rec['exp']:
                return jsonify({"ok": False, "msg": "Configuración 2FA expirada. Genera un código nuevo."}), 400
            secret = rec['secret']
            if not verificar_totp(secret, codigo):
                return jsonify({"ok": False, "msg": "Código 2FA incorrecto. Revisa la hora de tu teléfono."}), 400
            cur.execute("UPDATE usuarios SET totp_secret=%s, totp_activo=1 WHERE LOWER(username)=LOWER(%s)", (secret, owner))
            with _app_sec_lock:
                _app_2fa_pending.pop(owner_key, None)
            notificar_alerta_seguridad("2FA Activado", f"Usuario {owner} activó 2FA desde la app.", _client_ip_app())
            return jsonify({"ok": True, "msg": "¡Autenticación 2FA activada con éxito!"}), 200

        if accion == '2fa_ver':
            sec = str(u_row.get('totp_secret') or '').strip()
            if not sec or a_int_seguro(u_row.get('totp_activo'), 0) != 1:
                return jsonify({"ok": False, "msg": "El 2FA no está activo en esta cuenta."}), 400
            uri = f"otpauth://totp/ElMineroGris:{owner}?secret={sec}&issuer=ElMineroGris"
            return jsonify({"ok": True, "secret": sec, "uri": uri, "qr_b64": generar_qr_base64(uri)}), 200

        if accion == '2fa_desactivar':
            codigo = str(data.get('codigo') or '').strip().replace(' ', '')
            if a_int_seguro(u_row.get('totp_activo'), 0) != 1:
                return jsonify({"ok": False, "msg": "El 2FA ya está desactivado."}), 400
            if not verificar_totp(u_row.get('totp_secret'), codigo):
                return jsonify({"ok": False, "msg": "Código 2FA incorrecto para desactivar."}), 400
            cur.execute("UPDATE usuarios SET totp_activo=0, totp_secret='' WHERE LOWER(username)=LOWER(%s)", (owner,))
            notificar_alerta_seguridad("2FA Desactivado", f"Usuario {owner} desactivó 2FA desde la app.", _client_ip_app())
            return jsonify({"ok": True, "msg": "Protección 2FA desactivada."}), 200

        if accion == 'revocar_dispositivo':
            disp_id = a_int_seguro(data.get('id'), 0)
            if disp_id <= 0:
                return jsonify({"ok": False, "msg": "ID inválido."}), 400
            cur.execute("DELETE FROM dispositivos_confianza WHERE id=%s AND LOWER(username)=LOWER(%s)", (disp_id, owner))
            return jsonify({"ok": True, "msg": "Dispositivo revocado correctamente."}), 200

        if accion == 'revocar_todos_dispositivos':
            cur.execute("DELETE FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s)", (owner,))
            return jsonify({"ok": True, "msg": "Todos los dispositivos de confianza fueron revocados."}), 200

        return jsonify({"ok": False, "msg": "Acción no reconocida."}), 400

    ahora_dt = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        "SELECT id, dispositivo, ip, fecha_creacion, expira_en, COALESCE(ubicacion, '') as ubicacion FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s) AND expira_en > %s ORDER BY id DESC",
        (owner, ahora_dt)
    )
    dispositivos_out = []
    for d in (cur.fetchall() or []):
        info = desglosar_dispositivo_info(d.get('dispositivo') or 'Navegador Web')
        d_ip = d.get('ip') or ''
        d_loc = (d.get('ubicacion') or '').strip()
        if (not d_loc or len(d_loc) <= 3 or 'desconocid' in d_loc.lower()) and d_ip:
            d_loc_n = obtener_ubicacion_ip(d_ip, None)
            if d_loc_n and 'desconocid' not in d_loc_n.lower():
                d_loc = d_loc_n
        dispositivos_out.append({
            "id": a_int_seguro(d.get('id'), 0),
            "dispositivo": f"{info['modelo']} · {info['navegador']}",
            "ip": d_ip or "Desconocida",
            "ubicacion": d_loc or "Ubicación no registrada",
            "fecha_creacion": str(d.get('fecha_creacion') or ''),
            "expira_en": str(d.get('expira_en') or '')
        })
    ak = str(u_row.get('api_key') or '')
    ak_mask = f"{ak[:6]}••••{ak[-4:]}" if len(ak) > 12 else "••••••••"
    return jsonify({
        "ok": True,
        "username": owner,
        "email": str(u_row.get('email') or ''),
        "email_verificado": bool(a_int_seguro(u_row.get('email_verificado'), 1) == 1),
        "email_envio_activo": bool(email_transporte_activo()),
        "api_key": ak,
        "api_key_masked": ak_mask,
        "totp_activo": bool(a_int_seguro(u_row.get('totp_activo'), 0) == 1),
        "dispositivos": dispositivos_out
    }), 200


@agente_bp.route('/api/app/hosting', methods=['GET', 'POST'])
def api_app_hosting():
    """Gestión nativa de Enlaces Públicos de Hosting (/h/<token>) y Cuentas de Clientes Hosting."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado para Técnicos."}), 403

    owner = u_row['username']
    _, _, _dias_host = evaluar_plan_usuario(cur, u_row)
    es_pro_host = False if _dias_host == 0 else tiene_pro_avanzado(u_row)
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        accion = str(data.get('accion') or '').strip()
        if accion in ('crear_enlace', 'crear_cuenta') and not es_pro_host:
            return jsonify({
                "ok": False, "requiere_pro": True, "nivel_requerido": "pro",
                "msg": "Crear enlaces y cuentas de Hosting requiere Prueba Pro o Plan Pro (20 ASICs)."
            }), 403

        if accion == 'crear_enlace':
            titulo = (str(data.get('titulo') or 'Cliente Hosting')).strip()[:60] or 'Cliente Hosting'
            ips_sel = [str(x).strip() for x in (data.get('ips') or []) if str(x).strip()]
            if not ips_sel:
                return jsonify({"ok": False, "msg": "Selecciona al menos un ASIC para el enlace."}), 400
            token = secrets.token_urlsafe(12)
            ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            cur.execute(
                "INSERT INTO enlaces_hosting (owner, token, titulo, ips_json, activo, fecha_creacion) VALUES (%s, %s, %s, %s, 1, %s)",
                (owner, token, titulo, json.dumps(ips_sel), ahora)
            )
            return jsonify({"ok": True, "url": f"https://elminerogris.com/h/{token}", "msg": f"Enlace '{titulo}' creado."}), 200

        if accion == 'eliminar_enlace':
            eid = a_int_seguro(data.get('enlace_id'), 0)
            cur.execute("DELETE FROM enlaces_hosting WHERE id=%s AND LOWER(owner)=LOWER(%s)", (eid, owner))
            return jsonify({"ok": True, "msg": "Enlace revocado."}), 200

        if accion == 'crear_cuenta':
            u_cli = str(data.get('username') or '').strip()
            p_cli = str(data.get('password') or '')
            nombre = str(data.get('nombre_display') or 'Cliente').strip()[:60] or 'Cliente'
            email = str(data.get('email') or '').strip()[:120]
            ips_sel = [str(x).strip() for x in (data.get('ips') or []) if str(x).strip()]
            notas = str(data.get('notas') or '').strip()[:200]
            perms_in = data.get('permisos') or {}
            permisos = {
                "ver_estado": True,
                "ver_logs": bool(perms_in.get('ver_logs')),
                "reiniciar": bool(perms_in.get('reiniciar')),
                "cambiar_pools": bool(perms_in.get('cambiar_pools')),
                "blink_led": bool(perms_in.get('blink_led')),
            }
            if len(u_cli) < 3 or len(u_cli) > 30 or ' ' in u_cli:
                return jsonify({"ok": False, "msg": "Usuario debe tener entre 3 y 30 caracteres sin espacios."}), 400
            if len(p_cli) < 6:
                return jsonify({"ok": False, "msg": "Contraseña mínima de 6 caracteres."}), 400
            if not ips_sel:
                return jsonify({"ok": False, "msg": "Selecciona al menos un ASIC para el cliente."}), 400
            cur.execute("SELECT id FROM hosting_cuentas WHERE LOWER(owner)=LOWER(%s) AND LOWER(username)=LOWER(%s)", (owner, u_cli))
            if cur.fetchone():
                return jsonify({"ok": False, "msg": f"Ya existe una cuenta de cliente '{u_cli}'."}), 409
            ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("""
                INSERT INTO hosting_cuentas (owner, username, password, nombre_display, email, ips_json, permisos_json, activo, fecha_creacion, notas)
                VALUES (%s, %s, %s, %s, %s, %s, %s, 1, %s, %s)
            """, (owner, u_cli, generate_password_hash(p_cli), nombre, email, json.dumps(ips_sel), json.dumps(permisos), ahora, notas))
            return jsonify({"ok": True, "msg": f"Cuenta de cliente '{u_cli}' creada."}), 200

        if accion == 'actualizar_cuenta':
            cid = a_int_seguro(data.get('cuenta_id'), 0)
            ips_sel = [str(x).strip() for x in (data.get('ips') or []) if str(x).strip()]
            nombre = str(data.get('nombre_display') or 'Cliente').strip()[:60] or 'Cliente'
            notas = str(data.get('notas') or '').strip()[:200]
            perms_in = data.get('permisos') or {}
            permisos = {
                "ver_estado": True,
                "ver_logs": bool(perms_in.get('ver_logs')),
                "reiniciar": bool(perms_in.get('reiniciar')),
                "cambiar_pools": bool(perms_in.get('cambiar_pools')),
                "blink_led": bool(perms_in.get('blink_led')),
            }
            new_pass = str(data.get('new_password') or '').strip()
            if new_pass and len(new_pass) < 6:
                return jsonify({"ok": False, "msg": "La nueva contraseña debe tener al menos 6 caracteres."}), 400
            if new_pass:
                cur.execute("UPDATE hosting_cuentas SET nombre_display=%s, ips_json=%s, permisos_json=%s, notas=%s, password=%s WHERE id=%s AND LOWER(owner)=LOWER(%s)",
                            (nombre, json.dumps(ips_sel), json.dumps(permisos), notas, generate_password_hash(new_pass), cid, owner))
            else:
                cur.execute("UPDATE hosting_cuentas SET nombre_display=%s, ips_json=%s, permisos_json=%s, notas=%s WHERE id=%s AND LOWER(owner)=LOWER(%s)",
                            (nombre, json.dumps(ips_sel), json.dumps(permisos), notas, cid, owner))
            return jsonify({"ok": True, "msg": "Cliente actualizado."}), 200

        if accion == 'toggle_cuenta':
            cid = a_int_seguro(data.get('cuenta_id'), 0)
            cur.execute("SELECT activo FROM hosting_cuentas WHERE id=%s AND LOWER(owner)=LOWER(%s)", (cid, owner))
            row = cur.fetchone()
            if not row:
                return jsonify({"ok": False, "msg": "Cuenta no encontrada."}), 404
            nuevo = 0 if a_int_seguro(row.get('activo'), 1) == 1 else 1
            cur.execute("UPDATE hosting_cuentas SET activo=%s WHERE id=%s AND LOWER(owner)=LOWER(%s)", (nuevo, cid, owner))
            return jsonify({"ok": True, "msg": "Cuenta activada." if nuevo == 1 else "Cuenta suspendida."}), 200

        if accion == 'eliminar_cuenta':
            cid = a_int_seguro(data.get('cuenta_id'), 0)
            cur.execute("DELETE FROM hosting_cuentas WHERE id=%s AND LOWER(owner)=LOWER(%s)", (cid, owner))
            return jsonify({"ok": True, "msg": "Cuenta de cliente eliminada."}), 200

        return jsonify({"ok": False, "msg": "Acción inválida."}), 400

    cur.execute("SELECT * FROM enlaces_hosting WHERE LOWER(owner)=LOWER(%s) ORDER BY id DESC", (owner,))
    enlaces = []
    for e in (cur.fetchall() or []):
        try:
            ips_l = json.loads(e.get('ips_json') or '[]')
        except Exception:
            ips_l = []
        tok = str(e.get('token') or '')
        enlaces.append({
            "id": a_int_seguro(e.get('id'), 0),
            "titulo": str(e.get('titulo') or 'Hosting'),
            "token": tok,
            "url": f"https://elminerogris.com/h/{tok}",
            "ips": ips_l,
            "activo": bool(a_int_seguro(e.get('activo'), 1) == 1),
            "fecha_creacion": str(e.get('fecha_creacion') or '')
        })

    cur.execute("SELECT * FROM hosting_cuentas WHERE LOWER(owner)=LOWER(%s) ORDER BY id DESC", (owner,))
    cuentas = []
    for c in (cur.fetchall() or []):
        try:
            ips_l = json.loads(c.get('ips_json') or '[]')
        except Exception:
            ips_l = []
        try:
            p_l = json.loads(c.get('permisos_json') or '{}')
        except Exception:
            p_l = {}
        cuentas.append({
            "id": a_int_seguro(c.get('id'), 0),
            "username": str(c.get('username') or ''),
            "nombre_display": str(c.get('nombre_display') or 'Cliente'),
            "email": str(c.get('email') or ''),
            "ips": ips_l,
            "permisos": {
                "ver_estado": True,
                "ver_logs": bool(p_l.get('ver_logs')),
                "reiniciar": bool(p_l.get('reiniciar')),
                "cambiar_pools": bool(p_l.get('cambiar_pools')),
                "blink_led": bool(p_l.get('blink_led')),
            },
            "activo": bool(a_int_seguro(c.get('activo'), 1) == 1),
            "notas": str(c.get('notas') or ''),
            "fecha_creacion": str(c.get('fecha_creacion') or '')
        })

    cur.execute("SELECT ip, modelo, worker1 FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (owner,))
    filas_m = sorted(cur.fetchall() or [], key=ordenar_ip_key)
    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (owner,))
    n_dict = {r['ip']: r['nombre'] for r in (cur.fetchall() or [])}
    mineros_disp = [{
        "ip": m['ip'],
        "nombre": nombre_inteligente_minero(m['ip'], n_dict, m.get('worker1')),
        "modelo": m.get('modelo') or 'Antminer'
    } for m in filas_m]

    return jsonify({"ok": True, "es_pro_avanzado": bool(es_pro_host), "enlaces": enlaces, "cuentas": cuentas, "mineros": mineros_disp}), 200


@agente_bp.route('/api/app/tecnicos', methods=['GET', 'POST'])
def api_app_tecnicos():
    """Gestión nativa de subcuentas con rol Técnico."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado."}), 403

    owner = u_row['username']
    _, _, _dias_tec = evaluar_plan_usuario(cur, u_row)
    es_pro_tec = False if _dias_tec == 0 else tiene_pro_avanzado(u_row)
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        accion = str(data.get('accion') or '').strip()
        if accion == 'crear_tecnico':
            if not es_pro_tec:
                return jsonify({
                    "ok": False, "requiere_pro": True, "nivel_requerido": "pro",
                    "msg": "Las subcuentas Técnico requieren Prueba Pro o Plan Pro (20 ASICs)."
                }), 403
            u_tec = str(data.get('username') or '').strip()
            p_tec = str(data.get('password') or '')
            if len(u_tec) < 3 or len(u_tec) > 30 or ' ' in u_tec:
                return jsonify({"ok": False, "msg": "El usuario debe tener entre 3 y 30 caracteres sin espacios."}), 400
            if len(p_tec) < 6:
                return jsonify({"ok": False, "msg": "La contraseña debe tener al menos 6 caracteres."}), 400
            cur.execute("SELECT id FROM usuarios WHERE LOWER(username)=LOWER(%s)", (u_tec,))
            if cur.fetchone():
                return jsonify({"ok": False, "msg": "Ese nombre de usuario ya está en uso."}), 409
            hoy = datetime.utcnow().strftime("%Y-%m-%d")
            cur.execute(
                "INSERT INTO usuarios (username, password, fecha_registro, plan, api_key, parent_owner, rol) VALUES (%s, %s, %s, 'Pro', %s, %s, 'tecnico')",
                (u_tec, generate_password_hash(p_tec), hoy, generar_api_key(), owner)
            )
            return jsonify({"ok": True, "msg": f"Subcuenta Técnico '{u_tec}' creada correctamente."}), 200
        if accion == 'eliminar_tecnico':
            tid = a_int_seguro(data.get('tec_id'), 0)
            cur.execute("DELETE FROM usuarios WHERE id=%s AND LOWER(parent_owner)=LOWER(%s) AND rol='tecnico'", (tid, owner))
            return jsonify({"ok": True, "msg": "Técnico eliminado."}), 200
        return jsonify({"ok": False, "msg": "Acción inválida."}), 400

    cur.execute(
        "SELECT id, username, fecha_registro, ultima_conexion FROM usuarios WHERE LOWER(parent_owner)=LOWER(%s) AND rol='tecnico' ORDER BY id DESC",
        (owner,)
    )
    tecs = [{
        "id": a_int_seguro(t.get('id'), 0),
        "username": str(t.get('username') or ''),
        "fecha_registro": str(t.get('fecha_registro') or ''),
        "ultima_conexion": str(t.get('ultima_conexion') or '')
    } for t in (cur.fetchall() or [])]
    return jsonify({"ok": True, "tecnicos": tecs}), 200


@agente_bp.route('/api/app/racks', methods=['GET', 'POST'])
def api_app_racks():
    """Gestión y mapa interactivo de Racks y Posiciones nativo dentro de la app."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado para Técnicos."}), 403

    owner = u_row['username']
    _, _, _dias_rk = evaluar_plan_usuario(cur, u_row)
    es_pro_rk = False if _dias_rk == 0 else tiene_pro_avanzado(u_row)
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        accion = str(data.get('accion') or '').strip()
        if accion in ('crear', 'editar', 'asignar') and not es_pro_rk:
            return jsonify({
                "ok": False, "requiere_pro": True, "nivel_requerido": "pro",
                "msg": "El Mapa Visual de Racks requiere Prueba Pro o Plan Pro (20 ASICs)."
            }), 403
        if accion == 'crear':
            nombre = str(data.get('nombre') or '').strip()[:40]
            filas = max(1, min(12, a_int_seguro(data.get('filas'), 4)))
            columnas = max(1, min(16, a_int_seguro(data.get('columnas'), 6)))
            if not nombre:
                return jsonify({"ok": False, "msg": "Ingresa un nombre para el rack."}), 400
            cur.execute("""
                INSERT INTO racks_sedes (owner, nombre, filas, columnas)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (owner, nombre) DO UPDATE SET filas=EXCLUDED.filas, columnas=EXCLUDED.columnas
            """, (owner, nombre, filas, columnas))
            return jsonify({"ok": True, "msg": f"Rack '{nombre}' guardado."}), 200

        if accion == 'editar':
            rid = a_int_seguro(data.get('id'), 0)
            nuevo_nom = str(data.get('nombre') or '').strip()[:40]
            filas = max(1, min(12, a_int_seguro(data.get('filas'), 4)))
            columnas = max(1, min(16, a_int_seguro(data.get('columnas'), 6)))
            if rid <= 0 or not nuevo_nom:
                return jsonify({"ok": False, "msg": "Datos de rack inválidos."}), 400
            cur.execute("SELECT nombre FROM racks_sedes WHERE LOWER(owner)=LOWER(%s) AND id=%s", (owner, rid))
            r_old = cur.fetchone()
            if not r_old:
                return jsonify({"ok": False, "msg": "Rack no encontrado."}), 404
            cur.execute("UPDATE racks_sedes SET nombre=%s, filas=%s, columnas=%s WHERE id=%s AND LOWER(owner)=LOWER(%s)", (nuevo_nom, filas, columnas, rid, owner))
            if nuevo_nom != r_old['nombre']:
                cur.execute("UPDATE mineros_activos SET rack_nombre=%s WHERE LOWER(owner)=LOWER(%s) AND rack_nombre=%s", (nuevo_nom, owner, r_old['nombre']))
            cur.execute("UPDATE mineros_activos SET rack_nombre='', rack_fila=0, rack_col=0 WHERE LOWER(owner)=LOWER(%s) AND rack_nombre=%s AND (rack_fila > %s OR rack_col > %s)", (owner, nuevo_nom, filas, columnas))
            return jsonify({"ok": True, "msg": f"Rack '{nuevo_nom}' actualizado."}), 200

        if accion == 'eliminar':
            nombre = str(data.get('nombre') or '').strip()
            if not nombre:
                return jsonify({"ok": False, "msg": "Nombre requerido."}), 400
            cur.execute("UPDATE mineros_activos SET rack_nombre='', rack_fila=0, rack_col=0 WHERE LOWER(owner)=LOWER(%s) AND rack_nombre=%s", (owner, nombre))
            cur.execute("DELETE FROM racks_sedes WHERE LOWER(owner)=LOWER(%s) AND nombre=%s", (owner, nombre))
            return jsonify({"ok": True, "msg": f"Rack '{nombre}' eliminado."}), 200

        if accion == 'asignar':
            ip_t = str(data.get('ip') or '').strip()
            r_nom = str(data.get('rack_nombre') or '').strip()
            fila = a_int_seguro(data.get('fila'), 0)
            col = a_int_seguro(data.get('col'), 0)
            if r_nom and fila > 0 and col > 0:
                cur.execute("UPDATE mineros_activos SET rack_nombre='', rack_fila=0, rack_col=0 WHERE LOWER(owner)=LOWER(%s) AND rack_nombre=%s AND rack_fila=%s AND rack_col=%s",
                            (owner, r_nom, fila, col))
            if ip_t:
                cur.execute("UPDATE mineros_activos SET rack_nombre=%s, rack_fila=%s, rack_col=%s WHERE LOWER(owner)=LOWER(%s) AND ip=%s",
                            (r_nom, fila, col, owner, ip_t))
            return jsonify({"ok": True, "msg": "Posición en rack actualizada."}), 200

        return jsonify({"ok": False, "msg": "Acción inválida."}), 400

    cur.execute("SELECT * FROM racks_sedes WHERE LOWER(owner)=LOWER(%s) ORDER BY id ASC", (owner,))
    racks_db = cur.fetchall() or []
    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (owner,))
    filas_m = deduplicar_mineros_activos(cur, owner, cur.fetchall(), limpiar_db=False)
    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (owner,))
    nombres_d = {r['ip']: r['nombre'] for r in (cur.fetchall() or [])}

    mineros_out = []
    for m in filas_m:
        ip = m['ip']
        segs = calcular_segundos_desconectado(m.get('ultima_act'))
        es_on = (segs < 300) and (not es_fila_fantasma_sin_telemetria(m))
        mineros_out.append({
            "ip": ip,
            "nombre": nombre_inteligente_minero(ip, nombres_d, m.get('worker1')),
            "modelo": str(m.get('modelo') or 'Antminer'),
            "online": es_on,
            "hashrate": round(a_float_seguro(m.get('hashrate'), 0.0), 1) if es_on else 0.0,
            "unidad": str(m.get('unidad') or 'TH/s'),
            "temp": a_int_seguro(m.get('temp_max'), 0) if es_on else 0,
            "rack_nombre": str(m.get('rack_nombre') or '').strip(),
            "rack_fila": a_int_seguro(m.get('rack_fila'), 0),
            "rack_col": a_int_seguro(m.get('rack_col'), 0)
        })
    racks_out = [{
        "id": a_int_seguro(rk.get('id'), 0),
        "nombre": str(rk.get('nombre') or ''),
        "filas": max(1, min(12, a_int_seguro(rk.get('filas'), 4))),
        "columnas": max(1, min(16, a_int_seguro(rk.get('columnas'), 6)))
    } for rk in racks_db]
    return jsonify({"ok": True, "es_pro_avanzado": bool(es_pro_rk), "racks": racks_out, "mineros": mineros_out}), 200


@agente_bp.route('/api/app/firmware', methods=['GET', 'POST'])
def api_app_firmware():
    """Gestión y flasheo masivo de Firmware OTA nativo desde la app."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado."}), 403

    owner = u_row['username']
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        accion = str(data.get('accion') or '').strip()
        if accion == 'eliminar':
            fw_id = a_int_seguro(data.get('firmware_id'), 0)
            cur.execute("SELECT nombre_archivo FROM firmware_ota WHERE id=%s AND LOWER(owner)=LOWER(%s)", (fw_id, owner))
            row = cur.fetchone()
            if not row:
                return jsonify({"ok": False, "msg": "Firmware no encontrado."}), 404
            fw_dir = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'firmware_uploads'))
            cand = os.path.realpath(os.path.join(fw_dir, str(row.get('nombre_archivo') or '')))
            if cand.startswith(fw_dir + os.sep) and os.path.exists(cand):
                try:
                    os.remove(cand)
                except Exception:
                    pass
            cur.execute("DELETE FROM firmware_ota_jobs WHERE firmware_id=%s AND LOWER(owner)=LOWER(%s)", (fw_id, owner))
            cur.execute("DELETE FROM firmware_ota WHERE id=%s AND LOWER(owner)=LOWER(%s)", (fw_id, owner))
            return jsonify({"ok": True, "msg": "Firmware eliminado."}), 200

        if accion == 'flashear':
            fw_id = a_int_seguro(data.get('firmware_id'), 0)
            ips = [str(x).strip() for x in (data.get('ips') or []) if str(x).strip()]
            if fw_id <= 0 or not ips:
                return jsonify({"ok": False, "msg": "Selecciona un firmware y al menos un ASIC."}), 400
            cur.execute("SELECT id, nombre, checksum_sha256 FROM firmware_ota WHERE id=%s AND LOWER(owner)=LOWER(%s)", (fw_id, owner))
            fw = cur.fetchone()
            if not fw:
                return jsonify({"ok": False, "msg": "Firmware no encontrado."}), 404
            ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            api_k = str(u_row.get('api_key') or '')
            jobs_creados = 0
            omitidos_fw = 0
            for ip_c in ips:
                cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip_c))
                r_ag = cur.fetchone()
                if not r_ag or not asic_esta_online(r_ag):
                    omitidos_fw += 1
                    continue
                ag_id = str(r_ag.get('agent_id') or 'default').strip() or 'default'
                cur.execute("""
                    INSERT INTO firmware_ota_jobs (owner, firmware_id, agent_id, ip, estado, progreso, mensaje, fecha_creacion)
                    VALUES (%s, %s, %s, %s, 'pendiente', 0, 'En cola de actualización', %s)
                """, (owner, fw_id, ag_id, ip_c, ahora))
                cmd_str = f"flash_firmware|{fw_id}|{fw['checksum_sha256']}|{api_k}"
                ok_ws = enviar_orden_tunel(owner, ip_c, cmd_str, agent_id=ag_id)
                cur.execute("INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, %s, %s, %s)",
                            (owner, ag_id, ip_c, cmd_str, 'enviado' if ok_ws else 'pendiente', ahora))
                jobs_creados += 1
            if jobs_creados == 0:
                return jsonify({
                    "ok": False, "offline": True,
                    "msg": "No se puede flashear firmware en equipos desconectados. Enciéndelos primero."
                }), 409
            msg_fw = f"OTA enviada a {jobs_creados} ASIC(s) en línea ({fw['nombre']})."
            if omitidos_fw > 0:
                msg_fw += f" Se omitieron {omitidos_fw} desconectado(s)."
            return jsonify({"ok": True, "msg": msg_fw}), 200

        return jsonify({"ok": False, "msg": "Acción inválida."}), 400

    cur.execute("SELECT id, nombre, modelo_compatible, version, tamano_mb, checksum_sha256, fecha_subida FROM firmware_ota WHERE LOWER(owner)=LOWER(%s) ORDER BY id DESC", (owner,))
    fws = [{
        "id": a_int_seguro(r.get('id'), 0),
        "nombre": str(r.get('nombre') or ''),
        "modelo": str(r.get('modelo_compatible') or 'Universal'),
        "version": str(r.get('version') or '-'),
        "tamano_mb": a_float_seguro(r.get('tamano_mb'), 0.0),
        "checksum": str(r.get('checksum_sha256') or '')[:12],
        "fecha": str(r.get('fecha_subida') or '')
    } for r in (cur.fetchall() or [])]

    cur.execute("""
        SELECT j.id, j.ip, j.estado, j.progreso, j.mensaje, j.fecha_creacion, f.nombre AS fw_nombre
        FROM firmware_ota_jobs j
        LEFT JOIN firmware_ota f ON f.id = j.firmware_id AND f.owner = j.owner
        WHERE LOWER(j.owner)=LOWER(%s) ORDER BY j.id DESC LIMIT 40
    """, (owner,))
    jobs = [{
        "id": a_int_seguro(j.get('id'), 0),
        "ip": str(j.get('ip') or ''),
        "estado": str(j.get('estado') or 'pendiente'),
        "progreso": a_int_seguro(j.get('progreso'), 0),
        "mensaje": str(j.get('mensaje') or ''),
        "fw_nombre": str(j.get('fw_nombre') or ''),
        "fecha": str(j.get('fecha_creacion') or '')
    } for j in (cur.fetchall() or [])]

    cur.execute("SELECT ip, modelo, firmware, fw_tipo, ultima_act, hashrate, temp_max, consumo_w, mac, serial, cadenas FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (owner,))
    filas_m = sorted(cur.fetchall() or [], key=ordenar_ip_key)
    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (owner,))
    n_dict = {r['ip']: r['nombre'] for r in (cur.fetchall() or [])}
    mineros_disp = [{
        "ip": m['ip'],
        "nombre": nombre_inteligente_minero(m['ip'], n_dict, ''),
        "modelo": str(m.get('modelo') or 'Antminer'),
        "fw": str(m.get('firmware') or '-'),
        "fw_tipo": str(m.get('fw_tipo') or 'Stock'),
        "online": asic_esta_online(m)
    } for m in filas_m]

    return jsonify({"ok": True, "firmwares": fws, "jobs": jobs, "mineros": mineros_disp}), 200


@agente_bp.route('/api/app/firmware/subir', methods=['POST'])
def api_app_firmware_subir():
    """Subida multipart de firmware OTA autenticada por X-API-KEY."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Permiso denegado."}), 403
    if 'archivo' not in request.files:
        return jsonify({"ok": False, "msg": "No se seleccionó archivo."}), 400
    archivo = request.files['archivo']
    if not archivo.filename:
        return jsonify({"ok": False, "msg": "Nombre de archivo vacío."}), 400
    ext_ok = any(archivo.filename.lower().endswith(ext) for ext in ('.tar.gz', '.img', '.bin', '.swu', '.zip', '.tar'))
    if not ext_ok:
        return jsonify({"ok": False, "msg": "Formato no válido (.tar.gz, .img, .bin, .swu, .zip, .tar)."}), 400

    data = archivo.read()
    max_sz = 300 * 1024 * 1024
    if len(data) > max_sz:
        return jsonify({"ok": False, "msg": "Archivo supera el máximo de 300 MB."}), 400

    owner = u_row['username']
    nombre_fw = (request.form.get('nombre') or archivo.filename).strip()[:80]
    modelo = (request.form.get('modelo_compatible') or '').strip()[:60]
    version = (request.form.get('version') or '').strip()[:30]
    checksum = hashlib.sha256(data).hexdigest()
    tamano_mb = round(len(data) / (1024 * 1024), 2)
    fw_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'firmware_uploads')
    os.makedirs(fw_dir, exist_ok=True)
    nombre_alm = f"{owner}_{checksum[:12]}_{secure_filename(archivo.filename)}"
    with open(os.path.join(fw_dir, nombre_alm), 'wb') as f:
        f.write(data)
    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("""
        INSERT INTO firmware_ota (owner, nombre, nombre_archivo, modelo_compatible, version, tamano_mb, checksum_sha256, notas, fecha_subida)
        VALUES (%s, %s, %s, %s, %s, %s, %s, '', %s) RETURNING id
    """, (owner, nombre_fw, nombre_alm, modelo, version, tamano_mb, checksum, ahora))
    new_id = (cur.fetchone() or {}).get('id', 0)
    return jsonify({"ok": True, "id": new_id, "msg": f"Firmware '{nombre_fw}' ({tamano_mb} MB) subido."}), 200


@agente_bp.route('/api/app/admin', methods=['GET', 'POST'])
def api_app_admin():
    """Panel Administrador 100% nativo en la app (exclusivo para cuenta principal Admin)."""
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    u_row = _autenticar_usuario_app(cur)
    if not u_row:
        return jsonify({"ok": False, "msg": "Sesión expirada."}), 401
    if str(u_row.get('username') or '').strip().lower() != 'admin' or u_row.get('_es_tecnico'):
        return jsonify({"ok": False, "msg": "Acceso exclusivo para Administrador."}), 403

    ahora_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    if request.method == 'POST':
        data = request.get_json(silent=True) or {}
        accion = str(data.get('accion') or '').strip()

        if accion == 'guardar_anuncio':
            txt_an = str(data.get('anuncio_global') or '').strip()
            cur.execute("INSERT INTO config_global (clave, valor) VALUES ('anuncio_global', %s) ON CONFLICT(clave) DO UPDATE SET valor=EXCLUDED.valor", (txt_an,))
            return jsonify({"ok": True, "msg": "Anuncio global actualizado." if txt_an else "Anuncio desactivado."}), 200

        if accion == 'limpiar_bd_manual':
            dias = max(1, min(30, a_int_seguro(data.get('dias_retencion'), 30)))
            fecha_lim = (datetime.utcnow() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")
            fecha_lim_c = (datetime.utcnow() - timedelta(days=min(dias, 7))).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("DELETE FROM historial_nube WHERE fecha < %s", (fecha_lim,))
            borrados = cur.rowcount
            cur.execute("UPDATE historial_nube SET cadenas=NULL WHERE fecha < %s AND cadenas IS NOT NULL", (fecha_lim_c,))
            cur.execute("DELETE FROM registro_alertas WHERE fecha < %s", (fecha_lim,))
            cur.execute("DELETE FROM cola_comandos WHERE estado='enviado' AND fecha < %s", (fecha_lim,))
            cur.execute("DELETE FROM mineros_activos WHERE owner NOT IN (SELECT username FROM usuarios)")
            huerf = cur.rowcount
            return jsonify({"ok": True, "msg": f"Limpieza OK: {borrados:,} filas >{dias}d y {huerf} huérfano(s)."}), 200

        if accion == 'regalar_pro':
            uid = a_int_seguro(data.get('user_id'), 0)
            dias = max(1, min(3650, a_int_seguro(data.get('dias_pro'), 15)))
            lim_raw = a_int_seguro(data.get('limite_mineros'), 10)
            lim_m = max(LIMITE_MINEROS_GRATIS, min(5000, lim_raw if lim_raw > 0 else 10))
            nota = str(data.get('nota') or '').strip()
            cur.execute("SELECT username, pro_hasta FROM usuarios WHERE id=%s", (uid,))
            target = cur.fetchone()
            if not target:
                return jsonify({"ok": False, "msg": "Usuario no encontrado."}), 404
            base_dt = datetime.utcnow()
            dt_p = parsear_fecha_pro_hasta(target.get('pro_hasta'))
            if dt_p and dt_p > base_dt:
                base_dt = dt_p
            nueva_exp = (base_dt + timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("UPDATE usuarios SET plan='Pro', pro_hasta=%s, limite_mineros=%s WHERE id=%s", (nueva_exp, lim_m, uid))
            nota_reg = f"Regalo Pro: +{dias}d ({lim_m} ASICs)" + (f" · {nota}" if nota else "")
            cur.execute("INSERT INTO movimientos_saldo (username, tipo, monto, nota, fecha) VALUES (%s, 'regalo_pro', 0, %s, %s)",
                        (target['username'], nota_reg, ahora_str))
            return jsonify({"ok": True, "msg": f"Regalo aplicado a '{target['username']}': +{dias} días ({lim_m} ASICs)."}), 200

        if accion == 'movimiento_saldo':
            uid = a_int_seguro(data.get('user_id'), 0)
            tipo_m = str(data.get('tipo_mov') or 'deposito')
            monto = abs(a_float_seguro(data.get('monto'), 0.0))
            nota = str(data.get('nota') or '').strip()
            if monto <= 0:
                return jsonify({"ok": False, "msg": "Monto inválido."}), 400
            cur.execute("SELECT username, saldo, saldo_bonus FROM usuarios WHERE id=%s", (uid,))
            target = cur.fetchone()
            if not target:
                return jsonify({"ok": False, "msg": "Usuario no encontrado."}), 404
            if tipo_m in ('bonus', 'quitar_bonus'):
                delta = -monto if tipo_m == 'quitar_bonus' else monto
                nuevo_b = max(0.0, round(a_float_seguro(target.get('saldo_bonus'), 0.0) + delta, 2))
                cur.execute("UPDATE usuarios SET saldo_bonus=%s WHERE id=%s", (nuevo_b, uid))
                cur.execute("INSERT INTO movimientos_saldo (username, tipo, monto, nota, fecha) VALUES (%s, %s, %s, %s, %s)",
                            (target['username'], 'credito_promo' if delta >= 0 else 'ajuste_promo', delta, nota or 'Crédito Promo App', ahora_str))
                return jsonify({"ok": True, "msg": f"Bonus de '{target['username']}': ${nuevo_b:.2f} USDT."}), 200
            delta = -monto if tipo_m in ('gasto', 'retiro') else monto
            nuevo_s = round(a_float_seguro(target.get('saldo'), 0.0) + delta, 2)
            cur.execute("UPDATE usuarios SET saldo=%s WHERE id=%s", (nuevo_s, uid))
            cur.execute("INSERT INTO movimientos_saldo (username, tipo, monto, nota, fecha) VALUES (%s, %s, %s, %s, %s)",
                        (target['username'], tipo_m, delta, nota, ahora_str))
            return jsonify({"ok": True, "msg": f"Saldo de '{target['username']}': ${nuevo_s:.2f} USDT."}), 200

        if accion == 'editar_usuario':
            uid = a_int_seguro(data.get('user_id'), 0)
            cur.execute("SELECT * FROM usuarios WHERE id=%s", (uid,))
            target = cur.fetchone()
            if not target:
                return jsonify({"ok": False, "msg": "Usuario no encontrado."}), 404
            old_u = target['username']
            es_adm_t = (old_u.lower() == 'admin')
            new_plan = 'Pro' if es_adm_t else str(data.get('plan') or 'Gratis')
            new_susp = 0 if es_adm_t else (1 if data.get('suspendido') else 0)
            new_notas = str(data.get('notas_admin') or '').strip()
            new_pass = str(data.get('nueva_password') or '').strip()
            extra_sql = ", pro_hasta='', limite_mineros=0" if (new_plan == 'Gratis' and not es_adm_t) else ""
            if new_pass:
                if len(new_pass) < 6:
                    return jsonify({"ok": False, "msg": "Contraseña mínima de 6 caracteres."}), 400
                cur.execute(f"UPDATE usuarios SET plan=%s, suspendido=%s, notas_admin=%s, password=%s{extra_sql} WHERE id=%s",
                            (new_plan, new_susp, new_notas, generate_password_hash(new_pass), uid))
            else:
                cur.execute(f"UPDATE usuarios SET plan=%s, suspendido=%s, notas_admin=%s{extra_sql} WHERE id=%s",
                            (new_plan, new_susp, new_notas, uid))
            return jsonify({"ok": True, "msg": f"Cuenta '{old_u}' actualizada."}), 200

        if accion == 'entrar_soporte':
            uid = a_int_seguro(data.get('user_id'), 0)
            cur.execute("SELECT id, username, api_key FROM usuarios WHERE id=%s LIMIT 1", (uid,))
            target = cur.fetchone()
            if not target:
                return jsonify({"ok": False, "msg": "Usuario no encontrado."}), 404
            t_user = str(target.get('username') or '').strip()
            if not t_user:
                return jsonify({"ok": False, "msg": "Usuario inválido."}), 400
            t_key = str(target.get('api_key') or '').strip()
            if not t_key:
                t_key = generar_api_key()
                cur.execute("UPDATE usuarios SET api_key=%s WHERE id=%s", (t_key, uid))
            return jsonify({
                "ok": True,
                "target_username": t_user,
                "target_api_key": t_key,
                "msg": f"Modo Soporte activo en @{t_user}"
            }), 200

        return jsonify({"ok": False, "msg": "Acción inválida."}), 400

    cur.execute("SELECT valor FROM config_global WHERE clave='anuncio_global' LIMIT 1")
    an_row = cur.fetchone() or {}
    anuncio = str(an_row.get('valor') or '')
    cur.execute("""
        SELECT id, username, email, fecha_registro, suspendido, plan, saldo, saldo_bonus,
               pro_hasta, limite_mineros, notas_admin, ultima_conexion, rol, parent_owner
        FROM usuarios ORDER BY id ASC
    """)
    usuarios_db = cur.fetchall() or []
    cur.execute("SELECT owner, COUNT(*) AS tot FROM mineros_activos GROUP BY owner")
    min_cnt = {str(r['owner']).lower(): a_int_seguro(r['tot'], 0) for r in (cur.fetchall() or [])}
    cur.execute("SELECT COUNT(*) AS tot FROM mineros_activos")
    tot_min_srv = a_int_seguro((cur.fetchone() or {}).get('tot'), 0)

    users_out = []
    pro_cnt = 0
    for u in usuarios_db:
        es_p, lim_ef, _ = evaluar_plan_usuario(cur, u)
        if es_p:
            pro_cnt += 1
        users_out.append({
            "id": a_int_seguro(u.get('id'), 0),
            "username": str(u.get('username') or ''),
            "email": str(u.get('email') or ''),
            "plan": "Pro" if es_p else "Gratis",
            "limite": lim_ef,
            "saldo": round(a_float_seguro(u.get('saldo'), 0.0), 2),
            "saldo_bonus": round(a_float_seguro(u.get('saldo_bonus'), 0.0), 2),
            "pro_hasta": str(u.get('pro_hasta') or '')[:10],
            "suspendido": bool(a_int_seguro(u.get('suspendido'), 0) == 1),
            "notas": str(u.get('notas_admin') or ''),
            "mineros": min_cnt.get(str(u.get('username') or '').lower(), 0),
            "rol": str(u.get('rol') or 'owner'),
            "ultima_conexion": str(u.get('ultima_conexion') or '')[:16]
        })
    return jsonify({
        "ok": True,
        "anuncio_global": anuncio,
        "total_usuarios": len(users_out),
        "total_pro": pro_cnt,
        "total_mineros": tot_min_srv,
        "usuarios": users_out
    }), 200

