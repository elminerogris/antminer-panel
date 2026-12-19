import socket, ssl, struct, base64, hashlib, ipaddress, json, time, requests, concurrent.futures, re, os, sys, subprocess, shutil, uuid, platform, threading
from urllib.parse import urlparse, urlencode
from requests.auth import HTTPDigestAuth, HTTPBasicAuth
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

URL_NUBE = "https://elminerogris.com/api/recibir_datos"
URL_LOGS = "https://elminerogris.com/api/recibir_logs"
URL_VERSION = "https://elminerogris.com/api/agente/version"
URL_UPDATE = "https://elminerogris.com/api/agente/descargar_update"
VERSION_AGENTE = "LOCAL"
APP_VERSION = "2.1"
API_KEY = "TU_API_KEY_AQUI"

def obtener_ip_local():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(1.5)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return ""

def detectar_subred_automatica():
    try:
        ip_loc = obtener_ip_local()
        if ip_loc and ip_loc.count('.') == 3 and not ip_loc.startswith('127.'):
            return '.'.join(ip_loc.split('.')[:3])
    except Exception:
        pass
    return "192.168.0"

SUBNET = detectar_subred_automatica()
MAX_WORKERS = 24 if (os.cpu_count() or 2) <= 2 else 32
SCAN_WORKERS = 16

MINER_USER = "root"
MINER_PASS = "root"
CREDENCIALES_HTTP = [
    (MINER_USER, MINER_PASS),
    ("admin", "admin"),
    ("root", "admin")
]
_creds_lock = threading.Lock()
_creds_por_ip = {}

def actualizar_credenciales_http(usr, pwd, miner_creds=None):
    if isinstance(miner_creds, dict):
        with _creds_lock:
            for ip_k, par_d in miner_creds.items():
                if isinstance(par_d, dict):
                    cu = str(par_d.get("user") or "root").strip() or "root"
                    cp = str(par_d.get("pass") or "").strip()
                    if cp:
                        _creds_por_ip[str(ip_k).strip()] = (cu, cp)
    u = str(usr or "").strip()
    p = str(pwd or "").strip()
    if not u or not p:
        return
    par = (u, p)
    with _creds_lock:
        if par in CREDENCIALES_HTTP:
            if CREDENCIALES_HTTP[0] != par:
                CREDENCIALES_HTTP.remove(par)
                CREDENCIALES_HTTP.insert(0, par)
        else:
            CREDENCIALES_HTTP.insert(0, par)

def _obtener_credenciales_copia(ip_obj=None):
    with _creds_lock:
        res = list(CREDENCIALES_HTTP)
        if ip_obj and str(ip_obj).strip() in _creds_por_ip:
            par_ip = _creds_por_ip[str(ip_obj).strip()]
            if par_ip in res:
                res.remove(par_ip)
            res.insert(0, par_ip)
    if ("root", "root") not in res:
        res.append(("root", "root"))
    if ("admin", "admin") not in res:
        res.append(("admin", "admin"))
    if ("root", "admin") not in res:
        res.append(("root", "admin"))
    return res

IPS_BASE = []
_estado_lock = threading.Lock()
ips_conocidas = []
asics_confirmados = set()
ips_nube_registradas = set()
fallos_consecutivos_ip = {}

cache_info_estatica = {}
cache_geo_wifi = {"lat": None, "lon": None, "ts": 0}
cache_hw_agente = None
_cache_no_asic = {}
_red_firma_actual = ""
_rtr_mac_pref_actual = ""
ultimo_escaneo_auto = 0
ultimo_check_update = 0
_escaneo_en_curso = threading.Lock()
_ciclo_envio_lock = threading.Lock()

def _registrar_ip_activa(ip_str, desde_nube=False):
    ip_c = str(ip_str or "").strip()
    if not ip_c:
        return
    with _estado_lock:
        asics_confirmados.add(ip_c)
        if desde_nube:
            ips_nube_registradas.add(ip_c)
        fallos_consecutivos_ip[ip_c] = 0
        if ip_c not in ips_conocidas:
            ips_conocidas.append(ip_c)

def _registrar_fallo_ip(ip_str):
    ip_c = str(ip_str or "").strip()
    if not ip_c:
        return
    with _estado_lock:
        fallos = fallos_consecutivos_ip.get(ip_c, 0) + 1
        fallos_consecutivos_ip[ip_c] = fallos
        if fallos >= 12 and ip_c not in ips_nube_registradas:
            asics_confirmados.discard(ip_c)
            if ip_c in ips_conocidas:
                try:
                    ips_conocidas.remove(ip_c)
                except ValueError:
                    pass
            cache_info_estatica.pop(ip_c, None)

def _limpiar_ip_obsoleta(ip_str):
    ip_c = str(ip_str or "").strip()
    if not ip_c:
        return
    with _estado_lock:
        asics_confirmados.discard(ip_c)
        ips_nube_registradas.discard(ip_c)
        fallos_consecutivos_ip.pop(ip_c, None)
        cache_info_estatica.pop(ip_c, None)
        while ip_c in ips_conocidas:
            try:
                ips_conocidas.remove(ip_c)
            except ValueError:
                break

def _sincronizar_ips_nube(lista_ips_nube):
    if not isinstance(lista_ips_nube, list):
        return
    ips_validas = {str(x or "").strip() for x in lista_ips_nube if str(x or "").strip()}
    for ip_v in ips_validas:
        _registrar_ip_activa(ip_v, desde_nube=True)
    with _estado_lock:
        obsoletas = [ip_r for ip_r in ips_nube_registradas if ip_r not in ips_validas]
    for ip_obs in obsoletas:
        _limpiar_ip_obsoleta(ip_obs)

def _obtener_objetivos_consulta():
    with _estado_lock:
        orden = []
        vistos = set()
        for ip_a in asics_confirmados:
            if ip_a not in vistos:
                vistos.add(ip_a)
                orden.append(ip_a)
        for ip_n in ips_nube_registradas:
            if ip_n not in vistos:
                vistos.add(ip_n)
                orden.append(ip_n)
        for ip_c in ips_conocidas:
            if ip_c not in vistos:
                vistos.add(ip_c)
                orden.append(ip_c)
        return orden[:1024]

def obtener_o_crear_agent_id():
    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        ruta_id = os.path.join(base_dir, "agent_id.txt")
        if os.path.exists(ruta_id):
            with open(ruta_id, "r", encoding="utf-8") as f:
                val = f.read().strip()
                if val and len(val) >= 4:
                    return val[:40]
        prefijo = "TERMUX-" if ("ANDROID_ROOT" in os.environ or "TERMUX_VERSION" in os.environ) else "PC-"
        nuevo_id = f"{prefijo}{uuid.uuid4().hex[:8].upper()}"
        with open(ruta_id, "w", encoding="utf-8") as f:
            f.write(nuevo_id)
        return nuevo_id
    except Exception:
        return f"PC-{uuid.uuid4().hex[:8].upper()}"

AGENT_ID = obtener_o_crear_agent_id()

def _leer_cmd_corto(cmd_list, timeout=2):
    try:
        kwargs = {"stderr": subprocess.DEVNULL, "timeout": timeout}
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        return subprocess.check_output(cmd_list, **kwargs).decode("utf-8", errors="ignore").strip()
    except Exception:
        return ""

def obtener_gateway_local():
    try:
        if os.path.exists("/proc/net/route"):
            with open("/proc/net/route", "r", encoding="utf-8", errors="ignore") as f:
                for line in f.readlines()[1:]:
                    parts = line.strip().split()
                    if len(parts) >= 3 and parts[1] == "00000000":
                        gw_hex = parts[2]
                        if len(gw_hex) == 8:
                            gw_ip = socket.inet_ntoa(struct.pack("<L", int(gw_hex, 16)))
                            if gw_ip and gw_ip != "0.0.0.0":
                                return gw_ip
    except Exception:
        pass
    return f"{SUBNET}.1"

def _estimular_arp_ip(ip_obj):
    ip_t = str(ip_obj or "").strip()
    if not ip_t:
        return
    for port in (80, 443, 53):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.1)
            s.connect((ip_t, port))
            s.send(b"")
            s.close()
        except Exception:
            pass
    for tcp_port in (80, 443):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(0.18)
            s.connect_ex((ip_t, tcp_port))
            s.close()
        except Exception:
            pass
    time.sleep(0.05)

def obtener_mac_router_local(gw_ip=""):
    gw = gw_ip or obtener_gateway_local()
    mac = _obtener_mac_arp_ip(gw)
    if not mac and gw:
        _estimular_arp_ip(gw)
        mac = _obtener_mac_arp_ip(gw)
    if not mac and (os.environ.get("TERMUX_VERSION") or os.path.exists("/data/data/com.termux")):
        try:
            out_w = _leer_cmd_corto(["termux-wifi-connectioninfo"], timeout=2)
            if out_w and out_w.startswith("{"):
                bssid = json.loads(out_w).get("bssid", "")
                mac = _formatear_mac_limpia(bssid)
        except Exception:
            pass
    return mac

def _mac_es_valida(mac_str):
    s = re.sub(r'[^0-9A-Fa-f]', '', str(mac_str or '')).upper()
    return len(s) == 12 and s not in ('000000000000', 'FFFFFFFFFFFF', '020000000000')

def _formatear_mac_limpia(mac_str):
    s = re.sub(r'[^0-9A-Fa-f]', '', str(mac_str or '')).upper()
    if len(s) != 12 or s in ('000000000000', 'FFFFFFFFFFFF', '020000000000'):
        return ""
    return ":".join(s[i:i+2] for i in range(0, 12, 2))

def _obtener_mac_arp_ip(ip_obj):
    ip_t = str(ip_obj or "").strip()
    if not ip_t:
        return ""
    try:
        if os.path.exists("/proc/net/arp"):
            with open("/proc/net/arp", "r", encoding="utf-8", errors="ignore") as f:
                for line in f.readlines()[1:]:
                    parts = line.split()
                    if len(parts) >= 4 and parts[0] == ip_t:
                        mac_f = _formatear_mac_limpia(parts[3])
                        if mac_f:
                            return mac_f
    except Exception:
        pass
    if not sys.platform.startswith("win"):
        try:
            out_neigh = _leer_cmd_corto(["ip", "neigh", "show", ip_t], timeout=1.5)
            for line in (out_neigh or "").splitlines():
                m = re.search(r'\b([0-9A-Fa-f]{1,2}[:-]){5}[0-9A-Fa-f]{1,2}\b', line)
                if m:
                    partes = re.split(r'[:-]', m.group(0))
                    if len(partes) == 6:
                        mac_f = _formatear_mac_limpia(":".join(p.zfill(2).upper() for p in partes))
                        if mac_f:
                            return mac_f
        except Exception:
            pass
    try:
        cmd = ["arp", "-a", ip_t] if sys.platform == "win32" else ["arp", "-n", ip_t]
        out = _leer_cmd_corto(cmd, timeout=1.5)
        for line in (out or "").splitlines():
            if ip_t not in line:
                continue
            m = re.search(r'\b([0-9A-Fa-f]{1,2}[:-]){5}[0-9A-Fa-f]{1,2}\b', line)
            if m:
                partes = re.split(r'[:-]', m.group(0))
                if len(partes) == 6:
                    mac_pad = ":".join(p.zfill(2).upper() for p in partes)
                    mac_f = _formatear_mac_limpia(mac_pad)
                    if mac_f:
                        return mac_f
    except Exception:
        pass
    if sys.platform == "darwin":
        try:
            out_all = _leer_cmd_corto(["arp", "-an"], timeout=1.5)
            for line in (out_all or "").splitlines():
                if f"({ip_t})" in line:
                    m = re.search(r'\b([0-9A-Fa-f]{1,2}:){5}[0-9A-Fa-f]{1,2}\b', line)
                    if m:
                        partes = m.group(0).split(':')
                        if len(partes) == 6:
                            mac_f = _formatear_mac_limpia(":".join(p.zfill(2).upper() for p in partes))
                            if mac_f:
                                return mac_f
        except Exception:
            pass
    return ""

def _necesita_refresco_estatica(estatica, ahora_ts):
    if not estatica:
        return True
    edad = ahora_ts - estatica.get('ts', 0)
    if edad > 600:
        return True
    if not _mac_es_valida(estatica.get('mac')) and edad > 15:
        return True
    return False

def _detectar_hw_estatico():
    global cache_hw_agente
    with _estado_lock:
        if cache_hw_agente is not None:
            return dict(cache_hw_agente)

    es_termux = bool("TERMUX_VERSION" in os.environ or "ANDROID_ROOT" in os.environ or os.path.exists("/data/data/com.termux"))
    host_real = (platform.node() or socket.gethostname() or "").strip()
    info = {
        "device_type": "PC de Escritorio",
        "run_mode": "Python PC",
        "brand": "",
        "hostname": host_real,
        "model": host_real,
        "app_version": APP_VERSION,
        "os_info": f"{platform.system()} {platform.release()}".strip()
    }

    _modelos_basura = ("system product", "to be filled", "default string", "o.e.m", "oem", "none", "unknown")

    if es_termux:
        info["run_mode"] = "Termux"
        brand = _leer_cmd_corto(["getprop", "ro.product.manufacturer"])
        model = _leer_cmd_corto(["getprop", "ro.product.model"])
        ver_and = _leer_cmd_corto(["getprop", "ro.build.version.release"])
        chars = _leer_cmd_corto(["getprop", "ro.build.characteristics"]).lower()
        info["brand"] = brand.title() if brand else "Android"
        info["model"] = model or "Dispositivo Android"
        info["os_info"] = f"Android {ver_and}".strip() if ver_and else "Android"
        info["device_type"] = "TV Box" if ("tv" in chars or "box" in model.lower()) else "Celular"
    elif sys.platform == "win32":
        info["run_mode"] = "Python Windows"
        info["os_info"] = f"Windows {platform.release()}".strip()
        out_w = _leer_cmd_corto(["wmic", "computersystem", "get", "manufacturer,model", "/format:list"], timeout=3)
        for linea in out_w.splitlines():
            if "=" in linea:
                k, v = linea.split("=", 1)
                k = k.strip().lower()
                v = v.strip()
                if k == "manufacturer" and v and not any(b in v.lower() for b in _modelos_basura):
                    info["brand"] = v
                elif k == "model" and v and not any(b in v.lower() for b in _modelos_basura):
                    if not host_real:
                        info["model"] = v
    else:
        info["run_mode"] = "Python Linux"
        rpi_model = ""
        if os.path.exists("/proc/device-tree/model"):
            try:
                with open("/proc/device-tree/model", "r", encoding="utf-8", errors="ignore") as f:
                    rpi_model = f.read().replace("\x00", "").strip()
            except Exception:
                pass

        if rpi_model:
            info["model"] = rpi_model
            if "raspberry pi" in rpi_model.lower():
                info["device_type"] = "Raspberry Pi"
                info["brand"] = "Raspberry Pi"
            elif any(x in rpi_model.lower() for x in ["amlogic", "rockchip", "allwinner", "tv", "box"]):
                info["device_type"] = "TV Box"
                info["brand"] = "ARM Linux"
        else:
            try:
                if os.path.exists("/sys/class/dmi/id/sys_vendor"):
                    with open("/sys/class/dmi/id/sys_vendor", "r", encoding="utf-8", errors="ignore") as f:
                        info["brand"] = f.read().strip()
                if os.path.exists("/sys/class/dmi/id/product_name"):
                    with open("/sys/class/dmi/id/product_name", "r", encoding="utf-8", errors="ignore") as f:
                        prod = f.read().strip()
                        if prod and not any(b in prod.lower() for b in _modelos_basura) and not host_real:
                            info["model"] = prod
            except Exception:
                pass

    with _estado_lock:
        cache_hw_agente = dict(info)
    return info

