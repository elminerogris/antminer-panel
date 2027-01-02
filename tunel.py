from flask_sock import Sock
from flask import request, session, Response, redirect, current_app, g
from urllib.parse import quote, urlencode, urljoin, urlparse
from datetime import datetime
import base64, hashlib, hmac, html, ipaddress, json, mimetypes, os, re, threading, time, uuid, psycopg2, psycopg2.extras
from db import DB_URL
from utils import login_required, obtener_header_ci, construir_auth_header_asic

sock = Sock()
_lock = threading.Lock()
# Guarda conexiones activas: { (owner_lower, agent_id): ws }
agentes_conectados = {}
# Registro en memoria de cierres recientes del túnel WS: { (owner_lower, agent_id): ts }
_ws_desconectado_ts = {}
_col_ag_desc_tunel_ok = False
# Lock de envío por instancia de WebSocket para evitar corrupción bajo cargas paralelas
_ws_send_locks = {}
# Peticiones HTTP en vuelo por el túnel: { req_id: {"event": Event, "resp": dict|None} }
_proxy_pendientes = {}
# Semáforo por agente (6 hilos en paralelo: rápido para UIs modernas sin saturar routers embebidos)
_agent_semaphores = {}

_EXT_ESTATICAS = (
    '.js', '.css', '.png', '.jpg', '.jpeg', '.gif', '.ico',
    '.svg', '.woff', '.woff2', '.ttf', '.eot', '.webp', '.bmp'
)
_COOKIES_PANEL_INTERNAS = frozenset({
    'emg_proxy_scheme', 'emg_proxy_agent_id',
    'emg_proxy_farm_id', 'emg_proxy_is_router', 'emg_trusted_device',
    'emg_wc_session'
})
_DOMINIOS_ROUTERS_LOCALES = (
    'tplinkwifi.net', 'tplinklogin.net', 'tplinkap.net', 'tplinkrepeater.net',
    'tplinkmodem.net', 'tplinkdeco.net', 'mwlogin.net', 'tendawifi.com',
    'routerlogin.net', 'routerlogin.com', 'asusrouter.com', 'router.asus.com',
    'miwifi.com', 'dlinkrouter.local'
)
_RUTAS_PANEL_RESERVADAS = (
    '/ws/', '/proxy/', '/robots.txt'
)
_HEADERS_PROXY_NO_REENVIAR = frozenset({
    'host', 'connection', 'content-length', 'accept-encoding',
    'origin', 'referer', 'upgrade', 'cookie',
    'if-none-match', 'if-modified-since', 'priority',
    'upgrade-insecure-requests', 'cache-control', 'pragma', 'dnt', 'te',
    'x-forwarded-for', 'x-forwarded-host', 'x-forwarded-proto', 'x-real-ip'
})
_PREFIJOS_RUTA_ROUTER = (
    '/cgi-bin/', '/cgi/', '/webpages/', '/data/', '/api/', '/goform/',
    '/boaform/', '/boafrm/', '/luci-static/', '/userRpm/', '/themes/',
    '/static/', '/assets/', '/html/', '/asp/', '/rest/', '/ubus'
)

def segundos_desde_desconexion_ws(owner, agent_id='default'):
    owner_k = str(owner or 'Admin').strip().lower()
    ag_k = str(agent_id or 'default').strip()
    with _lock:
        ts = _ws_desconectado_ts.get((owner_k, ag_k))
    if ts is None:
        return None
    return max(0.0, time.time() - ts)

def limpiar_desconexion_ws(owner, agent_id='default'):
    owner_k = str(owner or 'Admin').strip().lower()
    ag_k = str(agent_id or 'default').strip()
    with _lock:
        _ws_desconectado_ts.pop((owner_k, ag_k), None)

def _marcar_estado_ws_bd(owner, agent_id, desconectado):
    """Persiste al instante en PostgreSQL cuando el agente cierra o abre su túnel WS."""
    global _col_ag_desc_tunel_ok
    if not DB_URL:
        return
    con = None
    try:
        con = psycopg2.connect(DB_URL, connect_timeout=4)
        con.autocommit = True
        cur = con.cursor()
        if not _col_ag_desc_tunel_ok:
            cur.execute("ALTER TABLE agentes_conectados ADD COLUMN IF NOT EXISTS desconectado INTEGER DEFAULT 0")
            _col_ag_desc_tunel_ok = True
        if desconectado:
            ahora_utc = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
            cur.execute(
                "UPDATE agentes_conectados SET desconectado=1, ultima_act=%s WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s",
                (ahora_utc, owner, agent_id)
            )
        else:
            cur.execute(
                "UPDATE agentes_conectados SET desconectado=0 WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s",
                (owner, agent_id)
            )
    except Exception as e:
        print(f"[WS] Error actualizando estado BD ({owner}/{agent_id}): {e}")
    finally:
        if con is not None and con.closed == 0:
            try: con.close()
            except: pass

def _obtener_semaforo_agente(clave):
    with _lock:
        sem = _agent_semaphores.get(clave)
        if sem is None:
            sem = threading.BoundedSemaphore(6)
            _agent_semaphores[clave] = sem
        return sem

def _enviar_ws_seguro(ws, payload):
    with _lock:
        s_lock = _ws_send_locks.get(id(ws))
        if s_lock is None:
            s_lock = threading.Lock()
            _ws_send_locks[id(ws)] = s_lock
    with s_lock:
        ws.send(payload)

def tunel_esta_activo(owner, agent_id='default', estricto=False):
    """Retorna True si el agente tiene el túnel WebSocket activo en este momento."""
    owner_k = str(owner or 'Admin').strip().lower()
    ag_k = str(agent_id or 'default').strip()
    with _lock:
        if estricto:
            return (owner_k, ag_k) in agentes_conectados
        if ag_k and ag_k != 'default':
            if (owner_k, ag_k) in agentes_conectados:
                return True
        for k in agentes_conectados.keys():
            if k[0] == owner_k:
                return True
    return False

def _es_ip_local_privada(ip_str):
    try:
        ip_obj = ipaddress.ip_address(str(ip_str or '').strip())
        return (
            ip_obj.version == 4
            and ip_obj.is_private
            and not ip_obj.is_loopback
            and not ip_obj.is_link_local
            and not ip_obj.is_unspecified
            and not ip_obj.is_multicast
        )
    except Exception:
        return False

def _verificar_api_key(api_key):
    if not api_key or not DB_URL:
        return None
    con = None
    try:
        con = psycopg2.connect(DB_URL, connect_timeout=6)
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute("SELECT username, suspendido FROM usuarios WHERE api_key=%s", (api_key,))
        row = cur.fetchone()
        if row and int(row.get('suspendido') or 0) == 0:
            return row['username']
    except Exception as e:
        print(f"Error auth WS: {e}")
    finally:
        if con is not None and con.closed == 0:
            try: con.close()
            except: pass
    return None

def _resolver_agent_id_para_ip(owner, ip, farm_id=''):
    if not DB_URL:
        return 'default'
    owner_k = str(owner or 'Admin').strip().lower()
    fid_pref = str(farm_id or '').strip()
    con = None
    try:
        con = psycopg2.connect(DB_URL, connect_timeout=5)
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            """
            SELECT agent_id, farm_id FROM mineros_activos
            WHERE LOWER(owner)=LOWER(%s) AND (ip=%s OR gateway=%s)
            ORDER BY CASE WHEN farm_id=%s THEN 0 ELSE 1 END, ultima_act DESC
            LIMIT 10
            """,
            (owner, ip, ip, fid_pref)
        )
        rows = cur.fetchall() or []
        farm_detectada = fid_pref
        candidatos = []
        for r in rows:
            ag = str(r.get('agent_id') or '').strip()
            if ag and ag not in candidatos:
                candidatos.append(ag)
            if not farm_detectada and r.get('farm_id'):
                farm_detectada = str(r.get('farm_id') or '').strip()

        with _lock:
            for ag in candidatos:
                if (owner_k, ag) in agentes_conectados:
                    return ag

        if farm_detectada:
            cur.execute(
                "SELECT agent_id FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s ORDER BY ultima_act DESC",
                (owner, farm_detectada)
            )
            with _lock:
                for r_ag in (cur.fetchall() or []):
                    ag_b = str(r_ag.get('agent_id') or '').strip()
                    if ag_b and (owner_k, ag_b) in agentes_conectados:
                        return ag_b

        if candidatos:
            return candidatos[0]
    except Exception:
        pass
    finally:
        if con is not None and con.closed == 0:
            try: con.close()
            except: pass
    return 'default'

def enviar_orden_tunel(owner, ip, comando, agent_id='default'):
    """Envía una orden instantánea (< 1s) si el agente está conectado al túnel."""
    owner_k = str(owner or 'Admin').strip().lower()
    ag_k = str(agent_id or 'default').strip()
    payload = json.dumps({"ordenes": [{"ip": ip, "comando": comando}]})
    enviado = False

    with _lock:
        destinos = []
        if ag_k != 'default' and (owner_k, ag_k) in agentes_conectados:
            destinos.append(((owner_k, ag_k), agentes_conectados[(owner_k, ag_k)]))
        else:
            for k, ws in list(agentes_conectados.items()):
                if k[0] == owner_k:
                    destinos.append((k, ws))

    for k, ws in destinos:
        try:
            _enviar_ws_seguro(ws, payload)
            enviado = True
        except Exception:
            with _lock:
                agentes_conectados.pop(k, None)
    return enviado

def _buscar_credenciales_asic_proxy(owner, ip, farm_id='', agent_id=''):
    """Obtiene credenciales guardadas (por ASIC o cuenta) para autenticar proxy Web."""
    if not DB_URL:
        return None, None
    con = None
    try:
        con = psycopg2.connect(DB_URL, connect_timeout=4)
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        try:
            r_act = None
            if agent_id and agent_id != 'default':
                cur.execute(
                    "SELECT asic_user, asic_pass FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s AND ip=%s AND COALESCE(asic_pass, '') != '' ORDER BY ultima_act DESC LIMIT 1",
                    (owner, agent_id, ip)
                )
                r_act = cur.fetchone()
            if not r_act and farm_id:
                cur.execute(
                    "SELECT asic_user, asic_pass FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s AND ip=%s AND COALESCE(asic_pass, '') != '' ORDER BY ultima_act DESC LIMIT 1",
                    (owner, farm_id, ip)
                )
                r_act = cur.fetchone()
            if not r_act:
                cur.execute(
                    "SELECT asic_user, asic_pass FROM mineros_activos WHERE LOWER(owner)=LOWER(%s) AND ip=%s AND COALESCE(asic_pass, '') != '' ORDER BY ultima_act DESC LIMIT 1",
                    (owner, ip)
                )
                r_act = cur.fetchone()
            if r_act and r_act.get('asic_pass'):
                return str(r_act.get('asic_user') or 'root').strip() or 'root', str(r_act['asic_pass']).strip()
        except Exception:
            pass
        cur.execute("SELECT miner_user, miner_pass FROM usuarios WHERE LOWER(username)=LOWER(%s) LIMIT 1", (owner,))
        r_u = cur.fetchone()
        if r_u and r_u.get('miner_pass'):
            return str(r_u.get('miner_user') or 'root').strip() or 'root', str(r_u['miner_pass']).strip()
    except Exception:
        pass
    finally:
        if con is not None and con.closed == 0:
            try: con.close()
            except: pass
    return None, None


