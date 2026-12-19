# Termocamino → Home Assistant

> [!WARNING]
> **Personal project, not meant for reuse as is.** This add-on is tailored to one specific setup:
> a 2-digit green 7-segment LED display on a Vulcano "Serie 3" fireplace boiler, a Freenove
> ESP32-S3-WROOM CAM, and the digit and anchor coordinates calibrated on that camera's image.
> It will not work on other displays or camera placements without changing the code and the
> calibration. It comes with no support, and updates may break it at any time.
> Feel free to read it for ideas, but don't install it expecting it to work for you.

A Home Assistant add-on repository that reads the temperature shown on a fireplace boiler's
7-segment display from an ESP32 camera snapshot and publishes it as an MQTT sensor.
The rest of this README is in Italian.

```
ESP32-CAM (ESPHome) --snapshot HTTP--> add-on "Termocamino OCR" --MQTT--> sensor.termocamino_temperatura
```

## 1. Prerequisiti in HA
- Add-on **Mosquitto broker** installato e avviato, integrazione **MQTT** configurata.
- Add-on **ESPHome Device Builder**.

## 2. Flash della telecamera
1. In ESPHome Builder: *New device* → nome `termocamino-cam`, poi sostituisci lo YAML con `esphome/termocamino-cam.yaml`.
2. Aggiungi in *Secrets* `termocamino_api_key` (32 byte base64, ESPHome te ne propone una) e `termocamino_ota_password`.
3. Primo flash via USB (cavo nella porta della Freenove → *Install* → *Plug into this computer*). Poi tutto via OTA.
4. HA scopre il dispositivo: adottalo. Avrai `camera.termocamino_cam_display`.
5. **Dai alla scheda un IP fisso** (DHCP reservation sul router) e verifica che `http://<IP>:8080/` mostri un JPEG.

Posiziona la camera frontale al display, il più vicino possibile purché le due cifre siano a fuoco
(la lente della OV2640 si mette a fuoco ruotandola). Le cifre dovrebbero occupare almeno ~60 px di altezza.

## 3. Installazione add-on
1. *Impostazioni → Componenti aggiuntivi → Store → ⋮ → Repository*, aggiungi
   `https://github.com/LPirro/ha-termocamino-ocr`.
2. Compare "Termocamino OCR" nello store: installalo (la prima build richiede qualche minuto).
3. In *Configurazione* imposta `snapshot_url` con l'IP della camera.

Gli aggiornamenti arrivano dallo store come per gli altri add-on, quando cambia `version` in `termocamino_ocr/config.yaml`.

## 4. Calibrazione

### Automatica (consigliata)
Lascia `digits` vuoto e `anchor` vuoto: all'avvio l'add-on scatta 3 foto, trova da solo le due cifre
(le prova come numero a 7 segmenti, con varie larghezze e inclinazioni) e un riquadro di riferimento
attorno al pannello. Nel registro compaiono i valori trovati:

```
calibrazione automatica riuscita: letto 34, cifre alte 23 px, stacco 108
  digits: ['345,292;356,292;352,311;341,311', '360,288;371,288;368,304;357,304']
  anchor: 309,253,509,343
```

La calibrazione viene salvata e riusata ai riavvii. Si rifà:
- con il pulsante **Ricalibra** (dispositivo *Termocamino* in HA), dopo aver spostato la camera;
- da sola, se la camera risponde ma per `auto_calibrate_after` cicli di fila non si legge niente
  (spostamento grosso, urto). Si disattiva con `auto_calibrate: false`.

Serve che il display sia acceso con **due cifre** visibili (sotto 10 °C la cifra delle decine è spenta).

### Manuale
Se metti tu `digits`/`anchor` nelle opzioni, hanno la precedenza (finché non premi *Ricalibra*).
Ogni cifra è un quadrilatero `x,y;x,y;x,y;x,y` in pixel dello snapshot:
**alto-sx; alto-dx; basso-dx; basso-sx**, che segue l'inclinazione delle cifre e include anche i segmenti spenti.