def obtener_telemetria_dispositivo():
    info = _detectar_hw_estatico()
    info["local_ip"] = obtener_ip_local()
    gw_loc = obtener_gateway_local()
    info["gateway"] = gw_loc
    rtr_mac = obtener_mac_router_local(gw_loc)
    if rtr_mac:
        info["router_mac"] = rtr_mac
    info["has_battery"] = False
    info["battery_pct"] = -1
    info["charging"] = False
    info["battery_temp_c"] = 0.0

    try:
        if info["run_mode"] == "Termux":
            out_b = _leer_cmd_corto(["termux-battery-status"], timeout=2)
            if out_b and out_b.startswith("{"):
                jb = json.loads(out_b)
                pct = int(jb.get("percentage", -1))
                st = str(jb.get("status", "")).upper()
                plugged = str(jb.get("plugged", "")).upper()
                temp_b = float(jb.get("temperature", 0.0) or 0.0)
                if pct >= 0:
                    info["has_battery"] = True
                    info["battery_pct"] = pct
                    info["charging"] = (st in ("CHARGING", "FULL") or plugged not in ("", "UNPLUGGED", "NONE"))
                    info["battery_temp_c"] = round(temp_b, 1)
            elif os.path.exists("/sys/class/power_supply/battery/capacity"):
                with open("/sys/class/power_supply/battery/capacity", "r") as f:
                    info["battery_pct"] = int(f.read().strip())
                    info["has_battery"] = True
                if os.path.exists("/sys/class/power_supply/battery/status"):
                    with open("/sys/class/power_supply/battery/status", "r") as f:
                        st = f.read().strip().lower()
                        info["charging"] = st in ("charging", "full")
            if not info["has_battery"] and info["device_type"] == "Celular":
                info["device_type"] = "TV Box"

        elif sys.platform == "win32":
            import ctypes
            class SYSTEM_POWER_STATUS(ctypes.Structure):
                _fields_ = [
                    ("ACLineStatus", ctypes.c_byte),
                    ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte),
                    ("SystemStatusFlag", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong),
                    ("BatteryFullLifeTime", ctypes.c_ulong),
                ]
            sps = SYSTEM_POWER_STATUS()
            if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(sps)):
                b_flag = sps.BatteryFlag & 0xFF
                b_pct = sps.BatteryLifePercent & 0xFF
                ac = sps.ACLineStatus & 0xFF
                if b_flag not in (128, 255) and b_pct <= 100:
                    info["has_battery"] = True
                    info["battery_pct"] = int(b_pct)
                    info["charging"] = (ac == 1)
                    info["device_type"] = "Laptop"

        else:
            ps_dir = "/sys/class/power_supply"
            if os.path.isdir(ps_dir):
                for entry in os.listdir(ps_dir):
                    if entry.upper().startswith("BAT"):
                        cap_p = os.path.join(ps_dir, entry, "capacity")
                        st_p = os.path.join(ps_dir, entry, "status")
                        if os.path.exists(cap_p):
                            with open(cap_p, "r") as f:
                                info["battery_pct"] = int(f.read().strip())
                                info["has_battery"] = True
                            if os.path.exists(st_p):
                                with open(st_p, "r") as f:
                                    st = f.read().strip().lower()
                                    info["charging"] = st in ("charging", "full")
                            if info["device_type"] == "PC de Escritorio":
                                info["device_type"] = "Laptop"
                            break
    except Exception:
        pass

    return info

