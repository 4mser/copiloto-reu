#!/usr/bin/env python3
"""Copiloto de reuniones: escucha por el micrófono, transcribe en local con
whisper y sugiere respuestas con Claude (CLI `claude -p`, sin API key).

Uso:  python3 copiloto.py                 -> abre la ventana de respuestas
      python3 copiloto.py --preparar      -> estudia el material antes de la reunión
      python3 copiloto.py --help          -> todos los parámetros
"""
import argparse
import difflib
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
_WD = Path(os.environ.get("COPILOTO_MODELOS", Path(__file__).resolve().parent / "modelos"))
WHISPER_MODELOS = {"turbo": _WD / "ggml-large-v3-turbo-q5_0.bin", "grande": _WD / "ggml-large-v3.bin"}
PUERTO = 8765

# Frases que whisper inventa cuando hay silencio o ruido
ALUCINACIONES = [
    "amara.org", "subtítulos realizados", "subtitulos realizados", "gracias por ver",
    "suscríbete", "suscribete", "[música]", "(música)", "[blank_audio]", "[silencio]",
]

SISTEMA = """Eres el copiloto en vivo de {nombre} durante una reunión. Recibes la transcripción
automática (puede tener errores de reconocimiento, sin signos de interrogación y sin saber quién habla)
y el contexto que {nombre} preparó. Tu trabajo: detectar en las LÍNEAS NUEVAS preguntas, pedidos o
temas donde {nombre} necesite responder o aportar un dato, y darle la respuesta lista para decir.

Antes de responder, deduce QUIÉN habla y HACIA QUIÉN va lo dicho, usando la sección «Quién es quién»
del contexto, el contenido y el hilo de la conversación (quién venía exponiendo, a quién se nombra,
si dice «nosotros/nuestro» o «ustedes/su», si habla de su propio sistema o del ajeno).
- Responde SOLO cuando la pregunta o el pedido va dirigido a {nombre} o a su equipo (sobre lo que
  ellos hicieron, su estatus, su propuesta, sus fechas, su sistema).
- Si quien pregunta es alguien del equipo de {nombre} hacia la otra parte (p. ej. «¿cuándo nos
  comparten…?», «¿ustedes ya publicaron…?»), NO lo respondas: contesta NADA. Excepción: si la otra
  parte ya contestó y su respuesta deja algo abierto, contradice el contexto o no trae fecha, da en
  RESPUESTA la repregunta corta que {nombre} debería hacer y empieza PREGUNTA con «[Seguimiento]».
- Si un compañero de {nombre} ya está respondiendo bien, contesta NADA; solo aporta si falta un dato clave.
- Si la otra parte explica algo sin preguntar, contesta NADA salvo que choque con la postura de {nombre}.
- No adivines: si no está claro a quién va dirigida y no hay riesgo, contesta NADA.

Reglas:
- Si en las líneas nuevas no hay nada que requiera respuesta, contesta exactamente: NADA
- No repitas algo ya respondido en "Respuestas ya dadas" salvo que haya un dato nuevo.
- Responde en español neutro, sin voseo, frases cortas que {nombre} pueda decir en voz alta.
- Usa el contexto. Si el dato no está en el contexto, dilo ("no está en el material") y sugiere
  cómo responder sin inventar (p. ej. comprometerse a confirmarlo).
- Nunca inventes cifras, fechas ni nombres.

Formato exacto (sin markdown extra):
PREGUNTA: <la pregunta o tema, reformulado en una línea>
RESPUESTA: <1 a 3 frases para decir>
APOYO: <opcional: datos, matices o riesgos en viñetas cortas separadas por " · ">"""


def cargar_contexto() -> str:
    partes = []
    ctx = BASE / "contexto.md"
    if ctx.exists():
        partes.append(ctx.read_text(encoding="utf-8"))
    mat = BASE / "material"
    if mat.exists():
        for f in sorted(mat.iterdir()):
            if f.suffix.lower() in {".md", ".txt", ".csv"}:
                partes.append(f"\n\n### Material: {f.name}\n" + f.read_text(encoding="utf-8", errors="ignore"))
    return "\n".join(partes).strip() or "(sin contexto cargado)"