- Apri `http://<ha>:8123/local/termocamino/debug.jpg`
  (se la cartella `www` non esisteva, riavvia HA una volta). Vedi i quadrilateri in azzurro e
  7 cerchietti per cifra: **verdi = segmento letto acceso, rossi = spento**.
- Sistema le coordinate finché i cerchietti cadono al centro dei segmenti; nel log deve comparire
  `campioni=['41', '41', '41'] -> 41`.
- `refine` (default 2) prova a ogni lettura spostamenti di ±2 px e tiene la lettura più netta:
  recupera il pixel di errore che con cifre piccole basta a perdere un segmento.

### Riferimento fisso (anchor)
`anchor` = rettangolo `x0,y0,x1,y1` su qualcosa che **non cambia mai** vicino al display, ad esempio
la scritta "Serie 3" con l'angolo della cornice gialla (mai le cifre o i LED di stato, che cambiano).
Alla prima lettura dopo ogni modifica di `digits` o `anchor`, l'add-on memorizza quel pezzo di immagine;
da lì in poi lo cerca a ogni foto entro ±`anchor_search` px e sposta le cifre della stessa quantità.
Così un urto o una vite che cede di qualche pixel non rompe la lettura.

- Nel debug.jpg: rettangolo grigio = posizione originale, magenta = dove l'ha trovato, con `dx`, `dy`, `score`.
- `score` vicino a 1 = trovato bene. Sotto `anchor_min_score` (0.6) l'add-on usa l'ultimo spostamento
  buono e lo segnala nel log: succede se il riferimento è coperto o non si vede (es. al buio).
  Verifica che il riferimento si veda anche di notte, con la stanza spenta.
- Corregge solo traslazioni. Se la telecamera ruota o si allontana, va ricalibrata.
- Lascia `anchor` vuoto per disattivarlo.

## 5. Opzioni
| opzione | default | significato |
|---|---|---|
| `interval` | 30 | secondi tra una lettura e l'altra |
| `samples` | 3 | foto per lettura; vale il valore di maggioranza (il display è multiplexato) |
| `digits` | vuoto | cifre a mano; vuoto = calibrazione automatica |
| `anchor` | vuoto | riferimento fisso `x0,y0,x1,y1`; vuoto = lo trova la calibrazione automatica |
| `anchor_search` | 16 | spostamento massimo cercato, in pixel |
| `anchor_min_score` | 0.6 | sotto questo valore il riferimento è considerato non trovato |
| `refine` | 2 | rifinitura della posizione delle cifre, ±px; 0 = spenta |
| `auto_calibrate` | true | ricalibra da solo quando non legge più niente |
| `auto_calibrate_after` | 10 | cicli di fila senza lettura prima di ricalibrare |
| `mqtt_host` … `mqtt_password` | – | broker a mano, se il Supervisor non dà l'accesso a MQTT |
| `channel` | green | canale colore usato (LED verdi) |
| `threshold` | 0 | 0 = soglia automatica; altrimenti 1-255 |
| `min_value`/`max_value` | 0/99 | letture fuori range scartate |
| `max_jump` | 10 | salti più grandi vanno confermati dalla lettura successiva |
| `stale_after` | 300 | dopo N secondi senza letture valide il sensore diventa *non disponibile* |

## 6. Regolazioni camera
In `termocamino-cam.yaml`: `aec_value` (esposizione). Troppo alta → i segmenti accesi "sbavano";
troppo bassa → immagine nera. Il debug.jpg mostra la soglia: i segmenti accesi devono essere nettamente sopra.

## Allarme consigliato
Oltre a "temperatura > 80", crea un'automazione su `sensor.termocamino_temperatura` che passa a
`unavailable` per più di 10 minuti: significa che la lettura ottica non funziona.
