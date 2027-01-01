from flask import Flask, request, session, redirect, url_for, g, Response
from flask.sessions import SecureCookieSessionInterface
from werkzeug.exceptions import HTTPException
import psycopg2.extras, os, time, traceback, secrets, hashlib, json, re
from datetime import datetime, timedelta

from db import DB_URL, get_db, cerrar_conexion_bd, init_db, asegurar_bd_inicializada
from utils import (
    LIMITE_MINEROS_GRATIS, es_super_admin, a_int_seguro, a_float_seguro,
    evaluar_plan_usuario, iniciar_warmup_red, verificar_token_soporte,
    fijar_cookie_dispositivo, limpiar_cookie_dispositivo,
    tiene_watchdog, tiene_pro_avanzado, es_prueba_pro_activa,
    email_transporte_activo
)
from rutas_admin import admin_bp
from rutas_panel import panel_bp
from rutas_agente import agente_bp, _disparar_refresh_apk_version
from tunel import init_tunel
from monitor_offline import iniciar_monitor_offline

class _TabSafeSessionInterface(SecureCookieSessionInterface):
    def save_session(self, app_obj, sess, response):
        if getattr(g, 'sup_skip_session_cookie', False):
            return
        return super().save_session(app_obj, sess, response)

app = Flask(__name__, template_folder='templates')
app.session_interface = _TabSafeSessionInterface()
# Blindar SECRET_KEY: usa variable de entorno de Render o genera clave criptográfica aleatoria en memoria
app.secret_key = os.environ.get("SECRET_KEY") or secrets.token_hex(32)

# Sesiones persistentes con renovación deslizante (400 días, máximo estándar HTTP)
app.permanent_session_lifetime = timedelta(days=400)
_ES_PROD = bool(os.environ.get("RENDER") or os.environ.get("DATABASE_URL"))
app.config.update(
    SESSION_REFRESH_EACH_REQUEST=True,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=_ES_PROD,
    SESSION_COOKIE_SAMESITE='Lax',
    TEMPLATES_AUTO_RELOAD=not _ES_PROD,
    SEND_FILE_MAX_AGE_DEFAULT=timedelta(days=7),
    MAX_CONTENT_LENGTH=10 * 1024 * 1024  # Máximo 10 MB de payload (Anti-DoS / Buffer Exhaustion)
)

@app.errorhandler(413)
def request_entity_too_large(error):
    return Response("Payload demasiado grande (máximo 10 MB permitido)", status=413, mimetype="text/html; charset=utf-8")

