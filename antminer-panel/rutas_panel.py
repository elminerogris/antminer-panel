from flask import Blueprint, redirect, request, session, jsonify, Response, g
from werkzeug.security import generate_password_hash
import psycopg2.extras, json, time, calendar, csv, io, uuid, secrets, threading, hashlib, re, socket
from datetime import datetime, timedelta

from db import get_db
from tunel import enviar_orden_tunel, tunel_esta_activo, segundos_desde_desconexion_ws
from resolver_modelos import resolver_nombre_dispositivo
from utils import (
    APK_VERSION_NAME, login_required, es_super_admin, es_cuenta_pro, generar_api_key,
    es_hash_seguro, verificar_password, a_int_seguro, a_float_seguro,
    clave_granja_minero, nombre_inteligente_minero, calcular_segundos_desconectado,
    ordenar_ip_key, obtener_datos_red, enviar_telegram, render_seguro,
    generar_totp_secret, verificar_totp, notificar_alerta_seguridad,
    parsear_dispositivo, fijar_cookie_dispositivo, limpiar_cookie_dispositivo,
    determinar_credenciales_defecto, normalizar_fabricante_marca,
    sanitizar_nombre_minero, sanitizar_nombre_granja, sanitizar_texto_seguro,
    enmascarar_email, enviar_email_codigo, enviar_email_codigo_async,
    enviar_email_recuperacion, email_transporte_activo,
    es_email_desechable, email_ya_registrado, calcular_dias_pro_restantes,
    evaluar_plan_usuario,
    tiene_watchdog, tiene_pro_avanzado, es_prueba_pro_activa,
    obtener_ubicacion_ip, desglosar_dispositivo_info, resolver_modelo_comercial,
    generar_qr_base64, normalizar_mac, normalizar_sn,
    deduplicar_mineros_activos, es_fila_fantasma_sin_telemetria, eliminar_cuenta_completa,
    asic_esta_online, notificar_capacidad_web_async, LIMITE_MINEROS_GRATIS
)

panel_bp = Blueprint('panel_bp', __name__)

_rate_lock = threading.Lock()
_rate_buckets = {}
_reset_codes = {}
_tbl_excluidos_panel_ok = False
_cols_gps_sedes_ok = False
_cols_ag_tel_panel_ok = False

def _asegurar_cols_agentes_telemetria_panel(cur):
    global _cols_ag_tel_panel_ok
    if _cols_ag_tel_panel_ok:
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
        _cols_ag_tel_panel_ok = True
    except Exception as e:
        print(f"Error asegurando columnas de telemetria en agentes_conectados: {e}")

def _construir_info_ultima_conexion(ultima_act_val):
    s_raw = str(ultima_act_val or '').strip()
    if not s_raw:
        return '', 0
    s_limpio = s_raw.replace('T', ' ').rstrip('Z')
    if '.' in s_limpio:
        s_limpio = s_limpio.split('.', 1)[0]
    if '+' in s_limpio:
        s_limpio = s_limpio.split('+', 1)[0].strip()
    try:
        dt_utc = datetime.strptime(s_limpio, "%Y-%m-%d %H:%M:%S")
        iso_z = dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        ts_num = int((dt_utc - datetime(1970, 1, 1)).total_seconds())
        return iso_z, ts_num
    except Exception:
        return s_raw, 0

def _asegurar_tabla_excluidos_panel(cur):
    global _tbl_excluidos_panel_ok
    if _tbl_excluidos_panel_ok:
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
        _tbl_excluidos_panel_ok = True
    except Exception as e:
        print(f"Error asegurando mineros_excluidos en panel: {e}")

def _asegurar_cols_gps_sedes(cur):
    global _cols_gps_sedes_ok
    if _cols_gps_sedes_ok:
        return
    try:
        cur.execute("ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS farm_lat REAL DEFAULT 0.0")
        cur.execute("ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS farm_lon REAL DEFAULT 0.0")
        cur.execute("ALTER TABLE granjas_sedes ADD COLUMN IF NOT EXISTS pais TEXT DEFAULT ''")
        _cols_gps_sedes_ok = True
    except Exception as e:
        print(f"Error asegurando columnas GPS en granjas_sedes: {e}")

def _marcar_minero_excluido_panel(cur, owner, ip_c, farm_id='', mac=''):
    _asegurar_tabla_excluidos_panel(cur)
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
        print(f"Error marcando excluido {ip_clean} en panel: {e}")

def _ip_cliente():
    cf = request.headers.get('CF-Connecting-IP', '')
    if cf:
        return cf.strip()
    xff = request.headers.get('X-Forwarded-For', '')
    return xff.split(',')[0].strip() if xff else (request.remote_addr or 'unknown')

def verificar_rate_limit(clave, max_intentos=8, ventana_seg=300):
    ahora = time.time()
    with _rate_lock:
        hist = [ts for ts in _rate_buckets.get(clave, []) if ahora - ts < ventana_seg]
        if len(hist) >= max_intentos:
            _rate_buckets[clave] = hist
            return True
        hist.append(ahora)
        _rate_buckets[clave] = hist
        return False

def _validar_origen_csrf():
    """Valida que peticiones críticas de control provengan del mismo host (Anti-CSRF)."""
    sec_site = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
    if sec_site == 'cross-site':
        notificar_alerta_seguridad("Violación Anti-CSRF", f"Sec-Fetch-Site cross-site en ruta {request.path}", _ip_cliente())
        return False

    def _norm(h):
        return str(h or '').split('://')[-1].split('/')[0].split(':')[0].lower().replace('www.', '')

    host_norm = _norm(request.host)
    ref = request.headers.get('Referer', '')
    orig = request.headers.get('Origin', '')
    if orig:
        clean_orig = _norm(orig)
        if clean_orig and clean_orig != host_norm:
            notificar_alerta_seguridad("Violación Anti-CSRF", f"Origin '{orig}' no coincide con host '{request.host}' en ruta {request.path}", _ip_cliente())
            return False
    elif ref:
        clean_ref = _norm(ref)
        if clean_ref and clean_ref != host_norm:
            notificar_alerta_seguridad("Violación Anti-CSRF", f"Referer '{ref}' no coincide con host '{request.host}' en ruta {request.path}", _ip_cliente())
            return False
    return True

