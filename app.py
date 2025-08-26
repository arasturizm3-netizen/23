from flask import Flask, request, jsonify
from flask_cors import CORS
import requests, os, json
from datetime import datetime, timedelta

app = Flask(__name__)
CORS(app)

# ===== CONFIG (env->fallback) =====
API_BASE   = os.getenv("API_BASE",   "https://api-coreprod-cluster6.obus.com.tr/api")
AUTH_BASIC = os.getenv("AUTH_BASIC", "Basic MTIzNDU2MHg2NTUwR21STG5QYXJ5bnVt")  # /client/getsession
API_TOKEN  = os.getenv("API_TOKEN",  "J07ybbhXwicJBiFP3LZzmce49vE4AM0jBWViUMgfiuA=")
PARTNER_ID = os.getenv("PARTNER_ID", "2006")
BRANCH_ID  = os.getenv("BRANCH_ID",  "37")
USER_ID    = os.getenv("USER_ID",    "330")
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "25"))
SESSION_TTL = int(os.getenv("SESSION_TTL_SECONDS", "600"))  # 10 dk
# ==================================

# Basit session cache
SESSION_CACHE = {
    "session_id": None,
    "device_id": None,
    "ip": None,
    "expires_at": datetime.min,
}

def _public_ip():
    try:
        return requests.get("https://api.ipify.org", timeout=5).text.strip()
    except Exception:
        return "127.0.0.1"

def _ua():
    return "Mozilla/5.0 (Windows NT 10.0; Win64; x64) GPT-API-Bridge/1.0"

def _headers_common(extra=None, ip=None):
    h = {
        "Authorization": f"Bearer {API_TOKEN}",
        "Accept": "application/json",
        "Content-Type": "application/json",
        "Partner-ID": PARTNER_ID,
        "Branch-ID": BRANCH_ID,
        "User-ID": USER_ID,
        "Accept-Language": "tr-TR,tr;q=0.9",
        "User-Agent": _ua(),
    }
    if ip:
        h["X-Forwarded-For"] = ip
        h["X-Real-IP"] = ip
    if extra:
        h.update(extra)
    return h

def _payload_kebab(start_dt, end_dt, sid, did, include_ids_in_root=False):
    p = {
        "data": {"start-date": start_dt, "end-date": end_dt},
        "device-session": {"session-id": sid, "device-id": did},
        "token": API_TOKEN,
        "date": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S"),
        "language": "tr-TR"
    }
    if include_ids_in_root:
        p.update({"partner-id": PARTNER_ID, "branch-id": BRANCH_ID, "user-id": USER_ID})
    return p

def _payload_camel(start_dt, end_dt, sid, did, include_ids_in_root=False):
    p = {
        "data": {"startDate": start_dt, "endDate": end_dt},
        "deviceSession": {"sessionId": sid, "deviceId": did},
        "token": API_TOKEN,
        "date": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S"),
        "language": "tr-TR"
    }
    if include_ids_in_root:
        p.update({"partner-id": PARTNER_ID, "branch-id": BRANCH_ID, "user-id": USER_ID})
    return p

def _safe_json(resp):
    try:
        return resp.json()
    except Exception:
        return {"success": False, "raw": resp.text}

def _extract_session_ids(j):
    """
    Olası şemalar:
    - {"data":{"session-id":"..","device-id":".."}}
    - {"data":{"device-session":{"session-id":"..","device-id":".."}}}
    - {"session-id":"..","device-id":".."}  # kök
    - CamelCase varyasyonları
    """
    if not isinstance(j, dict):
        return None, None

    sid = j.get("session-id") or j.get("sessionId")
    did = j.get("device-id") or j.get("deviceId")
    if sid and did:
        return sid, did

    data = j.get("data") or {}
    if isinstance(data, dict):
        sid = data.get("session-id") or data.get("sessionId")
        did = data.get("device-id") or data.get("deviceId")
        if sid and did:
            return sid, did

        ds = data.get("device-session") or data.get("deviceSession") or {}
        if isinstance(ds, dict):
            sid = ds.get("session-id") or ds.get("sessionId")
            did = ds.get("device-id") or ds.get("deviceId")
            if sid and did:
                return sid, did

    return None, None

