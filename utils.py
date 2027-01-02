from flask import render_template, render_template_string, redirect, session
from werkzeug.security import check_password_hash
from jinja2 import TemplateNotFound
from functools import wraps
import json, urllib.request, urllib.parse, time, os, secrets, hashlib, re, threading, base64, struct, hmac, math, html, smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime

from concurrent.futures import ThreadPoolExecutor, as_completed

LIMITE_MINEROS_GRATIS = 3
LIMITE_MINEROS_ADMIN = 5000
APK_VERSION_CODE = 237
APK_VERSION_NAME = "1.227"

cache_geo_granja = {}
cache_clima_coord = {}
_red_lock = threading.Lock()
cache_red = {
    'datos': {'precio': 0.0, 'dificultad_t': 134.82, 'recompensa': 3.125, 'red_ehs': 1050.0},
    'ultima_act': 0.0,
    'actualizando': False,
    'bd_cargada': False
}

def generar_api_key():
    return "EMG-" + secrets.token_hex(8).upper()

def generar_token_soporte(secret_key, admin_user, target_user, ttl_seg=43200):
    """Genera un token URL-safe firmado con HMAC-SHA256 para aislar Modo Soporte por pestaña."""
    key = secret_key.encode('utf-8') if isinstance(secret_key, str) else bytes(secret_key or b'emg-sup')
    payload = {
        "a": str(admin_user or "Admin"),
        "u": str(target_user or ""),
        "exp": int(time.time()) + int(ttl_seg),
    }
    raw = json.dumps(payload, separators=(',', ':'), sort_keys=True).encode('utf-8')
    b64 = base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')
    sig = hmac.new(key, b64.encode('ascii'), hashlib.sha256).hexdigest()[:24]
    return f"{b64}.{sig}"

def verificar_token_soporte(secret_key, token):
    """Valida firma y vigencia del token de Modo Soporte por pestaña."""
    try:
        tok = str(token or '').strip()
        if '.' not in tok or len(tok) > 512:
            return None
        b64, sig = tok.rsplit('.', 1)
        if not b64 or not sig:
            return None
        key = secret_key.encode('utf-8') if isinstance(secret_key, str) else bytes(secret_key or b'emg-sup')
        calc = hmac.new(key, b64.encode('ascii'), hashlib.sha256).hexdigest()[:24]
        if not hmac.compare_digest(sig, calc):
            return None
        pad = '=' * ((4 - (len(b64) % 4)) % 4)
        payload = json.loads(base64.urlsafe_b64decode((b64 + pad).encode('ascii')).decode('utf-8'))
        if not isinstance(payload, dict) or not payload.get('u'):
            return None
        if int(payload.get('exp') or 0) <= int(time.time()):
            return None
        return payload
    except Exception:
        return None

def es_hash_seguro(pass_str):
    s = str(pass_str or "")
    return s.startswith(("scrypt:", "pbkdf2:"))

def verificar_password(stored_pass, input_pass):
    if not stored_pass or not input_pass:
        return False
    if es_hash_seguro(stored_pass):
        return check_password_hash(stored_pass, input_pass)
    return stored_pass == input_pass

def es_super_admin(usr=None):
    u = str(usr if usr is not None else (session.get('usuario') or '')).lower()
    return u == 'admin' or str(session.get('admin_real') or '').lower() == 'admin'

def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'usuario' not in session:
            return redirect('/login')
        return f(*args, **kwargs)
    return decorated_function

def a_int_seguro(val, defecto=0):
    try:
        if val is None or val == "": return defecto
        f = float(val)
        if math.isnan(f) or math.isinf(f): return defecto
        return int(f)
    except:
        return defecto

def normalizar_mac(mac_str):
    s = re.sub(r'[^0-9A-Fa-f]', '', str(mac_str or '')).upper()
    if len(s) != 12 or s in ('000000000000', 'FFFFFFFFFFFF', '020000000000'):
        return ""
    return s

def formatear_mac(mac_norm):
    if not mac_norm or len(mac_norm) != 12:
        return ""
    return ":".join(mac_norm[i:i+2] for i in range(0, 12, 2))

def normalizar_sn(sn_str):
    s = str(sn_str or '').strip().upper()
    if not s or s in ('-', 'NONE', 'NULL', 'UNKNOWN', 'N/A', 'DEFAULT', 'PLACEHOLDER', 'INVALID', 'ANTMINER'):
        return ""
    if s.startswith(('SN-', 'WM-', 'AVA-')):
        return ""
    if '-' in s:
        pref, rest = s.split('-', 1)
        if pref in ('FLU', 'ICE', 'GOL', 'JAS', 'INN', 'ASI') and rest.isdigit():
            return ""
    # Filtrar seriales basura repetidos o de prueba (ej. 00000000, FFFFFFFF, 12345678, XXXXXXXX)
    alnum = re.sub(r'[^0-9A-Z]', '', s)
    if len(alnum) < 6 or len(set(alnum)) <= 1 or alnum in ('123456', '12345678', '123456789', '1234567890', 'ABCDEF', 'ABCDEFGH'):
        return ""
    return s

def es_fila_fantasma_sin_telemetria(m):
    if not isinstance(m, dict):
        return False
    if m.get('auth_requerida'):
        return False
    hr = a_float_seguro(m.get('hashrate'), 0.0)
    temp = a_int_seguro(m.get('temp_max', m.get('temp')), 0)
    cons = a_float_seguro(m.get('consumo_w', m.get('consumo')), 0.0)
    mac_n = normalizar_mac(m.get('mac'))
    sn_n = normalizar_sn(m.get('serial'))
    up = str(m.get('uptime') or '').strip()
    p1 = str(m.get('pool1') or '').strip()
    cads = m.get('cadenas')
    tiene_cadenas = bool(cads and str(cads).strip() not in ('', '[]', 'None', 'null'))
    return (
        hr <= 0.0
        and temp <= 0
        and cons <= 0.0
        and not mac_n
        and not sn_n
        and up in ('', 'En línea', 'Recién agregado')
        and not p1
        and not tiene_cadenas
    )

def migrar_ip_en_tablas(cur, owner, ip_vieja, ip_nueva):
    if not ip_vieja or not ip_nueva or ip_vieja == ip_nueva:
        return
    try:
        cur.execute("UPDATE historial_nube SET ip=%s WHERE owner=%s AND ip=%s", (ip_nueva, owner, ip_vieja))
        cur.execute("UPDATE registro_alertas SET ip=%s WHERE owner=%s AND ip=%s", (ip_nueva, owner, ip_vieja))
        cur.execute("SELECT nombre, farm_id, agent_id FROM nombres_mineros WHERE owner=%s AND ip=%s", (owner, ip_vieja))
        row_n = cur.fetchone()
        if row_n and row_n.get('nombre'):
            cur.execute(
                """INSERT INTO nombres_mineros (owner, farm_id, agent_id, ip, nombre) VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT(owner, ip) DO UPDATE SET
                       nombre=EXCLUDED.nombre,
                       farm_id=COALESCE(NULLIF(EXCLUDED.farm_id, ''), nombres_mineros.farm_id)""",
                (owner, str(row_n.get('farm_id') or ''), str(row_n.get('agent_id') or 'default'), ip_nueva, row_n['nombre'])
            )
            cur.execute("DELETE FROM nombres_mineros WHERE owner=%s AND ip=%s", (owner, ip_vieja))
        cur.execute("DELETE FROM logs_mineros WHERE owner=%s AND ip=%s", (owner, ip_vieja))
        cur.execute("DELETE FROM cola_comandos WHERE owner=%s AND ip=%s AND estado='pendiente'", (owner, ip_vieja))
    except Exception as e:
        print(f"Error migrando IP {ip_vieja}->{ip_nueva}: {e}")

def deduplicar_mineros_activos(cur, owner, filas, limpiar_db=True):
    if not filas:
        return []
    ordenadas = sorted(
        list(filas),
        key=lambda r: (
            1 if (calcular_segundos_desconectado(r.get('ultima_act')) < 300 and not es_fila_fantasma_sin_telemetria(r)) else 0,
            1 if a_float_seguro(r.get('hashrate'), 0.0) > 0.0 else 0,
            1 if (normalizar_mac(r.get('mac')) or normalizar_sn(r.get('serial'))) else 0,
            1 if not es_fila_fantasma_sin_telemetria(r) else 0,
            str(r.get('ultima_act') or '')
        ),
        reverse=True
    )
    vistos_mac = {}
    vistos_sn = {}
    vistos_scope_ip = {}
    resultado = []

    for r in ordenadas:
        ip_r = str(r.get('ip') or '').strip()
        if not ip_r:
            continue
        ag_r = str(r.get('agent_id') or 'default').strip() or 'default'
        fid_raw = str(r.get('farm_id') or '').strip()
        scope_r = f"{fid_raw}|{ag_r}" if (ag_r and ag_r != 'default') else (fid_raw or ag_r)
        mac_n = normalizar_mac(r.get('mac'))
        sn_n = normalizar_sn(r.get('serial'))

        ganador = None
        if mac_n and mac_n in vistos_mac:
            ganador = vistos_mac[mac_n]
        elif sn_n and sn_n in vistos_sn:
            cand_sn = vistos_sn[sn_n]
            mac_cand = normalizar_mac(cand_sn.get('mac'))
            # Dos ASICs con MACs válidas distintas nunca son la misma máquina aunque compartan un SN de placa genérico
            if not mac_n or not mac_cand or mac_n == mac_cand:
                ganador = cand_sn
        elif (scope_r, ip_r) in vistos_scope_ip:
            ganador = vistos_scope_ip[(scope_r, ip_r)]

        if ganador is not None:
            if limpiar_db and cur is not None:
                try:
                    ip_gan = str(ganador.get('ip') or '').strip()
                    ag_gan = str(ganador.get('agent_id') or 'default').strip() or 'default'
                    rack_n_old = str(r.get('rack_nombre') or '').strip()
                    if rack_n_old and not str(ganador.get('rack_nombre') or '').strip() and ip_gan:
                        cur.execute(
                            "UPDATE mineros_activos SET rack_nombre=%s, rack_fila=%s, rack_col=%s WHERE owner=%s AND agent_id=%s AND ip=%s",
                            (rack_n_old, a_int_seguro(r.get('rack_fila'), 0), a_int_seguro(r.get('rack_col'), 0), owner, ag_gan, ip_gan)
                        )
                        ganador['rack_nombre'] = rack_n_old
                        ganador['rack_fila'] = a_int_seguro(r.get('rack_fila'), 0)
                        ganador['rack_col'] = a_int_seguro(r.get('rack_col'), 0)
                    cur.execute(
                        "DELETE FROM mineros_activos WHERE owner=%s AND agent_id=%s AND ip=%s",
                        (owner, ag_r, ip_r)
                    )
                    if ip_gan and ip_r != ip_gan:
                        migrar_ip_en_tablas(cur, owner, ip_r, ip_gan)
                        cur.execute(
                            "DELETE FROM mineros_descubiertos WHERE owner=%s AND ip=%s AND (agent_id=%s OR (farm_id != '' AND farm_id=%s))",
                            (owner, ip_r, ag_r, fid_raw)
                        )
                except Exception as err_dedup:
                    print(f"Error depurando duplicado {ag_r}:{ip_r}: {err_dedup}")
            continue

        if mac_n:
            vistos_mac[mac_n] = r
        if sn_n:
            vistos_sn[sn_n] = r
        vistos_scope_ip[(scope_r, ip_r)] = r
        resultado.append(r)

    return sorted(resultado, key=ordenar_ip_key)

def a_float_seguro(val, defecto=0.0):
    try:
        if val is None or val == "": return defecto
        f = float(val)
        if math.isnan(f) or math.isinf(f): return defecto
        return f
    except:
        return defecto

