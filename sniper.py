"""
SNIPER Autius — objetivo semana del 23 nov 2026 (examen martes 24).

Tengo 2 créditos libres y una clase reservada el VIERNES 20 (tarde).
Quiero una clase el LUNES 23, por orden de preferencia:
  1) TRIPLE por la tarde (desde 18:30) con ANTONIO DEL BARRIO   -> cancela el viernes 20 (da el 3er crédito)
  2) DOBLE  por la tarde (desde 18:30) con ANTONIO DEL BARRIO   -> usa los 2 créditos, mantiene el viernes
  3) DOBLE  por la mañana (07:30-09:00) con DAVID PIZARRO       -> usa los 2 créditos, mantiene el viernes

El script coge lo MEJOR que haya ya (asegura al menos una doble) y sigue vigilando RUN_MINUTES:
si cogió una opción peor y luego sale una mejor, se cambia (cancela lo que haga falta y reserva).
Solo cancela el viernes 20 cuando va a por la TRIPLE.

Modos (variable MODE):
  probe       -> prueba de reserva a un id falso (no reserva nada).
  probecancel -> prueba de cancelación a un id falso (no cancela nada).
  dry         -> muestra qué haría ahora (no toca nada).
  live        -> vigila cada POLL_SECONDS durante RUN_MINUTES y actúa.
"""
import os, time, smtplib, datetime as dt
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
from zoneinfo import ZoneInfo
import requests

# ---------------- CONFIGURACIÓN ----------------
TZ = ZoneInfo("Europe/Madrid")
WEEK_FROM, WEEK_TO = "2026-11-20", "2026-11-27"     # abarca viernes 20 y la semana del examen
MON_DATE = "2026-11-23"                              # lunes (día antes del examen)
FRI_DATE = "2026-11-20"                              # mi clase actual a sacrificar para la triple

AFT = {"smin": "18:30", "teachers": ["ANTONIO DEL BARRIO"]}            # tarde: desde 18:30, Antonio
MOR = {"smin": "07:30", "emax": "09:00", "teachers": ["DAVID PIZARRO", "ANTONIO DEL BARRIO"]}  # mañana: 07:30-09:00, David o Antonio

LESSON_TYPE = "class_45"
POLL_SECONDS = 0.3
# AGGRESSIVE=True: para mejorar a la tarde, puede cancelar la mañana que ya tengo (hueco de ~1s, riesgo mínimo).
# AGGRESSIVE=False (seguro): nunca pone en riesgo lo que ya tienes; solo mejora cuando no cuesta nada.
AGGRESSIVE = True
RUN_MINUTES = float(os.environ.get("RUN_MINUTES") or 120)   # cuánto rato vigila desde que lo lanzas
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

def fits_win(s, w):
    st, en = hhmm(s["startTime"]), hhmm(s["endTime"])
    if st < w["smin"] or ("smax" in w and st > w["smax"]) or ("emax" in w and en > w["emax"]):
        return False
    tws = w.get("teachers")
    return tws is None or teacher(s).upper() in {t.upper() for t in tws}


def is_pair(a, b):
    return (a["date"] == b["date"] and teacher(a) == teacher(b)
            and hhmm(a["endTime"]) == hhmm(b["startTime"]))


def free_block(all_slots, window, length, skip):
    """Bloque LIBRE de 'length' clases seguidas (mismo profe) en MON_DATE dentro de 'window'."""
    pool = sorted((s for s in all_slots if s["date"] == MON_DATE and not s.get("isReservedByMe")
                   and s["id"] not in skip and s.get("lessonTypeKey", LESSON_TYPE) == LESSON_TYPE
                   and fits_win(s, window)), key=lambda s: s["startTime"])
    for a in pool:
        chain = [a]
        while len(chain) < length:
            nxt = next((s for s in pool if is_pair(chain[-1], s)), None)
            if not nxt:
                break
            chain.append(nxt)
        if len(chain) >= length:
            return chain[:length]
    return []


def mine_in(all_slots, date, window=None):
    return [s for s in all_slots if s.get("isReservedByMe") and s["date"] == date
            and (window is None or fits_win(s, window))]


def adjacent_free(all_slots, held_block, window, skip):
    """Clase LIBRE justo antes o después de mi bloque (para extender doble -> triple)."""
    pool = [s for s in all_slots if s["date"] == MON_DATE and not s.get("isReservedByMe")
            and s["id"] not in skip and s.get("lessonTypeKey", LESSON_TYPE) == LESSON_TYPE
            and fits_win(s, window)]
    b = sorted(held_block, key=lambda s: s["startTime"])
    return next((s for s in pool if is_pair(b[-1], s)), None) or \
           next((s for s in pool if is_pair(s, b[0])), None)