def get_device_session(client_ip=None):
    """Yeni session-id ve device-id al; farklı şemaları tolere eder, ham cevabı loglar."""
    url = f"{API_BASE}/client/getsession"
    ip = client_ip or _public_ip()
    headers = {
        "Authorization": AUTH_BASIC,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Accept-Language": "tr-TR,tr;q=0.9",
        "User-Agent": _ua(),
        "X-Forwarded-For": ip,
        "X-Real-IP": ip,
    }
    payload = {
        "type": 1,
        "connection": {"ip-address": ip, "port": "5117"},
        "browser": {"name": "Chrome"}
    }
    r = requests.post(url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
    app.logger.info("GETSESSION -> ip=%s payload=%s", ip, payload)
    app.logger.info("GETSESSION <- %s %s", r.status_code, r.text)
    r.raise_for_status()

    j = _safe_json(r)
    sid, did = _extract_session_ids(j)
    if not sid or not did:
        raise RuntimeError(f"getsession boş döndü (session-id/device-id yok) | raw={j}")

    return sid, did, ip

def get_or_cached_session(client_ip=None, force_refresh=False):
    now = datetime.utcnow()
    if (not force_refresh
        and SESSION_CACHE["session_id"]
        and SESSION_CACHE["device_id"]
        and SESSION_CACHE["expires_at"] > now):
        return SESSION_CACHE["session_id"], SESSION_CACHE["device_id"], SESSION_CACHE["ip"]

    sid, did, ip = get_device_session(client_ip)
    SESSION_CACHE.update({
        "session_id": sid,
        "device_id": did,
        "ip": ip,
        "expires_at": now + timedelta(seconds=SESSION_TTL),
    })
    return sid, did, ip

def _try_ticket_request(url, headers, payload, tag):
    r = requests.post(url, headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
    safe_headers = {k: headers[k] for k in headers if k.lower() not in ("authorization",)}
    app.logger.info("%s -> headers=%s", tag, safe_headers)
    app.logger.info("%s -> payload=%s", tag, payload)
    app.logger.info("%s <- %s %s", tag, r.status_code, r.text[:2000])
    j = _safe_json(r)
    return r.status_code, j

def call_ticket_list(start_dt, end_dt, sid, did, ip_hint=None):
    """
    Çoklu deneme stratejisi:
    1) kebab (body), headers common
    2) camel (body), headers common
    3) camel + headers[Device-Session="sid|did"]
    4) camel + ayrı headers["Session-Id"], headers["Device-Id"]
    5) camel + Device-Session + root’ta ids
    6) kebab + ayrı headers + root’ta ids
    Başarılı (success True VEYA status != DeviceSessionError) ilk cevap döndürülür.
    """
    url = f"{API_BASE}/web/getjourneyticketlist"

    def ok(j):
        if not isinstance(j, dict):
            return False
        if j.get("status") and j.get("status") != "DeviceSessionError":
            return True
        if j.get("success") is True:
            return True
        if j.get("data"):
            return True
        return False

    ip = ip_hint or _public_ip()

    # 1
    h1 = _headers_common(ip=ip)
    p1 = _payload_kebab(start_dt, end_dt, sid, did, include_ids_in_root=False)
    code, j = _try_ticket_request(url, h1, p1, "TRY1 kebab+common")
    if ok(j): return code, j

    # 2
    h2 = _headers_common(ip=ip)
    p2 = _payload_camel(start_dt, end_dt, sid, did, include_ids_in_root=False)
    code, j = _try_ticket_request(url, h2, p2, "TRY2 camel+common")
    if ok(j): return code, j

    # 3
    h3 = _headers_common(extra={"Device-Session": f"{sid}|{did}"}, ip=ip)
    p3 = _payload_camel(start_dt, end_dt, sid, did, include_ids_in_root=False)
    code, j = _try_ticket_request(url, h3, p3, "TRY3 camel+Device-Session")
    if ok(j): return code, j

    # 4
    h4 = _headers_common(extra={"Session-Id": sid, "Device-Id": did}, ip=ip)
    p4 = _payload_camel(start_dt, end_dt, sid, did, include_ids_in_root=False)
    code, j = _try_ticket_request(url, h4, p4, "TRY4 camel+Session-Id_Device-Id")
    if ok(j): return code, j

    # 5
    h5 = _headers_common(extra={"Device-Session": f"{sid}|{did}"}, ip=ip)
    p5 = _payload_camel(start_dt, end_dt, sid, did, include_ids_in_root=True)
    code, j = _try_ticket_request(url, h5, p5, "TRY5 camel+Device-Session+root-ids")
    if ok(j): return code, j

    # 6
    h6 = _headers_common(extra={"Session-Id": sid, "Device-Id": did}, ip=ip)
    p6 = _payload_kebab(start_dt, end_dt, sid, did, include_ids_in_root=True)
    code, j = _try_ticket_request(url, h6, p6, "TRY6 kebab+Session-Id_Device-Id+root-ids")
    return code, j

def _run_with_fresh_session(start_dt, end_dt, client_ip=None):
    sid, did, ip = get_or_cached_session(client_ip, force_refresh=False)
    code, j = call_ticket_list(start_dt, end_dt, sid, did, ip_hint=ip)

    if isinstance(j, dict) and j.get("status") == "DeviceSessionError":
        app.logger.warning("DeviceSessionError alındı, session tazelenecek ve tekrar denenecek.")
        sid2, did2, ip2 = get_or_cached_session(client_ip, force_refresh=True)
        code, j = call_ticket_list(start_dt, end_dt, sid2, did2, ip_hint=ip2)

    return code, j

@app.get("/")
def health():
    return "✅ GPT API sunucusu çalışıyor.", 200

@app.get("/api/debug/headers")
def dbg_headers():
    client_ip = request.headers.get("X-Forwarded-For") or request.remote_addr
    return jsonify({
        "client_ip": client_ip,
        "user_agent": request.headers.get("User-Agent"),
        "all_headers": {k: v for k, v in request.headers.items()}
    })

@app.get("/api/debug/getsession")
def dbg_getsession():
    try:
        client_ip = request.args.get("ip")
        sid, did, ip = get_or_cached_session(client_ip, force_refresh=True)  # cache doldur
        return jsonify({"success": True, "session_id": sid, "device_id": did, "ip_used": ip})
    except Exception as e:
        app.logger.exception("getsession hata: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500

@app.post("/api/satis-iade-ozeti")
def satis_iade_ozeti():
    try:
        body = request.get_json(silent=True) or {}
        start_date = body.get("start_date")
        end_date   = body.get("end_date")
        if not start_date or not end_date:
            return jsonify({"success": False, "error": "start_date/end_date eksik", "received": body}), 400

        start_dt = f"{start_date}T00:00:00"
        end_dt   = f"{end_date}T23:59:59"

        client_ip = request.headers.get("X-Forwarded-For") or request.remote_addr

        code, data = _run_with_fresh_session(start_dt, end_dt, client_ip=client_ip)
        return jsonify(data), code

    except requests.HTTPError as http_err:
        app.logger.exception("HTTP hata: %s", http_err)
        try:
            resp = http_err.response
            return jsonify({"success": False, "error": "http_error", "status_code": resp.status_code, "body": resp.text}), 502
        except Exception:
            return jsonify({"success": False, "error": str(http_err)}), 502
    except Exception as e:
        app.logger.exception("Genel hata: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "8080")))