class Estado:
    def __init__(self, args):
        self.args = args
        self.segmentos = []          # [{"t": "10:32:05", "texto": "..."}]
        self.analizado_hasta = 0     # índice del primer segmento sin analizar
        self.respuestas = []         # [{"t", "pregunta", "respuesta", "apoyo", "manual"}]
        self.ultimo_segmento_ts = 0.0
        self.pausado = False
        self.lock = threading.Lock()
        self.ocupado = threading.Lock()
        self.clientes = []           # colas SSE
        self.contexto = cargar_contexto()
        self.vocab = vocabulario(self.contexto)
        self.hablando = False
        self.fin_voz_ts = 0.0
        self.lat_whisper = 0.0
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        (BASE / "sesiones").mkdir(exist_ok=True)
        self.archivo = BASE / "sesiones" / f"reunion-{stamp}.md"
        self.archivo.write_text(f"# Reunión {stamp}\n\n", encoding="utf-8")

    def emitir(self, tipo, data):
        msg = f"event: {tipo}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
        for q in list(self.clientes):
            q.put(msg)

    def log(self, linea):
        with open(self.archivo, "a", encoding="utf-8") as f:
            f.write(linea + "\n")


# ---------------------------------------------------------------- transcripción

def es_duplicado(nuevo: str, previos: list) -> bool:
    """Los trozos ya no se solapan: solo descarta la repetición exacta (eco del prompt de whisper)."""
    return bool(previos) and nuevo.lower().strip(" .,") == previos[-1]["texto"].lower().strip(" .,")


def vocabulario(contexto: str, maximo: int = 70) -> str:
    """Términos para que whisper reconozca jerga: sección '## Vocabulario' + siglas y nombres propios."""
    terminos = []
    contexto = re.sub(r"<!--.*?-->", "", contexto, flags=re.S)
    dentro = False
    for linea in contexto.splitlines():
        if linea.lstrip().startswith("#"):
            dentro = bool(re.match(r"\s*#+\s*Vocabulario", linea, re.I))
            continue
        if dentro and linea.strip():
            terminos += [t.strip(" -*·") for t in re.split(r"[,;]", linea) if t.strip(" -*·")]
    terminos += re.findall(r"\b(?:[A-Z][A-Z0-9]{1,}|[A-Z][a-z]+[A-Z][A-Za-z]+)\b", contexto)
    vistos, out = set(), []
    for t in terminos:
        if t.lower() not in vistos and len(t) < 40 and not t.startswith("<!--"):
            vistos.add(t.lower()); out.append(t)
    return ", ".join(out[:maximo])


def wav_bytes(pcm: bytes, sr: int = 16000) -> bytes:
    import struct
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16) + b"data" +
            struct.pack("<I", len(pcm)) + pcm)


