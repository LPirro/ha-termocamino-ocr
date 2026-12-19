"""Add-on: legge il display del termocamino dalla telecamera e pubblica
la temperatura su Home Assistant via MQTT discovery."""
from __future__ import annotations

import io
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from collections import Counter

import paho.mqtt.client as mqtt
from PIL import Image

import numpy as np

from calibrate import calibrate
from sevenseg import anchor_patch, draw_debug, find_shift, read_display, read_refined, shift_quads

OPTIONS_FILE = "/data/options.json"
DEBUG_DIR = "/homeassistant/www/termocamino"
BASE = "termocamino_ocr"
AVAIL_TOPIC = f"{BASE}/availability"
STATE_TOPIC = f"{BASE}/state"
ANCHOR_REF = "/data/anchor_ref.npy"
ANCHOR_KEY = "/data/anchor_key.json"
CALIB_FILE = "/data/calibration.json"
CALIB_CMD_TOPIC = f"{BASE}/ricalibra"

log = logging.getLogger("termocamino")


def parse_quad(s: str):
    pts = [tuple(float(v) for v in p.split(",")) for p in s.replace(" ", "").split(";")]
    if len(pts) != 4 or any(len(p) != 2 for p in pts):
        raise ValueError(f"cifra non valida: {s!r} (servono 4 punti x,y separati da ;)")
    return pts


def parse_box(s: str):
    v = [float(x) for x in s.replace(" ", "").split(",")]
    if len(v) != 4 or v[2] <= v[0] or v[3] <= v[1]:
        raise ValueError(f"anchor non valido: {s!r} (serve x0,y0,x1,y1 con x1>x0, y1>y0)")
    return tuple(v)


class Aligner:
    """Compensa piccoli spostamenti della telecamera cercando un riferimento fisso.

    Il riferimento viene ritagliato dalla prima immagine dopo ogni cambio di
    configurazione (anchor o digits), cioè nella posizione in cui sono state
    calibrate le cifre, e salvato in /data per sopravvivere ai riavvii.
    """

    def __init__(self, box, digits, search: int, min_score: float):
        self.box, self.search, self.min_score = box, search, min_score
        self.key = json.dumps({"anchor": box, "digits": digits})
        self.ref = None
        self.last = (0, 0)
        self.disabled = False
        try:
            with open(ANCHOR_KEY) as f:
                if f.read() == self.key:
                    self.ref = np.load(ANCHOR_REF)
                    log.info("riferimento anchor caricato")
        except FileNotFoundError:
            pass

    def shift(self, img) -> tuple[int, int, float]:
        if self.disabled:
            return 0, 0, 1.0
        if self.ref is None:
            try:
                self.ref = anchor_patch(img, self.box)
            except ValueError as e:
                log.error("%s: correggi 'anchor' o lascialo vuoto. Proseguo senza.", e)
                self.disabled = True
                return 0, 0, 1.0
            np.save(ANCHOR_REF, self.ref)
            with open(ANCHOR_KEY, "w") as f:
                f.write(self.key)
            log.info("riferimento anchor acquisito dall'immagine attuale")
            return 0, 0, 1.0
        dx, dy, score = find_shift(img, self.ref, self.box, self.search)
        if score >= self.min_score:
            if (dx, dy) != self.last:
                log.info("telecamera spostata: dx=%d dy=%d (score %.2f)", dx, dy, score)
            self.last = (dx, dy)
            return dx, dy, score
        log.warning("anchor non trovato (score %.2f): uso l'ultimo spostamento %s", score, self.last)
        return self.last[0], self.last[1], score


def supervisor_mqtt() -> dict:
    token = os.environ.get("SUPERVISOR_TOKEN")
    req = urllib.request.Request(
        "http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {token}"}
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["data"]


