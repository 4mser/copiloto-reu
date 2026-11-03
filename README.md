# Copiloto de reuniones

Escucha una reunión, la transcribe en el Mac y muestra en una ventana aparte la respuesta sugerida a cada pregunta que se hace, usando el material que usted preparó.

La reunión puede correr en otro equipo (Windows, otro Mac, un teléfono): el Mac solo necesita oír el audio.

![Ventana de respuestas](docs/vista-previa.png)

## Cómo funciona

![Arquitectura](docs/arquitectura.png)

1. **Captura.** `ffmpeg` lee el micrófono a 16 kHz. Un detector de voz con piso de ruido adaptativo corta el audio en pausas de 350 ms. Si alguien habla sin parar, corta a los 7 s en el punto más silencioso.
2. **Transcripción local.** Cada trozo va a un `whisper-server` (whisper.cpp con Metal) que tiene el modelo siempre cargado. Recibe como contexto el vocabulario de la reunión y la última frase dicha, así que la jerga técnica sale bien escrita. Tarda unos 0,35 s por trozo de 7 s en un M5 Pro.
3. **Detección y respuesta.** Tras 0,7 s de silencio, o cada 6 s si nadie para de hablar, `copiloto.py` manda a Claude las frases nuevas junto con su contexto, el dossier, la conversación reciente y lo que ya se respondió.
   - **Capa rápida (Sonnet):** decide si hay una pregunta y da una respuesta corta para decir en voz alta. Si no hay nada que responder, no muestra nada.
   - **Capa estudiada (Opus):** arranca con la pregunta detectada y da una versión más sólida, con la repregunta probable ya respondida. Aparece debajo, sin mover lo que se está leyendo.
4. **Ventana.** Muestra la respuesta completa (no palabra por palabra) en letra grande, que se ajusta para caber en la ventana.

Antes de la reunión, `--preparar` hace que Opus estudie todo el material y escriba un dossier con las preguntas probables y sus respuestas. Ahí está la mayor parte de la calidad: el estudio pesado se hace antes, no durante la reunión.

Claude se llama con la CLI de Claude Code (`claude -p`), así que usa su sesión de Claude Code y no necesita API key.

## Requisitos