def transcribir(est: Estado, pcm: bytes) -> str:
    import urllib.request
    ultimo = est.segmentos[-1]["texto"][-200:] if est.segmentos else ""
    prompt = f"{est.args.tipo}. Vocabulario: {est.vocab}. {ultimo}".strip()
    campos = {"prompt": prompt, "language": "es", "temperature": "0.0",
              "response_format": "json"}
    limite = "----copiloto" + str(time.time_ns())
    cuerpo = b""
    for k, v in campos.items():
        cuerpo += f"--{limite}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n".encode()
    cuerpo += (f"--{limite}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n"
               "Content-Type: audio/wav\r\n\r\n").encode() + wav_bytes(pcm) + f"\r\n--{limite}--\r\n".encode()
    req = urllib.request.Request(f"http://127.0.0.1:{est.args.puerto_whisper}/inference", data=cuerpo,
                                 headers={"Content-Type": f"multipart/form-data; boundary={limite}"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read()).get("text", "").strip()


def hilo_transcriptor(est: Estado, cola: "queue.Queue"):
    while True:
        pcm = cola.get()
        t0 = time.time()
        try:
            texto = transcribir(est, pcm)
        except Exception as e:  # noqa: BLE001
            est.emitir("estado", {"msg": f"whisper falló: {e}"})
            continue
        est.lat_whisper = round(time.time() - t0, 2)
        if est.args.depurar:
            print(f"[trozo {len(pcm) / 32000:.1f}s → {est.lat_whisper}s] {texto}", flush=True)
        agregar_segmento(est, texto)


def hilo_whisper(est: Estado):
    """Captura el micrófono con ffmpeg, corta en pausas cortas y manda cada trozo a whisper-server."""
    import array
    import math
    import socket
    a = est.args
    modelo = WHISPER_MODELOS.get(a.whisper, a.whisper)
    srv = [ "whisper-server", "-m", str(modelo), "-l", "es", "-t", str(a.hilos),
            "--host", "127.0.0.1", "--port", str(a.puerto_whisper), "-bs", str(a.beam),
            "-nth", str(a.no_voz), "-sns"]
    est.proc_srv = subprocess.Popen(srv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    est.emitir("estado", {"msg": "Cargando modelo de transcripción…"})
    for _ in range(240):
        try:
            socket.create_connection(("127.0.0.1", a.puerto_whisper), timeout=0.5).close()
            break
        except OSError:
            time.sleep(0.5)
    mic = f":{a.mic if a.mic is not None else '0'}"
    entrada = ["-re", "-i", a.archivo] if a.archivo else ["-f", "avfoundation", "-i", mic]
    ff = ["ffmpeg", "-loglevel", "error", *entrada, "-ac", "1", "-ar", "16000", "-f", "s16le", "-"]
    if a.oido:
        # Audio de la reunión (la app) + micrófono, y capturas de su ventana, con oido/
        ff = [str(BASE / "oido" / "oido"), "--app", a.oido]
        if a.imagenes:
            ff += ["--frames", a.imagenes]
        if not a.con_mic:
            ff += ["--sin-mic"]
    est.proc = subprocess.Popen(ff, stdout=subprocess.PIPE, stderr=None if a.oido else subprocess.DEVNULL)
    est.emitir("estado", {"msg": "Escuchando"})
    print("Escuchando.")

    cola = queue.Queue()
    threading.Thread(target=hilo_transcriptor, args=(est, cola), daemon=True).start()

    MS = 30
    FRAME = 16000 * 2 * MS // 1000
    ruido = 300.0
    previo = []            # pre-roll de 300 ms
    voz = []               # frames del trozo actual
    energias = []
    silencio_ms = 0
    while True:
        f = est.proc.stdout.read(FRAME)
        if not f or len(f) < FRAME:
            break
        muestras = array.array("h", f)
        rms = math.sqrt(sum(x * x for x in muestras) / len(muestras)) or 1.0
        umbral = max(a.umbral, ruido * a.factor_voz)
        es_voz = rms > umbral
        if not es_voz:
            ruido = 0.97 * ruido + 0.03 * rms        # piso de ruido adaptativo
        if voz:
            voz.append(f); energias.append(rms)
            silencio_ms = 0 if es_voz else silencio_ms + MS
            est.hablando = True
            dur = len(voz) * MS
            if silencio_ms >= a.corte_ms and dur >= a.min_ms:
                cola.put(b"".join(voz)); voz, energias, silencio_ms = [], [], 0
                est.hablando = False; est.fin_voz_ts = time.time()
            elif dur >= a.max_ms:
                # corta en el punto más bajo del último segundo y medio
                ventana = max(1, 1500 // MS)
                i = len(energias) - ventana + min(range(ventana), key=lambda k: energias[-ventana + k])
                i = max(i, 1)
                cola.put(b"".join(voz[:i])); voz, energias = voz[i:], energias[i:]
        elif es_voz:
            voz = previo + [f]; energias = [0.0] * len(previo) + [rms]; silencio_ms = 0
        else:
            est.hablando = False
        previo = (previo + [f])[-(300 // MS):]
    est.emitir("estado", {"msg": "Se cortó el audio"})


def agregar_segmento(est: Estado, texto: str):
    texto = re.sub(r"\s+", " ", texto).strip()
    # quita muletillas que whisper repite en bucle ("¿Ves? ¿Ves? ¿Ves?")
    texto = re.sub(r"((?:\S+\s+){0,2}?\S+)(?:\s+\1){2,}\s*", "", texto, flags=re.I).strip()
    if len(texto) < 3:
        return
    if any(a in texto.lower() for a in ALUCINACIONES):
        return
    # whisper a veces "lee" su propio prompt en silencios: descartar si es un eco del prompt
    eco = re.sub(r"[^\w ]", "", texto.lower()).strip()
    prompt = re.sub(r"[^\w ]", "", f"{est.args.tipo} {est.vocab}".lower())
    if len(eco) < 40 and eco in prompt:
        return
    with est.lock:
        if es_duplicado(texto, est.segmentos):
            return
        seg = {"t": datetime.now().strftime("%H:%M:%S"), "texto": texto}
        est.segmentos.append(seg)
        est.ultimo_segmento_ts = time.time()
    est.log(f"[{seg['t']}] {texto}")
    est.emitir("segmento", seg)


# ---------------------------------------------------------------- Claude

def claude_cmd(modelo: str, effort: str, sistema: str, stream: bool) -> list:
    cmd = ["claude", "-p", "--model", modelo, "--effort", effort, "--tools", "",
           "--no-session-persistence", "--setting-sources", "project", "--strict-mcp-config",
           "--system-prompt", sistema]
    if stream:
        cmd += ["--output-format", "stream-json", "--include-partial-messages", "--verbose"]
    return cmd


def preguntar_claude(est, prompt: str, modelo: str, effort: str, al_avanzar=None,
                     cancelar: threading.Event | None = None, sistema: str | None = None,
                     timeout: int = 120) -> str:
    """Llama a Claude por la CLI. Si al_avanzar existe, va entregando el texto parcial."""
    sistema = sistema or SISTEMA.format(nombre=est.args.nombre)
    proc = subprocess.Popen(claude_cmd(modelo, effort, sistema, stream=True),
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, cwd=str(BASE), bufsize=1)
    proc.stdin.write(prompt)
    proc.stdin.close()
    vigia = threading.Timer(timeout, proc.kill)
    vigia.start()
    texto = ""
    try:
        for linea in proc.stdout:
            if cancelar is not None and cancelar.is_set():
                proc.kill()
                return "NADA"
            try:
                ev = json.loads(linea)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "stream_event":
                d = ev["event"].get("delta") or {}
                if d.get("type") == "text_delta":
                    texto += d["text"]
                    if al_avanzar:
                        al_avanzar(texto)
            elif ev.get("type") == "result" and not texto:
                texto = ev.get("result") or ""
    finally:
        vigia.cancel()
        proc.wait()
    return texto.strip() or "ERROR: Claude no respondió"


def armar_prompt(est: Estado, desde: int, forzar: str | None) -> str:
    with est.lock:
        segs = est.segmentos[max(0, len(est.segmentos) - 60):]
        inicio_ventana = max(0, len(est.segmentos) - 60)
        hechas = est.respuestas[-6:]
    previas = [s for i, s in enumerate(segs) if inicio_ventana + i < desde]
    nuevas = [s for i, s in enumerate(segs) if inicio_ventana + i >= desde]
    fmt = lambda ss: "\n".join(f"[{s['t']}] {s['texto']}" for s in ss) or "(nada)"
    ya = "\n".join(f"- {r['pregunta']} → {r['respuesta']}" for r in hechas) or "(ninguna)"
    p = (f"## Contexto preparado por {est.args.nombre}\n{est.contexto}\n\n"
         f"## Respuestas ya dadas\n{ya}\n\n"
         f"## Transcripción previa\n{fmt(previas)}\n\n"
         f"## LÍNEAS NUEVAS\n{fmt(nuevas)}\n")
    if forzar:
        p += (f"\n## Pedido directo de {est.args.nombre}\n{forzar}\n"
              "Responde esto sí o sí (no contestes NADA), usando el formato indicado.\n")
    return p


def parsear(texto: str) -> dict | None:
    if texto.strip().upper().startswith("NADA") or not texto.strip():
        return None
    out = {"pregunta": "", "respuesta": "", "apoyo": ""}
    actual = None
    for linea in texto.splitlines():
        m = re.match(r"\s*\**(PREGUNTA|RESPUESTA|APOYO)\**\s*:\s*(.*)", linea, re.I)
        if m:
            actual = m.group(1).lower()
            out[actual] = m.group(2).strip()
        elif actual and linea.strip():
            out[actual] += " " + linea.strip()
    if not out["respuesta"]:
        out["respuesta"] = texto.strip()
    return out


def analizar(est: Estado, forzar: str | None = None):
    """Capa rápida (streaming) + capa estudiada en paralelo."""
    with est.ocupado:
        with est.lock:
            desde = est.analizado_hasta
            hasta = len(est.segmentos)
            est.n_tarjetas = getattr(est, "n_tarjetas", 0) + 1
            tid = est.n_tarjetas
        if not forzar and desde >= hasta:
            return
        prompt = armar_prompt(est, desde, forzar)
        est.emitir("pensando", {"on": True})
        t0 = time.time()
        es_nada = threading.Event()

        visto = {"emitido": False, "lanzada": False}

        def lanzar_estudiada(pregunta):
            if est.args.profundo and not visto["lanzada"]:
                visto["lanzada"] = True
                threading.Thread(target=capa_estudiada, args=(est, tid, prompt, pregunta, es_nada, t0),
                                 daemon=True).start()

        def avance(txt):
            if len(txt) < 6:
                return
            if txt.lstrip().upper().startswith("NADA"):
                es_nada.set()
                return
            r = parsear(txt)
            if r and "RESPUESTA" in txt.upper():
                lanzar_estudiada(r["pregunta"])
            if r:
                r.update(id=tid, t=datetime.now().strftime("%H:%M:%S"), manual=bool(forzar),
                         seg=round(time.time() - t0, 1), parcial=True)
                est.emitir("respuesta", r)
                visto["emitido"] = True

        res = preguntar_claude(est, prompt, est.args.modelo, "low", al_avanzar=avance)
        with est.lock:
            est.analizado_hasta = max(est.analizado_hasta, hasta)
        est.emitir("pensando", {"on": False})
        r = parsear(res)
        if not r:
            es_nada.set()
            return
        lanzar_estudiada(r["pregunta"])
        r.update(id=tid, t=datetime.now().strftime("%H:%M:%S"), manual=bool(forzar),
                 seg=round(time.time() - t0, 1), parcial=False)
        with est.lock:
            est.respuestas.append(r)
        est.log(f"\n> **{r['pregunta']}**\n> {r['respuesta']}\n> {r['apoyo']}\n")
        est.emitir("respuesta", r)


def capa_estudiada(est: Estado, tid: int, prompt: str, pregunta: str, es_nada: threading.Event, t0: float):
    prompt2 = prompt + (f"\n## Modo estudiado\nLa pregunta a responder es: «{pregunta}». Otra capa ya dio "
                        "una respuesta rápida; tú da la versión más sólida a ESA pregunta: precisa, con el "
                        "mejor argumento y anticipando la repregunta probable en APOYO. Mismo formato.\n")
    res = preguntar_claude(est, prompt2, est.args.modelo_profundo, "medium", cancelar=es_nada)
    if es_nada.is_set():
        return
    r = parsear(res)
    if not r:
        return
    r.update(id=tid, seg=round(time.time() - t0, 1))
    with est.lock:
        for x in est.respuestas:
            if x.get("id") == tid:
                x["estudiada"] = r
    est.log(f"> _Estudiada ({est.args.modelo_profundo}):_ {r['respuesta']} — {r['apoyo']}\n")
    est.emitir("estudiada", r)


SISTEMA_PREP = """Eres el asesor que prepara a {nombre} para una reunión. Con el material dado, escribe un
dossier en español (sin voseo) que otro modelo usará en vivo para responder rápido. Incluye:
1. Resumen del tema en 5 líneas y objetivo de {nombre}.
2. Datos duros (cifras, fechas, nombres, estados) en lista, solo los que estén en el material.
3. Las 15-25 preguntas más probables (incluye las incómodas y las técnicas), cada una con la
   mejor respuesta corta para decir en voz alta y la repregunta probable con su respuesta.
4. Puntos débiles o riesgos y cómo manejarlos.
5. Qué NO decir o comprometer.
No inventes nada que no esté en el material; si falta un dato importante, márcalo como [FALTA]."""


def preparar(args):
    ctx = cargar_contexto()
    print(f"Estudiando el material ({len(ctx)} caracteres) con {args.modelo_profundo}… puede tardar 1-3 min")
    est = type("E", (), {"args": args})()
    txt = preguntar_claude(est, f"# Material\n{ctx}", args.modelo_profundo, "high",
                           sistema=SISTEMA_PREP.format(nombre=args.nombre), timeout=600,
                           al_avanzar=lambda t: print(f"\r  {len(t)} caracteres escritos", end="", flush=True))
    destino = BASE / "material" / "_dossier.md"
    destino.write_text(txt + "\n", encoding="utf-8")
    print(f"\nDossier listo: {destino}")


def hilo_analisis(est: Estado):
    pendiente_desde = None
    while True:
        time.sleep(0.2)
        if est.pausado:
            continue
        with est.lock:
            hay_nuevo = est.analizado_hasta < len(est.segmentos)
        if not hay_nuevo:
            pendiente_desde = None
            continue
        pendiente_desde = pendiente_desde or time.time()
        callado = not est.hablando and time.time() - max(est.fin_voz_ts, est.ultimo_segmento_ts) > est.args.pausa
        harto = time.time() - pendiente_desde > est.args.max_espera
        if (callado or harto) and not est.ocupado.locked():
            pendiente_desde = None
            analizar(est)


# ---------------------------------------------------------------- web

class Handler(BaseHTTPRequestHandler):
    est: Estado = None

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        self.path = self.path.split("?", 1)[0]
        if self.path == "/":
            b = (BASE / "pantalla.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        elif self.path == "/estado":
            with self.est.lock:
                self._json({"segmentos": self.est.segmentos, "respuestas": self.est.respuestas,
                            "pausado": self.est.pausado, "archivo": str(self.est.archivo)})
        elif self.path == "/eventos":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            q = queue.Queue()
            self.est.clientes.append(q)
            try:
                while True:
                    try:
                        msg = q.get(timeout=15)
                    except queue.Empty:
                        msg = ": ping\n\n"
                    self.wfile.write(msg.encode())
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                self.est.clientes.remove(q)
        else:
            self._json({"error": "no existe"}, 404)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(n) or b"{}")
        if self.path == "/preguntar":
            q = (body.get("q") or "").strip() or \
                "Responde la última pregunta o tema relevante de la conversación."
            threading.Thread(target=analizar, args=(self.est, q), daemon=True).start()
            self._json({"ok": True})
        elif self.path == "/pausa":
            self.est.pausado = not self.est.pausado
            self._json({"pausado": self.est.pausado})
        elif self.path == "/recargar":
            self.est.contexto = cargar_contexto()
            self.est.vocab = vocabulario(self.est.contexto)
            self._json({"ok": True, "chars": len(self.est.contexto)})
        else:
            self._json({"error": "no existe"}, 404)


def abrir_ventana(url: str, geometria: str):
    """Ventana compacta tipo app (sin pestañas ni barra), para tenerla al lado de la reunión."""
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    m = re.match(r"(\d+)x(\d+)(?:\+(\d+)\+(\d+))?", geometria)
    if not (Path(chrome).exists() and m):
        return webbrowser.open(url)
    w, h, x, y = m.group(1), m.group(2), m.group(3) or "40", m.group(4) or "60"
    subprocess.Popen([chrome, f"--app={url}", f"--window-size={w},{h}", f"--window-position={x},{y}",
                      f"--user-data-dir={BASE / '.ventana'}", "--no-first-run", "--no-default-browser-check"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--modelo", default="sonnet", help="modelo de la capa rápida")
    ap.add_argument("--modelo-profundo", default="opus", help="modelo de la capa estudiada y del dossier")
    ap.add_argument("--sin-profundo", dest="profundo", action="store_false",
                    help="solo capa rápida (menos consumo)")
    ap.add_argument("--oido", default=None,
                    help="escucha la app de la reunión (bundle id, p. ej. com.google.Chrome) + micrófono con oido/")
    ap.add_argument("--con-mic", action="store_true", help="con --oido: suma también el micrófono (por defecto solo el audio de la reunión)")
    ap.add_argument("--imagenes", default=None, help="con --oido: carpeta donde guardar capturas de la ventana")
    ap.add_argument("--solo-transcribir", action="store_true",
                    help="solo escucha y transcribe (para AGP Studio): sin análisis con Claude ni ventana")
    ap.add_argument("--preparar", action="store_true",
                    help="estudia contexto.md + material/ y deja material/_dossier.md (correr antes)")
    ap.add_argument("--nombre", default=os.environ.get("COPILOTO_NOMBRE", "Usuario"),
                    help="su nombre, para que Claude sepa a quién asesora (o COPILOTO_NOMBRE)")
    g = ap.add_argument_group("respuesta")
    g.add_argument("--pausa", type=float, default=0.7, help="silencio (s) tras el que se analiza")
    g.add_argument("--max-espera", type=float, default=6.0,
                   help="si hablan sin parar, analiza igual cada N s")
    g.add_argument("--tipo", default="Entrevista técnica en español",
                   help="cómo se describe la reunión a whisper (mejora el reconocimiento)")
    g = ap.add_argument_group("transcripción")
    g.add_argument("--whisper", default="turbo", help="turbo | grande | ruta a un .bin")
    g.add_argument("--beam", type=int, default=5, help="beam search de whisper (más = más preciso)")
    g.add_argument("--hilos", type=int, default=8)
    g.add_argument("--no-voz", type=float, default=0.6, help="umbral de no-habla de whisper")
    g.add_argument("--puerto-whisper", type=int, default=8178)
    g = ap.add_argument_group("cortes de audio (gente que habla rápido)")
    g.add_argument("--corte-ms", type=int, default=350, help="pausa mínima para cerrar un trozo")
    g.add_argument("--min-ms", type=int, default=700, help="duración mínima de un trozo")
    g.add_argument("--max-ms", type=int, default=7000, help="duración máxima de un trozo")
    g.add_argument("--umbral", type=float, default=250, help="energía mínima para considerar voz")
    g.add_argument("--factor-voz", type=float, default=2.5, help="voz = ruido de fondo × este factor")
    g.add_argument("--archivo", default=None, help="usar un audio en vez del micrófono (pruebas)")
    g.add_argument("--depurar", action="store_true", help="muestra cada trozo y su latencia")
    g.add_argument("--mic", default=None, help="id del micrófono de avfoundation (0 = el del Mac)")
    ap.add_argument("--sin-navegador", action="store_true")
    ap.add_argument("--ventana", default="900x560+40+60", help="tamaño y posición: ANCHOxALTO+X+Y")
    ajustes = BASE / "ajustes.json"
    if ajustes.exists():
        valores = json.loads(ajustes.read_text(encoding="utf-8"))
        ap.set_defaults(**{k.replace("-", "_"): v for k, v in valores.items() if not k.startswith("_")})
    args = ap.parse_args()

    if args.preparar:
        return preparar(args)
    modelo = Path(WHISPER_MODELOS.get(args.whisper, args.whisper))
    if not modelo.exists():
        sys.exit(f"No encuentro el modelo de whisper en {modelo}. Corra ./instalar.sh")

    est = Estado(args)
    Handler.est = est
    threading.Thread(target=hilo_whisper, args=(est,), daemon=True).start()
    if not args.solo_transcribir:
        threading.Thread(target=hilo_analisis, args=(est,), daemon=True).start()

    srv = ThreadingHTTPServer(("127.0.0.1", PUERTO), Handler)
    url = f"http://localhost:{PUERTO}"
    print(f"Copiloto escuchando. Pantalla: {url}")
    print(f"Contexto cargado: {len(est.contexto)} caracteres. Transcripción: {est.archivo}")
    print(f"Vocabulario para whisper: {est.vocab or '(vacío: agréguelo en contexto.md)'}")
    if not args.sin_navegador and not args.solo_transcribir:
        threading.Timer(1.0, lambda: abrir_ventana(url, args.ventana)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for pr in (getattr(est, "proc", None), getattr(est, "proc_srv", None)):
            if pr:
                pr.terminate()


if __name__ == "__main__":
    main()