def mqtt_config(opt: dict) -> dict:
    """Broker MQTT: dalle opzioni se mqtt_host è impostato, altrimenti
    chiesto al Supervisor (Mosquitto add-on)."""
    host = (opt.get("mqtt_host") or "").strip()
    if host:
        return {"host": host, "port": int(opt.get("mqtt_port") or 1883),
                "username": opt.get("mqtt_username") or "",
                "password": opt.get("mqtt_password") or ""}
    try:
        return supervisor_mqtt()
    except urllib.error.HTTPError as e:
        if e.code == 403:
            log.error("Il Supervisor nega l'accesso al servizio MQTT (403). "
                      "Di solito l'add-on installato è una versione vecchia senza "
                      "il permesso 'mqtt': aggiornalo (o ricostruiscilo). In alternativa "
                      "imposta mqtt_host, mqtt_username e mqtt_password nelle opzioni.")
        else:
            log.error("Servizio MQTT del Supervisor non disponibile (HTTP %d): "
                      "è installato e avviato l'add-on Mosquitto broker? "
                      "Oppure imposta mqtt_host nelle opzioni.", e.code)
        sys.exit(1)


def fetch(url: str) -> Image.Image:
    with urllib.request.urlopen(url, timeout=15) as r:
        img = Image.open(io.BytesIO(r.read()))
        img.load()
        return img


def make_client(cfg: dict) -> mqtt.Client:
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=BASE)
    except AttributeError:  # paho-mqtt 1.x
        client = mqtt.Client(client_id=BASE)
    if cfg.get("username"):
        client.username_pw_set(cfg["username"], cfg.get("password"))
    client.will_set(AVAIL_TOPIC, "offline", retain=True)
    # ultimo stato di disponibilità pubblicato; richiesta di ricalibrazione dal pulsante
    client.state = {"online": False, "calibrate": False}

    def on_connect(c, userdata, flags, rc, *rest):
        code = getattr(rc, "value", rc)
        if code != 0:
            log.error("MQTT: connessione rifiutata dal broker (%s). Controlla "
                      "mqtt_username e mqtt_password.", rc)
            return
        log.info("MQTT: connesso a %s:%s", cfg["host"], cfg.get("port", 1883))
        # A ogni (ri)connessione ripubblico discovery e disponibilità.
        publish_discovery(c)
        c.publish(AVAIL_TOPIC, "online" if c.state["online"] else "offline", retain=True)
        c.subscribe("homeassistant/status")
        c.subscribe(CALIB_CMD_TOPIC)

    def on_message(c, userdata, msg):
        if msg.topic == CALIB_CMD_TOPIC:
            log.info("ricalibrazione richiesta da Home Assistant")
            c.state["calibrate"] = True
            return
        # Home Assistant riavviato: gli rimando la discovery.
        if msg.topic == "homeassistant/status" and msg.payload == b"online":
            log.info("Home Assistant riavviato: ripubblico la discovery")
            publish_discovery(c)
            c.publish(AVAIL_TOPIC, "online" if c.state["online"] else "offline", retain=True)

    def on_disconnect(c, userdata, *args):
        log.warning("MQTT: disconnesso (%s), riprovo...", args[-2] if len(args) >= 2 else args)

    client.on_connect = on_connect
    client.on_message = on_message
    client.on_disconnect = on_disconnect
    client.reconnect_delay_set(min_delay=2, max_delay=60)
    try:
        client.connect(cfg["host"], int(cfg.get("port", 1883)), keepalive=60)
    except OSError as e:
        log.error("MQTT: broker %s:%s non raggiungibile: %s", cfg["host"], cfg.get("port", 1883), e)
        sys.exit(1)
    client.loop_start()
    return client