- macOS con Apple Silicon (en Intel funciona, pero transcribe más lento)
- [Homebrew](https://brew.sh)
- Python 3.10 o superior (solo usa la biblioteca estándar)
- [Claude Code](https://claude.com/claude-code) instalado y con la sesión iniciada
- Google Chrome (opcional, para abrir la ventana sin barras; sin Chrome se abre en el navegador por defecto)

## Instalación

```bash
git clone https://github.com/4mser/copiloto-reu.git
cd copiloto-reu
./instalar.sh            # agregue --grande para bajar también large-v3 completo (~3 GB)
```

El instalador agrega `whisper-cpp` y `ffmpeg` con Homebrew, descarga el modelo `large-v3-turbo` (~550 MB) en `modelos/`, comprueba que esté `claude` y crea `ajustes.json`.

La primera vez que lo ejecute, macOS pedirá permiso de micrófono para la Terminal. Hay que aceptarlo.

## Uso

### 1. Preparar (antes de la reunión)

Complete `contexto.md`:

- **Vocabulario:** términos, siglas, productos y nombres de personas separados por coma. Es lo que más mejora la transcripción.
- **De qué se trata:** tema, participantes y lo que usted quiere lograr.
- **Su postura**, los **datos clave** y las **preguntas probables**.

Si tiene más material (CV, notas, especificaciones), déjelo en `material/` como `.md`, `.txt` o `.csv`. Después:

```bash
python3 copiloto.py --preparar
```

Esto deja `material/_dossier.md`. Revíselo: lo que falte aparece marcado como **[FALTA]**, y conviene completarlo en `contexto.md` y volver a preparar.

### 2. Durante la reunión

```bash
python3 copiloto.py
```

Se abre una ventana de 900×560 que puede poner donde la vea sin dejar de mirar la reunión.

| Tecla | Acción |
|---|---|
| `espacio` | responder ahora lo último que se dijo |
| `←` `→` | ver respuestas anteriores (`→` hasta el final vuelve a seguir las nuevas) |
| `P` | escribir una pregunta directa a Claude |
| `T` | mostrar u ocultar la transcripción |
| `+` `−` | tamaño de letra (se recuerda) |
| `S` | pausar o reanudar el análisis |

Al terminar queda la transcripción con todas las respuestas en `sesiones/reunion-AAAAMMDD-HHMM.md`.

### 3. Prueba previa (recomendada)

Haga una prueba de 30 s con el audio real y mire cómo corta y transcribe:

```bash
python3 copiloto.py --depurar
```

También puede probar con una grabación en vez del micrófono: `--archivo grabacion.wav`.

## Cómo hacer llegar el audio

| Situación | Qué hacer |
|---|---|
| La reunión está en otro equipo con parlantes | Ponga el Mac cerca. Funciona tal cual. |
| La reunión está en otro equipo y usted usa audífonos | Entre también desde el Mac, silenciado, con la salida a [BlackHole](https://github.com/ExistentialAudio/BlackHole), y use `--mic "BlackHole 2ch"`. Ojo: aparece como un segundo participante. |
| La reunión está en este mismo Mac | Instale BlackHole (`brew install --cask blackhole-2ch`), cree en *Configuración de Audio MIDI* un «Dispositivo de salida múltiple» con sus audífonos y BlackHole, elíjalo como altavoz en Teams/Zoom y use `--mic "BlackHole 2ch"`. Si comparte pantalla, comparta solo una ventana. |

Para ver qué micrófonos hay: `ffmpeg -f avfoundation -list_devices true -i ""`.

## Parámetros

Todos se pueden pasar como flag o dejar fijos en `ajustes.json` (vea `ajustes.ejemplo.json`). Los flags mandan sobre el archivo. La lista completa sale con `python3 copiloto.py --help`.

| Parámetro | Por defecto | Para qué |
|---|---|---|
| `--nombre` | `Usuario` | a quién asesora Claude |
| `--tipo` | `Entrevista técnica en español` | descripción de la reunión para whisper |
| `--modelo` | `sonnet` | modelo de la capa rápida |
| `--modelo-profundo` | `opus` | modelo de la capa estudiada y del dossier |
| `--sin-profundo` | — | solo la capa rápida (consume menos) |
| `--pausa` | `0.7` | segundos de silencio antes de analizar |
| `--max-espera` | `6` | si hablan sin parar, analiza igual cada N s |
| `--corte-ms` | `350` | pausa mínima para cerrar un trozo de audio |
| `--min-ms` / `--max-ms` | `700` / `7000` | duración mínima y máxima de un trozo |
| `--umbral` / `--factor-voz` | `250` / `2.5` | sensibilidad del detector de voz |
| `--whisper` | `turbo` | `turbo`, `grande` o ruta a un `.bin` |
| `--beam` | `5` | beam search de whisper (más = más preciso y más lento) |
| `--mic` | `0` | índice o nombre del dispositivo de entrada |
| `--ventana` | `900x560+40+60` | tamaño y posición de la ventana |

### Ajustes según el problema

| Si pasa esto | Pruebe |
|---|---|
| Corta frases a la mitad | `--corte-ms 500` |
| Tarda en reaccionar | `--pausa 0.5 --max-espera 4` |
| Toma ruido de fondo como voz | `--factor-voz 3.5` o `--umbral 400` |
| Escribe mal los términos técnicos | agréguelos en **Vocabulario** de `contexto.md` |
| Necesita más precisión | `--whisper grande --beam 8` (≈5 veces más lento) |
| Se acerca al límite de uso de Claude | `--sin-profundo` |

## Tiempos de referencia

Medidos en un MacBook Pro M5 Pro con habla acelerada:

| Etapa | Tiempo |
|---|---|
| Transcripción de un trozo de 7 s | ~0,35 s (turbo) · ~2,8 s (grande) |
| Respuesta rápida completa | 4–6 s desde que termina la pregunta |
| Versión estudiada | 10–14 s |

## Privacidad y consumo

- El audio nunca sale del Mac. A Claude solo se envía texto: el contexto, el material y la transcripción.
- Cada respuesta llama a Claude dos veces. En una reunión larga, eso puede acercarlo a los límites de uso de su plan.
- Revise la política de su empresa antes de enviar el contenido de una reunión a un servicio externo.

## Uso responsable

Transcribir a otras personas sin avisarles puede no estar permitido según el país o el contexto. Avise a los participantes cuando corresponda, y en entrevistas o evaluaciones respete las reglas sobre el uso de asistentes.

## Estructura

```
copiloto.py            orquestador: captura, cortes, whisper, Claude, servidor web
pantalla.html          ventana de respuestas
contexto.md            plantilla del contexto de la reunión
ajustes.ejemplo.json   parámetros por defecto (copiar como ajustes.json)
instalar.sh            instalador
material/              material extra y _dossier.md (no se sube a git)
sesiones/              transcripciones guardadas (no se suben a git)
modelos/               modelos de whisper (no se suben a git)
docs/                  imágenes del README
```

## Licencia

MIT
