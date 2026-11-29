from flask import Blueprint, redirect, request, session, jsonify, Response
from werkzeug.security import generate_password_hash
import psycopg2.extras, json, time, calendar, csv, io, uuid, secrets, threading, hashlib, re, socket
from datetime import datetime, timedelta

from db import get_db
from tunel import enviar_orden_tunel, tunel_esta_activo
from resolver_modelos import resolver_nombre_dispositivo
from utils import (
    APK_VERSION_NAME, login_required, es_super_admin, es_cuenta_pro, generar_api_key,
    es_hash_seguro, verificar_password, a_int_seguro, a_float_seguro,
    clave_granja_minero, nombre_inteligente_minero, calcular_segundos_desconectado,
    ordenar_ip_key, obtener_datos_red, enviar_telegram, render_seguro,
    generar_totp_secret, verificar_totp, notificar_alerta_seguridad,
    parsear_dispositivo, fijar_cookie_dispositivo, determinar_credenciales_defecto,
    sanitizar_nombre_minero, sanitizar_nombre_granja, sanitizar_texto_seguro,
    enmascarar_email, enviar_email_codigo, calcular_dias_pro_restantes,
    obtener_ubicacion_ip, desglosar_dispositivo_info, resolver_modelo_comercial,
    generar_qr_base64, normalizar_mac, normalizar_sn
)

panel_bp = Blueprint('panel_bp', __name__)

_rate_lock = threading.Lock()
_rate_buckets = {}
_reset_codes = {}
_tbl_excluidos_panel_ok = False
_cols_gps_sedes_ok = False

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
            cur.execute("SELECT agent_id FROM mineros_activos WHERE owner=%s AND ip=%s ORDER BY ultima_act DESC LIMIT 1", (owner, ip))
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

    # Registrar evento para trazar líneas verticales de estado en los gráficos de telemetría
    cmd_lower = str(comando or '').strip().lower()
    tipo_ev = None
    msg_ev = None
    if 'sleep' in cmd_lower:
        tipo_ev = 'CMD_SLEEP'
        msg_ev = f"Modo Sleep activado en minero {ip}"
        try:
            cur.execute("UPDATE mineros_activos SET prot_sleep_desde=%s, prot_motivo='sleep', estado='sleep' WHERE owner=%s AND ip=%s", (ahora, owner, ip))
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
            cur.execute("UPDATE mineros_activos SET prot_sleep_desde='', prot_motivo='', estado='online' WHERE owner=%s AND ip=%s", (owner, ip))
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

# --- Portada Pública, Legales y SEO ---
@panel_bp.route('/')
def landing_o_resumen():
    if 'usuario' in session:
        return redirect('/resumen')
    if 'ElMineroGris-AndroidApp' in (request.headers.get('User-Agent') or ''):
        return redirect('/login')
    datos_red = obtener_datos_red()
    p = float(datos_red.get('precio') or 60500.0)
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
    """Retorna métricas de la red Bitcoin en vivo para la calculadora pública y widgets."""
    datos_red = obtener_datos_red()
    p = float(datos_red.get('precio') or 60500.0)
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
    return redirect("https://github.com/elminerogris/el-minero-gris-android/releases/download/latest/ElMineroGris.apk")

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

# --- APIs de Backup y Restauración (JSON) ---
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

    cur.execute("SELECT ip, nombre FROM nombres_min