def publish_discovery(client: mqtt.Client):
    device = {
        "identifiers": [BASE],
        "name": "Termocamino",
        "manufacturer": "Vulcano",
        "model": "Serie 3 (lettura ottica)",
    }
    avail = [{"topic": AVAIL_TOPIC}]
    sensors = {
        "temperatura": {
            "name": "Temperatura",
            "device_class": "temperature",
            "state_class": "measurement",
            "unit_of_measurement": "°C",
            "value_template": "{{ value_json.temperatura }}",
            "icon": "mdi:fireplace",
        },
        "lettura_grezza": {
            "name": "Lettura grezza",
            "entity_category": "diagnostic",
            "value_template": "{{ value_json.grezza }}",
            "icon": "mdi:eye",
        },
    }
    for key, extra in sensors.items():
        payload = {
            "unique_id": f"{BASE}_{key}",
            "default_entity_id": f"sensor.termocamino_{key}",
            "state_topic": STATE_TOPIC,
            "availability": avail,
            "device": device,
            **extra,
        }
        client.publish(f"homeassistant/sensor/{BASE}/{key}/config", json.dumps(payload), retain=True)
    button = {
        "unique_id": f"{BASE}_ricalibra",
        "default_entity_id": "button.termocamino_ricalibra",
        "name": "Ricalibra",
        "command_topic": CALIB_CMD_TOPIC,
        "payload_press": "PRESS",
        "entity_category": "config",
        "icon": "mdi:crosshairs-gps",
        "device": device,
    }
    client.publish(f"homeassistant/button/{BASE}/ricalibra/config", json.dumps(button), retain=True)


def options_key(opt: dict) -> str:
    return json.dumps({"digits": opt.get("digits") or [], "anchor": opt.get("anchor") or ""})


def load_layout(opt: dict):
    """Cifre e anchor da usare: la calibrazione automatica salvata, se è stata
    fatta con queste stesse opzioni, altrimenti le opzioni. (None, None) se
    non c'è niente: serve una calibrazione."""
    try:
        with open(CALIB_FILE) as f:
            cal = json.load(f)
        if cal.get("options_key") == options_key(opt):
            log.info("uso la calibrazione automatica salvata")
            return [parse_quad(q) for q in cal["digits"]], parse_box(cal["anchor"])
    except (FileNotFoundError, ValueError, KeyError):
        pass
    digits = [parse_quad(q) for q in (opt.get("digits") or [])]
    anchor = parse_box(opt["anchor"]) if (opt.get("anchor") or "").strip() else None
    return (digits or None), anchor


