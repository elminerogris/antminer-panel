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
    if not m and not es_super_admin():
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

    # Respaldo para firmwares Vnish (API v1) si los CGI stock no respondieron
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

    # Sincronizar el estado de reposo real con la BD si el equipo fue cambiado desde su IP local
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