# Cabeceras de Seguridad HTTP (Anti-Clickjacking, Anti-MIME sniffing, CSP y HTTPS forzado)
@app.after_request
def agregar_cabeceras_seguridad(response):
    es_proxy = request.path.startswith('/proxy/') or getattr(g, 'es_wildcard_proxy', False)
    sup_prefix = getattr(g, 'sup_prefix', '')
    if sup_prefix:
        loc = response.headers.get('Location')
        if loc and 300 <= response.status_code < 400:
            loc_s = str(loc).strip()
            p_dest = ''
            if loc_s.startswith('/') and not loc_s.startswith('//'):
                p_dest = loc_s
            else:
                m_loc = re.match(r'^https?://([^/]+)(/.*)?$', loc_s, re.IGNORECASE)
                if m_loc and m_loc.group(1).lower() == (request.host or '').lower():
                    p_dest = m_loc.group(2) or '/'
            if p_dest and not p_dest.startswith(('/sup/', '/admin', '/login', '/logout', '/static/', '/descargar', '/proxy/', '/ws/')):
                p_dest = '/resumen' if p_dest == '/' else p_dest
                response.headers['Location'] = sup_prefix + p_dest
        if (
            not es_proxy
            and response.mimetype == 'text/html'
            and not response.direct_passthrough
        ):
            try:
                html_txt = response.get_data(as_text=True)
                if 'window._emgSupPrefix' not in html_txt:
                    p_json = json.dumps(sup_prefix)
                    shim = (
                        '<script>(function(){'
                        f'const P={p_json};'
                        'const EX=["/sup/","/admin","/login","/logout","/static/","/descargar","/proxy/","/ws/","/proxy-sw.js","/robots.txt","/sitemap.xml","/favicon.ico"];'
                        'function rw(raw){'
                        'if(typeof raw!=="string")return raw;'
                        'const s=raw.trim();'
                        'if(!s||s.charAt(0)==="#"||/^(?:javascript|mailto|tel|data|blob):/i.test(s))return raw;'
                        'try{'
                        'const u=new URL(s,window.location.origin);'
                        'if(u.origin!==window.location.origin)return raw;'
                        'let p=u.pathname||"/";'
                        'for(let i=0;i<EX.length;i++){const ex=EX[i];if(ex.endsWith("/")?p.indexOf(ex)===0:(p===ex||p.indexOf(ex+"/")===0))return raw;}'
                        'if(p==="/")p="/resumen";'
                        'return P+p+u.search+u.hash;'
                        '}catch(e){return raw;}'
                        '}'
                        'window._emgSupPrefix=P;window._emgSupUrl=rw;'
                        'const oF=window.fetch;'
                        'if(oF){window.fetch=function(inp,init){try{if(typeof inp==="string"){inp=rw(inp);}else if(inp instanceof URL){inp=rw(inp.toString());}else if(inp&&typeof Request!=="undefined"&&inp instanceof Request){const nu=rw(inp.url);if(nu!==inp.url)inp=new Request(nu,inp);}}catch(e){}return oF.call(this,inp,init);};}'
                        'if(window.XMLHttpRequest&&XMLHttpRequest.prototype.open){const oO=XMLHttpRequest.prototype.open;XMLHttpRequest.prototype.open=function(m,u){const a=Array.prototype.slice.call(arguments);try{if(typeof u==="string")a[1]=rw(u);}catch(e){}return oO.apply(this,a);};}'
                        'try{["pushState","replaceState"].forEach(function(fn){const oH=history[fn];if(oH){history[fn]=function(st,t,u){try{if(typeof u==="string")u=rw(u);}catch(e){}return oH.call(this,st,t,u);};}});}catch(e){}'
                        'function patchEl(el){'
                        'try{'
                        'if(el.tagName==="A"){const h=el.getAttribute("href");if(h){const nh=rw(h);if(nh!==h)el.setAttribute("href",nh);}}'
                        'else if(el.tagName==="FORM"){const ac=el.getAttribute("action");if(ac){const na=rw(ac);if(na!==ac)el.setAttribute("action",na);}}'
                        '}catch(e){}'
                        '}'
                        'function scan(){try{document.querySelectorAll("a[href],form[action]").forEach(patchEl);}catch(e){}}'
                        'document.addEventListener("click",function(ev){const a=ev.target&&ev.target.closest?ev.target.closest("a[href]"):null;if(a)patchEl(a);},true);'
                        'document.addEventListener("submit",function(ev){const f=ev.target&&ev.target.tagName==="FORM"?ev.target:null;if(f)patchEl(f);},true);'
                        'document.addEventListener("DOMContentLoaded",function(){scan();try{new MutationObserver(function(ms){for(const m of ms){m.addedNodes.forEach(function(n){if(n&&n.nodeType===1){patchEl(n);if(n.querySelectorAll)n.querySelectorAll("a[href],form[action]").forEach(patchEl);}});}}).observe(document.documentElement,{childList:true,subtree:true});}catch(e){}});'
                        '})();</script>'
                    )
                    html_nuevo, n_sub = re.subn(r'(<head\b[^>]*>)', r'\1' + shim, html_txt, count=1, flags=re.IGNORECASE)
                    if n_sub == 0:
                        html_nuevo = shim + html_txt
                    response.set_data(html_nuevo)
            except Exception as e_shim:
                print(f"[SUP SHIM ERROR]: {e_shim}")

    if (
        not es_proxy
        and request.method in ('GET', 'HEAD')
        and 'Content-Disposition' not in response.headers
        and not request.path.startswith(('/static/', '/api/', '/cmd/', '/descargar'))
    ):
        ct_act = (response.headers.get('Content-Type') or '').strip().lower()
        if not ct_act or 'octet-stream' in ct_act:
            sec_dest = (request.headers.get('Sec-Fetch-Dest') or '').strip().lower()
            cuerpo_ini = b""
            try:
                if not response.direct_passthrough:
                    cuerpo_ini = response.get_data(as_text=False)[:256].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
            except Exception:
                cuerpo_ini = b""
            if sec_dest in ('document', 'frame', 'iframe') or cuerpo_ini.startswith((b'<!doctype', b'<html', b'<head', b'<div', b'<script')):
                response.headers['Content-Type'] = 'text/html; charset=utf-8'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN' if es_proxy else 'DENY'
    if not es_proxy:
        response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    if es_proxy:
        response.headers['Content-Security-Policy'] = (
            "default-src 'self' https: data: blob:; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https: data: blob:; "
            "style-src 'self' 'unsafe-inline' https: data: blob:; "
            "font-src 'self' https: data: blob:; "
            "img-src 'self' https: data: blob:; "
            "connect-src 'self' https: ws: wss:; "
            "frame-src 'self' data: blob:; "
            "worker-src 'self' blob:; "
            "form-action 'self'; "
            "frame-ancestors 'self'; "
            "object-src 'self' data: blob:;"
        )
    else:
        response.headers['Content-Security-Policy'] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://cdn.jsdelivr.net https://unpkg.com https://translate.google.com https://translate.googleapis.com https://translate-pa.googleapis.com https://www.gstatic.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://unpkg.com https://fonts.googleapis.com https://translate.googleapis.com https://www.gstatic.com; "
            "font-src 'self' data: https://fonts.gstatic.com https://www.gstatic.com; "
            "img-src 'self' data: blob: https://*.tile.openstreetmap.org https://tile.openstreetmap.org https://*.google.com https://mt0.google.com https://mt1.google.com https://mt2.google.com https://mt3.google.com https://api.qrserver.com https://quickchart.io https://unpkg.com https://translate.google.com https://translate.googleapis.com https://www.gstatic.com; "
            "connect-src 'self' wss: ws: https://api.qrserver.com https://quickchart.io https://api.binance.com https://api.coinbase.com https://api.coingecko.com https://mempool.space https://api.open-meteo.com https://geocoding-api.open-meteo.com https://api.bigdatacloud.net https://ipapi.co https://translate.google.com https://translate.googleapis.com https://translate-pa.googleapis.com https://www.gstatic.com; "
            "frame-src 'self' https://translate.google.com https://translate.googleapis.com; "
            "object-src 'none'; "
            "frame-ancestors 'none';"
        )
    if request.path.startswith('/static/vendor/') and response.status_code == 200:
        response.headers['Cache-Control'] = 'public, max-age=604800, immutable'
    elif request.path.startswith('/static/') and response.status_code == 200:
        p_low = request.path.lower()
        if p_low.endswith(('.png', '.jpg', '.jpeg', '.webp', '.svg', '.ico', '.css', '.js', '.woff2', '.json')) and not p_low.endswith('version.json'):
            response.headers['Cache-Control'] = 'public, max-age=604800'
    if os.environ.get("RENDER") or os.environ.get("DATABASE_URL"):
        response.headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'
    tok_renovar = getattr(g, '_renovar_cookie_dispositivo', None)
    if tok_renovar:
        fijar_cookie_dispositivo(response, tok_renovar)
    elif getattr(g, '_limpiar_cookie_dispositivo', False):
        limpiar_cookie_dispositivo(response)
    return response