def _buscar_agente_respaldo_granja(owner, ag_k, farm_id=''):
    if not DB_URL:
        return None
    owner_k = str(owner or 'Admin').strip().lower()
    fid = str(farm_id or '').strip()
    con = None
    try:
        con = psycopg2.connect(DB_URL, connect_timeout=4)
        cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        if not fid and ag_k and ag_k != 'default':
            cur.execute(
                "SELECT farm_id FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND agent_id=%s LIMIT 1",
                (owner, ag_k)
            )
            r_f = cur.fetchone()
            if r_f and r_f.get('farm_id'):
                fid = str(r_f['farm_id']).strip()
        if fid:
            cur.execute(
                "SELECT agent_id FROM agentes_conectados WHERE LOWER(owner)=LOWER(%s) AND farm_id=%s ORDER BY ultima_act DESC",
                (owner, fid)
            )
            with _lock:
                for r_ag in (cur.fetchall() or []):
                    cand = str(r_ag.get('agent_id') or '').strip()
                    if cand and (owner_k, cand) in agentes_conectados:
                        return cand
    except Exception:
        pass
    finally:
        if con is not None and con.closed == 0:
            try: con.close()
            except: pass
    return None

def enviar_peticion_proxy(owner, ip, method, path, headers=None, body_b64="", scheme="http", agent_id="default", timeout=18.0, farm_id="", is_router=False):
    """Envía una petición HTTP local a través del túnel WebSocket con control de saturación."""
    if not _es_ip_local_privada(ip):
        return {"error": "IP no permitida (solo red local privada)."}

    owner_k = str(owner or 'Admin').strip().lower()
    ag_k = str(agent_id or 'default').strip()

    ws_destino = None
    clave_destino = None
    with _lock:
        if ag_k != 'default' and (owner_k, ag_k) in agentes_conectados:
            clave_destino = (owner_k, ag_k)
            ws_destino = agentes_conectados[clave_destino]

    if ws_destino is None:
        ag_backup = _buscar_agente_respaldo_granja(owner, ag_k, farm_id=farm_id)
        with _lock:
            if ag_backup and (owner_k, ag_backup) in agentes_conectados:
                clave_destino = (owner_k, ag_backup)
                ws_destino = agentes_conectados[clave_destino]
            elif ag_k == 'default' and not farm_id:
                for k, ws in list(agentes_conectados.items()):
                    if k[0] == owner_k:
                        clave_destino = k
                        ws_destino = ws
                        break
            else:
                activos_owner = [(k, ws) for k, ws in list(agentes_conectados.items()) if k[0] == owner_k]
                if len(activos_owner) == 1 and not farm_id:
                    clave_destino, ws_destino = activos_owner[0]

    if ws_destino is None:
        return {"error": "No hay ningún Agente conectado al túnel en tiempo real para esta cuenta."}

    sem = _obtener_semaforo_agente(clave_destino)
    adquirido = sem.acquire(timeout=4.0)
    if not adquirido:
        return {"error": "El dispositivo puente está ocupado procesando otras peticiones. Espera unos segundos y recarga."}

    try:
        req_id = uuid.uuid4().hex
        ev = threading.Event()
        with _lock:
            _proxy_pendientes[req_id] = {"event": ev, "resp": None}

        payload = json.dumps({
            "tipo": "http_req",
            "req_id": req_id,
            "ip": ip,
            "scheme": "https" if scheme == "https" else "http",
            "method": method,
            "path": path,
            "headers": headers or {},
            "body_b64": body_b64 or "",
            "is_router": bool(is_router)
        })

        try:
            _enviar_ws_seguro(ws_destino, payload)
        except Exception:
            with _lock:
                _proxy_pendientes.pop(req_id, None)
                if clave_destino:
                    agentes_conectados.pop(clave_destino, None)
            return {"error": "Se perdió la conexión con el túnel del Agente."}

        recibido = ev.wait(timeout)
        with _lock:
            entry = _proxy_pendientes.pop(req_id, None)

        if not recibido or not entry or not entry.get("resp"):
            return {"error": "Tiempo de espera agotado esperando respuesta del equipo local."}

        return entry["resp"]
    finally:
        sem.release()

def verificar_ip_en_lan(owner, ip, agent_id="default", timeout=2.8):
    """Consulta al puente local (Android app / agente) si una IP física está activa en la LAN (ASIC, iPhone, TV, PC, cámara)."""
    if not _es_ip_local_privada(ip):
        return {"ocupada": False, "error": "IP no permitida."}

    owner_k = str(owner or 'Admin').strip().lower()
    ag_k = str(agent_id or 'default').strip()

    ws_destino = None
    with _lock:
        if ag_k != 'default' and (owner_k, ag_k) in agentes_conectados:
            ws_destino = agentes_conectados[(owner_k, ag_k)]
        else:
            for k, ws in list(agentes_conectados.items()):
                if k[0] == owner_k:
                    ws_destino = ws
                    break

    if ws_destino is None:
        return {"ocupada": False, "error": "No hay Agente conectado al túnel"}

    req_id = "chk_" + uuid.uuid4().hex
    ev = threading.Event()
    with _lock:
        _proxy_pendientes[req_id] = {"event": ev, "resp": None}

    payload = json.dumps({
        "tipo": "check_lan_ip",
        "req_id": req_id,
        "ip": ip
    })

    try:
        _enviar_ws_seguro(ws_destino, payload)
    except Exception:
        with _lock:
            _proxy_pendientes.pop(req_id, None)
        return {"ocupada": False, "error": "Error enviando verificación al agente"}

    recibido = ev.wait(timeout)
    with _lock:
        entry = _proxy_pendientes.pop(req_id, None)

    if not recibido or not entry or not entry.get("resp"):
        return {"ocupada": False, "timeout": True}

    return entry["resp"]

def _filtrar_cookies_panel(cookie_header, flask_session_val=""):
    if not cookie_header:
        return ""
    partes_ok = []
    for seg in str(cookie_header).split(";"):
        trozo = seg.strip()
        if not trozo or "=" not in trozo:
            continue
        nombre, valor = trozo.split("=", 1)
        nombre = nombre.strip()
        if nombre in _COOKIES_PANEL_INTERNAS:
            continue
        if nombre == "session":
            v_str = valor.strip()
            # Solo omitir la cookie firmada de Flask del panel, preservando cualquier cookie 'session' del router
            if (flask_session_val and v_str == flask_session_val) or re.match(r'^\.?eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$', v_str):
                continue
        partes_ok.append(trozo)
    return "; ".join(partes_ok)

def _filtrar_qs_proxy(raw_qs, wildcard_mode=False):
    if not raw_qs:
        return ""
    omitir = ("__emg_launch", "__emg_scheme") if wildcard_mode else ("scheme", "agent_id", "farm_id", "is_router", "__emg_launch", "__emg_scheme")
    partes_ok = []
    for seg in str(raw_qs).split("&"):
        if not seg:
            continue
        clave = seg.split("=", 1)[0]
        if clave in omitir:
            continue
        partes_ok.append(seg)
    return "&".join(partes_ok)

def _obtener_wildcard_domain():
    dom = (os.environ.get("PROXY_WILDCARD_DOMAIN") or "").strip().lower().lstrip("*.")
    if dom and re.match(r'^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$', dom) and "." in dom:
        return dom
    return ""

def _clave_firma_proxy(app_obj=None):
    key = (app_obj or current_app).secret_key
    if isinstance(key, bytes):
        return key
    return str(key or "").encode("utf-8")