def run_calibration(opt: dict, samples: int = 3):
    """Scatta qualche foto e cerca cifre e anchor. Restituisce (digits, anchor) o None."""
    imgs = []
    for i in range(samples):
        try:
            imgs.append(fetch(opt["snapshot_url"]))
        except Exception as e:
            log.warning("calibrazione: snapshot fallito: %s", e)
        if i < samples - 1:
            time.sleep(0.7)
    if not imgs:
        return None
    cal = calibrate(imgs, opt.get("channel", "green"))
    if cal is None:
        log.warning("calibrazione automatica: cifre non trovate. Il display è acceso "
                    "e inquadrato per intero, con le due cifre visibili?")
        return None
    log.info("calibrazione automatica riuscita: letto %s, cifre alte %.0f px, stacco %.0f",
             cal.text, cal.height, cal.margin)
    log.info("  digits: %s", cal.digits_option())
    log.info("  anchor: %s", cal.anchor_option())
    if cal.height < 30:
        log.warning("  le cifre sono piccole (%.0f px): avvicinando la camera la lettura "
                    "diventa più sicura", cal.height)
    with open(CALIB_FILE, "w") as f:
        json.dump({"options_key": options_key(opt), "digits": cal.digits_option(),
                   "anchor": cal.anchor_option(), "text": cal.text,
                   "time": time.strftime("%Y-%m-%d %H:%M:%S")}, f)
    return [parse_quad(q) for q in cal.digits_option()], parse_box(cal.anchor_option())


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        stream=sys.stdout)
    with open(OPTIONS_FILE) as f:
        opt = json.load(f)

    digits, anchor = load_layout(opt)
    threshold = opt.get("threshold") or None
    channel = opt.get("channel", "green")
    refine = int(opt.get("refine", 2))
    interval = int(opt.get("interval", 30))
    samples = max(1, int(opt.get("samples", 3)))
    vmin, vmax = int(opt.get("min_value", 0)), int(opt.get("max_value", 99))
    max_jump = int(opt.get("max_jump", 10))
    stale_after = int(opt.get("stale_after", 300))
    debug = bool(opt.get("debug_image", True))
    auto_cal = bool(opt.get("auto_calibrate", True))
    lost_limit = max(2, int(opt.get("auto_calibrate_after", 10)))
    lost = 0  # cicli consecutivi con foto ok ma nessuna lettura valida

    def make_aligner(digits, anchor):
        if anchor is None:
            return None
        return Aligner(anchor, digits, int(opt.get("anchor_search", 16)),
                       float(opt.get("anchor_min_score", 0.6)))

    aligner = make_aligner(digits, anchor) if digits else None
    if digits is None:
        log.info("nessuna cifra configurata: provo la calibrazione automatica")

    if debug:
        os.makedirs(DEBUG_DIR, exist_ok=True)

    client = make_client(mqtt_config(opt))

    last_value: int | None = None
    last_ok = 0.0
    pending: int | None = None  # salto grande in attesa di conferma
    online = False

    def set_online(flag: bool):
        nonlocal online
        if flag != online:
            client.state["online"] = flag
            client.publish(AVAIL_TOPIC, "online" if flag else "offline", retain=True)
            online = flag
            log.info("sensore %s", "disponibile" if flag else "NON disponibile")

    while True:
        start = time.monotonic()
        reason = None
        if client.state["calibrate"]:
            client.state["calibrate"] = False
            reason = "pulsante Ricalibra"
        elif digits is None:
            reason = "nessuna cifra configurata"
        elif auto_cal and lost >= lost_limit:
            reason = f"nessuna lettura valida da {lost} cicli"
        if reason:
            log.info("calibrazione automatica (%s)...", reason)
            lost = 0
            res = run_calibration(opt)
            if res is not None:
                digits, anchor = res
                aligner = make_aligner(digits, anchor)
        if digits is None:
            if time.monotonic() - last_ok > stale_after:
                set_online(False)
            time.sleep(max(1.0, interval - (time.monotonic() - start)))
            continue

        texts, img, reading, quads, anchor_dbg = [], None, None, digits, None
        fetched = 0
        for i in range(samples):
            try:
                img = fetch(opt["snapshot_url"])
                fetched += 1
                quads = digits
                if aligner is not None:
                    dx, dy, score = aligner.shift(img)
                    quads = shift_quads(digits, dx, dy)
                    anchor_dbg = (aligner.box, dx, dy, score)
                if refine > 0:
                    reading, quads, _, _ = read_refined(img, quads, channel, threshold, refine)
                else:
                    reading = read_display(img, quads, channel, threshold)
                texts.append(reading.text)
            except Exception as e:  # rete, telecamera offline, JPEG corrotto...
                log.warning("snapshot fallito: %s", e)
                texts.append(None)
            if i < samples - 1:
                time.sleep(0.7)

        if debug and img is not None and reading is not None:
            try:
                draw_debug(img, quads, reading, anchor_dbg).save(f"{DEBUG_DIR}/debug.jpg", quality=85)
            except Exception as e:
                log.warning("debug image: %s", e)

        # Il display è multiplexato: una foto può cogliere una cifra spenta.
        # Accetto solo una lettura che compare nella maggioranza dei campioni.
        best, count = Counter(texts).most_common(1)[0]
        value = None
        if best is not None and count > samples // 2:
            try:
                value = int(best)
            except ValueError:
                value = None
        log.info("campioni=%s -> %s", texts, value)
        if value is None and fetched == samples:
            lost += 1  # la camera risponde ma non leggo niente
        elif value is not None:
            lost = 0

        if value is not None and vmin <= value <= vmax:
            if last_value is not None and abs(value - last_value) > max_jump and pending != value:
                log.info("salto %s -> %s: attendo conferma al prossimo giro", last_value, value)
                pending = value
            else:
                pending = None
                last_value = value
                last_ok = time.monotonic()
                client.publish(STATE_TOPIC, json.dumps({"temperatura": value, "grezza": best}),
                               retain=True)
                set_online(True)
        elif value is not None:
            log.warning("valore fuori range: %s", value)

        if time.monotonic() - last_ok > stale_after:
            set_online(False)

        time.sleep(max(1.0, interval - (time.monotonic() - start)))


if __name__ == "__main__":
    main()
