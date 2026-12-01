"""
SNIPER Autius — semana del 15 dic 2026. Objetivo: DOS clases DOBLES
(2 clases seguidas con el mismo profe), en días distintos.

Profes: ANTONIO DEL BARRIO (favorito) o DAVID PIZARRO. Nadie más.
Ventanas (las dos clases de la doble tienen que caer dentro):
  mar 15 -> 07:30-09:00  o  desde las 19:00
  mié 16 -> 07:30-09:00  o  desde las 19:00
  jue 17 -> 07:30-09:00
  vie 18 -> desde las 16:00

Coge las dos primeras dobles válidas que salgan (una por día), con Antonio
o con David, y se para. No cancela ni cambia nada.

Modos (variable MODE):
  dry  -> muestra qué haría ahora (no toca nada).
  live -> vigila cada POLL_SECONDS durante RUN_MINUTES y actúa.
"""
import os, time, smtplib, datetime as dt
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from zoneinfo import ZoneInfo
import requests

# ---------------- CONFIGURACIÓN ----------------
TZ = ZoneInfo("Europe/Madrid")
WEEK_FROM, WEEK_TO = "2026-12-14", "2026-12-19"

TEACHERS = ["ANTONIO DEL BARRIO", "DAVID PIZARRO"]   # 1º = favorito
TARGET = 2          # cuántas dobles quiero (cada una en un día distinto)
PREFER_FIRST = False  # False: Antonio y David valen igual, coge lo primero que salga y no cambia nada

WINDOWS = {   # fecha -> lista de (inicio_min, fin_max). Cada clase de la doble debe caber.
    "2026-12-15": [("07:30", "09:00"), ("19:00", "23:59")],
    "2026-12-16": [("07:30", "09:00"), ("19:00", "23:59")],
    "2026-12-17": [("07:30", "09:00")],
    "2026-12-18": [("16:00", "23:59")],
}

LESSON_TYPE = "class_45"
POLL_SECONDS = 1.0
RUN_MINUTES = float(os.environ.get("RUN_MINUTES") or 120)
# SAFE=True: nunca suelta la doble que tienes sin haber cogido antes la nueva.
# (Si no tienes créditos para tener las dos un instante, simplemente no cambia.)
SAFE = True
# ------------------------------------------------

BASE = "https://api.autius.com/api"
MODE = os.environ.get("MODE", "live").strip().lower()
COOKIE = os.environ["AUTIUS_COOKIE"]
GMAIL_USER = os.environ.get("GMAIL_USER")
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD")
EMAIL_TO = os.environ.get("EMAIL_TO") or GMAIL_USER

S = requests.Session()
S.headers.update({
    "Cookie": COOKIE,
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Origin": "https://app.autius.com",
    "Referer": "https://app.autius.com/",
})


def log(*a):
    print(dt.datetime.now(TZ).strftime("%H:%M:%S.%f")[:-3], *a, flush=True)


def send_email(subject, body):
    if not (GMAIL_USER and GMAIL_APP_PASSWORD):
        return
    try:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, GMAIL_USER, EMAIL_TO
        msg.set_content(body)
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(GMAIL_USER, GMAIL_APP_PASSWORD)
            smtp.send_message(msg)
    except Exception as e:
        log("Error enviando email:", e)


def hhmm(t):
    return (t or "")[:5]


def teacher(s):
    i = s.get("instructor") or {}
    return f"{i.get('firstName','')} {i.get('lastName','')}".strip()


def label(s):
    return f"{s['date']} {hhmm(s['startTime'])}-{hhmm(s['endTime'])} · {teacher(s)}"


def blabel(block):
    a, b = block
    return f"{a['date']} {hhmm(a['startTime'])}-{hhmm(b['endTime'])} (doble) · {teacher(a)}"


def fetch_slots():
    r = S.get(f"{BASE}/v1/student/lessons/calendar",
              params={"from": WEEK_FROM, "to": WEEK_TO}, timeout=5)
    if r.status_code in (401, 403):
        send_email("SNIPER Autius: sesión caducada", "Actualiza AUTIUS_COOKIE en GitHub.")
        raise SystemExit("Sesión caducada")
    r.raise_for_status()
    return r.json().get("slots", [])