def _crear_token_hmac(payload_dict, secret_bytes):
    raw = json.dumps(payload_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = base64.urlsafe_b64encode(hmac.new(secret_bytes, b64.encode("ascii"), hashlib.sha256).digest()).decode("ascii").rstrip("=")
    return f"{b64}.{sig}"

def _verificar_token_hmac(token_str, secret_bytes):
    try:
        if not token_str or "." not in token_str or not secret_bytes:
            return None
        b64, sig = str(token_str).split(".", 1)
        expected = base64.urlsafe_b64encode(hmac.new(secret_bytes, b64.encode("ascii"), hashlib.sha256).digest()).decode("ascii").rstrip("=")
        if not hmac.compare_digest(sig, expected):
            return None
        pad = "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if not isinstance(data, dict) or int(data.get("exp") or 0) < int(time.time()):
            return None
        return data
    except Exception:
        return None

def _slug_host_wildcard(owner, agent_id, ip, wildcard_dom):
    owner_k = str(owner or "Admin").strip().lower()
    ag_k = str(agent_id or "default").strip()
    tag = hashlib.sha256(f"{owner_k}|{ag_k}|{ip}".encode("utf-8")).hexdigest()[:10]
    return f"r-{ip.replace('.', '-')}-{tag}.{wildcard_dom}"

def _parsear_host_wildcard(host_hdr, wildcard_dom):
    if not wildcard_dom or not host_hdr:
        return None
    h = str(host_hdr).split(":", 1)[0].strip().lower()
    if not h.startswith("r-"):
        return None
    m = re.match(rf'^r-(\d+-\d+-\d+-\d+)-[a-f0-9]{{10}}\.{re.escape(wildcard_dom)}$', h)
    if not m:
        return None
    ip = m.group(1).replace("-", ".")
    if not _es_ip_local_privada(ip):
        return None
    return h, ip

def _construir_interceptor_js(prefix, target_ip="", wildcard_mode=False, is_router=False):
    wc_flag = "true" if wildcard_mode else "false"
    ir_flag = "true" if is_router else "false"
    diag_https = "/?__emg_scheme=https" if wildcard_mode else f"{prefix}/?scheme=https"
    return f"""<script>
(function(){{
  var P = "{prefix}";
  var TIP = "{target_ip}";
  var WC = {wc_flag};
  var IR = {ir_flag};
  if (!WC) {{
    window.__emgLocPath = function(l){{
      try {{
        var p = (l && l.pathname) || "/";
        if (p === P) return "/";
        if (p.indexOf(P + "/") === 0) return p.slice(P.length) || "/";
        return p;
      }} catch(e) {{ return "/"; }}
    }};
    try {{
      var ckTarget = (window.Document && Object.getOwnPropertyDescriptor(Document.prototype, "cookie"))
        ? Document.prototype
        : ((window.HTMLDocument && Object.getOwnPropertyDescriptor(HTMLDocument.prototype, "cookie")) ? HTMLDocument.prototype : null);
      var ckDesc = ckTarget && Object.getOwnPropertyDescriptor(ckTarget, "cookie");
      if (ckDesc && ckDesc.set && ckDesc.configurable) {{
        var _hiddenCk = /^(?:emg_proxy_|emg_trusted_device|emg_wc_session)/i;
        Object.defineProperty(ckTarget, "cookie", {{
          configurable: true,
          enumerable: ckDesc.enumerable,
          get: function(){{
            var raw = ckDesc.get.call(this) || "";
            return raw.split(";").map(function(s){{ return s.trim(); }}).filter(function(s){{
              if (!s) return false;
              var eq = s.indexOf("=");
              var nm = eq >= 0 ? s.slice(0, eq).trim() : s;
              return !_hiddenCk.test(nm);
            }}).join("; ");
          }},
          set: function(val){{
            var s = String(val || "");
            s = s.replace(/;\\s*domain\\s*=[^;]*/gi, "");
            s = s.replace(/;\\s*secure\\b/gi, "");
            if (/;\\s*path\\s*=/i.test(s)) {{
              s = s.replace(/;\\s*path\\s*=[^;]*/gi, "; path=" + P);
            }} else {{
              s += "; path=" + P;
            }}
            return ckDesc.set.call(this, s);
          }}
        }});
      }}
    }} catch(e) {{}}
    try {{
      if (window.navigator && navigator.serviceWorker) {{
        var notifySw = function(sw){{
          try {{ if (sw) sw.postMessage({{ tipo: "register_proxy_client", prefix: P }}); }} catch(e) {{}}
        }};
        navigator.serviceWorker.register("/proxy-sw.js", {{ scope: "/" }}).then(function(reg){{
          notifySw(navigator.serviceWorker.controller || reg.active || reg.waiting || reg.installing);
        }}).catch(function(){{}});
        navigator.serviceWorker.addEventListener("controllerchange", function(){{
          notifySw(navigator.serviceWorker.controller);
        }});
      }}
    }} catch(e) {{}}
  }}
  var MAX_TABS = 6;
  var IDLE_MS = 20 * 60 * 1000; // 20 minutos de inactividad
  var STORAGE_KEY = "emg_proxy_active_tabs_v2";
  var TAB_ID = "tab_" + Math.random().toString(36).slice(2) + "_" + Date.now();
  var bloqueado = false;
  var ultimaActividad = Date.now();
  var broadcastChannel = null;

  try {{
    if (typeof BroadcastChannel !== "undefined") {{
      broadcastChannel = new BroadcastChannel("emg_proxy_bus");
      broadcastChannel.onmessage = function(ev){{
        if (ev && ev.data && ev.data.tipo === "evict" && ev.data.tabId === TAB_ID) {{
          ejecutarCierrePorNuevaVentana();
        }}
      }};
    }}
  }} catch(e) {{}}

  function leerTabs(){{
    try {{
      var raw = localStorage.getItem(STORAGE_KEY);
      var data = raw ? JSON.parse(raw) : {{}};
      var ahora = Date.now();
      var limpios = {{}};
      Object.keys(data).forEach(function(k){{
        var item = data[k];
        var creado = (typeof item === "object") ? (item.creado || ahora) : item;
        var ping = (typeof item === "object") ? (item.ping || ahora) : item;
        var desalojado = (typeof item === "object") ? !!item.desalojado : false;
        if (ahora - ping < 20000) {{
          limpios[k] = {{ creado: creado, ping: ping, desalojado: desalojado }};
        }}
      }});
      return limpios;
    }} catch(e) {{ return {{}}; }}
  }}

  function guardarTabs(data){{
    try {{ localStorage.setItem(STORAGE_KEY, JSON.stringify(data)); }} catch(e) {{}}
  }}

  function liberarTab(){{
    var t = leerTabs();
    delete t[TAB_ID];
    guardarTabs(t);
  }}

  function ejecutarCierrePorNuevaVentana(){{
    if (bloqueado) return;
    bloqueado = true;
    liberarTab();
    try {{ window.close(); }} catch(e) {{}}
    setTimeout(function(){{
      mostrarPantallaAviso(
        "🔄",
        "Ventana reasignada",
        'Esta sesión se cerró automáticamente para dar prioridad a tu nueva pestaña de acceso remoto.',
        'Mantenemos un máximo de 2 ventanas activas simultáneas para no saturar el <b style="color:#e2e8f0;">dispositivo puente</b>.',
        "Reanudar aquí"
      );
    }}, 80);
  }}

  function verificarSiFuiDesalojado(){{
    if (bloqueado) return;
    var t = leerTabs();
    if (t[TAB_ID] && t[TAB_ID].desalojado) {{
      ejecutarCierrePorNuevaVentana();
    }}
  }}

  function mostrarPantallaAviso(icono, titulo, mensaje, subtexto, btnTexto){{
    bloqueado = true;
    liberarTab();
    var renderOverlay = function(){{
      if (!document.body) {{ setTimeout(renderOverlay, 30); return; }}
      document.title = titulo + " — El Minero Gris";
      document.body.innerHTML =
        '<div style="position:fixed;inset:0;background:#0b0f19;color:#e2e8f0;font-family:system-ui,-apple-system,sans-serif;display:flex;align-items:center;justify-content:center;padding:20px;z-index:2147483647;">' +
          '<div style="max-width:460px;width:100%;background:#131a2a;border:1px solid rgba(59,130,246,0.45);border-radius:14px;padding:28px;box-shadow:0 20px 50px rgba(0,0,0,0.65);text-align:center;">' +
            '<div style="font-size:42px;margin-bottom:10px;">' + icono + '</div>' +
            '<h2 style="margin:0 0 10px 0;color:#ffffff;font-size:1.25rem;">' + titulo + '</h2>' +
            '<p style="margin:0 0 14px 0;color:#94a3b8;font-size:0.93rem;line-height:1.55;">' + mensaje + '</p>' +
            '<div style="background:rgba(15,23,42,0.8);border:1px solid rgba(148,163,184,0.2);border-radius:9px;padding:12px;margin-bottom:20px;font-size:0.84rem;color:#cbd5e1;">' + subtexto + '</div>' +
            '<div style="display:flex;gap:10px;justify-content:center;flex-wrap:wrap;">' +
              '<button onclick="window.location.reload()" style="background:#2563eb;color:#fff;border:1px solid #60a5fa;padding:10px 18px;border-radius:8px;font-weight:bold;cursor:pointer;font-size:0.9rem;">' + btnTexto + '</button>' +
              '<a href="/granjas" style="background:#1e293b;color:#e2e8f0;border:1px solid #334155;padding:10px 18px;border-radius:8px;font-weight:bold;text-decoration:none;font-size:0.9rem;">↩ Volver a Granjas</a>' +
            '</div>' +
          '</div>' +
        '</div>';
    }};
    renderOverlay();
  }}

  if (window.top === window.self) {{
    var activos = leerTabs();
    var otrosIds = Object.keys(activos).filter(function(k){{
      return k !== TAB_ID && !activos[k].desalojado;
    }});

    otrosIds.sort(function(a, b){{
      return (activos[a].creado || 0) - (activos[b].creado || 0);
    }});

    while (otrosIds.length >= MAX_TABS) {{
      var idViejo = otrosIds.shift();
      if (activos[idViejo]) {{
        activos[idViejo].desalojado = true;
      }}
      try {{
        if (broadcastChannel) {{
          broadcastChannel.postMessage({{ tipo: "evict", tabId: idViejo }});
        }}
      }} catch(e) {{}}
    }}

    activos[TAB_ID] = {{ creado: Date.now(), ping: Date.now(), desalojado: false }};
    guardarTabs(activos);

    window.addEventListener("storage", function(e){{
      if (e.key === STORAGE_KEY) {{
        verificarSiFuiDesalojado();
      }}
    }});

    var marcarActivo = function(){{ ultimaActividad = Date.now(); }};
    ["mousemove", "mousedown", "keydown", "touchstart", "scroll"].forEach(function(ev){{
      window.addEventListener(ev, marcarActivo, {{ passive: true }});
    }});

    setInterval(function(){{
      if (bloqueado) return;
      verificarSiFuiDesalojado();
      if (bloqueado) return;

      if (Date.now() - ultimaActividad >= IDLE_MS) {{
        mostrarPantallaAviso(
          "⏱️",
          "Sesión pausada por inactividad",
          'Esta ventana estuvo sin uso durante <b style="color:#60a5fa;">10 minutos</b>. Pausamos el túnel automáticamente para cuidar la batería y la memoria del <b style="color:#e2e8f0;">dispositivo puente</b>.',
          'Tu cupo de ventana ya fue liberado. Pulsa <b>Reconectar</b> si necesitas seguir configurando.',
          "🔄 Reconectar"
        );
        return;
      }}
      var t = leerTabs();
      if (t[TAB_ID]) {{
        t[TAB_ID].ping = Date.now();
        guardarTabs(t);
      }}
    }}, 1500);

    window.addEventListener("beforeunload", liberarTab);
    window.addEventListener("pagehide", liberarTab);
  }}

  var DOMINIOS_ROUTER = {json.dumps(list(_DOMINIOS_ROUTERS_LOCALES))};
  function fixUrl(u){{
    if (u && typeof u === "object" && typeof u.href === "string") u = u.href;
    if (typeof u !== "string") return u;
    var s = u.trim();
    if (!s || s.startsWith("#") || s.startsWith("javascript:") || s.startsWith("data:") || s.startsWith("blob:") || s.startsWith("mailto:")) {{
      return u;
    }}
    var hostsReemplazar = TIP ? [TIP.toLowerCase()].concat(DOMINIOS_ROUTER) : DOMINIOS_ROUTER;
    var sl = s.toLowerCase();
    for (var i = 0; i < hostsReemplazar.length; i++) {{
      var h = hostsReemplazar[i];
      var p1 = "http://" + h;
      var p2 = "https://" + h;
      var p3 = "//" + h;
      var mBase = sl.startsWith(p1) ? p1 : (sl.startsWith(p2) ? p2 : (sl.startsWith(p3) ? p3 : ""));
      if (mBase && (s.length === mBase.length || s[mBase.length] === "/" || s[mBase.length] === ":" || s[mBase.length] === "?")) {{
        var rest = s.slice(mBase.length);
        if (rest.startsWith(":")) {{
          var idxSl = rest.indexOf("/");
          rest = idxSl >= 0 ? rest.slice(idxSl) : "/";
        }}
        if (rest.startsWith("?")) rest = "/" + rest;
        if (mBase === p2 && rest && rest !== "/" && !rest.endsWith("/") && rest.indexOf("scheme=") === -1 && rest.indexOf("__emg_scheme=") === -1) {{
          rest += (rest.indexOf("?") >= 0 ? "&" : "?") + (WC ? "__emg_scheme=https" : "scheme=https");
        }}
        return P + (rest || "/");
      }}
    }}
    if (!WC) {{
      var orig = window.location && window.location.origin;
      if (orig && s.startsWith(orig + "/") && !s.startsWith(orig + "/proxy/")) {{
        return P + s.slice(orig.length);
      }}
      if (s.startsWith("/") && !s.startsWith("//") && !s.startsWith("/proxy/") && !s.startsWith(P + "/") && s !== P) {{
        return P + s;
      }}
    }}
    return u;
  }}
  var __emgErrors = window.__emgProxyErrors = window.__emgProxyErrors || [];
  var __emgDiagRender = null;
  var logErr = function(kind, url, detail){{
    try {{
      var item = {{ t: new Date().toLocaleTimeString(), kind: kind, url: String(url || ""), detail: String(detail || "") }};
      __emgErrors.push(item);
      if (__emgErrors.length > 30) __emgErrors.shift();
      if (window.console && console.warn) console.warn("[EMG-PROXY]", kind, url, detail);
      if (__emgDiagRender) __emgDiagRender();
    }} catch(e) {{}}
  }};
  try {{
    window.addEventListener("error", function(ev){{
      if (ev && ev.message) logErr("JS", ev.filename || location.href, ev.message);
    }}, true);
    window.addEventListener("unhandledrejection", function(ev){{
      var msg = (ev && ev.reason) ? (ev.reason.message || ev.reason) : "Promise rejected";
      logErr("PROMISE", location.href, msg);
    }});
    if (window.top === window.self) {{
      var showDiagForce = location.search.indexOf("diag=1") !== -1;
      var pill = null;
      var ensureDiagUi = function(){{
        if (pill || !document.body) return;
        if (!showDiagForce && __emgErrors.length === 0) return;
        pill = document.createElement("div");
        pill.style.cssText = "position:fixed;right:12px;bottom:12px;z-index:2147483646;font-family:system-ui,sans-serif;font-size:12px;";
        var btn = document.createElement("button");
        btn.type = "button";
        btn.textContent = "⚙️ Diag (" + __emgErrors.length + ")";
        btn.style.cssText = "background:#1e293b;color:#f8fafc;border:1px solid #475569;border-radius:999px;padding:6px 12px;cursor:pointer;box-shadow:0 4px 12px rgba(0,0,0,.4);";
        var box = document.createElement("div");
        box.style.cssText = "display:none;width:360px;max-width:90vw;max-height:260px;overflow:auto;background:#0f172a;color:#e2e8f0;border:1px solid #334155;border-radius:10px;padding:10px;margin-bottom:8px;box-shadow:0 10px 30px rgba(0,0,0,.6);text-align:left;";
        btn.onclick = function(){{ box.style.display = box.style.display === "none" ? "block" : "none"; }};
        pill.appendChild(box);
        pill.appendChild(btn);
        document.body.appendChild(pill);
        __emgDiagRender = function(){{
          try {{
            btn.textContent = "⚙️ Diag (" + __emgErrors.length + ")";
            var rows = __emgErrors.map(function(it){{
              return '<div style="border-bottom:1px solid #1e293b;padding:4px 0;word-break:break-all;"><b>[' + it.kind + ']</b> ' + it.detail.replace(/</g,"&lt;") + '<br><span style="color:#94a3b8;">' + it.url.replace(/</g,"&lt;") + '</span></div>';
            }}).join("") || '<div style="color:#94a3b8;">Sin errores capturados aún.</div>';
            box.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px;"><b>Diagnóstico Proxy ' + TIP + '</b><a href="{diag_https}" style="color:#60a5fa;text-decoration:none;">Probar HTTPS</a></div>' + rows;
          }} catch(e) {{}}
        }};
        __emgDiagRender();
      }};
      if (showDiagForce) {{
        setTimeout(ensureDiagUi, 300);
      }}
    }}
  }} catch(e) {{}}
  try {{
    // Adaptación automática móvil para páginas web locales de ASICs y vista completa zoomable en Routers
    var emgMobileSetup = function(){{
      try {{
        var vw = window.innerWidth || document.documentElement.clientWidth || 0;
        var vh = window.innerHeight || document.documentElement.clientHeight || 0;
        var isTouch = ('ontouchstart' in window) || (navigator.maxTouchPoints > 0) || /Android|iPhone|iPad|Mobile|ElMineroGris-AndroidApp/i.test(navigator.userAgent || '');
        if (!isTouch && vw > 860) return;
        if (IR) {{
          // En routers conservar exactamente la interfaz original de escritorio escalada y permitir zoom libre
          if (document.head) {{
            var vpR = document.querySelector('meta[name="viewport"]');
            if (!vpR) {{
              vpR = document.createElement('meta');
              vpR.name = 'viewport';
              vpR.content = 'width=1024, initial-scale=0.38, minimum-scale=0.15, maximum-scale=5.0, user-scalable=yes';
              document.head.appendChild(vpR);
            }} else {{
              vpR.setAttribute('content', 'width=1024, initial-scale=0.38, minimum-scale=0.15, maximum-scale=5.0, user-scalable=yes');
            }}
          }}
          return;
        }}
        if (document.head) {{
          var vp = document.querySelector('meta[name="viewport"]');
          if (!vp) {{
            vp = document.createElement('meta');
            vp.name = 'viewport';
            vp.content = 'width=device-width, initial-scale=1.0, minimum-scale=0.30, maximum-scale=5.0, user-scalable=yes';
            document.head.appendChild(vp);
          }} else {{
            vp.setAttribute('content', 'width=device-width, initial-scale=1.0, minimum-scale=0.30, maximum-scale=5.0, user-scalable=yes');
          }}
          if (!document.getElementById('emg-mobile-proxy-css')) {{
            var st = document.createElement('style');
            st.id = 'emg-mobile-proxy-css';
            st.textContent = '@media screen and (max-width: 860px) {{' +
              'html, body {{ width: 100%; margin: 0 !important; overflow-x: auto !important; -webkit-text-size-adjust: 100%; box-sizing: border-box !important; }}' +
              '*, *:before, *:after {{ box-sizing: border-box; }}' +
              'img, svg, canvas, video, iframe {{ max-width: 100%; height: auto; }}' +
              '.emg-proxy-scroll {{ width: 100%; max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; display: block; }}' +
              'input:not([type="checkbox"]):not([type="radio"]), select, textarea {{ max-width: 100% !important; min-height: 34px; font-size: 14px !important; }}' +
              'button, input[type="button"], input[type="submit"], a.btn, .cbi-button {{ min-height: 34px; max-width: 100%; }}' +
              '.emg-mob-row2col {{ display: flex !important; flex-direction: column !important; width: 100% !important; max-width: 100% !important; min-width: 0 !important; height: auto !important; }}' +
              '.emg-mob-side, #menubar, #main_nav, #leftmenu, #menu, .nav-sidebar, .sidebar, .side-nav, .left-menu, .cbi-tabmenu, aside, .el-aside, .ant-layout-sider {{ width: 100% !important; min-width: 0 !important; max-width: 100% !important; float: none !important; position: relative !important; left: auto !important; right: auto !important; top: auto !important; bottom: auto !important; height: auto !important; min-height: 0 !important; flex: none !important; }}' +
              '.emg-mob-side *:not(#emgMobMenuBtn) {{ position: static !important; bottom: auto !important; left: auto !important; }}' +
              '.emg-mob-side.emg-collapsed {{ max-height: 58px !important; min-height: 46px !important; overflow: hidden !important; padding: 6px 96px 6px 10px !important; }}' +
              '.emg-mob-side.emg-collapsed > *:not(:first-child):not(#emgMobMenuBtn) {{ display: none !important; }}' +
              '.emg-mob-side.emg-collapsed > * {{ margin-top: 0 !important; margin-bottom: 0 !important; max-height: 44px !important; }}' +
              '.emg-mob-side:not(.emg-collapsed) {{ padding-top: 46px !important; padding-bottom: 10px !important; }}' +
              '.emg-mob-main, #maincontent, .main-content, #content, .content, .container, .container-fluid, .wrapper, .main-wrapper, .el-main, .ant-layout-content {{ width: 100% !important; min-width: 0 !important; max-width: 100% !important; margin-left: 0 !important; left: 0 !important; padding-left: 6px !important; padding-right: 6px !important; float: none !important; flex: 1 1 auto !important; }}' +
              'form, .cbi-section, .cbi-map, fieldset {{ max-width: 100% !important; min-width: 0 !important; }}' +
              '#emgMobMenuBtn {{ position: absolute !important; top: 9px !important; right: 10px !important; z-index: 9999 !important; background: rgba(37,99,235,0.92) !important; color: #ffffff !important; border: 1px solid rgba(56,189,248,0.65) !important; border-radius: 7px !important; padding: 5px 11px !important; font-size: 12px !important; font-weight: 700 !important; line-height: 1.2 !important; cursor: pointer !important; box-shadow: 0 2px 8px rgba(0,0,0,0.35) !important; }}' +
              '}}';
            document.head.appendChild(st);
          }}
        }}
        if (document.body && vw <= 860) {{
          var maxW = vw - 12;
          // Detectar sidebars laterales por geometría real (compat. Antminer Vue, WhatsMiner, LuCI, Routers)
          var sideCandidate = null;
          var nodes = document.querySelectorAll('aside, nav, div, section');
          for (var si = 0; si < nodes.length && si < 220; si++) {{
            var elS = nodes[si];
            if (elS.id === 'emgMobMenuBtn' || elS.classList.contains('emg-mob-side')) {{
              if (elS.classList.contains('emg-mob-side')) sideCandidate = elS;
              continue;
            }}
            var stS = window.getComputedStyle(elS);
            if (!stS || stS.display === 'none' || stS.visibility === 'hidden') continue;
            var rS = elS.getBoundingClientRect();
            if (rS.left <= 24 && rS.width >= 110 && rS.width <= vw * 0.68 && rS.height >= Math.max(260, vh * 0.45)) {{
              // Evitar contenedores raíz completos; elegir el panel lateral con ítems de menú dentro
              var hasMenuTxt = /dashboard|settings|ip setting|system|miner|pool|network|status|overview|wireless|reboot/i.test(elS.textContent || '');
              var childDivs = elS.children ? elS.children.length : 0;
              if (hasMenuTxt && childDivs >= 2 && rS.width < vw * 0.72) {{
                sideCandidate = elS;
              }}
            }}
          }}
          if (sideCandidate) {{
            if (!sideCandidate.classList.contains('emg-mob-side')) {{
              sideCandidate.classList.add('emg-mob-side');
              sideCandidate.classList.add('emg-collapsed');
            }}
            var sidePar = sideCandidate.parentElement;
            if (sidePar && sidePar !== document.body && sidePar !== document.documentElement) {{
              sidePar.classList.add('emg-mob-row2col');
              for (var k = 0; k < sidePar.children.length; k++) {{
                var sib = sidePar.children[k];
                if (sib !== sideCandidate && sib.tagName !== 'SCRIPT' && sib.tagName !== 'STYLE') {{
                  sib.classList.add('emg-mob-main');
                }}
              }}
            }}
            // Marcar también hermanos fijos con margin-left o left >= 100px
            var allMainCands = document.querySelectorAll('main, section, div');
            for (var mi = 0; mi < allMainCands.length && mi < 160; mi++) {{
              var mEl = allMainCands[mi];
              if (mEl === sideCandidate || sideCandidate.contains(mEl)) continue;
              var mSt = window.getComputedStyle(mEl);
              if (!mSt) continue;
              if ((parseFloat(mSt.marginLeft) || 0) >= 110 || (mSt.position === 'fixed' && (parseFloat(mSt.left) || 0) >= 110)) {{
                mEl.classList.add('emg-mob-main');
              }}
            }}
            if (!document.getElementById('emgMobMenuBtn')) {{
              var mBtn = document.createElement('button');
              mBtn.id = 'emgMobMenuBtn';
              mBtn.type = 'button';
              var syncBtnTxt = function(){{
                mBtn.textContent = sideCandidate.classList.contains('emg-collapsed') ? '☰ Menú' : '✕ Cerrar';
              }};
              syncBtnTxt();
              mBtn.addEventListener('click', function(ev){{
                ev.preventDefault();
                ev.stopPropagation();
                sideCandidate.classList.toggle('emg-collapsed');
                syncBtnTxt();
              }}, true);
              sideCandidate.appendChild(mBtn);
              // Colapsar automáticamente solo cuando se pulsa una opción final de navegación (sin submenú)
              sideCandidate.addEventListener('click', function(ev){{
                if (ev.target && ev.target.id === 'emgMobMenuBtn') return;
                var txtClick = (ev.target && ev.target.textContent || '').trim();
                var isParentToggle = /system|sistema|network|red|advanced|avanzado/i.test(txtClick) && ev.target.closest && ev.target.closest('div,li') && (ev.target.closest('div,li').querySelector('svg,i,[class*="arrow"],[class*="chevron"]'));
                if (!isParentToggle) {{
                  setTimeout(function(){{
                    sideCandidate.classList.add('emg-collapsed');
                    syncBtnTxt();
                  }}, 180);
                }}
              }}, false);
            }}
          }}
          var tables = document.querySelectorAll('table');
          for (var ti = 0; ti < tables.length; ti++) {{
            var tbl = tables[ti];
            if (!tbl.parentElement || tbl.parentElement.classList.contains('emg-proxy-scroll')) continue;
            if (tbl.scrollWidth > maxW || tbl.offsetWidth > maxW) {{
              var wr = document.createElement('div');
              wr.className = 'emg-proxy-scroll';
              tbl.parentNode.insertBefore(wr, tbl);
              wr.appendChild(tbl);
            }}
          }}
          var fixedEls = document.querySelectorAll('div, section, main, header, nav, form');
          for (var ei = 0; ei < fixedEls.length; ei++) {{
            var el = fixedEls[ei];
            if (el.id === 'emgMobMenuBtn') continue;
            var stEl = window.getComputedStyle(el);
            if (stEl && stEl.minWidth && parseFloat(stEl.minWidth) > maxW) {{
              el.style.minWidth = '0px';
              el.style.maxWidth = '100%';
            }}
            if (stEl && stEl.width && parseFloat(stEl.width) > vw + 4 && el.tagName !== 'TABLE') {{
              el.style.maxWidth = '100%';
            }}
          }}
        }}
        // Si es firmware legado basado en <frameset cols="...,*">, convertir columnas a filas en teléfono
        var fsets = document.querySelectorAll('frameset[cols]');
        for (var fi = 0; fi < fsets.length; fi++) {{
          var fs = fsets[fi];
          if ((window.innerWidth || 380) <= 860 && fs.getAttribute('cols') && fs.getAttribute('cols').indexOf(',') !== -1) {{
            fs.removeAttribute('cols');
            if (!fs.getAttribute('rows')) fs.setAttribute('rows', '84px,*');
          }}
        }}
      }} catch(e) {{}}
    }};
    var _emgMobTimer = null;
    var emgScheduleMobileSetup = function(){{
      emgMobileSetup();
      setTimeout(emgMobileSetup, 450);
      setTimeout(emgMobileSetup, 1200);
      setTimeout(emgMobileSetup, 2500);
      setTimeout(emgMobileSetup, 4200);
    }};
    if (document.readyState === 'loading') {{
      document.addEventListener('DOMContentLoaded', emgScheduleMobileSetup);
    }} else {{
      emgScheduleMobileSetup();
    }}
    window.addEventListener('load', emgScheduleMobileSetup);
    if (typeof MutationObserver !== 'undefined') {{
      var _emgObs = new MutationObserver(function(){{
        clearTimeout(_emgMobTimer);
        _emgMobTimer = setTimeout(emgMobileSetup, 250);
      }});
      var _emgStartObs = function(){{
        if (document.body) _emgObs.observe(document.body, {{ childList: true, subtree: true }});
      }};
      if (document.body) _emgStartObs();
      else document.addEventListener('DOMContentLoaded', _emgStartObs);
    }}
  }} catch(e) {{}}
  var origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function(method, url){{
    if (bloqueado) throw new Error("Proxy pausado");
    var args = Array.prototype.slice.call(arguments);
    args[1] = fixUrl(url);
    try {{
      var uDbg = args[1];
      this.addEventListener("loadend", function(){{
        if (this.status >= 400 || this.status === 0) logErr("XHR " + this.status, uDbg, this.statusText || "Error red");
      }});
    }} catch(e) {{}}
    return origOpen.apply(this, args);
  }};
  if (window.fetch) {{
    var origFetch = window.fetch;
    window.fetch = function(input, init){{
      if (bloqueado) return Promise.reject(new Error("Proxy pausado"));
      if (typeof input === "string" || (input && typeof input === "object" && typeof input.href === "string" && !input.url)) {{
        input = fixUrl(input);
      }} else if (input && typeof input.url === "string") {{
        var fixed = fixUrl(input.url);
        if (fixed !== input.url) {{
          input = new Request(fixed, input);
        }}
      }}
      var uDbgF = typeof input === "string" ? input : (input && input.url) || "";
      return origFetch.call(this, input, init).then(function(r){{
        if (r && r.status >= 400) logErr("FETCH " + r.status, uDbgF, r.statusText || "");
        return r;
      }}, function(err){{
        logErr("FETCH ERR", uDbgF, err && err.message || err);
        throw err;
      }});
    }};
  }}
  var origWinOpen = window.open;
  if (origWinOpen) {{
    window.open = function(url){{
      var args = Array.prototype.slice.call(arguments);
      if (typeof url === "string") args[0] = fixUrl(url);
      return origWinOpen.apply(this, args);
    }};
  }}
  if (window.history) {{
    ["pushState", "replaceState"].forEach(function(fn){{
      var origFn = window.history[fn];
      if (origFn) {{
        window.history[fn] = function(st, title, url){{
          var args = Array.prototype.slice.call(arguments);
          if (typeof url === "string") args[2] = fixUrl(url);
          return origFn.apply(window.history, args);
        }};
      }}
    }});
  }}
  try {{
    var origSetAttr = Element.prototype.setAttribute;
    Element.prototype.setAttribute = function(name, val){{
      var nl = String(name || "").toLowerCase();
      if ((nl === "src" || nl === "href" || nl === "action") && typeof val === "string") {{
        val = fixUrl(val);
      }}
      return origSetAttr.call(this, name, val);
    }};
    if (window.HTMLFormElement) {{
      var origSubmit = HTMLFormElement.prototype.submit;
      HTMLFormElement.prototype.submit = function(){{
        try {{
          var act = this.getAttribute("action");
          if (act) {{
            var fixedAct = fixUrl(act);
            if (fixedAct !== act) origSetAttr.call(this, "action", fixedAct);
          }}
        }} catch(e) {{}}
        return origSubmit.apply(this, arguments);
      }};
    }}
    document.addEventListener("submit", function(ev){{
      var f = ev && ev.target;
      if (f && f.tagName === "FORM") {{
        var act = f.getAttribute("action");
        if (act) {{
          var fixedAct = fixUrl(act);
          if (fixedAct !== act) origSetAttr.call(f, "action", fixedAct);
        }}
      }}
    }}, true);
    var patchProp = function(Proto, prop){{
      if (!Proto || !Proto.prototype) return;
      var desc = Object.getOwnPropertyDescriptor(Proto.prototype, prop);
      if (desc && desc.set && desc.configurable) {{
        Object.defineProperty(Proto.prototype, prop, {{
          configurable: true,
          enumerable: desc.enumerable,
          get: desc.get,
          set: function(v){{ return desc.set.call(this, fixUrl(v)); }}
        }});
      }}
    }};
    var fixHtmlStr = function(h){{
      if (typeof h !== "string" || h.indexOf("/") === -1) return h;
      if (!/(?:href|src|action|background|poster|data\\s*=|url\\s*=|<base)/i.test(h)) return h;
      var parts = h.split(/(<script\\b[^>]*>[\\s\\S]*?<\\/script>|<style\\b[^>]*>[\\s\\S]*?<\\/style>)/i);
      for (var k = 0; k < parts.length; k++) {{
        var p = parts[k];
        if (!p) continue;
        if (/^<script\\b/i.test(p)) {{
          var idxGt = p.indexOf(">");
          if (idxGt > 0) {{
            var tagOpen = p.slice(0, idxGt + 1).replace(/\\b(src\\s*=\\s*['"]?)(?!\\/\\/|\\/proxy\\/)\\//i, "$1" + P + "/");
            parts[k] = tagOpen + p.slice(idxGt + 1);
          }}
        }} else if (!/^<style\\b/i.test(p)) {{
          p = p.replace(/(<base\\b[^>]*\\bhref\\s*=\\s*['"]?)(?!\\/\\/|\\/proxy\\/)\\//gi, "$1" + P + "/");
          p = p.replace(/\\b(href|src|action|background|poster)\\s*=\\s*(['"])(?!\\/\\/|\\/proxy\\/)\\//gi, "$1=$2" + P + "/");
          p = p.replace(/(<object\\b[^>]*?\\sdata\\s*=\\s*['"]?)(?!\\/\\/|\\/proxy\\/)\\//gi, "$1" + P + "/");
          p = p.replace(/(<[a-zA-Z][^>]*?\\s(?:href|src|action|background|poster)\\s*=\\s*)(?!['"])(?!\\/\\/|\\/proxy\\/)\\//gi, "$1" + P + "/");
          p = p.replace(/(content\\s*=\\s*['"][^'"]*\\burl\\s*=\\s*['"]?)(?!\\/\\/|\\/proxy\\/)\\//gi, "$1" + P + "/");
          parts[k] = p;
        }}
      }}
      return parts.join("");
    }};
    if (!WC) {{
      var origDocWrite = document.write;
      var origDocWriteln = document.writeln;
      if (origDocWrite) {{
        document.write = function(){{
          var args = [];
          for (var j = 0; j < arguments.length; j++) args.push(fixHtmlStr(arguments[j]));
          return origDocWrite.apply(document, args);
        }};
      }}
      if (origDocWriteln) {{
        document.writeln = function(){{
          var args = [];
          for (var j = 0; j < arguments.length; j++) args.push(fixHtmlStr(arguments[j]));
          return origDocWriteln.apply(document, args);
        }};
      }}
      if (Element.prototype.insertAdjacentHTML) {{
        var origInsAdj = Element.prototype.insertAdjacentHTML;
        Element.prototype.insertAdjacentHTML = function(pos, text){{
          return origInsAdj.call(this, pos, fixHtmlStr(text));
        }};
      }}
      var ihDesc = Object.getOwnPropertyDescriptor(Element.prototype, "innerHTML");
      if (ihDesc && ihDesc.set && ihDesc.configurable) {{
        Object.defineProperty(Element.prototype, "innerHTML", {{
          configurable: true,
          enumerable: ihDesc.enumerable,
          get: ihDesc.get,
          set: function(v){{ return ihDesc.set.call(this, fixHtmlStr(v)); }}
        }});
      }}
    }}
    patchProp(window.HTMLScriptElement, "src");
    patchProp(window.HTMLImageElement, "src");
    patchProp(window.HTMLIFrameElement, "src");
    patchProp(window.HTMLFrameElement, "src");
    patchProp(window.HTMLLinkElement, "href");
    patchProp(window.HTMLAnchorElement, "href");
    patchProp(window.HTMLFormElement, "action");
    patchProp(window.HTMLObjectElement, "data");
    if (window.navigator && navigator.sendBeacon) {{
      var origBeacon = navigator.sendBeacon;
      navigator.sendBeacon = function(url, data){{
        return origBeacon.call(navigator, fixUrl(url), data);
      }};
    }}
  }} catch(e) {{}}
}})();
</script>"""

def _reescribir_urls_absolutas_ip(txt, prefix, target_ip):
    hosts = [re.escape(target_ip)] if target_ip else []
    hosts.extend(re.escape(d) for d in _DOMINIOS_ROUTERS_LOCALES)
    if not hosts:
        return txt
    hosts_pat = "|".join(hosts)
    return re.sub(
        rf'(?<![:\w])(?:https?:)?//(?:{hosts_pat})(?::\d+)?(/(?=[^\s"\'<>\)]*)|(?=["\'\s<>)]|$))',
        lambda m: f"{prefix}{m.group(1) or '/'}",
        txt,
        flags=re.IGNORECASE
    )

def _reescribir_js_redirects(txt, prefix):
    txt = re.sub(
        r'(\b(?:(?:[A-Za-z_$][\w$]*|\[\s*(?:\d+|[\'"][^\'"\n]+[\'"])\s*\])\.)*location(?:\.href|\.pathname)?\s*=\s*)([\'`"])(?!//|/proxy/)/',
        rf'\1\2{prefix}/',
        txt
    )
    txt = re.sub(
        r'(\blocation\.(?:replace|assign)\s*\(\s*)([\'`"])(?!//|/proxy/)/',
        rf'\1\2{prefix}/',
        txt
    )
    return txt

def _reescribir_location_reads(txt):
    return re.sub(
        r'(?<![.\w$"\'`])((?:(?:window|top|self|parent|document)\.)?location)\.pathname\b(?!\s*(?:=(?!=)|:|\+=))',
        r'(typeof __emgLocPath==="function"?__emgLocPath(\1):\1.pathname)',
        txt
    )

def _reescribir_prefijos_rutas_js(txt, prefix):
    for ruta in _PREFIJOS_RUTA_ROUTER:
        txt = (
            txt.replace(f'"{ruta}', f'"{prefix}{ruta}')
               .replace(f"'{ruta}", f"'{prefix}{ruta}")
               .replace(f'`{ruta}', f'`{prefix}{ruta}')
        )
    return txt

def _reescribir_atributos_html(chunk, prefix):
    chunk = re.sub(r'(?i)(<meta\b[^>]*\bname\s*=\s*[\'"]?referrer[\'"]?[^>]*\bcontent\s*=\s*[\'"]?)(?:no-referrer|origin(?:-when-cross-origin)?|same-origin)([\'"]?)', r'\1no-referrer-when-downgrade\2', chunk)
    chunk = re.sub(r'(?i)(<base\b[^>]*\bhref\s*=\s*[\'"]?)(?!//|/proxy/)/', rf'\1{prefix}/', chunk)
    chunk = re.sub(r'(?i)\b(href|src|action|background|poster|formaction)\s*=\s*([\'"])(?!//|/proxy/)/', rf'\1=\2{prefix}/', chunk)
    chunk = re.sub(r'(?i)(<object\b[^>]*?\sdata\s*=\s*[\'"]?)(?!//|/proxy/)/', rf'\1{prefix}/', chunk)
    chunk = re.sub(r'(?i)(<[a-zA-Z][^>]*?\s(?:href|src|action|background|poster|formaction)\s*=\s*)(?![\'"])(?!//|/proxy/)/', rf'\1{prefix}/', chunk)
    chunk = re.sub(r'(?i)(?<![.\w$])url\(\s*([\'"]?)(?!//|/proxy/)/', rf'url(\1{prefix}/', chunk)
    chunk = re.sub(r'(?i)(content\s*=\s*[\'"][^\'"]*\burl\s*=\s*[\'"]?)(?!//|/proxy/)/', rf'\1{prefix}/', chunk)
    return chunk

def _reescribir_html_seguro(html_txt, prefix, target_ip):
    partes = re.split(r'(?is)(<script\b[^>]*>.*?</script>|<style\b[^>]*>.*?</style>)', html_txt)
    salida = []
    for p in partes:
        if not p:
            continue
        pl = p.lstrip()
        if pl[:7].lower() == "<script":
            idx_gt = p.find(">")
            if idx_gt > 0:
                apertura = _reescribir_atributos_html(_reescribir_urls_absolutas_ip(p[:idx_gt + 1], prefix, target_ip), prefix)
                cuerpo = _reescribir_location_reads(_reescribir_prefijos_rutas_js(_reescribir_js_redirects(_reescribir_urls_absolutas_ip(p[idx_gt + 1:], prefix, target_ip), prefix), prefix))
                salida.append(apertura + cuerpo)
            else:
                salida.append(_reescribir_urls_absolutas_ip(p, prefix, target_ip))
        elif pl[:6].lower() == "<style":
            p = _reescribir_urls_absolutas_ip(p, prefix, target_ip)
            p = re.sub(r'(?i)(?<![.\w$])url\(\s*([\'"]?)(?!//|/proxy/)/', rf'url(\1{prefix}/', p)
            p = re.sub(r'(?i)(@import\s+[\'"])(?!//|/proxy/)/', rf'\1{prefix}/', p)
            salida.append(p)
        else:
            p = _reescribir_urls_absolutas_ip(p, prefix, target_ip)
            p = _reescribir_atributos_html(p, prefix)
            p = _reescribir_js_redirects(p, prefix)
            p = _reescribir_prefijos_rutas_js(p, prefix)
            salida.append(p)
    return "".join(salida)

def _reescribir_contenido_proxy(body_bytes, content_type, prefix, target_ip="", is_document=False, wildcard_mode=False, is_router=False):
    ct = (content_type or "").lower()
    if not any(t in ct for t in ("text/html", "application/xhtml+xml", "text/css", "javascript", "application/json")):
        return body_bytes, False
    try:
        try:
            txt = body_bytes.decode("utf-8")
        except UnicodeDecodeError:
            txt = body_bytes.decode("latin-1", errors="ignore")

        if wildcard_mode:
            txt = _reescribir_urls_absolutas_ip(txt, "", target_ip)
            if "text/html" in ct or "application/xhtml+xml" in ct:
                txt_strip = txt.lstrip("\ufeff \t\r\n")
                es_doc_html = bool(re.search(r'(?is)<\s*(?:!doctype|html|head|body|frameset)\b', txt_strip))
                es_json_o_xml = txt_strip.startswith(("{", "[")) or (txt_strip.startswith("<?xml") and not es_doc_html)
                if not es_json_o_xml and "<" in txt_strip and (es_doc_html or is_document):
                    interceptor = _construir_interceptor_js("", target_ip=target_ip, wildcard_mode=True, is_router=is_router)
                    if re.search(r'(?i)<head[^>]*>', txt):
                        txt = re.sub(r'(?i)(<head[^>]*>)', lambda m: m.group(1) + interceptor, txt, count=1)
                    elif re.search(r'(?i)<html[^>]*>', txt):
                        txt = re.sub(r'(?i)(<html[^>]*>)', lambda m: m.group(1) + interceptor, txt, count=1)
                    else:
                        txt = interceptor + txt
            return txt.encode("utf-8"), True

        if "text/html" in ct or "application/xhtml+xml" in ct:
            txt_strip = txt.lstrip("\ufeff \t\r\n")
            es_doc_html = bool(re.search(r'(?is)<\s*(?:!doctype|html|head|body|frameset)\b', txt_strip))
            es_json_o_xml = txt_strip.startswith(("{", "[")) or (txt_strip.startswith("<?xml") and not es_doc_html)
            if es_json_o_xml:
                txt = _reescribir_urls_absolutas_ip(txt, prefix, target_ip)
            elif "<" not in txt_strip:
                txt = _reescribir_urls_absolutas_ip(txt, prefix, target_ip)
                txt = _reescribir_js_redirects(txt, prefix)
                txt = _reescribir_prefijos_rutas_js(txt, prefix)
            else:
                txt = _reescribir_html_seguro(txt, prefix, target_ip)
                if es_doc_html or is_document:
                    interceptor = _construir_interceptor_js(prefix, target_ip=target_ip, wildcard_mode=False, is_router=is_router)
                    if re.search(r'(?i)<head[^>]*>', txt):
                        txt = re.sub(r'(?i)(<head[^>]*>)', lambda m: m.group(1) + interceptor, txt, count=1)
                    elif re.search(r'(?i)<html[^>]*>', txt):
                        txt = re.sub(r'(?i)(<html[^>]*>)', lambda m: m.group(1) + interceptor, txt, count=1)
                    else:
                        txt = interceptor + txt
        elif "text/css" in ct:
            txt = _reescribir_urls_absolutas_ip(txt, prefix, target_ip)
            txt = re.sub(r'(?i)(?<![.\w$])url\(\s*([\'"]?)(?!//|/proxy/)/', rf'url(\1{prefix}/', txt)
            txt = re.sub(r'(?i)(@import\s+[\'"])(?!//|/proxy/)/', rf'\1{prefix}/', txt)
        elif "javascript" in ct:
            txt = _reescribir_urls_absolutas_ip(txt, prefix, target_ip)
            txt = _reescribir_js_redirects(txt, prefix)
            txt = _reescribir_prefijos_rutas_js(txt, prefix)
            txt = _reescribir_location_reads(txt)
        elif "application/json" in ct:
            txt = _reescribir_urls_absolutas_ip(txt, prefix, target_ip)
        return txt.encode("utf-8"), True
    except Exception:
        return body_bytes, False

_PROXY_SW_JS = r"""
const EMG_PROXY_RE = /^https?:\/\/[^/]+(\/proxy\/\d+\.\d+\.\d+\.\d+)/i;
const EMG_PANEL_PREFIXES = ['/login', '/register', '/logout', '/resumen', '/mineros', '/granjas', '/racks', '/hosting', '/planes', '/plan', '/alertas', '/watchdog', '/proteccion', '/firmware', '/soporte', '/ajustes', '/admin', '/panel_admin', '/api/', '/cmd/', '/static/', '/compatibilidad', '/guia', '/privacidad', '/terminos', '/descargar', '/favicon.ico', '/sitemap.xml'];
const knownProxyClients = new Map();

function esRutaPanel(p) {
  if (!p || p === '/') return true;
  for (let i = 0; i < EMG_PANEL_PREFIXES.length; i++) {
    const px = EMG_PANEL_PREFIXES[i];
    if (px.endsWith('/')) {
      if (p.indexOf(px) === 0) return true;
    } else if (p === px || p.indexOf(px + '/') === 0) {
      return true;
    }
  }
  return false;
}

self.addEventListener('install', function(){
  self.skipWaiting();
});

self.addEventListener('activate', function(ev){
  ev.waitUntil((async function(){
    await self.clients.claim();
    try {
      const list = await self.clients.matchAll({ includeUncontrolled: true });
      for (const c of list) {
        const m = c.url && c.url.match(EMG_PROXY_RE);
        if (m) knownProxyClients.set(c.id, m[1]);
      }
    } catch(e) {}
  })());
});

self.addEventListener('message', function(ev){
  try {
    const d = ev.data || {};
    if (d.tipo === 'register_proxy_client' && d.prefix && ev.source && ev.source.id) {
      knownProxyClients.set(ev.source.id, d.prefix);
    }
  } catch(e) {}
});

self.addEventListener('fetch', function(ev){
  try {
    const req = ev.request;
    const url = new URL(req.url);
    if (url.origin !== self.location.origin) return;
    const p = url.pathname || '/';
    if (p.indexOf('/proxy/') === 0 || p.indexOf('/ws/') === 0 || p === '/proxy-sw.js' || p === '/robots.txt' || esRutaPanel(p)) return;

    let syncPrefix = '';
    if (req.referrer) {
      const mRef = req.referrer.match(EMG_PROXY_RE);
      if (mRef) syncPrefix = mRef[1];
    }
    if (!syncPrefix && ev.clientId && knownProxyClients.has(ev.clientId)) {
      syncPrefix = knownProxyClients.get(ev.clientId) || '';
    }
    if (!syncPrefix) return;

    const targetUrl = url.origin + syncPrefix + p + (url.search || '');
    if (req.mode === 'navigate') {
      ev.respondWith(Promise.resolve(Response.redirect(targetUrl, req.method === 'POST' ? 307 : 302)));
      return;
    }
    if (req.cache === 'only-if-cached' && req.mode !== 'same-origin') return;

    ev.respondWith((async function(){
      const hasBody = req.method !== 'GET' && req.method !== 'HEAD';
      const hdrs = new Headers();
      req.headers.forEach(function(v, k){
        try { hdrs.append(k, v); } catch(e) {}
      });
      const init = {
        method: req.method,
        headers: hdrs,
        mode: 'same-origin',
        credentials: 'same-origin',
        cache: 'no-store',
        redirect: req.redirect === 'manual' ? 'manual' : 'follow'
      };
      if (hasBody) {
        init.body = await req.arrayBuffer();
      }
      return fetch(targetUrl, init);
    })());
  } catch(e) {}
});
""".strip()

def _establecer_cookie_wc(flask_resp, host_wc, owner, ip, agent_id, farm_id, scheme, is_router, is_https=True, secret=b""):
    tok = _crear_token_hmac({
        "o": owner,
        "ip": ip,
        "ag": agent_id,
        "fid": farm_id,
        "sc": scheme,
        "ir": 1 if is_router else 0,
        "h": host_wc,
        "exp": int(time.time()) + 4 * 3600
    }, secret)
    flask_resp.set_cookie(
        "emg_wc_session",
        tok,
        path="/",
        max_age=4 * 3600,
        httponly=True,
        secure=bool(is_https),
        samesite="Lax"
    )

def _ejecutar_proxy_http(owner, ip, subpath, scheme, agent_id, farm_id, is_router, wildcard_mode=False, wildcard_host="", wildcard_dom="", is_https=True, secret_bytes=b""):
    raw_qs = request.query_string.decode('utf-8', errors='ignore')
    qs_clean = _filtrar_qs_proxy(raw_qs, wildcard_mode=wildcard_mode)
    clean_sub = (subpath or "").lstrip("/")
    target_path = "/" + clean_sub + (f"?{qs_clean}" if qs_clean else "")

    prefix = "" if wildcard_mode else f"/proxy/{ip}"
    fwd_headers = {}
    for h_name, h_val in request.headers.items():
        hl = str(h_name).lower()
        if hl in _HEADERS_PROXY_NO_REENVIAR or hl.startswith(('sec-fetch-', 'sec-ch-ua')) or not h_val:
            continue
        fwd_headers[str(h_name)] = str(h_val)

    ck_filtrada = _filtrar_cookies_panel(request.headers.get('Cookie'), flask_session_val=request.cookies.get('session') or "")
    if ck_filtrada:
        fwd_headers['Cookie'] = ck_filtrada

    ref_path = "/"
    raw_ref = request.headers.get('Referer') or ""
    if raw_ref:
        try:
            u_ref = urlparse(raw_ref)
            p_ref = u_ref.path or "/"
            if wildcard_mode:
                if (u_ref.netloc or "").split(":")[0].lower() == wildcard_host:
                    ref_path = p_ref
            elif p_ref.startswith(prefix):
                ref_path = p_ref[len(prefix):] or "/"
        except Exception:
            pass
    fwd_headers.setdefault('User-Agent', 'Mozilla/5.0')
    fwd_headers['Referer'] = f'{scheme}://{ip}{ref_path}'
    if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
        fwd_headers['Origin'] = f'{scheme}://{ip}'

    raw_body = request.get_data() or b""
    body_b64 = base64.b64encode(raw_body).decode('ascii') if raw_body else ""

    resp = enviar_peticion_proxy(
        owner=owner,
        ip=ip,
        method=request.method,
        path=target_path,
        headers=fwd_headers,
        body_b64=body_b64,
        scheme=scheme,
        agent_id=agent_id,
        timeout=11.0,
        farm_id=farm_id,
        is_router=is_router
    )

    need_https_fallback = (
        clean_sub == "" and request.method == "GET" and scheme == "http"
        and (
            (resp.get("error") and "No hay ningún Agente" not in str(resp.get("error")) and "Tiempo de espera agotado" not in str(resp.get("error")))
            or (int(resp.get("status") or 0) == 400 and b"https" in base64.b64decode(resp.get("body_b64") or "").lower())
        )
    )
    scheme_cambiado = False
    if need_https_fallback:
        https_headers = dict(fwd_headers)
        https_headers['Referer'] = f'https://{ip}{ref_path}'
        https_headers.pop('Origin', None)
        resp_https = enviar_peticion_proxy(
            owner=owner,
            ip=ip,
            method="GET",
            path=target_path,
            headers=https_headers,
            body_b64="",
            scheme="https",
            agent_id=agent_id,
            timeout=8.0,
            farm_id=farm_id,
            is_router=is_router
        )
        if not resp_https.get("error"):
            resp = resp_https
            scheme = "https"
            scheme_cambiado = True

    if resp.get("error"):
        err_msg = html.escape(str(resp['error']))
        next_scheme = 'http' if scheme == 'https' else 'https'
        if wildcard_mode:
            toggle_url = f"/?__emg_scheme={next_scheme}"
            back_url = f"{'https' if is_https else 'http'}://{wildcard_dom}/granjas" if wildcard_dom else "/granjas"
        else:
            fid_q = f"&farm_id={quote(farm_id)}" if farm_id else ""
            ag_q = quote(agent_id)
            toggle_url = f"/proxy/{quote(ip)}/?scheme={next_scheme}&agent_id={ag_q}{fid_q}"
            back_url = "/granjas"
        html_err = f"""
        <div style="background:#0d0f17;color:#fff;font-family:sans-serif;padding:36px;min-height:100vh;">
            <h2 style="color:#ff5252;">⚠️ Proxy Web Local — {html.escape(ip)}</h2>
            <p style="color:#9499b0;">{err_msg}</p>
            <p style="font-size:0.9em;color:#cbd5e1;">Si el equipo o router usa HTTPS, o si estás en otra red, prueba cambiar el protocolo:</p>
            <a href="{toggle_url}" style="display:inline-block;background:#3366ff;color:#fff;padding:9px 16px;border-radius:6px;text-decoration:none;font-weight:bold;margin-right:8px;">
                🔄 Probar con {'HTTP' if scheme=='https' else 'HTTPS'}
            </a>
            <a href="{back_url}" style="display:inline-block;background:#25283a;color:#fff;padding:9px 16px;border-radius:6px;text-decoration:none;">
                ↩ Volver a Granjas
            </a>
        </div>
        """
        return Response(html_err, status=502, mimetype="text/html")

    try:
        status_code = int(resp.get("status") or 200)
    except Exception:
        status_code = 200
    if not (100 <= status_code <= 599):
        status_code = 502
    if status_code == 401 and not is_router and not any(str(k).lower() == 'authorization' for k in fwd_headers):
        www_auth = obtener_header_ci(resp.get("headers") or {}, "WWW-Authenticate")
        if www_auth:
            p_usr, p_pwd = _buscar_credenciales_asic_proxy(owner, ip, farm_id=farm_id, agent_id=agent_id)
            if p_pwd:
                auth_hdr = construir_auth_header_asic(www_auth, request.method, target_path, p_usr, p_pwd)
                if auth_hdr:
                    hdrs_auth = dict(fwd_headers)
                    hdrs_auth['Authorization'] = auth_hdr
                    resp_auth = enviar_peticion_proxy(
                        owner=owner,
                        ip=ip,
                        method=request.method,
                        path=target_path,
                        headers=hdrs_auth,
                        body_b64=body_b64,
                        scheme=scheme,
                        agent_id=agent_id,
                        timeout=10.0,
                        farm_id=farm_id,
                        is_router=is_router
                    )
                    if not resp_auth.get("error"):
                        resp = resp_auth
                        try:
                            status_code = int(resp.get("status") or 200)
                        except Exception:
                            status_code = 200
                        if not (100 <= status_code <= 599):
                            status_code = 502

    if status_code >= 400:
        print(f"[PROXY_HTTP] {ip}{target_path} -> {status_code}")
    resp_headers = resp.get("headers") or {}
    try:
        body_bytes = base64.b64decode(resp.get("body_b64") or "")
    except Exception:
        body_bytes = b""

    content_type = ""
    for k, v in resp_headers.items():
        if str(k).lower() == "content-type":
            content_type = str(v)
            break
    if not content_type and clean_sub:
        guess_ct, _ = mimetypes.guess_type(clean_sub)
        if guess_ct:
            content_type = guess_ct
    elif "text/plain" in content_type.lower() and clean_sub.lower().endswith(('.js', '.css', '.html', '.htm', '.xhtml')):
        guess_ct, _ = mimetypes.guess_type(clean_sub)
        if guess_ct:
            content_type = guess_ct

    if (not content_type or "text/plain" in content_type.lower() or "octet-stream" in content_type.lower()) and body_bytes:
        sniff = body_bytes[:512].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        if sniff.startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<frameset", b"<script", b"<meta", b"<title", b"<div", b"<form")):
            content_type = "text/html; charset=utf-8"

    is_document = (request.headers.get('Sec-Fetch-Dest') in ('document', 'frame', 'iframe')) or (clean_sub == '' and request.method == 'GET')
    has_attachment = any(str(k).lower() == 'content-disposition' and 'attachment' in str(v).lower() for k, v in resp_headers.items())
    if is_document and not has_attachment and (not content_type or 'octet-stream' in content_type.lower()):
        content_type = "text/html; charset=utf-8"
    if status_code in (204, 304) or (100 <= status_code < 200):
        body_bytes = b""
        fue_reescrito = False
    else:
        body_bytes, fue_reescrito = _reescribir_contenido_proxy(
            body_bytes, content_type, prefix, target_ip=ip, is_document=is_document, wildcard_mode=wildcard_mode, is_router=is_router
        )
    flask_resp = Response(body_bytes, status=status_code)

    if content_type and status_code not in (204, 304):
        ct_clean = re.sub(r'[\r\n\x00]+', ' ', content_type).strip()
        ct_out = re.sub(r'(?i)charset\s*=\s*[^;\s]+', 'charset=utf-8', ct_clean) if fue_reescrito else ct_clean
        flask_resp.headers["Content-Type"] = ct_out

    es_estatico = request.method == 'GET' and status_code == 200 and clean_sub.lower().endswith(_EXT_ESTATICAS)

    _hop_headers_block = (
        "content-type", "content-length", "transfer-encoding", "connection",
        "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
        "te", "trailer", "upgrade", "content-encoding", "x-frame-options", "content-security-policy"
    )
    for k, v in resp_headers.items():
        k_clean = re.sub(r'[\r\n\x00]+', '', str(k)).strip()
        kl = k_clean.lower()
        if not k_clean or kl in _hop_headers_block:
            continue
        if kl == "location":
            loc = re.sub(r'[\r\n\x00]+', '', str(v)).strip()
            hosts_loc = "|".join([re.escape(ip)] + [re.escape(d) for d in _DOMINIOS_ROUTERS_LOCALES])
            m_abs = re.match(rf'^(https?)://(?:{hosts_loc})(?::\d+)?(/.*)?$', loc, re.IGNORECASE)
            if m_abs:
                loc_scheme = m_abs.group(1).lower()
                loc_path = m_abs.group(2) or "/"
                if wildcard_mode:
                    loc = loc_path
                    if loc_scheme == "https" and scheme != "https":
                        scheme = "https"
                        scheme_cambiado = True
                else:
                    loc = prefix + loc_path
                    if loc_scheme == "https" and "scheme=" not in loc:
                        loc += ("&scheme=https" if "?" in loc else "?scheme=https")
            elif not wildcard_mode:
                if loc.startswith("/"):
                    loc = prefix + loc
                elif not loc.startswith("http://") and not loc.startswith("https://"):
                    base_sub = "/" + clean_sub if clean_sub else "/"
                    loc_res = urljoin(base_sub, loc)
                    if not loc_res.startswith("/"):
                        loc_res = "/" + loc_res
                    loc = prefix + loc_res
            if loc:
                flask_resp.headers["Location"] = loc
        elif kl == "set-cookie":
            cookies_list = v if isinstance(v, list) else [v]
            for ck in cookies_list:
                ck_raw = re.sub(r'[\r\n\x00]+', '', str(ck))
                ck_clean = re.sub(r'(?i);\s*Domain=[^;]+', '', ck_raw)
                if not wildcard_mode or not is_https:
                    ck_clean = re.sub(r'(?i);\s*Secure\b', '', ck_clean)
                ck_clean = re.sub(r'(?i);\s*SameSite\s*=\s*[^;]+', '', ck_clean)
                if not wildcard_mode:
                    if re.search(r'(?i);\s*Path=', ck_clean):
                        ck_clean = re.sub(r'(?i);\s*Path=[^;]+', f'; Path={prefix}', ck_clean)
                    else:
                        ck_clean = f"{ck_clean}; Path={prefix}"
                elif not re.search(r'(?i);\s*Path=', ck_clean):
                    ck_clean = f"{ck_clean}; Path=/"
                if ck_clean:
                    flask_resp.headers.add("Set-Cookie", ck_clean)
        elif kl == "www-authenticate" or (kl == "etag" and not fue_reescrito):
            v_clean = re.sub(r'[\r\n\x00]+', ' ', str(v)).strip()
            if v_clean:
                flask_resp.headers[k_clean] = v_clean
        elif kl == "cache-control" and not es_estatico and not fue_reescrito:
            v_clean = re.sub(r'[\r\n\x00]+', ' ', str(v)).strip()
            if v_clean:
                flask_resp.headers[k_clean] = v_clean

    if fue_reescrito:
        flask_resp.headers["Cache-Control"] = "private, no-store, max-age=0"
    elif es_estatico:
        flask_resp.headers["Cache-Control"] = "private, max-age=300, must-revalidate"

    if wildcard_mode:
        if scheme_cambiado and secret_bytes and wildcard_host:
            _establecer_cookie_wc(flask_resp, wildcard_host, owner, ip, agent_id, farm_id, scheme, is_router, is_https=is_https, secret=secret_bytes)
    else:
        if request.args.get('scheme') or scheme == 'https':
            flask_resp.set_cookie('emg_proxy_scheme', scheme, path=prefix, max_age=3600, httponly=True)
        if request.args.get('agent_id'):
            flask_resp.set_cookie('emg_proxy_agent_id', agent_id, path=prefix, max_age=3600, httponly=True)
        if request.args.get('farm_id'):
            flask_resp.set_cookie('emg_proxy_farm_id', farm_id, path=prefix, max_age=3600, httponly=True)
        if request.args.get('is_router'):
            flask_resp.set_cookie('emg_proxy_is_router', '1' if is_router else '0', path=prefix, max_age=3600, httponly=True)

    return flask_resp

def init_tunel(app):
    app.config.setdefault('SOCK_SERVER_OPTIONS', {'ping_interval': 25})
    sock.init_app(app)

    @app.before_request
    def _proxy_wildcard_dispatch():
        wildcard_dom = _obtener_wildcard_domain()
        if not wildcard_dom:
            return None
        parsed = _parsear_host_wildcard(request.host, wildcard_dom)
        if not parsed:
            return None
        host_wc, ip = parsed
        g.es_wildcard_proxy = True
        is_https = request.is_secure or (request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https")
        secret = _clave_firma_proxy(app)

        launch_tok = request.args.get("__emg_launch")
        if launch_tok:
            data = _verificar_token_hmac(launch_tok, secret)
            if not data or data.get("h") != host_wc or not _es_ip_local_privada(data.get("ip")):
                return "Enlace de acceso al router expirado o inválido. Ábrelo nuevamente desde Granjas.", 403
            resp_red = redirect("/" + ("?diag=1" if request.args.get("diag") == "1" else ""), code=302)
            _establecer_cookie_wc(
                resp_red, host_wc, data["o"], data["ip"], data.get("ag", "default"),
                data.get("fid", ""), data.get("sc", "http"), bool(data.get("ir")), is_https=is_https, secret=secret
            )
            return resp_red

        wc_tok = request.cookies.get("emg_wc_session")
        ctx = _verificar_token_hmac(wc_tok, secret)
        if not ctx or ctx.get("h") != host_wc or ctx.get("ip") != ip:
            proto = "https" if is_https else "http"
            return Response(
                f'<div style="background:#0d0f17;color:#fff;font-family:sans-serif;padding:36px;min-height:100vh;">'
                f'<h2 style="color:#ff5252;">🔒 Sesión de router expirada</h2>'
                f'<p style="color:#9499b0;">Por seguridad, reabre este equipo desde tu panel de Granjas.</p>'
                f'<a href="{proto}://{html.escape(wildcard_dom)}/granjas" style="display:inline-block;background:#3366ff;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:bold;">↩ Ir a Granjas</a>'
                f'</div>',
                status=401, mimetype="text/html"
            )

        req_scheme = (request.args.get("__emg_scheme") or "").strip().lower()
        if req_scheme in ("http", "https"):
            clean_qs = _filtrar_qs_proxy(request.query_string.decode("utf-8", errors="ignore"), wildcard_mode=True)
            dest_p = (request.path or "/") + (f"?{clean_qs}" if clean_qs else "")
            resp_sc = redirect(dest_p, code=302)
            _establecer_cookie_wc(
                resp_sc, host_wc, ctx["o"], ip, ctx.get("ag", "default"),
                ctx.get("fid", ""), req_scheme, bool(ctx.get("ir")), is_https=is_https, secret=secret
            )
            return resp_sc

        return _ejecutar_proxy_http(
            owner=ctx["o"],
            ip=ip,
            subpath=request.path or "/",
            scheme=ctx.get("sc", "http"),
            agent_id=ctx.get("ag", "default"),
            farm_id=ctx.get("fid", ""),
            is_router=bool(ctx.get("ir")),
            wildcard_mode=True,
            wildcard_host=host_wc,
            wildcard_dom=wildcard_dom,
            is_https=is_https,
            secret_bytes=secret
        )

    @app.route('/proxy-sw.js')
    def proxy_service_worker():
        resp_sw = Response(_PROXY_SW_JS, mimetype='application/javascript; charset=utf-8')
        resp_sw.headers['Service-Worker-Allowed'] = '/'
        resp_sw.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
        return resp_sw

    @sock.route('/ws/agente')
    def ws_agente(ws):
        api_key = (request.args.get('api_key') or '').strip()
        agent_id = (request.args.get('agent_id') or 'default').strip()[:40] or 'default'

        owner = _verificar_api_key(api_key)
        if not owner:
            ws.close(1008, "API Key invalida")
            return

        clave = (owner.lower(), agent_id)
        with _lock:
            agentes_conectados[clave] = ws
            _ws_desconectado_ts.pop(clave, None)
        _marcar_estado_ws_bd(owner, agent_id, False)
        print(f"[WS] Agente conectado: {owner} ({agent_id})")

        try:
            while True:
                msg = ws.receive()
                if msg is None:
                    break
                try:
                    data = json.loads(msg)
                    if isinstance(data, dict) and data.get("tipo") in ("http_resp", "check_lan_ip_resp"):
                        req_id = data.get("req_id")
                        with _lock:
                            entry = _proxy_pendientes.get(req_id)
                        if entry:
                            entry["resp"] = data
                            entry["event"].set()
                except Exception:
                    pass
        except Exception as e:
            print(f"[WS] Error en {clave}: {e}")
        finally:
            era_actual = False
            with _lock:
                ws_actual = agentes_conectados.get(clave)
                if ws_actual is ws:
                    agentes_conectados.pop(clave, None)
                    _ws_desconectado_ts[clave] = time.time()
                    era_actual = True
                elif ws_actual is None:
                    _ws_desconectado_ts[clave] = time.time()
                    era_actual = True
                _ws_send_locks.pop(id(ws), None)
            if era_actual:
                _marcar_estado_ws_bd(owner, agent_id, True)
            print(f"[WS] Agente desconectado: {owner} ({agent_id})")

    @app.route('/proxy/<ip>', defaults={'subpath': ''}, methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS', 'HEAD'])
    @app.route('/proxy/<ip>/', defaults={'subpath': ''}, methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS', 'HEAD'])
    @app.route('/proxy/<ip>/<path:subpath>', methods=['GET', 'POST', 'PUT', 'DELETE', 'PATCH', 'OPTIONS', 'HEAD'])
    def proxy_web_local(ip, subpath):
        owner = session.get('usuario')
        if str(session.get('rol') or 'owner').lower() == 'tecnico':
            return "Permiso denegado para el rol Técnico.", 403
        if not owner:
            hdr_key = (request.headers.get('X-API-Key') or '').strip()
            owner_hdr = _verificar_api_key(hdr_key) if hdr_key else None
            if owner_hdr:
                # Verificar que la API Key no pertenezca a una subcuenta Técnico
                try:
                    con_rk = psycopg2.connect(DB_URL, connect_timeout=4)
                    cur_rk = con_rk.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                    cur_rk.execute("SELECT rol FROM usuarios WHERE api_key=%s LIMIT 1", (hdr_key,))
                    rk_r = cur_rk.fetchone() or {}
                    con_rk.close()
                    if str(rk_r.get('rol') or 'owner').lower() == 'tecnico':
                        return "Permiso denegado para el rol Técnico.", 403
                except Exception:
                    pass
                owner = owner_hdr
                session['usuario'] = owner_hdr
                session.permanent = True
            else:
                return redirect('/login')

        if request.path == f'/proxy/{ip}' and request.method == 'GET':
            qs = request.query_string.decode('utf-8', errors='ignore')
            return redirect(f'/proxy/{ip}/' + (f'?{qs}' if qs else ''))

        owner = owner or 'Admin'
        if not _es_ip_local_privada(ip):
            return "IP no permitida. Solo se permiten direcciones privadas de red local.", 403

        scheme = (request.args.get('scheme') or request.cookies.get('emg_proxy_scheme') or 'http').strip().lower()
        if scheme not in ('http', 'https'):
            scheme = 'http'

        farm_id = (request.args.get('farm_id') or request.cookies.get('emg_proxy_farm_id') or '').strip()
        is_router = (
            request.args.get('is_router') == '1'
            or request.cookies.get('emg_proxy_is_router') == '1'
            or ip.endswith('.1')
            or ip.endswith('.254')
        )

        agent_id = (
            (request.args.get('agent_id') or '').strip()
            or (request.cookies.get('emg_proxy_agent_id') or '').strip()
            or _resolver_agent_id_para_ip(owner, ip, farm_id=farm_id)
        )

        wildcard_dom = _obtener_wildcard_domain()
        if (
            wildcard_dom
            and subpath == ""
            and request.method == "GET"
            and request.args.get("no_wildcard") != "1"
            and not _parsear_host_wildcard(request.host, wildcard_dom)
        ):
            sub_host = _slug_host_wildcard(owner, agent_id, ip, wildcard_dom)
            secret = _clave_firma_proxy(app)
            ticket = _crear_token_hmac({
                "o": owner,
                "ip": ip,
                "ag": agent_id,
                "fid": farm_id,
                "sc": scheme,
                "ir": 1 if is_router else 0,
                "h": sub_host,
                "exp": int(time.time()) + 120
            }, secret)
            is_https = request.is_secure or (request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https")
            req_proto = "https" if is_https else "http"
            diag_q = "&diag=1" if request.args.get("diag") == "1" else ""
            return redirect(f"{req_proto}://{sub_host}/?__emg_launch={quote(ticket)}{diag_q}", code=302)

        is_https = request.is_secure or (request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower() == "https")
        return _ejecutar_proxy_http(
            owner=owner,
            ip=ip,
            subpath=subpath,
            scheme=scheme,
            agent_id=agent_id,
            farm_id=farm_id,
            is_router=is_router,
            wildcard_mode=False,
            is_https=is_https
        )

    @app.errorhandler(404)
    def _proxy_fallback_404(err):
        try:
            if not session.get('usuario'):
                return "Not Found", 404
            raw_ref = request.headers.get('Referer') or ""
            m_ref = re.match(r'^https?://[^/]+/proxy/(\d+\.\d+\.\d+\.\d+)(?:/|$)', raw_ref)
            if not m_ref:
                return "Not Found", 404
            ip_ref = m_ref.group(1)
            if not _es_ip_local_privada(ip_ref):
                return "Not Found", 404
            p_req = request.path or "/"
            if p_req.startswith(_RUTAS_PANEL_RESERVADAS):
                return "Not Found", 404
            qs_r = request.query_string.decode('utf-8', errors='ignore')
            dest = f"/proxy/{ip_ref}{p_req}" + (f"?{qs_r}" if qs_r else "")
            return redirect(dest, code=307)
        except Exception:
            return "Not Found", 404