def despachar_comando(cur, owner, ip, comando, fecha=None, agent_id=None):
    ahora = fecha or datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    ag_dest = str(agent_id or '').strip()
    if not ag_dest or ag_dest == 'default':
        try:
            cur.execute("SELECT agent_id FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip))
            row_ag = cur.fetchone()
            if row_ag:
                ag_val = row_ag['agent_id'] if isinstance(row_ag, dict) else row_ag[0]
                if ag_val:
                    ag_dest = str(ag_val).strip()
        except Exception:
            pass
    if not ag_dest:
        ag_dest = 'default'

    enviado = enviar_orden_tunel(owner, ip, comando, agent_id=ag_dest)
    estado_cmd = 'enviado' if enviado else 'pendiente'
    cur.execute(
        "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, %s, %s, %s)",
        (owner, ag_dest, ip, comando, estado_cmd, ahora)
    )

    cmd_lower = str(comando or '').strip().lower()
    tipo_ev = None
    msg_ev = None
    if 'sleep' in cmd_lower:
        tipo_ev = 'CMD_SLEEP'
        msg_ev = f"Modo Sleep activado en minero {ip}"
        try:
            cur.execute("UPDATE mineros_activos SET prot_sleep_desde=%s, prot_motivo='sleep', estado='sleep' WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (ahora, owner, ip))
        except Exception:
            pass
    elif 'restart' in cmd_lower or 'reboot' in cmd_lower:
        tipo_ev = 'CMD_RESTART'
        msg_ev = f"Reinicio ordenado al minero {ip}"
    elif 'reset' in cmd_lower:
        tipo_ev = 'CMD_RESET'
        msg_ev = f"Formateo de fábrica ordenado al minero {ip}"
    elif 'normal' in cmd_lower or 'wake' in cmd_lower:
        tipo_ev = 'CMD_NORMAL'
        msg_ev = f"Minero {ip} reactivado a modo Normal"
        try:
            cur.execute("UPDATE mineros_activos SET prot_sleep_desde='', prot_motivo='', estado='online' WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (owner, ip))
        except Exception:
            pass
    elif 'blink' in cmd_lower:
        tipo_ev = 'CMD_BLINK'
        msg_ev = f"LED Locator en minero {ip}"

    if tipo_ev:
        try:
            cur.execute(
                "INSERT INTO registro_alertas (owner, ip, tipo, mensaje, fecha) VALUES (%s, %s, %s, %s, %s)",
                (owner, ip, tipo_ev, msg_ev, ahora)
            )
        except Exception:
            pass

    return enviado

def _calcular_horas_rango(ini_str, fin_str):
    try:
        hi, mi = [int(x) for x in str(ini_str or '18:00').split(':')[:2]]
        hf, mf = [int(x) for x in str(fin_str or '22:00').split(':')[:2]]
        m1 = hi * 60 + mi
        m2 = hf * 60 + mf
        diff = (m2 - m1) if m2 > m1 else ((1440 - m1) + m2)
        return max(0.0, round(diff / 60.0, 2))
    except Exception:
        return 4.0

@panel_bp.route('/')
def landing_o_resumen():
    if 'usuario' in session:
        return redirect('/resumen')
    ua = request.headers.get('User-Agent') or ''
    if 'ElMineroGris-AndroidApp' in ua or 'MinerGris-GooglePlay' in ua:
        return redirect('/login')
    datos_red = obtener_datos_red()
    p = float(datos_red.get('precio') or 0.0)
    dif_t = float(datos_red.get('dificultad_t') or 134.8)
    rec = float(datos_red.get('recompensa') or 3.125)
    btc_por_th = (86400.0 * rec) / (dif_t * (2**32)) if dif_t > 0 else 0.000000466
    usd_por_th = btc_por_th * p
    red_info = {
        'precio_btc': p,
        'dificultad_t': dif_t,
        'recompensa': rec,
        'red_ehs': float(datos_red.get('red_ehs') or 1050.0),
        'btc_por_th_dia': btc_por_th,
        'usd_por_th_dia': round(usd_por_th, 6)
    }
    return render_seguro('landing.html', red_info=red_info)

@panel_bp.route('/api/public/metricas_red')
def api_public_metricas_red():
    datos_red = obtener_datos_red()
    p = float(datos_red.get('precio') or 0.0)
    dif_t = float(datos_red.get('dificultad_t') or 134.8)
    rec = float(datos_red.get('recompensa') or 3.125)
    btc_por_th = (86400.0 * rec) / (dif_t * (2**32)) if dif_t > 0 else 0.000000466
    usd_por_th = btc_por_th * p
    return jsonify({
        "status": "ok",
        "precio_btc": round(p, 2),
        "dificultad_t": round(dif_t, 2),
        "recompensa": rec,
        "red_ehs": round(float(datos_red.get('red_ehs') or 1050.0), 2),
        "btc_por_th_dia": btc_por_th,
        "usd_por_th_dia": round(usd_por_th, 6),
        "ts": int(time.time())
    })

@panel_bp.route('/descargar_apk')
@panel_bp.route('/descargar-apk')
@panel_bp.route('/app/android')
def descargar_apk():
    return redirect("https://play.google.com/store/apps/details?id=com.grissystems.minergris")

@panel_bp.route('/descargar_apk_beta')
@panel_bp.route('/descargar-apk-beta')
@panel_bp.route('/descargar_beta')
def descargar_apk_beta():
    resp = redirect(f"https://github.com/elminerogris/el-minero-gris-android-beta/releases/download/latest/ElMineroGris-Beta.apk?t={int(time.time())}")
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate, max-age=0'
    resp.headers['Pragma'] = 'no-cache'
    resp.headers['Expires'] = '0'
    return resp

@panel_bp.route('/compatibilidad')
def pagina_compatibilidad():
    return render_seguro('compatibilidad.html')

@panel_bp.route('/guia')
def pagina_guia():
    return render_seguro('guia.html')

@panel_bp.route('/privacidad')
def pagina_privacidad():
    return render_seguro('privacidad.html')

@panel_bp.route('/terminos')
def pagina_terminos():
    return render_seguro('terminos.html')

@panel_bp.route('/robots.txt')
def robots_txt():
    contenido = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /api/\n"
        "Disallow: /proxy/\n"
        "Disallow: /cmd/\n"
        "Sitemap: https://elminerogris.com/sitemap.xml\n"
    )
    return Response(contenido, mimetype="text/plain")

@panel_bp.route('/sitemap.xml')
def sitemap_xml():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://elminerogris.com/</loc>
    <changefreq>weekly</changefreq>
    <priority>1.0</priority>
  </url>
  <url>
    <loc>https://elminerogris.com/compatibilidad</loc>
    <changefreq>monthly</changefreq>
    <priority>0.9</priority>
  </url>
  <url>
    <loc>https://elminerogris.com/guia</loc>
    <changefreq>monthly</changefreq>
    <priority>0.9</priority>
  </url>
  <url>
    <loc>https://elminerogris.com/register</loc>
    <changefreq>monthly</changefreq>
    <priority>0.8</priority>
  </url>
  <url>
    <loc>https://elminerogris.com/login</loc>
    <changefreq>monthly</changefreq>
    <priority>0.6</priority>
  </url>
  <url>
    <loc>https://elminerogris.com/privacidad</loc>
    <changefreq>yearly</changefreq>
    <priority>0.4</priority>
  </url>
  <url>
    <loc>https://elminerogris.com/terminos</loc>
    <changefreq>yearly</changefreq>
    <priority>0.4</priority>
  </url>
</urlset>"""
    return Response(xml, mimetype="application/xml")

@panel_bp.route('/api/ajustes/exportar_backup')
@login_required
def api_exportar_backup():
    usr_actual = session.get('usuario', 'Admin')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur.execute("""
        SELECT subnet, tarifa_kwh, comision_pool, umbral_temp, umbral_hr, alertas_activas,
               wd_activo, wd_alcance, wd_granjas, wd_mineros, wd_zero_hr, wd_cold_on,
               wd_cold_temp, wd_amb_cold_on, wd_amb_cold_temp, wd_dead_board,
               wd_gracia_min, wd_cooldown_min, wd_cuarentena_on, wd_max_reinicios,
               prot_activo, prot_temp_on, prot_temp_val, prot_temp_accion,
               prot_clima_on, prot_clima_val, prot_clima_accion,
               prot_net_on, prot_net_rej_pct, prot_net_accion,
               prot_fan_on, prot_fan_accion, prot_wakeup_on, prot_wakeup_min,
               curt_activo, curt_inicio, curt_fin, curt_accion
        FROM usuarios WHERE username=%s
    """, (usr_actual,))
    prefs = dict(cur.fetchone() or {})

    cur.execute("""
        SELECT farm_id, nombre, ciudad, gateway, cap_kw, tarifa_kwh, notas
        FROM granjas_sedes WHERE owner=%s ORDER BY id ASC
    """, (usr_actual,))
    granjas = [dict(r) for r in cur.fetchall()]

    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE owner=%s ORDER BY ip ASC", (usr_actual,))
    nombres = [dict(r) for r in cur.fetchall()]

    backup = {
        "app": "El Minero Gris",
        "version": 1,
        "fecha_utc": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "owner": usr_actual,
        "preferencias": prefs,
        "granjas": granjas,
        "nombres_mineros": nombres
    }
    fecha_archivo = datetime.utcnow().strftime("%Y%m%d")
    contenido = json.dumps(backup, indent=2, ensure_ascii=False)
    return Response(
        contenido,
        mimetype="application/json",
        headers={"Content-Disposition": f"attachment;filename=Backup_ElMineroGris_{usr_actual}_{fecha_archivo}.json"}
    )

@panel_bp.route('/api/ajustes/importar_backup', methods=['POST'])
@login_required
def api_importar_backup():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get("app") != "El Minero Gris":
        return jsonify({"status": "error", "msg": "El archivo no es un respaldo válido de El Minero Gris."}), 400

    con = get_db(); con.autocommit = True; cur = con.cursor()
    restaurados_nombres = 0
    restauradas_granjas = 0
    restauradas_prefs = False

    nombres = data.get("nombres_mineros")
    if isinstance(nombres, list):
        for item in nombres:
            if not isinstance(item, dict):
                continue
            ip = str(item.get("ip") or "").strip()
            nom = sanitizar_nombre_minero(item.get("nombre"), ip_defecto=ip)
            if ip and nom:
                cur.execute(
                    "INSERT INTO nombres_mineros (owner, ip, nombre) VALUES (%s, %s, %s) ON CONFLICT (owner, ip) DO UPDATE SET nombre=EXCLUDED.nombre",
                    (usr_actual, ip, nom)
                )
                restaurados_nombres += 1

    granjas = data.get("granjas")
    if isinstance(granjas, list):
        for g in granjas:
            if not isinstance(g, dict):
                continue
            fid = str(g.get("farm_id") or "").strip()
            nom = sanitizar_nombre_granja(g.get("nombre"), defecto="Granja 001")
            if not fid or not nom:
                continue
            ciudad = sanitizar_texto_seguro(g.get("ciudad"), max_len=60, defecto="Santa Cruz de la Sierra")
            gw = str(g.get("gateway") or "").strip()
            cap_kw = max(1.0, a_float_seguro(g.get("cap_kw"), 50.0))
            tarifa_kwh = max(0.0, a_float_seguro(g.get("tarifa_kwh"), 0.06))
            notas = sanitizar_texto_seguro(g.get("notas"), max_len=200)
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
            """, (usr_actual, fid, nom, ciudad, gw, cap_kw, tarifa_kwh, notas))
            restauradas_granjas += 1

    prefs = data.get("preferencias")
    if isinstance(prefs, dict) and prefs:
        cur.execute("""
            UPDATE usuarios SET
                subnet=%s, tarifa_kwh=%s, comision_pool=%s, umbral_temp=%s, umbral_hr=%s, alertas_activas=%s,
                wd_activo=%s, wd_alcance=%s, wd_granjas=%s, wd_mineros=%s,
                wd_zero_hr=%s, wd_cold_on=%s, wd_cold_temp=%s,
                wd_amb_cold_on=%s, wd_amb_cold_temp=%s, wd_dead_board=%s,
                wd_gracia_min=%s, wd_cooldown_min=%s, wd_cuarentena_on=%s, wd_max_reinicios=%s,
                prot_activo=%s, prot_temp_on=%s, prot_temp_val=%s, prot_temp_accion=%s,
                prot_clima_on=%s, prot_clima_val=%s, prot_clima_accion=%s,
                prot_net_on=%s, prot_net_rej_pct=%s, prot_net_accion=%s,
                prot_fan_on=%s, prot_fan_accion=%s, prot_wakeup_on=%s, prot_wakeup_min=%s,
                curt_activo=%s, curt_inicio=%s, curt_fin=%s, curt_accion=%s
            WHERE username=%s
        """, (
            str(prefs.get('subnet') or '192.168.0').strip(),
            max(0.0, a_float_seguro(prefs.get('tarifa_kwh'), 0.0)),
            min(100.0, max(0.0, a_float_seguro(prefs.get('comision_pool'), 0.0))),
            a_int_seguro(prefs.get('umbral_temp'), 80),
            a_float_seguro(prefs.get('umbral_hr'), 50.0),
            1 if a_int_seguro(prefs.get('alertas_activas'), 0) == 1 else 0,
            1 if a_int_seguro(prefs.get('wd_activo'), 0) == 1 else 0,
            str(prefs.get('wd_alcance') or 'all'),
            str(prefs.get('wd_granjas') or '[]'),
            str(prefs.get('wd_mineros') or '[]'),
            1 if a_int_seguro(prefs.get('wd_zero_hr'), 0) == 1 else 0,
            1 if a_int_seguro(prefs.get('wd_cold_on'), 0) == 1 else 0,
            a_int_seguro(prefs.get('wd_cold_temp'), 31),
            1 if a_int_seguro(prefs.get('wd_amb_cold_on'), 0) == 1 else 0,
            a_int_seguro(prefs.get('wd_amb_cold_temp'), 18),
            1 if a_int_seguro(prefs.get('wd_dead_board'), 0) == 1 else 0,
            a_int_seguro(prefs.get('wd_gracia_min'), 5),
            a_int_seguro(prefs.get('wd_cooldown_min'), 30),
            1 if a_int_seguro(prefs.get('wd_cuarentena_on'), 0) == 1 else 0,
            a_int_seguro(prefs.get('wd_max_reinicios'), 3),
            1 if a_int_seguro(prefs.get('prot_activo'), 0) == 1 else 0,
            1 if a_int_seguro(prefs.get('prot_temp_on'), 0) == 1 else 0,
            a_int_seguro(prefs.get('prot_temp_val'), 85),
            str(prefs.get('prot_temp_accion') or 'sleep'),
            1 if a_int_seguro(prefs.get('prot_clima_on'), 0) == 1 else 0,
            a_int_seguro(prefs.get('prot_clima_val'), 38),
            str(prefs.get('prot_clima_accion') or 'sleep'),
            1 if a_int_seguro(prefs.get('prot_net_on'), 0) == 1 else 0,
            a_float_seguro(prefs.get('prot_net_rej_pct'), 5.0),
            str(prefs.get('prot_net_accion') or 'sleep'),
            1 if a_int_seguro(prefs.get('prot_fan_on'), 0) == 1 else 0,
            str(prefs.get('prot_fan_accion') or 'sleep'),
            1 if a_int_seguro(prefs.get('prot_wakeup_on'), 0) == 1 else 0,
            a_int_seguro(prefs.get('prot_wakeup_min'), 30),
            1 if a_int_seguro(prefs.get('curt_activo'), 0) == 1 else 0,
            str(prefs.get('curt_inicio') or '18:00')[:5],
            str(prefs.get('curt_fin') or '22:00')[:5],
            str(prefs.get('curt_accion') or 'profile|low'),
            usr_actual
        ))
        restauradas_prefs = True

    return jsonify({
        "status": "ok",
        "nombres": restaurados_nombres,
        "granjas": restauradas_granjas,
        "prefs": restauradas_prefs
    })

@panel_bp.route('/api/granjas/actualizar_agente_remoto', methods=['POST'])
@login_required
def api_actualizar_agente_remoto():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    agent_id = str(data.get('agent_id') or '').strip()
    if not agent_id:
        return jsonify({"status": "error", "msg": "agent_id requerido"}), 400

    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    con = get_db(); con.autocommit = True; cur = con.cursor()
    enviado = enviar_orden_tunel(usr_actual, "AGENTE-HOST", "update_apk", agent_id=agent_id)
    estado = 'enviado' if enviado else 'pendiente'
    cur.execute(
        "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, %s, %s, %s, %s)",
        (usr_actual, agent_id, "AGENTE-HOST", "update_apk", estado, ahora)
    )
    return jsonify({"status": "ok", "enviado_tunel": enviado, "agent_id": agent_id})

@panel_bp.route('/api/granjas/eliminar_agente', methods=['POST'])
@login_required
def api_eliminar_agente():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    agent_id = str(data.get('agent_id') or '').strip()
    farm_id = str(data.get('farm_id') or '').strip()
    if not agent_id:
        return jsonify({"status": "error", "msg": "agent_id requerido"}), 400

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    if farm_id:
        cur.execute(
            "DELETE FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND (farm_id=%s OR farm_id='')",
            (usr_actual, agent_id, farm_id)
        )
    else:
        cur.execute(
            "DELETE FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s",
            (usr_actual, agent_id)
        )
    cur.execute(
        "DELETE FROM cola_comandos WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND estado='pendiente'",
        (usr_actual, agent_id)
    )

    reemplazo_id = ""
    if farm_id:
        cur.execute("""
            SELECT agent_id, device_type, run_mode, brand, model, local_ip, app_version, ultima_act
            FROM agentes_conectados
            WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s
            ORDER BY ultima_act DESC
            LIMIT 1
        """, (usr_actual, farm_id))
        reemplazo = cur.fetchone()
        if reemplazo and reemplazo.get('agent_id'):
            reemplazo_id = str(reemplazo['agent_id']).strip()
            cur.execute("""
                UPDATE granjas_sedes
                SET agent_id=%s, device_type=%s, run_mode=%s, brand=%s, model=%s,
                    local_ip=%s, app_version=%s, ultima_act=%s
                WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND agent_id=%s
            """, (
                reemplazo_id,
                reemplazo.get('device_type') or 'Desconocido',
                reemplazo.get('run_mode') or 'Agente',
                reemplazo.get('brand') or '',
                reemplazo.get('model') or '',
                reemplazo.get('local_ip') or '',
                reemplazo.get('app_version') or '',
                reemplazo.get('ultima_act') or '',
                usr_actual, farm_id, agent_id
            ))
            cur.execute("""
                UPDATE mineros_activos
                SET agent_id=%s
                WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND agent_id=%s
            """, (reemplazo_id, usr_actual, farm_id, agent_id))
        else:
            cur.execute("""
                UPDATE granjas_sedes
                SET agent_id='', device_type='Desconocido', run_mode='Agente', brand='', model='',
                    local_ip='', has_battery=0, battery_pct=-1, charging=0, battery_temp_c=0.0,
                    os_info='', app_version='', ultima_act=''
                WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND agent_id=%s
            """, (usr_actual, farm_id, agent_id))
    else:
        cur.execute("""
            UPDATE granjas_sedes
            SET agent_id='', device_type='Desconocido', run_mode='Agente', brand='', model='',
                local_ip='', has_battery=0, battery_pct=-1, charging=0, battery_temp_c=0.0,
                os_info='', app_version='', ultima_act=''
            WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s
        """, (usr_actual, agent_id))

    return jsonify({"status": "ok", "agent_id": agent_id, "reemplazo_agent_id": reemplazo_id})

def _siguiente_nombre_granja_panel(cur, owner, prefijo="Granja"):
    pref = sanitizar_texto_seguro(prefijo, max_len=24, defecto="Granja") or "Granja"
    cur.execute("SELECT nombre FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s)", (owner,))
    usados = set()
    for r in (cur.fetchall() or []):
        nom = str((r.get('nombre') if isinstance(r, dict) else r[0]) or '').strip()
        m = re.match(r'^[^\d]+?0*(\d+)$', nom)
        if m and int(m.group(1)) >= 1:
            usados.add(int(m.group(1)))
    n = 1
    while n in usados:
        n += 1
    return f"{pref} {n:03d}"

@panel_bp.route('/api/granjas/siguiente_nombre', methods=['GET'])
@login_required
def api_granjas_siguiente_nombre():
    usr_actual = session.get('usuario', 'Admin')
    pref = (request.args.get('prefijo') or 'Granja').strip()
    con = get_db()
    cur = con.cursor()
    return jsonify({"status": "ok", "nombre": _siguiente_nombre_granja_panel(cur, usr_actual, prefijo=pref)})

@panel_bp.route('/api/granjas/guardar', methods=['POST'])
@login_required
def api_granjas_guardar():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    farm_id = str(data.get('farm_id') or '').strip()
    nombre = sanitizar_nombre_granja(data.get('nombre'), defecto="")
    prefijo = str(data.get('prefijo_granja') or 'Granja').strip()
    ciudad = sanitizar_texto_seguro(data.get('ciudad'), max_len=60, defecto='Santa Cruz de la Sierra')
    cap_kw = max(1.0, a_float_seguro(data.get('cap_kw'), 50.0))
    tarifa_kwh = max(0.0, a_float_seguro(data.get('tarifa_kwh'), 0.06))
    gateway = str(data.get('gateway') or '').strip()[:60]
    notas = sanitizar_texto_seguro(data.get('notas'), max_len=200)

    con = get_db(); con.autocommit = True; cur = con.cursor()
    if not farm_id:
        farm_id = "SEDE-" + uuid.uuid4().hex[:8].upper()
        if not nombre:
            nombre = _siguiente_nombre_granja_panel(cur, usr_actual, prefijo=prefijo)
    if not nombre:
        return jsonify({"status": "error", "msg": "El nombre de la granja es obligatorio"}), 400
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
    """, (usr_actual, farm_id, nombre, ciudad, gateway, cap_kw, tarifa_kwh, notas))
    return jsonify({"status": "ok", "farm_id": farm_id, "nombre": nombre})

def _borrar_granja_completa(cur, owner, farm_id, eliminar_mineros=True, mover_a_farm_id=""):
    cur.execute(
        "SELECT agent_id FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s LIMIT 1",
        (owner, farm_id)
    )
    row_sede = cur.fetchone()
    ag_ref = str((row_sede[0] if (row_sede and not isinstance(row_sede, dict)) else (row_sede or {}).get('agent_id')) or farm_id).strip() or farm_id

    cur.execute(
        "SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))",
        (owner, farm_id, ag_ref)
    )
    rows_ip = cur.fetchall() or []
    ips_afectadas = [str(r[0] if not isinstance(r, dict) else r['ip']).strip() for r in rows_ip]

    eliminados_m = 0
    movidos_m = 0
    if mover_a_farm_id and mover_a_farm_id != farm_id:
        cur.execute(
            "UPDATE mineros_activos SET farm_id=%s WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))",
            (mover_a_farm_id, owner, farm_id, ag_ref)
        )
        movidos_m = cur.rowcount
        cur.execute("UPDATE racks_sedes SET farm_id=%s WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (mover_a_farm_id, owner, farm_id))
        cur.execute("UPDATE agentes_conectados SET farm_id=%s WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (mover_a_farm_id, owner, farm_id))
        cur.execute("UPDATE mineros_descubiertos SET farm_id=%s WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (mover_a_farm_id, owner, farm_id))
    elif eliminar_mineros:
        cur.execute(
            "DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))",
            (owner, farm_id, ag_ref)
        )
        eliminados_m = cur.rowcount
        if ips_afectadas:
            cur.execute("SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (owner,))
            ips_restantes = {str(r[0] if not isinstance(r, dict) else r['ip']).strip() for r in (cur.fetchall() or [])}
            for ip_x in ips_afectadas:
                if ip_x and ip_x not in ips_restantes:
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
        cur.execute(
            "UPDATE mineros_activos SET farm_id=agent_id WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s",
            (owner, farm_id)
        )

    cur.execute("DELETE FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s", (owner, farm_id))
    return eliminados_m, movidos_m

@panel_bp.route('/api/granjas/eliminar', methods=['POST'])
@login_required
def api_granjas_eliminar():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    farm_id = str(data.get('farm_id') or '').strip()
    if not farm_id:
        return jsonify({"status": "error", "msg": "farm_id requerido"}), 400

    mover_a = str(data.get('mover_a_farm_id') or '').strip()
    eliminar_mineros = bool(data.get('eliminar_mineros', True))

    con = get_db(); con.autocommit = True; cur = con.cursor()
    eliminados_m, movidos_m = _borrar_granja_completa(
        cur, usr_actual, farm_id, eliminar_mineros=eliminar_mineros, mover_a_farm_id=mover_a
    )
    return jsonify({"status": "ok", "eliminados_mineros": eliminados_m, "movidos_mineros": movidos_m})

@panel_bp.route('/api/granjas/editar_minero', methods=['POST'])
@login_required
def api_granjas_editar_minero():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    ip = str(data.get('ip') or '').strip()
    raw_nombre = data.get('nombre')
    nuevo_nombre = sanitizar_nombre_minero(raw_nombre, ip_defecto=ip) if raw_nombre is not None else ''
    nuevo_farm_id = str(data.get('farm_id') or '').strip()
    farm_id_origen = str(data.get('farm_id_origen') or data.get('origen_farm_id') or '').strip()

    if not ip:
        return jsonify({"status": "error", "msg": "IP requerida"}), 400

    con = get_db(); con.autocommit = True; cur = con.cursor()
    if nuevo_nombre:
        cur.execute("""
            INSERT INTO nombres_mineros (owner, farm_id, ip, nombre)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (owner, ip) DO UPDATE SET nombre=EXCLUDED.nombre, farm_id=EXCLUDED.farm_id
        """, (usr_actual, nuevo_farm_id or farm_id_origen, ip, nuevo_nombre))
    if nuevo_farm_id:
        if farm_id_origen:
            cur.execute(
                "UPDATE mineros_activos SET farm_id=%s WHERE owner=%s AND ip=%s AND farm_id=%s",
                (nuevo_farm_id, usr_actual, ip, farm_id_origen)
            )
        else:
            cur.execute(
                "UPDATE mineros_activos SET farm_id=%s WHERE owner=%s AND ip=%s",
                (nuevo_farm_id, usr_actual, ip)
            )
    return jsonify({"status": "ok", "ip": ip, "nombre": nuevo_nombre, "farm_id": nuevo_farm_id})

@panel_bp.route('/api/red/verificar_ip_ocupada', methods=['POST'])
@login_required
def api_red_verificar_ip_ocupada():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    ip_probar = str(data.get('ip') or '').strip()
    agent_id = str(data.get('agent_id') or 'default').strip()[:40] or 'default'
    farm_id = str(data.get('farm_id') or '').strip()[:40]
    ip_actual_minero = str(data.get('ip_actual') or '').strip()

    if not ip_probar or ip_probar == ip_actual_minero:
        return jsonify({"ok": True, "ocupada": False, "msg": "Misma IP actual"}), 200
    from tunel import _es_ip_local_privada
    if not _es_ip_local_privada(ip_probar):
        return jsonify({"ok": False, "ocupada": False, "msg": "Solo se permiten IPs privadas LAN válidas"}), 400

    gw_req = str(data.get('gateway') or '').strip()
    gw_db = ''
    if ip_actual_minero:
        con_gw = get_db(); cur_gw = con_gw.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur_gw.execute("SELECT gateway FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s LIMIT 1", (usr_actual, ip_actual_minero))
        row_gw = cur_gw.fetchone()
        if row_gw and row_gw.get('gateway'):
            gw_db = str(row_gw['gateway']).strip()

    if (gw_req and ip_probar == gw_req) or (gw_db and ip_probar == gw_db) or ip_probar.endswith('.1') or ip_probar.endswith('.254'):
        return jsonify({
            "ok": True,
            "ocupada": True,
            "tipo": "router",
            "nombre": "Router Gateway",
            "msg": f"La IP {ip_probar} pertenece a la puerta de enlace (router) de la red local."
        }), 200

    con = get_db(); con.autocommit = True; cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur_m_mac = None
    cur_m_sn = None
    if ip_actual_minero:
        cur.execute("SELECT mac, serial FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s LIMIT 1", (usr_actual, ip_actual_minero))
        r_act = cur.fetchone()
        if not r_act:
            cur.execute("SELECT mac, serial FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s LIMIT 1", (usr_actual, ip_actual_minero))
            r_act = cur.fetchone()
        if r_act:
            cur_m_mac = normalizar_mac(r_act.get('mac'))
            cur_m_sn = normalizar_sn(r_act.get('serial'))

    def _ip_responde_en_lan_en_vivo():
        if tunel_esta_activo(usr_actual, agent_id=agent_id):
            from tunel import verificar_ip_en_lan, enviar_peticion_proxy
            try:
                res_lan = verificar_ip_en_lan(usr_actual, ip_probar, agent_id=agent_id, timeout=2.5)
                if res_lan and isinstance(res_lan, dict) and res_lan.get("ocupada"):
                    t_disp = res_lan.get("tipo_disp") or "lan_device"
                    n_disp = res_lan.get("nom_disp") or ("Minero ASIC" if t_disp == "minero" else "Dispositivo en Red Local")
                    return True, {
                        "ok": True,
                        "ocupada": True,
                        "tipo": t_disp,
                        "nombre": n_disp,
                        "msg": f"El agente local en tu router detectó que la IP {ip_probar} está ocupada por un dispositivo en tu red."
                    }

                resp_tunel = enviar_peticion_proxy(usr_actual, ip_probar, "GET", "/", timeout=1.2, agent_id=agent_id)
                if resp_tunel and isinstance(resp_tunel, dict):
                    if not resp_tunel.get("error") or int(resp_tunel.get("status") or 0) > 0:
                        return True, {
                            "ok": True,
                            "ocupada": True,
                            "tipo": "lan_device",
                            "nombre": "Dispositivo en Red Local",
                            "msg": f"El agente local en tu router detectó respuesta activa en la IP {ip_probar}."
                        }

                    err_str = str(resp_tunel.get("error") or "").lower()
                    if any(w in err_str for w in ("connection refused", "rechazada", "connectexception", "rst", "reset by peer")):
                        return True, {
                            "ok": True,
                            "ocupada": True,
                            "tipo": "lan_device",
                            "nombre": "Dispositivo en Red Local",
                            "msg": f"El agente local en tu router detectó que la IP {ip_probar} está ocupada por un dispositivo en tu red."
                        }
                return False, None
            except Exception:
                pass
        return None, None

    cur.execute("""
        SELECT ip, modelo, mac, serial, ultima_act, estado, farm_id, agent_id 
        FROM mineros_activos 
        WHERE LOWER(owner)=LOWER(%s) AND ip=%s 
        ORDER BY (CASE WHEN farm_id=%s THEN 2 WHEN agent_id=%s THEN 1 ELSE 0 END) DESC, ultima_act DESC
        LIMIT 1
    """, (usr_actual, ip_probar, farm_id, agent_id))
    m_ocup = cur.fetchone()
    if m_ocup:
        ocup_mac = normalizar_mac(m_ocup.get('mac'))
        ocup_sn = normalizar_sn(m_ocup.get('serial'))
        if (cur_m_mac and ocup_mac and cur_m_mac == ocup_mac) or (cur_m_sn and ocup_sn and cur_m_sn == ocup_sn):
            m_ocup = None
        else:
            r_migrado = None
            if ocup_mac:
                cur.execute(
                    "SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(REPLACE(mac, ':', ''))=%s AND ip != %s LIMIT 1",
                    (usr_actual, ocup_mac, ip_probar)
                )
                r_migrado = cur.fetchone()
            if not r_migrado and ocup_sn:
                cur.execute(
                    "SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(serial)=%s AND ip != %s LIMIT 1",
                    (usr_actual, ocup_sn, ip_probar)
                )
                r_migrado = cur.fetchone()
            if r_migrado:
                try:
                    cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_probar))
                    cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_probar))
                except Exception:
                    pass
                m_ocup = None

        if m_ocup:
            cur.execute("SELECT nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s) AND ip=%s LIMIT 1", (usr_actual, ip_probar))
            n_row = cur.fetchone()
            nom_txt = n_row['nombre'] if (n_row and n_row.get('nombre')) else m_ocup.get('modelo', 'Minero ASIC')

            segs_desc = calcular_segundos_desconectado(m_ocup.get('ultima_act'))
            lan_viva, lan_payload = _ip_responde_en_lan_en_vivo()
            if lan_viva is True and lan_payload:
                return jsonify(lan_payload), 200
            if lan_viva is False or str(m_ocup.get('estado') or '').lower() == 'offline' or (segs_desc is not None and segs_desc > 900):
                try:
                    cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_probar))
                except Exception:
                    pass
                return jsonify({
                    "ok": True,
                    "ocupada": False,
                    "minero_offline": True,
                    "nombre": nom_txt,
                    "msg": f"La IP {ip_probar} pertenecía a '{nom_txt}', pero no responde en la red. ¡IP libre para asignar!"
                }), 200
            return jsonify({
                "ok": True,
                "ocupada": True,
                "tipo": "minero",
                "nombre": nom_txt,
                "msg": f"La IP {ip_probar} está asignada a '{nom_txt}' (sin confirmación en vivo aún)."
            }), 200

    cur.execute("""
        SELECT ip, modelo, marca, es_asic, mac, serial, farm_id, agent_id, ultima_act 
        FROM mineros_descubiertos
        WHERE LOWER(owner)=LOWER(%s) AND ip=%s
        ORDER BY (CASE WHEN farm_id=%s THEN 2 WHEN agent_id=%s THEN 1 ELSE 0 END) DESC,
                 es_asic DESC, ultima_act DESC LIMIT 1
    """, (usr_actual, ip_probar, farm_id, agent_id))
    d_ocup = cur.fetchone()
    if d_ocup:
        d_mac = normalizar_mac(d_ocup.get('mac'))
        d_sn = normalizar_sn(d_ocup.get('serial'))
        if (cur_m_mac and d_mac and cur_m_mac == d_mac) or (cur_m_sn and d_sn and cur_m_sn == d_sn):
            d_ocup = None
        else:
            r_migrado_d = None
            if d_mac:
                cur.execute(
                    "SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(REPLACE(mac, ':', ''))=%s AND ip != %s LIMIT 1",
                    (usr_actual, d_mac, ip_probar)
                )
                r_migrado_d = cur.fetchone()
                if not r_migrado_d:
                    cur.execute(
                        "SELECT ip FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND UPPER(REPLACE(mac, ':', ''))=%s AND ip != %s AND ultima_act > %s LIMIT 1",
                        (usr_actual, d_mac, ip_probar, str(d_ocup.get('ultima_act') or ''))
                    )
                    r_migrado_d = cur.fetchone()
            if not r_migrado_d and d_sn:
                cur.execute(
                    "SELECT ip FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(serial)=%s AND ip != %s LIMIT 1",
                    (usr_actual, d_sn, ip_probar)
                )
                r_migrado_d = cur.fetchone()
            if r_migrado_d:
                try:
                    cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_probar))
                except Exception:
                    pass
                d_ocup = None

        if d_ocup:
            es_asic_dev = (d_ocup.get('es_asic') == 1)
            segs_desc_d = calcular_segundos_desconectado(d_ocup.get('ultima_act'))

            lan_viva, lan_payload = _ip_responde_en_lan_en_vivo()
            if lan_viva is True and lan_payload:
                return jsonify(lan_payload), 200
            if lan_viva is False:
                try:
                    cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_probar))
                except Exception:
                    pass
                return jsonify({
                    "ok": True,
                    "ocupada": False,
                    "minero_offline": True,
                    "msg": f"Verificado en red local: la IP {ip_probar} está libre."
                }), 200
            if segs_desc_d is not None and segs_desc_d > (600 if es_asic_dev else 1800):
                try:
                    cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_probar))
                except Exception:
                    pass
                return jsonify({"ok": True, "ocupada": False}), 200

            mod_str = (d_ocup.get('modelo') or '').lower()
            if 'camara' in mod_str or 'cámara' in mod_str or 'rtsp' in mod_str or 'dahua' in mod_str or 'hikvision' in mod_str:
                tipo_dev = "camara"
                nom_txt = d_ocup.get('modelo') or "Cámara de Seguridad"
            elif 'tv' in mod_str or 'roku' in mod_str or 'cast' in mod_str:
                tipo_dev = "smart_tv"
                nom_txt = d_ocup.get('modelo') or "Smart TV"
            elif es_asic_dev:
                tipo_dev = "minero"
                nom_txt = d_ocup.get('modelo') or "Minero ASIC"
            else:
                tipo_dev = "celular_pc"
                nom_txt = d_ocup.get('modelo') or "Celular / PC / Dispositivo de Red"

            return jsonify({
                "ok": True,
                "ocupada": True,
                "tipo": tipo_dev,
                "nombre": nom_txt,
                "msg": f"La IP {ip_probar} ya está ocupada por '{nom_txt}' en este router."
            }), 200

    lan_viva, lan_payload = _ip_responde_en_lan_en_vivo()
    if lan_viva is True and lan_payload:
        return jsonify(lan_payload), 200

    responde_ping = False
    try:
        import sys, subprocess
        cmd_ping = ["ping", "-n", "1", "-w", "300", ip_probar] if sys.platform == "win32" else ["ping", "-c", "1", "-W", "1", ip_probar]
        r_ping = subprocess.run(cmd_ping, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1.0)
        if r_ping.returncode == 0:
            responde_ping = True
    except Exception:
        pass

    if responde_ping:
        return jsonify({
            "ok": True,
            "ocupada": True,
            "tipo": "lan_device",
            "nombre": "Dispositivo en Red Local",
            "msg": f"La IP {ip_probar} está ocupada por un dispositivo activo en tu red."
        }), 200

    es_ocupada_socket = False
    nom_socket = "Dispositivo de Red"
    tipo_socket = "lan_device"
    puertos_probar = [
        (4028, "Minero ASIC", "minero"),
        (554, "Cámara de Seguridad (RTSP)", "camara"),
        (8000, "Cámara IP / Hikvision", "camara"),
        (37777, "Cámara CCTV / Dahua", "camara"),
        (8008, "Smart TV / Google Cast", "smart_tv"),
        (8060, "Roku TV", "smart_tv"),
        (3000, "Smart TV LG", "smart_tv"),
        (7000, "Apple AirPlay", "smart_tv"),
        (9080, "Samsung Smart TV", "smart_tv"),
        (80, "Dispositivo Web / Cámara / Router", "lan_device"),
        (443, "Dispositivo Seguro HTTPS", "lan_device"),
        (8080, "Dispositivo de Red", "lan_device"),
        (22, "Equipo de Red (SSH)", "lan_device"),
        (53, "Puerta de Enlace / DNS", "router")
    ]
    for port, label, tipo in puertos_probar:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.3)
            res = s.connect_ex((ip_probar, port))
            s.close()
            if res == 0:
                es_ocupada_socket = True
                nom_socket = label
                tipo_socket = tipo
                break
        except Exception:
            pass

    if es_ocupada_socket:
        return jsonify({
            "ok": True,
            "ocupada": True,
            "tipo": tipo_socket,
            "nombre": nom_socket,
            "msg": f"La IP {ip_probar} respondió en la red local (ocupada por {nom_socket})."
        }), 200

    return jsonify({"ok": True, "ocupada": False}), 200

@panel_bp.route('/api/eliminar_mineros', methods=['POST'])
@login_required
def api_eliminar_mineros():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    ips = data.get('ips', [])
    if not ips or not isinstance(ips, list):
        return jsonify({"status": "error", "msg": "No se recibieron IPs"}), 400
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    eliminados = 0
    for ip in ips:
        ip_clean = str(ip or '').strip()
        if not ip_clean:
            continue

        cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_clean))
        filas_prev = cur.fetchall() or []
        macs_del = set()
        if filas_prev:
            for fp in filas_prev:
                _marcar_minero_excluido_panel(cur, usr_actual, ip_clean, fp.get('farm_id') or '', fp.get('mac') or '')
                if normalizar_mac(fp.get('mac')):
                    macs_del.add(normalizar_mac(fp.get('mac')))
        else:
            cur.execute("SELECT farm_id, mac FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip_clean))
            r_desc = cur.fetchone()
            mac_desc = (r_desc.get('mac') if r_desc else '') or ''
            _marcar_minero_excluido_panel(
                cur, usr_actual, ip_clean,
                (r_desc.get('farm_id') if r_desc else '') or '',
                mac_desc
            )
            if normalizar_mac(mac_desc):
                macs_del.add(normalizar_mac(mac_desc))

        cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_clean))
        el_cnt = cur.rowcount
        for mac_d in macs_del:
            cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND UPPER(REPLACE(mac, ':', ''))=%s", (usr_actual, mac_d))
            el_cnt += cur.rowcount
        eliminados += el_cnt
        cur.execute("DELETE FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_clean))
        cur.execute("DELETE FROM logs_mineros WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_clean))
        cur.execute("DELETE FROM cola_comandos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_clean))
    if eliminados > 0:
        try:
            cur.execute("UPDATE usuarios SET mineros_omitidos=0 WHERE LOWER(username)=LOWER(%s) AND COALESCE(mineros_omitidos, 0) > 0", (usr_actual,))
        except Exception:
            pass
    return jsonify({"status": "ok", "eliminados": eliminados})

@panel_bp.route('/api/guardar_tarifa', methods=['POST'])
@login_required
def api_guardar_tarifa():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    con = get_db(); con.autocommit = True; cur = con.cursor()

    tiene_tarifa = 'tarifa_kwh' in data
    tiene_comision = 'comision_pool' in data
    tarifa = max(0.0, a_float_seguro(data.get('tarifa_kwh'), 0.0)) if tiene_tarifa else None
    comision = min(100.0, max(0.0, a_float_seguro(data.get('comision_pool'), 0.0))) if tiene_comision else None

    if tiene_tarifa and tiene_comision:
        cur.execute(
            "UPDATE usuarios SET tarifa_kwh=%s, comision_pool=%s WHERE username=%s",
            (tarifa, comision, usr_actual)
        )
        return jsonify({"status": "ok", "tarifa_kwh": tarifa, "comision_pool": comision})
    elif tiene_comision:
        cur.execute("UPDATE usuarios SET comision_pool=%s WHERE username=%s", (comision, usr_actual))
        return jsonify({"status": "ok", "comision_pool": comision})
    else:
        tarifa = max(0.0, a_float_seguro(data.get('tarifa_kwh'), 0.0))
        cur.execute("UPDATE usuarios SET tarifa_kwh=%s WHERE username=%s", (tarifa, usr_actual))
        return jsonify({"status": "ok", "tarifa_kwh": tarifa})

@panel_bp.route('/api/guardar_corte_termico', methods=['POST'])
@login_required
def api_guardar_corte_termico():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    ip = str(data.get('ip') or '').strip()
    activo = 1 if a_int_seguro(data.get('activo'), 0) == 1 else 0
    temp = max(60, min(105, a_int_seguro(data.get('temp'), 85)))
    if not ip:
        return jsonify({"status": "error"}), 400
    con = get_db(); con.autocommit = True; cur = con.cursor()
    cur.execute("UPDATE mineros_activos SET corte_activo=%s, corte_temp=%s WHERE owner=%s AND ip=%s", (activo, temp, usr_actual, ip))
    return jsonify({"status": "ok", "activo": activo, "temp": temp})

@panel_bp.route('/api/guardar_watchdog_minero', methods=['POST'])
@login_required
def api_guardar_watchdog_minero():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    ip = str(data.get('ip') or '').strip()
    activo = 1 if a_int_seguro(data.get('activo'), 1) == 1 else 0
    if not ip:
        return jsonify({"status": "error"}), 400
    con = get_db(); con.autocommit = True; cur = con.cursor()
    cur.execute("UPDATE mineros_activos SET watchdog_activo=%s, wd_fallo_desde='' WHERE owner=%s AND ip=%s", (activo, usr_actual, ip))
    return jsonify({"status": "ok", "activo": activo})

@panel_bp.route('/api/guardar_gps', methods=['POST'])
@login_required
def api_guardar_gps():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    lat = a_float_seguro(data.get('lat'), None)
    lon = a_float_seguro(data.get('lon'), None)
    ciudad = str(data.get('ciudad') or '').strip() or 'Granja Local'
    pais = str(data.get('pais') or '').strip() or 'Bolivia'
    if lat is None or lon is None:
        return jsonify({"status": "error", "msg": "Coordenadas inválidas"}), 400

    owner_target = usr_actual
    if es_super_admin() and data.get('owner'):
        owner_target = str(data.get('owner')).strip()

    ip_ref = str(data.get('ip') or '').strip()
    farm_id = str(data.get('farm_id') or '').strip()
    agent_id = str(data.get('agent_id') or '').strip()
    subred = str(data.get('subred') or '').strip()
    con = get_db(); con.autocommit = True; cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_cols_gps_sedes(cur)

    if ip_ref and (not farm_id or not agent_id):
        try:
            cur.execute("SELECT farm_id, agent_id FROM mineros_activos WHERE owner=%s AND ip=%s LIMIT 1", (owner_target, ip_ref))
            r_ref = cur.fetchone()
            if r_ref:
                if not farm_id and r_ref.get('farm_id'):
                    farm_id = str(r_ref['farm_id']).strip()
                if not agent_id and r_ref.get('agent_id'):
                    agent_id = str(r_ref['agent_id']).strip()
        except Exception:
            pass

    nombre_sede = "Granja Principal"
    try:
        cur.execute(
            "SELECT nombre FROM granjas_sedes WHERE owner=%s AND (farm_id=%s OR agent_id=%s) LIMIT 1",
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
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE owner=%s AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))",
            (lat, lon, ciudad, pais, owner_target, farm_id, agent_id or farm_id)
        )
        mineros_actualizados = cur.rowcount
        cur.execute(
            "UPDATE granjas_sedes SET ciudad=%s, farm_lat=%s, farm_lon=%s, pais=%s WHERE owner=%s AND farm_id=%s",
            (ciudad, lat, lon, pais, owner_target, farm_id)
        )
    elif agent_id and subred and subred.endswith('.x'):
        cur.execute(
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE owner=%s AND agent_id=%s AND ip LIKE %s",
            (lat, lon, ciudad, pais, owner_target, agent_id, subred[:-1] + '%')
        )
        mineros_actualizados = cur.rowcount
    elif agent_id:
        cur.execute(
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE owner=%s AND agent_id=%s",
            (lat, lon, ciudad, pais, owner_target, agent_id)
        )
        mineros_actualizados = cur.rowcount
        cur.execute(
            "UPDATE granjas_sedes SET ciudad=%s, farm_lat=%s, farm_lon=%s, pais=%s WHERE owner=%s AND agent_id=%s",
            (ciudad, lat, lon, pais, owner_target, agent_id)
        )
    elif subred and subred.endswith('.x'):
        cur.execute(
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE owner=%s AND ip LIKE %s",
            (lat, lon, ciudad, pais, owner_target, subred[:-1] + '%')
        )
        mineros_actualizados = cur.rowcount
    else:
        cur.execute(
            "UPDATE mineros_activos SET farm_lat=%s, farm_lon=%s, farm_city=%s, farm_country=%s, gps_manual=1 WHERE owner=%s",
            (lat, lon, ciudad, pais, owner_target)
        )
        mineros_actualizados = cur.rowcount
        cur.execute(
            "UPDATE granjas_sedes SET ciudad=%s, farm_lat=%s, farm_lon=%s, pais=%s WHERE owner=%s",
            (ciudad, lat, lon, pais, owner_target)
        )
    return jsonify({
        "status": "ok",
        "lat": lat,
        "lon": lon,
        "ciudad": ciudad,
        "pais": pais,
        "owner": owner_target,
        "nombre_sede": nombre_sede,
        "farm_id": farm_id,
        "mineros_afectados": mineros_actualizados
    })

def _calcular_rentabilidad_btc_dia(hr_th, consumo_w, datos_red, tarifa_kwh, comision_pool=0.0):
    dif_t = a_float_seguro((datos_red or {}).get('dificultad_t'), 0.0)
    precio = a_float_seguro((datos_red or {}).get('precio'), 0.0)
    recompensa = a_float_seguro((datos_red or {}).get('recompensa'), 3.125)
    if hr_th <= 0 or dif_t <= 0:
        return 0.0, 0.0, 0.0, 0.0
    btc_dia = ((hr_th * recompensa * 86400.0) / (dif_t * 4294967296.0)) * (1.0 - comision_pool / 100.0)
    ingreso_usd = btc_dia * precio
    costo_elec_usd = (max(0.0, consumo_w) / 1000.0) * 24.0 * max(0.0, tarifa_kwh)
    return btc_dia, ingreso_usd, costo_elec_usd, (ingreso_usd - costo_elec_usd)

@panel_bp.route('/resumen')
@login_required
def index():
    usr_actual = session.get('usuario', 'Admin')
    es_live_sync = (request.headers.get('X-Requested-With', '') == 'EMG-Live-Sync')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    u_row = getattr(g, '_usr_ctx_row', None)
    if not u_row or 'tarifa_kwh' not in u_row:
        cur.execute("SELECT tarifa_kwh, comision_pool, plan, saldo, api_key FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
        u_row = cur.fetchone() or {}
    tarifa_kwh = a_float_seguro(u_row.get('tarifa_kwh'), 0.0)
    comision_pool = min(100.0, max(0.0, a_float_seguro(u_row.get('comision_pool'), 0.0)))
    api_key_usuario = u_row.get('api_key') or ''
    session['plan'] = u_row.get('plan', session.get('plan', 'Gratis'))
    session['saldo'] = u_row.get('saldo', session.get('saldo', 0.0))

    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (usr_actual,))
    mineros = deduplicar_mineros_activos(cur, usr_actual, cur.fetchall(), limpiar_db=(not es_live_sync))

    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
    nombres_dict = {row['ip']: row['nombre'] for row in cur.fetchall()}

    datos_red = obtener_datos_red()
    registros, en_linea, offline, alerta_count = [], 0, 0, 0
    ht, kt, gt, cw, cw_btc, tm, ig, gan_neta_total = 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0.0, 0.0
    efi_sum, efi_cnt = 0.0, 0

    for m in mineros:
        ip = m['ip']
        mod = m.get('modelo') or 'Antminer'
        algo = m.get('algoritmo') or ('Equihash' if 'z15' in str(mod).lower() else 'SHA-256')
        mon = m.get('moneda') or ('ZEC' if algo == 'Equihash' else 'BTC')
        unidad = m.get('unidad') or ('kSol/s' if 'z15' in str(mod).lower() else 'TH/s')
        unidad_efi = "J/kSol" if unidad == "kSol/s" else ("J/GH" if unidad == "GH/s" else "J/TH")
        nombre_custom = nombre_inteligente_minero(ip, nombres_dict, m.get('worker1'))

        segs_desconectado = calcular_segundos_desconectado(m.get('ultima_act'))
        es_online = (segs_desconectado < 300) and (not es_fila_fantasma_sin_telemetria(m))
        hr = a_float_seguro(m.get('hashrate'), 0.0) if es_online else 0.0
        t = a_int_seguro(m.get('temp_max'), 0) if es_online else 0
        esta_minando = es_online and hr > 0
        c = a_float_seguro(m.get('consumo_w'), 0.0) if esta_minando else 0.0
        eficiencia_val = round(c / hr, 2) if esta_minando else 0
        if eficiencia_val > 1000: eficiencia_val = round(eficiencia_val / 1000, 2)
        wd_c = bool(a_int_seguro(m.get('wd_cuarentena'), 0) == 1)
        es_sleep_r = bool(
            str(m.get('prot_sleep_desde') or '').strip()
            or 'sleep' in str(m.get('prot_motivo') or '').lower()
            or str(m.get('estado') or '').lower() == 'sleep'
        )
        cool_str_r = f"{mod} {m.get('fans') or ''}".lower()
        es_hyd_r = any(k in cool_str_r for k in ('hyd', 'water', 'inmers', 'immers', 'm33', 'm53', 'm63'))
        t_warn_r = 62 if es_hyd_r else 75
        es_alerta_row = es_online and ((t >= t_warn_r) or wd_c or (not es_sleep_r and hr <= 0))

        if es_online:
            en_linea += 1
            if es_alerta_row:
                alerta_count += 1
            es_btc = (unidad == 'TH/s' and algo == 'SHA-256')
            if esta_minando:
                if es_btc:
                    ht += hr
                    cw_btc += c
                elif unidad == 'kSol/s': kt += hr
                elif unidad == 'GH/s': gt += hr
                cw += c
                if eficiencia_val > 0 and unidad == 'TH/s':
                    efi_sum += eficiencia_val
                    efi_cnt += 1

            tm = max(tm, t)
            if not esta_minando:
                str_gan = "USD 0.00"
                str_ing = "USD 0.00"
                neto_num = 0.0
                ing_num = 0.0
            elif es_btc:
                if datos_red['dificultad_t'] > 0:
                    _, ib, _, neto = _calcular_rentabilidad_btc_dia(hr, c, datos_red, tarifa_kwh, comision_pool)
                    ig += ib
                    gan_neta_total += neto
                    str_gan = f"-USD {abs(neto):.2f}" if neto < 0 else f"USD {neto:.2f}"
                    str_ing = f"USD {ib:.2f}"
                    neto_num = round(neto, 4)
                    ing_num = round(ib, 4)
                else:
                    str_gan = "USD 0.00"
                    str_ing = "USD 0.00"
                    neto_num = 0.0
                    ing_num = 0.0
            else:
                str_gan = f"Pool {mon}"
                str_ing = f"Pool {mon}"
                neto_num = 0.0
                ing_num = 0.0

            registros.append({
                'ip': ip, 'nombre': nombre_custom, 'modelo': mod, 'algoritmo': algo, 'moneda': mon,
                'unidad': unidad, 'unidad_efi': unidad_efi,
                'estado': '<span style="color:var(--accent-green);">● En línea</span>',
                'tiempo_act': f'hace {int(segs_desconectado)}s', 'hashrate': hr,
                'hashrate_30m': a_float_seguro(m.get('hashrate_30m'), hr) if esta_minando else 0,
                'temp_num': t, 'consumo_kw': f"{c/1000:.2f} kW",
                'eficiencia': eficiencia_val,
                'ganancia_neta': str_gan, 'ganancia_neta_num': neto_num,
                'ingreso_dia': str_ing, 'ingreso_dia_num': ing_num,
                'alerta': es_alerta_row, 'es_sleep': es_sleep_r, 'wd_cuarentena': wd_c,
                'farm_id': str(m.get('farm_id') or '').strip()
            })
        else:
            offline += 1
            registros.append({
                'ip': ip, 'nombre': nombre_custom, 'modelo': mod, 'algoritmo': algo, 'moneda': mon,
                'unidad': unidad, 'unidad_efi': unidad_efi,
                'estado': '<span style="color:var(--accent-red);">● Sin conexión</span>',
                'tiempo_act': f'hace {int(segs_desconectado // 60)}m', 'hashrate': 0, 'hashrate_30m': 0, 'temp_num': 0,
                'consumo_kw': '0.00 kW', 'eficiencia': 0,
                'ganancia_neta': "USD 0.00", 'ganancia_neta_num': 0.0,
                'ingreso_dia': "USD 0.00", 'ingreso_dia_num': 0.0,
                'alerta': False, 'es_sleep': False, 'wd_cuarentena': wd_c,
                'farm_id': str(m.get('farm_id') or '').strip()
            })

    flota = {
        'hashrate_total': round(ht, 1),
        'ksol_total': round(kt, 1),
        'ghs_total': round(gt, 1),
        'consumo_w_total': round(cw, 0),
        'consumo_w_btc': round(cw_btc, 0),
        'consumo_kw': round(cw/1000, 1), 'temp_max': tm,
        'efi_media': round(efi_sum / efi_cnt, 1) if efi_cnt > 0 else 0.0,
        'salud_optimos': max(0, en_linea - alerta_count),
        'salud_alertas': alerta_count,
        'salud_offline': offline,
        'tarifa_kwh': tarifa_kwh,
        'comision_pool': comision_pool,
        'precio_btc_raw': datos_red['precio'],
        'precio_btc': f"{round(float(datos_red['precio'])):,}" if float(datos_red.get('precio') or 0) > 1000 else "--",
        'dificultad_t': round(datos_red['dificultad_t'], 2),
        'recompensa_bloque': datos_red['recompensa'],
        'red_ehs': datos_red['red_ehs'],
        'ingreso_dia': f"{ig:.2f}",
        'ingreso_dia_raw': round(ig, 2),
        'ingreso_mes_raw': round(ig * 30.0, 0),
        'ganancia_dia_raw': round(gan_neta_total, 2),
        'ganancia_mes_raw': round(gan_neta_total * 30.0, 0),
        'ganancia_dia': f"-USD {abs(gan_neta_total):.2f}" if gan_neta_total < 0 else f"USD {gan_neta_total:.2f}"
    }
    return render_seguro('resumen.html', active_page='resumen', registros=registros, totales=len(mineros), en_linea=en_linea, offline=offline, flota=flota, api_key=api_key_usuario)

@panel_bp.route('/minero/<ip>')
@login_required
def detalle_minero(ip):
    usr_actual = session.get('usuario', 'Admin')
    plan_actual = session.get('plan', 'Gratis')
    es_live_sync = (request.headers.get('X-Requested-With', '') == 'EMG-Live-Sync')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    farm_filtro = request.args.get('farm', '').strip()
    agent_filtro = request.args.get('agent', '').strip()
    if farm_filtro:
        cur.execute("SELECT * FROM mineros_activos WHERE owner=%s AND ip=%s AND farm_id=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip, farm_filtro))
    elif agent_filtro:
        cur.execute("SELECT * FROM mineros_activos WHERE owner=%s AND ip=%s AND agent_id=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip, agent_filtro))
    else:
        cur.execute("SELECT * FROM mineros_activos WHERE owner=%s AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip))
    m = cur.fetchone()
    if not m: return redirect('/')

    fid_actual = str(m.get('farm_id') or '').strip()
    ag_actual = str(m.get('agent_id') or 'default').strip()

    cur.execute("SELECT nombre FROM nombres_mineros WHERE owner=%s AND ip=%s AND farm_id=%s", (usr_actual, ip, fid_actual))
    n_row = cur.fetchone()
    if not n_row:
        cur.execute("SELECT nombre FROM nombres_mineros WHERE owner=%s AND ip=%s", (usr_actual, ip))
        n_row = cur.fetchone()
    nombres_dict = {ip: n_row['nombre']} if n_row and n_row.get('nombre') else {}

    gw_actual = str(m.get('gateway') or '').strip()
    ip_prefix = ".".join(ip.split(".")[:3]) + "." if ip.count(".") == 3 else ""

    cur_m_mac = normalizar_mac(m.get('mac'))
    cur_m_sn = normalizar_sn(m.get('serial'))
    if not cur_m_mac:
        cur.execute("SELECT mac, serial FROM mineros_descubiertos WHERE owner=%s AND ip=%s LIMIT 1", (usr_actual, ip))
        r_d_cur = cur.fetchone()
        if r_d_cur:
            cur_m_mac = normalizar_mac(r_d_cur.get('mac'))
            if not cur_m_sn:
                cur_m_sn = normalizar_sn(r_d_cur.get('serial'))

    conds_act = ["LOWER(owner) = LOWER(%s)", "ip != %s"]
    params_act = [usr_actual, ip]
    conds_desc = ["LOWER(owner) = LOWER(%s)", "ip != %s"]
    params_desc = [usr_actual, ip]

    subred_pfx = ip_prefix if ip_prefix else (".".join(ip.split(".")[:3]) + "." if ip.count(".") == 3 else "")
    if fid_actual and ag_actual and ag_actual != 'default':
        if subred_pfx:
            conds_act.append("(farm_id = %s OR agent_id = %s OR ip LIKE %s)")
            params_act.extend([fid_actual, ag_actual, subred_pfx + '%'])
            conds_desc.append("(farm_id = %s OR agent_id = %s OR ip LIKE %s)")
            params_desc.extend([fid_actual, ag_actual, subred_pfx + '%'])
        else:
            conds_act.append("(farm_id = %s OR agent_id = %s)")
            params_act.extend([fid_actual, ag_actual])
            conds_desc.append("(farm_id = %s OR agent_id = %s)")
            params_desc.extend([fid_actual, ag_actual])
    elif fid_actual:
        if subred_pfx:
            conds_act.append("(farm_id = %s OR ip LIKE %s)")
            params_act.extend([fid_actual, subred_pfx + '%'])
            conds_desc.append("(farm_id = %s OR ip LIKE %s)")
            params_desc.extend([fid_actual, subred_pfx + '%'])
        else:
            conds_act.append("farm_id = %s")
            params_act.append(fid_actual)
            conds_desc.append("farm_id = %s")
            params_desc.append(fid_actual)
    elif ag_actual and ag_actual != 'default':
        if subred_pfx:
            conds_act.append("(agent_id = %s OR ip LIKE %s)")
            params_act.extend([ag_actual, subred_pfx + '%'])
            conds_desc.append("(agent_id = %s OR ip LIKE %s)")
            params_desc.extend([ag_actual, subred_pfx + '%'])
        else:
            conds_act.append("agent_id = %s")
            params_act.append(ag_actual)
            conds_desc.append("agent_id = %s")
            params_desc.append(ag_actual)
    else:
        if subred_pfx:
            conds_act.append("ip LIKE %s")
            params_act.append(subred_pfx + '%')
            conds_desc.append("ip LIKE %s")
            params_desc.append(subred_pfx + '%')
        elif gw_actual and '.' in gw_actual:
            gw_pfx = ".".join(gw_actual.split(".")[:3]) + "."
            conds_act.append("(gateway = %s OR ip LIKE %s)")
            params_act.extend([gw_actual, gw_pfx + '%'])
            conds_desc.append("ip LIKE %s")
            params_desc.append(gw_pfx + '%')
        else:
            conds_act.append("1=1")
            conds_desc.append("1=1")

    cur.execute(f"SELECT ip, mac, serial, modelo, estado, ultima_act FROM mineros_activos WHERE {' AND '.join(conds_act)} ORDER BY ultima_act DESC", tuple(params_act))
    ips_ocupadas = []
    mapa_disp_red = {}
    macs_activas_ip = {}
    sns_activas_ip = {}
    filas_act_red = cur.fetchall() or []
    for r in filas_act_red:
        r_ip = r.get('ip')
        if not r_ip:
            continue
        r_mac = normalizar_mac(r.get('mac'))
        r_sn = normalizar_sn(r.get('serial'))
        segs_r = calcular_segundos_desconectado(r.get('ultima_act'))
        if r_mac and r_mac not in macs_activas_ip:
            macs_activas_ip[r_mac] = r_ip
        if r_sn and r_sn not in sns_activas_ip:
            sns_activas_ip[r_sn] = r_ip

        if r_ip == ip:
            continue
        if (cur_m_mac and r_mac and cur_m_mac == r_mac) or (cur_m_sn and r_sn and cur_m_sn == r_sn):
            continue
        # Si esta misma MAC o Serie ya está activa en otra IP más reciente, ignorar fila fantasma vieja
        if (r_mac and macs_activas_ip.get(r_mac) and macs_activas_ip[r_mac] != r_ip) or (r_sn and sns_activas_ip.get(r_sn) and sns_activas_ip[r_sn] != r_ip):
            continue
        # Solo pre-bloquear IPs de mineros realmente vistos recientemente (<15 min) y no en estado offline
        if (segs_r is not None and segs_r > 900) or str(r.get('estado') or '').lower() == 'offline':
            continue

        if r_ip not in ips_ocupadas:
            ips_ocupadas.append(r_ip)
        nom_m = nombres_dict.get(r_ip) or r.get('modelo') or 'Minero ASIC'
        mapa_disp_red[r_ip] = {'tipo': 'minero', 'nombre': nom_m}

    cur.execute(f"SELECT ip, mac, serial, modelo, marca, es_asic, ultima_act FROM mineros_descubiertos WHERE {' AND '.join(conds_desc)} ORDER BY ultima_act DESC", tuple(params_desc))
    for r in (cur.fetchall() or []):
        r_ip = r.get('ip')
        if not r_ip or r_ip == ip:
            continue
        r_mac = normalizar_mac(r.get('mac'))
        r_sn = normalizar_sn(r.get('serial'))
        if (cur_m_mac and r_mac and cur_m_mac == r_mac) or (cur_m_sn and r_sn and cur_m_sn == r_sn):
            continue
        if (r_mac and macs_activas_ip.get(r_mac) and macs_activas_ip[r_mac] != r_ip) or (r_sn and sns_activas_ip.get(r_sn) and sns_activas_ip[r_sn] != r_ip):
            continue
        es_as = (r.get('es_asic') == 1)
        segs_d = calcular_segundos_desconectado(r.get('ultima_act'))
        # Expirar registros descubiertos viejos (10 min para ASICs no activos, 30 min para otros dispositivos)
        if segs_d is not None and segs_d > (600 if es_as else 1800):
            continue
        if r_ip not in ips_ocupadas:
            ips_ocupadas.append(r_ip)
        if r_ip not in mapa_disp_red:
            nom_d = r.get('modelo') or ('Minero ASIC' if es_as else 'Celular / PC / Dispositivo LAN')
            mapa_disp_red[r_ip] = {'tipo': 'minero' if es_as else 'celular_pc', 'nombre': nom_d}

    ips_ocupadas = sorted(list(set(ips_ocupadas)))

    hist = []
    eventos_graf = []
    if not es_live_sync:
        limite_hist = 1600 if es_cuenta_pro(usr_actual, plan_actual) else 1440
        cur.execute("""
            SELECT fecha, hashrate, temp_max, temp_amb, errores, cadenas
            FROM (
                SELECT id, fecha, hashrate, temp_max, temp_amb, errores, cadenas
                FROM historial_nube
                WHERE owner=%s AND ip=%s AND (farm_id=%s OR agent_id=%s OR (farm_id='' AND agent_id='default'))
                ORDER BY id DESC
                LIMIT %s
            ) sub
            ORDER BY id ASC
        """, (usr_actual, ip, fid_actual, ag_actual, limite_hist))
        hist = cur.fetchall()

        cur.execute("""
            SELECT tipo, mensaje, fecha
            FROM registro_alertas
            WHERE owner=%s AND (ip=%s OR ip='TARIFA_PICO')
              AND tipo IN (
                'WATCHDOG_REBOOT', 'WATCHDOG_CUARENTENA', 'CORTE_TERMICO',
                'HORARIO_PICO', 'HORARIO_NORMAL', 'CMD_SLEEP', 'CMD_NORMAL',
                'CMD_RESTART', 'CMD_RESET', 'CMD_BLINK', 'APAGON_SEDE', 'GRANJA_CAIDA', 'GRANJA_ONLINE'
              )
            ORDER BY id DESC
            LIMIT 120
        """, (usr_actual, ip))
        for ev in cur.fetchall():
            try:
                ts_ev = calendar.timegm(datetime.strptime(ev['fecha'], "%Y-%m-%d %H:%M:%S").timetuple())
                eventos_graf.append({
                    "ts": ts_ev,
                    "tipo": str(ev.get('tipo') or ''),
                    "msg": str(ev.get('mensaje') or '')
                })
            except Exception:
                continue

    mod_str = str(m.get('modelo') or 'Antminer')
    algoritmo_val = str(m.get('algoritmo') or ('Equihash' if 'z15' in mod_str.lower() else 'SHA-256'))
    moneda_val = str(m.get('moneda') or ('ZEC' if algoritmo_val == 'Equihash' else 'BTC'))
    unidad_hr = str(m.get('unidad') or ('kSol/s' if 'z15' in mod_str.lower() else 'TH/s'))
    unidad_efi = "J/kSol" if unidad_hr == "kSol/s" else ("J/GH" if unidad_hr == "GH/s" else "J/TH")

    nombre_minero = nombre_inteligente_minero(ip, nombres_dict, m.get('worker1'))
    hr_val = a_float_seguro(m.get('hashrate'), 0.0)
    hr_30m_val = a_float_seguro(m.get('hashrate_30m'), hr_val)
    t_val = a_int_seguro(m.get('temp_max'), 0)
    if t_val >= 150 or t_val < 0: t_val = 0
    t_amb_val = a_int_seguro(m.get('temp_amb'), 0)
    if t_amb_val >= 120 or t_amb_val < -40: t_amb_val = 0
    c_val = a_float_seguro(m.get('consumo_w'), 0.0)
    offline = (calcular_segundos_desconectado(m.get('ultima_act')) > 300) or es_fila_fantasma_sin_telemetria(m)

    pool1 = str(m.get('pool1') or "").strip()
    worker1 = str(m.get('worker1') or "").strip()
    pass1 = str(m.get('pass1') or "123").strip()
    pool2 = str(m.get('pool2') or "").strip()
    worker2 = str(m.get('worker2') or "").strip()
    pass2 = str(m.get('pass2') or "123").strip()
    pool3 = str(m.get('pool3') or "").strip()
    worker3 = str(m.get('worker3') or "").strip()
    pass3 = str(m.get('pass3') or "123").strip()

    status1 = str(m.get('status1') or ("Alive" if pool1 else "Dead"))
    acc1 = a_int_seguro(m.get('acc1'), 0); rej1 = a_int_seguro(m.get('rej1'), 0)
    status2 = str(m.get('status2') or ("Alive" if pool2 else "Dead"))
    acc2 = a_int_seguro(m.get('acc2'), 0); rej2 = a_int_seguro(m.get('rej2'), 0)

    has_pool3 = bool(pool3 and pool3 != '-' and pool3.lower() != 'none')
    status3_raw = str(m.get('status3') or "").strip()
    if not has_pool3:
        status3 = "Vacío"
    elif status3_raw.lower() in ('alive', 'active', 'ok'):
        status3 = "Alive"
    elif status3_raw.lower() in ('dead', 'ded'):
        status3 = "Dead"
    else:
        status3 = status3_raw or "Alive"
    acc3 = a_int_seguro(m.get('acc3'), 0) if has_pool3 else 0
    rej3 = a_int_seguro(m.get('rej3'), 0) if has_pool3 else 0

    mac = str(m.get('mac') or "-"); serial = str(m.get('serial') or "-")
    fw = str(m.get('firmware') or "Desconocido"); fans = str(m.get('fans') or "0 / 0 RPM")

    default_gw = ".".join(ip.split('.')[:3]) + ".1" if '.' in ip else "192.168.0.1"
    hostname = str(m.get('hostname') or f"Antminer{ip.split('.')[-1]}")
    net_proto = str(m.get('net_proto') or "Static")
    netmask = str(m.get('netmask') or "255.255.255.0")
    gateway = str(m.get('gateway') or default_gw)
    dns = str(m.get('dns') or "8.8.8.8")

    farm_lat = a_float_seguro(m.get('farm_lat'), -17.7833)
    farm_lon = a_float_seguro(m.get('farm_lon'), -63.1821)
    farm_city = str(m.get('farm_city') or 'Santa Cruz de la Sierra')
    farm_country = str(m.get('farm_country') or 'Bolivia')

    corte_activo = bool(a_int_seguro(m.get('corte_activo'), 0) == 1)
    corte_temp = a_int_seguro(m.get('corte_temp'), 85)
    watchdog_activo = bool(a_int_seguro(m.get('watchdog_activo'), 1) == 1)
    wd_cuarentena = bool(a_int_seguro(m.get('wd_cuarentena'), 0) == 1)

    raw_uptime = str(m.get('uptime') or "")
    uptime_val = raw_uptime if (raw_uptime and raw_uptime != "0h 0m") else "En línea"
    if offline: uptime_val = "Desconectado"

    cadenas_str = m.get('cadenas') or "[]"
    try: cadenas = json.loads(cadenas_str)
    except: cadenas = []
    if not cadenas:
        cadenas = [
            {"id": 0, "temp_c": t_val, "temp_p": max(0, t_val-5), "chips": 114, "hw": 0, "freq": 0, "hr": round(hr_val/3, 2)},
            {"id": 1, "temp_c": max(0, t_val-1), "temp_p": max(0, t_val-6), "chips": 114, "hw": 0, "freq": 0, "hr": round(hr_val/3, 2)},
            {"id": 2, "temp_c": max(0, t_val-2), "temp_p": max(0, t_val-7), "chips": 114, "hw": 0, "freq": 0, "hr": round(hr_val/3, 2)}
        ]

    f_raw, hr_g, tp_g, tamb_g, err_g, cad_g = [], [], [], [], [], []
    prev_err = None
    if hist:
        for h in hist:
            try: dt_actual = datetime.strptime(h['fecha'], "%Y-%m-%d %H:%M:%S")
            except: continue
            ts = calendar.timegm(dt_actual.timetuple())
            f_raw.append(ts)
            val_h = a_float_seguro(h.get('hashrate'), 0.0)

            total_err_actual = a_int_seguro(h.get('errores'), 0)
            if prev_err is None:
                diff_err = 0
            else:
                diff_err = total_err_actual - prev_err
                if diff_err < 0: diff_err = total_err_actual
            err_g.append(max(0, diff_err))
            prev_err = total_err_actual

            hr_g.append(val_h)
            t_raw = a_int_seguro(h.get('temp_max'), 0)
            tp_g.append(t_raw if 0 < t_raw < 150 else 0)

            val_amb = a_int_seguro(h.get('temp_amb'), 0)
            tamb_g.append(val_amb if 0 < val_amb < 120 else None)

            c_hist_item = []
            if h.get('cadenas'):
                try: c_hist_item = json.loads(h['cadenas'])
                except: pass
            cad_g.append(c_hist_item if c_hist_item else None)
    elif not es_live_sync:
        f_raw = [calendar.timegm(datetime.utcnow().timetuple())]
        hr_g = [hr_val]; tp_g = [t_val]
        tamb_g = [t_amb_val if t_amb_val > 0 else None]
        err_g = [0]; cad_g = [cadenas]

    es_sleep = bool(
        str(m.get('prot_sleep_desde') or '').strip()
        or 'sleep' in str(m.get('prot_motivo') or '').lower()
        or str(m.get('estado') or '').lower() == 'sleep'
    )

    dt = {
        'hashrate': hr_val, 'hashrate_30m': hr_30m_val, 'unidad': unidad_hr, 'unidad_efi': unidad_efi,
        'algoritmo': algoritmo_val, 'moneda': moneda_val,
        'temp_max': t_val, 'temp_amb': t_amb_val,
        'corte_activo': corte_activo, 'corte_temp': corte_temp,
        'watchdog_activo': watchdog_activo, 'wd_cuarentena': wd_cuarentena,
        'es_sleep': es_sleep,
        'errores': a_int_seguro(m.get('errores'), 0), 'consumo': f"{round(c_val/1000, 2)} kW",
        'consumo_w': c_val,
        'fans': fans, 'uptime': uptime_val,
        'hashrate_c0': round(hr_val/len(cadenas), 2) if cadenas else 0,
        'farm_lat': farm_lat, 'farm_lon': farm_lon, 'farm_city': farm_city, 'farm_country': farm_country
    }
    cred_calc = determinar_credenciales_defecto(m.get('marca', ''), mod_str)
    marca_val = normalizar_fabricante_marca(m.get('marca', ''), mod_str)
    asic_u_guardado = str(m.get('asic_user') or '').strip()
    asic_p_guardado = str(m.get('asic_pass') or '').strip()
    if asic_p_guardado:
        cred_u_eff = asic_u_guardado or cred_calc['user']
        cred_p_eff = asic_p_guardado
        cred_custom = (cred_u_eff, cred_p_eff) != (cred_calc['user'], cred_calc['pass'])
        cred_val = f"{cred_u_eff} / {cred_p_eff}"
    else:
        cred_u_eff = cred_calc['user']
        cred_p_eff = cred_calc['pass']
        cred_custom = False
        cred_val = m.get('cred_defecto') or f"{cred_u_eff} / {cred_p_eff}"

    extra = {
        'marca': marca_val, 'cred_defecto': cred_val,
        'cred_user': cred_u_eff, 'cred_pass': cred_p_eff, 'cred_custom': cred_custom,
        'cred_alt': cred_calc['alt'], 'cred_nota': cred_calc['nota'],
        'worker1': worker1, 'pool1': pool1, 'pass1': pass1, 'status1': status1, 'acc1': acc1, 'rej1': rej1,
        'worker2': worker2, 'pool2': pool2, 'pass2': pass2, 'status2': status2, 'acc2': acc2, 'rej2': rej2,
        'worker3': worker3, 'pool3': pool3, 'pass3': pass3, 'status3': status3, 'acc3': acc3, 'rej3': rej3,
        'mac': mac, 'serial': serial, 'firmware': fw, 'cadenas': cadenas,
        'hostname': hostname, 'net_proto': net_proto, 'netmask': netmask, 'gateway': gateway, 'dns': dns,
        'farm_id': fid_actual, 'agent_id': ag_actual
    }

    eficiencia_val = round(c_val / hr_val, 2) if hr_val > 0 else 0
    if eficiencia_val > 1000: eficiencia_val = round(eficiencia_val / 1000, 2)
    disp = {'eficiencia': eficiencia_val}

    ag_minero = str(m.get('agent_id') or 'default').strip() or 'default'
    farm_id_minero = str(m.get('farm_id') or '').strip()
    proxy_agent_id = ag_minero
    tunel_ok = tunel_esta_activo(usr_actual, agent_id=ag_minero, estricto=True)
    if not tunel_ok and farm_id_minero:
        try:
            cur.execute(
                "SELECT agent_id FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s ORDER BY ultima_act DESC",
                (usr_actual, farm_id_minero)
            )
            for r_ag in (cur.fetchall() or []):
                ag_cand = str(r_ag.get('agent_id') or '').strip()
                if ag_cand and tunel_esta_activo(usr_actual, agent_id=ag_cand, estricto=True):
                    proxy_agent_id = ag_cand
                    tunel_ok = True
                    break
        except Exception:
            pass
    if not tunel_ok:
        tunel_ok = tunel_esta_activo(usr_actual, agent_id=ag_minero)

    nombre_sede = "Granja Principal"
    try:
        cur.execute(
            "SELECT nombre FROM granjas_sedes WHERE owner=%s AND (farm_id=%s OR agent_id=%s) LIMIT 1",
            (usr_actual, farm_id_minero or ag_minero, ag_minero or farm_id_minero)
        )
        r_ns = cur.fetchone()
        if r_ns and r_ns.get('nombre'):
            nombre_sede = str(r_ns['nombre']).strip()
        elif farm_id_minero:
            nombre_sede = f"Sede {farm_id_minero}"
    except Exception:
        pass

    workers_granja = []
    if not es_live_sync:
        try:
            cur.execute("""
                SELECT ip, COALESCE(farm_id, '') AS farm_id, worker1, worker2, worker3
                FROM mineros_activos
                WHERE LOWER(owner)=LOWER(%s)
            """, (usr_actual,))
            filas_wk = cur.fetchall() or []

            ocupados_otros = set()
            grupos_wk = {}

            for r_wk in filas_wk:
                es_mismo_equipo = (
                    str(r_wk.get('ip') or '').strip() == ip
                    and str(r_wk.get('farm_id') or '').strip() == farm_id_minero
                )
                for campo_w in ('worker1', 'worker2', 'worker3'):
                    w_val = str(r_wk.get(campo_w) or '').strip()
                    if not w_val or w_val in ('-', 'None', 'null'):
                        continue
                    if not es_mismo_equipo:
                        ocupados_otros.add(w_val.lower())

                w_prim = str(r_wk.get('worker1') or '').strip()
                if not w_prim or w_prim in ('-', 'None', 'null'):
                    continue
                m_num = re.match(r'^(.+?)([._-])(\d+)$', w_prim)
                if m_num:
                    base_w = m_num.group(1).strip()
                    sep_w = m_num.group(2)
                    num_str = m_num.group(3)
                    num_w = int(num_str)
                    width_w = len(num_str)
                else:
                    base_w = w_prim
                    sep_w = '.'
                    num_w = 0
                    width_w = 3

                key_w = base_w.lower()
                if key_w not in grupos_wk:
                    grupos_wk[key_w] = {
                        'base': base_w,
                        'sep': sep_w,
                        'max_num': num_w,
                        'width': width_w,
                        'con_num': bool(m_num),
                    }
                else:
                    g_w = grupos_wk[key_w]
                    if num_w > g_w['max_num']:
                        g_w['max_num'] = num_w
                    if bool(m_num) and not g_w['con_num']:
                        g_w['sep'] = sep_w
                        g_w['width'] = width_w
                        g_w['con_num'] = True
                    elif bool(m_num) and width_w > g_w['width']:
                        g_w['width'] = width_w

            for key_w, g_w in grupos_wk.items():
                cand_num = g_w['max_num'] + 1 if g_w['max_num'] > 0 else 1
                width_use = max(g_w['width'], len(str(cand_num)))
                sep_use = g_w['sep'] or '.'
                base_use = g_w['base']
                cand_worker = f"{base_use}{sep_use}{str(cand_num).zfill(width_use)}"
                intentos = 0
                while cand_worker.lower() in ocupados_otros and intentos < 500:
                    cand_num += 1
                    width_use = max(g_w['width'], len(str(cand_num)))
                    cand_worker = f"{base_use}{sep_use}{str(cand_num).zfill(width_use)}"
                    intentos += 1
                workers_granja.append({
                    'worker': cand_worker,
                    'base': base_use,
                    'libre': (cand_worker.lower() not in ocupados_otros),
                    'estado': f"{cand_worker} está libre para usarlo"
                })
        except Exception:
            workers_granja = []

    nav_hermanos = {'prev': None, 'next': None, 'idx': 1, 'total': 1}
    try:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (usr_actual,))
        hermanos_raw = deduplicar_mineros_activos(cur, usr_actual, cur.fetchall() or [], limpiar_db=False)
        cur.execute("SELECT ip, COALESCE(farm_id,'') AS farm_id, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
        n_all = {}
        for nr in (cur.fetchall() or []):
            nip = str(nr.get('ip') or '').strip()
            nfid = str(nr.get('farm_id') or '').strip()
            nnom = str(nr.get('nombre') or '').strip()
            if nip and nnom:
                n_all[(nip, nfid)] = nnom
                if (nip, '') not in n_all:
                    n_all[(nip, '')] = nnom
        mismos_sede = [
            x for x in hermanos_raw
            if farm_id_minero and str(x.get('farm_id') or '').strip() == farm_id_minero
        ]
        lista_nav = mismos_sede if len(mismos_sede) > 1 else hermanos_raw
        lista_fmt = []
        for x in lista_nav:
            xip = str(x.get('ip') or '').strip()
            xfid = str(x.get('farm_id') or '').strip()
            xnom = n_all.get((xip, xfid)) or n_all.get((xip, '')) or str(x.get('worker1') or '').strip() or xip
            q_part = f"?farm={xfid}" if xfid else ""
            lista_fmt.append({
                'ip': xip,
                'farm_id': xfid,
                'nombre': xnom,
                'url': f"/minero/{xip}{q_part}"
            })
        lista_fmt.sort(key=lambda item: (re.sub(r'\d+', lambda m2: m2.group(0).zfill(6), item['nombre'].lower()), ordenar_ip_key(item['ip'])))
        cur_pos = next((i for i, item in enumerate(lista_fmt) if item['ip'] == ip and (not farm_id_minero or item['farm_id'] == farm_id_minero or not item['farm_id'])), -1)
        if cur_pos >= 0 and len(lista_fmt) > 1:
            nav_hermanos = {
                'prev': lista_fmt[cur_pos - 1] if cur_pos > 0 else None,
                'next': lista_fmt[cur_pos + 1] if cur_pos + 1 < len(lista_fmt) else None,
                'idx': cur_pos + 1,
                'total': len(lista_fmt)
            }
    except Exception:
        nav_hermanos = {'prev': None, 'next': None, 'idx': 1, 'total': 1}

    return render_seguro(
        'minero.html', active_page='mineros', ip=ip, nombre=nombre_minero, modelo=mod_str,
        ultimo=dt, extra=extra, dispositivo=disp, offline=offline, tunel_activo=tunel_ok,
        es_sleep=es_sleep, farm_id=farm_id_minero, agent_id=ag_minero, proxy_agent_id=proxy_agent_id, nombre_sede=nombre_sede,
        nav_hermanos=nav_hermanos,
        graf_fechas_raw=json.dumps(f_raw), graf_hashrate=json.dumps(hr_g),
        graf_temps=json.dumps(tp_g), graf_temp_amb=json.dumps(tamb_g),
        graf_errores=json.dumps(err_g), cadenas_json=json.dumps(cadenas),
        graf_cadenas_hist=json.dumps(cad_g), ips_ocupadas=json.dumps(ips_ocupadas),
        mapa_dispositivos_red=json.dumps(mapa_disp_red),
        eventos_graf_json=json.dumps(eventos_graf),
        workers_granja_json=json.dumps(workers_granja)
    )

@panel_bp.route('/mineros')
@login_required
def mineros():
    usr_actual = session.get('usuario', 'Admin')
    es_live_sync = (request.headers.get('X-Requested-With', '') == 'EMG-Live-Sync')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    u_row = getattr(g, '_usr_ctx_row', None)
    if not u_row or 'tarifa_kwh' not in u_row:
        cur.execute("SELECT tarifa_kwh, comision_pool FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
        u_row = cur.fetchone() or {}
    tarifa_kwh = max(0.0, a_float_seguro(u_row.get('tarifa_kwh'), 0.0))
    comision_pool = min(100.0, max(0.0, a_float_seguro(u_row.get('comision_pool'), 0.0)))

    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (usr_actual,))
    filas = deduplicar_mineros_activos(cur, usr_actual, cur.fetchall(), limpiar_db=(not es_live_sync))

    cur.execute("SELECT ip, farm_id, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
    nombres_rows = cur.fetchall() or []
    nombres_dict_farm = {(r.get('farm_id') or '', r['ip']): r['nombre'] for r in nombres_rows if r.get('nombre')}
    nombres_dict = {row['ip']: row['nombre'] for row in nombres_rows if row.get('nombre')}

    cur.execute("SELECT farm_id, nombre, ciudad FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
    sedes_dict = {
        str(row['farm_id']).strip(): row
        for row in (cur.fetchall() or [])
        if str(row.get('farm_id') or '').strip()
    }

    datos_red = obtener_datos_red()
    lista_mineros = []
    contadores = {'total': len(filas), 'online': 0, 'minando': 0, 'sleep': 0, 'offline': 0, 'alerta_temp': 0, 'alerta_hw': 0}

    for m in filas:
        ip = m['ip']
        mod = m.get('modelo') or 'Antminer'
        algo = m.get('algoritmo') or ('Equihash' if 'z15' in str(mod).lower() else 'SHA-256')
        mon = m.get('moneda') or ('ZEC' if algo == 'Equihash' else 'BTC')
        unidad = m.get('unidad') or ('kSol/s' if 'z15' in str(mod).lower() else 'TH/s')
        unidad_efi = "J/kSol" if unidad == "kSol/s" else ("J/GH" if unidad == "GH/s" else "J/TH")
        ag_id = str(m.get('agent_id') or 'default').strip() or 'default'
        fid = str(m.get('farm_id') or ag_id).strip() or 'default'
        nombre_farm = nombres_dict_farm.get((m.get('farm_id') or '', ip)) or nombres_dict_farm.get((fid, ip))
        nombre = nombre_farm or nombre_inteligente_minero(ip, nombres_dict, m.get('worker1'))
        sede_info = sedes_dict.get(fid) or {}
        granja_nombre = str(sede_info.get('nombre') or '').strip()
        if not granja_nombre:
            ciudad_m = str(sede_info.get('ciudad') or m.get('farm_city') or '').strip()
            if ciudad_m:
                granja_nombre = f"Granja {ciudad_m} ({fid})"
            elif fid != 'default':
                granja_nombre = f"Granja ({fid})"
            else:
                granja_nombre = "Granja Principal"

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
        t_amb = a_int_seguro(m.get('temp_amb'), 0) if es_online else 0
        cons_w = a_float_seguro(m.get('consumo_w'), 0.0) if esta_minando else 0.0
        err_hw = a_int_seguro(m.get('errores'), 0) if es_online else 0

        efi = round(cons_w / hr, 2) if esta_minando else 0.0
        if efi > 1000: efi = round(efi / 1000, 2)

        try: cads = json.loads(m['cadenas']) if m.get('cadenas') else []
        except: cads = []
        placas_activas = len(cads) if es_online else 0
        chips_totales = sum(a_int_seguro(c.get('chips'), 0) for c in cads) if es_online else 0

        acc1 = a_int_seguro(m.get('acc1'), 0)
        rej1 = a_int_seguro(m.get('rej1'), 0)
        tot_shares = acc1 + rej1
        pct_rej = round((rej1 / tot_shares) * 100, 2) if tot_shares > 0 else 0.0

        gan_usd = 0.0
        ing_usd = 0.0
        gan_cripto = 0.0
        if esta_minando and unidad == 'TH/s' and algo == 'SHA-256' and datos_red.get('dificultad_t', 0) > 0:
            btc_d, ib_d, _, neto_d = _calcular_rentabilidad_btc_dia(hr, cons_w, datos_red, tarifa_kwh, comision_pool)
            gan_usd = round(neto_d, 2)
            ing_usd = round(ib_d, 2)
            gan_cripto = round(btc_d, 8)

        if es_online:
            contadores['online'] += 1
            if es_sleep:
                contadores['sleep'] += 1
            elif hr > 0:
                contadores['minando'] += 1
            if t_max >= 75: contadores['alerta_temp'] += 1
            if err_hw > 50 or pct_rej > 1.5: contadores['alerta_hw'] += 1
        else:
            contadores['offline'] += 1

        lista_mineros.append({
            'ip': ip, 'ultimo_octeto': ip.split('.')[-1], 'nombre': nombre, 'modelo': mod,
            'farm_id': fid, 'agent_id': ag_id, 'granja_nombre': granja_nombre,
            'ganancia_dia_usd': gan_usd, 'ingreso_dia_usd': ing_usd, 'ganancia_dia_cripto': gan_cripto,
            'algoritmo': algo, 'moneda': mon,
            'mac': m.get('mac') or '-', 'firmware': m.get('firmware') or '-', 'online': es_online,
            'es_sleep': es_sleep, 'minando': esta_minando,
            'uptime': ('Modo Reposo' if es_sleep else (m.get('uptime') or 'En línea')) if es_online else (f'Sin conexión ({int(segs // 60)}m)' if segs < 99999 else 'Sin conexión'),
            'hashrate': hr, 'hashrate_30m': hr_30m, 'unidad': unidad, 'unidad_efi': unidad_efi,
            'eficiencia': efi, 'consumo_kw': round(cons_w / 1000.0, 2), 'temp_max': t_max, 'temp_amb': t_amb,
            'errores': err_hw, 'fans': m.get('fans') or '0 / 0 RPM', 'placas_activas': placas_activas,
            'chips_totales': chips_totales, 'pool1': m.get('pool1') or '-', 'worker1': m.get('worker1') or '-',
            'pass1': m.get('pass1') or '123', 'pool2': m.get('pool2') or '', 'worker2': m.get('worker2') or '',
            'pass2': m.get('pass2') or '123', 'pool3': m.get('pool3') or '', 'worker3': m.get('worker3') or '',
            'pass3': m.get('pass3') or '123', 'acc1': acc1, 'rej1': rej1, 'pct_rej': pct_rej
        })

    return render_seguro('mineros.html', active_page='mineros', mineros=lista_mineros, stats=contadores)

@panel_bp.route('/granjas')
@login_required
def granjas():
    usr_actual = session.get('usuario', 'Admin')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    _asegurar_cols_gps_sedes(cur)
    _asegurar_cols_agentes_telemetria_panel(cur)

    cur.execute("SELECT * FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) ORDER BY id ASC", (usr_actual,))
    sedes_db = cur.fetchall()

    agentes_por_farm = {}
    agente_farm_actual = {}
    try:
        cur.execute("""
            SELECT agent_id, farm_id, device_type, run_mode, brand, model, local_ip, subred, app_version,
                   has_battery, battery_pct, charging, battery_temp_c, os_info,
                   COALESCE(desconectado, 0) AS desconectado, ultima_act
            FROM agentes_conectados
            WHERE LOWER(owner)=LOWER(%s)
            ORDER BY ultima_act DESC
        """, (usr_actual,))
        for ag_r in (cur.fetchall() or []):
            ag_id_map = str(ag_r.get('agent_id') or '').strip()
            ag_fid = str(ag_r.get('farm_id') or ag_id_map or '').strip()
            if ag_id_map and ag_fid and ag_id_map not in agente_farm_actual:
                agente_farm_actual[ag_id_map] = ag_fid
            if ag_fid:
                agentes_por_farm.setdefault(ag_fid, []).append(ag_r)
    except Exception:
        pass

    es_live_sync = (request.headers.get('X-Requested-With', '') == 'EMG-Live-Sync')
    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (usr_actual,))
    filas = deduplicar_mineros_activos(cur, usr_actual, cur.fetchall(), limpiar_db=(not es_live_sync))

    cur.execute("SELECT ip, farm_id, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
    nombres_rows = cur.fetchall() or []
    nombres_dict_farm = {(r.get('farm_id') or '', r['ip']): r['nombre'] for r in nombres_rows if r.get('nombre')}
    nombres_dict = {row['ip']: row['nombre'] for row in nombres_rows if row.get('nombre')}

    grupos = {}
    for s in sedes_db:
        fid = str(s.get('farm_id') or '').strip()
        if not fid:
            continue
        segs_ag = calcular_segundos_desconectado(s.get('ultima_act')) if s.get('ultima_act') else 999999
        sede_ult_iso, sede_ult_ts = _construir_info_ultima_conexion(s.get('ultima_act'))
        dev_type = str(s.get('device_type') or 'Desconocido')
        dev_brand = str(s.get('brand') or '')
        dev_model = str(s.get('model') or '')
        dev_comercial, dev_code = resolver_nombre_dispositivo(dev_brand, dev_model, dev_type)
        ag_sede = str(s.get('agent_id') or '').strip()

        s_lat = a_float_seguro(s.get('farm_lat'), 0.0)
        s_lon = a_float_seguro(s.get('farm_lon'), 0.0)
        tiene_gps_sede = (abs(s_lat) > 0.001 or abs(s_lon) > 0.001)

        lista_agentes = []
        vistos_ag = set()
        for ag_r in agentes_por_farm.get(fid, []):
            ag_id_i = str(ag_r.get('agent_id') or '').strip()
            if not ag_id_i or ag_id_i in vistos_ag:
                continue
            vistos_ag.add(ag_id_i)
            segs_i = calcular_segundos_desconectado(ag_r.get('ultima_act')) if ag_r.get('ultima_act') else 999999
            dt_i = str(ag_r.get('device_type') or 'Desconocido')
            br_i = str(ag_r.get('brand') or '')
            md_i = str(ag_r.get('model') or '')
            com_i, cod_i = resolver_nombre_dispositivo(br_i, md_i, dt_i)
            es_ultimo_sede = (ag_id_i == ag_sede)

            ult_raw_i = ag_r.get('ultima_act') or (s.get('ultima_act') if es_ultimo_sede else '')
            ult_iso_i, ult_ts_i = _construir_info_ultima_conexion(ult_raw_i)

            batt_pct_ag = a_int_seguro(ag_r.get('battery_pct'), -1)
            if batt_pct_ag >= 0:
                has_batt_i = bool(a_int_seguro(ag_r.get('has_battery'), 1) == 1)
                batt_pct_i = batt_pct_ag
                charging_i = bool(a_int_seguro(ag_r.get('charging'), 0) == 1)
                batt_temp_i = a_float_seguro(ag_r.get('battery_temp_c'), 0.0)
            elif es_ultimo_sede:
                has_batt_i = bool(a_int_seguro(s.get('has_battery'), 0) == 1)
                batt_pct_i = a_int_seguro(s.get('battery_pct'), -1)
                charging_i = bool(a_int_seguro(s.get('charging'), 0) == 1)
                batt_temp_i = a_float_seguro(s.get('battery_temp_c'), 0.0)
            else:
                has_batt_i = False
                batt_pct_i = -1
                charging_i = False
                batt_temp_i = 0.0

            tun_ok_i = tunel_esta_activo(usr_actual, agent_id=ag_id_i, estricto=True)
            desc_flag_i = (a_int_seguro(ag_r.get('desconectado'), 0) == 1)
            desc_mem_i = (segundos_desde_desconexion_ws(usr_actual, ag_id_i) is not None)
            online_i = tun_ok_i or ((segs_i < 180) and (not desc_flag_i) and (not desc_mem_i))

            lista_agentes.append({
                'agent_id': ag_id_i,
                'device_type': dt_i,
                'device_commercial': com_i,
                'device_code': cod_i,
                'run_mode': str(ag_r.get('run_mode') or 'Agente'),
                'brand': br_i,
                'model': md_i,
                'local_ip': str(ag_r.get('local_ip') or (s.get('local_ip') if es_ultimo_sede else '') or ''),
                'app_version': str(ag_r.get('app_version') or (s.get('app_version') if es_ultimo_sede else '') or ''),
                'os_info': str(ag_r.get('os_info') or (s.get('os_info') if es_ultimo_sede else '') or ''),
                'has_battery': has_batt_i or (batt_pct_i >= 0),
                'battery_pct': batt_pct_i,
                'charging': charging_i,
                'battery_temp_c': batt_temp_i,
                'ultima_act': ult_iso_i,
                'ultima_conexion': ult_iso_i,
                'last_seen': ult_iso_i,
                'last_seen_ts': ult_ts_i,
                'online': online_i,
                'tunel_activo': tun_ok_i
            })

        ag_sede_movido = bool(ag_sede and agente_farm_actual.get(ag_sede) and agente_farm_actual.get(ag_sede) != fid)
        if ag_sede and ag_sede not in vistos_ag and not ag_sede_movido:
            tun_sede = tunel_esta_activo(usr_actual, agent_id=ag_sede, estricto=True)
            desc_mem_sede = (segundos_desde_desconexion_ws(usr_actual, ag_sede) is not None)
            online_sede = tun_sede or ((segs_ag < 180) and (not desc_mem_sede))
            batt_sede = a_int_seguro(s.get('battery_pct'), -1)
            lista_agentes.append({
                'agent_id': ag_sede,
                'device_type': dev_type,
                'device_commercial': dev_comercial,
                'device_code': dev_code,
                'run_mode': str(s.get('run_mode') or 'Agente'),
                'brand': dev_brand,
                'model': dev_model,
                'local_ip': str(s.get('local_ip') or ''),
                'app_version': str(s.get('app_version') or ''),
                'os_info': str(s.get('os_info') or ''),
                'has_battery': bool(a_int_seguro(s.get('has_battery'), 0) == 1) or (batt_sede >= 0),
                'battery_pct': batt_sede,
                'charging': bool(a_int_seguro(s.get('charging'), 0) == 1),
                'battery_temp_c': a_float_seguro(s.get('battery_temp_c'), 0.0),
                'ultima_act': sede_ult_iso,
                'ultima_conexion': sede_ult_iso,
                'last_seen': sede_ult_iso,
                'last_seen_ts': sede_ult_ts,
                'online': online_sede,
                'tunel_activo': tun_sede
            })

        lista_agentes.sort(key=lambda a: (0 if a['tunel_activo'] else 1, 0 if a['online'] else 1, -a_int_seguro(a.get('last_seen_ts'), 0), a['agent_id']))
        ag_preferido = lista_agentes[0] if lista_agentes else None
        ag_sede_efectivo = ag_preferido['agent_id'] if ag_preferido else ('' if ag_sede_movido else ag_sede)
        ultimo_agente_sede = None
        if not lista_agentes and sede_ult_iso:
            batt_sede = a_int_seguro(s.get('battery_pct'), -1)
            ultimo_agente_sede = {
                'agent_id': ('' if ag_sede_movido else ag_sede) or fid,
                'device_type': dev_type,
                'device_commercial': dev_comercial,
                'device_code': dev_code,
                'run_mode': str(s.get('run_mode') or 'Agente'),
                'brand': dev_brand,
                'model': dev_model,
                'local_ip': str(s.get('local_ip') or ''),
                'app_version': str(s.get('app_version') or ''),
                'os_info': str(s.get('os_info') or ''),
                'has_battery': bool(a_int_seguro(s.get('has_battery'), 0) == 1) or (batt_sede >= 0),
                'battery_pct': batt_sede,
                'charging': bool(a_int_seguro(s.get('charging'), 0) == 1),
                'battery_temp_c': a_float_seguro(s.get('battery_temp_c'), 0.0),
                'ultima_act': sede_ult_iso,
                'ultima_conexion': sede_ult_iso,
                'last_seen': sede_ult_iso,
                'last_seen_ts': sede_ult_ts,
                'online': False,
                'tunel_activo': False
            }

        grupos[fid] = {
            'farm_id': fid,
            'agent_id': ag_sede_efectivo,
            'nombre': str(s.get('nombre') or f"Sede {fid}"),
            'ciudad': str(s.get('ciudad') or 'Santa Cruz de la Sierra'),
            'farm_country': str(s.get('pais') or 'Bolivia'),
            'farm_lat': s_lat if tiene_gps_sede else None,
            'farm_lon': s_lon if tiene_gps_sede else None,
            '_gps_manual_set': tiene_gps_sede,
            'subred': str(s.get('subred') or '192.168.0.x'),
            'gateway': str(s.get('gateway') or '192.168.0.1'),
            'router_mac': str(s.get('router_mac') or ''),
            'cap_kw': a_float_seguro(s.get('cap_kw'), 50.0),
            'tarifa_kwh': a_float_seguro(s.get('tarifa_kwh'), 0.06),
            'notas': str(s.get('notas') or ''),
            'device_type': ag_preferido['device_type'] if ag_preferido else dev_type,
            'device_commercial': ag_preferido['device_commercial'] if ag_preferido else dev_comercial,
            'device_code': ag_preferido['device_code'] if ag_preferido else dev_code,
            'run_mode': ag_preferido['run_mode'] if ag_preferido else str(s.get('run_mode') or 'Agente'),
            'brand': ag_preferido['brand'] if ag_preferido else dev_brand,
            'model': ag_preferido['model'] if ag_preferido else dev_model,
            'local_ip': ag_preferido['local_ip'] if ag_preferido else str(s.get('local_ip') or ''),
            'has_battery': ag_preferido['has_battery'] if ag_preferido else bool(a_int_seguro(s.get('has_battery'), 0) == 1),
            'battery_pct': ag_preferido['battery_pct'] if ag_preferido else a_int_seguro(s.get('battery_pct'), -1),
            'charging': ag_preferido['charging'] if ag_preferido else bool(a_int_seguro(s.get('charging'), 0) == 1),
            'battery_temp_c': ag_preferido['battery_temp_c'] if ag_preferido else a_float_seguro(s.get('battery_temp_c'), 0.0),
            'os_info': ag_preferido['os_info'] if ag_preferido else str(s.get('os_info') or ''),
            'app_version': ag_preferido['app_version'] if ag_preferido else str(s.get('app_version') or ''),
            'ultima_act': ag_preferido['ultima_act'] if ag_preferido else sede_ult_iso,
            'ultima_conexion': ag_preferido['ultima_conexion'] if ag_preferido else sede_ult_iso,
            'last_seen': ag_preferido['last_seen'] if ag_preferido else sede_ult_iso,
            'last_seen_ts': ag_preferido['last_seen_ts'] if ag_preferido else sede_ult_ts,
            'ultimo_agente': ultimo_agente_sede,
            'agent_online': any(a['online'] for a in lista_agentes) if lista_agentes else False,
            'tunel_activo': any(a['tunel_activo'] for a in lista_agentes) if lista_agentes else False,
            'agentes': lista_agentes,
            'es_manual': not bool(ag_sede_efectivo) and not bool(lista_agentes),
            'total': 0, 'online': 0, 'offline': 0, 'sleep_count': 0, 'todos_sleep': False,
            'hashrate': 0.0, 'consumo_kw': 0.0, 'temp_max': 0, 'mineros': []
        }

    agent_to_farm_g = {}
    for g_fid, g_obj in grupos.items():
        if g_obj.get('agent_id'):
            agent_to_farm_g[g_obj['agent_id']] = g_fid
        for ag_item in (g_obj.get('agentes') or []):
            ag_k = str(ag_item.get('agent_id') or '').strip()
            if ag_k:
                agent_to_farm_g[ag_k] = g_fid

    for m in filas:
        ip = m['ip']
        ciudad = str(m.get('farm_city') or 'Santa Cruz de la Sierra')
        pais_m = str(m.get('farm_country') or 'Bolivia')
        m_lat = a_float_seguro(m.get('farm_lat'), 0.0)
        m_lon = a_float_seguro(m.get('farm_lon'), 0.0)
        m_tiene_gps = (abs(m_lat) > 0.001 or abs(m_lon) > 0.001)
        m_gps_manual = (a_int_seguro(m.get('gps_manual'), 0) == 1)

        subred = ".".join(ip.split('.')[:3]) + ".x" if '.' in ip else "LAN"
        ag_id = str(m.get('agent_id') or 'default').strip() or 'default'
        fid_raw = str(m.get('farm_id') or '').strip()
        if fid_raw and fid_raw in grupos:
            fid = fid_raw
        elif ag_id in agent_to_farm_g:
            fid = agent_to_farm_g[ag_id]
        else:
            fid = fid_raw or ag_id or 'default'

        gw_reportado = str(m.get('gateway') or '').strip()
        gw_fallback = (".".join(ip.split('.')[:3]) + ".1") if '.' in ip else "192.168.0.1"
        gw_ip = gw_reportado if (gw_reportado and gw_reportado != ip) else gw_fallback

        segs = calcular_segundos_desconectado(m.get('ultima_act'))
        es_online = (segs < 300) and (not es_fila_fantasma_sin_telemetria(m))
        hr = a_float_seguro(m.get('hashrate'), 0.0) if es_online else 0.0
        cw = a_float_seguro(m.get('consumo_w'), 0.0) if es_online else 0.0
        tm = a_int_seguro(m.get('temp_max'), 0) if es_online else 0

        if fid not in grupos:
            dev_type = 'Celular' if ag_id.startswith('AND-') else 'PC / Servidor'
            tun_ok = tunel_esta_activo(usr_actual, agent_id=ag_id, estricto=True)
            run_m = 'App Android' if ag_id.startswith('AND-') else ('Termux' if ag_id.startswith('TERMUX-') else 'Python PC')
            m_ult_iso, m_ult_ts = _construir_info_ultima_conexion(m.get('ultima_act'))
            grupos[fid] = {
                'farm_id': fid,
                'agent_id': ag_id,
                'nombre': f"Granja {ciudad} ({fid})",
                'ciudad': ciudad,
                'farm_country': pais_m,
                'farm_lat': m_lat if m_tiene_gps else None,
                'farm_lon': m_lon if m_tiene_gps else None,
                '_gps_manual_set': m_gps_manual and m_tiene_gps,
                'subred': subred, 'gateway': gw_ip, 'router_mac': '',
                'cap_kw': 50.0, 'tarifa_kwh': 0.06, 'notas': '',
                'device_type': dev_type,
                'device_commercial': dev_type,
                'device_code': '',
                'run_mode': run_m,
                'brand': '', 'model': '', 'local_ip': '',
                'has_battery': False, 'battery_pct': -1, 'charging': False, 'battery_temp_c': 0.0, 'os_info': '',
                'app_version': '',
                'ultima_act': m_ult_iso, 'ultima_conexion': m_ult_iso, 'last_seen': m_ult_iso, 'last_seen_ts': m_ult_ts,
                'agent_online': es_online,
                'tunel_activo': tun_ok,
                'agentes': [{
                    'agent_id': ag_id,
                    'device_type': dev_type,
                    'device_commercial': dev_type,
                    'device_code': '',
                    'run_mode': run_m,
                    'brand': '', 'model': '', 'local_ip': '', 'app_version': '', 'os_info': '',
                    'has_battery': False, 'battery_pct': -1, 'charging': False, 'battery_temp_c': 0.0,
                    'ultima_act': m_ult_iso, 'ultima_conexion': m_ult_iso, 'last_seen': m_ult_iso, 'last_seen_ts': m_ult_ts,
                    'online': es_online,
                    'tunel_activo': tun_ok
                }],
                'es_manual': False,
                'total': 0, 'online': 0, 'offline': 0, 'sleep_count': 0, 'todos_sleep': False,
                'hashrate': 0.0, 'consumo_kw': 0.0, 'temp_max': 0, 'mineros': []
            }

        g = grupos[fid]
        if m_tiene_gps:
            if (g.get('farm_lat') is None) or (m_gps_manual and not g.get('_gps_manual_set')):
                g['farm_lat'] = m_lat
                g['farm_lon'] = m_lon
                g['farm_country'] = pais_m
                if m_gps_manual:
                    g['_gps_manual_set'] = True

        if gw_reportado and gw_reportado != ip and (not g['gateway'] or g['gateway'] == '192.168.0.1'):
            g['gateway'] = gw_reportado
        g['total'] += 1
        es_sleep = (str(m.get('estado') or '').strip().lower() == 'sleep') or (str(m.get('prot_motivo') or '').strip().lower() == 'sleep')
        if es_sleep:
            g['sleep_count'] += 1
        if es_online:
            g['online'] += 1
            g['hashrate'] = round(g['hashrate'] + hr, 2)
            g['consumo_kw'] = round(g['consumo_kw'] + (cw / 1000.0), 2)
            g['temp_max'] = max(g['temp_max'], tm)
        else:
            g['offline'] += 1

        nombre_custom_g = nombres_dict_farm.get((m.get('farm_id') or '', ip)) or nombres_dict_farm.get((fid, ip))
        g['mineros'].append({
            'ip': ip,
            'nombre': nombre_custom_g or nombre_inteligente_minero(ip, nombres_dict, m.get('worker1')),
            'modelo': m.get('modelo') or 'Antminer',
            'online': es_online,
            'sleep': es_sleep,
            'hashrate': hr,
            'unidad': m.get('unidad') or 'TH/s',
            'temp_max': tm,
            'farm_id': fid
        })

    lista_granjas = list(grupos.values())
    for g in lista_granjas:
        cap = max(1.0, g['cap_kw'])
        g['pct_carga'] = min(100, int(round((g['consumo_kw'] / cap) * 100)))
        g['costo_dia'] = round(g['consumo_kw'] * 24.0 * g['tarifa_kwh'], 2)
        g['todos_sleep'] = (g['total'] > 0 and g['sleep_count'] >= g['total'])
        g.pop('_gps_manual_set', None)

    return render_seguro('granjas.html', active_page='granjas', granjas=lista_granjas, apk_version_actual=APK_VERSION_NAME)

@panel_bp.route('/alertas', methods=['GET', 'POST'])
@login_required
def alertas():
    usr_actual = session.get('usuario', 'Admin')
    msg = None
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    if request.method == 'POST':
        accion = request.form.get('accion')
        if accion == 'guardar_config':
            tg_token = request.form.get('tg_token', '').strip()
            tg_chat_id = request.form.get('tg_chat_id', '').strip()
            if tg_token and not re.match(r'^\d{5,}:[A-Za-z0-9_-]{20,}$', tg_token):
                msg = "Formato de Token de Telegram inválido."
            else:
                u_temp = a_int_seguro(request.form.get('umbral_temp'), 80)
                u_hr = a_float_seguro(request.form.get('umbral_hr'), 50.0)
                activas = 1 if request.form.get('alertas_activas') == '1' else 0
                cur.execute("UPDATE usuarios SET tg_token=%s, tg_chat_id=%s, umbral_temp=%s, umbral_hr=%s, alertas_activas=%s WHERE LOWER(username)=LOWER(%s)",
                            (tg_token, tg_chat_id, u_temp, u_hr, activas, usr_actual))
                msg = "Configuración de Telegram y umbrales de alerta guardada."
        elif accion == 'guardar_automatizacion':
            wd_activo = 1 if request.form.get('wd_activo') == '1' else 0
            wd_alcance = request.form.get('wd_alcance', 'all')
            if wd_alcance not in ('all', 'farms', 'miners'):
                wd_alcance = 'all'
            wd_granjas = json.dumps(request.form.getlist('wd_granjas'))
            wd_mineros = json.dumps(request.form.getlist('wd_mineros'))

            wd_zero_hr = 1 if request.form.get('wd_zero_hr') == '1' else 0
            wd_cold_on = 1 if request.form.get('wd_cold_on') == '1' else 0
            wd_cold_temp = max(15, min(60, a_int_seguro(request.form.get('wd_cold_temp'), 31)))
            wd_amb_cold_on = 1 if request.form.get('wd_amb_cold_on') == '1' else 0
            wd_amb_cold_temp = max(5, min(45, a_int_seguro(request.form.get('wd_amb_cold_temp'), 18)))
            wd_dead_board = 1 if request.form.get('wd_dead_board') == '1' else 0
            wd_gracia_min = max(1, min(60, a_int_seguro(request.form.get('wd_gracia_min'), 5)))
            wd_cooldown_min = max(5, min(180, a_int_seguro(request.form.get('wd_cooldown_min'), 30)))
            wd_cuarentena_on = 1 if request.form.get('wd_cuarentena_on') == '1' else 0
            wd_max_reinicios = max(1, min(10, a_int_seguro(request.form.get('wd_max_reinicios'), 3)))

            prot_activo = 1 if request.form.get('prot_activo') == '1' else 0
            prot_temp_on = 1 if request.form.get('prot_temp_on') == '1' else 0
            prot_temp_val = max(60, min(105, a_int_seguro(request.form.get('prot_temp_val'), 85)))
            prot_temp_accion = request.form.get('prot_temp_accion', 'sleep')
            if prot_temp_accion not in ('sleep', 'profile_low'): prot_temp_accion = 'sleep'

            prot_clima_on = 1 if request.form.get('prot_clima_on') == '1' else 0
            prot_clima_val = max(20, min(55, a_int_seguro(request.form.get('prot_clima_val'), 38)))
            prot_clima_accion = request.form.get('prot_clima_accion', 'sleep')
            if prot_clima_accion not in ('sleep', 'profile_low'): prot_clima_accion = 'sleep'

            prot_net_on = 1 if request.form.get('prot_net_on') == '1' else 0
            prot_net_rej_pct = max(0.5, min(50.0, a_float_seguro(request.form.get('prot_net_rej_pct'), 5.0)))
            prot_net_accion = request.form.get('prot_net_accion', 'sleep')
            if prot_net_accion not in ('sleep', 'restart'): prot_net_accion = 'sleep'

            prot_fan_on = 1 if request.form.get('prot_fan_on') == '1' else 0
            prot_fan_accion = request.form.get('prot_fan_accion', 'sleep')
            if prot_fan_accion not in ('sleep', 'restart'): prot_fan_accion = 'sleep'

            prot_wakeup_on = 1 if request.form.get('prot_wakeup_on') == '1' else 0
            prot_wakeup_min = max(5, min(360, a_int_seguro(request.form.get('prot_wakeup_min'), 30)))

            curt_activo = 1 if request.form.get('curt_activo') == '1' else 0
            curt_inicio = (request.form.get('curt_inicio') or '18:00').strip()[:5]
            curt_fin = (request.form.get('curt_fin') or '22:00').strip()[:5]
            curt_accion = request.form.get('curt_accion', 'profile|low')
            if curt_accion not in ('profile|low', 'sleep'):
                curt_accion = 'profile|low'

            cur.execute("SELECT username, plan, pro_hasta, limite_mineros, rol FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
            u_aj = cur.fetchone()
            _, _, _dias_aj_w = evaluar_plan_usuario(cur, u_aj)
            _wd_ok_w = False if _dias_aj_w == 0 else tiene_watchdog(u_aj)
            _pro_ok_w = False if _dias_aj_w == 0 else tiene_pro_avanzado(u_aj)
            if wd_activo == 1 and not _wd_ok_w:
                wd_activo = 0
                msg = "⚠️ Watchdog 24/7 disponible desde Plan Inicio (10 ASICs) o Prueba Pro. Ve a Planes para activarlo."
            if (prot_activo == 1 or curt_activo == 1) and not _pro_ok_w:
                prot_activo = 0
                curt_activo = 0
                msg = "⚠️ Corte Térmico Hydro y Horarios Punta requieren Prueba Pro o Plan Pro (20 ASICs). Ve a Planes para activarlos."

            cur.execute("""
                UPDATE usuarios
                SET wd_activo=%s, wd_alcance=%s, wd_granjas=%s, wd_mineros=%s,
                    wd_zero_hr=%s, wd_cold_on=%s, wd_cold_temp=%s,
                    wd_amb_cold_on=%s, wd_amb_cold_temp=%s, wd_dead_board=%s,
                    wd_gracia_min=%s, wd_cooldown_min=%s, wd_cuarentena_on=%s, wd_max_reinicios=%s,
                    prot_activo=%s, prot_temp_on=%s, prot_temp_val=%s, prot_temp_accion=%s,
                    prot_clima_on=%s, prot_clima_val=%s, prot_clima_accion=%s,
                    prot_net_on=%s, prot_net_rej_pct=%s, prot_net_accion=%s,
                    prot_fan_on=%s, prot_fan_accion=%s, prot_wakeup_on=%s, prot_wakeup_min=%s,
                    curt_activo=%s, curt_inicio=%s, curt_fin=%s, curt_accion=%s,
                    curt_estado_actual=CASE WHEN %s = 0 THEN 'normal' ELSE curt_estado_actual END
                WHERE LOWER(username)=LOWER(%s)
            """, (wd_activo, wd_alcance, wd_granjas, wd_mineros, wd_zero_hr, wd_cold_on, wd_cold_temp,
                  wd_amb_cold_on, wd_amb_cold_temp, wd_dead_board, wd_gracia_min, wd_cooldown_min,
                  wd_cuarentena_on, wd_max_reinicios, prot_activo, prot_temp_on, prot_temp_val, prot_temp_accion,
                  prot_clima_on, prot_clima_val, prot_clima_accion, prot_net_on, prot_net_rej_pct, prot_net_accion,
                  prot_fan_on, prot_fan_accion, prot_wakeup_on, prot_wakeup_min,
                  curt_activo, curt_inicio, curt_fin, curt_accion, curt_activo, usr_actual))
            if not msg:
                msg = "Reglas de Protección, Watchdog y Horarios de Energía guardadas correctamente."
        elif accion == 'liberar_cuarentena':
            ip_lib = (request.form.get('ip') or '').strip()
            if ip_lib:
                ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                cur.execute("""
                    UPDATE mineros_activos
                    SET wd_cuarentena=0, wd_reinicios_seguidos=0, wd_fallo_desde='', wd_motivo_fallo='',
                        prot_sleep_desde='', prot_motivo=''
                    WHERE owner=%s AND ip=%s
                """, (usr_actual, ip_lib))
                despachar_comando(cur, usr_actual, ip_lib, 'normal', ahora)
                msg = f"Minero {ip_lib} liberado y puesto en modo Normal."
        elif accion == 'probar_telegram':
            cur.execute("SELECT tg_token, tg_chat_id FROM usuarios WHERE username=%s", (usr_actual,))
            u_cfg = cur.fetchone()
            if u_cfg and u_cfg.get('tg_token') and u_cfg.get('tg_chat_id'):
                ok = enviar_telegram(u_cfg['tg_token'], u_cfg['tg_chat_id'], f"🟢 <b>El Minero Gris — Conexión Exitosa</b>\nLas alertas y automatizaciones para <b>{usr_actual}</b> están listas.")
                msg = "Mensaje de prueba enviado a tu Telegram." if ok else "Error al conectar con Telegram. Verifica tu Token y Chat ID."
            else:
                msg = "Primero guarda tu Bot Token y Chat ID arriba."
        elif accion == 'limpiar_historial':
            cur.execute("DELETE FROM registro_alertas WHERE owner=%s", (usr_actual,))
            msg = "Historial de incidentes limpiado."

    cur.execute("""
        SELECT tarifa_kwh, tg_token, tg_chat_id, umbral_temp, umbral_hr, alertas_activas,
               wd_activo, wd_alcance, wd_granjas, wd_mineros, wd_zero_hr, wd_cold_on,
               wd_cold_temp, wd_amb_cold_on, wd_amb_cold_temp, wd_dead_board,
               wd_gracia_min, wd_cooldown_min, wd_cuarentena_on, wd_max_reinicios,
               prot_activo, prot_temp_on, prot_temp_val, prot_temp_accion,
               prot_clima_on, prot_clima_val, prot_clima_accion,
               prot_net_on, prot_net_rej_pct, prot_net_accion,
               prot_fan_on, prot_fan_accion, prot_wakeup_on, prot_wakeup_min,
               curt_activo, curt_inicio, curt_fin, curt_accion, curt_estado_actual
        FROM usuarios WHERE username=%s
    """, (usr_actual,))
    row_u = cur.fetchone() or {}
    tarifa_u = a_float_seguro(row_u.get('tarifa_kwh'), 0.06)
    cfg = {
        'tg_token': row_u.get('tg_token') or '', 'tg_chat_id': row_u.get('tg_chat_id') or '',
        'umbral_temp': a_int_seguro(row_u.get('umbral_temp'), 80),
        'umbral_hr': a_float_seguro(row_u.get('umbral_hr'), 50.0),
        'activas': bool(a_int_seguro(row_u.get('alertas_activas'), 0) == 1)
    }

    try: wd_granjas_sel = json.loads(row_u.get('wd_granjas') or '[]')
    except: wd_granjas_sel = []
    try: wd_mineros_sel = json.loads(row_u.get('wd_mineros') or '[]')
    except: wd_mineros_sel = []

    wd = {
        'activo': bool(a_int_seguro(row_u.get('wd_activo'), 0) == 1),
        'alcance': row_u.get('wd_alcance') or 'all',
        'granjas_sel': wd_granjas_sel,
        'mineros_sel': wd_mineros_sel,
        'zero_hr': bool(a_int_seguro(row_u.get('wd_zero_hr'), 0) == 1),
        'cold_on': bool(a_int_seguro(row_u.get('wd_cold_on'), 0) == 1),
        'cold_temp': a_int_seguro(row_u.get('wd_cold_temp'), 31),
        'amb_cold_on': bool(a_int_seguro(row_u.get('wd_amb_cold_on'), 0) == 1),
        'amb_cold_temp': a_int_seguro(row_u.get('wd_amb_cold_temp'), 18),
        'dead_board': bool(a_int_seguro(row_u.get('wd_dead_board'), 0) == 1),
        'gracia_min': a_int_seguro(row_u.get('wd_gracia_min'), 5),
        'cooldown_min': a_int_seguro(row_u.get('wd_cooldown_min'), 30),
        'cuarentena_on': bool(a_int_seguro(row_u.get('wd_cuarentena_on'), 0) == 1),
        'max_reinicios': a_int_seguro(row_u.get('wd_max_reinicios'), 3),
        'prot_activo': bool(a_int_seguro(row_u.get('prot_activo'), 0) == 1),
        'prot_temp_on': bool(a_int_seguro(row_u.get('prot_temp_on'), 0) == 1),
        'prot_temp_val': a_int_seguro(row_u.get('prot_temp_val'), 85),
        'prot_temp_accion': row_u.get('prot_temp_accion') or 'sleep',
        'prot_clima_on': bool(a_int_seguro(row_u.get('prot_clima_on'), 0) == 1),
        'prot_clima_val': a_int_seguro(row_u.get('prot_clima_val'), 38),
        'prot_clima_accion': row_u.get('prot_clima_accion') or 'sleep',
        'prot_net_on': bool(a_int_seguro(row_u.get('prot_net_on'), 0) == 1),
        'prot_net_rej_pct': a_float_seguro(row_u.get('prot_net_rej_pct'), 5.0),
        'prot_net_accion': row_u.get('prot_net_accion') or 'sleep',
        'prot_fan_on': bool(a_int_seguro(row_u.get('prot_fan_on'), 0) == 1),
        'prot_fan_accion': row_u.get('prot_fan_accion') or 'sleep',
        'prot_wakeup_on': bool(a_int_seguro(row_u.get('prot_wakeup_on'), 0) == 1),
        'prot_wakeup_min': a_int_seguro(row_u.get('prot_wakeup_min'), 30),
        'curt_activo': bool(a_int_seguro(row_u.get('curt_activo'), 0) == 1),
        'curt_inicio': row_u.get('curt_inicio') or '18:00',
        'curt_fin': row_u.get('curt_fin') or '22:00',
        'curt_accion': row_u.get('curt_accion') or 'profile|low',
        'curt_estado_actual': row_u.get('curt_estado_actual') or 'normal'
    }

    cur.execute("SELECT ip, modelo, worker1, farm_city, consumo_w, watchdog_activo, wd_cuarentena, wd_reinicios_seguidos, wd_motivo_fallo, prot_sleep_desde, prot_motivo FROM mineros_activos WHERE owner=%s", (usr_actual,))
    filas_m = sorted(cur.fetchall(), key=ordenar_ip_key)
    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE owner=%s", (usr_actual,))
    nombres_dict = {r['ip']: r['nombre'] for r in cur.fetchall()}

    granjas_map = {}
    mineros_disp = []
    en_cuarentena = []
    kw_flota_curt = 0.0
    for fm in filas_m:
        ip_m = fm['ip']
        clave_g = clave_granja_minero(ip_m, fm.get('farm_city'))
        granjas_map[clave_g] = granjas_map.get(clave_g, 0) + 1
        es_q = a_int_seguro(fm.get('wd_cuarentena'), 0) == 1
        es_psleep = bool(str(fm.get('prot_sleep_desde') or '').strip())
        aplica_curt = (
            wd['alcance'] == 'all'
            or (wd['alcance'] == 'farms' and clave_g in wd['granjas_sel'])
            or (wd['alcance'] == 'miners' and ip_m in wd['mineros_sel'])
        )
        if aplica_curt:
            kw_flota_curt += a_float_seguro(fm.get('consumo_w'), 0.0) / 1000.0
        item_m = {
            'ip': ip_m,
            'nombre': nombre_inteligente_minero(ip_m, nombres_dict, fm.get('worker1')),
            'modelo': fm.get('modelo') or 'Antminer',
            'granja': clave_g,
            'watchdog_activo': bool(a_int_seguro(fm.get('watchdog_activo'), 1) == 1),
            'cuarentena': es_q,
            'prot_sleep': es_psleep,
            'reinicios': a_int_seguro(fm.get('wd_reinicios_seguidos'), 0),
            'motivo': (fm.get('prot_motivo') if es_psleep else '') or (fm.get('wd_motivo_fallo') or '')
        }
        mineros_disp.append(item_m)
        if es_q or es_psleep:
            en_cuarentena.append(item_m)

    granjas_disp = [{'clave': k, 'total': v} for k, v in granjas_map.items()]

    horas_pico = _calcular_horas_rango(wd['curt_inicio'], wd['curt_fin'])
    factor_ahorro = 0.95 if wd['curt_accion'] == 'sleep' else 0.30
    kwh_dia_ahorrados = round(kw_flota_curt * horas_pico * factor_ahorro, 1)
    usd_dia_ahorrados = round(kwh_dia_ahorrados * tarifa_u, 2)
    usd_mes_ahorrados = round(usd_dia_ahorrados * 30.0, 2)

    fecha_30d = (datetime.utcnow() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        "SELECT COUNT(*) AS cnt FROM registro_alertas WHERE owner=%s AND tipo='HORARIO_PICO' AND fecha >= %s",
        (usr_actual, fecha_30d)
    )
    row_cnt = cur.fetchone() or {}
    ejecuciones_30d = a_int_seguro(row_cnt.get('cnt'), 0)

    ahorro_curt = {
        'horas_pico': horas_pico,
        'kw_objetivo': round(kw_flota_curt, 2),
        'tarifa_kwh': tarifa_u,
        'kwh_dia': kwh_dia_ahorrados,
        'kwh_mes': round(kwh_dia_ahorrados * 30.0, 0),
        'usd_dia': usd_dia_ahorrados,
        'usd_mes': usd_mes_ahorrados,
        'ejecuciones_30d': ejecuciones_30d,
        'usd_real_30d': round(usd_dia_ahorrados * ejecuciones_30d, 2)
    }

    cur.execute("SELECT * FROM registro_alertas WHERE owner=%s ORDER BY id DESC LIMIT 100", (usr_actual,))
    historial = cur.fetchall()
    return render_seguro(
        'alertas.html', active_page='alertas', cfg=cfg, wd=wd,
        ahorro_curt=ahorro_curt,
        granjas_disp=granjas_disp, mineros_disp=mineros_disp,
        en_cuarentena=en_cuarentena, historial=historial, msg=msg
    )

@panel_bp.route('/ajustes', methods=['GET', 'POST'])
@login_required
def ajustes():
    usr_actual = session.get('usuario', 'Admin')
    msg = None
    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    if request.method == 'POST':
        accion = request.form.get('accion')
        if accion == 'regenerar_key':
            nueva_k = generar_api_key()
            cur.execute("UPDATE usuarios SET api_key=%s WHERE LOWER(username)=LOWER(%s)", (nueva_k, usr_actual))
            msg = "Tu API Key ha sido regenerada con éxito."
        elif accion == 'guardar_red_agente':
            subnet = request.form.get('subnet', '192.168.0').strip()
            tarifa_raw = request.form.get('tarifa_kwh')
            miner_user = (request.form.get('miner_user') or 'root').strip()[:40] or 'root'
            miner_pass = (request.form.get('miner_pass') or '').strip()[:80]
            if tarifa_raw is not None and str(tarifa_raw).strip() != '':
                tarifa = a_float_seguro(tarifa_raw, 0.0)
                cur.execute(
                    "UPDATE usuarios SET subnet=%s, tarifa_kwh=%s, miner_user=%s, miner_pass=%s WHERE LOWER(username)=LOWER(%s)",
                    (subnet, tarifa, miner_user, miner_pass, usr_actual)
                )
            else:
                cur.execute(
                    "UPDATE usuarios SET subnet=%s, miner_user=%s, miner_pass=%s WHERE LOWER(username)=LOWER(%s)",
                    (subnet, miner_user, miner_pass, usr_actual)
                )
            msg = "Preferencias de red y credenciales de minero guardadas correctamente."
        elif accion == 'cambiar_username':
            nuevo_u = (request.form.get('nuevo_username') or '').strip()
            if usr_actual.lower() == 'admin':
                msg = "La cuenta principal Admin no puede cambiar de nombre."
            elif len(nuevo_u) < 3 or len(nuevo_u) > 30 or ' ' in nuevo_u:
                msg = "El usuario debe tener entre 3 y 30 caracteres sin espacios."
            elif nuevo_u == usr_actual:
                msg = "Tu nombre de usuario no tuvo cambios."
            else:
                cur.execute("SELECT id FROM usuarios WHERE LOWER(username)=LOWER(%s) AND LOWER(username) != LOWER(%s)", (nuevo_u, usr_actual))
                if cur.fetchone():
                    msg = "Ese nombre de usuario ya está en uso por otra cuenta."
                else:
                    cur.execute("UPDATE usuarios SET username=%s WHERE LOWER(username)=LOWER(%s)", (nuevo_u, usr_actual))
                    try:
                        cur.execute("UPDATE usuarios SET parent_owner=%s WHERE LOWER(parent_owner)=LOWER(%s) AND rol='tecnico'", (nuevo_u, usr_actual))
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
                            cur.execute(f"UPDATE {tbl} SET {col}=%s WHERE LOWER({col})=LOWER(%s)", (nuevo_u, usr_actual))
                        except Exception:
                            pass
                    session['usuario'] = nuevo_u
                    usr_actual = nuevo_u
                    msg = f"Nombre de usuario actualizado a '{nuevo_u}' correctamente."
        elif accion == 'cambiar_email':
            nuevo_em = (request.form.get('nuevo_email') or '').strip().lower()
            act_p = request.form.get('actual_pass') or ''
            cur.execute("SELECT password, email FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_actual,))
            row_em = cur.fetchone() or {}
            if not act_p or not verificar_password(row_em.get('password'), act_p):
                msg = "La contraseña actual no es correcta para cambiar tu correo."
            elif not re.match(r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$', nuevo_em) or len(nuevo_em) > 120:
                msg = "Ingresa un correo electrónico válido."
            elif es_email_desechable(nuevo_em):
                msg = "No se permiten correos temporales o desechables. Usa tu correo personal o de empresa."
            elif nuevo_em == str(row_em.get('email') or '').strip().lower():
                msg = "Tu correo electrónico no tuvo cambios."
            elif email_ya_registrado(cur, nuevo_em, excluir_username=usr_actual):
                msg = "Ese correo electrónico ya está registrado en otra cuenta."
            else:
                if email_transporte_activo():
                    cod_otp = f"{secrets.randbelow(900000) + 100000}"
                    exp_otp = (datetime.utcnow() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
                    cur.execute(
                        "UPDATE usuarios SET email=%s, email_verificado=0, email_token=%s, email_token_exp=%s WHERE LOWER(username)=LOWER(%s)",
                        (nuevo_em, cod_otp, exp_otp, usr_actual)
                    )
                    enviar_email_codigo_async(nuevo_em, cod_otp, usr_actual)
                    msg = f"Correo actualizado a '{nuevo_em}'. Te enviamos un código opcional de 6 dígitos para verificarlo."
                else:
                    cur.execute(
                        "UPDATE usuarios SET email=%s, email_verificado=1, email_token='', email_token_exp='' WHERE LOWER(username)=LOWER(%s)",
                        (nuevo_em, usr_actual)
                    )
                    msg = f"Correo de recuperación actualizado a '{nuevo_em}' correctamente."
        elif accion == 'cambiar_password':
            act_p = request.form.get('actual_pass') or ''
            p1 = request.form.get('nueva_pass', '')
            p2 = request.form.get('confirm_pass', '')
            cur.execute("SELECT password FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_actual,))
            row_pw = cur.fetchone() or {}
            if not act_p or not verificar_password(row_pw.get('password'), act_p):
                msg = "La contraseña actual no es correcta."
            elif len(p1) < 6:
                msg = "La contraseña debe tener al menos 6 caracteres."
            elif p1 == p2:
                cur.execute("UPDATE usuarios SET password=%s WHERE LOWER(username)=LOWER(%s)", (generate_password_hash(p1), usr_actual))
                try:
                    cur.execute("DELETE FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
                except Exception:
                    pass
                msg = "Contraseña actualizada y cifrada correctamente."
            else:
                msg = "Las contraseñas no coinciden."
        elif accion == 'guardar_telegram':
            tg_tok = (request.form.get('tg_token') or '').strip()
            tg_cid = (request.form.get('tg_chat_id') or '').strip()
            if tg_tok and not re.match(r'^\d{5,}:[A-Za-z0-9_-]{20,}$', tg_tok):
                msg = "Formato de Token de Telegram inválido."
            else:
                cur.execute("UPDATE usuarios SET tg_token=%s, tg_chat_id=%s WHERE LOWER(username)=LOWER(%s)", (tg_tok, tg_cid, usr_actual))
                msg = "Configuración de Telegram guardada correctamente."
        elif accion == 'probar_telegram':
            cur.execute("SELECT tg_token, tg_chat_id FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
            cfg_tg = cur.fetchone() or {}
            tok = cfg_tg.get('tg_token') or ''
            cid = cfg_tg.get('tg_chat_id') or ''
            if tok and cid:
                ok = enviar_telegram(tok, cid, f"🟢 <b>El Minero Gris — Prueba Exitosa</b>\n¡Bot de Telegram vinculado correctamente a la cuenta <b>{usr_actual}</b>!")
                msg = "Mensaje de prueba enviado con éxito a tu Telegram." if ok else "No se pudo enviar. Revisa el Token, Chat ID y asegúrate de haber pulsado 'Iniciar' en tu bot de Telegram."
            else:
                msg = "Primero debes ingresar y guardar tu Token y Chat ID de Telegram."

    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
    u_data = cur.fetchone() or {}
    if not u_data.get('api_key'):
        nueva_k = generar_api_key()
        cur.execute("UPDATE usuarios SET api_key=%s WHERE LOWER(username)=LOWER(%s)", (nueva_k, usr_actual))
        u_data['api_key'] = nueva_k

    totp_activo = bool(a_int_seguro(u_data.get('totp_activo'), 0) == 1)
    ahora_dt = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute(
        "SELECT id, dispositivo, ip, fecha_creacion, expira_en, token_hash, COALESCE(ubicacion, '') as ubicacion FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s) AND expira_en > %s ORDER BY id DESC",
        (usr_actual, ahora_dt)
    )
    dispositivos_db = cur.fetchall() or []

    token_actual = request.cookies.get('emg_trusted_device')
    hash_actual = hashlib.sha256(token_actual.encode('utf-8')).hexdigest() if token_actual else None
    lista_dispositivos = []
    for d in dispositivos_db:
        es_act = bool(hash_actual and d.get('token_hash') == hash_actual)
        disp_nom = d.get('dispositivo') or 'Navegador Web'

        info = desglosar_dispositivo_info(disp_nom)
        ico = info['icono']

        d_ip = d.get('ip') or ''
        d_loc = (d.get('ubicacion') or '').strip()
        if (not d_loc or len(d_loc) <= 3 or d_loc in ('Ubicación Desconocida', 'Ubicación no registrada')) and d_ip:
            d_loc_nueva = obtener_ubicacion_ip(d_ip, request if es_act else None)
            if d_loc_nueva and d_loc_nueva != 'Ubicación Desconocida':
                d_loc = d_loc_nueva
                try:
                    cur.execute("UPDATE dispositivos_confianza SET ubicacion=%s WHERE id=%s", (d_loc, d['id']))
                except Exception:
                    pass

        lista_dispositivos.append({
            'id': d['id'],
            'modelo': info['modelo'],
            'navegador': info['navegador'],
            'dispositivo': f"{info['modelo']} · {info['navegador']}",
            'icono': ico,
            'ip': d_ip or 'Desconocida',
            'ubicacion': d_loc or 'Ubicación no registrada',
            'fecha_creacion': d.get('fecha_creacion') or '',
            'expira_en': d.get('expira_en') or '',
            'es_actual': es_act
        })

    user_info = {
        'username': usr_actual, 'plan': u_data.get('plan', 'Gratis'),
        'api_key': u_data.get('api_key', ''), 'subnet': u_data.get('subnet') or '192.168.0',
        'tarifa_kwh': u_data.get('tarifa_kwh') or 0.0,
        'miner_user': u_data.get('miner_user') or 'root',
        'miner_pass': u_data.get('miner_pass') or '',
        'tg_token': u_data.get('tg_token') or '',
        'tg_chat_id': u_data.get('tg_chat_id') or '',
        'totp_activo': totp_activo,
        'dispositivos': lista_dispositivos
    }
    return render_seguro('ajustes.html', active_page='ajustes', user=user_info, msg=msg)

@panel_bp.route('/api/2fa/configurar', methods=['POST'])
@login_required
def api_2fa_configurar():
    usr_actual = session.get('usuario')
    secret = generar_totp_secret()
    session['temp_totp_secret'] = secret
    uri = f"otpauth://totp/ElMineroGris:{usr_actual}?secret={secret}&issuer=ElMineroGris"
    qr_b64 = generar_qr_base64(uri)
    return jsonify({"status": "ok", "secret": secret, "uri": uri, "qr_b64": qr_b64})

@panel_bp.route('/api/2fa/confirmar', methods=['POST'])
@login_required
def api_2fa_confirmar():
    usr_actual = session.get('usuario')
    data = request.get_json(silent=True) or {}
    codigo = str(data.get('codigo') or '').strip().replace(' ', '')
    secret = session.get('temp_totp_secret')
    if not secret:
        return jsonify({"status": "error", "msg": "Sesión de configuración 2FA expirada. Vuelve a iniciar el proceso."}), 400
    if not verificar_totp(secret, codigo):
        return jsonify({"status": "error", "msg": "Código 2FA incorrecto. Verifica que la hora de tu teléfono sea automática e intenta de nuevo."}), 400

    con = get_db(); cur = con.cursor()
    cur.execute("UPDATE usuarios SET totp_secret=%s, totp_activo=1 WHERE LOWER(username)=LOWER(%s)", (secret, usr_actual))
    session.pop('temp_totp_secret', None)
    notificar_alerta_seguridad("2FA Activado", f"El usuario {usr_actual} activó exitosamente 2FA en su cuenta.", _ip_cliente())
    return jsonify({"status": "ok", "msg": "¡Autenticación 2FA activada con éxito en tu cuenta!"})


@panel_bp.route('/api/panel/eliminar_mi_cuenta', methods=['POST'])
@login_required
def api_panel_eliminar_mi_cuenta():
    """Autogestión de eliminación permanente de cuenta desde el panel web."""
    if es_super_admin() or session.get('admin_real'):
        return jsonify({"ok": False, "msg": "La cuenta de administración está protegida."}), 403
    if str(session.get('rol') or 'owner').lower() == 'tecnico':
        return jsonify({"ok": False, "msg": "Las cuentas de Técnico deben eliminarse desde la cuenta principal."}), 403

    usr_actual = str(session.get('usuario') or '').strip()
    if not usr_actual or usr_actual.lower() == 'admin':
        return jsonify({"ok": False, "msg": "Operación no permitida."}), 403

    data = request.get_json(silent=True) or {}
    pwd = str(data.get('password') or '')
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT id, username, password FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_actual,))
    u = cur.fetchone()
    if not u or not pwd or not verificar_password(u.get('password'), pwd):
        return jsonify({"ok": False, "msg": "Contraseña actual incorrecta."}), 403

    eliminar_cuenta_completa(cur, u['username'])
    session.clear()
    resp = jsonify({"ok": True, "msg": "Tu cuenta y todos tus datos han sido eliminados permanentemente."})
    try:
        limpiar_cookie_dispositivo(resp)
    except Exception:
        pass
    return resp, 200

@panel_bp.route('/api/2fa/ver_clave', methods=['GET', 'POST'])
@login_required
def api_2fa_ver_clave():
    usr_actual = session.get('usuario')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT totp_secret, totp_activo FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
    row = cur.fetchone() or {}
    secret = (row.get('totp_secret') or '').strip()
    if not secret:
        return jsonify({"status": "error", "msg": "No hay clave 2FA activa configurada."}), 400
    uri = f"otpauth://totp/ElMineroGris:{usr_actual}?secret={secret}&issuer=ElMineroGris"
    qr_b64 = generar_qr_base64(uri)
    return jsonify({"status": "ok", "secret": secret, "uri": uri, "qr_b64": qr_b64})

@panel_bp.route('/api/2fa/desactivar', methods=['POST'])
@login_required
def api_2fa_desactivar():
    usr_actual = session.get('usuario')
    data = request.get_json(silent=True) or {}
    codigo = str(data.get('codigo') or '').strip().replace(' ', '')
    con = get_db(); cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT totp_secret, totp_activo FROM usuarios WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
    row = cur.fetchone()
    if not row or a_int_seguro(row.get('totp_activo'), 0) != 1:
        return jsonify({"status": "error", "msg": "El 2FA no está activo en esta cuenta."}), 400
    if not verificar_totp(row.get('totp_secret'), codigo):
        return jsonify({"status": "error", "msg": "Código 2FA incorrecto para desactivar."}), 400

    cur.execute("UPDATE usuarios SET totp_activo=0, totp_secret='' WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
    notificar_alerta_seguridad("2FA Desactivado", f"El usuario {usr_actual} desactivó la protección 2FA de su cuenta.", _ip_cliente())
    return jsonify({"status": "ok", "msg": "2FA desactivado correctamente."})

@panel_bp.route('/api/dispositivos/eliminar', methods=['POST'])
@login_required
def api_dispositivo_eliminar():
    usr_actual = session.get('usuario')
    data = request.get_json(silent=True) or {}
    disp_id = a_int_seguro(data.get('id'), 0)
    if disp_id <= 0:
        return jsonify({"status": "error", "msg": "ID de dispositivo no válido."}), 400

    con = get_db(); cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT token_hash, dispositivo FROM dispositivos_confianza WHERE id=%s AND LOWER(username)=LOWER(%s)", (disp_id, usr_actual))
    row = cur.fetchone()
    if not row:
        return jsonify({"status": "error", "msg": "Dispositivo no encontrado o ya eliminado."}), 404

    cur.execute("DELETE FROM dispositivos_confianza WHERE id=%s AND LOWER(username)=LOWER(%s)", (disp_id, usr_actual))
    resp = jsonify({"status": "ok", "msg": f"Dispositivo '{row.get('dispositivo')}' olvidado correctamente."})

    token_actual = request.cookies.get('emg_trusted_device')
    if token_actual:
        hash_act = hashlib.sha256(token_actual.encode('utf-8')).hexdigest()
        if hash_act == row.get('token_hash'):
            limpiar_cookie_dispositivo(resp)
    return resp

@panel_bp.route('/api/dispositivos/revocar_todos', methods=['POST'])
@login_required
def api_dispositivos_revocar_todos():
    usr_actual = session.get('usuario')
    con = get_db(); cur = con.cursor()
    cur.execute("DELETE FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s)", (usr_actual,))
    resp = jsonify({"status": "ok", "msg": "Todos los dispositivos de confianza fueron olvidados con éxito."})
    return limpiar_cookie_dispositivo(resp)

@panel_bp.route('/api/dispositivos/actualizar_actual', methods=['POST'])
@login_required
def api_dispositivos_actualizar_actual():
    token_actual = request.cookies.get('emg_trusted_device')
    if not token_actual:
        return jsonify({"status": "ok", "msg": "Sin cookie de dispositivo seguro."})

    data = request.get_json(silent=True) or {}
    hint = str(data.get('client_hint') or '').strip()
    if not hint:
        return jsonify({"status": "ok"})

    usr_actual = session.get('usuario')
    tok_hash = hashlib.sha256(token_actual.encode('utf-8')).hexdigest()
    ua = request.headers.get('User-Agent', '')
    disp_nuevo = parsear_dispositivo(ua, hint)
    info_nuevo = desglosar_dispositivo_info(disp_nuevo)
    ip_c = _ip_cliente()
    loc_c = obtener_ubicacion_ip(ip_c, request)

    try:
        usr_dueno = session.get('admin_real') or session.get('usuario_real') or usr_actual
        con = get_db(); con.autocommit = True; cur = con.cursor()
        cur.execute(
            """UPDATE dispositivos_confianza 
               SET dispositivo=%s, 
                   ubicacion=CASE WHEN (ubicacion IS NULL OR ubicacion='' OR ubicacion='Ubicación Desconocida' OR ubicacion='Ubicación no registrada') THEN %s ELSE ubicacion END 
               WHERE LOWER(username)=LOWER(%s) AND token_hash=%s""",
            (disp_nuevo, loc_c, usr_dueno, tok_hash)
        )
        return jsonify({
            "status": "ok",
            "dispositivo": disp_nuevo,
            "modelo": info_nuevo['modelo'],
            "navegador": info_nuevo['navegador'],
            "icono": info_nuevo['icono'],
            "ubicacion": loc_c
        })
    except Exception as e:
        return jsonify({"status": "error", "msg": str(e)}), 500

@panel_bp.route('/plan')
@panel_bp.route('/planes')
@login_required
def plan():
    if 'MinerGris-GooglePlay' in (request.headers.get('User-Agent') or ''):
        return redirect('/resumen')
    usr_actual = session.get('usuario', 'Admin')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        "SELECT username, rol, plan, saldo, pro_hasta, limite_mineros FROM usuarios WHERE LOWER(username)=LOWER(%s)",
        (usr_actual,)
    )
    u = cur.fetchone() or {}
    owner_real = str(u.get('username') or usr_actual).strip() or usr_actual
    session['plan'] = u.get('plan') or session.get('plan') or 'Gratis'
    session['saldo'] = round(a_float_seguro(u.get('saldo'), 0.0), 2)

    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (owner_real,))
    activos_dedup = deduplicar_mineros_activos(cur, owner_real, cur.fetchall(), limpiar_db=True)
    mineros_usados = len(activos_dedup)
    granjas_usadas_set = {str(r.get('farm_id') or '').strip() for r in activos_dedup if str(r.get('farm_id') or '').strip()}
    cur.execute("SELECT COUNT(*) AS cnt FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s)", (owner_real,))
    row_gs = cur.fetchone()
    cnt_g = len(granjas_usadas_set)
    cnt_gs = a_int_seguro(row_gs['cnt'] if row_gs else 0, 0)
    granjas_usadas = max(cnt_g, cnt_gs, 1 if mineros_usados > 0 else 0)

    _, limite_mineros_efectivo, dias_rest = evaluar_plan_usuario(cur, u)
    limite_mineros_efectivo = max(0, a_int_seguro(limite_mineros_efectivo, 3))
    pro_hasta = str(u.get('pro_hasta') or '').strip()

    es_prueba_u = False if dias_rest == 0 else es_prueba_pro_activa(u)
    if str(owner_real).strip().lower() == 'admin':
        granjas_max = 999
        plan_display = f'Admin ({limite_mineros_efectivo} ASICs)'
    elif es_prueba_u:
        granjas_max = 5
        plan_display = 'Prueba Pro'
    elif limite_mineros_efectivo <= 4:
        granjas_max = 1
        plan_display = 'Free'
    elif limite_mineros_efectivo <= 10:
        granjas_max = 2
        plan_display = 'Inicio'
    elif limite_mineros_efectivo <= 20:
        granjas_max = 5
        plan_display = 'Pro'
    else:
        granjas_max = 999
        plan_display = f'Personalizado ({limite_mineros_efectivo} ASICs)'

    return render_seguro(
        'plan.html', active_page='plan',
        current_plan=plan_display,
        es_prueba_pro=es_prueba_u,
        raw_plan=session['plan'],
        saldo=session['saldo'],
        mineros_usados=mineros_usados,
        limite_mineros_efectivo=limite_mineros_efectivo,
        granjas_usadas=granjas_usadas,
        granjas_max=granjas_max,
        pro_dias_restantes=dias_rest,
        pro_hasta=pro_hasta[:10] if pro_hasta else ''
    )

@panel_bp.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        cod_2fa = (request.form.get('codigo_2fa') or '').strip().replace(' ', '')
        pending_user = session.get('2fa_pending_user')
        if pending_user and cod_2fa:
            ip_2fa = _ip_cliente()
            if verificar_rate_limit(f"2fa:{ip_2fa}:{str(pending_user).lower()}", max_intentos=6, ventana_seg=300):
                notificar_alerta_seguridad("Fuerza Bruta 2FA Bloqueada", f"Múltiples códigos 2FA erróneos para: {pending_user}", ip_2fa)
                return render_seguro('login.html', error='Demasiados intentos 2FA fallidos. Espera 5 minutos.', mode='2fa'), 429
            con = get_db(); con.autocommit = True
            cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s)", (pending_user,))
            usr = cur.fetchone()
            if not usr or not verificar_totp(usr.get('totp_secret'), cod_2fa):
                notificar_alerta_seguridad("Fallo de Código 2FA", f"Código 2FA incorrecto para usuario: {pending_user}", _ip_cliente())
                return render_seguro('login.html', error='Código 2FA incorrecto o expirado. Intenta nuevamente.', mode='2fa')

            rec_pref = (request.form.get('recordar_dispositivo') == '1') or (session.get('recordar_dispositivo_pref') == '1')
            session.clear()
            session.permanent = True
            session['usuario'] = usr['username']
            session['plan'] = usr.get('plan', 'Gratis')
            session['saldo'] = usr.get('saldo', 0.0)
            session['last_seen_ts'] = time.time()
            session['admin_last_activity'] = time.time()

            resp = redirect('/resumen')
            if rec_pref:
                raw_token = secrets.token_hex(32)
                tok_hash = hashlib.sha256(raw_token.encode('utf-8')).hexdigest()
                session['trusted_device_hash'] = tok_hash
                session['trusted_cookie_refresh_ts'] = time.time()
                ahora_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                exp_dt = "2099-12-31 23:59:59"
                hint_c = (request.form.get('device_client_hint') or '').strip()
                ua_str = parsear_dispositivo(request.headers.get('User-Agent', ''), hint_c)
                ip_c = _ip_cliente()
                loc_c = obtener_ubicacion_ip(ip_c, request)
                cur.execute(
                    "INSERT INTO dispositivos_confianza (username, token_hash, dispositivo, ip, fecha_creacion, expira_en, ubicacion) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (usr['username'], tok_hash, ua_str, ip_c, ahora_str, exp_dt, loc_c)
                )
                fijar_cookie_dispositivo(resp, raw_token)
            elif request.cookies.get('emg_trusted_device'):
                limpiar_cookie_dispositivo(resp)
            return resp

        ip_c = _ip_cliente()
        if verificar_rate_limit(f"login:{ip_c}", max_intentos=8, ventana_seg=300):
            notificar_alerta_seguridad("Rate Limit Superado en Login", f"IP bloqueada temporalmente: {ip_c}", ip_c)
            return render_seguro('login.html', error='Demasiados intentos fallidos. Espera 5 minutos.', mode='login'), 429

        u = (request.form.get('username') or '').strip()
        p = request.form.get('password') or ''
        rec_disp = (request.form.get('recordar_dispositivo') == '1')

        if u and verificar_rate_limit(f"login_acc:{u.lower()}", max_intentos=5, ventana_seg=300):
            notificar_alerta_seguridad("Ataque de Fuerza Bruta a Cuenta", f"Múltiples intentos fallidos hacia la cuenta: {u}", ip_c)
            return render_seguro('login.html', error='Demasiados intentos hacia esta cuenta. Espera 5 minutos.', mode='login'), 429

        con = get_db(); con.autocommit = True
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) OR (email != '' AND LOWER(email)=LOWER(%s))", (u, u))
        usr = cur.fetchone()
        if usr and verificar_password(usr.get('password'), p):
            if a_int_seguro(usr.get('suspendido'), 0) == 1:
                return render_seguro('login.html', error='Tu cuenta se encuentra suspendida. Contacta soporte.', mode='login')

            ahora_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            if not es_hash_seguro(usr.get('password')):
                cur.execute("UPDATE usuarios SET password=%s, ultima_conexion=%s WHERE id=%s", (generate_password_hash(p), ahora_str, usr['id']))
            else:
                cur.execute("UPDATE usuarios SET ultima_conexion=%s WHERE id=%s", (ahora_str, usr['id']))

            disp_valido = False
            if a_int_seguro(usr.get('totp_activo'), 0) == 1 and usr.get('totp_secret'):
                disp_token = request.cookies.get('emg_trusted_device')
                if disp_token:
                    tok_hash = hashlib.sha256(disp_token.encode('utf-8')).hexdigest()
                    cur.execute(
                        "SELECT id FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s) AND token_hash=%s AND expira_en > %s LIMIT 1",
                        (usr['username'], tok_hash, ahora_str)
                    )
                    if cur.fetchone():
                        disp_valido = True

                if not disp_valido:
                    session.clear()
                    session['2fa_pending_user'] = usr['username']
                    if rec_disp:
                        session['recordar_dispositivo_pref'] = '1'
                    return render_seguro('login.html', mode='2fa')

            session.clear()
            session.permanent = True
            session['usuario'] = usr['username']
            session['plan'] = usr.get('plan', 'Gratis')
            session['saldo'] = usr.get('saldo', 0.0)
            session['last_seen_ts'] = time.time()
            session['admin_last_activity'] = time.time()

            resp = redirect('/resumen')
            if rec_disp:
                raw_token = secrets.token_hex(32)
                tok_hash = hashlib.sha256(raw_token.encode('utf-8')).hexdigest()
                session['trusted_device_hash'] = tok_hash
                session['trusted_cookie_refresh_ts'] = time.time()
                exp_dt = "2099-12-31 23:59:59"
                hint_c = (request.form.get('device_client_hint') or '').strip()
                ua_str = parsear_dispositivo(request.headers.get('User-Agent', ''), hint_c)
                loc_c = obtener_ubicacion_ip(ip_c, request)
                cur.execute(
                    "INSERT INTO dispositivos_confianza (username, token_hash, dispositivo, ip, fecha_creacion, expira_en, ubicacion) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (usr['username'], tok_hash, ua_str, ip_c, ahora_str, exp_dt, loc_c)
                )
                fijar_cookie_dispositivo(resp, raw_token)
            elif request.cookies.get('emg_trusted_device'):
                limpiar_cookie_dispositivo(resp)
            return resp

        if u.lower() in ('admin', 'administrator', 'root', 'soporte'):
            notificar_alerta_seguridad("Intento Fallido de Acceso Admin", f"Contraseña inválida intentada para usuario: {u}", ip_c)

        return render_seguro('login.html', error='Credenciales incorrectas', mode='login')
    if session.get('usuario'):
        return redirect('/resumen')
    return render_seguro('login.html', mode='login')

@panel_bp.route('/register', methods=['GET', 'POST'])
def register():
    if session.get('usuario'):
        return redirect('/resumen')

    if request.method == 'POST':
        if (request.form.get('b_website') or '').strip():
            notificar_alerta_seguridad("Bot detectado en registro", f"Trampa honeypot activada desde IP: {_ip_cliente()}", _ip_cliente())
            return render_seguro('login.html', error='Solicitud inválida.', mode='register'), 400

        if verificar_rate_limit(f"register:{_ip_cliente()}", max_intentos=5, ventana_seg=3600):
            return render_seguro('login.html', error='Demasiados registros recientes desde esta IP. Intenta más tarde.', mode='register'), 429

        u = (request.form.get('username') or '').strip()
        em = (request.form.get('email') or '').strip().lower()
        p = request.form.get('password') or ''
        if not u or not p or not em:
            return render_seguro('login.html', error='Completa usuario, correo electrónico y contraseña.', mode='register')
        if len(u) < 3 or len(u) > 30 or ' ' in u:
            return render_seguro('login.html', error='El usuario debe tener entre 3 y 30 caracteres sin espacios.', mode='register')
        RESERVADOS = {'admin', 'administrator', 'root', 'soporte', 'system', 'elminerogris', 'moderador', 'staff', 'owner', 'miner'}
        if u.lower() in RESERVADOS:
            return render_seguro('login.html', error='Nombre de usuario reservado o no permitido.', mode='register')
        if len(p) < 6:
            return render_seguro('login.html', error='La contraseña debe tener al menos 6 caracteres.', mode='register')
        if not re.match(r'^[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+$', em) or len(em) > 120:
            return render_seguro('login.html', error='Ingresa un correo electrónico válido.', mode='register')
        if es_email_desechable(em):
            return render_seguro('login.html', error='No se permiten correos temporales o desechables. Usa tu correo personal o de empresa.', mode='register')

        try:
            con = get_db(); con.autocommit = True
            cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("SELECT id FROM usuarios WHERE LOWER(username)=LOWER(%s)", (u,))
            if cur.fetchone():
                return render_seguro('login.html', error='El nombre de usuario ya está en uso.', mode='register')

            if email_ya_registrado(cur, em):
                return render_seguro('login.html', error='Este correo electrónico ya está registrado en otra cuenta.', mode='register')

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

            session.clear()
            session.permanent = True
            session['usuario'] = u
            session['plan'] = 'Prueba Pro'
            session['saldo'] = 0.0
            session['last_seen_ts'] = time.time()
            session['admin_last_activity'] = time.time()
            return redirect('/resumen?bienvenido=1')
        except Exception as e:
            print(f"Error al registrar usuario {u}: {e}", flush=True)
            return render_seguro('login.html', error='Ocurrió un error al crear la cuenta. Intenta de nuevo.', mode='register')
    return render_seguro('login.html', mode='register')

@panel_bp.route('/verificar_email', methods=['GET', 'POST'])
def verificar_email():
    pending_u = session.get('usuario') or session.get('pending_verify_user')
    if not pending_u:
        return redirect('/login')

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        "SELECT id, username, email, email_verificado, email_token, email_token_exp FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1",
        (pending_u,)
    )
    usr = cur.fetchone()
    if not usr:
        return redirect('/login')

    em_u = str(usr.get('email') or '').strip()
    if a_int_seguro(usr.get('email_verificado'), 1) == 1:
        return redirect('/ajustes' if request.args.get('next') == 'ajustes' else '/resumen')
    if not em_u:
        return redirect('/ajustes')

    em_mask = enmascarar_email(em_u)
    error_msg = None
    success_msg = None

    if request.method == 'POST':
        if verificar_rate_limit(f"verif_email_web:{usr['username'].lower()}", max_intentos=6, ventana_seg=600):
            error_msg = 'Demasiados intentos incorrectos. Espera 10 minutos o solicita un nuevo código.'
        else:
            cod_in = str(request.form.get('codigo') or '').strip()
            tok_db = str(usr.get('email_token') or '').strip()
            exp_db = str(usr.get('email_token_exp') or '').strip()
            ahora_s = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            if not re.match(r'^\d{6}$', cod_in):
                error_msg = 'Ingresa el código numérico de 6 dígitos.'
            elif not tok_db or not exp_db or ahora_s > exp_db:
                error_msg = 'El código expiró. Pulsa Reenviar código para recibir uno nuevo.'
            elif not secrets.compare_digest(cod_in, tok_db):
                error_msg = 'Código incorrecto. Revisa tu bandeja o la carpeta Spam.'
            else:
                cur.execute("UPDATE usuarios SET email_verificado=1, email_token='', email_token_exp='' WHERE id=%s", (usr['id'],))
                if not session.get('usuario'):
                    session['usuario'] = usr['username']
                    session.permanent = True
                return redirect('/ajustes' if request.args.get('next') == 'ajustes' else '/resumen')
    else:
        ahora_s = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
        tok_db = str(usr.get('email_token') or '').strip()
        exp_db = str(usr.get('email_token_exp') or '').strip()
        if not tok_db or not exp_db or ahora_s > exp_db:
            cod_new = f"{secrets.randbelow(900000) + 100000}"
            exp_new = (datetime.utcnow() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")
            cur.execute("UPDATE usuarios SET email_token=%s, email_token_exp=%s WHERE id=%s", (cod_new, exp_new, usr['id']))
            if email_transporte_activo():
                enviar_email_codigo_async(em_u, cod_new, usr['username'])
                success_msg = f"Enviamos un nuevo código de 6 dígitos a {em_mask}."

    return render_seguro(
        'verificar_email.html',
        username=usr['username'],
        email_masked=em_mask,
        error=error_msg,
        success=success_msg
    )

@panel_bp.route('/reenviar_codigo_email', methods=['POST'])
def reenviar_codigo_email():
    pending_u = session.get('pending_verify_user') or session.get('usuario')
    if not pending_u:
        return jsonify({"status": "error", "msg": "Sesión inválida o expirada."}), 401

    if verificar_rate_limit(f"resend_otp:{pending_u.lower()}", max_intentos=1, ventana_seg=60):
        return jsonify({"status": "error", "msg": "Espera 60 segundos antes de solicitar otro código."}), 429

    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s)", (pending_u,))
    usr = cur.fetchone()
    if not usr or not usr.get('email'):
        return jsonify({"status": "error", "msg": "No se encontró el correo del usuario."}), 400

    codigo_otp = f"{secrets.randbelow(900000) + 100000}"
    exp_otp = (datetime.utcnow() + timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:%S")

    cur.execute("UPDATE usuarios SET email_token=%s, email_token_exp=%s WHERE id=%s", (codigo_otp, exp_otp, usr['id']))
    ok_send = enviar_email_codigo(usr['email'], codigo_otp, usr['username'])
    if not ok_send:
        return jsonify({"status": "error", "msg": "No se pudo enviar el correo en este momento. Intenta en unos segundos."}), 502

    return jsonify({"status": "ok", "msg": f"Nuevo código enviado a {enmascarar_email(usr['email'])}"})

@panel_bp.route('/recuperar', methods=['GET', 'POST'])
def recuperar_password():
    if request.method == 'POST':
        if verificar_rate_limit(f"recuperar:{_ip_cliente()}", max_intentos=6, ventana_seg=600):
            return render_seguro('recuperar.html', paso='solicitar', error='Demasiados intentos. Espera 10 minutos.'), 429

        paso = (request.form.get('paso') or 'solicitar').strip()
        canal_req = (request.form.get('canal') or 'auto').strip().lower()
        u_in = (request.form.get('username') or '').strip()
        if not u_in:
            return render_seguro('recuperar.html', paso='solicitar', error='Ingresa tu usuario o correo electrónico.')

        con = get_db(); con.autocommit = True
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT id, username, email, email_verificado, tg_token, tg_chat_id FROM usuarios WHERE LOWER(username)=LOWER(%s) OR (email != '' AND LOWER(email)=LOWER(%s))", (u_in, u_in))
        usr = cur.fetchone()

        if paso == 'solicitar':
            if not usr:
                return render_seguro(
                    'recuperar.html', paso='solicitar',
                    error='No encontramos ninguna cuenta con ese usuario o correo electrónico.'
                )
            em_u = str(usr.get('email') or '').strip()
            em_verif = bool(a_int_seguro(usr.get('email_verificado'), 1) == 1)
            em_ok = bool(em_u and em_verif and email_transporte_activo())
            tg_ok = bool(usr.get('tg_token') and usr.get('tg_chat_id'))

            canal_use = None
            if canal_req == 'email' and em_ok:
                canal_use = 'email'
            elif canal_req == 'telegram' and tg_ok:
                canal_use = 'telegram'
            else:
                if ('@' in u_in and em_ok) or (em_ok and not tg_ok):
                    canal_use = 'email'
                elif tg_ok:
                    canal_use = 'telegram'
                elif em_ok:
                    canal_use = 'email'

            if not canal_use:
                err_msg = (
                    'Tu correo aún no fue verificado y no tienes Telegram vinculado. Contacta a soporte@elminerogris.com.'
                    if (em_u and not em_verif and not tg_ok) else
                    'No encontramos un correo verificado ni Telegram vinculado en esta cuenta. Contacta a soporte@elminerogris.com.'
                )
                return render_seguro('recuperar.html', paso='solicitar', error=err_msg)

            codigo = f"{secrets.randbelow(900000) + 100000}"
            clave_u = usr['username'].lower()
            if canal_use == 'email':
                ok = enviar_email_recuperacion(em_u, codigo, usr['username'])
                if not ok:
                    return render_seguro('recuperar.html', paso='solicitar', error='No se pudo enviar el código a tu correo. Intenta más tarde o usa Telegram.')
                with _rate_lock:
                    _reset_codes[clave_u] = {"code": codigo, "exp": time.time() + 600, "attempts": 0, "canal": "email"}
                destino_m = enmascarar_email(em_u)
                return render_seguro(
                    'recuperar.html', paso='verificar', username=usr['username'],
                    canal_envio='email', destino_mask=destino_m,
                    success=f'Código de 6 dígitos enviado a tu correo ({destino_m}). Ingrésalo abajo junto con tu nueva contraseña.'
                )
            else:
                ok = enviar_telegram(
                    usr['tg_token'], usr['tg_chat_id'],
                    f"🔑 <b>El Minero Gris — Código de Recuperación</b>\nUsuario: <b>{usr['username']}</b>\nCódigo: <code>{codigo}</code>\nVálido por 10 minutos."
                )
                if not ok:
                    return render_seguro('recuperar.html', paso='solicitar', error='No se pudo enviar el código a tu Telegram. Verifica tu bot o contacta soporte.')
                with _rate_lock:
                    _reset_codes[clave_u] = {"code": codigo, "exp": time.time() + 600, "attempts": 0, "canal": "telegram"}
                return render_seguro(
                    'recuperar.html', paso='verificar', username=usr['username'],
                    canal_envio='telegram', destino_mask='Telegram',
                    success='Código enviado a tu Telegram. Ingrésalo abajo junto con tu nueva contraseña.'
                )

        elif paso == 'verificar':
            codigo_in = (request.form.get('codigo') or '').strip()
            p1 = request.form.get('nueva_pass') or ''
            p2 = request.form.get('confirm_pass') or ''
            if not usr:
                return render_seguro('recuperar.html', paso='solicitar', error='Usuario no encontrado.')
            if len(p1) < 6 or p1 != p2:
                return render_seguro('recuperar.html', paso='verificar', username=usr['username'], error='Las contraseñas no coinciden o tienen menos de 6 caracteres.')

            clave_u = usr['username'].lower()
            with _rate_lock:
                rec = _reset_codes.get(clave_u)
                if not rec or time.time() > rec['exp']:
                    _reset_codes.pop(clave_u, None)
                    return render_seguro('recuperar.html', paso='solicitar', error='El código expiró. Solicita uno nuevo.')
                rec['attempts'] += 1
                if rec['attempts'] > 5:
                    _reset_codes.pop(clave_u, None)
                    return render_seguro('recuperar.html', paso='solicitar', error='Demasiados intentos incorrectos. Solicita un código nuevo.')
                if not secrets.compare_digest(rec['code'], codigo_in):
                    ch_lbl = 'tu correo' if rec.get('canal') == 'email' else 'tu Telegram'
                    return render_seguro('recuperar.html', paso='verificar', username=usr['username'], canal_envio=rec.get('canal', 'telegram'), error=f'Código incorrecto. Revisa {ch_lbl}.')
                _reset_codes.pop(clave_u, None)

            cur.execute("UPDATE usuarios SET password=%s WHERE id=%s", (generate_password_hash(p1), usr['id']))
            return render_seguro('login.html', success='Contraseña actualizada correctamente. Ya puedes iniciar sesión.', mode='login')

    return render_seguro('recuperar.html', paso='solicitar')

@panel_bp.route('/logout')
def logout():
    disp_token = request.cookies.get('emg_trusted_device')
    tok_h = session.get('trusted_device_hash')
    if disp_token:
        tok_h = hashlib.sha256(disp_token.encode('utf-8')).hexdigest()

    if tok_h:
        try:
            con = get_db(); con.autocommit = True; cur = con.cursor()
            cur.execute("DELETE FROM dispositivos_confianza WHERE token_hash=%s", (tok_h,))
        except Exception:
            pass

    session.clear()

    resp = redirect('/login')
    return limpiar_cookie_dispositivo(resp, limpiar_sesion=True)

@panel_bp.route('/guardar_nombre', methods=['POST'])
@login_required
def guardar_nombre():
    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    ip = str(data.get('ip') or request.form.get('ip') or '').strip()
    raw_nombre = data.get('nombre') if 'nombre' in data else request.form.get('nombre')
    nombre = sanitizar_nombre_minero(raw_nombre, ip_defecto=ip) if raw_nombre is not None else ''
    if ip and nombre:
        con = get_db(); con.autocommit = True; cur = con.cursor()
        cur.execute("INSERT INTO nombres_mineros (owner, ip, nombre) VALUES (%s, %s, %s) ON CONFLICT (owner, ip) DO UPDATE SET nombre=EXCLUDED.nombre", (usr_actual, ip, nombre))
    if request.is_json or request.headers.get('X-Requested-With') == 'XMLHttpRequest' or 'application/json' in request.headers.get('Accept', ''):
        return jsonify({"status": "ok", "ip": ip, "nombre": nombre})
    return redirect(f'/minero/{ip}')

@panel_bp.route('/cmd_bulk', methods=['POST'])
@login_required
def cmd_bulk():
    if not _validar_origen_csrf():
        return jsonify({"status": "error", "msg": "Origen no permitido (CSRF)"}), 403
    usr_actual = session.get('usuario', 'Admin')
    con = get_db(); con.autocommit = True; cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_actual,))
    u_row_bulk = cur.fetchone() or {}
    es_pro_bulk, _, _dias_bulk = evaluar_plan_usuario(cur, u_row_bulk)
    if _dias_bulk == 0:
        es_pro_bulk = False

    data = request.get_json(silent=True) or {}
    accion = data.get('accion')
    ips = data.get('ips', [])
    ordenes_custom = data.get('ordenes_custom', [])

    total_objetivos = len(ordenes_custom) if ordenes_custom else len(ips)
    if total_objetivos > 1 and not es_pro_bulk and not es_super_admin():
        return jsonify({"status": "error", "requiere_pro": True, "msg": "Las Acciones Masivas requieren Prueba Pro o Plan Pro (20 ASICs)."}), 403

    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    aplicados = 0
    omitidos_offline = 0
    if ordenes_custom:
        for item in ordenes_custom:
            ip_it = str(item.get('ip') or '').strip()
            cmd_it = str(item.get('comando') or '').strip()
            if not ip_it or not cmd_it:
                continue
            cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip_it))
            m_it = cur.fetchone()
            if not m_it or not asic_esta_online(m_it):
                omitidos_offline += 1
                continue
            if cmd_it.startswith('guardar_pools|'):
                ps_it = cmd_it.split('|')
                if len(ps_it) >= 10:
                    try:
                        cur.execute(
                            "UPDATE mineros_activos SET pool1=%s, worker1=%s, pass1=%s, pool2=%s, worker2=%s, pass2=%s, pool3=%s, worker3=%s, pass3=%s WHERE LOWER(owner)=LOWER(%s) AND ip=%s",
                            (ps_it[1], ps_it[2], ps_it[3], ps_it[4], ps_it[5], ps_it[6], ps_it[7], ps_it[8], ps_it[9], usr_actual, ip_it)
                        )
                    except Exception:
                        pass
            despachar_comando(cur, usr_actual, ip_it, cmd_it, ahora)
            aplicados += 1
        if aplicados == 0:
            return jsonify({
                "status": "error", "ok": False, "offline": True,
                "msg": "Todos los ASICs seleccionados están desconectados. Enciéndelos o revisa el cable Ethernet antes de aplicar cambios."
            }), 409
        msg_oc = f"Aplicado a {aplicados} ASIC(s) en línea."
        if omitidos_offline > 0:
            msg_oc += f" Se omitieron {omitidos_offline} desconectado(s)."
        return jsonify({"status": "ok", "ok": True, "procesados": aplicados, "omitidos_offline": omitidos_offline, "msg": msg_oc})
    elif accion and ips:
        es_eliminar = (str(accion).strip().lower() == 'eliminar')
        for ip in ips:
            ip_c = str(ip or '').strip()
            if not ip_c:
                continue
            if es_eliminar:
                cur.execute("SELECT farm_id, mac FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_c))
                filas_ex = cur.fetchall() or []
                for fp in filas_ex:
                    _marcar_minero_excluido_panel(cur, usr_actual, ip_c, fp.get('farm_id') or '', fp.get('mac') or '')
                if not filas_ex:
                    _marcar_minero_excluido_panel(cur, usr_actual, ip_c, '', '')
                cur.execute("DELETE FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip_c))
                if cur.rowcount > 0:
                    aplicados += 1
                continue
            cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip_c))
            m_it = cur.fetchone()
            if not m_it or not asic_esta_online(m_it):
                omitidos_offline += 1
                continue
            despachar_comando(cur, usr_actual, ip_c, accion, ahora)
            aplicados += 1
        if aplicados == 0 and not es_eliminar:
            return jsonify({
                "status": "error", "ok": False, "offline": True,
                "msg": "Todos los ASICs seleccionados están desconectados. Enciéndelos o revisa el cable Ethernet antes de enviar comandos."
            }), 409
        msg_bulk = f"Se quitaron {aplicados} ASIC(s) del panel." if es_eliminar else f"Orden '{accion}' enviada a {aplicados} ASIC(s) en línea."
        if omitidos_offline > 0:
            msg_bulk += f" Se omitieron {omitidos_offline} desconectado(s)."
        return jsonify({"status": "ok", "ok": True, "procesados": aplicados, "omitidos_offline": omitidos_offline, "msg": msg_bulk})
    return jsonify({"status": "ok", "ok": True})

@panel_bp.route('/api/minero/<ip>/credenciales', methods=['POST'])
@login_required
def api_minero_credenciales(ip):
    if not _validar_origen_csrf():
        return jsonify({"ok": False, "msg": "Origen no permitido (CSRF)"}), 403

    usr_actual = session.get('usuario', 'Admin')
    data = request.get_json(silent=True) or {}
    nuevo_user = str(data.get('usuario') or data.get('miner_user') or 'root').strip()[:40] or 'root'
    nuevo_pass = str(data.get('password') if data.get('password') is not None else (data.get('miner_pass') or '')).strip()[:80]
    if not nuevo_pass:
        return jsonify({"ok": False, "msg": "Escribe la contraseña actual del ASIC."}), 400

    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    from rutas_agente import _asegurar_columnas_cred_asic, _verificar_acceso_http_asic, _guardar_credenciales_asic
    _asegurar_columnas_cred_asic(cur)

    cur.execute(
        "SELECT owner, agent_id, farm_id, marca, modelo FROM mineros_activos WHERE owner=%s AND ip=%s ORDER BY ultima_act DESC LIMIT 1",
        (usr_actual, ip)
    )
    m = cur.fetchone()
    if not m:
        return jsonify({"ok": False, "msg": "Minero no autorizado"}), 403

    owner_m = str(m.get('owner') or usr_actual)
    ag_id = str(m.get('agent_id') or 'default').strip() or 'default'
    f_id = str(m.get('farm_id') or ag_id).strip()

    cur.execute("SELECT miner_user, miner_pass FROM usuarios WHERE username=%s", (owner_m,))
    u_cfg = cur.fetchone() or {}
    saved_u = str(u_cfg.get('miner_user') or 'root').strip() or 'root'
    saved_p = str(u_cfg.get('miner_pass') or '').strip()

    verif = _verificar_acceso_http_asic(
        owner_m, ip, ag_id, f_id,
        saved_user=saved_u, saved_pass=saved_p,
        custom_user=nuevo_user, custom_pass=nuevo_pass,
        marca=m.get('marca') or '', strict_manual=True
    )
    if not verif.get("ok"):
        if verif.get("agent_offline"):
            return jsonify({"ok": False, "agent_offline": True, "msg": "El agente de esta granja debe estar en línea para verificar la contraseña."}), 503
        return jsonify({"ok": False, "auth_error": True, "msg": verif.get("msg") or f"Contraseña incorrecta para {ip}."}), 401

    _guardar_credenciales_asic(cur, owner_m, ip, nuevo_user, nuevo_pass, farm_id=f_id, agent_id=ag_id)
    if (nuevo_user, nuevo_pass) != ('root', 'root') or not saved_p:
        try:
            cur.execute("UPDATE usuarios SET miner_user=%s, miner_pass=%s WHERE username=%s", (nuevo_user, nuevo_pass, owner_m))
        except Exception:
            pass

    cred_calc = determinar_credenciales_defecto(m.get('marca', ''), m.get('modelo', ''))
    es_custom = (nuevo_user, nuevo_pass) != (cred_calc['user'], cred_calc['pass'])
    return jsonify({
        "ok": True,
        "cred_user": nuevo_user,
        "cred_pass": nuevo_pass,
        "cred_custom": es_custom,
        "msg": f"Contraseña verificada y actualizada para {ip}."
    }), 200


@panel_bp.route('/cmd/<ip>/<accion>', methods=['GET', 'POST'])
@login_required
def comando_minero(ip, accion):
    if not _validar_origen_csrf():
        return jsonify({"status": "error", "msg": "Origen no permitido (CSRF)"}), 403
    if request.method == 'GET':
        sec_dest = (request.headers.get('Sec-Fetch-Dest') or '').strip().lower()
        if sec_dest in ('image', 'iframe', 'frame', 'object', 'embed', 'script', 'style'):
            return jsonify({"status": "error", "msg": "Destino no permitido (CSRF)"}), 403

    usr_actual = session.get('usuario', 'Admin')

    con = get_db(); con.autocommit = True; cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    if ip == 'all':
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
        filas_all = cur.fetchall() or []
        if not filas_all:
            return jsonify({"status": "error", "ok": False, "msg": "Minero no autorizado"}), 403
        filas_online = [f for f in filas_all if asic_esta_online(f)]
        if not filas_online and accion != 'scan':
            return jsonify({
                "status": "error", "ok": False, "offline": True,
                "msg": "No hay ASICs en línea en este momento para recibir la orden."
            }), 409
        online_ips = [f['ip'] for f in filas_online]
    else:
        cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip))
        m_target = cur.fetchone()
        if not m_target:
            return jsonify({"status": "error", "ok": False, "msg": "Minero no autorizado"}), 403
        if not asic_esta_online(m_target):
            return jsonify({
                "status": "error", "ok": False, "offline": True,
                "msg": f"El ASIC {ip} está desconectado. Enciéndelo o revisa su cable Ethernet antes de cambiar pools, red o enviar comandos."
            }), 409
        online_ips = [ip]

    cmd_str = ""
    if accion in ['restart', 'reset', 'sleep', 'normal', 'blink', 'blink_off', 'scan', 'get_log', 'clog', 'hlog', 'dlog'] or accion.startswith('profile_'):
        cmd_str = accion.replace('_', '|') if accion.startswith('profile_') else accion
        if accion == 'sleep':
            ahora_sl = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            try:
                if ip == 'all':
                    cur.execute("UPDATE mineros_activos SET prot_sleep_desde=%s, prot_motivo='sleep', estado='sleep' WHERE owner=%s", (ahora_sl, usr_actual))
                else:
                    cur.execute("UPDATE mineros_activos SET prot_sleep_desde=%s, prot_motivo='sleep', estado='sleep' WHERE owner=%s AND ip=%s", (ahora_sl, usr_actual, ip))
            except Exception:
                pass
        elif accion == 'normal':
            try:
                if ip == 'all':
                    cur.execute("UPDATE mineros_activos SET prot_sleep_desde='', prot_motivo='', estado='online' WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
                else:
                    cur.execute("UPDATE mineros_activos SET prot_sleep_desde='', prot_motivo='', estado='online' WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip))
            except Exception:
                pass
        elif accion == 'reset':
            # Al formatear un ASIC con IP fija vuelve a DHCP y libera su IP anterior inmediatamente.
            try:
                if ip == 'all':
                    cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
                    cur.execute("UPDATE mineros_activos SET estado='offline', net_proto='DHCP', ultima_act='' WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
                else:
                    cur.execute("DELETE FROM mineros_descubiertos WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip))
                    cur.execute("UPDATE mineros_activos SET estado='offline', net_proto='DHCP', ultima_act='' WHERE LOWER(owner)=LOWER(%s) AND ip=%s", (usr_actual, ip))
            except Exception:
                pass
    elif accion == 'set_network':
        host = str(request.args.get('host', 'Antminer')).replace('|', '').strip()
        proto = str(request.args.get('proto', '2')).replace('|', '').strip()
        nip = str(request.args.get('nip', ip)).replace('|', '').strip()
        mask = str(request.args.get('mask', '255.255.255.0')).replace('|', '').strip()
        gw = str(request.args.get('gw', '192.168.0.1')).replace('|', '').strip()
        dns = str(request.args.get('dns', '8.8.8.8')).replace('|', '').strip()
        farm_cmd = str(request.args.get('farm', '')).strip()
        agent_cmd = str(request.args.get('agent', '')).strip()
        cmd_str = f"set_network|{host}|{proto}|{nip}|{mask}|{gw}|{dns}"
        try:
            if farm_cmd and agent_cmd and agent_cmd != 'default':
                cur.execute("""
                    UPDATE mineros_activos
                    SET hostname=%s, net_proto=%s, netmask=%s, gateway=%s, dns=%s
                    WHERE owner=%s AND ip=%s AND farm_id=%s AND agent_id=%s
                """, (host, 'DHCP' if proto == '1' else 'Static', mask, gw, dns, usr_actual, ip, farm_cmd, agent_cmd))
            elif farm_cmd:
                cur.execute("""
                    UPDATE mineros_activos
                    SET hostname=%s, net_proto=%s, netmask=%s, gateway=%s, dns=%s
                    WHERE owner=%s AND ip=%s AND farm_id=%s
                """, (host, 'DHCP' if proto == '1' else 'Static', mask, gw, dns, usr_actual, ip, farm_cmd))
            elif agent_cmd and agent_cmd != 'default':
                cur.execute("""
                    UPDATE mineros_activos
                    SET hostname=%s, net_proto=%s, netmask=%s, gateway=%s, dns=%s
                    WHERE owner=%s AND ip=%s AND agent_id=%s
                """, (host, 'DHCP' if proto == '1' else 'Static', mask, gw, dns, usr_actual, ip, agent_cmd))
            else:
                cur.execute("""
                    UPDATE mineros_activos
                    SET hostname=%s, net_proto=%s, netmask=%s, gateway=%s, dns=%s
                    WHERE owner=%s AND ip=%s
                """, (host, 'DHCP' if proto == '1' else 'Static', mask, gw, dns, usr_actual, ip))
            if nip and nip != ip:
                try:
                    cur.execute("SELECT mac, serial FROM mineros_activos WHERE owner=%s AND ip=%s LIMIT 1", (usr_actual, ip))
                    m_cur_sn = cur.fetchone()
                    if m_cur_sn:
                        mc_act = normalizar_mac(m_cur_sn.get('mac') if isinstance(m_cur_sn, dict) else m_cur_sn[0])
                        if mc_act:
                            cur.execute("DELETE FROM mineros_activos WHERE owner=%s AND ip=%s AND UPPER(REPLACE(mac, ':', ''))=%s", (usr_actual, nip, mc_act))
                            cur.execute("DELETE FROM mineros_descubiertos WHERE owner=%s AND ip=%s AND UPPER(REPLACE(mac, ':', ''))=%s", (usr_actual, nip, mc_act))
                except Exception:
                    pass
                cur.execute("SELECT nombre FROM nombres_mineros WHERE owner=%s AND ip=%s", (usr_actual, ip))
                n_row = cur.fetchone()
                if n_row:
                    nom_prev = n_row.get('nombre') if isinstance(n_row, dict) else n_row[0]
                    if nom_prev:
                        cur.execute("""
                            INSERT INTO nombres_mineros (owner, ip, nombre, farm_id) VALUES (%s, %s, %s, %s)
                            ON CONFLICT (owner, ip) DO UPDATE SET nombre=EXCLUDED.nombre, farm_id=EXCLUDED.farm_id
                        """, (usr_actual, nip, nom_prev, farm_cmd))
        except Exception:
            pass
    elif accion == 'guardar_pools':
        u1 = str(request.args.get('u1', '')).replace('|', '').strip()
        w1 = str(request.args.get('w1', '')).replace('|', '').strip()
        p1 = str(request.args.get('p1', '123')).replace('|', '').strip()
        u2 = str(request.args.get('u2', '')).replace('|', '').strip()
        w2 = str(request.args.get('w2', '')).replace('|', '').strip()
        p2 = str(request.args.get('p2', '123')).replace('|', '').strip()
        u3 = str(request.args.get('u3', '')).replace('|', '').strip()
        w3 = str(request.args.get('w3', '')).replace('|', '').strip()
        p3 = str(request.args.get('p3', '123')).replace('|', '').strip()
        cmd_str = f"guardar_pools|{u1}|{w1}|{p1}|{u2}|{w2}|{p2}|{u3}|{w3}|{p3}"
        if u1:
            try:
                if ip == 'all':
                    cur.execute(
                        "UPDATE mineros_activos SET pool1=%s, worker1=%s, pass1=%s, pool2=%s, worker2=%s, pass2=%s, pool3=%s, worker3=%s, pass3=%s WHERE owner=%s",
                        (u1, w1, p1, u2, w2, p2, u3, w3, p3, usr_actual)
                    )
                else:
                    cur.execute(
                        "UPDATE mineros_activos SET pool1=%s, worker1=%s, pass1=%s, pool2=%s, worker2=%s, pass2=%s, pool3=%s, worker3=%s, pass3=%s WHERE owner=%s AND ip=%s",
                        (u1, w1, p1, u2, w2, p2, u3, w3, p3, usr_actual, ip)
                    )
            except Exception:
                pass

    if cmd_str:
        if ip == 'all':
            for m_ip in online_ips:
                despachar_comando(cur, usr_actual, m_ip, cmd_str)
            return jsonify({"status": "ok", "ok": True, "procesados": len(online_ips), "msg": f"Orden enviada a {len(online_ips)} ASIC(s) en línea."})
        else:
            agent_cmd = str(request.args.get('agent', '')).strip()
            despachar_comando(cur, usr_actual, ip, cmd_str, agent_id=agent_cmd if (agent_cmd and agent_cmd != 'default') else None)
    return jsonify({"status": "ok", "ok": True, "msg": "Orden enviada al ASIC."})

@panel_bp.route('/exportar_csv')
@login_required
def exportar_csv():
    usr_actual = session.get('usuario', 'Admin')
    con = get_db(); cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_actual,))
    u_csv = cur.fetchone() or {}
    es_pro_csv, _, _dias_csv = evaluar_plan_usuario(cur, u_csv)
    if (not es_pro_csv or _dias_csv == 0) and not es_super_admin():
        return redirect('/plan')

    cur.execute("SELECT ip, modelo, algoritmo, moneda, hashrate, temp_max, consumo_w, estado, ultima_act FROM mineros_activos WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
    filas = sorted(cur.fetchall(), key=ordenar_ip_key)
    output = io.StringIO(); writer = csv.writer(output)
    writer.writerow(['IP', 'Modelo', 'Algoritmo', 'Moneda', 'Hashrate', 'Temp Max (C)', 'Consumo (W)', 'Estado'])
    for f in filas:
        online = calcular_segundos_desconectado(f.get('ultima_act')) < 300
        hr_f = a_float_seguro(f.get('hashrate'), 0.0) if online else 0.0
        temp_f = a_int_seguro(f.get('temp_max'), 0) if online else 0
        cons_f = round(a_float_seguro(f.get('consumo_w'), 0.0), 0) if (online and hr_f > 0) else 0
        estado_f = (f.get('estado') or 'En línea') if online else 'Sin conexión'
        writer.writerow([f['ip'], f['modelo'], f.get('algoritmo', 'SHA-256'), f.get('moneda', 'BTC'), hr_f, temp_f, cons_f, estado_f])
    return Response(output.getvalue(), mimetype="text/csv", headers={"Content-Disposition":"attachment;filename=Reporte_El_Minero_Gris.csv"})

@panel_bp.route('/exportar_reporte_mensual')
@login_required
def exportar_reporte_mensual():
    usr_actual = session.get('usuario', 'Admin')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_actual,))
    u_row = cur.fetchone() or {}
    es_pro_rep, _, _dias_rep = evaluar_plan_usuario(cur, u_row)
    if (not es_pro_rep or _dias_rep == 0) and not es_super_admin():
        return redirect('/plan')
    tarifa = max(0.0, a_float_seguro(u_row.get('tarifa_kwh'), 0.0))
    comision_pool = min(100.0, max(0.0, a_float_seguro(u_row.get('comision_pool'), 0.0)))

    cur.execute("SELECT DISTINCT ON (ip) * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ip, ultima_act DESC", (usr_actual,))
    filas = sorted(cur.fetchall(), key=ordenar_ip_key)
    cur.execute("SELECT ip, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
    nombres_dict = {r['ip']: r['nombre'] for r in cur.fetchall()}

    datos_red = obtener_datos_red()
    output = io.StringIO()
    output.write('\ufeff')
    writer = csv.writer(output)
    writer.writerow([
        'IP', 'Nombre', 'Modelo', 'Estado', 'Hashrate', 'Unidad',
        'Consumo (kW)', 'kWh/Mes Est.', f'Costo Luz/Mes (USD @ {tarifa}/kWh)',
        'Ingreso BTC/Mes Est. (USD)', 'Ganancia Neta/Mes Est. (USD)'
    ])

    tot_kw = 0.0
    tot_kwh_mes = 0.0
    tot_costo_mes = 0.0
    tot_ing_mes = 0.0
    tot_neto_mes = 0.0

    for m in filas:
        ip = m['ip']
        nom = nombre_inteligente_minero(ip, nombres_dict, m.get('worker1'))
        mod = m.get('modelo') or 'Antminer'
        algo = m.get('algoritmo') or 'SHA-256'
        unid = m.get('unidad') or 'TH/s'
        online = calcular_segundos_desconectado(m.get('ultima_act')) < 300
        hr = a_float_seguro(m.get('hashrate'), 0.0) if online else 0.0
        esta_minando = online and hr > 0
        cons_w = a_float_seguro(m.get('consumo_w'), 0.0) if esta_minando else 0.0
        kw = round(cons_w / 1000.0, 2)
        kwh_mes = round(kw * 24.0 * 30.0, 1)

        es_btc = (unid == 'TH/s' and algo == 'SHA-256')
        if esta_minando and es_btc and datos_red['dificultad_t'] > 0:
            _, ing_dia, _, _ = _calcular_rentabilidad_btc_dia(hr, kw * 1000.0, datos_red, tarifa, comision_pool)
            costo_mes = round(kwh_mes * tarifa, 2)
            ing_mes = round(ing_dia * 30.0, 2)
            neto_mes = round(ing_mes - costo_mes, 2)
        elif esta_minando:
            costo_mes = round(kwh_mes * tarifa, 2)
            ing_mes = 0.0
            neto_mes = 0.0
        else:
            costo_mes = 0.0
            ing_mes = 0.0
            neto_mes = 0.0

        tot_kw += kw
        tot_kwh_mes += kwh_mes
        tot_costo_mes += costo_mes
        tot_ing_mes += ing_mes
        tot_neto_mes += neto_mes

        writer.writerow([
            ip, nom, mod, 'En linea' if online else 'Offline',
            hr, unid, kw, kwh_mes, costo_mes, ing_mes, neto_mes
        ])

    writer.writerow([])
    writer.writerow([
        'TOTALES', f'{len(filas)} equipos', '', '', '', '',
        round(tot_kw, 2), round(tot_kwh_mes, 1), round(tot_costo_mes, 2),
        round(tot_ing_mes, 2), round(tot_neto_mes, 2)
    ])

    mes_str = datetime.utcnow().strftime("%Y-%m")
    return Response(
        output.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment;filename=Reporte_Mensual_ElMineroGris_{mes_str}.csv"}
    )

@panel_bp.route('/api/ver_log/<ip>')
@login_required
def ver_log(ip):
    usr_actual = session.get('usuario', 'Admin')
    con = get_db(); cur = con.cursor()
    cur.execute("SELECT contenido FROM logs_mineros WHERE owner=%s AND ip=%s", (usr_actual, ip))
    log = cur.fetchone()
    return log[0] if log else "Esperando respuesta..."

@panel_bp.route('/cmd/all/scan')
@login_required
def cmd_all_scan():
    owner = session.get('usuario', 'Admin')
    con = get_db(); con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT agent_id, farm_id FROM granjas_sedes WHERE owner=%s", (owner,))
    agentes = cur.fetchall() or []
    ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
    for ag in agentes:
        ag_id = ag.get('agent_id') or 'default'
        enviar_orden_tunel(owner, 'SCAN_NET', 'scan_now', agent_id=ag_id)
        cur.execute(
            "INSERT INTO cola_comandos (owner, agent_id, ip, comando, estado, fecha) VALUES (%s, %s, 'SCAN_NET', 'scan_now', 'enviado', %s)",
            (owner, ag_id, ahora)
        )
    return jsonify({"status": "ok", "msg": "Escaneo solicitado"}), 200

@panel_bp.route('/api/live/minero/<ip>')
@login_required
def api_live_minero(ip):
    usr_actual = session.get('usuario', 'Admin')
    farm_filtro = request.args.get('farm', '').strip()
    agent_filtro = request.args.get('agent', '').strip()
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    if farm_filtro:
        cur.execute("SELECT farm_id, agent_id, hashrate, temp_max, temp_amb, errores, cadenas FROM mineros_activos WHERE owner=%s AND ip=%s AND farm_id=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip, farm_filtro))
    elif agent_filtro:
        cur.execute("SELECT farm_id, agent_id, hashrate, temp_max, temp_amb, errores, cadenas FROM mineros_activos WHERE owner=%s AND ip=%s AND agent_id=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip, agent_filtro))
    else:
        cur.execute("SELECT farm_id, agent_id, hashrate, temp_max, temp_amb, errores, cadenas FROM mineros_activos WHERE owner=%s AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip))
    m = cur.fetchone()
    if not m:
        return jsonify({"ok": False}), 404

    fid_actual = str(m.get('farm_id') or '').strip()
    ag_actual = str(m.get('agent_id') or 'default').strip()

    cur.execute("""
        SELECT fecha, hashrate, temp_max, temp_amb, errores, cadenas
        FROM (
            SELECT id, fecha, hashrate, temp_max, temp_amb, errores, cadenas
            FROM historial_nube
            WHERE owner=%s AND ip=%s AND (farm_id=%s OR agent_id=%s OR (farm_id='' AND agent_id='default'))
            ORDER BY id DESC
            LIMIT 7
        ) sub
        ORDER BY id ASC
    """, (usr_actual, ip, fid_actual, ag_actual))
    rows = cur.fetchall()

    puntos = []
    prev_err = None
    for idx, h in enumerate(rows):
        tot_err = a_int_seguro(h.get('errores'), 0)
        if idx == 0 and len(rows) > 1:
            prev_err = tot_err
            continue
        try:
            ts = calendar.timegm(datetime.strptime(h['fecha'], "%Y-%m-%d %H:%M:%S").timetuple())
        except:
            continue
        diff_err = 0 if prev_err is None else max(0, tot_err - prev_err if tot_err >= prev_err else tot_err)
        prev_err = tot_err
        try:
            cads = json.loads(h['cadenas']) if h.get('cadenas') else []
        except:
            cads = []
        t_raw = a_int_seguro(h.get('temp_max'), 0)
        t_amb = a_int_seguro(h.get('temp_amb'), 0)
        puntos.append({
            "ts": ts,
            "hr": a_float_seguro(h.get('hashrate'), 0.0),
            "temp": t_raw if 0 < t_raw < 150 else 0,
            "amb": t_amb if 0 < t_amb < 120 else None,
            "err": diff_err,
            "cadenas": cads
        })

    return jsonify({"ok": True, "puntos": puntos})

@panel_bp.route('/api/minero/<ip>/historial')
@login_required
def api_historial_minero(ip):
    usr_actual = session.get('usuario', 'Admin')
    plan_actual = session.get('plan', 'Gratis')
    rango = request.args.get('rango', '7d').strip().lower()
    farm_filtro = request.args.get('farm', '').strip()
    agent_filtro = request.args.get('agent', '').strip()

    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    if farm_filtro:
        cur.execute("SELECT farm_id, agent_id FROM mineros_activos WHERE owner=%s AND ip=%s AND farm_id=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip, farm_filtro))
    elif agent_filtro:
        cur.execute("SELECT farm_id, agent_id FROM mineros_activos WHERE owner=%s AND ip=%s AND agent_id=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip, agent_filtro))
    else:
        cur.execute("SELECT farm_id, agent_id FROM mineros_activos WHERE owner=%s AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (usr_actual, ip))
    m = cur.fetchone()
    if not m:
        return jsonify({"ok": False}), 404

    fid_actual = str(m.get('farm_id') or '').strip()
    ag_actual = str(m.get('agent_id') or 'default').strip()

    cur.execute("SELECT username, plan, pro_hasta, limite_mineros, rol FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (usr_actual,))
    u_h = cur.fetchone() or {'username': usr_actual, 'plan': plan_actual}
    es_pro_h, _, d_h = evaluar_plan_usuario(cur, u_h)
    es_pro = False if d_h == 0 else (es_pro_h or es_cuenta_pro(usr_actual, plan_actual))
    es_wd_h = False if d_h == 0 else tiene_watchdog(u_h)
    if not es_pro and not es_wd_h:
        limite_hist = 3000
        paso_seg = 60
        dias_ventana = 1
    elif rango == '30d' and es_pro:
        limite_hist = 85000
        paso_seg = 900
        dias_ventana = 30
    else:
        rango = '7d'
        limite_hist = 25000
        paso_seg = 300
        dias_ventana = 7

    cutoff_fecha = (datetime.utcnow() - timedelta(days=dias_ventana)).strftime("%Y-%m-%d %H:%M:%S")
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
    """, (usr_actual, ip, fid_actual, ag_actual, cutoff_fecha, limite_hist))
    rows = cur.fetchall() or []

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

        hr_val = a_float_seguro(h.get('hashrate'), 0.0)
        t_raw = a_int_seguro(h.get('temp_max'), 0)
        if t_raw >= 150 or t_raw < 0:
            t_raw = 0
        if hr_val == 0.0 and t_raw <= 5:
            continue

        t_amb_raw = a_int_seguro(h.get('temp_amb'), 0)
        amb_val = t_amb_raw if 0 < t_amb_raw < 120 else None
        if hr_val <= 0:
            diff_err = 0

        try:
            cads = json.loads(h['cadenas']) if h.get('cadenas') else None
        except Exception:
            cads = None

        b_ts = (ts // paso_seg) * paso_seg if paso_seg > 60 else (ts // 60) * 60
        b = buckets.get(b_ts)
        if b is None:
            buckets[b_ts] = {
                "hr_sum": hr_val if hr_val > 0 else 0.0,
                "hr_cnt": 1 if hr_val > 0 else 0,
                "temp": t_raw,
                "amb": amb_val,
                "err": diff_err,
                "cads": cads
            }
            bucket_order.append(b_ts)
        else:
            if hr_val > 0:
                b["hr_sum"] += hr_val
                b["hr_cnt"] += 1
            if t_raw > b["temp"]:
                b["temp"] = t_raw
            if amb_val is not None:
                b["amb"] = amb_val
            b["err"] += diff_err
            if cads:
                b["cads"] = cads

    puntos = []
    for b_ts in bucket_order:
        b = buckets[b_ts]
        hr_avg = round(b["hr_sum"] / b["hr_cnt"], 2) if b["hr_cnt"] > 0 else 0.0
        puntos.append([b_ts, hr_avg, b["temp"], b["amb"], b["err"], b["cads"]])

    return jsonify({"ok": True, "rango": rango, "paso_seg": paso_seg, "puntos": puntos})

@panel_bp.route('/api/minero/<ip>/estado_hardware', methods=['GET'])
@login_required
def api_estado_hardware_minero(ip):
    """Consulta en vivo al ASIC (vía túnel) el estado real del LED y Modo Reposo."""
    import base64
    from concurrent.futures import ThreadPoolExecutor
    from tunel import enviar_peticion_proxy

    usr_actual = session.get('usuario', 'Admin')
    agent_id = str(request.args.get('agent') or '').strip()

    con = get_db()
    con.autocommit = True
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute(
        "SELECT agent_id, estado, prot_sleep_desde, prot_motivo FROM mineros_activos WHERE owner=%s AND ip=%s ORDER BY ultima_act DESC LIMIT 1",
        (usr_actual, ip)
    )
    m = cur.fetchone()
    if not m:
        return jsonify({"ok": False, "msg": "Minero no autorizado"}), 403

    if not agent_id and m and m.get('agent_id'):
        agent_id = str(m['agent_id']).strip()
    if not agent_id:
        agent_id = 'default'

    es_sleep_db = bool(
        m and (
            str(m.get('prot_sleep_desde') or '').strip()
            or 'sleep' in str(m.get('prot_motivo') or '').lower()
            or str(m.get('estado') or '').lower() == 'sleep'
        )
    )

    if not tunel_esta_activo(usr_actual, agent_id=agent_id):
        return jsonify({
            "ok": True,
            "verificado": False,
            "motivo": "sin_tunel",
            "led": None,
            "sleep": es_sleep_db
        }), 200

    def _get_json_asic(path_cgi, timeout_s=4.5):
        try:
            r = enviar_peticion_proxy(
                owner=usr_actual, ip=ip, method="GET", path=path_cgi,
                agent_id=agent_id, timeout=timeout_s
            )
            if not isinstance(r, dict) or r.get("error") or int(r.get("status") or 0) != 200:
                return None
            raw = base64.b64decode(r.get("body_b64") or "").decode("utf-8", errors="ignore").strip()
            if not raw:
                return None
            return json.loads(raw)
        except Exception:
            return None

    with ThreadPoolExecutor(max_workers=2) as ex:
        fut_led = ex.submit(_get_json_asic, "/cgi-bin/get_blink_status.cgi", 4.5)
        fut_conf = ex.submit(_get_json_asic, "/cgi-bin/get_miner_conf.cgi", 4.5)
        j_led = fut_led.result()
        j_conf = fut_conf.result()

    led_activo = None
    en_reposo = None
    work_mode = ""

    if isinstance(j_led, dict) and "blink" in j_led:
        v_led = j_led.get("blink")
        if isinstance(v_led, bool):
            led_activo = v_led
        elif isinstance(v_led, (int, float)):
            led_activo = (int(v_led) == 1)
        elif isinstance(v_led, str):
            led_activo = v_led.strip().lower() in ("true", "1", "on", "yes")

    if isinstance(j_conf, dict):
        wm = j_conf.get("bitmain-work-mode")
        if wm is None:
            wm = j_conf.get("miner-mode")
        if wm is not None and str(wm).strip() != "":
            work_mode = str(wm).strip()
            en_reposo = work_mode.lower() in ("1", "sleep", "true")

    if led_activo is None or en_reposo is None:
        j_vnish = _get_json_asic("/api/v1/status", 3.5)
        if isinstance(j_vnish, dict):
            if led_activo is None and "find_miner" in j_vnish:
                led_activo = bool(j_vnish.get("find_miner"))
            if en_reposo is None and "miner_state" in j_vnish:
                st_vn = str(j_vnish.get("miner_state") or "").strip().lower()
                if st_vn:
                    work_mode = st_vn
                    en_reposo = st_vn in ("paused", "stopped", "sleeping", "sleep")

    verificado = (led_activo is not None) or (en_reposo is not None)

    if en_reposo is not None and m is not None:
        try:
            ahora = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            if en_reposo and not es_sleep_db:
                cur.execute(
                    "UPDATE mineros_activos SET estado='sleep', prot_motivo='sleep', prot_sleep_desde=%s WHERE owner=%s AND ip=%s",
                    (ahora, usr_actual, ip)
                )
            elif not en_reposo and es_sleep_db:
                cur.execute(
                    "UPDATE mineros_activos SET estado='online', prot_motivo='', prot_sleep_desde='' WHERE owner=%s AND ip=%s",
                    (usr_actual, ip)
                )
        except Exception:
            pass

    return jsonify({
        "ok": True,
        "verificado": verificado,
        "led": led_activo,
        "sleep": en_reposo if en_reposo is not None else es_sleep_db,
        "work_mode": work_mode
    }), 200

@panel_bp.route('/api/granjas/<farm_id>/pools_actuales', methods=['GET'])
@login_required
def api_granjas_pools_actuales(farm_id):
    """Devuelve la configuración de pools del primer ASIC configurado de la granja."""
    usr_actual = session.get('usuario', 'Admin')
    fid = str(farm_id or '').strip()

    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur.execute("""
        SELECT pool1, worker1, pass1, pool2, worker2, pass2, pool3, worker3, pass3, ip
        FROM mineros_activos
        WHERE owner=%s AND (farm_id=%s OR ((farm_id IS NULL OR farm_id='') AND agent_id=%s))
          AND pool1 IS NOT NULL AND pool1 != ''
        ORDER BY ultima_act DESC
        LIMIT 1
    """, (usr_actual, fid, fid))
    m = cur.fetchone()

    if not m:
        return jsonify({
            "ok": True,
            "encontrado": False,
            "pool1": "", "worker1": "", "pass1": "123",
            "pool2": "", "worker2": "", "pass2": "123",
            "pool3": "", "worker3": "", "pass3": "123"
        }), 200

    w1_raw = str(m.get('worker1') or '').strip()
    octeto = str(m.get('ip') or '').split('.')[-1]

    w1_base = w1_raw
    if octeto and w1_base.endswith(f".{octeto}"):
        w1_base = w1_base[:-len(f".{octeto}")]
    elif octeto and w1_base.endswith(f"_{octeto}"):
        w1_base = w1_base[:-len(f"_{octeto}")]
    elif re.search(r'[\._]\d{1,3}$', w1_base):
        w1_base = re.sub(r'[\._]\d{1,3}$', '', w1_base)

    w2_raw = str(m.get('worker2') or '').strip()
    w2_base = w2_raw
    if octeto and w2_base.endswith(f".{octeto}"):
        w2_base = w2_base[:-len(f".{octeto}")]
    elif octeto and w2_base.endswith(f"_{octeto}"):
        w2_base = w2_base[:-len(f"_{octeto}")]
    elif re.search(r'[\._]\d{1,3}$', w2_base):
        w2_base = re.sub(r'[\._]\d{1,3}$', '', w2_base)

    w3_raw = str(m.get('worker3') or '').strip()
    w3_base = w3_raw
    if octeto and w3_base.endswith(f".{octeto}"):
        w3_base = w3_base[:-len(f".{octeto}")]
    elif octeto and w3_base.endswith(f"_{octeto}"):
        w3_base = w3_base[:-len(f"_{octeto}")]
    elif re.search(r'[\._]\d{1,3}$', w3_base):
        w3_base = re.sub(r'[\._]\d{1,3}$', '', w3_base)

    return jsonify({
        "ok": True,
        "encontrado": True,
        "pool1": str(m.get('pool1') or '').strip(),
        "worker1": w1_base,
        "pass1": str(m.get('pass1') or '123').strip(),
        "pool2": str(m.get('pool2') or '').strip(),
        "worker2": w2_base,
        "pass2": str(m.get('pass2') or '123').strip(),
        "pool3": str(m.get('pool3') or '').strip(),
        "worker3": w3_base,
        "pass3": str(m.get('pass3') or '123').strip()
    }), 200


@panel_bp.route('/api/panel/busqueda_rapida', methods=['GET'])
@login_required
def api_panel_busqueda_rapida():
    """Devuelve resumen compacto de sedes y ASICs para la paleta de comandos Ctrl+K / Cmd+K."""
    usr_actual = session.get('usuario', 'Admin')
    con = get_db()
    cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    cur.execute("SELECT * FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) ORDER BY ultima_act DESC", (usr_actual,))
    mineros_db = deduplicar_mineros_activos(cur, usr_actual, cur.fetchall() or [], limpiar_db=False)

    cur.execute("SELECT ip, COALESCE(farm_id,'') AS farm_id, nombre FROM nombres_mineros WHERE LOWER(owner)=LOWER(%s)", (usr_actual,))
    nom_map = {}
    for nr in (cur.fetchall() or []):
        nip = str(nr.get('ip') or '').strip()
        nfid = str(nr.get('farm_id') or '').strip()
        nnom = str(nr.get('nombre') or '').strip()
        if nip and nnom:
            nom_map[(nip, nfid)] = nnom
            if (nip, '') not in nom_map:
                nom_map[(nip, '')] = nnom

    cur.execute("SELECT farm_id, nombre, ciudad FROM granjas_sedes WHERE LOWER(owner)=LOWER(%s) ORDER BY id ASC", (usr_actual,))
    sedes_db = cur.fetchall() or []
    sede_names = {str(s.get('farm_id') or '').strip(): str(s.get('nombre') or '').strip() for s in sedes_db}

    counts_sede = {}
    mineros_out = []
    for m in mineros_db:
        ip = str(m.get('ip') or '').strip()
        if not ip:
            continue
        fid = str(m.get('farm_id') or '').strip()
        ag = str(m.get('agent_id') or 'default').strip()
        nom = nom_map.get((ip, fid)) or nom_map.get((ip, '')) or nombre_inteligente_minero(ip, {}, m.get('worker1'))
        mod = str(m.get('modelo') or 'ASIC').strip()
        unidad = str(m.get('unidad') or 'TH/s').strip()
        segs = calcular_segundos_desconectado(m.get('ultima_act'))
        online = (segs < 300) and (not es_fila_fantasma_sin_telemetria(m))
        hr = round(a_float_seguro(m.get('hashrate'), 0.0), 1) if online else 0.0
        temp = a_int_seguro(m.get('temp_max'), 0) if online else 0
        es_sleep = bool(str(m.get('prot_sleep_desde') or '').strip() or 'sleep' in str(m.get('prot_motivo') or '').lower() or str(m.get('estado') or '').lower() == 'sleep')
        alerta = online and (temp >= 75 or a_int_seguro(m.get('wd_cuarentena'), 0) == 1 or (not es_sleep and hr <= 0))
        q_part = f"?farm={fid}" if fid else ""
        s_key = fid or ag
        if s_key not in counts_sede:
            counts_sede[s_key] = {'total': 0, 'online': 0}
        counts_sede[s_key]['total'] += 1
        if online:
            counts_sede[s_key]['online'] += 1
        mineros_out.append({
            'ip': ip,
            'nombre': nom,
            'modelo': mod,
            'worker': str(m.get('worker1') or '').strip(),
            'farm_id': fid,
            'sede': sede_names.get(fid) or ('Principal' if not fid else fid),
            'online': online,
            'sleep': es_sleep,
            'alerta': alerta,
            'hashrate': hr,
            'unidad': unidad,
            'temp': temp,
            'url': f"/minero/{ip}{q_part}"
        })

    granjas_out = []
    for s in sedes_db:
        fid = str(s.get('farm_id') or '').strip()
        cnt = counts_sede.get(fid, {'total': 0, 'online': 0})
        granjas_out.append({
            'farm_id': fid,
            'nombre': str(s.get('nombre') or fid),
            'ciudad': str(s.get('ciudad') or ''),
            'online': cnt['online'],
            'total': cnt['total']
        })

    return jsonify({
        'ok': True,
        'mineros': mineros_out,
        'granjas': granjas_out
    }), 200