# Nota: Render y Cloudflare ya comprimen respuestas en el borde (gzip/br).
# Mantener Flask-Compress desactivado en la nube evita doble compresión o descargas binarias por desajuste de headers.
if os.environ.get("ENABLE_FLASK_COMPRESS") == "1":
    try:
        from flask_compress import Compress
        Compress(app)
    except ImportError:
        pass

# Registrar los módulos principales (Blueprints)
app.register_blueprint(admin_bp)
app.register_blueprint(panel_bp)
app.register_blueprint(agente_bp)

# Registrar módulos Pro (Racks, Hosting, Técnicos) y Pagos USDT si están presentes
try:
    from rutas_pro import pro_bp
    app.register_blueprint(pro_bp)
except ImportError:
    pass

try:
    from rutas_pagos import pagos_bp
    app.register_blueprint(pagos_bp)
except ImportError:
    pass

try:
    from rutas_hosting import hosting_bp
    app.register_blueprint(hosting_bp)
except ImportError:
    pass

try:
    from rutas_firmware import firmware_bp
    app.register_blueprint(firmware_bp)
except ImportError:
    pass

# Inicializar túnel WebSocket para comandos en tiempo real
init_tunel(app)

# Inicializar BD al arrancar
try:
    init_db()
except Exception as e:
    print(f"Error init_db: {e}")