EXIT_POINTS = {}


def load_exit_points():
    try:
        r = S.get(f"{BASE}/v1/student/lessons/booking-catalog", timeout=10)
        for i in r.json().get("instructors", []):
            EXIT_POINTS[i.get("displayName", "").strip().upper()] = i.get("exitPointId")
    except Exception as e:
        log("No pude cargar puntos de salida:", e)


def reserve(slot):
    url = f"{BASE}/v1/student/lessons/reserve/{slot['id']}"
    try:
        r = S.post(url, json={}, timeout=8)
        if r.status_code in (400, 422):
            ep = EXIT_POINTS.get(teacher(slot).upper()) or next(iter(EXIT_POINTS.values()), None)
            log(f"Reserva pidió datos [{r.status_code}] {r.text[:150]} -> reintento con exitPointId")
            r = S.post(url, json={"exitPointId": ep}, timeout=8)
        return r.ok, r.status_code, r.text[:200]
    except requests.RequestException as e:
        return False, 0, str(e)


def cancel(slot):
    url = f"{BASE}/v1/student/lessons/cancel/{slot['id']}"
    try:
        r = S.post(url, json={}, timeout=8)
        return r.ok, r.status_code, r.text[:200]
    except requests.RequestException as e:
        return False, 0, str(e)


# ---------------- lógica ----------------

def teacher_rank(s):
    name = teacher(s).upper()
    return next((i for i, t in enumerate(TEACHERS) if t.upper() == name), None)


def window_of(s):
    """Índice de la ventana en la que cabe la clase entera, o None."""
    if s.get("lessonTypeKey", LESSON_TYPE) != LESSON_TYPE or teacher_rank(s) is None:
        return None
    st, en = hhmm(s["startTime"]), hhmm(s["endTime"])
    for i, (smin, emax) in enumerate(WINDOWS.get(s["date"], [])):
        if st >= smin and en <= emax:
            return i
    return None


def is_pair(a, b):
    return (a["date"] == b["date"] and teacher(a) == teacher(b)
            and hhmm(a["endTime"]) == hhmm(b["startTime"])
            and window_of(a) == window_of(b) is not None)


def doubles(slots, reserved):
    pool = sorted((s for s in slots if bool(s.get("isReservedByMe")) == reserved
                   and window_of(s) is not None),
                  key=lambda s: (s["date"], s["startTime"]))
    out = []
    for a in pool:
        b = next((s for s in pool if is_pair(a, s)), None)
        if b:
            out.append((a, b))
    return out


def score(block):
    if not PREFER_FIRST:
        return 0                           # todos los profes de la lista valen igual
    return teacher_rank(block[0])          # menor es mejor: 0 = Antonio


def held_doubles(slots):
    """Mis dobles, como mucho una por día (la mejor)."""
    best = {}
    for b in doubles(slots, reserved=True):
        d = b[0]["date"]
        if d not in best or score(b) < score(best[d]):
            best[d] = b
    return sorted(best.values(), key=score)


def best_free(slots, exclude_days=()):
    c = [b for b in doubles(slots, reserved=False) if b[0]["date"] not in exclude_days]
    return min(c, key=score) if c else None


def plan(slots):
    """('book', nueva) | ('swap', vieja, nueva) | None"""
    held = held_doubles(slots)
    days = {b[0]["date"] for b in held}
    if len(held) < TARGET:
        cand = best_free(slots, exclude_days=days)
        return ("book", cand) if cand else None
    worst = max(held, key=score)
    other_days = days - {worst[0]["date"]}
    cand = best_free(slots, exclude_days=other_days)
    if cand and score(cand) < score(worst):
        return ("swap", worst, cand)
    return None