def sanitizar_nombre_minero(val, ip_defecto=""):
    """
    Sanitiza nombres de minero para evitar desbordes de UI, XSS, colisiones de delimitadores (|)
    e inyecciones. Límite estricto: 40 caracteres.
    """
    if val is None:
        s = ""
    else:
        s = str(val).strip()
    # Eliminar bytes nulos y caracteres de control no imprimibles
    s = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', s)
    # Reemplazar delimitador pipe (|) que rompería comandos de socket o protocolos
    s = s.replace('|', '-')
    # Quitar cualquier etiqueta HTML inyectada
    s = re.sub(r'<[^>]*>', '', s)
    # Conservar caracteres válidos: alfanuméricos, espacios, guiones, puntos, #, (), /
    s = re.sub(r'[^\w\s\-\.\#\(\)\/]', '', s, flags=re.UNICODE)
    # Colapsar espacios consecutivos
    s = re.sub(r'\s+', ' ', s).strip()
    if len(s) > 40:
        s = s[:40].strip()
    if not s:
        if ip_defecto:
            ultimo = str(ip_defecto).split('.')[-1]
            return f"Minero {ultimo}" if ultimo.isdigit() else f"Minero {ip_defecto}"
        return "Minero"
    return s

def sanitizar_nombre_granja(val, defecto="Granja 001"):
    """
    Sanitiza nombres de granja / sede. Límite estricto: 50 caracteres.
    """
    if val is None:
        s = ""
    else:
        s = str(val).strip()
    s = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', s)
    s = s.replace('|', '-')
    s = re.sub(r'<[^>]*>', '', s)
    s = re.sub(r'[^\w\s\-\.\#\(\)\,\/]', '', s, flags=re.UNICODE)
    s = re.sub(r'\s+', ' ', s).strip()
    if len(s) > 50:
        s = s[:50].strip()
    return s if s else defecto

def sanitizar_texto_seguro(val, max_len=250, defecto=""):
    """
    Sanitiza notas, descripciones y campos libres para evitar XSS o bytes nulos.
    """
    if val is None:
        s = ""
    else:
        s = str(val).strip()
    s = re.sub(r'[\x00-\x1f\x7f-\x9f]', '', s)
    s = s.replace('|', '-')
    s = re.sub(r'<[^>]*>', '', s)
    s = re.sub(r'\s+', ' ', s).strip()
    if len(s) > max_len:
        s = s[:max_len].strip()
    return s if s else defecto

def es_cuenta_pro(username, plan_str="", pro_hasta_str="", limite_mineros=0):
    """Retorna True si la cuenta tiene funciones Pro avanzadas activas (Pro, Prueba Pro 7d, Personalizado o Admin)."""
    uname = str(username or '').strip().lower()
    if uname == 'admin':
        return True
    ph = str(pro_hasta_str or '').strip()
    if ph:
        dias = calcular_dias_pro_restantes(ph)
        if dias is None or dias <= 0:
            return False
    lim = a_int_seguro(limite_mineros, 0)
    if lim >= 20:
        return True
    p_low = str(plan_str or '').strip().lower()
    if p_low in ('pro', 'prueba pro', 'personalizado', 'custom', 'admin') or p_low.startswith('personalizado'):
        return True
    return False

def parsear_fecha_pro_hasta(pro_hasta_str):
    """Parsea pro_hasta en formatos comunes UTC; fechas sin hora vencen al final del día."""
    ph = str(pro_hasta_str or '').strip()
    if not ph:
        return None
    for fmt, end_of_day in (
        ("%Y-%m-%d %H:%M:%S", False),
        ("%Y-%m-%dT%H:%M:%S", False),
        ("%Y-%m-%d", True),
    ):
        try:
            dt = datetime.strptime(ph[:19] if not end_of_day else ph[:10], fmt)
            if end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt
        except Exception:
            continue
    return None