# Iniciar vigilante en segundo plano y precalentamiento de datos de red sin frenar la primera visita
iniciar_monitor_offline()
iniciar_warmup_red()
_disparar_refresh_apk_version()

@app.teardown_appcontext
def teardown_db(exception=None):
    cerrar_conexion_bd(exception)

@app.errorhandler(Exception)
def manejar_error_global(e):
    if isinstance(e, HTTPException):
        return e
    tb = traceback.format_exc()
    print(f"[ERROR 500]: {tb}")
    try:
        from utils import notificar_alerta_seguridad
        notificar_alerta_seguridad("Error 500 Interno", f"Ruta: {request.path}\nDetalle: {str(e)[:200]}", request.remote_addr or "")
    except Exception:
        pass

    if es_super_admin():
        import html
        tb_escapado = html.escape(tb)
        html_error = f"""
        <div style="background:#0f111a;color:#fff;font-family:monospace;padding:30px;min-height:100vh;">
            <h2 style="color:#ff5252;">⚠️ Diagnóstico Técnico de El Minero Gris (Admin)</h2>
            <p style="color:#a5a7b5;">Detalle técnico detectado en el servidor:</p>
            <pre style="background:#000;color:#00e676;padding:20px;border-radius:8px;border:1px solid #333;overflow-x:auto;">{tb_escapado}</pre>
            <div style="margin-top:20px;display:flex;gap:12px;">
                <a href="/resumen" style="background:#3366ff;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none;font-family:sans-serif;font-weight:bold;">📊 Ir a Resumen</a>
                <a href="/login" style="background:#4b5563;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none;font-family:sans-serif;font-weight:bold;">🔑 Iniciar Sesión</a>
            </div>
        </div>
        """
        return Response(html_error, status=500, mimetype="text/html; charset=utf-8")

    html_error = """
    <div style="background:#0f111a;color:#fff;font-family:sans-serif;padding:40px;min-height:100vh;text-align:center;">
        <h2 style="color:#ff5252;">⚠️ Ocurrió un inconveniente temporal</h2>
        <p style="color:#a5a7b5;">El sistema ha registrado el evento y nuestro equipo técnico ha sido notificado.</p>
        <div style="margin-top:20px;display:flex;gap:12px;justify-content:center;">
            <a href="/" style="background:#3366ff;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:bold;">🔄 Reintentar</a>
            <a href="/login" style="background:#4b5563;color:#fff;padding:10px 18px;border-radius:6px;text-decoration:none;font-weight:bold;">🔑 Iniciar Sesión</a>
        </div>
    </div>
    """
    return Response(html_error, status=500, mimetype="text/html; charset=utf-8")

_RUTAS_SIN_BD_HOOK = ('/static/', '/favicon.ico', '/robots.txt', '/sitemap.xml', '/proxy-sw.js')
_cache_anuncio = {'val': '', 'ts': 0.0}

_RUTAS_CSRF_EXENTAS = (
    '/api/recibir_datos', '/api/recibir_logs', '/api/agente/login',
    '/api/firmware/progreso', '/api/pagos/webhook_nowpayments',
    '/login', '/register', '/recuperar', '/hosting/login'
)