def book_block(block):
    """Reserva las dos a la vez. Si solo entra una, la suelta para no quedarse con media doble."""
    with ThreadPoolExecutor(max_workers=2) as ex:
        res = list(ex.map(reserve, block))
    if all(ok for ok, _, _ in res):
        return True, ""
    for s, (ok, _, _) in zip(block, res):
        if ok:
            cancel(s)
    errs = "; ".join(f"[{st}] {tx}" for ok, st, tx in res if not ok)
    return False, errs


def cancel_block(block):
    res = [cancel(s) for s in block]
    return all(ok for ok, _, _ in res), "; ".join(f"[{st}] {tx}" for ok, st, tx in res if not ok)


def swap(old, new):
    ok, err = book_block(new)
    if ok:
        cok, cerr = cancel_block(old)
        if cok:
            return True, f"Cambiada a {blabel(new)} (cancelada {blabel(old)})"
        return True, f"Reservada {blabel(new)} pero NO se pudo cancelar {blabel(old)} {cerr}. Cancélala a mano."
    if SAFE:
        return False, f"No pude coger {blabel(new)} {err}. Me quedo con {blabel(old)}."
    log(f"  No pude reservar antes de cancelar {err} -> pruebo cancelando primero")
    cok, cerr = cancel_block(old)
    if not cok:
        return False, f"No pude cancelar {blabel(old)} {cerr}"
    ok, err = book_block(new)
    if ok:
        return True, f"Cambiada a {blabel(new)} (cancelada {blabel(old)})"
    rok, _ = book_block(old)
    return False, (f"Falló el cambio a {blabel(new)} {err}. "
                   + ("Recuperada la doble anterior." if rok else f"¡OJO! Perdida {blabel(old)}, revisa a mano."))


# ---------------- modos ----------------

def describe(a):
    if not a:
        return "nada"
    return ("RESERVAR " + blabel(a[1])) if a[0] == "book" else f"CAMBIAR {blabel(a[1])} -> {blabel(a[2])}"


def dry():
    load_exit_points()
    slots = fetch_slots()
    held = held_doubles(slots)
    log(f"Puntos de salida: {len(EXIT_POINTS)} · slots: {len(slots)}")
    log("Tengo:", [blabel(b) for b in held] or "nada")
    log("Haría:", describe(plan(slots)))


def live():
    t0 = time.time()
    S.get(f"{BASE}/auth/get-session", timeout=10)
    load_exit_points()
    history, last_beat, next_try = [], 0, 0
    while True:
        if time.time() - t0 > RUN_MINUTES * 60:
            log(f"Pasaron {RUN_MINUTES:g} min, salgo.")
            send_email("SNIPER Autius: terminado", "Resumen:\n" + ("\n".join(history) or "Sin cambios."))
            break
        try:
            slots = fetch_slots()
            held = held_doubles(slots)

            if len(held) >= TARGET and all(score(b) == 0 for b in held):
                msg = "Dobles conseguidas: " + " | ".join(blabel(b) for b in held)
                log(msg)
                send_email("SNIPER Autius: objetivo cumplido", msg + "\n\n" + "\n".join(history))
                break

            a = plan(slots)
            if a and time.time() >= next_try:
                if a[0] == "book":
                    ok, err = book_block(a[1])
                    msg = f"Reservada {blabel(a[1])}" if ok else f"FALLO reservar {blabel(a[1])} {err}"
                else:
                    log("CAMBIO:", blabel(a[1]), "->", blabel(a[2]))
                    ok, msg = swap(a[1], a[2])
                log(msg)
                if ok:
                    history.append(msg)
                    send_email("SNIPER Autius: " + ("doble reservada" if a[0] == "book" else "cambio hecho"),
                               msg + "\n\nRevisa: https://app.autius.com/calendario")
                else:
                    next_try = time.time() + 20

            if time.time() - last_beat > 60:
                log("Vigilando… tengo:", [blabel(b) for b in held] or "nada aún")
                last_beat = time.time()
        except requests.RequestException as e:
            log("Error red:", e)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    {"dry": dry, "live": live}.get(MODE, live)()