def plan_monday(all_slots, skip=frozenset()):
    """Devuelve la acción {book:[...], cancel:[...]} a ejecutar ahora, o None. Preferencia:
    triple tarde Antonio > doble tarde Antonio > doble mañana David. Solo cancela el viernes para la triple."""
    aft = mine_in(all_slots, MON_DATE, AFT)   # mis clases de tarde (Antonio) ya reservadas
    mor = mine_in(all_slots, MON_DATE, MOR)   # mis clases de mañana (David) ya reservadas
    fri = mine_in(all_slots, FRI_DATE)        # mi clase del viernes 20

    if len(aft) >= 3:
        return None                            # ya tengo la triple: objetivo máximo cumplido

    f3 = free_block(all_slots, AFT, 3, skip)
    if f3 and (AGGRESSIVE or not (aft or mor)):   # triple de tarde libre (en modo seguro, solo si no arriesgo lo que tengo)
        return {"book": f3, "cancel": list(aft) + list(mor) + list(fri)}

    if len(aft) == 2:                          # tengo doble de tarde; intentar extender a triple
        add = adjacent_free(all_slots, aft, AFT, skip)
        if add and fri:                        # la clase contigua está libre y el viernes paga el 3er crédito
            return {"book": [add], "cancel": list(fri)}
        return None                            # no se puede mejorar ahora mismo

    f2 = free_block(all_slots, AFT, 2, skip)
    if f2 and (AGGRESSIVE or not mor):         # doble de tarde libre (en modo seguro no cancelo la mañana que tengo)
        return {"book": f2, "cancel": list(mor)}   # si tenía la mañana, la cambia; mantiene el viernes

    if len(mor) >= 2:
        return None                            # ya tengo la doble de mañana y no hay nada mejor ahora

    fm = free_block(all_slots, MOR, 2, skip)
    if fm:                                     # doble de mañana libre
        return {"book": fm, "cancel": []}

    return None


def describe(a):
    return "BOOK " + str([label(s) for s in a["book"]]) + \
           (" | CANCEL " + str([label(s) for s in a["cancel"]]) if a["cancel"] else " (sin cancelar)")


# ---------------- modos ----------------

def probe():
    ok, st, txt = reserve({"id": "00000000-0000-0000-0000-000000000000"})
    log(f"PROBE reserve -> status {st}: {txt}")


def probecancel():
    ok, st, txt = cancel({"id": "00000000-0000-0000-0000-000000000000"})
    log(f"PROBE cancel -> status {st}: {txt}")


def dry():
    load_exit_points()
    slots = fetch_slots()
    a = plan_monday(slots)
    log(f"Puntos de salida: {len(EXIT_POINTS)} · slots: {len(slots)}")
    log("Haría ahora:", describe(a) if a else "nada (todavía no hay nada válido el lunes 23)")


def do_action(a, booked_log):
    """Ejecuta una acción. Si hay que cancelar, cancela primero; si falla reservar, recupera lo cancelado."""
    book, canc = a["book"], a["cancel"]
    if canc:
        log("CAMBIO:", describe(a))
        cres = [cancel(s) for s in canc]
        for s, (ok, stt, tx) in zip(canc, cres):
            log(f"  {'cancelada' if ok else 'NO canceló'} {label(s)} [{stt}] {'' if ok else tx}")
        if not any(ok for ok, _, _ in cres):
            return False                       # no canceló nada: no sigo (reintenta luego)
    else:
        log("RESERVO:", describe(a))
    with ThreadPoolExecutor(max_workers=len(book)) as ex:
        res = list(ex.map(reserve, book))
    if all(ok for ok, _, _ in res):
        lines = [f"OK {label(s)}" for s in book]
        for l in lines:
            log("  " + l)
        booked_log += lines
        send_email("SNIPER Autius: reserva hecha",
                   "\n".join(lines) + "\n\nRevisa: https://app.autius.com/calendario")
        return True
    # falló alguna reserva
    for s, (ok, stt, tx) in zip(book, res):
        if not ok:
            log(f"  FALLO reservar {label(s)} [{stt}] {tx}")
    if canc:                                    # recuperar lo cancelado
        log("  intento recuperar lo cancelado…")
        rb = [reserve(s) for s in canc]
        ok_rb = sum(1 for ok, _, _ in rb if ok)
        send_email("SNIPER Autius: cambio falló, REVISA",
                   f"No pude completar el cambio del lunes 23. Recuperé {ok_rb}/{len(canc)} clases.\n"
                   "Revisa a mano: https://app.autius.com/calendario")
    return False


def live():
    t0 = time.time()
    S.get(f"{BASE}/auth/get-session", timeout=10)
    load_exit_points()
    booked_log, last_beat, next_try = [], 0, 0
    while True:
        if time.time() - t0 > RUN_MINUTES * 60:
            log(f"Pasaron {RUN_MINUTES:g} min, salgo.")
            send_email("SNIPER Autius: terminado", "Resumen:\n" + ("\n".join(booked_log) or "Sin cambios."))
            break
        try:
            slots = fetch_slots()
            if len(mine_in(slots, MON_DATE, AFT)) >= 3:
                log("¡Triple de tarde conseguida! Fin.")
                send_email("SNIPER Autius: TRIPLE conseguida", "\n".join(booked_log))
                break
            a = plan_monday(slots)
            if a and time.time() >= next_try:
                if not do_action(a, booked_log):
                    next_try = time.time() + 20          # tras un fallo, espera un poco
            elif time.time() - last_beat > 60:
                tengo = mine_in(slots, MON_DATE)
                log("Vigilando… lunes 23 ahora:", [label(s) for s in tengo] or "sin nada aún")
                last_beat = time.time()
        except requests.RequestException as e:
            log("Error red:", e)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    {"probe": probe, "probecancel": probecancel, "dry": dry, "live": live}.get(MODE, live)()