@app.before_request
def asegurar_bd():
    asegurar_bd_inicializada()
    if request.path.startswith(_RUTAS_SIN_BD_HOOK):
        return None

    # 0. Protección CSRF centralizada para mutaciones desde sesiones de navegador
    if (
        request.method in ('POST', 'PUT', 'PATCH', 'DELETE')
        and not request.path.startswith('/proxy/')
        and not getattr(g, 'es_wildcard_proxy', False)
        and request.path not in _RUTAS_CSRF_EXENTAS
        and ('usuario' in session or 'hosting_cliente_id' in session)
    ):
        tiene_api_key = bool(
            request.headers.get('X-API-KEY')
            or request.args.get('api_key')
            or (request.is_json and isinstance(request.get_json(silent=True), dict) and request.get_json(silent=True).get('api_key'))
        )
        if not tiene_api_key:
            sec_site = (request.headers.get('Sec-Fetch-Site') or '').strip().lower()
            if sec_site == 'cross-site':
                return Response("Origen no permitido (CSRF)", status=403)
            def _norm_h(h):
                return str(h or '').split('://')[-1].split('/')[0].split(':')[0].lower().replace('www.', '')
            host_n = _norm_h(request.host)
            orig = request.headers.get('Origin', '')
            ref = request.headers.get('Referer', '')
            if orig and _norm_h(orig) != host_n:
                return Response("Origen no permitido (CSRF)", status=403)
            if not orig and ref and _norm_h(ref) != host_n:
                return Response("Referer no permitido (CSRF)", status=403)

    # 1. Recuperar sesión automáticamente si el dispositivo fue recordado previamente (Dispositivo de Confianza)
    if 'usuario' not in session and DB_URL and not (request.path == '/login' and request.args.get('manual') == '1'):
        disp_token = request.cookies.get('emg_trusted_device')
        if disp_token:
            try:
                con_t = get_db()
                cur_t = con_t.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                tok_h = hashlib.sha256(disp_token.encode('utf-8')).hexdigest()
                ahora_s = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                cur_t.execute(
                    "SELECT username FROM dispositivos_confianza WHERE token_hash=%s AND expira_en > %s LIMIT 1",
                    (tok_h, ahora_s)
                )
                r_disp = cur_t.fetchone()
                if r_disp:
                    usr_trusted = r_disp['username']
                    cur_t.execute("SELECT * FROM usuarios WHERE LOWER(username)=LOWER(%s) AND suspendido=0", (usr_trusted,))
                    usr_obj = cur_t.fetchone()
                    if usr_obj:
                        session.permanent = True
                        session['usuario'] = usr_obj['username']
                        session['trusted_device_hash'] = tok_h
                        session['trusted_cookie_refresh_ts'] = time.time()
                        session['plan'] = usr_obj.get('plan', 'Gratis')
                        session['saldo'] = usr_obj.get('saldo', 0.0)
                        session['last_seen_ts'] = time.time()
                        session['admin_last_activity'] = time.time()
                        g._usr_ctx_row = usr_obj
                        g._dispositivo_verificado_bd = True
                        g._renovar_cookie_dispositivo = disp_token
            except Exception as e_disp:
                print(f"[TRUSTED DEVICE AUTO-LOGIN]: {e_disp}")

    # 2. Manejo de sesión activa: verificar existencia de la cuenta, aislamiento por pestaña de Modo Soporte y revocación remota
    sup_info = request.environ.get('EMG_SUP_INFO')
    sup_prefix = request.environ.get('EMG_SUP_PREFIX', '')
    if not sup_info and str(session.get('admin_real') or '').lower() == 'admin' and request.path not in ('/logout', '/admin/salir_soporte'):
        # Limpiar cualquier rastro heredado de modo soporte global en pestañas normales
        session.pop('admin_real', None)
        session['usuario'] = 'Admin'

    if sup_info:
        es_admin_cookie = (
            str(session.get('usuario') or '').lower() == 'admin'
            or str(session.get('admin_real') or '').lower() == 'admin'
        )
        if not es_admin_cookie:
            return redirect('/login')
        if request.path != '/logout':
            g.sup_skip_session_cookie = True
            g.sup_mode_active = True
            g.sup_prefix = sup_prefix
            g.sup_admin_real = 'Admin'
            target_u = str(sup_info.get('u') or '').strip()
            target_row = None
            if DB_URL and target_u:
                try:
                    con_s = get_db()
                    with con_s.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur_s:
                        cur_s.execute(
                            "SELECT id, username, suspendido, plan, saldo, saldo_bonus, pro_hasta, limite_mineros, mineros_omitidos, tarifa_kwh, comision_pool, api_key FROM usuarios WHERE LOWER(username)=LOWER(%s)",
                            (target_u,)
                        )
                        target_row = cur_s.fetchone()
                except Exception as e_sup:
                    print(f"[SUP TARGET LOOKUP ERROR]: {e_sup}")
                if not target_row:
                    return redirect('/admin')
                session['admin_real'] = 'Admin'
                session['usuario'] = target_row['username']
                session['plan'] = target_row.get('plan', 'Gratis')
                session['saldo'] = target_row.get('saldo', 0.0)
                g._usr_ctx_row = target_row
            elif target_u:
                session['admin_real'] = 'Admin'
                session['usuario'] = target_u

    if 'usuario' in session:
        if DB_URL and request.path != '/logout':
            usr_sesion = session.get('admin_real') or session.get('usuario')
            if usr_sesion:
                try:
                    con_u_chk = get_db()
                    with con_u_chk.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur_u_chk:
                        cur_u_chk.execute(
                            "SELECT id, username, suspendido, plan, saldo, saldo_bonus, pro_hasta, limite_mineros, mineros_omitidos, tarifa_kwh, comision_pool, api_key FROM usuarios WHERE LOWER(username)=LOWER(%s)",
                            (usr_sesion,)
                        )
                        usr_db = cur_u_chk.fetchone()
                        if not usr_db or int(usr_db.get('suspendido') or 0) == 1:
                            session.clear()
                            resp = redirect('/login')
                            return limpiar_cookie_dispositivo(resp, limpiar_sesion=True)
                        if str(usr_sesion).lower() == str(session.get('usuario') or '').lower():
                            g._usr_ctx_row = usr_db
                except Exception as e_uchk:
                    print(f"[USER EXIST CHECK ERROR]: {e_uchk}")

        disp_token_act = request.cookies.get('emg_trusted_device')
        cookie_hash = hashlib.sha256(disp_token_act.encode('utf-8')).hexdigest() if disp_token_act else None
        sess_trusted_hash = session.get('trusted_device_hash')
        es_dispositivo_confianza = bool(getattr(g, '_dispositivo_verificado_bd', False))
        if DB_URL and request.path != '/logout' and not es_dispositivo_confianza:
            ahora_chk_t = time.time()
            if sess_trusted_hash:
                if (
                    session.get('trusted_chk_hash') == sess_trusted_hash
                    and (ahora_chk_t - a_float_seguro(session.get('trusted_chk_ts'), 0.0)) < 45.0
                ):
                    es_dispositivo_confianza = True
                else:
                    try:
                        usr_autenticado = session.get('admin_real') or session.get('usuario_real') or session.get('usuario')
                        con_chk_rev = get_db()
                        with con_chk_rev.cursor() as cur_chk_rev:
                            ahora_s_rev = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                            cur_chk_rev.execute(
                                "SELECT id FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s) AND token_hash=%s AND expira_en > %s LIMIT 1",
                                (usr_autenticado, sess_trusted_hash, ahora_s_rev)
                            )
                            if not cur_chk_rev.fetchone():
                                session.clear()
                                resp = redirect('/login')
                                return limpiar_cookie_dispositivo(resp, limpiar_sesion=True)
                            session['trusted_chk_hash'] = sess_trusted_hash
                            session['trusted_chk_ts'] = ahora_chk_t
                            es_dispositivo_confianza = True
                    except Exception as e_rev:
                        print(f"[REVOKE CHECK ERROR]: {e_rev}")
            elif cookie_hash:
                try:
                    usr_autenticado = session.get('admin_real') or session.get('usuario_real') or session.get('usuario')
                    con_chk_rev = get_db()
                    with con_chk_rev.cursor() as cur_chk_rev:
                        ahora_s_rev = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
                        cur_chk_rev.execute(
                            "SELECT id FROM dispositivos_confianza WHERE LOWER(username)=LOWER(%s) AND token_hash=%s AND expira_en > %s LIMIT 1",
                            (usr_autenticado, cookie_hash, ahora_s_rev)
                        )
                        if cur_chk_rev.fetchone():
                            session['trusted_device_hash'] = cookie_hash
                            session['trusted_chk_hash'] = cookie_hash
                            session['trusted_chk_ts'] = ahora_chk_t
                            es_dispositivo_confianza = True
                        else:
                            # Cookie pertenece a otra cuenta o expiró: limpiarla sin expulsar al usuario recién autenticado
                            g._limpiar_cookie_dispositivo = True
                except Exception as e_rev:
                    print(f"[COOKIE SYNC CHECK ERROR]: {e_rev}")

        if es_dispositivo_confianza and disp_token_act and cookie_hash == session.get('trusted_device_hash'):
            ahora_ref = time.time()
            if ahora_ref - a_float_seguro(session.get('trusted_cookie_refresh_ts'), 0.0) > 86400.0:
                session['trusted_cookie_refresh_ts'] = ahora_ref
                g._renovar_cookie_dispositivo = disp_token_act

        session.permanent = True

        if es_super_admin():
            if es_dispositivo_confianza:
                session['admin_last_activity'] = time.time()
            else:
                ult_act = a_float_seguro(session.get('admin_last_activity'), 0)
                ahora_act = time.time()
                if ult_act > 0 and (ahora_act - ult_act) > 7200:
                    session.clear()
                    return redirect('/login')
                session['admin_last_activity'] = ahora_act

        if DB_URL:
            ahora_ts = time.time()
            if ahora_ts - a_float_seguro(session.get('last_seen_ts'), 0) > 300:
                session['last_seen_ts'] = ahora_ts
                try:
                    con = get_db()
                    if not con.autocommit:
                        con.rollback()
                        con.autocommit = True
                    cur = con.cursor()
                    usr_real = session.get('admin_real') or session.get('usuario_real') or session.get('usuario')
                    cur.execute(
                        "UPDATE usuarios SET ultima_conexion=%s WHERE LOWER(username)=LOWER(%s)",
                        (datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"), usr_real)
                    )
                except:
                    pass

@app.context_processor
def inyectar_globales():
    anuncio = ""
    omitidos_u = 0
    es_pro_u = False
    saldo_bonus_u = 0.0
    pro_dias_u = None
    limite_efectivo_u = LIMITE_MINEROS_GRATIS
    es_pro_av_u = False
    tiene_wd_u = False
    es_prueba_pro_u = False
    raw_plan_u = 'Gratis'
    es_tecnico_u = (str(session.get('rol') or 'owner').lower() == 'tecnico')
    email_u = ''
    email_verif_u = True
    try:
        if 'usuario' in session and DB_URL:
            con = get_db()
            if not con.autocommit:
                con.rollback()
                con.autocommit = True
            cur = con.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            ahora_c = time.time()
            if ahora_c - _cache_anuncio['ts'] > 30.0:
                cur.execute("SELECT valor FROM config_global WHERE clave='anuncio_global'")
                row = cur.fetchone()
                _cache_anuncio['val'] = str(row['valor']).strip() if (row and row.get('valor')) else ""
                _cache_anuncio['ts'] = ahora_c
            anuncio = _cache_anuncio['val']
            urow = getattr(g, '_usr_ctx_row', None)
            if not urow:
                cur.execute(
                    "SELECT username, email, email_verificado, plan, saldo, saldo_bonus, pro_hasta, limite_mineros, mineros_omitidos, rol FROM usuarios WHERE LOWER(username)=LOWER(%s)",
                    (session['usuario'],)
                )
                urow = cur.fetchone()
            if urow:
                email_u = str(urow.get('email') or '').strip()
                email_verif_u = bool(a_int_seguro(urow.get('email_verificado'), 1) == 1)
                es_pro_u, limite_efectivo_u, pro_dias_u = evaluar_plan_usuario(cur, urow)
                if pro_dias_u == 0:
                    es_pro_av_u = False
                    tiene_wd_u = False
                    es_prueba_pro_u = False
                    raw_plan_u = 'Gratis'
                else:
                    es_pro_av_u = tiene_pro_avanzado(urow)
                    tiene_wd_u = tiene_watchdog(urow)
                    es_prueba_pro_u = es_prueba_pro_activa(urow)
                    if es_prueba_pro_u:
                        raw_plan_u = 'Prueba Pro'
                    elif es_pro_av_u:
                        raw_plan_u = 'Pro'
                    elif tiene_wd_u:
                        raw_plan_u = 'Inicio'
                    else:
                        raw_plan_u = 'Gratis'
                saldo_bonus_u = round(a_float_seguro(urow.get('saldo_bonus'), 0.0), 2)
                session['saldo'] = round(a_float_seguro(urow.get('saldo'), 0.0), 2)
                session['plan'] = raw_plan_u
                omitidos_u = a_int_seguro(urow.get('mineros_omitidos'), 0)
                if es_pro_u and limite_efectivo_u == 0:
                    omitidos_u = 0
    except:
        pass
    cf_country = (
        request.headers.get('CF-IPCountry')
        or request.headers.get('X-Country-Code')
        or request.headers.get('X-Vercel-IP-Country')
        or ''
    ).strip().upper()
    mapa_pais_lang = {
        'US': 'en', 'CA': 'en', 'GB': 'en', 'UK': 'en', 'AU': 'en', 'NZ': 'en', 'IE': 'en', 'NG': 'en', 'ZA': 'en', 'KE': 'en',
        'CN': 'zh-CN', 'HK': 'zh-CN', 'TW': 'zh-CN', 'MO': 'zh-CN', 'SG': 'zh-CN',
        'RU': 'ru', 'BY': 'ru', 'KG': 'ru', 'AM': 'ru', 'GE': 'ru',
        'KZ': 'kk',
        'ET': 'am',
        'AE': 'ar', 'SA': 'ar', 'OM': 'ar', 'QA': 'ar', 'KW': 'ar', 'BH': 'ar', 'EG': 'ar', 'JO': 'ar', 'MA': 'ar', 'IQ': 'ar',
        'BR': 'pt', 'PT': 'pt', 'AO': 'pt', 'MZ': 'pt',
        'FR': 'fr', 'BE': 'fr', 'SN': 'fr', 'CI': 'fr', 'CM': 'fr',
        'DE': 'de', 'AT': 'de', 'CH': 'de',
        'ID': 'id',
        'MY': 'ms',
        'TR': 'tr', 'AZ': 'tr',
        'VN': 'vi',
        'IN': 'hi',
        'JP': 'ja',
        'BO': 'es', 'AR': 'es', 'PY': 'es', 'ES': 'es', 'MX': 'es', 'CO': 'es', 'CL': 'es', 'PE': 'es',
        'VE': 'es', 'EC': 'es', 'UY': 'es', 'CR': 'es', 'PA': 'es', 'DO': 'es', 'GT': 'es', 'HN': 'es',
        'SV': 'es', 'NI': 'es', 'CU': 'es', 'PR': 'es'
    }
    auto_lang_pais = mapa_pais_lang.get(cf_country, '')

    return {
        'anuncio_global': anuncio,
        'en_modo_soporte': bool(str(session.get('admin_real') or '').lower() == 'admin'),
        'es_super_admin': es_super_admin(),
        'es_tecnico': es_tecnico_u,
        'es_app_google_play': ('MinerGris-GooglePlay' in (request.headers.get('User-Agent') or '')),
        'mineros_omitidos': omitidos_u,
        'es_pro_actual': es_pro_av_u,
        'es_pro_avanzado': es_pro_av_u,
        'tiene_watchdog': tiene_wd_u,
        'es_prueba_pro': es_prueba_pro_u,
        'raw_plan_actual': raw_plan_u,
        'limite_gratis': LIMITE_MINEROS_GRATIS,
        'limite_efectivo': limite_efectivo_u,
        'saldo_bonus_actual': saldo_bonus_u,
        'pro_dias_restantes': pro_dias_u,
        'email_actual': email_u,
        'email_verificado': email_verif_u,
        'email_envio_activo': bool(email_transporte_activo()),
        'auto_lang_pais': auto_lang_pais
    }

@app.route('/sup/', defaults={'sub': ''})
@app.route('/sup/<path:sub>')
def soporte_token_invalido(sub):
    if es_super_admin():
        return redirect('/admin')
    return redirect('/login')

class _SoporteTabMiddleware:
    def __init__(self, wsgi_app, flask_app):
        self.wsgi_app = wsgi_app
        self.flask_app = flask_app

    def __call__(self, environ, start_response):
        path = environ.get('PATH_INFO') or '/'
        if path.startswith('/sup/'):
            resto = path[5:]
            if '/' in resto:
                tok, sub_path = resto.split('/', 1)
                sub_path = '/' + sub_path
            else:
                tok, sub_path = resto, '/resumen'
            info = verificar_token_soporte(self.flask_app.secret_key, tok)
            if info:
                if sub_path.startswith(('/static/', '/favicon.ico')):
                    environ['PATH_INFO'] = sub_path
                else:
                    environ['EMG_SUP_PREFIX'] = f'/sup/{tok}'
                    environ['EMG_SUP_TOKEN'] = tok
                    environ['EMG_SUP_INFO'] = info
                    environ['PATH_INFO'] = '/resumen' if sub_path == '/' else sub_path
        return self.wsgi_app(environ, start_response)

app.wsgi_app = _SoporteTabMiddleware(app.wsgi_app, app)

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)