def keep_awake():
    try:
        if sys.platform == "win32":
            import ctypes
            ES_CONTINUOUS = 0x80000000
            ES_SYSTEM_REQUIRED = 0x00000001
            ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            print("[OK] Anti-suspensión de Windows activado.")
        elif "ANDROID_ROOT" in os.environ:
            subprocess.Popen(["termux-wake-lock"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            print("[OK] Wake-lock de Termux activado.")
    except Exception as e:
        print(f"[AVISO] No se pudo activar anti-suspensión: {e}")

def obtener_ubicacion_wifi():
    global cache_geo_wifi
    ahora_ts = time.time()
    with _estado_lock:
        if cache_geo_wifi["ts"] > 0 and (ahora_ts - cache_geo_wifi["ts"] < 21600):
            if cache_geo_wifi["lat"] is not None and cache_geo_wifi["lon"] is not None:
                return {"lat": cache_geo_wifi["lat"], "lon": cache_geo_wifi["lon"]}
            return None
        cache_geo_wifi["ts"] = ahora_ts

    aps = []
    try:
        if sys.platform == "win32":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            out = subprocess.check_output(
                ["netsh", "wlan", "show", "networks", "mode=bssid"],
                stderr=subprocess.DEVNULL, timeout=5, creationflags=flags
            ).decode("utf-8", errors="ignore")
            bssid_actual = None
            for linea in out.splitlines():
                m_mac = re.search(r'([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})', linea)
                if m_mac:
                    bssid_actual = m_mac.group(1).lower()
                elif bssid_actual and ("%" in linea):
                    m_sig = re.search(r'(\d+)\s*%', linea)
                    if m_sig:
                        pct = int(m_sig.group(1))
                        dbm = int((pct / 2.0) - 100)
                        aps.append({"macAddress": bssid_actual, "signalStrength": dbm})
                        bssid_actual = None
        else:
            out = subprocess.check_output(
                ["nmcli", "-t", "-f", "BSSID,SIGNAL", "dev", "wifi"],
                stderr=subprocess.DEVNULL, timeout=5
            ).decode("utf-8", errors="ignore")
            for linea in out.splitlines():
                m_mac = re.search(r'([0-9a-fA-F]{2}(?:\\?:[0-9a-fA-F]{2}){5})', linea)
                if m_mac:
                    mac_clean = m_mac.group(1).replace("\\", "").lower()
                    resto = linea[m_mac.end():]
                    m_sig = re.search(r'(\d+)', resto)
                    if m_sig:
                        pct = int(m_sig.group(1))
                        dbm = int((pct / 2.0) - 100)
                        aps.append({"macAddress": mac_clean, "signalStrength": dbm})

        if len(aps) >= 2:
            r_geo = requests.post(
                "https://api.beacondb.net/v1/geolocate",
                json={"wifiAccessPoints": aps[:15]},
                headers={"User-Agent": "ElMineroGris-Agente/1.1"},
                timeout=5
            )
            if r_geo.status_code == 200:
                loc = r_geo.json().get("location", {})
                if "lat" in loc and "lng" in loc:
                    with _estado_lock:
                        cache_geo_wifi["lat"] = round(float(loc["lat"]), 6)
                        cache_geo_wifi["lon"] = round(float(loc["lng"]), 6)
                        lat_v, lon_v = cache_geo_wifi["lat"], cache_geo_wifi["lon"]
                    print(f"[GEO Wi-Fi] Ubicación triangulada ({len(aps)} redes): {lat_v}, {lon_v}")
                    return {"lat": lat_v, "lon": lon_v}
    except Exception:
        pass
    return None

def verificar_actualizacion():
    global ultimo_check_update
    ahora_ts = time.time()
    with _estado_lock:
        if ahora_ts - ultimo_check_update < 1800:
            return
        ultimo_check_update = ahora_ts
    if not API_KEY or API_KEY == "TU_API_KEY_AQUI":
        return
    try:
        r_ver = requests.get(URL_VERSION, timeout=6)
        if r_ver.status_code != 200:
            return
        ver_nube = r_ver.json().get("version", "")
        if not ver_nube or ver_nube == "error" or ver_nube == VERSION_AGENTE:
            return

        print(f"[UPDATE] Nueva versión detectada ({ver_nube}). Descargando...")
        r_code = requests.get(URL_UPDATE, params={"api_key": API_KEY, "subnet": SUBNET}, timeout=12)
        if r_code.status_code == 200 and "def recolectar_y_enviar" in r_code.text:
            compile(r_code.text, "agente.py", "exec")
            ruta_actual = os.path.abspath(__file__)
            ruta_bak = ruta_actual + ".bak"
            ruta_tmp = ruta_actual + ".tmp"
            try:
                shutil.copy2(ruta_actual, ruta_bak)
            except Exception as e_bak:
                print(f"[UPDATE] No se pudo crear respaldo .bak: {e_bak}")
            with open(ruta_tmp, "w", encoding="utf-8") as f:
                f.write(r_code.text)
            os.replace(ruta_tmp, ruta_actual)
            print("[UPDATE] ¡Agente actualizado con éxito! Reiniciando...")
            if os.environ.get("EMG_MANAGED") == "1" or os.environ.get("INVOCATION_ID"):
                sys.exit(0)
            elif sys.platform == "win32":
                subprocess.Popen([sys.executable, ruta_actual])
                sys.exit(0)
            else:
                os.execv(sys.executable, [sys.executable, ruta_actual])
    except Exception as e:
        print(f"[UPDATE] No se pudo verificar actualización: {e}")

_HEADERS_BLOQUEADOS_PROXY = {
    "host", "connection", "content-length",
    "accept-encoding", "upgrade", "sec-websocket-key",
    "origin", "referer"
}

_PROXY_SEMAPHORE = threading.Semaphore(12)
_PROXY_SESSION = requests.Session()
try:
    import http.cookiejar as _hcj
    _PROXY_SESSION.cookies.set_policy(_hcj.DefaultCookiePolicy(allowed_domains=[]))
except Exception:
    pass
_PROXY_ADAPTER = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
_PROXY_SESSION.mount("http://", _PROXY_ADAPTER)
_PROXY_SESSION.mount("https://", _PROXY_ADAPTER)

def _es_ip_local_privada(ip_str):
    try:
        ip_obj = ipaddress.ip_address(str(ip_str or "").strip())
        return ip_obj.version == 4 and ip_obj.is_private and not ip_obj.is_loopback and not ip_obj.is_link_local
    except Exception:
        return False

class _ClienteWebSocketNativo:
    def __init__(self, ws_url, on_message=None, on_open=None, on_close=None):
        self.ws_url = ws_url
        self.on_message = on_message
        self.on_open = on_open
        self.on_close = on_close
        self.sock = None
        self._buf = bytearray()
        self._send_lock = threading.Lock()
        self._cerrado = False

    def _recv_exact(self, n):
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("WebSocket cerrado por el servidor")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def _send_frame(self, opcode, payload=b""):
        if self._cerrado or not self.sock:
            return False
        data = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode("utf-8")
        n = len(data)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))

        mask = os.urandom(4)
        header.extend(mask)
        if n > 0:
            mask_rep = (mask * ((n // 4) + 1))[:n]
            masked = (int.from_bytes(data, "big") ^ int.from_bytes(mask_rep, "big")).to_bytes(n, "big")
        else:
            masked = b""

        with self._send_lock:
            if self._cerrado or not self.sock:
                return False
            self.sock.sendall(bytes(header) + masked)
        return True

    def send_text(self, text):
        try:
            return self._send_frame(0x1, str(text).encode("utf-8"))
        except Exception:
            return False

    def send_json(self, obj):
        return self.send_text(json.dumps(obj))

    def close(self):
        self._cerrado = True
        try:
            if self.sock:
                try:
                    self._send_frame(0x8, b"")
                except Exception:
                    pass
                self.sock.close()
        except Exception:
            pass
        self.sock = None

    def connect_and_run(self):
        parsed = urlparse(self.ws_url)
        use_ssl = (parsed.scheme == "wss")
        host = parsed.hostname
        port = parsed.port or (443 if use_ssl else 80)
        path_q = parsed.path or "/"
        if parsed.query:
            path_q += "?" + parsed.query

        raw = socket.create_connection((host, port), timeout=15)
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            raw.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        except Exception:
            pass
        if use_ssl:
            ctx = ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            self.sock = raw

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = f"{host}:{port}" if parsed.port else host
        req = (
            f"GET {path_q} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {ws_key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"User-Agent: ElMineroGris-AgentePython/2.1\r\n\r\n"
        )
        self.sock.sendall(req.encode("utf-8"))

        resp_raw = bytearray()
        while b"\r\n\r\n" not in resp_raw:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("Handshake WS cerrado prematuramente")
            resp_raw.extend(chunk)
            if len(resp_raw) > 16384:
                raise ConnectionError("Cabecera HTTP demasiado grande")

        idx = resp_raw.index(b"\r\n\r\n")
        head_txt = resp_raw[:idx].decode("iso-8859-1", errors="ignore")
        self._buf.extend(resp_raw[idx + 4:])

        status_line = head_txt.splitlines()[0] if head_txt else ""
        if " 101 " not in status_line:
            raise ConnectionError(f"Handshake WS rechazado: {status_line}")

        self.sock.settimeout(25.0)
        if self.on_open:
            self.on_open(self)

        frag_chunks = []
        last_ping = time.time()

        try:
            while not self._cerrado:
                if time.time() - last_ping >= 20.0:
                    self._send_frame(0x9, b"ping")
                    last_ping = time.time()
                try:
                    b1, b2 = self._recv_exact(2)
                except socket.timeout:
                    if time.time() - last_ping >= 20.0:
                        self._send_frame(0x9, b"ping")
                        last_ping = time.time()
                    continue

                fin = bool(b1 & 0x80)
                opcode = b1 & 0x0F
                masked = bool(b2 & 0x80)
                length = b2 & 0x7F

                if length == 126:
                    length = struct.unpack("!H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack("!Q", self._recv_exact(8))[0]

                mask_key = self._recv_exact(4) if masked else None
                payload = self._recv_exact(length) if length > 0 else b""
                if mask_key and payload:
                    mask_rep = (mask_key * ((len(payload) // 4) + 1))[:len(payload)]
                    payload = (int.from_bytes(payload, "big") ^ int.from_bytes(mask_rep, "big")).to_bytes(len(payload), "big")

                if opcode == 0x8:
                    break
                elif opcode == 0x9:
                    self._send_frame(0xA, payload)
                elif opcode == 0xA:
                    continue
                elif opcode in (0x1, 0x2, 0x0):
                    frag_chunks.append(payload)
                    if fin:
                        full_data = b"".join(frag_chunks)
                        frag_chunks.clear()
                        if self.on_message:
                            try:
                                self.on_message(self, full_data.decode("utf-8", errors="ignore"))
                            except Exception as e_msg:
                                print(f"[WS] Error procesando mensaje: {e_msg}")
        finally:
            self.close()
            if self.on_close:
                self.on_close()

def _manejar_peticion_proxy_ws(ws, req_json):
    req_id = str(req_json.get("req_id") or "")
    ip = str(req_json.get("ip") or "").strip()
    scheme = "https" if str(req_json.get("scheme") or "").lower() == "https" else "http"
    method = str(req_json.get("method") or "GET").upper()
    path = str(req_json.get("path") or "/")
    headers_in = req_json.get("headers") if isinstance(req_json.get("headers"), dict) else {}
    body_b64 = str(req_json.get("body_b64") or "")

    if not _es_ip_local_privada(ip):
        ws.send_json({"tipo": "http_resp", "req_id": req_id, "error": f"IP local no permitida: {ip}"})
        return

    with _PROXY_SEMAPHORE:
        try:
            url = f"{scheme}://{ip}{path}"
            body_bytes = base64.b64decode(body_b64) if body_b64 else b""
            es_router = bool(req_json.get("is_router")) or (ip == obtener_gateway_local()) or ip.endswith(".1") or ip.endswith(".254")
            fwd_headers = {
                "Origin": f"{scheme}://{ip}",
                "Referer": str(headers_in.get("Referer") or f"{scheme}://{ip}/")
            }
            if es_router:
                fwd_headers["Connection"] = "close"
            has_auth = False
            for k, v in headers_in.items():
                kl = str(k).lower()
                if kl in _HEADERS_BLOQUEADOS_PROXY:
                    continue
                if kl == "authorization" and str(v).strip():
                    has_auth = True
                fwd_headers[str(k)] = str(v)

            req_kwargs = {
                "method": method,
                "url": url,
                "headers": fwd_headers,
                "data": body_bytes if method in ("POST", "PUT", "PATCH", "DELETE") else None,
                "timeout": (3.5, 9.5),
                "allow_redirects": False,
                "verify": False
            }
            try:
                r = _PROXY_SESSION.request(**req_kwargs)
            except (requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as e_conn:
                if method == "GET" and not es_router:
                    fwd_headers["Connection"] = "close"
                    r = _PROXY_SESSION.request(**req_kwargs)
                else:
                    raise e_conn
            except requests.exceptions.RequestException:
                if method == "GET":
                    fwd_headers["Connection"] = "close"
                    r = _PROXY_SESSION.request(**req_kwargs)
                else:
                    raise

            if r.status_code == 401 and not has_auth and not es_router:
                www_auth = (r.headers.get("WWW-Authenticate") or "").lower()
                for usr, pwd in _obtener_credenciales_copia():
                    auth_obj = HTTPDigestAuth(usr, pwd) if "digest" in www_auth else HTTPBasicAuth(usr, pwd)
                    try:
                        r_try = _PROXY_SESSION.request(auth=auth_obj, **req_kwargs)
                        if r_try.status_code != 401:
                            r = r_try
                            break
                    except Exception:
                        break

            raw_resp = r.content or b""
            if len(raw_resp) > 4 * 1024 * 1024:
                ws.send_json({"tipo": "http_resp", "req_id": req_id, "error": "Respuesta demasiado grande (> 4 MB) para el túnel."})
                return

            resp_headers = {}
            for k, v in r.headers.items():
                if str(k).lower() == "set-cookie":
                    continue
                resp_headers[str(k)] = str(v)

            set_cookies = []
            try:
                if hasattr(r.raw, "headers") and hasattr(r.raw.headers, "getlist"):
                    set_cookies = r.raw.headers.getlist("Set-Cookie") or []
            except Exception:
                pass
            if not set_cookies and r.headers.get("Set-Cookie"):
                set_cookies = [r.headers.get("Set-Cookie")]
            if set_cookies:
                resp_headers["Set-Cookie"] = set_cookies

            ws.send_json({
                "tipo": "http_resp",
                "req_id": req_id,
                "status": int(r.status_code),
                "headers": resp_headers,
                "body_b64": base64.b64encode(raw_resp).decode("ascii")
            })
        except Exception as e:
            ws.send_json({
                "tipo": "http_resp",
                "req_id": req_id,
                "error": f"No se pudo conectar a {scheme}://{ip} ({path}): {e}"
            })

def _manejar_check_lan_ip_ws(ws, msg):
    req_id = str(msg.get("req_id") or "")
    ip = str(msg.get("ip") or "").strip()
    if not _es_ip_local_privada(ip):
        ws.send_json({"tipo": "check_lan_ip_resp", "req_id": req_id, "ocupada": False})
        return

    ocupada = False
    tipo_disp = "asic"
    nom_disp = "Minero ASIC"

    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.30)
        if s.connect_ex((ip, 4028)) == 0:
            ocupada = True
        s.close()
    except Exception:
        pass

    if not ocupada:
        try:
            raw_cgi = peticion_http(ip, "stats.cgi", timeout_sec=1.5)
            if raw_cgi and any(k in raw_cgi for k in ('STATS', 'minertype', 'miner_count', 'antminer', 'Antminer')):
                ocupada = True
        except Exception:
            pass

    ws.send_json({
        "tipo": "check_lan_ip_resp",
        "req_id": req_id,
        "ocupada": ocupada,
        "tipo_disp": tipo_disp,
        "nom_disp": nom_disp
    })

def _iniciar_hilo_tunel_ws():
    def _loop_ws():
        if not API_KEY or API_KEY == "TU_API_KEY_AQUI":
            return
        parsed_api = urlparse(URL_NUBE)
        ws_scheme = "wss" if parsed_api.scheme == "https" else "ws"
        qs = urlencode({"api_key": API_KEY, "agent_id": AGENT_ID})
        ws_url = f"{ws_scheme}://{parsed_api.netloc}/ws/agente?{qs}"

        delay_s = 3
        while True:
            conectado_desde = 0.0

            def _on_open(ws_cli):
                nonlocal conectado_desde
                conectado_desde = time.time()
                ws_cli.send_json({"tipo": "hello", "agent_id": AGENT_ID})
                print(f"[WS] ⚡ Túnel en tiempo real CONECTADO (Sede: {AGENT_ID})")

            def _on_msg(ws_cli, text):
                try:
                    data = json.loads(text)
                except Exception:
                    return
                if not isinstance(data, dict):
                    return

                tipo = data.get("tipo")
                if tipo == "http_req":
                    threading.Thread(target=_manejar_peticion_proxy_ws, args=(ws_cli, data), daemon=True).start()
                    return
                if tipo == "check_lan_ip":
                    threading.Thread(target=_manejar_check_lan_ip_ws, args=(ws_cli, data), daemon=True).start()
                    return

                ordenes = None
                if isinstance(data.get("ordenes"), list):
                    ordenes = data["ordenes"]
                elif data.get("comando"):
                    ordenes = [data]

                if ordenes:
                    ws_cli.send_json({"tipo": "ack", "ok": True})
                    threading.Thread(target=procesar_comandos, args=(ordenes,), daemon=True).start()

            def _on_close():
                print("[WS] Túnel desconectado. Reintentando...")

            try:
                cli = _ClienteWebSocketNativo(ws_url, on_message=_on_msg, on_open=_on_open, on_close=_on_close)
                cli.connect_and_run()
            except Exception as e:
                print(f"[WS] Error de conexión túnel: {e}")

            if conectado_desde > 0 and (time.time() - conectado_desde) > 60:
                delay_s = 3
            time.sleep(delay_s)
            delay_s = min(delay_s * 2, 60)

    threading.Thread(target=_loop_ws, daemon=True).start()

def diagnostico_red_pools():
    destinos = [
        ("ViaBTC (BTC)", "btc.viabtc.io", 3333),
        ("Binance Pool", "sha256.poolbinance.com", 8888),
        ("NiceHash (SHA256)", "sha256asicboost.auto.nicehash.com", 9200),
        ("Braiins Pool", "stratum.braiins.com", 3333),
        ("F2Pool", "btc.f2pool.com", 3333),
        ("Google DNS", "8.8.8.8", 53)
    ]
    ahora_s = time.strftime("%Y-%m-%d %H:%M:%S")
    lineas = [f"=== DIAGNÓSTICO DE RED DESDE AGENTE ({AGENT_ID} · {ahora_s}) ==="]
    for nombre, host, puerto in destinos:
        t0 = time.time()
        try:
            s = socket.create_connection((host, puerto), timeout=3.0)
            s.close()
            ms = int((time.time() - t0) * 1000)
            res = f"{ms} ms (OK)"
        except Exception as e:
            res = f"SIN RESPUESTA ({type(e).__name__})"
        lineas.append(f"{nombre:<22} -> {host}:{puerto} | {res}")
    return "\n".join(lineas)

def _limpiar_json_4028(txt):
    s = re.sub(r',\s*([}\]])', r'\1', txt)
    s = re.sub(r':\s*(?:nan|NaN|inf|Inf|-inf|-Inf)\b', ':0', s)
    return s

def peticion_4028(ip, comando, parametro=""):
    for intento in range(2):
        s = None
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1.5)
            s.connect((ip, 4028))
            cmd_dict = {"command": comando}
            if parametro != "":
                cmd_dict["parameter"] = parametro
            s.sendall(json.dumps(cmd_dict).encode('utf-8'))
            buf = bytearray()
            s.settimeout(2.5)
            while True:
                try:
                    datos = s.recv(8192)
                    if not datos:
                        break
                    nul_idx = datos.find(b'\x00')
                    if nul_idx != -1:
                        buf.extend(datos[:nul_idx])
                        break
                    buf.extend(datos)
                    if len(buf) > 1048576:
                        break
                except socket.timeout:
                    break
            txt = buf.decode('utf-8', errors='ignore').replace('\x00', '').strip()
            if not txt:
                if intento == 0:
                    time.sleep(0.06)
                    continue
                return None
            txt = _limpiar_json_4028(txt)
            if re.search(r'\}\s*\{', txt):
                try:
                    return json.loads(re.sub(r'\}\s*\{', ',', txt))
                except Exception:
                    pass
                try:
                    return json.loads(re.split(r'\}\s*\{', txt, maxsplit=1)[0] + '}')
                except Exception:
                    pass
            return json.loads(txt)
        except ConnectionRefusedError:
            return None
        except Exception:
            if intento == 0:
                time.sleep(0.06)
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    return None

def peticion_http(ip, endpoint, metodo="GET", payload=None, timeout_sec=5.0):
    ep = str(endpoint or '').lstrip('/')
    ruta_uri = ep if ep.startswith(('api/', 'cgi-bin/')) else f"cgi-bin/{ep}"
    tout = (1.5, timeout_sec)
    creds = _obtener_credenciales_copia(ip)
    for scheme in ("http", "https"):
        url = f"{scheme}://{ip}/{ruta_uri}"
        headers = {'User-Agent': 'Mozilla/5.0', 'Referer': f'{scheme}://{ip}/'}
        conn_refused = False
        for usr, pwd in creds:
            for auth_cls in (HTTPDigestAuth, HTTPBasicAuth):
                auth = auth_cls(usr, pwd)
                try:
                    if metodo == "GET":
                        r = requests.get(url, auth=auth, headers=headers, timeout=tout, verify=False)
                    elif metodo == "POST_EMPTY":
                        r = requests.post(url, auth=auth, headers=headers, data="", timeout=tout, verify=False)
                    elif metodo == "POST_FORM":
                        r = requests.post(url, auth=auth, headers=headers, data=payload, timeout=tout, verify=False)
                    else:
                        r = requests.post(url, auth=auth, headers=headers, json=payload, timeout=tout, verify=False)
                    if r.status_code == 200:
                        return r.text
                    if r.status_code != 401:
                        break
                except (requests.exceptions.ConnectionError, requests.exceptions.ConnectTimeout):
                    conn_refused = True
                    break
                except Exception:
                    continue
            if conn_refused:
                break
    return None

def _comando_vnish_api(ip, accion):
    token = None
    for _, pwd in _obtener_credenciales_copia() + [("admin", "admin")]:
        try:
            r = requests.post(f"http://{ip}/api/v1/unlock", json={"pw": pwd}, timeout=3.5)
            if r.status_code == 200:
                token = (r.json() or {}).get("token")
                if token:
                    break
        except Exception:
            break
    if not token:
        return False

    hdrs = {"Authorization": f"Bearer {token}"}
    rutas = {
        "restart": "/api/v1/system/reboot",
        "sleep": "/api/v1/mining/pause",
        "normal": "/api/v1/mining/resume",
        "blink": "/api/v1/find-miner"
    }
    ruta = rutas.get(accion)
    if not ruta:
        return False
    try:
        r = requests.post(f"http://{ip}{ruta}", headers=hdrs, timeout=4.0)
        return r.status_code in (200, 204)
    except Exception:
        return False

def detectar_fw_custom(fw_str, st, st_sum):
    texto = " ".join([
        str(fw_str or ""),
        str(st.get("Type", "")),
        str(st.get("Description", "")),
        str(st_sum.get("Description", ""))
    ]).lower()

    fw_tipo = "Stock"
    if "vnish" in texto or "anthill" in texto:
        fw_tipo = "Vnish"
    elif "braiins" in texto or "bosminer" in texto or "bos+" in texto:
        fw_tipo = "Braiins OS"
    elif "luxos" in texto or "luxminer" in texto:
        fw_tipo = "LuxOS"
    elif "hiveon" in texto or "hiveos" in texto:
        fw_tipo = "Hiveon"

    perfil = ""
    for k in ("preset", "profile", "power_target", "power_limit", "bos_mode", "work_mode"):
        val = buscar_llave(st, [k], buscar_llave(st_sum, [k], None))
        if val is not None and str(val).strip() != "":
            perfil = str(val).strip()[:45]
            break

    if not perfil and fw_tipo != "Stock":
        perfil = "Auto-Tuning"
    return fw_tipo, perfil

def formatear_de_fabrica(ip):
    print(f"[{ip}] Ejecutando formateo de fábrica (Factory Reset)...")
    for ep in ["reset_conf.cgi", "factory_reset.cgi", "reset.cgi"]:
        peticion_http(ip, ep, "POST_EMPTY", timeout_sec=5.0)
        peticion_http(ip, ep, "GET", timeout_sec=5.0)

    payload_default = {
        "pools": [
            {"url": "", "user": "", "pass": ""},
            {"url": "", "user": "", "pass": ""},
            {"url": "", "user": "", "pass": ""}
        ],
        "bitmain-work-mode": "0",
        "bitmain-fan-ctrl": False,
        "bitmain-fan-pwm": "100"
    }
    peticion_http(ip, "set_miner_conf.cgi", "POST", payload_default, timeout_sec=5.0)
    peticion_4028(ip, "removepool", "0")
    peticion_4028(ip, "removepool", "1")
    peticion_4028(ip, "removepool", "2")
    time.sleep(3)
    peticion_http(ip, "reboot.cgi", "GET", timeout_sec=5.0)

def extraer_numeros(val):
    if val is None or val == "":
        return []
    if isinstance(val, (int, float)):
        return [int(val)]
    if isinstance(val, list):
        res = []
        for x in val:
            res.extend(extraer_numeros(x))
        return res
    nums = [int(float(x)) for x in re.findall(r'\d+(?:\.\d+)?', str(val))]
    return [n for n in nums if n > 0]

def a_entero(val):
    try:
        if val is None or val == "":
            return 0
        if isinstance(val, (int, float)):
            return int(val)
        s = str(val).strip()
        if 'o' in s.lower() and not any(c.isdigit() for c in s):
            return s.lower().count('o')
        nums = extraer_numeros(val)
        return max(nums) if nums else 0
    except Exception:
        return 0

def a_entero_min(val):
    nums = [n for n in extraer_numeros(val) if 10 <= n <= 65]
    return min(nums) if nums else 0

def a_float(val):
    try:
        if val is None or val == "":
            return 0.0
        if isinstance(val, (int, float)):
            return float(val)
        s_clean = re.sub(r'[^\d.-]', '', str(val).strip())
        return float(s_clean) if s_clean else 0.0
    except Exception:
        return 0.0

def formatear_uptime(segundos):
    s = a_entero(segundos)
    if s <= 0:
        return "En línea"
    d = s // 86400
    h = (s % 86400) // 3600
    m = (s % 3600) // 60
    if d > 0:
        return f"{d}d {h}h {m}m"
    if h > 0:
        return f"{h}h {m}m"
    return f"{m}m {s % 60}s"

def buscar_llave(dic, posibles, defecto=None):
    if not isinstance(dic, dict):
        return defecto
    mapa = {str(k).lower().strip(): v for k, v in dic.items()}
    for p in posibles:
        k = p.lower().strip()
        if k in mapa and mapa[k] is not None and mapa[k] != "":
            return mapa[k]
    return defecto

def determinar_credenciales_defecto(marca="", modelo=""):
    txt = f"{marca} {modelo}".lower()
    if any(k in txt for k in ("avalon", "canaan", "q90", "a10", "a11", "a12", "a13", "a14", "a15", "nano")):
        return {"marca": "Canaan Avalon", "user": "root", "pass": "root", "alt": "admin / (vacía) o admin / admin", "nota": "AvalonMiner · Canaan"}
    if any(k in txt for k in ("whatsminer", "microbt", "btminer", "m20", "m21", "m30", "m31", "m32", "m33", "m50", "m53", "m60", "m63")):
        return {"marca": "MicroBT WhatsMiner", "user": "admin", "pass": "admin", "alt": "", "nota": "BTMiner · WhatsMiner"}
    if any(k in txt for k in ("iceriver", "ks0", "ks1", "ks2", "ks3", "ks5")):
        return {"marca": "IceRiver", "user": "admin", "pass": "12345678", "alt": "", "nota": "IceRiver Kaspa"}
    if any(k in txt for k in ("goldshell", "box")):
        return {"marca": "Goldshell", "user": "admin", "pass": "12345678", "alt": "admin / admin", "nota": "Goldshell Miner"}
    if any(k in txt for k in ("fluminer", "flux")):
        return {"marca": "Fluminer", "user": "root", "pass": "root", "alt": "admin / admin", "nota": "Fluminer Altcoin"}
    if any(k in txt for k in ("jasminer", "x4", "x16")):
        return {"marca": "Jasminer", "user": "root", "pass": "root", "alt": "admin / admin", "nota": "Jasminer Etchash"}
    if any(k in txt for k in ("innosilicon", "t2t", "t3", "a10", "a11")):
        return {"marca": "Innosilicon", "user": "admin", "pass": "admin", "alt": "root / root", "nota": "Innosilicon A10/T2T"}
    if any(k in txt for k in ("antminer", "bitmain", "bmminer")):
        return {"marca": "Bitmain Antminer", "user": "root", "pass": "root", "alt": "root / admin (antiguos) o Braiins: root / root", "nota": "Bitmain Antminer"}
    return {"marca": "ASIC Estándar", "user": "root", "pass": "root", "alt": "admin / admin", "nota": "Acceso de fábrica"}

def detectar_algoritmo_y_moneda(modelo_str, pool_url=""):
    mod = str(modelo_str or "").lower()
    url = str(pool_url or "").lower()

    if any(x in mod for x in ["flux", "zel"]) or any(x in url for x in ["flux.", "zel.", "zelhash"]):
        return "ZelHash", "FLUX"
    if any(x in mod for x in ["alph", "alephium"]) or any(x in url for x in ["alph.", "alephium.", "blake3"]):
        return "Blake3", "ALPH"
    if any(x in mod for x in ["ks3", "ks5", "ks0", "ks1", "ks2", "kheavy", "iceriver"]) or any(x in url for x in ["kas.", "kaspa", "kheavy"]):
        return "kHeavyHash", "KAS"
    if any(x in mod for x in ["z15", "z11", "z9", "equihash"]) or any(x in url for x in ["zec.", "equihash", "zen."]):
        return "Equihash", "ZEC"
    if any(x in mod for x in ["l7", "l9", "l3", "scrypt", "elphapex"]) or any(x in url for x in ["ltc.", "doge.", "scrypt"]):
        return "Scrypt", "LTC/DOGE"
    if any(x in mod for x in ["ka3", "kd", "blake2s"]) or any(x in url for x in ["kda.", "kadena"]):
        return "Blake2S", "KDA"
    if any(x in mod for x in ["d9", "d7", "x11"]) or any(x in url for x in ["dash.", "x11"]):
        return "X11", "DASH"
    if any(x in mod for x in ["e9", "etc", "ethash", "jasminer"]) or any(x in url for x in ["etc.", "ethash", "etchash"]):
        return "EtHash", "ETC"
    if any(x in mod for x in ["rvn", "kawpow"]) or any(x in url for x in ["rvn.", "ravencoin", "kawpow"]):
        return "KawPow", "RVN"
    if any(x in url for x in ["bch."]):
        return "SHA-256", "BCH"
    return "SHA-256", "BTC"

def normalizar_hashrate_universal(valor_bruto, unidad_origen, modelo_str, algoritmo="SHA-256"):
    val = a_float(valor_bruto)
    u_orig = str(unidad_origen or "").upper().strip()

    if algoritmo == "ZelHash":
        if val > 1000000:
            return round(val / 1000000.0, 2), "MSol/s"
        if val > 1000 or u_orig == "KSOL/S":
            return round(val / 1000.0 if val > 1000 else val, 2), "kSol/s"
        return round(val, 2), "Sol/s"

    if algoritmo == "Equihash":
        if val > 50000:
            val = val / 1000.0
        return round(val, 2), "kSol/s"

    if algoritmo == "kHeavyHash":
        if u_orig in ("MHS", "MH/S") or val > 500000:
            return round(val / 1000000.0, 2), "TH/s"
        if u_orig in ("GHS", "GH/S") or val > 1000:
            return round(val / 1000.0, 2), "TH/s"
        if 0 < val <= 50:
            return round(val, 2), "TH/s"
        return round(val, 2), "GH/s"

    if algoritmo == "Blake3":
        if val > 500000:
            return round(val / 1000000.0, 2), "TH/s"
        if val > 1000:
            return round(val / 1000.0, 2), "GH/s"
        return round(val, 2), "GH/s"

    if algoritmo in ("Scrypt", "EtHash", "KawPow"):
        if u_orig in ("MHS", "MH/S") or val > 500:
            val = val / 1000.0
        return round(val, 2), "GH/s"

    if algoritmo == "X11":
        if u_orig in ("MHS", "MH/S") or val > 500000:
            return round(val / 1000000.0, 2), "TH/s"
        if val > 50:
            return round(val / 1000.0, 2), "TH/s"
        return round(val, 2), "TH/s"

    if u_orig in ("MHS", "MH/S") or val > 500000:
        return round(val / 1000000.0, 2), "TH/s"
    if u_orig in ("GHS", "GH/S") or (1200 < val <= 500000):
        return round(val / 1000.0, 2), "TH/s"
    if u_orig in ("THS", "TH/S") or (0 < val <= 1200):
        return round(val, 2), "TH/s"
    return round(val, 2), "TH/s"

def es_whatsminer(st, st_sum, ver_resp):
    texto_check = " ".join([
        str(st.get("Type", "")),
        str(st_sum.get("Type", "")),
        str(ver_resp or "")
    ]).lower()
    if any(w in texto_check for w in ["whatsminer", "btminer", "microbt"]):
        return True
    if "Env Temp" in st_sum or "Chip Temp Max" in st_sum or "Fan Speed In" in st_sum:
        return True
    return False

def _leer_cache_estatica(ip):
    with _estado_lock:
        entry = cache_info_estatica.get(ip)
        return dict(entry) if isinstance(entry, dict) else {}

def _guardar_cache_estatica(ip, data):
    with _estado_lock:
        cache_info_estatica[ip] = dict(data)

def _borrar_cache_estatica(ip):
    with _estado_lock:
        cache_info_estatica.pop(ip, None)

def extraer_whatsminer(ip, st_sum, ver_resp):
    ahora_ts = time.time()
    estatica = _leer_cache_estatica(ip)

    if _necesita_refresco_estatica(estatica, ahora_ts):
        info_wm = peticion_4028(ip, "get_miner_info")
        msg_info = info_wm.get("Msg", {}) if isinstance(info_wm, dict) and isinstance(info_wm.get("Msg"), dict) else {}
        ver_wm = peticion_4028(ip, "get_version")
        msg_ver = ver_wm.get("Msg", {}) if isinstance(ver_wm, dict) and isinstance(ver_wm.get("Msg"), dict) else {}
        devdet = peticion_4028(ip, "devdetails")
        modelo_det = ""
        if isinstance(devdet, dict) and isinstance(devdet.get("DEVDETAILS"), list) and devdet["DEVDETAILS"]:
            modelo_det = str(devdet["DEVDETAILS"][0].get("Model", "")).strip()

        modelo_str = modelo_det or str(buscar_llave(st_sum, ["Type", "Model"], "WhatsMiner")).strip()
        if "whatsminer" not in modelo_str.lower():
            modelo_str = f"WhatsMiner {modelo_str}".strip()

        fw = str(buscar_llave(msg_ver, ["fw_ver", "api_ver"], buscar_llave(st_sum, ["Firmware Version"], "BTMiner"))).strip()
        mac = str(buscar_llave(msg_info, ["mac"], estatica.get("mac", "-"))).strip()
        if not _mac_es_valida(mac):
            mac = _obtener_mac_arp_ip(ip) or "-"
        serial = str(buscar_llave(msg_info, ["minersn", "sn"], f"WM-{ip.replace('.', '')}")).strip()
        hostname = str(buscar_llave(msg_info, ["hostname"], f"WhatsMiner{ip.split('.')[-1]}")).strip()
        proto_raw = str(buscar_llave(msg_info, ["proto"], "Static")).strip()
        net_proto = "DHCP" if "dhcp" in proto_raw.lower() else "Static"
        netmask = str(buscar_llave(msg_info, ["netmask"], "255.255.255.0")).strip()
        gateway = str(buscar_llave(msg_info, ["gateway"], f"{SUBNET}.1")).strip()
        dns = str(buscar_llave(msg_info, ["dns"], "8.8.8.8")).strip()

        estatica = {
            'ts': ahora_ts, 'marca': 'WhatsMiner', 'modelo': modelo_str, 'mac': mac,
            'serial': serial, 'fw': fw, 'hostname': hostname, 'net_proto': net_proto,
            'netmask': netmask, 'gateway': gateway, 'dns': dns
        }
        _guardar_cache_estatica(ip, estatica)

    modelo_str = estatica.get('modelo', 'WhatsMiner')
    fw_str = estatica.get('fw', 'BTMiner')
    fw_tipo, perfil_oc = detectar_fw_custom(fw_str, {}, st_sum)

    piscinas = peticion_4028(ip, "pools")
    pl = piscinas.get('POOLS', []) if isinstance(piscinas, dict) else []

    def datos_pool(idx):
        if idx < len(pl) and isinstance(pl[idx], dict):
            p = pl[idx]
            url = str(buscar_llave(p, ['URL', 'url'], ''))
            usr = str(buscar_llave(p, ['User', 'user'], ''))
            pas = str(buscar_llave(p, ['Pass', 'pass'], '123'))
            st_p = str(buscar_llave(p, ['Status', 'status'], 'Alive' if url else 'Dead'))
            acc = a_entero(buscar_llave(p, ['Accepted', 'accepted'], 0))
            rej = a_entero(buscar_llave(p, ['Rejected', 'rejected'], 0))
            return url, usr, pas, st_p, acc, rej
        return "", "", "123", "Dead", 0, 0

    p1_url, p1_usr, p1_pas, p1_st, p1_acc, p1_rej = datos_pool(0)
    p2_url, p2_usr, p2_pas, p2_st, p2_acc, p2_rej = datos_pool(1)
    p3_url, p3_usr, p3_pas, p3_st, p3_acc, p3_rej = datos_pool(2)

    algoritmo, moneda = detectar_algoritmo_y_moneda(modelo_str, p1_url)

    raw_5s = buscar_llave(st_sum, ['HS RT', 'MHS 5s', 'MHS 1m', 'MHS av'], 0)
    raw_avg = buscar_llave(st_sum, ['MHS av', 'MHS 15m', 'HS RT'], raw_5s)
    hr_5s, unidad_hr = normalizar_hashrate_universal(raw_5s, "MHS", modelo_str, algoritmo)
    hr_30m, _ = normalizar_hashrate_universal(raw_avg, "MHS", modelo_str, algoritmo)
    if hr_30m == 0:
        hr_30m = hr_5s

    c_w = a_float(buscar_llave(st_sum, ['Power', 'Power_RT', 'Power Limit'], 0))
    if c_w < 100 and hr_5s > 0:
        c_w = hr_5s * 28.0
    elif hr_5s == 0:
        c_w = 120.0

    uptime_str = formatear_uptime(buscar_llave(st_sum, ['Elapsed', 'Uptime'], 0))
    errores_hw = a_entero(buscar_llave(st_sum, ['Hardware Errors'], 0))
    temp_amb = a_entero(buscar_llave(st_sum, ['Env Temp'], 0))

    cadenas = []
    temps_max = []
    edevs = peticion_4028(ip, "edevs")
    devs_list = edevs.get("DEVS", []) if isinstance(edevs, dict) and isinstance(edevs.get("DEVS"), list) else []
    for idx, dv in enumerate(devs_list):
        if not isinstance(dv, dict):
            continue
        t_chip = a_entero(buscar_llave(dv, ['Chip Temp Max', 'Chip Temp Avg', 'Temperature'], 0))
        t_pcb = a_entero(buscar_llave(dv, ['Temperature', 'Chip Temp Min'], max(0, t_chip - 6)))
        chips_num = a_entero(buscar_llave(dv, ['Effective Chips', 'Chips'], 0))
        hw_num = a_entero(buscar_llave(dv, ['Hardware Errors'], 0))
        freq_num = a_entero(buscar_llave(dv, ['Chip Frequency', 'Frequency'], 0))
        hr_c, _ = normalizar_hashrate_universal(buscar_llave(dv, ['MHS 5s', 'MHS av'], 0), "MHS", modelo_str, algoritmo)
        cadenas.append({
            "id": a_entero(dv.get("Slot", idx)),
            "temp_c": t_chip, "temp_p": t_pcb, "chips": chips_num,
            "hw": hw_num, "freq": freq_num, "hr": hr_c
        })
        if t_chip > 0:
            temps_max.append(t_chip)

    tm = max(temps_max) if temps_max else a_entero(buscar_llave(st_sum, ['Chip Temp Max', 'Temperature'], 65))

    fan_in = a_entero(buscar_llave(st_sum, ['Fan Speed In'], 0))
    fan_out = a_entero(buscar_llave(st_sum, ['Fan Speed Out'], 0))
    if fan_in > 0 or fan_out > 0:
        fans_str = f"{fan_in} / {fan_out} RPM"
    elif "m33" in modelo_str.lower() or "m53" in modelo_str.lower() or "m63" in modelo_str.lower() or "hyd" in modelo_str.lower():
        fans_str = "💧 Hydro (Refrigeración Líquida Activa)"
    else:
        fans_str = "0 / 0 RPM"

    cred_wm = determinar_credenciales_defecto("WhatsMiner", modelo_str)

    return {
        "ip": ip, "marca": "WhatsMiner", "modelo": modelo_str,
        "algoritmo": algoritmo, "moneda": moneda, "unidad": unidad_hr,
        "hashrate": round(float(hr_5s), 2), "hashrate_30m": round(float(hr_30m), 2),
        "temp": int(tm), "temp_amb": int(temp_amb), "consumo": round(float(c_w), 0), "errores": int(errores_hw),
        "fans": fans_str, "mac": estatica.get('mac', '-'), "serial": estatica.get('serial', f"WM-{ip.replace('.', '')}"),
        "firmware": fw_str, "fw_tipo": fw_tipo, "perfil_oc": perfil_oc, "cadenas": cadenas, "uptime": uptime_str,
        "hostname": estatica.get('hostname', f"WhatsMiner{ip.split('.')[-1]}"),
        "net_proto": estatica.get('net_proto', 'Static'), "netmask": estatica.get('netmask', '255.255.255.0'),
        "gateway": estatica.get('gateway', f"{SUBNET}.1"), "dns": estatica.get('dns', '8.8.8.8'),
        "pool1": p1_url, "worker1": p1_usr, "pass1": p1_pas, "status1": p1_st, "acc1": int(p1_acc), "rej1": int(p1_rej),
        "pool2": p2_url, "worker2": p2_usr, "pass2": p2_pas, "status2": p2_st, "acc2": int(p2_acc), "rej2": int(p2_rej),
        "pool3": p3_url, "worker3": p3_usr, "pass3": p3_pas, "status3": p3_st, "acc3": int(p3_acc), "rej3": int(p3_rej),
        "cred_defecto": f"{cred_wm['user']} / {cred_wm['pass']}"
    }

def es_avalon(st, st_sum, ver_resp):
    texto_check = " ".join([
        str(st.get("Type", "")),
        str(st.get("Miner", "")),
        str(st.get("Description", "")),
        str(st_sum.get("Type", "")),
        str(st_sum.get("Miner", "")),
        str(ver_resp or "")
    ]).lower()
    if any(w in texto_check for w in ["avalon", "canaan", "ava0", "ava1", "q90", "a10", "a11", "a12", "a13", "a14", "a15", "nano"]):
        return True
    if "AVA0" in st or "MM Version" in st or "DNA" in st:
        return True
    return False

def extraer_avalon(ip, st_sum, ver_resp):
    ahora_ts = time.time()
    estatica = _leer_cache_estatica(ip)

    stats_raw = peticion_4028(ip, "stats")
    st_ava = {}
    if stats_raw and isinstance(stats_raw, dict):
        for item in stats_raw.get("STATS", []):
            if isinstance(item, dict):
                st_ava.update(item)
                if "AVA0" in item and isinstance(item["AVA0"], dict):
                    st_ava.update(item["AVA0"])

    version_raw = peticion_4028(ip, "version")
    ver_str = ""
    miner_str = ""
    if version_raw and isinstance(version_raw, dict):
        v_list = version_raw.get("VERSION", [])
        if v_list and isinstance(v_list[0], dict):
            ver_str = str(v_list[0].get("CGMiner", "") or v_list[0].get("API", "")).strip()
            miner_str = str(v_list[0].get("Miner", "")).strip()

    if _necesita_refresco_estatica(estatica, ahora_ts):
        modelo_cand = miner_str or str(buscar_llave(st_sum, ["Type", "Model", "Miner"], buscar_llave(st_ava, ["Ver", "Type", "Model"], "Avalon Q90"))).strip()
        if not modelo_cand or modelo_cand.lower() in ("canaan", "miner"):
            modelo_cand = "Avalon Q90"
        if "avalon" not in modelo_cand.lower():
            modelo_cand = f"Avalon {modelo_cand}".strip()

        dna = str(buscar_llave(st_ava, ["DNA", "dna", "SN", "sn"], f"AVA-{ip.replace('.', '')}")).strip()
        fw = ver_str or str(buscar_llave(st_ava, ["Ver", "Firmware Version", "CGMiner"], "Canaan Avalon Firmware")).strip()
        mac = str(buscar_llave(st_ava, ["MAC", "mac"], estatica.get("mac", "-"))).strip()
        if not _mac_es_valida(mac):
            mac = _obtener_mac_arp_ip(ip) or "-"
        hostname = str(buscar_llave(st_ava, ["hostname"], f"Avalon{ip.split('.')[-1]}")).strip()

        estatica = {
            'ts': ahora_ts, 'marca': 'Avalon', 'modelo': modelo_cand, 'mac': mac,
            'serial': dna, 'fw': fw, 'hostname': hostname, 'net_proto': 'Static',
            'netmask': '255.255.255.0', 'gateway': f"{SUBNET}.1", 'dns': '8.8.8.8'
        }
        _guardar_cache_estatica(ip, estatica)

    modelo_str = estatica.get('modelo', 'Avalon Q90')
    fw_str = estatica.get('fw', 'Canaan Avalon')

    piscinas = peticion_4028(ip, "pools")
    pl = piscinas.get('POOLS', []) if isinstance(piscinas, dict) else []

    def datos_pool(idx):
        if idx < len(pl) and isinstance(pl[idx], dict):
            p = pl[idx]
            url = str(buscar_llave(p, ['URL', 'url'], ''))
            usr = str(buscar_llave(p, ['User', 'user'], ''))
            pas = str(buscar_llave(p, ['Pass', 'pass'], '123'))
            st_p = str(buscar_llave(p, ['Status', 'status'], 'Alive' if url else 'Dead'))
            acc = a_entero(buscar_llave(p, ['Accepted', 'accepted'], 0))
            rej = a_entero(buscar_llave(p, ['Rejected', 'rejected'], 0))
            return url, usr, pas, st_p, acc, rej
        return "", "", "123", "Dead", 0, 0

    p1_url, p1_usr, p1_pas, p1_st, p1_acc, p1_rej = datos_pool(0)
    p2_url, p2_usr, p2_pas, p2_st, p2_acc, p2_rej = datos_pool(1)
    p3_url, p3_usr, p3_pas, p3_st, p3_acc, p3_rej = datos_pool(2)

    algoritmo, moneda = detectar_algoritmo_y_moneda(modelo_str, p1_url)

    raw_5s = buscar_llave(st_sum, ['GHS 5s', 'MHS 5s', 'HS 5s', 'rate_5s'], 0)
    raw_avg = buscar_llave(st_sum, ['GHS av', 'MHS av', 'HS av'], raw_5s)
    u_orig = "GHS" if ('GHS 5s' in st_sum or 'GHS av' in st_sum) else "MHS"
    hr_5s, unidad_hr = normalizar_hashrate_universal(raw_5s, u_orig, modelo_str, algoritmo)
    hr_30m, _ = normalizar_hashrate_universal(raw_avg, u_orig, modelo_str, algoritmo)
    if hr_30m == 0:
        hr_30m = hr_5s

    c_w = a_float(buscar_llave(st_sum, ['Power', 'Power Limit'], buscar_llave(st_ava, ['Power', 'power'], 0)))
    if c_w < 100 and hr_5s > 0:
        c_w = hr_5s * 32.0
    elif hr_5s == 0:
        c_w = 100.0

    uptime_str = formatear_uptime(buscar_llave(st_sum, ['Elapsed', 'Uptime'], 0))
    errores_hw = a_entero(buscar_llave(st_sum, ['Hardware Errors'], 0))

    t_inlet = a_entero(buscar_llave(st_ava, ['ITemp', 'Temp_Inlet', 'Inlet Temp'], 0))
    t_outlet = a_entero(buscar_llave(st_ava, ['OTemp', 'Temp_Outlet', 'Outlet Temp'], 0))
    t_chip_max = a_entero(buscar_llave(st_ava, ['TMax', 'Temp_Max', 'Chip Temp Max'], 0))

    if t_chip_max >= 150: t_chip_max = 0
    if t_inlet >= 120: t_inlet = 0
    if t_outlet >= 120: t_outlet = 0

    tm = t_chip_max if t_chip_max > 0 else (t_outlet if t_outlet > 0 else a_entero(buscar_llave(st_sum, ['Temperature'], 65)))

    fan1 = a_entero(buscar_llave(st_ava, ['Fan1', 'fan1', 'Fan Speed In', 'Fan Speed'], buscar_llave(st_sum, ['Fan Speed In', 'Fan1', 'Fan Speed'], 0)))
    fan2 = a_entero(buscar_llave(st_ava, ['Fan2', 'fan2', 'Fan Speed Out'], buscar_llave(st_sum, ['Fan Speed Out', 'Fan2'], 0)))

    es_avalon_hydro = any(w in modelo_str.lower() for w in ("hyd", "hydro", "water", "1566ha"))
    if es_avalon_hydro:
        delta_t = max(0, t_outlet - t_inlet) if (t_outlet > 0 and t_inlet > 0) else 0
        if t_inlet > 0 and t_outlet > 0:
            fans_str = f"💧 Hydro (Entrada {t_inlet}°C / Salida {t_outlet}°C · ΔT {delta_t}°C)"
        elif t_inlet > 0:
            fans_str = f"💧 Hydro (Entrada {t_inlet}°C)"
        else:
            fans_str = "💧 Hydro (Refrigeración Líquida Activa)"
    elif fan1 > 0 or fan2 > 0:
        fans_str = f"{fan1} / {fan2} RPM"
    else:
        fans_str = "Auto / Silencioso"

    cadenas = []
    for idx in range(3):
        cadenas.append({
            "id": idx + 1,
            "temp_c": tm,
            "temp_p": t_outlet if t_outlet > 0 else max(0, tm - 8),
            "chips": 120,
            "hw": errores_hw // 3 if errores_hw > 0 else 0,
            "freq": a_entero(buscar_llave(st_ava, ['Freq', 'freq'], 450)),
            "hr": round(float(hr_5s) / 3.0, 2) if hr_5s > 0 else 0.0
        })

    cred = determinar_credenciales_defecto("Avalon", modelo_str)

    return {
        "ip": ip, "marca": "Avalon", "modelo": modelo_str,
        "algoritmo": algoritmo, "moneda": moneda, "unidad": unidad_hr,
        "hashrate": round(float(hr_5s), 2), "hashrate_30m": round(float(hr_30m), 2),
        "temp": int(tm), "temp_amb": int(t_inlet), "consumo": round(float(c_w), 0), "errores": int(errores_hw),
        "fans": fans_str, "mac": estatica.get('mac', '-'), "serial": estatica.get('serial', f"AVA-{ip.replace('.', '')}"),
        "firmware": fw_str, "fw_tipo": "Stock", "perfil_oc": "", "cadenas": cadenas, "uptime": uptime_str,
        "hostname": estatica.get('hostname', f"Avalon{ip.split('.')[-1]}"),
        "net_proto": estatica.get('net_proto', 'Static'), "netmask": estatica.get('netmask', '255.255.255.0'),
        "gateway": estatica.get('gateway', f"{SUBNET}.1"), "dns": estatica.get('dns', '8.8.8.8'),
        "pool1": p1_url, "worker1": p1_usr, "pass1": p1_pas, "status1": p1_st, "acc1": int(p1_acc), "rej1": int(p1_rej),
        "pool2": p2_url, "worker2": p2_usr, "pass2": p2_pas, "status2": p2_st, "acc2": int(p2_acc), "rej2": int(p2_rej),
        "pool3": p3_url, "worker3": p3_usr, "pass3": p3_pas, "status3": p3_st, "acc3": int(p3_acc), "rej3": int(p3_rej),
        "cred_defecto": f"{cred['user']} / {cred['pass']}"
    }

def es_fluminer_o_altcoin(st, st_sum, ver_resp):
    texto_check = " ".join([
        str(st.get("Type", "")),
        str(st.get("Miner", "")),
        str(st.get("Description", "")),
        str(st_sum.get("Type", "")),
        str(st_sum.get("Miner", "")),
        str(ver_resp or "")
    ]).lower()
    if any(w in texto_check for w in ["fluminer", "flux", "iceriver", "goldshell", "jasminer", "innosilicon", "desiwe", "elphapex"]):
        return True
    return False

def extraer_fluminer_o_generico(ip, st, st_sum, ver_resp):
    ahora_ts = time.time()
    estatica = _leer_cache_estatica(ip)

    version_raw = peticion_4028(ip, "version")
    ver_str = ""
    miner_str = ""
    if version_raw and isinstance(version_raw, dict):
        v_list = version_raw.get("VERSION", [])
        if v_list and isinstance(v_list[0], dict):
            ver_str = str(v_list[0].get("CGMiner", "") or v_list[0].get("API", "")).strip()
            miner_str = str(v_list[0].get("Miner", "")).strip()

    piscinas = peticion_4028(ip, "pools")
    pl = piscinas.get('POOLS', []) if isinstance(piscinas, dict) else []

    def datos_pool(idx):
        if idx < len(pl) and isinstance(pl[idx], dict):
            p = pl[idx]
            url = str(buscar_llave(p, ['URL', 'url'], ''))
            usr = str(buscar_llave(p, ['User', 'user'], ''))
            pas = str(buscar_llave(p, ['Pass', 'pass'], '123'))
            st_p = str(buscar_llave(p, ['Status', 'status'], 'Alive' if url else 'Dead'))
            acc = a_entero(buscar_llave(p, ['Accepted', 'accepted'], 0))
            rej = a_entero(buscar_llave(p, ['Rejected', 'rejected'], 0))
            return url, usr, pas, st_p, acc, rej
        return "", "", "123", "Dead", 0, 0

    p1_url, p1_usr, p1_pas, p1_st, p1_acc, p1_rej = datos_pool(0)
    p2_url, p2_usr, p2_pas, p2_st, p2_acc, p2_rej = datos_pool(1)
    p3_url, p3_usr, p3_pas, p3_st, p3_acc, p3_rej = datos_pool(2)

    cand_texto = f"{miner_str} {buscar_llave(st, ['Type', 'Model', 'Miner'], '')} {buscar_llave(st_sum, ['Type', 'Model'], '')} {p1_url}".lower()
    marca = "Fluminer" if ("fluminer" in cand_texto or "flux" in cand_texto) else (
        "IceRiver" if ("iceriver" in cand_texto or "ks" in cand_texto) else (
            "Goldshell" if "goldshell" in cand_texto else (
                "Jasminer" if "jasminer" in cand_texto else (
                    "Innosilicon" if "innosilicon" in cand_texto else "ASIC Universal"
                )
            )
        )
    )

    if _necesita_refresco_estatica(estatica, ahora_ts):
        mod_det = miner_str or str(buscar_llave(st, ['Type', 'Model', 'Miner'], buscar_llave(st_sum, ['Type', 'Model'], f"{marca} ASIC"))).strip()
        serial = str(buscar_llave(st, ['Serial', 'sn', 'DNA'], f"{marca[:3].upper()}-{ip.replace('.', '')}")).strip()
        fw = ver_str or str(buscar_llave(st, ['Firmware Version', 'CGMiner'], f"{marca} Firmware")).strip()
        mac = str(buscar_llave(st, ['mac', 'MAC'], estatica.get('mac', '-'))).strip()
        if not _mac_es_valida(mac):
            mac = _obtener_mac_arp_ip(ip) or "-"
        hostname = str(buscar_llave(st, ['hostname'], f"{marca}{ip.split('.')[-1]}")).strip()

        estatica = {
            'ts': ahora_ts, 'marca': marca, 'modelo': mod_det, 'mac': mac,
            'serial': serial, 'fw': fw, 'hostname': hostname, 'net_proto': 'Static',
            'netmask': '255.255.255.0', 'gateway': f"{SUBNET}.1", 'dns': '8.8.8.8'
        }
        _guardar_cache_estatica(ip, estatica)

    modelo_str = estatica.get('modelo', f"{marca} ASIC")
    algoritmo, moneda = detectar_algoritmo_y_moneda(modelo_str, p1_url)

    raw_5s = buscar_llave(st_sum, ['HS 5s', 'GHS 5s', 'MHS 5s', 'rate_5s', 'KHS 5s'], buscar_llave(st, ['GHS 5s', 'MHS 5s', 'HS 5s'], 0))
    raw_avg = buscar_llave(st_sum, ['HS av', 'GHS av', 'MHS av', 'rate_avg'], raw_5s)
    u_orig = "MHS"
    if 'GHS 5s' in st_sum or 'GHS av' in st_sum: u_orig = "GHS"
    elif 'THS 5s' in st_sum or 'THS rt' in st_sum: u_orig = "THS"
    elif 'KHS 5s' in st_sum: u_orig = "KHS"

    hr_5s, unidad_hr = normalizar_hashrate_universal(raw_5s, u_orig, modelo_str, algoritmo)
    hr_30m, _ = normalizar_hashrate_universal(raw_avg, u_orig, modelo_str, algoritmo)
    if hr_30m == 0: hr_30m = hr_5s

    c_w = a_float(buscar_llave(st_sum, ['Power', 'Power Limit'], buscar_llave(st, ['Power', 'power'], 0)))
    if c_w < 50 and hr_5s > 0:
        c_w = hr_5s * (30.0 if "TH" in unidad_hr else 1.2)

    uptime_str = formatear_uptime(buscar_llave(st_sum, ['Elapsed', 'Uptime'], 0))
    errores_hw = a_entero(buscar_llave(st_sum, ['Hardware Errors'], 0))

    tm = a_entero(buscar_llave(st, ['Temperature', 'Chip Temp Max', 'temp_max'], buscar_llave(st_sum, ['Temperature', 'Chip Temp Max'], 60)))
    if tm >= 150: tm = 0
    t_amb = a_entero(buscar_llave(st, ['Env Temp', 'temp_pcb', 'Inlet Temp'], 0))
    if t_amb >= 120: t_amb = 0

    fan1 = a_entero(buscar_llave(st, ['Fan Speed In', 'Fan1', 'fan1'], 0))
    fan2 = a_entero(buscar_llave(st, ['Fan Speed Out', 'Fan2', 'fan2'], 0))
    fans_str = f"{fan1} / {fan2} RPM" if (fan1 > 0 or fan2 > 0) else "Auto / Normal"

    cadenas = [{
        "id": 1, "temp_c": tm, "temp_p": max(0, tm - 8),
        "chips": 60, "hw": errores_hw, "freq": 0, "hr": hr_5s
    }]

    cred = determinar_credenciales_defecto(marca, modelo_str)

    return {
        "ip": ip, "marca": marca, "modelo": modelo_str,
        "algoritmo": algoritmo, "moneda": moneda, "unidad": unidad_hr,
        "hashrate": round(float(hr_5s), 2), "hashrate_30m": round(float(hr_30m), 2),
        "temp": int(tm), "temp_amb": int(t_amb), "consumo": round(float(c_w), 0), "errores": int(errores_hw),
        "fans": fans_str, "mac": estatica.get('mac', '-'), "serial": estatica.get('serial', f"{marca[:3].upper()}-{ip.replace('.', '')}"),
        "firmware": estatica.get('fw', f"{marca} Firmware"), "fw_tipo": "Stock", "perfil_oc": "", "cadenas": cadenas,
        "uptime": uptime_str,
        "hostname": estatica.get('hostname', f"{marca}{ip.split('.')[-1]}"),
        "net_proto": estatica.get('net_proto', 'Static'), "netmask": estatica.get('netmask', '255.255.255.0'),
        "gateway": estatica.get('gateway', f"{SUBNET}.1"), "dns": estatica.get('dns', '8.8.8.8'),
        "pool1": p1_url, "worker1": p1_usr, "pass1": p1_pas, "status1": p1_st, "acc1": int(p1_acc), "rej1": int(p1_rej),
        "pool2": p2_url, "worker2": p2_usr, "pass2": p2_pas, "status2": p2_st, "acc2": int(p2_acc), "rej2": int(p2_rej),
        "pool3": p3_url, "worker3": p3_usr, "pass3": p3_pas, "status3": p3_st, "acc3": int(p3_acc), "rej3": int(p3_rej),
        "cred_defecto": f"{cred['user']} / {cred['pass']}"
    }

def extraer_todo(ip):
    ahora_ts = time.time()
    summary = peticion_4028(ip, "summary")
    st_sum = {}
    if summary and 'SUMMARY' in summary and len(summary['SUMMARY']) > 0:
        st_sum = summary['SUMMARY'][0]

    if st_sum and es_whatsminer({}, st_sum, summary.get("STATUS", "")):
        return extraer_whatsminer(ip, st_sum, summary.get("STATUS", ""))

    if st_sum and es_avalon({}, st_sum, summary.get("STATUS", "")):
        return extraer_avalon(ip, st_sum, summary.get("STATUS", ""))

    stats = peticion_4028(ip, "stats") if summary is not None else None
    st = {}
    if stats and 'STATS' in stats:
        for item in stats['STATS']:
            if isinstance(item, dict):
                st.update(item)

    if (st or st_sum) and es_whatsminer(st, st_sum, ""):
        return extraer_whatsminer(ip, st_sum, "")

    if (st or st_sum) and es_avalon(st, st_sum, ""):
        return extraer_avalon(ip, st_sum, "")

    if (st or st_sum) and es_fluminer_o_altcoin(st, st_sum, ""):
        return extraer_fluminer_o_generico(ip, st, st_sum, "")

    if not st:
        raw_st_cgi = peticion_http(ip, "stats.cgi", timeout_sec=4.5)
        if raw_st_cgi:
            try:
                j_st = json.loads(raw_st_cgi)
                if isinstance(j_st, dict):
                    arr_st = j_st.get('STATS')
                    if isinstance(arr_st, list) and arr_st:
                        for item in arr_st:
                            if isinstance(item, dict):
                                st.update(item)
                    else:
                        st.update(j_st)
            except Exception:
                pass
    if not st_sum:
        raw_sum_cgi = peticion_http(ip, "summary.cgi", timeout_sec=4.5)
        if raw_sum_cgi:
            try:
                j_sum = json.loads(raw_sum_cgi)
                if isinstance(j_sum, dict):
                    arr_sm = j_sum.get('SUMMARY')
                    st_sum = arr_sm[0] if isinstance(arr_sm, list) and arr_sm and isinstance(arr_sm[0], dict) else j_sum
            except Exception:
                pass
    if not st and not st_sum:
        raw_vn = peticion_http(ip, "api/v1/summary", timeout_sec=3.5)
        if raw_vn:
            try:
                j_vn = json.loads(raw_vn)
                if isinstance(j_vn, dict):
                    miner_vn = j_vn.get('miner') if isinstance(j_vn.get('miner'), dict) else j_vn
                    if isinstance(miner_vn, dict):
                        st.update(miner_vn)
                        st_sum.update(miner_vn)
            except Exception:
                pass

    if not st and not st_sum:
        return None

    modelo_str = str(buscar_llave(st, ["Type", "Miner", "Model", "minertype", "Description"], buscar_llave(st_sum, ["Type", "Miner", "Description"], ""))).strip()

    estatica = _leer_cache_estatica(ip)
    if _necesita_refresco_estatica(estatica, ahora_ts):
        mac = estatica.get('mac', '-')
        fw = estatica.get('fw', 'Desconocido')
        hostname = estatica.get('hostname', f"Antminer{ip.split('.')[-1]}")
        net_proto = estatica.get('net_proto', 'Static')
        netmask = estatica.get('netmask', '255.255.255.0')
        gateway = estatica.get('gateway', f"{SUBNET}.1")
        dns = estatica.get('dns', '8.8.8.8')

        for k in ['Firmware Version', 'CompileTime', 'version', 'CGMiner', 'SubVersion']:
            val = str(buscar_llave(st, [k], '')).strip()
            if val and val.lower() != "release" and len(val) > 1:
                fw = val
                break

        p_cand = ""
        info_http = peticion_http(ip, "get_system_info.cgi", timeout_sec=4.5)
        if info_http:
            try:
                j_net = json.loads(info_http)
                if not modelo_str or modelo_str.lower() == "antminer":
                    m_http = str(buscar_llave(j_net, ['minertype', 'model', 'type'], '')).strip()
                    if m_http:
                        modelo_str = m_http
                mac = str(buscar_llave(j_net, ['macaddr', 'mac'], mac))
                fw_cand = str(buscar_llave(j_net, ['system_filesystem_version', 'file_system_version', 'firmware_type', 'CompileTime'], '')).strip()
                if fw_cand and fw_cand.lower() != "release":
                    fw = fw_cand
                hostname = str(buscar_llave(j_net, ['hostname', 'ipHost'], hostname)).strip()
                p_cand = str(buscar_llave(j_net, ['nettype', 'conf_nettype', 'ipPro'], '')).strip()
                if p_cand:
                    net_proto = "DHCP" if "dhcp" in p_cand.lower() or p_cand == "1" else "Static"
                netmask = str(buscar_llave(j_net, ['netmask', 'conf_netmask', 'ipSub'], netmask)).strip()
                gateway = str(buscar_llave(j_net, ['gateway', 'conf_gateway', 'ipGateway'], gateway)).strip()
                dns = str(buscar_llave(j_net, ['dnsservers', 'conf_dnsservers', 'ipDns'], dns)).strip()
            except Exception:
                pass

        if not _mac_es_valida(mac):
            mac_arp = _obtener_mac_arp_ip(ip)
            if mac_arp:
                mac = mac_arp

        if not p_cand:
            info_net = peticion_http(ip, "get_network_info.cgi", timeout_sec=3.5)
            if info_net:
                try:
                    j_net2 = json.loads(info_net)
                    p_cand2 = str(buscar_llave(j_net2, ['conf_nettype', 'nettype', 'ipPro'], '')).strip()
                    if p_cand2:
                        net_proto = "DHCP" if "dhcp" in p_cand2.lower() or p_cand2 == "1" else "Static"
                    netmask = str(buscar_llave(j_net2, ['conf_netmask', 'netmask', 'ipSub'], netmask)).strip()
                    gateway = str(buscar_llave(j_net2, ['conf_gateway', 'gateway', 'ipGateway'], gateway)).strip()
                    dns = str(buscar_llave(j_net2, ['conf_dnsservers', 'dnsservers', 'ipDns'], dns)).strip()
                    hostname = str(buscar_llave(j_net2, ['conf_hostname', 'hostname', 'ipHost'], hostname)).strip()
                except Exception:
                    pass

        estatica = {
            'ts': ahora_ts, 'marca': 'Antminer', 'modelo': modelo_str, 'mac': mac, 'fw': fw,
            'hostname': hostname, 'net_proto': net_proto, 'netmask': netmask, 'gateway': gateway, 'dns': dns
        }
        _guardar_cache_estatica(ip, estatica)

    if not modelo_str and estatica.get('modelo'):
        modelo_str = estatica['modelo']

    mac = estatica.get('mac', '-')
    fw = estatica.get('fw', 'Desconocido')
    fw_tipo, perfil_oc = detectar_fw_custom(fw, st, st_sum)
    hostname = estatica.get('hostname', f"Antminer{ip.split('.')[-1]}")
    net_proto = estatica.get('net_proto', 'Static')
    netmask = estatica.get('netmask', '255.255.255.0')
    gateway = estatica.get('gateway', f"{SUBNET}.1")
    dns = estatica.get('dns', '8.8.8.8')

    piscinas = peticion_4028(ip, "pools")
    pl = piscinas.get('POOLS', []) if piscinas and isinstance(piscinas, dict) else []

    def datos_pool(idx):
        if idx < len(pl) and isinstance(pl[idx], dict):
            p = pl[idx]
            url = str(buscar_llave(p, ['URL', 'url'], ''))
            usr = str(buscar_llave(p, ['User', 'user', 'worker'], ''))
            pas = str(buscar_llave(p, ['Pass', 'pass', 'password'], '123'))
            st_p = str(buscar_llave(p, ['Status', 'status'], 'Alive' if url else 'Dead'))
            acc = a_entero(buscar_llave(p, ['Accepted', 'accepted', 'accept'], 0))
            rej = a_entero(buscar_llave(p, ['Rejected', 'rejected', 'reject'], 0))
            return url, usr, pas, st_p, acc, rej
        return "", "", "123", "Dead", 0, 0

    p1_url, p1_usr, p1_pas, p1_st, p1_acc, p1_rej = datos_pool(0)
    p2_url, p2_usr, p2_pas, p2_st, p2_acc, p2_rej = datos_pool(1)
    p3_url, p3_usr, p3_pas, p3_st, p3_acc, p3_rej = datos_pool(2)

    if (p1_acc + p2_acc + p3_acc) == 0:
        p1_acc = a_entero(buscar_llave(st_sum, ['Accepted', 'accepted'], 0))
        p1_rej = a_entero(buscar_llave(st_sum, ['Rejected', 'rejected'], 0))

    raw_5s = buscar_llave(st, ['GHS 5s', 'rate_5s'], buscar_llave(st_sum, ['GHS 5s', 'HS 5s'], None))
    u_detectada = "GHS"
    if raw_5s is None:
        raw_5s = buscar_llave(st_sum, ['THS 5s', 'THS rt'], None)
        if raw_5s is not None:
            u_detectada = "THS"
    if raw_5s is None:
        raw_5s = buscar_llave(st_sum, ['MHS 5s', 'MHS av'], 0)
        if a_float(raw_5s) > 0:
            u_detectada = "MHS"

    raw_avg = buscar_llave(st, ['GHS av', 'rate_avg', 'rate_30m'], buscar_llave(st_sum, ['GHS av', 'THS av', 'MHS av'], raw_5s))

    val_test = a_float(raw_5s)
    if not modelo_str or modelo_str.lower() in ["antminer", "bmminer", "cgminer"]:
        if 400 <= val_test <= 1100: modelo_str = "Antminer Z15 Pro"
        elif val_test > 380000 or (u_detectada == "THS" and val_test > 380): modelo_str = "Antminer S23 Hyd"
        elif val_test > 280000 or (u_detectada == "THS" and val_test > 280): modelo_str = "Antminer S23"
        elif val_test > 180000 or (u_detectada == "THS" and val_test > 180): modelo_str = "Antminer S21+"
        elif val_test > 130000 or (u_detectada == "THS" and val_test > 130): modelo_str = "Antminer S19 XP"
        elif val_test > 100000 or (u_detectada == "THS" and val_test > 100): modelo_str = "Antminer S19k Pro"
        else: modelo_str = "Antminer S19"

    algoritmo, moneda = detectar_algoritmo_y_moneda(modelo_str, p1_url)
    hr_5s, unidad_hr = normalizar_hashrate_universal(raw_5s, u_detectada, modelo_str, algoritmo)
    hr_30m, _ = normalizar_hashrate_universal(raw_avg, u_detectada, modelo_str, algoritmo)
    if hr_30m == 0:
        hr_30m = hr_5s

    mod_lower = modelo_str.lower()

    chips_por_defecto = 114
    efi = 17.5
    if "z15" in mod_lower: chips_por_defecto = 3; efi = 3.31
    elif "l9" in mod_lower: chips_por_defecto = 120; efi = 210.0
    elif "l7" in mod_lower: chips_por_defecto = 120; efi = 360.0
    elif "ks5" in mod_lower: chips_por_defecto = 92; efi = 150.0
    elif "ks3" in mod_lower: chips_por_defecto = 92; efi = 340.0
    elif "s23" in mod_lower: chips_por_defecto = 108; efi = 11.5 if "hyd" in mod_lower else 13.5
    elif "s21" in mod_lower: chips_por_defecto = 108; efi = 16.0 if "hyd" in mod_lower else 16.5
    elif "s19k" in mod_lower: chips_por_defecto = 77; efi = 23.0
    elif "xp" in mod_lower: chips_por_defecto = 110; efi = 20.8 if "hyd" in mod_lower else 21.5
    elif "s19" in mod_lower: chips_por_defecto = 114; efi = 29.5

    c_w = a_float(buscar_llave(st, ['watt', 'power', 'chain_power', 'power_consumption', 'psu_power'], buscar_llave(st_sum, ['Power', 'watt', 'Power Consumption'], 0)))
    if c_w < 100 and hr_5s > 0:
        c_w = hr_5s * efi
    elif hr_5s == 0:
        c_w = 120.0

    elapsed_sec = buscar_llave(st, ['Elapsed', 'uptime'], buscar_llave(st_sum, ['Elapsed', 'uptime'], 0))
    uptime_str = formatear_uptime(elapsed_sec)
    errores_hw = a_entero(buscar_llave(st, ['Hardware Errors', 'Device Hardware Errors', 'hw_errors'], buscar_llave(st_sum, ['Hardware Errors'], 0)))
    freq_global = a_entero(buscar_llave(st, ['frequency', 'freq_avg', 'freq', 'total_freqavg'], 0))

    es_hydro = ("hyd" in mod_lower or "hydro" in mod_lower or "water" in mod_lower or "m33" in mod_lower or "m53" in mod_lower or "m63" in mod_lower or "1566ha" in mod_lower)
    amb_candidates = []
    water_out_candidates = []

    for k, v in st.items():
        kl = str(k).lower()
        if any(w in kl for w in ['ambient', 'env_temp', 'temp_in', 'inlet', 'water_in', 'liquid_in']):
            val_a = a_entero_min(v)
            if 10 <= val_a <= 60:
                amb_candidates.append(val_a)
        elif any(w in kl for w in ['water_out', 'outlet', 'liquid_out', 'temp_out']):
            val_o = a_entero(v)
            if 15 <= val_o <= 85:
                water_out_candidates.append(val_o)

    cadenas = []
    temps_max = []

    s_chains = st.get('chain', [])
    if isinstance(s_chains, list) and len(s_chains) > 0:
        for idx, ch in enumerate(s_chains):
            if not isinstance(ch, dict):
                continue
            t_chip = a_entero(buscar_llave(ch, ['temp2', 'temp_chip', 'temp_max'], 0))
            raw_pcb = buscar_llave(ch, ['temp', 'temp_pcb', 'temp_pic', 'temp_water'], 0)
            nums_pcb = extraer_numeros(raw_pcb)
            t_pcb = max(nums_pcb) if nums_pcb else a_entero(raw_pcb)
            if t_pcb == 0 and t_chip > 0:
                t_pcb = max(0, t_chip - 5)

            if es_hydro and len(nums_pcb) >= 2:
                v_in = min(nums_pcb)
                v_out = max(nums_pcb)
                if 10 <= v_in <= 65:
                    amb_candidates.append(v_in)
                if 15 <= v_out <= 85:
                    water_out_candidates.append(v_out)
            else:
                raw_amb_ch = buscar_llave(ch, ['ambientemp', 'ambient_temp', 'env_temp', 'temp_in', 'water_in'], None)
                if raw_amb_ch is not None:
                    val_ac = a_entero_min(raw_amb_ch)
                    if 10 <= val_ac <= 55:
                        amb_candidates.append(val_ac)
                elif len(nums_pcb) >= 2 and min(nums_pcb) < (max(nums_pcb) - 5) and 15 <= min(nums_pcb) <= 55:
                    amb_candidates.append(min(nums_pcb))

            chips_num = a_entero(buscar_llave(ch, ['asic_num', 'chipNum', 'acn', 'chips', 'asic'], 0))
            hw_num = a_entero(buscar_llave(ch, ['hw', 'hwNum', 'hw_errors'], 0))
            freq_num = a_entero(buscar_llave(ch, ['freq_avg', 'freq', 'frequency'], freq_global))
            rate_raw = a_float(buscar_llave(ch, ['rate_real', 'rate', 'rate_ideal'], 0))
            hr_chain, _ = normalizar_hashrate_universal(rate_raw, u_detectada, modelo_str, algoritmo)

            if t_chip > 0 or t_pcb > 0 or chips_num > 0 or hr_chain > 0:
                if chips_num == 0 and (t_chip > 0 or hr_chain > 0):
                    chips_num = chips_por_defecto
                cadenas.append({
                    "id": len(cadenas), "temp_c": t_chip, "temp_p": t_pcb,
                    "chips": chips_num, "hw": hw_num, "freq": freq_num, "hr": hr_chain
                })
                if t_chip > 0:
                    temps_max.append(t_chip)

    if not cadenas:
        for i in range(1, 10):
            tc = buscar_llave(st, [f'temp2_{i}', f'temp3_{i}', f'temp_chip_{i}', f'temp_max_{i}'])
            tp = buscar_llave(st, [f'temp_{i}', f'temp1_{i}', f'temp_pcb_{i}', f'temp_pic_{i}'])
            acn = buscar_llave(st, [f'chain_acn{i}', f'chain acn{i}', f'acn{i}', f'acn_{i}', f'chain_acs{i}', f'chain acs{i}'])
            hw_c = buscar_llave(st, [f'chain_hw{i}', f'chain hw{i}', f'hw{i}', f'hw_{i}'])
            rt_c = buscar_llave(st, [f'chain_rate{i}', f'chain rate{i}', f'rate{i}', f'rate_{i}'])
            fq_c = buscar_llave(st, [f'freq_avg{i}', f'freq{i}', f'freq_{i}', f'chain_freq{i}'], freq_global)

            for raw_t in [tp, st.get(f'temp1_{i}'), st.get(f'temp_in_{i}'), st.get(f'ambientemp_{i}')]:
                if raw_t is not None:
                    nums_t = extraer_numeros(raw_t)
                    if es_hydro and len(nums_t) >= 2:
                        if 10 <= min(nums_t) <= 65:
                            amb_candidates.append(min(nums_t))
                        if 15 <= max(nums_t) <= 85:
                            water_out_candidates.append(max(nums_t))
                    elif len(nums_t) >= 2 and min(nums_t) < (max(nums_t) - 4) and 15 <= min(nums_t) <= 55:
                        amb_candidates.append(min(nums_t))

            t_chip = a_entero(tc)
            t_pcb = a_entero(tp)
            chips_num = a_entero(acn)
            hw_num = a_entero(hw_c)
            freq_num = a_entero(fq_c)
            hr_chain, _ = normalizar_hashrate_universal(rt_c, u_detectada, modelo_str, algoritmo)

            if t_chip > 0 or t_pcb > 0 or chips_num > 0 or hr_chain > 0:
                if t_pcb == 0 and t_chip > 0:
                    t_pcb = max(0, t_chip - 5)
                if chips_num == 0 and (t_chip > 0 or hr_chain > 0):
                    chips_num = chips_por_defecto
                cadenas.append({
                    "id": len(cadenas), "temp_c": t_chip, "temp_p": t_pcb,
                    "chips": chips_num, "hw": hw_num, "freq": freq_num, "hr": hr_chain
                })
                if t_chip > 0:
                    temps_max.append(t_chip)

    if not amb_candidates and any(m in mod_lower for m in ["s21", "s23", "hyd"]):
        raw_cgi = peticion_http(ip, "stats.cgi", timeout_sec=3.0)
        if raw_cgi:
            matches = re.findall(r'"(?:ambientemp|ambient_temp|env_temp|water_in_temp)"\s*:\s*([\d"\[\],\s.-]+)', raw_cgi, re.IGNORECASE)
            for m_str in matches:
                val_m = a_entero_min(m_str)
                if 10 <= val_m <= 60:
                    amb_candidates.append(val_m)

    if not cadenas:
        t_fallback = a_entero(st.get('temp_max', 65))
        num_placas_def = 4 if ("z15" in mod_lower or "l7" in mod_lower or "l9" in mod_lower) else 3
        hr_div = round(hr_5s / float(num_placas_def), 2)
        for p_idx in range(num_placas_def):
            cadenas.append({"id": p_idx, "temp_c": t_fallback, "temp_p": max(0, t_fallback-5), "chips": chips_por_defecto, "hw": 0, "freq": freq_global, "hr": hr_div})
        temps_max = [t_fallback]

    suma_hw_placas = sum(c.get('hw', 0) for c in cadenas)
    if suma_hw_placas == 0 and errores_hw > 0 and len(cadenas) > 0:
        cadenas[0]['hw'] = errores_hw

    for c in cadenas:
        if c.get('hr', 0) == 0 and hr_5s > 0:
            c['hr'] = round(hr_5s / len(cadenas), 2)

    tm = max(temps_max) if temps_max else 65
    temp_amb = (min(amb_candidates) if es_hydro else max(amb_candidates)) if amb_candidates else 0
    agua_out = max(water_out_candidates) if water_out_candidates else (max([c.get('temp_p', 0) for c in cadenas]) if cadenas else 0)

    fans = [str(st.get(f)) for f in ['fan1', 'fan2', 'fan3', 'fan4'] if st.get(f) and a_entero(st.get(f)) > 0]

    if fans and not es_hydro:
        fans_str = " / ".join(fans) + " RPM"
    elif es_hydro or (not fans and hr_5s > 0):
        if temp_amb > 0 and agua_out > 0:
            delta_t = max(0, agua_out - temp_amb)
            fans_str = f"💧 Hydro (Entrada {temp_amb}°C / Salida {agua_out}°C · ΔT {delta_t}°C)"
        elif temp_amb > 0:
            fans_str = f"💧 Hydro (Entrada {temp_amb}°C)"
        else:
            fans_str = "💧 Hydro (Refrigeración Líquida Activa)"
    else:
        fans_str = "0 / 0 RPM"

    return {
        "ip": ip, "marca": "Antminer", "modelo": modelo_str,
        "algoritmo": algoritmo, "moneda": moneda, "unidad": unidad_hr,
        "hashrate": round(float(hr_5s), 2), "hashrate_30m": round(float(hr_30m), 2),
        "temp": int(tm), "temp_amb": int(temp_amb), "consumo": round(float(c_w), 0), "errores": int(errores_hw),
        "fans": fans_str, "mac": mac, "serial": str(st.get('Hash Board SN', f"SN-{ip.replace('.', '')}")),
        "firmware": fw, "fw_tipo": fw_tipo, "perfil_oc": perfil_oc, "cadenas": cadenas,
        "uptime": uptime_str,
        "hostname": hostname, "net_proto": net_proto, "netmask": netmask, "gateway": gateway, "dns": dns,
        "pool1": p1_url, "worker1": p1_usr, "pass1": p1_pas, "status1": p1_st, "acc1": int(p1_acc), "rej1": int(p1_rej),
        "pool2": p2_url, "worker2": p2_usr, "pass2": p2_pas, "status2": p2_st, "acc2": int(p2_acc), "rej2": int(p2_rej),
        "pool3": p3_url, "worker3": p3_usr, "pass3": p3_pas, "status3": p3_st, "acc3": int(p3_acc), "rej3": int(p3_rej),
        "cred_defecto": "root / root"
    }

def escanear_red(forzar=False):
    print(f"Escaneando ASICs en subred {SUBNET}.1 - {SUBNET}.254 (máx. {SCAN_WORKERS} conexiones)...")
    ahora_ts = time.time()
    with _estado_lock:
        encontradas = list(asics_confirmados)
        if forzar:
            _cache_no_asic.clear()
        ya_confirmados = set(asics_confirmados)

    def probar_asic(ip):
        for port, tout in ((4028, 0.7),):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(tout)
                ok_4028 = (s.connect_ex((ip, port)) == 0)
                s.close()
                if ok_4028:
                    return ip
            except Exception:
                pass

        for port_web in (80, 443):
            abierto_web = False
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.5)
                abierto_web = (s.connect_ex((ip, port_web)) == 0)
                s.close()
            except Exception:
                abierto_web = False
            if not abierto_web:
                continue

            scheme_w = "https" if port_web == 443 else "http"
            code_p = -1
            es_html_no_asic = False
            try:
                r_probe = requests.get(f"{scheme_w}://{ip}/cgi-bin/stats.cgi", timeout=(0.8, 1.4), verify=False)
                code_p = r_probe.status_code
                www_l = str(r_probe.headers.get("WWW-Authenticate") or "").lower()
                if any(k in www_l for k in ("antminer", "bitmain", "whatsminer", "avalon", "vnish", "braiins", "luxos", "cgminer", "bmminer")):
                    return ip
                txt_l = (r_probe.text or "")[:1024].lower()
                if code_p == 200:
                    if any(k in txt_l for k in ("stats", "minertype", "miner_count", "antminer", "cgminer", "bmminer", "whatsminer", "btminer")):
                        return ip
                    if "<html" in txt_l or "<!doctype" in txt_l:
                        es_html_no_asic = True
            except Exception:
                pass

            if not es_html_no_asic:
                eps_extra = ("stats.cgi", "summary.cgi", "get_system_info.cgi", "api/v1/info") if code_p == 401 else ("summary.cgi", "get_system_info.cgi", "api/v1/info")
                for ep_w in eps_extra:
                    raw_w = peticion_http(ip, ep_w, timeout_sec=1.5)
                    if raw_w and any(k in raw_w.lower() for k in ("stats", "summary", "minertype", "miner_count", "antminer", "cgminer", "bmminer", "whatsminer", "btminer", "hr_realtime", "hashrate")):
                        return ip
        if not forzar:
            with _estado_lock:
                _cache_no_asic[ip] = time.time()
        return None

    ips_a_probar = []
    for i in range(1, 255):
        cand_ip = f"{SUBNET}.{i}"
        if cand_ip in ya_confirmados:
            continue
        if not forzar and (ahora_ts - _cache_no_asic.get(cand_ip, 0)) < 1200:
            continue
        ips_a_probar.append(cand_ip)

    with concurrent.futures.ThreadPoolExecutor(max_workers=SCAN_WORKERS) as executor:
        for idx in range(0, len(ips_a_probar), 50):
            lote = ips_a_probar[idx:idx + 50]
            for ip_res in executor.map(probar_asic, lote):
                if ip_res and ip_res not in encontradas:
                    encontradas.append(ip_res)
            if idx + 50 < len(ips_a_probar):
                time.sleep(0.025)

    print(f"Escaneo finalizado: {len(encontradas)} ASICs detectados.")
    return encontradas

def ejecutar_escaneo_fondo(forzar=False):
    global ultimo_escaneo_auto
    if not _escaneo_en_curso.acquire(blocking=False):
        return
    try:
        with _estado_lock:
            ultimo_escaneo_auto = time.time()
        print(f"[AUTO-SCAN] 🔍 Buscando ASICs en {SUBNET}.1 - {SUBNET}.254...")
        encontradas = escanear_red(forzar=forzar)
        nuevos = 0
        with _estado_lock:
            for ip_enc in encontradas:
                asics_confirmados.add(ip_enc)
                if ip_enc not in ips_conocidas:
                    ips_conocidas.append(ip_enc)
                    nuevos += 1
            total_lista = len(ips_conocidas)
        print(f"[AUTO-SCAN] ✅ Barrido finalizado. {total_lista} IPs en lista ({nuevos} nuevas).")
    except Exception as e:
        print(f"[AUTO-SCAN] Error durante el barrido: {e}")
    finally:
        _escaneo_en_curso.release()

def actualizar_config_minero_segura(ip_dest, nuevos_campos):
    conf_actual = {}
    raw_conf = peticion_http(ip_dest, "get_miner_conf.cgi", "GET", timeout_sec=5.0)
    if raw_conf:
        try:
            j_conf = json.loads(raw_conf)
            if isinstance(j_conf, dict):
                conf_actual = j_conf
        except Exception:
            pass
    conf_actual.update(nuevos_campos)
    return peticion_http(ip_dest, "set_miner_conf.cgi", "POST", conf_actual, timeout_sec=5.0)

def cambiar_modo_inteligente(ip_dest, modo):
    es_wm = _leer_cache_estatica(ip_dest).get('marca') == 'WhatsMiner'
    if es_wm:
        peticion_4028(ip_dest, "power_off" if modo == "sleep" else "power_on")
        return
    if modo == "sleep":
        if not _comando_vnish_api(ip_dest, "sleep"):
            actualizar_config_minero_segura(ip_dest, {"bitmain-work-mode": "1", "miner-mode": 1})
            peticion_4028(ip_dest, "pause")
            peticion_4028(ip_dest, "sleep")
            peticion_http(ip_dest, "sleep.cgi", "POST_EMPTY", timeout_sec=5.0)
            peticion_http(ip_dest, "sleep.cgi", "GET", timeout_sec=5.0)
    elif modo == "normal":
        if not _comando_vnish_api(ip_dest, "normal"):
            actualizar_config_minero_segura(ip_dest, {"bitmain-work-mode": "0", "miner-mode": 0})
            peticion_4028(ip_dest, "resume")
            peticion_4028(ip_dest, "wakeup")
            peticion_http(ip_dest, "resume.cgi", "POST_EMPTY", timeout_sec=5.0)
            peticion_http(ip_dest, "resume.cgi", "GET", timeout_sec=5.0)

def reportar_progreso_firmware(fw_id, ip, estado, progreso, mensaje=""):
    try:
        requests.post(
            f"{URL_NUBE.replace('/api/recibir_datos', '')}/api/firmware/progreso",
            json={
                "api_key": API_KEY,
                "firmware_id": fw_id,
                "ip": ip,
                "estado": estado,
                "progreso": progreso,
                "mensaje": mensaje
            },
            timeout=10
        )
    except Exception as e:
        print(f"[FW-OTA] Error reportando progreso: {e}")

def flash_firmware_a_minero(fw_id, checksum, api_key_fw, ip_dest):
    import tempfile
    base_url = URL_NUBE.replace('/api/recibir_datos', '')

    reportar_progreso_firmware(fw_id, ip_dest, "en_progreso", 5, "Descargando firmware...")

    try:
        r = requests.get(
            f"{base_url}/api/firmware/descargar/{fw_id}",
            headers={"api_key": api_key_fw},
            timeout=120, stream=True
        )
        if r.status_code != 200:
            reportar_progreso_firmware(fw_id, ip_dest, "error", 0, f"Error descarga: HTTP {r.status_code}")
            return
    except Exception as e:
        reportar_progreso_firmware(fw_id, ip_dest, "error", 0, f"Error descarga: {e}")
        return

    reportar_progreso_firmware(fw_id, ip_dest, "en_progreso", 30, "Verificando checksum SHA256...")

    try:
        tmp_dir = tempfile.mkdtemp(prefix="fw_ota_")
        nombre_archivo = r.headers.get('Content-Disposition', '').split('filename=')[-1].strip('"') or f"firmware_{fw_id}.tar.gz"
        ruta_fw = os.path.join(tmp_dir, nombre_archivo)
        sha256 = hashlib.sha256()
        with open(ruta_fw, 'wb') as f:
            for chunk in r.iter_content(chunk_size=65536):
                f.write(chunk)
                sha256.update(chunk)
        checksum_local = sha256.hexdigest()
        if checksum and checksum_local != checksum:
            reportar_progreso_firmware(fw_id, ip_dest, "error", 0, f"Checksum no coincide: {checksum_local[:12]}… ≠ {checksum[:12]}…")
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return
    except Exception as e:
        reportar_progreso_firmware(fw_id, ip_dest, "error", 0, f"Error guardando archivo: {e}")
        return

    reportar_progreso_firmware(fw_id, ip_dest, "en_progreso", 50, "Subiendo firmware al ASIC...")

    exito = False
    msg_final = ""

    for usr, pwd in _obtener_credenciales_copia():
        try:
            auth = HTTPDigestAuth(usr, pwd)
            with open(ruta_fw, 'rb') as fw_file:
                r_up = requests.post(
                    f"http://{ip_dest}/cgi-bin/upgrade.cgi",
                    auth=auth,
                    files={"datafile": (nombre_archivo, fw_file)},
                    headers={'Referer': f'http://{ip_dest}/'},
                    timeout=300
                )
                if r_up.status_code == 200:
                    exito = True
                    msg_final = "Firmware enviado OK vía HTTP upgrade.cgi"
                    break
        except Exception as e:
            msg_final = f"HTTP upgrade falló ({usr}): {e}"
            continue

    if not exito:
        try:
            sshpass_bin = shutil.which("sshpass")
            scp_bin = shutil.which("scp")
            ssh_bin = shutil.which("ssh")

            if sshpass_bin and scp_bin and ssh_bin:
                for usr, pwd in _obtener_credenciales_copia():
                    reportar_progreso_firmware(fw_id, ip_dest, "en_progreso", 65, f"Intentando SSH ({usr})...")
                    ret_scp = subprocess.run(
                        [sshpass_bin, "-p", pwd, scp_bin,
                         "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=15",
                         ruta_fw, f"{usr}@{ip_dest}:/tmp/{nombre_archivo}"],
                        capture_output=True, text=True, timeout=180
                    )
                    if ret_scp.returncode == 0:
                        reportar_progreso_firmware(fw_id, ip_dest, "en_progreso", 80, "Ejecutando sysupgrade...")
                        subprocess.run(
                            [sshpass_bin, "-p", pwd, ssh_bin,
                             "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=10",
                             f"{usr}@{ip_dest}",
                             f"nohup sysupgrade /tmp/{nombre_archivo} > /dev/null 2>&1 &"],
                            capture_output=True, text=True, timeout=30
                        )
                        exito = True
                        msg_final = f"Firmware enviado vía SSH+sysupgrade ({usr})"
                        break
                    else:
                        msg_final = f"SCP falló ({usr}): {ret_scp.stderr[:120]}"
            else:
                msg_final = "SSH no disponible (sshpass/scp no encontrados)"
        except subprocess.TimeoutExpired:
            msg_final = "Timeout en transferencia SSH"
        except Exception as e:
            msg_final = f"Error SSH: {e}"

    shutil.rmtree(tmp_dir, ignore_errors=True)

    if exito:
        reportar_progreso_firmware(fw_id, ip_dest, "completado", 100, msg_final)
        print(f"[FW-OTA ✅] {ip_dest}: {msg_final}")
    else:
        reportar_progreso_firmware(fw_id, ip_dest, "error", 0, msg_final)
        print(f"[FW-OTA ❌] {ip_dest}: {msg_final}")

def procesar_comandos(ordenes):
    for cmd in ordenes:
        if not isinstance(cmd, dict):
            continue
        accion = str(cmd.get('comando') or '').strip()
        ip_dest = str(cmd.get('ip') or '').strip()
        if not accion:
            continue
        es_wm = _leer_cache_estatica(ip_dest).get('marca') == 'WhatsMiner'
        print(f"--> Ejecutando orden remota [{accion}] en {ip_dest} ({'WhatsMiner' if es_wm else 'ASIC'})")

        if accion in ("scan", "scan_now"):
            threading.Thread(target=ejecutar_escaneo_fondo, kwargs={"forzar": True}, daemon=True).start()
            threading.Thread(target=recolectar_y_enviar, daemon=True).start()
        elif accion == "ping_pools":
            reporte = diagnostico_red_pools()
            destino_log = ip_dest or f"PING-{AGENT_ID}"
            try:
                requests.post(URL_LOGS, json={"api_key": API_KEY, "ip": destino_log, "log": reporte}, timeout=8)
            except Exception:
                pass
        elif accion in ("restart", "reboot"):
            if es_wm:
                peticion_4028(ip_dest, "reboot")
                peticion_4028(ip_dest, "restart_btminer")
            else:
                ok_vn = _comando_vnish_api(ip_dest, "restart")
                if not ok_vn:
                    peticion_http(ip_dest, "reboot.cgi", "GET", timeout_sec=6.0)
                    peticion_http(ip_dest, "reboot.cgi", "POST_EMPTY", timeout_sec=6.0)
                    peticion_4028(ip_dest, "restart")
                    peticion_4028(ip_dest, "reboot")
        elif accion == "reset":
            if not es_wm:
                formatear_de_fabrica(ip_dest)
            _limpiar_ip_obsoleta(ip_dest)
            def _rescan_post_reset():
                for espera in (35, 25):
                    time.sleep(espera)
                    ejecutar_escaneo_fondo()
            threading.Thread(target=_rescan_post_reset, daemon=True).start()
        elif accion == "sleep":
            cambiar_modo_inteligente(ip_dest, "sleep")
        elif accion == "normal":
            cambiar_modo_inteligente(ip_dest, "normal")
        elif accion in ("blink", "blink_on"):
            if es_wm:
                peticion_4028(ip_dest, "set_led")
            else:
                if not _comando_vnish_api(ip_dest, "blink"):
                    peticion_http(ip_dest, "blink.cgi", "POST", {"blink": "true"}, timeout_sec=4.5)
        elif accion == "blink_off":
            if es_wm:
                peticion_4028(ip_dest, "set_led")
            else:
                peticion_http(ip_dest, "blink.cgi", "POST", {"blink": "false"}, timeout_sec=4.5)
        elif accion.startswith("change_pass|"):
            partes = accion.split('|')
            if len(partes) >= 3 and not es_wm:
                old_p, new_p = partes[1], partes[2]
                payload_pwd = {"cur_pwd": old_p, "new_pwd": new_p, "confirm_pwd": new_p}
                peticion_http(ip_dest, "set_passwd.cgi", "POST", payload_pwd, timeout_sec=5.0)
                peticion_http(ip_dest, "passwd.cgi", "POST_FORM", payload_pwd, timeout_sec=5.0)
                actualizar_credenciales_http(MINER_USER, new_p)
        elif accion.startswith("profile|"):
            modo_str = accion.split('|')[1].lower()
            if es_wm:
                peticion_4028(ip_dest, "set_low_power" if "low" in modo_str else "set_normal_power")
            else:
                val_modo = "2" if "low" in modo_str else "0"
                actualizar_config_minero_segura(ip_dest, {"bitmain-work-mode": val_modo, "miner-mode": int(val_modo)})
        elif accion.startswith("set_network|"):
            partes = accion.split('|')
            if len(partes) >= 7 and not es_wm:
                host, proto, nip, mask, gw, dns = partes[1], partes[2], partes[3], partes[4], partes[5], partes[6]
                es_dhcp_mode = (proto == "1" or str(proto).lower() == "dhcp")
                _borrar_cache_estatica(ip_dest)

                if es_dhcp_mode:
                    payload_form = {
                        "_ant_conf_hostname": host, "conf_hostname": host,
                        "_ant_conf_nettype": "DHCP", "conf_nettype": "DHCP",
                        "_ant_conf_ipaddress": "", "conf_ipaddress": "",
                        "_ant_conf_netmask": "", "conf_netmask": "",
                        "_ant_conf_gateway": "", "conf_gateway": "",
                        "_ant_conf_dnsservers": "", "conf_dnsservers": ""
                    }
                    payload_json = {
                        "ipHost": host, "conf_hostname": host,
                        "ipPro": 1, "conf_nettype": "DHCP", "nettype": "DHCP",
                        "ipAddress": "", "conf_ipaddress": "",
                        "ipSub": "", "conf_netmask": "",
                        "ipGateway": "", "conf_gateway": "",
                        "ipDns": "", "conf_dnsservers": ""
                    }
                else:
                    payload_form = {
                        "_ant_conf_hostname": host, "conf_hostname": host,
                        "_ant_conf_nettype": "Static", "conf_nettype": "Static",
                        "_ant_conf_ipaddress": nip, "conf_ipaddress": nip,
                        "_ant_conf_netmask": mask, "conf_netmask": mask,
                        "_ant_conf_gateway": gw, "conf_gateway": gw,
                        "_ant_conf_dnsservers": dns, "conf_dnsservers": dns
                    }
                    payload_json = {
                        "ipHost": host, "conf_hostname": host,
                        "ipPro": 2, "conf_nettype": "Static", "nettype": "Static",
                        "ipAddress": nip, "conf_ipaddress": nip,
                        "ipSub": mask, "conf_netmask": mask,
                        "ipGateway": gw, "conf_gateway": gw,
                        "ipDns": dns, "conf_dnsservers": dns
                    }

                print(f"[RED LAN] Aplicando configuración en {ip_dest} -> Modo: {'DHCP' if es_dhcp_mode else f'Fija {nip}'}")
                res_net = peticion_http(ip_dest, "set_network_conf.cgi", "POST_FORM", payload_form, timeout_sec=5.0)
                if not res_net:
                    peticion_http(ip_dest, "set_network_conf.cgi", "POST", payload_json, timeout_sec=5.0)

                if nip and nip != ip_dest and not es_dhcp_mode:
                    _registrar_ip_activa(nip)
                    _limpiar_ip_obsoleta(ip_dest)
                    _borrar_cache_estatica(nip)
                elif es_dhcp_mode:
                    _limpiar_ip_obsoleta(ip_dest)
                    def _rescan_dhcp():
                        for espera in (18, 25):
                            time.sleep(espera)
                            ejecutar_escaneo_fondo()
                    threading.Thread(target=_rescan_dhcp, daemon=True).start()

                def _reporte_post_red():
                    time.sleep(8)
                    recolectar_y_enviar()
                threading.Thread(target=_reporte_post_red, daemon=True).start()
        elif accion.startswith("guardar_pools|"):
            partes = accion.split('|')
            if len(partes) >= 10:
                u1, w1, p1 = partes[1], partes[2], partes[3]
                u2, w2, p2 = partes[4], partes[5], partes[6]
                u3, w3, p3 = partes[7], partes[8], partes[9]
                if es_wm:
                    try: peticion_4028(ip_dest, "addpool", f"{u1},{w1},{p1}")
                    except Exception: pass
                    if u2:
                        try: peticion_4028(ip_dest, "addpool", f"{u2},{w2},{p2}")
                        except Exception: pass
                    if u3:
                        try: peticion_4028(ip_dest, "addpool", f"{u3},{w3},{p3}")
                        except Exception: pass
                else:
                    nuevas_pools = {
                        "pools": [
                            {"url": u1, "user": w1, "pass": p1},
                            {"url": u2, "user": w2, "pass": p2},
                            {"url": u3, "user": w3, "pass": p3}
                        ]
                    }
                    actualizar_config_minero_segura(ip_dest, nuevas_pools)
                    payload_form_pools = {
                        "_ant_pool1url": u1, "_ant_pool1user": w1, "_ant_pool1pw": p1,
                        "_ant_pool2url": u2, "_ant_pool2user": w2, "_ant_pool2pw": p2,
                        "_ant_pool3url": u3, "_ant_pool3user": w3, "_ant_pool3pw": p3
                    }
                    peticion_http(ip_dest, "set_miner_conf.cgi", "POST_FORM", payload_form_pools, timeout_sec=5.0)
                    peticion_http(ip_dest, "set_miner_conf.cgi", "POST", nuevas_pools, timeout_sec=5.0)
                    try: peticion_4028(ip_dest, "addpool", f"{u1},{w1},{p1}")
                    except Exception: pass
        elif accion in ["get_log", "clog", "hlog", "dlog"]:
            if not es_wm:
                endpoint = f"{accion}.cgi" if accion != "get_log" else "log.cgi"
                log_txt = peticion_http(ip_dest, endpoint, timeout_sec=5.0)
                if not log_txt and accion == "get_log":
                    log_txt = peticion_http(ip_dest, "get_kernel_log.cgi", timeout_sec=5.0)
                if log_txt:
                    try:
                        requests.post(URL_LOGS, json={"api_key": API_KEY, "ip": ip_dest, "log": log_txt}, timeout=6)
                    except Exception:
                        pass
        elif accion.startswith("flash_firmware|"):
            partes = accion.split('|')
            if len(partes) >= 4:
                fw_id_str, fw_checksum, fw_api_key = partes[1], partes[2], partes[3]
                print(f"[FW-OTA] Iniciando flash de firmware #{fw_id_str} en {ip_dest}")
                try:
                    t = threading.Thread(
                        target=flash_firmware_a_minero,
                        args=(int(fw_id_str), fw_checksum, fw_api_key, ip_dest),
                        daemon=True
                    )
                    t.start()
                except Exception as e:
                    print(f"[FW-OTA] Error lanzando thread: {e}")
                    reportar_progreso_firmware(int(fw_id_str), ip_dest, "error", 0, f"Error lanzando flash: {e}")

def recolectar_y_enviar():
    global SUBNET, ultimo_escaneo_auto, _red_firma_actual, _rtr_mac_pref_actual
    if not _ciclo_envio_lock.acquire(blocking=False):
        return
    try:
        verificar_actualizacion()

        sub_nueva = detectar_subred_automatica()
        if sub_nueva and sub_nueva != SUBNET:
            SUBNET = sub_nueva

        dev_tel = obtener_telemetria_dispositivo()
        gw_act = str(dev_tel.get("gateway") or f"{SUBNET}.1").strip()
        rtr_act = str(dev_tel.get("router_mac") or "").strip().upper()
        rtr_pref = rtr_act[:14] if len(rtr_act) >= 14 else rtr_act
        red_firma = f"{SUBNET}|{gw_act}"
        cambio_red = bool(_red_firma_actual and _red_firma_actual != red_firma)
        cambio_rtr = bool(_rtr_mac_pref_actual and rtr_pref and _rtr_mac_pref_actual != rtr_pref)
        if cambio_red or cambio_rtr:
            print("[RED] Cambio de router/sede detectado -> reiniciando caché local y reescaneando...")
            with _estado_lock:
                ips_conocidas.clear()
                asics_confirmados.clear()
                ips_nube_registradas.clear()
                fallos_consecutivos_ip.clear()
                cache_info_estatica.clear()
                _cache_no_asic.clear()
                ultimo_escaneo_auto = 0
        _red_firma_actual = red_firma
        if rtr_pref:
            _rtr_mac_pref_actual = rtr_pref

        ahora_scan = time.time()
        with _estado_lock:
            hay_fallos = any(v >= 2 for v in fallos_consecutivos_ip.values())
            intervalo_auto = 180 if (not ips_conocidas or hay_fallos) else 600
            hace_scan = (ahora_scan - ultimo_escaneo_auto > intervalo_auto)
        if hace_scan:
            threading.Thread(target=ejecutar_escaneo_fondo, daemon=True).start()

        objetivos = _obtener_objetivos_consulta()
        workers_poll = min(MAX_WORKERS, max(8, len(objetivos))) if objetivos else 8
        datos = {
            "api_key": API_KEY,
            "agent_id": AGENT_ID,
            "device": dev_tel,
            "gateway": dev_tel.get("gateway", f"{SUBNET}.1"),
            "router_mac": dev_tel.get("router_mac", ""),
            "mineros": []
        }
        geo_wifi = obtener_ubicacion_wifi()
        if geo_wifi:
            datos["lat"] = geo_wifi["lat"]
            datos["lon"] = geo_wifi["lon"]
            datos["geo_source"] = "Wi-Fi PC"

        def _extraer_todo_seguro(ip_t):
            try:
                return extraer_todo(ip_t)
            except Exception as exc_ip:
                print(f"[POLL ERROR] {ip_t}: {exc_ip}")
                return None

        respondieron = set()
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers_poll) as executor:
            for ip_obj, res in zip(objetivos, executor.map(_extraer_todo_seguro, objetivos)):
                if res:
                    respondieron.add(ip_obj)
                    _registrar_ip_activa(res['ip'])
                    print(f"[{res['ip']}] {res['modelo']} ({res['fw_tipo']}) | {res['hashrate']} {res['unidad']} | Temp: {res['temp']}°C")
                    datos["mineros"].append(res)

        for ip_obj in objetivos:
            if ip_obj not in respondieron:
                _registrar_fallo_ip(ip_obj)

        try:
            r = requests.post(URL_NUBE, json=datos, timeout=60)
            if r.status_code == 200:
                resp_json = r.json()
                actualizar_credenciales_http(resp_json.get("miner_user"), resp_json.get("miner_pass"), resp_json.get("miner_creds"))
                _sincronizar_ips_nube(resp_json.get("mineros_ips", []))
                print(f"[NUBE OK 200] {len(datos['mineros'])} ASICs actualizados en línea (Sede: {AGENT_ID}).")
                ordenes = resp_json.get("ordenes", [])
                if ordenes:
                    procesar_comandos(ordenes)
            else:
                print(f"[ERROR NUBE {r.status_code}] Respuesta: {r.text[:150]}")
        except Exception as e:
            print(f"[ERROR CONEXIÓN NUBE]: {e}")
    finally:
        _ciclo_envio_lock.release()

if __name__ == '__main__':
    print(f"Iniciando Agente Universal El Minero Gris | Sede ID: {AGENT_ID}")
    keep_awake()
    _iniciar_hilo_tunel_ws()
    ejecutar_escaneo_fondo()
    while True:
        recolectar_y_enviar()
        time.sleep(25)