def calcular_dias_pro_restantes(pro_hasta_str):
    dt_exp = parsear_fecha_pro_hasta(pro_hasta_str)
    if not dt_exp:
        return None
    diff = (dt_exp - datetime.utcnow()).total_seconds()
    if diff <= 0:
        return 0
    return max(1, int((diff + 86399) // 86400))

def es_prueba_pro_activa(u_row):
    """Retorna True si la cuenta cursa un Reverse Trial automático ('Prueba Pro') vigente."""
    if not u_row:
        return False
    p_low = str(u_row.get('plan') or '').strip().lower()
    ph = str(u_row.get('pro_hasta') or '').strip()
    if not ph or ('prueba' not in p_low):
        return False
    dias = calcular_dias_pro_restantes(ph)
    return bool(dias is not None and dias > 0)


def _limpiar_u_row_vigencia(u_row):
    """Devuelve (uname, rol, p_low, ph, lim_cfg, dias_rest_o_none) detectando expiración."""
    if not u_row:
        return '', 'owner', 'gratis', '', 0, None
    uname = str(u_row.get('username') or '').strip()
    rol = str(u_row.get('rol') or 'owner').strip().lower()
    p_low = str(u_row.get('plan') or 'Gratis').strip().lower()
    ph = str(u_row.get('pro_hasta') or '').strip()
    lim_cfg = a_int_seguro(u_row.get('limite_mineros'), 0)
    dias_rest = calcular_dias_pro_restantes(ph) if ph else None
    return uname, rol, p_low, ph, lim_cfg, dias_rest


def tiene_watchdog(u_row):
    """Watchdog 24/7 disponible desde Plan Inicio (10 ASICs), Prueba Pro 7d, Pro, Personalizado y Admin."""
    uname, rol, p_low, ph, lim_cfg, dias_rest = _limpiar_u_row_vigencia(u_row)
    if not uname:
        return False
    if uname.lower() == 'admin' and rol != 'tecnico':
        return True
    if ph and (dias_rest is None or dias_rest <= 0):
        return False
    if lim_cfg >= 10:
        return True
    if p_low in ('inicio', 'pro', 'prueba pro', 'personalizado', 'custom', 'admin') or p_low.startswith('personalizado'):
        return True
    return False


def tiene_pro_avanzado(u_row):
    """Funciones Pro (Corte Térmico Hydro, Curtailment, Racks, Hosting, Técnicos, CSV, 30d): Pro / Prueba Pro / Personalizado / Admin."""
    uname, rol, p_low, ph, lim_cfg, dias_rest = _limpiar_u_row_vigencia(u_row)
    if not uname:
        return False
    if uname.lower() == 'admin' and rol != 'tecnico':
        return True
    if ph and (dias_rest is None or dias_rest <= 0):
        return False
    if lim_cfg >= 20:
        return True
    if p_low in ('pro', 'prueba pro', 'personalizado', 'custom', 'admin') or p_low.startswith('personalizado'):
        return True
    return False


def evaluar_plan_usuario(cur, u_row):
    """Verifica límites de máquinas, Reverse Trial 7d y vigencia de suscripciones.
    Solo la cuenta Admin principal tiene tope fijo de 100 ASICs; una cuenta gratuita sin trial activo tiene 3 ASICs gratis.
    Retorna (es_pro_avanzado, limite_efectivo, dias_restantes).
    """
    if not u_row:
        return False, LIMITE_MINEROS_GRATIS, None
    uname = str(u_row.get('username') or '').strip()
    rol = str(u_row.get('rol') or 'owner').strip().lower()
    if uname.lower() == 'admin' and rol != 'tecnico':
        return True, LIMITE_MINEROS_ADMIN, None

    pro_hasta = str(u_row.get('pro_hasta') or '').strip()
    lim_cfg = a_int_seguro(u_row.get('limite_mineros'), 0)

    # Si tiene vigencia temporal activa (Prueba Pro 7d, cupón promocional o suscripción pagada)
    if pro_hasta:
        dias_rest = calcular_dias_pro_restantes(pro_hasta)
        if dias_rest is not None and dias_rest > 0:
            lim_efectivo = lim_cfg if lim_cfg > LIMITE_MINEROS_GRATIS else LIMITE_MINEROS_GRATIS
            return tiene_pro_avanzado(u_row), lim_efectivo, dias_rest
        if dias_rest == 0:
            try:
                cur.execute(
                    "UPDATE usuarios SET plan='Gratis', pro_hasta='', limite_mineros=0 WHERE LOWER(username)=LOWER(%s)",
                    (uname,)
                )
            except Exception:
                pass
            return False, LIMITE_MINEROS_GRATIS, 0

    # Plan activo sin pro_hasta explícito (legacy o asignado manual por admin)
    if lim_cfg > 0 and str(u_row.get('plan') or 'Gratis').strip().lower() != 'gratis':
        return tiene_pro_avanzado(u_row), lim_cfg, None

    return False, LIMITE_MINEROS_GRATIS, None

def clave_granja_minero(ip, ciudad):
    c = str(ciudad or 'Santa Cruz de la Sierra').strip()
    sub = ".".join(str(ip).split('.')[:3]) + ".x" if '.' in str(ip) else "LAN"
    return f"{c} ({sub})"

def nombre_inteligente_minero(ip, nombres_dict, worker1=""):
    if ip in nombres_dict and nombres_dict[ip]:
        clean_saved = re.sub(r'\s*\(\.\d+\)\s*$', '', str(nombres_dict[ip]).strip())
        return clean_saved or str(nombres_dict[ip]).strip()
    octeto = str(ip).split('.')[-1] if '.' in str(ip or '') else str(ip or '')
    w = str(worker1 or "").strip()
    if w and w not in ('-', 'None', 'null'):
        suf = w.split('.')[-1].strip() if '.' in w else w
        if suf and suf not in ('-', 'None'):
            if suf.isdigit():
                return f"{int(suf):03d}"[:40]
            if suf.lower() in ('default', 'worker', 'miner', 'asic', 'antminer', 'root'):
                return f"{int(octeto):03d}" if octeto.isdigit() else (octeto[:40] or "ASIC")
            return re.sub(r'\s*\(\.\d+\)\s*$', '', suf)[:40]
    return f"{int(octeto):03d}" if octeto.isdigit() else (octeto[:40] or "ASIC")

def calcular_segundos_desconectado(ult_str):
    if not ult_str:
        return 999999
    if isinstance(ult_str, datetime):
        dt = ult_str.replace(tzinfo=None)
        return max(0, (datetime.utcnow() - dt).total_seconds())
    s = str(ult_str).strip()
    if not s:
        return 999999
    s_limpio = s.replace('T', ' ').rstrip('Z')
    if '.' in s_limpio:
        s_limpio = s_limpio.split('.', 1)[0]
    if '+' in s_limpio:
        s_limpio = s_limpio.split('+', 1)[0].strip()
    try:
        segs = (datetime.utcnow() - datetime.strptime(s_limpio, "%Y-%m-%d %H:%M:%S")).total_seconds()
        return max(0, segs)
    except Exception:
        return 999999

def asic_esta_online(m):
    if not isinstance(m, dict):
        return False
    return (calcular_segundos_desconectado(m.get('ultima_act')) < 300) and (not es_fila_fantasma_sin_telemetria(m))

def alerta_en_enfriamiento(cur, owner, ip, tipo, segundos=1800):
    cur.execute(
        "SELECT fecha FROM registro_alertas WHERE owner=%s AND ip=%s AND tipo=%s ORDER BY id DESC LIMIT 1",
        (owner, ip, tipo)
    )
    row = cur.fetchone()
    if not row or not row.get('fecha'):
        return False
    return calcular_segundos_desconectado(row['fecha']) < segundos

def ordenar_ip_key(item):
    ip_str = str(item.get('ip') or '')
    partes = ip_str.split('.')
    if len(partes) == 4 and all(p.isdigit() for p in partes):
        return tuple(int(p) for p in partes)
    return (999, 999, 999, 999)

def obtener_ubicacion_ip_agente(ip_publica):
    global cache_geo_granja
    ahora = time.time()
    if ip_publica in cache_geo_granja and (ahora - cache_geo_granja[ip_publica]['ts'] < 86400):
        return cache_geo_granja[ip_publica]

    if not ip_publica or ip_publica.startswith(("127.", "192.168.", "10.", "172.")):
        ip_query = ""
    else:
        ip_query = ip_publica.strip()

    urls = [
        f"http://ip-api.com/json/{ip_query}?fields=status,country,regionName,city,lat,lon",
        f"https://ipwho.is/{ip_query}"
    ]
    for u in urls:
        try:
            req = urllib.request.Request(u, headers={'User-Agent': 'Mozilla/5.0'})
            raw = urllib.request.urlopen(req, timeout=2.5).read().decode('utf-8')
            j = json.loads(raw)
            if j.get('status') == 'success' or j.get('success') is True:
                lat = float(j.get('lat') or j.get('latitude'))
                lon = float(j.get('lon') or j.get('longitude'))
                ciudad = str(j.get('city') or j.get('regionName') or j.get('region') or 'Granja Local').strip()
                pais = str(j.get('country') or 'Bolivia').strip()
                res = {'lat': lat, 'lon': lon, 'ciudad': ciudad, 'pais': pais, 'ts': ahora}
                cache_geo_granja[ip_publica] = res
                return res
        except:
            pass
    return {'lat': -17.7833, 'lon': -63.1821, 'ciudad': 'Santa Cruz de la Sierra', 'pais': 'Bolivia', 'ts': ahora}

def obtener_clima_coordenadas(lat, lon):
    global cache_clima_coord
    key = f"{round(a_float_seguro(lat, -17.7833), 2)},{round(a_float_seguro(lon, -63.1821), 2)}"
    ahora = time.time()
    if key in cache_clima_coord and (ahora - cache_clima_coord[key]['ts'] < 900):
        return cache_clima_coord[key]['temp']
    try:
        lat_v, lon_v = key.split(',')
        url = f"https://api.open-meteo.com/v1/forecast?latitude={lat_v}&longitude={lon_v}&current=temperature_2m"
        req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
        raw = urllib.request.urlopen(req, timeout=2.5).read().decode('utf-8')
        j = json.loads(raw)
        t_ext = j.get('current', {}).get('temperature_2m')
        if t_ext is not None:
            temp_c = round(float(t_ext), 1)
            cache_clima_coord[key] = {'temp': temp_c, 'ts': ahora}
            return temp_c
    except:
        pass
    return cache_clima_coord.get(key, {}).get('temp')

def ventilador_en_cero(fans_str, modelo_str):
    ml = str(modelo_str or "").lower()
    if any(w in ml for w in ("hyd", "hydro", "water", "m33", "m53", "m63", "1566ha")):
        return False
    fs = str(fans_str or "").strip()
    if not fs or "hydro" in fs.lower():
        return False
    nums = [int(x) for x in re.findall(r'\d+', fs)]
    if not nums:
        return False
    return all(n == 0 for n in nums)

def determinar_credenciales_defecto(marca="", modelo=""):
    """
    Retorna el fabricante real normalizado, usuario y contraseña por defecto para
    el acceso web / SSH de cualquier ASIC (Bitmain, MicroBT, Canaan, IceRiver, etc.)
    """
    txt = f"{marca} {modelo}".lower()
    if any(k in txt for k in ("avalon", "canaan", "q90", "a10", "a11", "a12", "a13", "a14", "a15", "nano3")):
        return {
            "marca": "Canaan",
            "user": "root",
            "pass": "root",
            "alt": "admin / (vacía) o admin / admin",
            "nota": "AvalonMiner · Canaan"
        }
    if any(k in txt for k in ("whatsminer", "microbt", "btminer", "m20", "m21", "m30", "m31", "m32", "m33", "m50", "m53", "m60", "m63", "m66")):
        return {
            "marca": "MicroBT",
            "user": "admin",
            "pass": "admin",
            "alt": "",
            "nota": "WhatsMiner · MicroBT"
        }
    if any(k in txt for k in ("antminer", "bitmain", "bmminer", "s19", "s21", "t19", "t21", "s17", "s9", "l7", "l9", "z15", "ka3", "d7", "d9", "al1")):
        return {
            "marca": "Bitmain",
            "user": "root",
            "pass": "root",
            "alt": "root / admin (antiguos) o Braiins: root / root",
            "nota": "Antminer · Bitmain"
        }
    if any(k in txt for k in ("elphapex", "dg1", "dg home")):
        return {
            "marca": "ElphaPex",
            "user": "root",
            "pass": "root",
            "alt": "admin / admin",
            "nota": "ElphaPex Scrypt"
        }
    if any(k in txt for k in ("iceriver", "ks0", "ks1", "ks2", "ks3", "ks5")):
        return {
            "marca": "IceRiver",
            "user": "admin",
            "pass": "12345678",
            "alt": "",
            "nota": "IceRiver"
        }
    if any(k in txt for k in ("goldshell", "box")):
        return {
            "marca": "Goldshell",
            "user": "admin",
            "pass": "12345678",
            "alt": "admin / admin",
            "nota": "Goldshell Miner"
        }
    if any(k in txt for k in ("fluminer", "flux")):
        return {
            "marca": "Fluminer",
            "user": "root",
            "pass": "root",
            "alt": "admin / admin",
            "nota": "Fluminer"
        }
    if any(k in txt for k in ("jasminer", "x4", "x16", "x44")):
        return {
            "marca": "Jasminer",
            "user": "root",
            "pass": "root",
            "alt": "admin / admin",
            "nota": "Jasminer Etchash"
        }
    if any(k in txt for k in ("innosilicon", "t2t", "t3", "a10", "a11")):
        return {
            "marca": "Innosilicon",
            "user": "admin",
            "pass": "admin",
            "alt": "root / root",
            "nota": "Innosilicon"
        }
    if any(k in txt for k in ("ipollo", "v1", "g1")):
        return {
            "marca": "iPollo",
            "user": "root",
            "pass": "root",
            "alt": "admin / admin",
            "nota": "iPollo"
        }
    if any(k in txt for k in ("bombax", "ez100")):
        return {
            "marca": "Bombax",
            "user": "root",
            "pass": "root",
            "alt": "admin / admin",
            "nota": "Bombax"
        }
    if any(k in txt for k in ("ebang", "ebit")):
        return {
            "marca": "Ebang",
            "user": "admin",
            "pass": "admin",
            "alt": "root / root",
            "nota": "Ebit · Ebang"
        }
    if any(k in txt for k in ("dragonmint", "halong")):
        return {
            "marca": "Halong Mining",
            "user": "admin",
            "pass": "dragonadmin",
            "alt": "admin / admin",
            "nota": "DragonMint · Halong Mining"
        }
    if any(k in txt for k in ("bitaxe", "nerdaxe", "nerdqaxe", "esp-miner")):
        return {
            "marca": "OSMU (Bitaxe)",
            "user": "admin",
            "pass": "admin",
            "alt": "Sin autenticación web",
            "nota": "Open Source Miners United"
        }
    return {
        "marca": "ASIC Estándar",
        "user": "root",
        "pass": "root",
        "alt": "admin / admin",
        "nota": "Acceso de fábrica"
    }

def normalizar_fabricante_marca(marca="", modelo=""):
    """Convierte nombres comerciales de línea (Antminer, WhatsMiner, Avalon) a su fabricante real."""
    m_raw = str(marca or "").strip()
    m_low = m_raw.lower()
    genericos = (
        "", "antminer", "bitmain antminer", "whatsminer", "microbt whatsminer",
        "avalon", "avalonminer", "canaan avalon", "asic oem", "asic estándar",
        "asic estandar", "desconocido", "-", "miner", "asic"
    )
    if m_low in genericos:
        return determinar_credenciales_defecto(m_raw, modelo)["marca"]
    if "bitmain" in m_low or "antminer" in m_low:
        return "Bitmain"
    if "microbt" in m_low or "whatsminer" in m_low:
        return "MicroBT"
    if "canaan" in m_low or "avalon" in m_low:
        return "Canaan"
    return m_raw

def enviar_telegram(token, chat_id, texto):
    if not token or not chat_id or not texto: return False
    txt = str(texto)
    # Límite de mensaje en Telegram: 4096 caracteres. Truncamos a 4000 para evitar rechazos HTTP 400
    if len(txt) > 4000:
        txt = txt[:3985] + "\n...(cortado por longitud)"
    url = f"https://api.telegram.org/bot{token.strip()}/sendMessage"

    # Intento 1: Envío formateado en HTML
    try:
        datos = urllib.parse.urlencode({'chat_id': str(chat_id).strip(), 'text': txt, 'parse_mode': 'HTML'}).encode('utf-8')
        req = urllib.request.Request(url, data=datos, headers={'User-Agent': 'Mozilla/5.0'})
        urllib.request.urlopen(req, timeout=4)
        return True
    except Exception as e_html:
        # Si Telegram rechaza el HTML (ej: entidades no balanceadas), enviar texto plano sin formato
        try:
            txt_plano = re.sub(r'<[^>]*>', '', txt)
            datos_plano = urllib.parse.urlencode({'chat_id': str(chat_id).strip(), 'text': txt_plano}).encode('utf-8')
            req_plano = urllib.request.Request(url, data=datos_plano, headers={'User-Agent': 'Mozilla/5.0'})
            urllib.request.urlopen(req_plano, timeout=4)
            return True
        except Exception as e_plano:
            print(f"Error Telegram fallback plano: {e_plano} (original: {e_html})")
            return False

def generar_totp_secret(length=32):
    """Genera una clave secreta base32 para 2FA compatible con Google Authenticator y Authy."""
    chars = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567"
    return "".join(secrets.choice(chars) for _ in range(length))

def generar_qr_base64(data_str, box_size=5, border=2):
    """Genera un código QR como Data URL PNG Base64 localmente sin depender de servicios externos."""
    if not data_str:
        return ""
    try:
        import qrcode, io
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=box_size,
            border=border
        )
        qr.add_data(data_str)
        qr.make(fit=True)
        img = qr.make_image(fill_color="black", back_color="white")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode('ascii')
        return f"data:image/png;base64,{b64}"
    except Exception as e:
        print(f"Error generando QR base64: {e}")
        return ""

def verificar_totp(secret, codigo, ventana=1):
    """Valida un código TOTP RFC 6238 de 6 dígitos con ventana de tolerancia."""
    if not secret or not codigo:
        return False
    codigo_str = str(codigo).strip()
    if not codigo_str.isdigit() or len(codigo_str) != 6:
        return False
    try:
        secret_clean = secret.upper().replace(" ", "").replace("=", "")
        pad = (8 - len(secret_clean) % 8) % 8
        key = base64.b32decode(secret_clean + "=" * pad)
        ahora = int(time.time() // 30)
        for offset in range(-ventana, ventana + 1):
            counter = ahora + offset
            msg = struct.pack('!Q', counter)
            h = hmac.new(key, msg, hashlib.sha1).digest()
            o = h[19] & 15
            calc = (struct.unpack('!I', h[o:o+4])[0] & 0x7fffffff) % 1000000
            if f"{calc:06d}" == codigo_str:
                return True
    except Exception:
        pass
    return False

def notificar_alerta_seguridad(titulo, detalle, ip=""):
    """Envía una alerta de seguridad silenciosa e inmediata a Telegram sin bloquear peticiones."""
    def _enviar():
        try:
            from db import get_db
            tg_tok = os.environ.get("TELEGRAM_ADMIN_TOKEN")
            tg_cid = os.environ.get("TELEGRAM_ADMIN_CHAT_ID")
            if not tg_tok or not tg_cid:
                con = get_db()
                cur = con.cursor()
                cur.execute("SELECT tg_token, tg_chat_id FROM usuarios WHERE LOWER(username)='admin' LIMIT 1")
                row = cur.fetchone()
                if row and row[0] and row[1]:
                    tg_tok, tg_cid = row[0], row[1]
            if tg_tok and tg_cid:
                ahora_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                msg = (
                    f"🚨 <b>ALERTA DE SEGURIDAD — El Minero Gris</b>\n"
                    f"<b>Evento:</b> {titulo}\n"
                    f"<b>Detalle:</b> {detalle}\n"
                    f"<b>IP:</b> <code>{ip or 'Desconocida'}</code>\n"
                    f"<b>Fecha UTC:</b> {ahora_str}"
                )
                enviar_telegram(tg_tok, tg_cid, msg)
        except Exception:
            pass
    t = threading.Thread(target=_enviar, daemon=True)
    t.start()

def _obtener_precio_btc():
    """Consulta múltiples orígenes globales en paralelo con timeout corto (3s) y toma la primera respuesta válida."""
    endpoints = [
        ("https://api.coinbase.com/v2/prices/BTC-USD/spot", lambda j: float(j['data']['amount'])),
        ("https://api.kraken.com/0/public/Ticker?pair=XBTUSD", lambda j: float(list(j['result'].values())[0]['c'][0])),
        ("https://mempool.space/api/v1/prices", lambda j: float(j['USD'])),
        ("https://blockchain.info/ticker", lambda j: float(j['USD']['last'])),
        ("https://api.binance.com/api/v3/ticker/price?symbol=BTCUSDT", lambda j: float(j['price'])),
        ("https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd", lambda j: float(j['bitcoin']['usd'])),
    ]

    def _fetch_one(item):
        url, parser = item
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'})
            with urllib.request.urlopen(req, timeout=2.5) as r:
                resp = r.read().decode('utf-8')
            precio = parser(json.loads(resp))
            if precio and precio > 1000.0:
                return round(precio, 2)
        except Exception:
            pass
        return None

    pool = ThreadPoolExecutor(max_workers=len(endpoints))
    try:
        futs = [pool.submit(_fetch_one, ep) for ep in endpoints]
        for f in as_completed(futs, timeout=3.2):
            try:
                val = f.result()
                if val and val > 1000.0:
                    return val
            except Exception:
                continue
    except Exception:
        pass
    finally:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
    return None

def _obtener_dificultad_btc():
    """Intenta obtener dificultad (T) y hashrate global (EH/s) de la red Bitcoin con respaldo múltiple."""
    # 1. Mempool.space
    try:
        req = urllib.request.Request(
            "https://mempool.space/api/v1/mining/hashrate/3d",
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        j = json.loads(urllib.request.urlopen(req, timeout=3.0).read().decode('utf-8'))
        diff = float(j.get('currentDifficulty') or 0)
        hr_red = float(j.get('currentHashrate') or 0)
        if diff > 0:
            dif_t = diff / 1_000_000_000_000
            ehs = round(hr_red / 1e18, 2) if hr_red > 0 else round(dif_t * 7.1583, 2)
            return round(dif_t, 2), ehs
    except Exception:
        pass

    # 2. Blockchain.info como respaldo
    try:
        req = urllib.request.Request(
            "https://blockchain.info/q/getdifficulty",
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        diff = float(urllib.request.urlopen(req, timeout=3.0).read().decode('utf-8').strip())
        if diff > 0:
            dif_t = diff / 1_000_000_000_000
            return round(dif_t, 2), round(dif_t * 7.1583, 2)
    except Exception:
        pass

    return None, None

def _obtener_recompensa_btc():
    """Calcula la recompensa por bloque según la altura actual (se ajusta sola en futuros Halvings)."""
    try:
        req = urllib.request.Request(
            "https://mempool.space/api/blocks/tip/height",
            headers={'User-Agent': 'Mozilla/5.0'}
        )
        altura = int(urllib.request.urlopen(req, timeout=2.5).read().decode('utf-8').strip())
        if altura > 0:
            halvings = altura // 210000
            return 50.0 / (2 ** halvings)
    except Exception:
        pass
    return None

def _cargar_cache_red_bd():
    """Carga el último precio y métricas reales de BTC desde config_global (compartido entre workers/reinicios)."""
    global cache_red
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url:
        return False
    con = None
    try:
        import psycopg2
        con = psycopg2.connect(db_url, connect_timeout=2)
        con.autocommit = True
        with con.cursor() as cur:
            cur.execute("SELECT valor FROM config_global WHERE clave = 'cache_red_btc'")
            row = cur.fetchone()
        if row and row[0]:
            obj = json.loads(row[0])
            precio = float(obj.get('precio') or 0)
            if precio > 1000.0:
                with _red_lock:
                    datos = cache_red['datos'].copy()
                    datos['precio'] = round(precio, 2)
                    if float(obj.get('dificultad_t') or 0) > 0:
                        datos['dificultad_t'] = float(obj['dificultad_t'])
                    if float(obj.get('recompensa') or 0) > 0:
                        datos['recompensa'] = float(obj['recompensa'])
                    if float(obj.get('red_ehs') or 0) > 0:
                        datos['red_ehs'] = float(obj['red_ehs'])
                    cache_red['datos'] = datos
                    cache_red['ultima_act'] = max(float(cache_red.get('ultima_act') or 0), float(obj.get('ts') or 0))
                    cache_red['bd_cargada'] = True
                return True
    except Exception:
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return False

def _guardar_cache_red_bd(datos, ts):
    """Persiste en PostgreSQL el último precio real de BTC para evitar valores falsos tras reinicios."""
    db_url = os.environ.get("DATABASE_URL", "")
    if not db_url or float(datos.get('precio') or 0) <= 1000.0:
        return
    con = None
    try:
        import psycopg2
        payload = json.dumps({
            'precio': datos['precio'],
            'dificultad_t': datos.get('dificultad_t'),
            'recompensa': datos.get('recompensa'),
            'red_ehs': datos.get('red_ehs'),
            'ts': ts
        })
        con = psycopg2.connect(db_url, connect_timeout=2)
        con.autocommit = True
        with con.cursor() as cur:
            cur.execute(
                "INSERT INTO config_global (clave, valor) VALUES ('cache_red_btc', %s) "
                "ON CONFLICT (clave) DO UPDATE SET valor = EXCLUDED.valor",
                (payload,)
            )
    except Exception:
        pass
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass

def _actualizar_datos_red_worker():
    global cache_red
    pool = ThreadPoolExecutor(max_workers=3)
    try:
        f_precio = pool.submit(_obtener_precio_btc)
        f_dif = pool.submit(_obtener_dificultad_btc)
        f_rec = pool.submit(_obtener_recompensa_btc)

        precio = None
        dif_t, red_ehs = None, None
        recomp = None
        try:
            precio = f_precio.result(timeout=4.0)
        except Exception:
            pass
        try:
            dif_t, red_ehs = f_dif.result(timeout=4.0)
        except Exception:
            pass
        try:
            recomp = f_rec.result(timeout=4.0)
        except Exception:
            pass

        ahora = time.time()
        with _red_lock:
            datos = cache_red['datos'].copy()
            if precio is not None and precio > 1000.0:
                datos['precio'] = precio
            if dif_t is not None:
                datos['dificultad_t'] = dif_t
                datos['red_ehs'] = red_ehs
            if recomp is not None:
                datos['recompensa'] = recomp
            cache_red['datos'] = datos
            if precio is not None and precio > 1000.0:
                cache_red['ultima_act'] = ahora
            cache_red['bd_cargada'] = True
        _guardar_cache_red_bd(datos, ahora)
    except Exception as e:
        print(f"[Red BTC] Error worker fondo: {e}")
    finally:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        with _red_lock:
            if cache_red.get('ultima_act', 0) == 0.0:
                cache_red['ultima_act'] = time.time()
            cache_red['actualizando'] = False

def iniciar_warmup_red():
    """Pre-carga precio BTC y dificultad desde BD y APIs en segundo plano al iniciar el worker."""
    global cache_red
    _cargar_cache_red_bd()
    if not cache_red.get('actualizando', False):
        cache_red['actualizando'] = True
        cache_red['actualizando_ts'] = time.time()
        try:
            hilo = threading.Thread(target=_actualizar_datos_red_worker, daemon=True)
            hilo.start()
        except Exception:
            cache_red['actualizando'] = False

def obtener_datos_red():
    global cache_red
    if not cache_red.get('bd_cargada', False):
        _cargar_cache_red_bd()
        cache_red['bd_cargada'] = True

    ahora = time.time()
    precio_actual = float(cache_red['datos'].get('precio') or 0)
    ult = float(cache_red.get('ultima_act') or 0.0)
    act_ts = float(cache_red.get('actualizando_ts') or 0.0)
    en_curso = bool(cache_red.get('actualizando', False)) and (ahora - act_ts < 20.0)

    if (precio_actual <= 1000.0 or ult == 0.0 or (ahora - ult > 120)) and not en_curso:
        cache_red['actualizando'] = True
        cache_red['actualizando_ts'] = ahora
        try:
            hilo = threading.Thread(target=_actualizar_datos_red_worker, daemon=True)
            hilo.start()
        except Exception:
            cache_red['actualizando'] = False

    return cache_red['datos']

def obtener_codigo_agente_configurado(api_k, sub):
    with open('agente.py', 'r', encoding='utf-8') as f:
        codigo_base = f.read()
    version_hash = hashlib.sha256(codigo_base.encode('utf-8')).hexdigest()[:12]
    codigo = codigo_base.replace('API_KEY = "TU_API_KEY_AQUI"', f'API_KEY = "{api_k}"')
    codigo = codigo.replace('SUBNET = "192.168.0"', f'SUBNET = "{sub}"')
    codigo = codigo.replace('SUBNET_DEFECTO = "192.168.0"', f'SUBNET_DEFECTO = "{sub}"')
    codigo = codigo.replace('VERSION_AGENTE = "LOCAL"', f'VERSION_AGENTE = "{version_hash}"')
    return codigo, version_hash

def render_seguro(nombre_archivo, **contexto):
    try:
        return render_template(nombre_archivo, **contexto)
    except TemplateNotFound:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        rutas_posibles = [
            os.path.join(base_dir, 'templates', nombre_archivo),
            os.path.join(base_dir, nombre_archivo),
            os.path.join(base_dir, 'templates', 'detalle.html'),
            os.path.join(base_dir, 'detalle.html')
        ]
        for ruta in rutas_posibles:
            if os.path.exists(ruta):
                with open(ruta, 'r', encoding='utf-8') as f:
                    return render_template_string(f.read(), **contexto)
        html_fallback = """
        {% extends "layout.html" %}
        {% block content %}
        <div style="background:var(--bg-card);padding:30px;border-radius:8px;border:1px solid var(--border-color);text-align:center;">
            <h2>{{ titulo | default('Sección activa') }}</h2>
            <p style="color:var(--text-muted);">El archivo <b>{{ archivo }}</b> no se encontró dentro de la carpeta <code>templates/</code> en GitHub.</p>
        </div>
        {% endblock %}
        """
        return render_template_string(html_fallback, archivo=nombre_archivo, **contexto)

_geo_cache = {}

def obtener_ubicacion_ip(ip_str, req=None):
    """Retorna 'Ciudad, País' a partir de Cloudflare o consulta IP Geolocation rápida con caché."""
    if not ip_str or ip_str in ('127.0.0.1', 'localhost', '::1', 'unknown'):
        return 'Red Local / Privada'
    
    # 1. Cabeceras directas de Cloudflare (solo si contiene ciudad y país)
    if req:
        cf_city = (req.headers.get('CF-IPCity') or '').strip()
        cf_country = (req.headers.get('CF-IPCountry') or '').strip()
        if cf_city and cf_country:
            return f"{cf_city}, {cf_country}"

    # 2. Caché en memoria
    if ip_str in _geo_cache:
        return _geo_cache[ip_str]
        
    # 3. Consulta de geolocalización IP (ip-api.com) con timeout estricto de 1.5s
    try:
        url = f"http://ip-api.com/json/{ip_str}?fields=status,country,city,countryCode"
        req_obj = urllib.request.Request(url, headers={'User-Agent': 'ElMineroGris/2.0'})
        with urllib.request.urlopen(req_obj, timeout=1.5) as r:
            data = json.loads(r.read().decode('utf-8'))
            if data.get('status') == 'success':
                ciudad = (data.get('city') or '').strip()
                pais = (data.get('country') or data.get('countryCode') or '').strip()
                loc = f"{ciudad}, {pais}".strip(', ') if (ciudad or pais) else 'Ubicación Desconocida'
                _geo_cache[ip_str] = loc
                return loc
    except Exception:
        pass

    # 4. Fallback si solo tenemos país de Cloudflare
    if req:
        cf_country = (req.headers.get('CF-IPCountry') or '').strip()
        if cf_country:
            _geo_cache[ip_str] = cf_country
            return cf_country
        
    return 'Ubicación Desconocida'

# Mapeo exhaustivo de códigos técnicos de modelos (ej. SM-A107M) a nombres comerciales amigables (ej. Samsung Galaxy A10s)
SAMSUNG_MODELOS = {
    # Serie Galaxy A
    'SM-A015': 'Samsung Galaxy A01',
    'SM-A022': 'Samsung Galaxy A02',
    'SM-A025': 'Samsung Galaxy A02s',
    'SM-A032': 'Samsung Galaxy A03 Core',
    'SM-A035': 'Samsung Galaxy A03',
    'SM-A037': 'Samsung Galaxy A03s',
    'SM-A042': 'Samsung Galaxy A04e',
    'SM-A045': 'Samsung Galaxy A04',
    'SM-A047': 'Samsung Galaxy A04s',
    'SM-A055': 'Samsung Galaxy A05',
    'SM-A057': 'Samsung Galaxy A05s',
    'SM-A105': 'Samsung Galaxy A10',
    'SM-A107': 'Samsung Galaxy A10s',
    'SM-A115': 'Samsung Galaxy A11',
    'SM-A125': 'Samsung Galaxy A12',
    'SM-A127': 'Samsung Galaxy A12 Nacho',
    'SM-A135': 'Samsung Galaxy A13',
    'SM-A136': 'Samsung Galaxy A13 5G',
    'SM-A137': 'Samsung Galaxy A13',
    'SM-A145': 'Samsung Galaxy A14',
    'SM-A146': 'Samsung Galaxy A14 5G',
    'SM-A155': 'Samsung Galaxy A15',
    'SM-A156': 'Samsung Galaxy A15 5G',
    'SM-A205': 'Samsung Galaxy A20',
    'SM-A207': 'Samsung Galaxy A20s',
    'SM-A217': 'Samsung Galaxy A21s',
    'SM-A225': 'Samsung Galaxy A22',
    'SM-A226': 'Samsung Galaxy A22 5G',
    'SM-A235': 'Samsung Galaxy A23',
    'SM-A236': 'Samsung Galaxy A23 5G',
    'SM-A245': 'Samsung Galaxy A24',
    'SM-A256': 'Samsung Galaxy A25 5G',
    'SM-A305': 'Samsung Galaxy A30',
    'SM-A307': 'Samsung Galaxy A30s',
    'SM-A315': 'Samsung Galaxy A31',
    'SM-A325': 'Samsung Galaxy A32',
    'SM-A326': 'Samsung Galaxy A32 5G',
    'SM-A336': 'Samsung Galaxy A33 5G',
    'SM-A346': 'Samsung Galaxy A34 5G',
    'SM-A356': 'Samsung Galaxy A35 5G',
    'SM-A505': 'Samsung Galaxy A50',
    'SM-A507': 'Samsung Galaxy A50s',
    'SM-A515': 'Samsung Galaxy A51',
    'SM-A516': 'Samsung Galaxy A51 5G',
    'SM-A525': 'Samsung Galaxy A52',
    'SM-A526': 'Samsung Galaxy A52 5G',
    'SM-A528': 'Samsung Galaxy A52s 5G',
    'SM-A536': 'Samsung Galaxy A53 5G',
    'SM-A546': 'Samsung Galaxy A54 5G',
    'SM-A556': 'Samsung Galaxy A55 5G',
    'SM-A705': 'Samsung Galaxy A70',
    'SM-A715': 'Samsung Galaxy A71',
    'SM-A725': 'Samsung Galaxy A72',
    'SM-A736': 'Samsung Galaxy A73 5G',

    # Serie Galaxy S
    'SM-G970': 'Samsung Galaxy S10e',
    'SM-G973': 'Samsung Galaxy S10',
    'SM-G975': 'Samsung Galaxy S10+',
    'SM-G977': 'Samsung Galaxy S10 5G',
    'SM-G980': 'Samsung Galaxy S20',
    'SM-G981': 'Samsung Galaxy S20 5G',
    'SM-G985': 'Samsung Galaxy S20+',
    'SM-G986': 'Samsung Galaxy S20+ 5G',
    'SM-G988': 'Samsung Galaxy S20 Ultra',
    'SM-G990': 'Samsung Galaxy S21 FE',
    'SM-G991': 'Samsung Galaxy S21',
    'SM-G996': 'Samsung Galaxy S21+',
    'SM-G998': 'Samsung Galaxy S21 Ultra',
    'SM-S901': 'Samsung Galaxy S22',
    'SM-S906': 'Samsung Galaxy S22+',
    'SM-S908': 'Samsung Galaxy S22 Ultra',
    'SM-S911': 'Samsung Galaxy S23',
    'SM-S916': 'Samsung Galaxy S23+',
    'SM-S918': 'Samsung Galaxy S23 Ultra',
    'SM-S921': 'Samsung Galaxy S24',
    'SM-S926': 'Samsung Galaxy S24+',
    'SM-S928': 'Samsung Galaxy S24 Ultra',
    'SM-S711': 'Samsung Galaxy S23 FE',
    'SM-S721': 'Samsung Galaxy S24 FE',

    # Serie Galaxy Note
    'SM-N970': 'Samsung Galaxy Note 10',
    'SM-N975': 'Samsung Galaxy Note 10+',
    'SM-N980': 'Samsung Galaxy Note 20',
    'SM-N981': 'Samsung Galaxy Note 20 5G',
    'SM-N985': 'Samsung Galaxy Note 20 Ultra',
    'SM-N986': 'Samsung Galaxy Note 20 Ultra 5G',

    # Serie Galaxy Z (Flip & Fold)
    'SM-F700': 'Samsung Galaxy Z Flip',
    'SM-F707': 'Samsung Galaxy Z Flip 5G',
    'SM-F711': 'Samsung Galaxy Z Flip 3',
    'SM-F721': 'Samsung Galaxy Z Flip 4',
    'SM-F731': 'Samsung Galaxy Z Flip 5',
    'SM-F741': 'Samsung Galaxy Z Flip 6',
    'SM-F900': 'Samsung Galaxy Fold',
    'SM-F916': 'Samsung Galaxy Z Fold 2',
    'SM-F926': 'Samsung Galaxy Z Fold 3',
    'SM-F936': 'Samsung Galaxy Z Fold 4',
    'SM-F946': 'Samsung Galaxy Z Fold 5',
    'SM-F956': 'Samsung Galaxy Z Fold 6',
}

# Modelos Xiaomi / Redmi / POCO
XIAOMI_MODELOS = {
    '2201117': 'Xiaomi Redmi Note 11',
    '2312DRA50': 'Xiaomi Redmi Note 13 Pro',
    '23076RN4BI': 'Xiaomi Redmi 12',
    'M2003J15SC': 'Xiaomi Redmi Note 9',
    'M2101K6G': 'Xiaomi Redmi Note 10 Pro',
    '220333QAG': 'Xiaomi Redmi 10C',
    '2109119DG': 'Xiaomi 11 Lite 5G NE',
    '2210132G': 'Xiaomi 12T Pro',
    '23049PCD8G': 'POCO F5',
}

def resolver_modelo_comercial(raw_text):
    """
    Traduce códigos técnicos de hardware (ej. SM-A107M, 2201117PG) o cadenas de SO
    al nombre de modelo comercial limpio (ej. Samsung Galaxy A10s, iPhone 16 Pro Max, PC con Windows).
    """
    if not raw_text:
        return 'Dispositivo Web'
    
    s = str(raw_text).strip()
    s_l = s.lower()
    
    # 1. Búsqueda de códigos Samsung (ej: SM-A107M, SM-G981U, etc.)
    m_sm = re.search(r'\b(SM-[A-Z0-9]{4,6})\b', s, re.IGNORECASE)
    if m_sm:
        code = m_sm.group(1).upper()
        for k, v in SAMSUNG_MODELOS.items():
            if code.startswith(k):
                return v
        return f"Samsung Galaxy ({code})"
        
    # 2. Búsqueda de modelos Xiaomi / Redmi
    for k, v in XIAOMI_MODELOS.items():
        if k.lower() in s_l:
            return v
            
    # 3. Modelos Apple iPhone / iPad específicos o genéricos
    if 'iphone 16 pro max' in s_l:
        return 'iPhone 16 Pro Max'
    elif 'iphone 16 pro' in s_l:
        return 'iPhone 16 Pro'
    elif 'iphone 16 plus' in s_l:
        return 'iPhone 16 Plus'
    elif 'iphone 16' in s_l:
        return 'iPhone 16'
    elif 'iphone 15 pro max' in s_l:
        return 'iPhone 15 Pro Max'
    elif 'iphone 15 pro' in s_l:
        return 'iPhone 15 Pro'
    elif 'iphone 15' in s_l:
        return 'iPhone 15'
    elif 'iphone 14 pro max' in s_l:
        return 'iPhone 14 Pro Max'
    elif 'iphone 14 pro' in s_l:
        return 'iPhone 14 Pro'
    elif 'iphone 14 plus' in s_l:
        return 'iPhone 14 Plus'
    elif 'iphone 14' in s_l:
        return 'iPhone 14'
    elif 'iphone 13 pro max' in s_l:
        return 'iPhone 13 Pro Max'
    elif 'iphone 13 pro' in s_l:
        return 'iPhone 13 Pro'
    elif 'iphone 13' in s_l:
        return 'iPhone 13'
    elif 'iphone 12' in s_l:
        return 'iPhone 12'
    elif 'iphone 11' in s_l:
        return 'iPhone 11'
    elif 'ipad pro' in s_l:
        return 'iPad Pro'
    elif 'ipad air' in s_l:
        return 'iPad Air'
    elif 'ipad mini' in s_l:
        return 'iPad mini'
    elif 'ipad' in s_l:
        return 'Apple iPad'
    elif 'iphone' in s_l:
        m_ip = re.search(r'(iphone[^\;\)]*)', s, re.IGNORECASE)
        return m_ip.group(1).strip() if m_ip else 'Apple iPhone'
        
    # 4. Sistemas de escritorio
    if 'windows 10/11' in s_l or 'windows nt 10.0' in s_l or 'windows 11' in s_l or 'windows 10' in s_l:
        return 'PC con Windows'
    elif 'windows' in s_l:
        return 'PC con Windows'
    elif 'macintosh' in s_l or 'mac os' in s_l or 'mac (macos)' in s_l:
        return 'Apple Mac (macOS)'
    elif 'linux' in s_l:
        return 'PC con Linux'
        
    # 5. Android genérico
    if 'android' in s_l:
        m_par = re.search(r'android\s*\(([^\)]+)\)', s, re.IGNORECASE)
        if m_par:
            interior = m_par.group(1).strip()
            res_int = resolver_modelo_comercial(interior)
            if res_int != 'Dispositivo Web' and 'android' not in res_int.lower():
                return res_int
            return f"Android ({interior})"
        return 'Teléfono Android'
        
    return s

def desglosar_dispositivo_info(disp_str):
    """
    Desglosa una cadena de dispositivo (ej: 'Google Chrome en Android (SM-A107M)' o 'Chrome en Windows')
    en sus componentes limpios y profesionales:
    - modelo: 'Samsung Galaxy A10s' (título principal en negrita)
    - navegador: 'Google Chrome' (subtítulo en letras pequeñas)
    - icono: '📱' / '💻' / '📟'
    """
    raw = str(disp_str or '').strip()
    if not raw:
        return {'modelo': 'Dispositivo Seguro', 'navegador': 'Navegador Web', 'icono': '🌐'}
        
    raw_l = raw.lower()
    
    # 1. Detección del navegador
    nav = "Navegador Web"
    if "app el minero gris" in raw_l or "elminerogris-app" in raw_l:
        nav = "App El Minero Gris"
    elif "telegram" in raw_l:
        nav = "Telegram In-App"
    elif "instagram" in raw_l:
        nav = "Instagram In-App"
    elif "facebook" in raw_l or "fbav" in raw_l:
        nav = "Facebook In-App"
    elif "samsung internet" in raw_l or "samsungbrowser" in raw_l:
        nav = "Samsung Internet"
    elif "google chrome" in raw_l or "chrome" in raw_l or "crios" in raw_l:
        nav = "Google Chrome"
    elif "microsoft edge" in raw_l or "edg" in raw_l:
        nav = "Microsoft Edge"
    elif "opera" in raw_l or "opr" in raw_l:
        nav = "Opera"
    elif "firefox" in raw_l or "fxios" in raw_l:
        nav = "Mozilla Firefox"
    elif "safari" in raw_l:
        nav = "Apple Safari"
        
    # 2. Detección del modelo de hardware
    parte_hw = raw
    if " en " in raw:
        parte_hw = raw.split(" en ", 1)[1].strip()
    elif " · " in raw:
        parte_hw = raw.split(" · ", 1)[0].strip()
        
    modelo = resolver_modelo_comercial(parte_hw)
    if modelo in ('Dispositivo', 'Dispositivo Web'):
        modelo = resolver_modelo_comercial(raw)
        
    # 3. Asignación de ícono
    mod_l = modelo.lower()
    if 'ipad' in mod_l or 'tablet' in mod_l:
        ico = '📟'
    elif 'iphone' in mod_l or 'samsung' in mod_l or 'galaxy' in mod_l or 'xiaomi' in mod_l or 'redmi' in mod_l or 'android' in mod_l or 'pixel' in mod_l or 'motorola' in mod_l or 'teléfono' in mod_l:
        ico = '📱'
    elif 'windows' in mod_l or 'pc' in mod_l:
        ico = '💻'
    elif 'mac' in mod_l:
        ico = '🖥️'
    elif 'linux' in mod_l:
        ico = '🐧'
    else:
        ico = '🌐'
        
    return {
        'modelo': modelo,
        'navegador': nav,
        'icono': ico
    }

def parsear_dispositivo(ua_string, client_hint=None):
    """
    Genera un nombre detallado y profesional de dispositivo, navegador y sistema operativo.
    Soporta discriminación exacta de iPhone, iPad, Samsung Galaxy (resuelve SM-XXXX a nombre comercial),
    Android, Chrome, Safari, Firefox, Edge, etc.
    """
    ua = str(ua_string or "")
    ua_l = ua.lower()
    
    # 1. Si el cliente envió un indicio de hardware específico (detectado vía JS)
    hint_clean = str(client_hint or "").strip()
    
    # 2. Detección de Sistema y Dispositivo
    os_name = "Dispositivo"
    
    if hint_clean and ("iphone" in hint_clean.lower() or "ipad" in hint_clean.lower() or "galaxy" in hint_clean.lower() or "pixel" in hint_clean.lower() or "sm-" in hint_clean.lower()):
        os_name = resolver_modelo_comercial(hint_clean)
    elif "ipad" in ua_l or ("macintosh" in ua_l and "mobile" in ua_l):
        os_name = "Apple iPad"
    elif "iphone" in ua_l:
        os_name = "Apple iPhone"
    elif "android" in ua_l:
        m = re.search(r'android\s+[\d\.]+;\s*([^;\)]+)', ua, re.IGNORECASE)
        if m and m.group(1):
            modelo_raw = m.group(1).strip()
            if "build" in modelo_raw.lower():
                modelo_raw = modelo_raw.split("Build")[0].strip()
            os_name = resolver_modelo_comercial(modelo_raw)
        else:
            os_name = "Teléfono Android"
    elif "windows nt 10.0" in ua_l or "windows 11" in ua_l:
        os_name = "PC con Windows"
    elif "windows" in ua_l:
        os_name = "PC con Windows"
    elif "macintosh" in ua_l or "mac os x" in ua_l:
        os_name = "Apple Mac (macOS)"
    elif "linux" in ua_l:
        os_name = "PC con Linux"

    # 3. Detección precisa de Navegador o App
    browser = "Navegador Web"
    if "elminerogris-app" in ua_l:
        browser = "App El Minero Gris"
    elif "telegram" in ua_l:
        browser = "Telegram In-App"
    elif "instagram" in ua_l:
        browser = "Instagram In-App"
    elif "fbav" in ua_l or "fban" in ua_l:
        browser = "Facebook In-App"
    elif "crios/" in ua_l:
        browser = "Google Chrome"
    elif "fxios/" in ua_l:
        browser = "Mozilla Firefox"
    elif "edgios/" in ua_l or "edg/" in ua_l:
        browser = "Microsoft Edge"
    elif "opios/" in ua_l or "opr/" in ua_l or "opera" in ua_l:
        browser = "Opera"
    elif "samsungbrowser/" in ua_l:
        browser = "Samsung Internet"
    elif "chrome/" in ua_l and "safari/" in ua_l:
        browser = "Google Chrome"
    elif "safari/" in ua_l and "chrome" not in ua_l:
        browser = "Apple Safari"
    elif "firefox/" in ua_l:
        browser = "Mozilla Firefox"

    return f"{browser} en {os_name}"

def fijar_cookie_dispositivo(resp, raw_token):
    """Establece la cookie persistente para Dispositivos de Confianza con alcance de dominio seguro."""
    from flask import request
    import os
    host_c = (request.host or '').split(':')[0].lower()
    cookie_domain = '.elminerogris.com' if 'elminerogris.com' in host_c else None
    resp.set_cookie(
        'emg_trusted_device', raw_token,
        max_age=400 * 86400,
        httponly=True,
        secure=bool(os.environ.get("RENDER") or os.environ.get("DATABASE_URL")),
        samesite='Lax',
        path='/',
        domain=cookie_domain
    )
    return resp

def limpiar_cookie_dispositivo(resp, limpiar_sesion=False):
    """Elimina la cookie persistente de Dispositivo Seguro (y opcionalmente la de sesión) en host y dominio raíz."""
    from flask import request
    host_c = (request.host or '').split(':')[0].lower()
    cookie_domain = '.elminerogris.com' if 'elminerogris.com' in host_c else None
    resp.delete_cookie('emg_trusted_device', path='/', domain=cookie_domain)
    resp.delete_cookie('emg_trusted_device', path='/')
    if limpiar_sesion:
        resp.delete_cookie('session', path='/', domain=cookie_domain)
        resp.delete_cookie('session', path='/')
    return resp

def enmascarar_email(email_str):
    """Enmascara un correo para visualización segura (ej: c***o@gmail.com)."""
    s = str(email_str or "").strip()
    if "@" not in s:
        return s
    usuario, dominio = s.split("@", 1)
    if len(usuario) <= 2:
        u_mask = usuario[0] + "*"
    else:
        u_mask = usuario[0] + "*" * (len(usuario) - 2) + usuario[-1]
    return f"{u_mask}@{dominio}"

_aviso_capacidad_lock = threading.Lock()
_aviso_capacidad_cache = {}


_DOMINIOS_EMAIL_DESECHABLES = {
    "10minutemail.com", "10minutemail.net", "10minutemail.org", "20minutemail.com",
    "33mail.com", "anonbox.net", "burnermail.io", "crazymailing.com", "discard.email",
    "dispostable.com", "dropmail.me", "emailondeck.com", "fakeinbox.com",
    "fakemailgenerator.com", "getairmail.com", "getnada.com", "guerrillamail.biz",
    "guerrillamail.com", "guerrillamail.de", "guerrillamail.net", "guerrillamail.org",
    "guerrillamailblock.com", "harakirimail.com", "inboxalias.com", "inboxbear.com",
    "incognitomail.org", "jetable.org", "mailcatch.com", "maildrop.cc",
    "mailinator.com", "mailinator.net", "mailinator.org", "mailnesia.com",
    "mailsac.com", "mintemail.com", "moakt.com", "mohmal.com", "mytemp.email",
    "nada.email", "pokemail.net", "sharklasers.com", "spam4.me", "spamgourmet.com",
    "temp-mail.com", "temp-mail.io", "temp-mail.org", "tempail.com", "tempemail.co",
    "tempinbox.com", "tempmail.com", "tempmail.dev", "tempmail.net", "tempmail.plus",
    "tempmailo.com", "throwawaymail.com", "tmpmail.net", "tmpmail.org", "tmail.ws",
    "trashmail.at", "trashmail.com", "trashmail.io", "trashmail.me", "trashmail.net",
    "trashmail.ws", "wegwerfmail.de", "yopmail.com", "yopmail.fr", "yopmail.net"
}

_PROVEEDORES_PLUS_TAG = {
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "live.com",
    "msn.com", "icloud.com", "me.com", "mac.com", "yahoo.com", "ymail.com",
    "proton.me", "protonmail.com", "pm.me", "fastmail.com"
}


def es_email_desechable(email_str):
    """Detecta dominios temporales o desechables conocidos para evitar cuentas basura."""
    em = str(email_str or "").strip().lower()
    if "@" not in em:
        return False
    dom = em.split("@", 1)[1].strip(".")
    if not dom:
        return False
    if dom in _DOMINIOS_EMAIL_DESECHABLES:
        return True
    for d_ban in _DOMINIOS_EMAIL_DESECHABLES:
        if dom.endswith("." + d_ban):
            return True
    return False


def normalizar_email_canonico(email_str):
    """Normaliza alias (+tag y puntos en Gmail) para impedir granjas repetidas de cuentas Trial."""
    em = str(email_str or "").strip().lower()
    if "@" not in em:
        return em
    local, dom = em.split("@", 1)
    dom = dom.strip()
    if dom == "googlemail.com":
        dom = "gmail.com"
    if dom in _PROVEEDORES_PLUS_TAG and "+" in local:
        local = local.split("+", 1)[0]
    if dom == "gmail.com":
        local = local.replace(".", "")
    return f"{local}@{dom}"


def email_ya_registrado(cur, email_str, excluir_username=None):
    """Verifica si un correo exacto o alias equivalente (+tag / Gmail dots) ya existe en otra cuenta."""
    em = str(email_str or "").strip().lower()
    if not em or "@" not in em:
        return False
    if excluir_username:
        cur.execute(
            "SELECT id FROM usuarios WHERE LOWER(email)=LOWER(%s) AND LOWER(username) != LOWER(%s) LIMIT 1",
            (em, excluir_username)
        )
    else:
        cur.execute("SELECT id FROM usuarios WHERE LOWER(email)=LOWER(%s) LIMIT 1", (em,))
    if cur.fetchone():
        return True

    canon = normalizar_email_canonico(em)
    dom = em.split("@", 1)[1].strip()
    dominios_q = ["@gmail.com", "@googlemail.com"] if dom in ("gmail.com", "googlemail.com") else [f"@{dom}"]
    clausula_dom = " OR ".join(["LOWER(email) LIKE %s" for _ in dominios_q])
    params = [f"%{d}" for d in dominios_q]
    sql = f"SELECT username, email FROM usuarios WHERE email != '' AND ({clausula_dom})"
    if excluir_username:
        sql += " AND LOWER(username) != LOWER(%s)"
        params.append(excluir_username)
    cur.execute(sql, tuple(params))
    for row in (cur.fetchall() or []):
        em_row = row.get("email") if isinstance(row, dict) else (row[1] if len(row) > 1 else "")
        if em_row and normalizar_email_canonico(em_row) == canon:
            return True
    return False


def email_transporte_activo():
    """Retorna True si hay al menos un proveedor de envío de correo configurado (HTTPS o SMTP)."""
    if os.environ.get("RESEND_API_KEY", "").strip():
        return True
    if os.environ.get("BREVO_API_KEY", "").strip():
        return True
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    return bool(smtp_host and smtp_user and smtp_pass)


def enviar_email_codigo_async(email_dest, codigo, username=""):
    """Despacha el OTP de verificación de correo en segundo plano para no frenar el registro."""
    if not email_dest or not codigo:
        return
    threading.Thread(
        target=enviar_email_codigo,
        args=(email_dest, codigo, username),
        daemon=True
    ).start()


def enviar_email_recuperacion(email_dest, codigo, username=""):
    """Envía código temporal de 6 dígitos para restablecer contraseña al correo verificado."""
    if not email_dest or not codigo:
        return False
    u_show = html.escape(str(username or "Minero"))
    asunto = f"Código de recuperación: {codigo} — El Minero Gris"
    html_content = f"""
    <div style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif; background:#090b12; color:#f8fafc; padding:32px 16px;">
      <div style="max-width:520px; margin:0 auto; background:#111420; border:1px solid #1e293b; border-radius:14px; overflow:hidden; box-shadow:0 12px 30px rgba(0,0,0,0.45);">
        <div style="background:linear-gradient(135deg, #1d4ed8, #0284c7); padding:20px 24px;">
          <h2 style="margin:0; font-size:18px; color:#fff; letter-spacing:0.4px;">🔑 EL MINERO GRIS</h2>
          <p style="margin:4px 0 0 0; font-size:12px; color:#dbeafe;">Recuperación Segura de Contraseña</p>
        </div>
        <div style="padding:26px 24px;">
          <p style="margin-top:0; font-size:15px; color:#e2e8f0;">Hola <b>{u_show}</b>,</p>
          <p style="font-size:14px; line-height:1.6; color:#94a3b8;">
            Usa este código de <b>6 dígitos</b> para restablecer la contraseña de tu cuenta:
          </p>
          <div style="margin:22px 0; text-align:center;">
            <div style="display:inline-block; background:#0a0e1a; border:2px dashed #38bdf8; border-radius:12px; padding:14px 28px;">
              <span style="font-family:'Courier New', monospace; font-size:30px; font-weight:800; letter-spacing:7px; color:#38bdf8;">{codigo}</span>
            </div>
          </div>
          <p style="font-size:13px; color:#94a3b8; line-height:1.5;">
            Este código vence en <b>10 minutos</b>. Si no solicitaste recuperar tu contraseña, ignora este mensaje; tu cuenta sigue protegida.
          </p>
        </div>
      </div>
    </div>
    """
    texto_plano = (
        f"El Minero Gris — Recuperación de Contraseña\n\n"
        f"Hola {username or 'Minero'},\n\n"
        f"Tu código de recuperación de 6 dígitos es: {codigo}\n"
        f"Válido por 10 minutos.\n"
        f"Si no solicitaste este cambio, ignora este correo."
    )
    return _enviar_smtp_email(
        email_dest,
        asunto,
        html_content,
        texto_plano,
        log_dev_msg=f"⚠️ [DEV MODE - EMAIL RECOVERY NO CONFIGURADO] Código recuperación para '{username}' ({email_dest}): {codigo}",
    )


def _enviar_smtp_email(email_dest, asunto, html_content, texto_plano, log_dev_msg=""):
    """Envía correo HTML + texto plano usando HTTPS API (Resend/Brevo en puerto 443) o fallback SMTP."""
    if not email_dest:
        return False

    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    brevo_key = os.environ.get("BREVO_API_KEY", "").strip()
    smtp_host = os.environ.get("SMTP_HOST", "").strip()
    smtp_port = a_int_seguro(os.environ.get("SMTP_PORT", "587"), 587)
    smtp_user = os.environ.get("SMTP_USER", "").strip()
    smtp_pass = os.environ.get("SMTP_PASS", "").strip()
    default_from = os.environ.get("MAIL_FROM", "").strip() or os.environ.get("SMTP_FROM", "").strip()
    smtp_from = default_from or f"El Minero Gris <{smtp_user or 'no-reply@elminerogris.com'}>"

    if resend_key:
        try:
            payload = json.dumps({
                "from": smtp_from,
                "to": [email_dest],
                "subject": asunto,
                "html": html_content,
                "text": texto_plano,
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://api.resend.com/emails",
                data=payload,
                headers={
                    "Authorization": f"Bearer {resend_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "ElMineroGris/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= getattr(resp, "status", 200) < 300:
                    return True
        except Exception as e:
            print(f"[RESEND ERR] No se pudo enviar correo a {email_dest}: {e}")
            if not brevo_key and (not smtp_host or not smtp_user or not smtp_pass):
                return False

    if brevo_key:
        try:
            m_addr = re.match(r"^\s*(.*?)\s*<\s*([^<>\s]+@[^<>\s]+)\s*>\s*$", smtp_from)
            sender_name = (m_addr.group(1).strip().strip('"') or "El Minero Gris") if m_addr else "El Minero Gris"
            sender_email = m_addr.group(2).strip() if m_addr else (smtp_from if "@" in smtp_from else "no-reply@elminerogris.com")
            payload = json.dumps({
                "sender": {"name": sender_name, "email": sender_email},
                "to": [{"email": email_dest}],
                "subject": asunto,
                "htmlContent": html_content,
                "textContent": texto_plano,
            }).encode("utf-8")
            req = urllib.request.Request(
                "https://api.brevo.com/v3/smtp/email",
                data=payload,
                headers={
                    "api-key": brevo_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                    "User-Agent": "ElMineroGris/1.0",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if 200 <= getattr(resp, "status", 200) < 300:
                    return True
        except Exception as e:
            print(f"[BREVO ERR] No se pudo enviar correo a {email_dest}: {e}")
            if not smtp_host or not smtp_user or not smtp_pass:
                return False

    if not smtp_host or not smtp_user or not smtp_pass:
        if log_dev_msg:
            print(log_dev_msg)
        return True

    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = asunto
        msg["From"] = smtp_from
        msg["To"] = email_dest
        msg.attach(MIMEText(texto_plano, "plain", "utf-8"))
        msg.attach(MIMEText(html_content, "html", "utf-8"))

        if smtp_port == 465:
            with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=8) as server:
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_from, [email_dest], msg.as_string())
        else:
            with smtplib.SMTP(smtp_host, smtp_port, timeout=8) as server:
                server.starttls()
                server.login(smtp_user, smtp_pass)
                server.sendmail(smtp_from, [email_dest], msg.as_string())
        return True
    except Exception as e:
        print(f"❌ Error enviando email a {email_dest}: {e}")
        return False


def enviar_email_codigo(email_dest, codigo, username=""):
    """
    Envía un código OTP de 6 dígitos por correo usando SMTP configurado.
    """
    if not email_dest or not codigo:
        return False

    asunto = f"🔐 Código de Verificación: {codigo} — El Minero Gris"
    u_safe = html.escape(str(username or "Minero"))

    html_content = f"""
    <!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"></head>
    <body style="margin:0; padding:20px; font-family:'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color:#0b1320; color:#e2e8f0;">
      <div style="max-width:520px; margin:0 auto; background:#111b2b; border-radius:12px; border:1px solid #1e293b; overflow:hidden; box-shadow:0 10px 25px rgba(0,0,0,0.5);">
        <div style="background:linear-gradient(135deg, #0f172a 0%, #1e293b 100%); padding:25px; text-align:center; border-bottom:1px solid #334155;">
          <h1 style="margin:0; font-size:22px; color:#38bdf8; letter-spacing:1px;">⚡ EL MINERO GRIS</h1>
          <p style="margin:6px 0 0 0; font-size:13px; color:#94a3b8;">Monitoreo Profesional de Minería ASIC</p>
        </div>
        <div style="padding:30px 25px;">
          <p style="margin-top:0; font-size:15px; color:#f1f5f9;">¡Hola, <b>{u_safe}</b>!</p>
          <p style="font-size:14px; line-height:1.6; color:#cbd5e1;">Gracias por registrarte en <b>El Minero Gris</b>. Para activar tu cuenta y proteger el acceso a tus mineros, ingresa el siguiente código de verificación:</p>
          <div style="text-align:center; margin:30px 0;">
            <div style="display:inline-block; background:#0f172a; border:2px solid #38bdf8; border-radius:10px; padding:15px 35px; font-size:32px; font-weight:bold; letter-spacing:8px; color:#38bdf8; font-family:monospace; box-shadow:0 0 20px rgba(56,189,248,0.25);">
              {codigo}
            </div>
            <p style="margin:10px 0 0 0; font-size:12px; color:#94a3b8;">⏱️ Válido durante 15 minutos</p>
          </div>
          <p style="font-size:13px; color:#94a3b8; line-height:1.5;">Si tú no solicitaste este registro, puedes ignorar este mensaje de forma segura; la cuenta no podrá activarse sin este código.</p>
        </div>
        <div style="background:#0b1320; padding:15px 25px; text-align:center; border-top:1px solid #1e293b; font-size:11px; color:#64748b;">
          El Minero Gris · Plataforma de Control & Telemetría ASIC · Santa Cruz, Bolivia
        </div>
      </div>
    </body>
    </html>
    """

    texto_plano = (
        f"El Minero Gris — Código de Verificación\n\n"
        f"Hola {username or 'Minero'},\n\n"
        f"Tu código de verificación para activar tu cuenta es: {codigo}\n\n"
        f"Este código expira en 15 minutos.\n\n"
        f"Si no solicitaste este código, ignora este mensaje."
    )

    return _enviar_smtp_email(
        email_dest,
        asunto,
        html_content,
        texto_plano,
        log_dev_msg=f"⚠️ [DEV MODE - SMTP NO CONFIGURADO] Código para '{username}' ({email_dest}): {codigo}",
    )


def notificar_capacidad_web_async(email_dest, username="", motivo="registro", limite_asics=3, tg_token="", tg_chat_id=""):
    """
    Envía fuera de la app (correo y/o Telegram) la guía para gestionar saldo USDT y ampliar capacidad en la web.
    Aplica enfriamiento en memoria para no repetir envíos dentro de 24 horas.
    """
    un_key = f"{str(username or email_dest or '').strip().lower()}:{motivo}"
    ahora_ts = time.time()
    with _aviso_cap_lock:
        prev_ts = _aviso_capacidad_cache.get(un_key, 0.0)
        if ahora_ts - prev_ts < 86400.0:
            return False
        _aviso_capacidad_cache[un_key] = ahora_ts
        if len(_aviso_capacidad_cache) > 5000:
            corte = ahora_ts - 86400.0
            for k_old in [k for k, v in _aviso_capacidad_cache.items() if v < corte]:
                _aviso_capacidad_cache.pop(k_old, None)

    u_disp = str(username or "Minero").strip() or "Minero"
    u_html = html.escape(u_disp)
    url_planes = "https://elminerogris.com/plan"

    if motivo == "limite":
        asunto = f"⚡ Alcanzaste el límite de {limite_asics} ASICs — Protege toda tu flota en El Minero Gris"
        intro = (
            f"Tu cuenta alcanzó el máximo actual de <b>{int(limite_asics)} equipo(s) ASIC</b> y tus equipos adicionales quedaron sin monitoreo ni Watchdog 24/7. "
            "Amplía tu capacidad en minutos desde <b>$4.99 USDT/mes</b> (o <b>$6.55/mes</b> en Plan Pro 6 meses para 20 ASICs: Corte Térmico Hydro, Racks y Hosting desde $0.40/ASIC frente a $0.60–$2.00/ASIC del mercado) "
            "recargando directo con <b>USDT (BEP20, Solana o TRC20)</b> en nuestro portal web."
        )
        tg_txt = (
            f"⚡ <b>Límite de capacidad alcanzado ({int(limite_asics)} ASICs)</b>\n"
            f"Hola <b>{u_html}</b>, para proteger el resto de tu flota con Watchdog 24/7 y Corte Térmico, recarga USDT directo en la web (desde $4.99/mes · BEP20 ~$0.15 fee):\n"
            f"👉 <a href=\"{url_planes}\">{url_planes}</a>\n"
            f"<i>Los días pagados se acumulan y todo se refleja al instante en tu app móvil.</i>"
        )
    elif motivo == "registro_trial":
        asunto = "⚡ Activo: 7 días de Nivel Pro (20 ASICs) por $0 — El Minero Gris"
        intro = (
            f"Tu cuenta arrancó automáticamente con <b>7 días completos de Prueba Pro (hasta {int(limite_asics)} ASICs)</b> "
            "sin tarjeta ni compromisos: tienes desbloqueados <b>Watchdog 24/7, Corte Térmico Hydro, Mapa de Racks, "
            "Links/Cuentas de Hosting e Historial de 30 días</b>.<br><br>"
            "Al terminar los 7 días, nunca perderás tu configuración ni tus máquinas: volverás automáticamente al nivel "
            "<b>Gratis (3 ASICs)</b> o podrás continuar desde <b>~$0.14 USDT/día</b> (Inicio 10 ASICs) o "
            "<b>~$0.22 USDT/día</b> (Pro 20 ASICs en plan semestral)."
        )
        tg_txt = ""
    else:
        asunto = "⚡ Bienvenido a El Minero Gris — Gestiona y protege tu flota ASIC"
        intro = (
            f"Tu cuenta ya incluye monitoreo para hasta <b>{int(limite_asics)} equipo(s) ASIC gratis para siempre</b>. "
            "Cuando necesites conectar más máquinas, Watchdog 24/7 o Corte Térmico automático, puedes ampliar desde <b>$4.99 USDT/mes (~$0.14/día)</b> en nuestro portal web "
            "(BEP20, Solana o TRC20) y tus días activos se acumulan automáticamente en tu app móvil."
        )
        tg_txt = ""

    html_content = f"""
    <!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"></head>
    <body style="margin:0; padding:20px; font-family:'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color:#0b1320; color:#e2e8f0;">
      <div style="max-width:540px; margin:0 auto; background:#111b2b; border-radius:12px; border:1px solid #1e293b; overflow:hidden;">
        <div style="background:linear-gradient(135deg, #0f172a 0%, #1e293b 100%); padding:22px 25px; text-align:center; border-bottom:1px solid #334155;">
          <h1 style="margin:0; font-size:21px; color:#38bdf8; letter-spacing:1px;">⚡ EL MINERO GRIS</h1>
          <p style="margin:6px 0 0 0; font-size:12.5px; color:#94a3b8;">Gestión de Flota &amp; Telemetría ASIC</p>
        </div>
        <div style="padding:26px 25px;">
          <p style="margin-top:0; font-size:15px; color:#f1f5f9;">Hola, <b>{u_html}</b>:</p>
          <p style="font-size:14px; line-height:1.6; color:#cbd5e1;">{intro}</p>
          <div style="text-align:center; margin:26px 0;">
            <a href="{url_planes}" style="display:inline-block; background:#10b981; color:#042f2e; text-decoration:none; font-weight:700; font-size:14px; padding:12px 24px; border-radius:8px;">
              Ampliar Capacidad con USDT
            </a>
          </div>
          <p style="font-size:12.5px; color:#94a3b8; line-height:1.5;">Enlace directo: <span style="color:#38bdf8;">{url_planes}</span><br>Todo lo que actives en la web se sincroniza automáticamente con tu app móvil.</p>
        </div>
      </div>
    </body>
    </html>
    """
    texto_plano = (
        f"El Minero Gris\n\nHola {u_disp},\n\n"
        f"Amplía la capacidad de tu flota desde $4.99 USDT/mes (Watchdog 24/7, Corte Térmico y Racks; desde $0.40/ASIC frente a $0.60-$2.00/ASIC del mercado) directamente desde nuestra web oficial:\n"
        f"{url_planes}\n\nTodo cambio se sincroniza automáticamente en la app."
    )

    def _worker():
        if email_dest and email_transporte_activo():
            _enviar_smtp_email(email_dest, asunto, html_content, texto_plano)
        if tg_txt and tg_token and tg_chat_id:
            try:
                enviar_telegram(tg_token, tg_chat_id, tg_txt)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return True


def notificar_vencimiento_plan_async(email_dest, username="", plan_actual="Prueba Pro", dias_rest=1, limite_asics=20, tg_token="", tg_chat_id=""):
    """
    Envía recordatorio de vencimiento a 72h y 24h (Aversión a la Pérdida / Reverse Trial PLG).
    Aplica enfriamiento de 48 horas por hito en caché en memoria (sin crear tablas nuevas en BD).
    """
    u_disp = str(username or "Minero").strip() or "Minero"
    hito = "exp_24h" if int(dias_rest) <= 1 else "exp_72h"
    un_key = f"{u_disp.lower()}:{hito}"
    ahora_ts = time.time()
    with _aviso_cap_lock:
        prev_ts = _aviso_capacidad_cache.get(un_key, 0.0)
        if ahora_ts - prev_ts < 172800.0:
            return False
        _aviso_capacidad_cache[un_key] = ahora_ts
        if len(_aviso_capacidad_cache) > 5000:
            corte = ahora_ts - 172800.0
            for k_old in [k for k, v in _aviso_capacidad_cache.items() if v < corte]:
                _aviso_capacidad_cache.pop(k_old, None)

    u_html = html.escape(u_disp)
    url_planes = "https://elminerogris.com/plan"
    es_trial = "prueba" in str(plan_actual or "").lower()
    etiqueta_plan = "Prueba Pro (7 días)" if es_trial else str(plan_actual or "Pro").strip()
    tiempo_txt = "menos de 24 horas (hoy)" if int(dias_rest) <= 1 else f"{int(dias_rest)} días"

    if int(dias_rest) <= 1:
        asunto = f"⏳ Tu {etiqueta_plan} finaliza en 24h — Conserva tu Watchdog y Racks"
    else:
        asunto = f"⏳ Quedan {int(dias_rest)} días de tu {etiqueta_plan} ({int(limite_asics)} ASICs)"

    intro = (
        f"Tu nivel <b>{html.escape(etiqueta_plan)}</b> (capacidad actual: <b>{int(limite_asics)} ASICs</b>) finaliza en <b>{tiempo_txt}</b>.<br><br>"
        f"Si no renuevas a tiempo, tu cuenta volverá al nivel <b>Gratis (3 ASICs)</b>: nunca borramos tu historial ni configuración, "
        f"pero se pausarán el <b>Watchdog 24/7, Corte Térmico Hydro, Racks y los ASICs extra</b>.<br><br>"
        f"Puedes mantener tu flota protegida desde <b>~$0.14/día</b> (Inicio 10 ASICs) o <b>~$0.22/día</b> (Pro 20 ASICs semestral) "
        f"recargando USDT en segundos."
    )
    tg_txt = (
        f"⏳ <b>Vencimiento próximo: {html.escape(etiqueta_plan)}</b>\n"
        f"Hola <b>{u_html}</b>, te queda(n) <b>{tiempo_txt}</b> antes de pasar a Gratis (3 ASICs).\n"
        f"No perderás datos, pero se pausará Watchdog 24/7, Corte Térmico y capacidad extra ({int(limite_asics)} ASICs).\n"
        f"Mantén tu protección desde <b>~$0.14–$0.22/día</b> aquí:\n"
        f"👉 <a href=\"{url_planes}\">{url_planes}</a>"
    )

    html_content = f"""
    <!DOCTYPE html>
    <html lang="es">
    <head><meta charset="UTF-8"></head>
    <body style="margin:0; padding:20px; font-family:'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background-color:#0b1320; color:#e2e8f0;">
      <div style="max-width:540px; margin:0 auto; background:#111b2b; border-radius:12px; border:1px solid #334155; overflow:hidden;">
        <div style="background:linear-gradient(135deg, #0f172a 0%, #1e293b 100%); padding:20px 24px; text-align:center; border-bottom:1px solid #f59e0b;">
          <h1 style="margin:0; font-size:20px; color:#fbbf24; letter-spacing:0.6px;">⏳ AVISO DE PROTECCIÓN PRO</h1>
          <p style="margin:5px 0 0 0; font-size:12.5px; color:#94a3b8;">El Minero Gris — Gestión de Flota ASIC</p>
        </div>
        <div style="padding:24px;">
          <p style="margin-top:0; font-size:15px; color:#f1f5f9;">Hola, <b>{u_html}</b>:</p>
          <p style="font-size:14px; line-height:1.6; color:#cbd5e1;">{intro}</p>
          <div style="text-align:center; margin:24px 0;">
            <a href="{url_planes}" style="display:inline-block; background:#f59e0b; color:#05070c; text-decoration:none; font-weight:800; font-size:14px; padding:12px 24px; border-radius:8px;">
              Renovar Plan sin Pérdida de Datos
            </a>
          </div>
          <p style="font-size:12px; color:#94a3b8;">Enlace seguro: <span style="color:#38bdf8;">{url_planes}</span></p>
        </div>
      </div>
    </body>
    </html>
    """
    texto_plano = (
        f"El Minero Gris — Aviso de vencimiento\n\nHola {u_disp},\n\n"
        f"Tu {etiqueta_plan} ({int(limite_asics)} ASICs) finaliza en {tiempo_txt}. Al vencer pasarás a Gratis (3 ASICs) sin perder datos.\n"
        f"Renueva desde ~$0.14/día en: {url_planes}"
    )

    def _worker():
        if email_dest and email_transporte_activo():
            _enviar_smtp_email(email_dest, asunto, html_content, texto_plano)
        if tg_txt and tg_token and tg_chat_id:
            try:
                enviar_telegram(tg_token, tg_chat_id, tg_txt)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()
    return True


def obtener_header_ci(headers, nombre):
    if not isinstance(headers, dict):
        return ""
    target = nombre.lower()
    for k, v in headers.items():
        if str(k).lower() == target:
            return str(v or "")
    return ""


def construir_auth_header_asic(www_auth, method, uri_path, username, password):
    www_str = str(www_auth or "").strip()
    low = www_str.lower()
    if low.startswith("basic"):
        tok = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")
        return f"Basic {tok}"
    if not low.startswith("digest"):
        return None

    params = {}
    for k, v_q, v_u in re.findall(r'(\w+)=(?:"([^"]*)"|([^,\s]*))', www_str):
        params[k.lower()] = v_q if v_q != "" else v_u

    realm = params.get("realm", "")
    nonce = params.get("nonce", "")
    if not nonce:
        return None
    opaque = params.get("opaque", "")
    qop_tokens = [q.strip() for q in params.get("qop", "").split(",") if q.strip()]
    qop_val = "auth" if "auth" in qop_tokens else (qop_tokens[0] if qop_tokens else "")

    ha1 = hashlib.md5(f"{username}:{realm}:{password}".encode("utf-8")).hexdigest()
    ha2 = hashlib.md5(f"{method}:{uri_path}".encode("utf-8")).hexdigest()
    nc = "00000001"
    cnonce = os.urandom(8).hex()
    if qop_val:
        resp_hash = hashlib.md5(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop_val}:{ha2}".encode("utf-8")).hexdigest()
    else:
        resp_hash = hashlib.md5(f"{ha1}:{nonce}:{ha2}".encode("utf-8")).hexdigest()

    partes = [
        f'Digest username="{username}"',
        f'realm="{realm}"',
        f'nonce="{nonce}"',
        f'uri="{uri_path}"',
        f'response="{resp_hash}"',
    ]
    if qop_val:
        partes.append(f"qop={qop_val}")
        partes.append(f"nc={nc}")
        partes.append(f'cnonce="{cnonce}"')
    if opaque:
        partes.append(f'opaque="{opaque}"')
    return ", ".join(partes)


def eliminar_cuenta_completa(cur, username):
    """Elimina permanentemente una cuenta no-admin y todos sus datos relacionados."""
    uname = str(username or '').strip()
    if not uname or uname.lower() == 'admin':
        return False
    tablas_owner = [
        ('mineros_activos', 'owner'),
        ('mineros_descubiertos', 'owner'),
        ('mineros_excluidos', 'owner'),
        ('granjas_sedes', 'owner'),
        ('agentes_conectados', 'owner'),
        ('nombres_mineros', 'owner'),
        ('logs_mineros', 'owner'),
        ('historial_nube', 'owner'),
        ('cola_comandos', 'owner'),
        ('registro_alertas', 'owner'),
        ('racks_sedes', 'owner'),
        ('enlaces_hosting', 'owner'),
        ('hosting_cuentas', 'owner'),
        ('firmware_ota_jobs', 'owner'),
        ('firmware_ota', 'owner'),
        ('movimientos_saldo', 'username'),
        ('dispositivos_confianza', 'username'),
        ('cupones_canjeados', 'username'),
        ('pagos_usdt', 'username'),
    ]
    for tbl, col in tablas_owner:
        try:
            cur.execute(f"DELETE FROM {tbl} WHERE LOWER({col})=LOWER(%s)", (uname,))
        except Exception:
            pass
    try:
        cur.execute("DELETE FROM usuarios WHERE LOWER(parent_owner)=LOWER(%s) AND rol='tecnico'", (uname,))
    except Exception:
        pass
    cur.execute("DELETE FROM usuarios WHERE LOWER(username)=LOWER(%s)", (uname,))
    return True



