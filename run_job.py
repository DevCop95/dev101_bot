# run_job.py — Entry point para GitHub Actions
# Orquestador principal: recolecta → analiza → enriquece → distribuye

import os, re, time, logging, json, base64, random, requests
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4
from dotenv import load_dotenv

# Cargar variables de entorno desde .env si existe (local)
load_dotenv()

# Cliente Groq compartido con rotación de keys (importar DESPUÉS de load_dotenv
# para que las keys del .env local ya estén en el entorno).
from groq_rotation import (
    GROQ_API_KEYS, GROQ_FALLBACK_MODEL, GROQ_PRIMARY_MODEL, NVIDIA_API_KEY, groq_chat,
)

# ── Config ────────────────────────────────────────────────────────────────────
GIT_TOKEN = os.getenv("GIT_TOKEN") or os.getenv("GH_PAT") or ""

TELEGRAM_TOKEN       = os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_CHAT_ID     = os.getenv("TELEGRAM_CHAT_ID", "")
UNSPLASH_ACCESS_KEY  = os.getenv("UNSPLASH_ACCESS_KEY", "")

GITHUB_REPO            = "DevCop95/cYHBernews"
GITHUB_FILE            = "noticias.json"
GITHUB_STATE_BRANCH    = "bot-state"
GITHUB_PUBLIC_BRANCH   = "main"
MAX_HISTORIAL_NOTICIAS = 3000

# Logging setup early
logging.basicConfig(
    format='%(asctime)s - %(levelname)s - %(message)s',
    level=logging.INFO
)
logger = logging.getLogger(__name__)

# Diagnóstico de variables
logger.info("--- Diagnóstico de Configuración ---")
logger.info(f"GIT_TOKEN: {'Configurado' if GIT_TOKEN else 'FALTANTE'}")
logger.info(f"GROQ API keys: {len(GROQ_API_KEYS)} configurada(s)" if GROQ_API_KEYS else "GROQ API keys: FALTANTE")
logger.info(f"Groq models: principal={GROQ_PRIMARY_MODEL} | fallback={GROQ_FALLBACK_MODEL}")
logger.info("NVIDIA fallback: " + ("configurado" if NVIDIA_API_KEY else "sin key"))
logger.info(f"NVD_API_KEY: {'Configurado' if os.getenv('NVD_API_KEY') else 'No configurado (rate limited)'}")
logger.info(f"GREYNOISE: {'Configurado' if os.getenv('GREYNOISE_API_KEY') else 'No configurado'}")
logger.info("------------------------------------")

# ── Import modules ────────────────────────────────────────────────────────────
from sources.rss_feeds import ALL_RSS_SCRAPERS
from sources.nvd_cve import scrape_nvd_cves
from sources.exploitdb import scrape_exploitdb  # scrape_vulners_recent desactivado (API anónima descontinuada: 403)
from sources.greynoise import scrape_greynoise_trends
from sources.telegram_monitor import scrape_telegram_channels

from intelligence.ioc_extractor import extract_iocs, format_iocs_telegram
from intelligence.mitre_tagger import tag_ttps, format_ttps_telegram
from intelligence.severity_classifier import (
    classify_severity, get_severity_emoji, format_severity_telegram,
    normalize_severity, SEVERITY_CONFIG
)


# ── Helpers ───────────────────────────────────────────────────────────────────

# Espacios y guiones "de no separación" que emiten los LLM (p.ej. "zero‑day" con
# U+2011, "6 horas" con U+202F): rompen búsquedas y la tokenización del dedup.
_UNICODE_RARO = str.maketrans({"‑": "-", " ": " ", " ": " ", " ": " ", "​": ""})


def clean_markdown(text):
    return re.sub(r'\*+', '', text.translate(_UNICODE_RARO)).strip()


_COMPOUND_PREFIXES = {
    "puerta", "inyeccion", "inyección", "denegacion", "denegación",
    "escalada", "cadena", "ejecucion", "ejecución", "codigo", "código",
    "dia", "día", "zero", "suplantacion", "suplantación",
}

_TRAILING_STOP = {
    # Preposiciones y artículos en español
    "de", "del", "en", "con", "por", "para", "y", "o", "e", "u", "a", "al", "la", "el", "los", "las",
    "un", "una", "unos", "unas", "tras", "sobre", "ante", "bajo", "desde", "hacia", "hasta", "sin",
    "contra", "mediante", "entre", "segun", "según",
    # Pronombres y determinantes
    "su", "sus", "este", "esta", "estos", "estas", "ese", "esa", "esos", "esas", "le", "les", "se",
    # Conjunciones y relativos
    "que", "pero", "sino", "como", "cuando", "donde", "cual", "cuales", "cuyo", "cuya", "cuyos", "cuyas", "ni",
    # Verbos auxiliares o conectores que dejan la idea inconclusa
    "permite", "permiten", "usando", "logra", "logran", "afecta", "afectan", "deja", "dejan",
    # Inglés
    "the", "in", "on", "at", "to", "for", "with", "by", "of", "and", "or", "a", "an", "is", "are",
    "from", "into", "as", "that", "which", "who", "using", "allows", "allowing"
}

# Verbos/conectores que nunca cierran un titular: se quitan siempre.
_EXTRA_DANGLING = {
    "robar", "generan", "desplegar", "roban", "afectan", "permiten", "mediante", "traves", "través",
}
# Sustantivos que SÍ pueden cerrar un titular válido ("...nuevos ataques", "...su código")
# y solo delatan un corte cuando el texto fue truncado de verdad.
_DANGLING_SI_TRUNCADO = _COMPOUND_PREFIXES | {
    "ampliacion", "ampliación", "ataques", "herramientas", "robo", "principal",
}

# Títulos históricos que habían quedado amputados y se restauran con su redacción completa
_REFINED_HISTORICAL_TITLES = {
    2822: "CEO de Crypto acusa a Corea del Norte de robar $387 M en Bitget y activa fondo de protección",
    2820: "Vulnerabilidades críticas en el panel de administración de Microweber permiten carga arbitraria de archivos",
    2818: "Lunex Stealer explota controlador AMD para desactivar monitoreo de seguridad y evadir EDR",
    2800: "Vulnerabilidad pre-autenticación SQLi en Roundcube Webmail (CVE-2026-48842) es explotada activamente",
    2790: "ThreatsDay revela envenenamiento de búsquedas AI y fuga de repositorios por herramientas de IA",
    2787: "Tres amenazas del verano de 2026: agentes IA, ransomware y ataques a supply chain",
    2745: "Más de un tercio de empresas industriales sitúan el riesgo cibernético como su principal amenaza",
}


def _palabra_colgante(word, truncado):
    w = word.lower().strip(" ,;:-—.?!\"'“”«»()")
    return (w in _TRAILING_STOP or w in _EXTRA_DANGLING
            or (truncado and w in _DANGLING_SI_TRUNCADO))


def clean_title(text, truncado=False):
    """Limpia un título eliminando comillas exteriores, puntos suspensivos (...) y colas cortadas.

    Con `truncado=True` (el texto venía cortado, p.ej. terminaba en '...') también
    quita sustantivos que suelen quedar a medias ("puerta", "código", "ataques").
    """
    if not text:
        return ""
    text = clean_markdown(text).strip()
    # Eliminar comillas envolventes añadidas por LLMs
    text = re.sub(r'^[“"\'«]+|[”"\'»]+$', '', text).strip()
    # Eliminar puntos suspensivos y signos de puntuación finales
    text = re.sub(r'[\s.…:;,-]+$', '', text).strip()

    words = text.split()
    while words and _palabra_colgante(words[-1], truncado):
        words.pop()

    if words:
        return " ".join(words).rstrip(" ,;:-—.")
    return text


def smart_truncate_title(text, max_len=115, add_ellipsis=False):
    """Trunca el título respetando los límites de palabra y sin terminar en conectores ni términos cortados.

    - Por defecto NUNCA agrega puntos suspensivos (...): los titulares de prensa para
      web y mensajería deben ser oraciones completas y cerradas, sin cortes con '...'.
    - Permite una tolerancia suave si el texto excede ligeramente max_len para no amputar una última palabra clave.
    - Si se corta, evita terminar en preposiciones, artículos, conjunciones o términos compuestos a medias (ej. 'puerta').
    - Agrega puntos suspensivos (...) ÚNICAMENTE si add_ellipsis=True fue solicitado de forma explícita.
    """
    if not text:
        return ""
    text = clean_title(text)
    if len(text) <= max_len:
        return text

    # Si excede ligeramente (hasta 8 caracteres) y termina limpiamente, preferir conservarlo completo
    if len(text) <= max_len + 8 and not any(text.lower().endswith(" " + s) for s in _TRAILING_STOP):
        return text

    ellipsis = "..." if add_ellipsis else ""
    target_len = max(20, max_len - len(ellipsis))
    truncated = text[:target_len].rstrip()

    if " " in truncated:
        candidate = truncated.rsplit(" ", 1)[0].rstrip(" ,;:-—.")
        words = candidate.split()

        # Limpiar palabras finales que sean conectores, prefijos compuestos o términos incompletos
        while words and _palabra_colgante(words[-1], truncado=True):
            words.pop()

        if words:
            return " ".join(words).rstrip(" ,;:-—.") + ellipsis

    return truncated + ellipsis


def is_offtopic_candidate(title, content=""):
    """Pre-filtro rápido para descartar entradas claramente no técnicas sin gastar llamadas a la IA."""
    lower_title = (title or "").lower()
    lower_content = (content or "").lower()
    if "friday squid blogging" in lower_title:
        return True
    if "stormcast" in lower_title and ("podcast" in lower_title or "podcast" in lower_content or "isc.sans.edu/podcastdetail" in lower_content):
        return True
    return False


def parse_news_response(response):
    """Parsea la respuesta de resumen sin inventar contenido faltante.

    El modelo puede devolver solo el campo TÍTULO si alcanza el límite de
    salida. Nunca debemos reutilizar ese título como resumen: la noticia debe
    descartarse y quedar disponible para un siguiente run.
    """
    response = (response or "").strip()
    if not response:
        return None, None

    first_line_raw = next((line.strip() for line in response.splitlines() if line.strip()), "")
    first_line_clean = re.sub(r'^[#>\-\s:.,;!*`"\'«»“”]+', '', clean_markdown(first_line_raw)).strip()
    if re.match(r"^RECHAZAR\b", first_line_clean, re.IGNORECASE):
        return "RECHAZAR", None

    titulo_ai = ""
    resumen_parts = []
    saw_label = False
    in_titulo = False
    in_resumen = False

    for raw_line in response.splitlines():
        # Quitar markdown ANTES de buscar la etiqueta: "**TÍTULO:** X" (típico del
        # fallback Llama) no se detectaba y se publicaba "TÍTULO: X" como titular.
        line = re.sub(r'^[#>\-\s]+', '', clean_markdown(raw_line)).strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("TÍTULO:") or upper.startswith("TITULO:"):
            saw_label = True
            raw_title = line.split(":", 1)[1].strip()
            if raw_title:
                titulo_ai = smart_truncate_title(raw_title, max_len=115, add_ellipsis=False)
                in_titulo = False
            else:
                in_titulo = True
            in_resumen = False
        elif upper.startswith("RESUMEN:"):
            saw_label = True
            in_titulo = False
            in_resumen = True
            value = line.split(":", 1)[1].strip()
            if value:
                resumen_parts.append(value)
        elif upper.startswith("SECTOR:"):
            saw_label = True
            in_titulo = False
            in_resumen = False
        elif in_titulo:
            titulo_ai = smart_truncate_title(line, max_len=115, add_ellipsis=False)
            in_titulo = False
        elif in_resumen:
            resumen_parts.append(line)

    resumen_ai = " ".join(resumen_parts).strip()
    if titulo_ai and resumen_ai and titulo_ai.casefold() != resumen_ai.casefold():
        return smart_truncate_title(titulo_ai, max_len=115, add_ellipsis=False), resumen_ai

    # Si hubo etiquetas pero falta un campo, la respuesta está incompleta.
    if saw_label:
        logger.warning("Respuesta IA incompleta: faltan TÍTULO o RESUMEN válidos")
        return None, None

    # Compatibilidad con el formato antiguo de dos líneas, pero nunca con una
    # sola línea: una línea no contiene suficiente información para publicar.
    lines = [clean_markdown(line.strip()) for line in response.splitlines() if line.strip()]
    if len(lines) >= 2:
        return smart_truncate_title(lines[0], max_len=115, add_ellipsis=False), " ".join(lines[1:]).strip()

    logger.warning("Respuesta IA sin formato publicable: solo contiene una línea")
    return None, None

def interleave_by_source(items):
    """
    Agrupa los items por su fuente ('source') e intercala sus resultados
    en formato Round-Robin para maximizar la diversidad de medios en cada ejecución.
    """
    from collections import defaultdict, deque
    by_source = defaultdict(deque)
    for item in items:
        by_source[item['source']].append(item)
    
    interleaved = []
    # Seguir intercalando hasta que todos los deques estén vacíos
    while by_source:
        to_remove = []
        for source, queue in list(by_source.items()):
            if queue:
                interleaved.append(queue.popleft())
            if not queue:
                to_remove.append(source)
        for source in to_remove:
            del by_source[source]
            
    return interleaved


def aplazar_ultimo_medio(items, ultimo_medio):
    """Mueve al final el medio del último envío, sin descartarlo.

    La regla anti-repetición solo debe cambiar el orden de prueba. Si se
    descarta el medio antes de saber si los demás candidatos son relevantes,
    un run puede terminar vacío aunque tenga una noticia válida.
    """
    if not ultimo_medio:
        return items
    alternos = [i for i in items if medio_de_fuente(i.get("source", "")) != ultimo_medio]
    repetidos = [i for i in items if medio_de_fuente(i.get("source", "")) == ultimo_medio]
    return alternos + repetidos if alternos and repetidos else items

# ── GitHub ────────────────────────────────────────────────────────────────────

def ensure_state_branch():
    """Bootstrap the delivery ledger from main once, preserving legacy delivery states."""
    if not GIT_TOKEN.strip():
        raise RuntimeError("GIT_TOKEN no configurado")
    headers = {"Authorization": f"Bearer {GIT_TOKEN.strip()}",
               "Accept": "application/vnd.github+json"}
    root = f"https://api.github.com/repos/{GITHUB_REPO}/git"
    state_url = f"{root}/ref/heads/{GITHUB_STATE_BRANCH}"
    try:
        current = requests.get(state_url, headers=headers, timeout=15)
        if current.status_code == 200:
            return
        if current.status_code != 404:
            current.raise_for_status()
        main = requests.get(f"{root}/ref/heads/{GITHUB_PUBLIC_BRANCH}", headers=headers, timeout=15)
        main.raise_for_status()
        payload = {"ref": f"refs/heads/{GITHUB_STATE_BRANCH}", "sha": main.json()["object"]["sha"]}
        try:
            created = requests.post(f"{root}/refs", headers=headers, json=payload, timeout=15)
            created.raise_for_status()
            return
        except requests.RequestException:
            # Another initializer or a lost response may have created it already.
            existing = requests.get(state_url, headers=headers, timeout=15)
            existing.raise_for_status()
    except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
        logger.error("No se pudo inicializar la rama de entregas (%s)", type(exc).__name__)
        raise RuntimeError("No se pudo inicializar bot-state; no se enviaran noticias") from None


def get_github_file(branch=GITHUB_STATE_BRANCH):
    """Lee noticias.json de GitHub con reintentos.

    Contrato (importante para la deduplicación):
      - Devuelve (list, sha)  → lectura correcta (la lista puede estar vacía).
      - Devuelve ([], None)   → el archivo no existe todavía (404, primer run legítimo).
      - Devuelve (None, None) → FALLO real (sin token / 401 / red / JSON corrupto).
                                El llamador DEBE abortar: tratarlo como "vacío"
                                republicaría todo el historial.
    """
    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_FILE}"
    token = GIT_TOKEN.strip()

    if not token:
        logger.error("GIT_TOKEN no configurado: no se puede leer noticias.json")
        return None, None

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.v3+json"
    }

    GITHUB_MAX_RETRIES = 3
    last_error = None
    for attempt in range(1, GITHUB_MAX_RETRIES + 1):
        try:
            r = requests.get(url, params={"ref": branch}, headers=headers, timeout=15)

            if r.status_code == 401:
                logger.error(f"Error 401: El token no es válido o no tiene permisos para {GITHUB_REPO}")
                return None, None  # error de auth: no tiene sentido reintentar
            elif r.status_code == 404:
                # A missing branch or inaccessible repository is not an empty file.
                repo = requests.get(
                    f"https://api.github.com/repos/{GITHUB_REPO}/git/ref/heads/{branch}",
                    headers=headers, timeout=15,
                )
                repo.raise_for_status()
                logger.info(f"Archivo {GITHUB_FILE} no encontrado. Se creará uno nuevo.")
                return [], None

            r.raise_for_status()
            data = r.json()
            content = data.get("content", "")
            if not content:
                # Archivos >1MB: la contents API devuelve content vacío (encoding
                # "none") aunque el archivo exista. Pedir el raw aparte — tratarlo
                # como vacío republicaría todo y SOBREESCRIBIRÍA el historial.
                if data.get("size", 0) > 0:
                    raw_r = requests.get(
                        f"https://api.github.com/repos/{GITHUB_REPO}/git/blobs/{data['sha']}",
                        headers={**headers, "Accept": "application/vnd.github.raw+json"},
                        timeout=30,
                    )
                    raw_r.raise_for_status()
                    raw = raw_r.content.decode("utf-8").strip()
                else:
                    raw = ""
            else:
                raw = base64.b64decode("".join(content.split()), validate=True).decode("utf-8").strip()
            noticias = json.loads(raw) if raw else []
            if not isinstance(noticias, list) or any(not isinstance(n, dict) for n in noticias):
                raise ValueError("El historial debe ser una lista de objetos")
            for n in noticias:
                delivery = n.get("telegram")
                if delivery is not None and (
                    not isinstance(delivery, dict)
                    or delivery.get("status") not in {"pending", "sending", "sent", "failed", "uncertain"}
                    or not isinstance(delivery.get("attempts", 0), int)
                    or delivery.get("attempts", 0) < 0
                    or (delivery.get("status") != "sent" and not isinstance(delivery.get("text"), str))
                ):
                    raise ValueError("Estado de entrega invalido")
            if not isinstance(data.get("sha"), str) or not data["sha"]:
                raise ValueError("GitHub no devolvio SHA")
            return noticias, data["sha"]
        except Exception as e:
            last_error = type(e).__name__
            wait = 2 ** attempt  # 2s, 4s, 8s
            logger.warning("GitHub lectura intento %s/%s fallo (%s)", attempt, GITHUB_MAX_RETRIES, last_error)
            if attempt < GITHUB_MAX_RETRIES:
                time.sleep(wait)

    logger.error(f"Error leyendo noticias.json en GitHub tras {GITHUB_MAX_RETRIES} intentos: {last_error}")
    return None, None

_TRACKING_QUERY_PARAMS = {
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid",
    "ref", "ref_src", "ref_url", "spm", "_hsenc", "_hsmi", "mkt_tok",
}

def normalizar_url(url):
    """Normaliza URLs para deduplicación (sin alterar el enlace publicado).

    Unifica http/https, quita www., fragmentos (#...), barra final y parámetros
    de tracking (utm_*, fbclid, etc.) para que variantes de un mismo artículo
    no burlen `published_links`.
    """
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw.startswith(("http://", "https://")):
        return raw
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    host = (parts.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return raw
    try:
        port = parts.port
    except ValueError:
        return raw
    netloc = f"{host}:{port}" if port and port not in (80, 443) else host
    path = re.sub(r'/+', '/', parts.path or "").rstrip("/")
    query_pairs = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_QUERY_PARAMS
    ]
    query = urlencode(sorted(query_pairs))
    return urlunsplit(("https", netloc, path, query, ""))

def calcular_similitud(texto1, texto2):
    if not texto1 or not texto2:
        return 0.0

    # Sin acentos y sin jerga genérica de seguridad ("vulnerabilidad", "permite",
    # "remota"...): con el coeficiente de solape, esas palabras bastaban para que
    # dos noticias distintas superaran el umbral.
    ignorar = _PALABRAS_GENERICAS | _JERGA_VULN
    palabras1 = set(re.findall(r'\b\w+\b', _norm_dedup(texto1))) - ignorar
    palabras2 = set(re.findall(r'\b\w+\b', _norm_dedup(texto2))) - ignorar

    if not palabras1 or not palabras2:
        return 0.0

    interseccion = palabras1.intersection(palabras2)
    jaccard = len(interseccion) / len(palabras1.union(palabras2))
    # Piso de 6 en el denominador de overlap: evita que textos muy cortos den
    # >= 0.50 por compartir 1-2 palabras sueltas.
    overlap = len(interseccion) / max(min(len(palabras1), len(palabras2)), 6)

    return max(jaccard, overlap)

def clave_contenido(titulo_original, contenido=""):
    """Genera una clave de deduplicación estable a partir del contenido ORIGINAL
    (antes del resumen IA, que es no determinista).

    La clave combina:
      - los CVE-IDs del título (o del cuerpo si hay pocos y el título no los cita), o
      - el título original normalizado sin acentos, emojis ni puntuación.

    Así, la misma historia desde fuentes/URLs distintas colapsa a la misma clave
    sin contaminarse con CVEs históricos citados como contexto en el cuerpo.
    """
    titulo_original = titulo_original or ""
    contenido = contenido or ""
    cves_titulo = sorted(_cves_de(titulo_original))
    if cves_titulo:
        return "cve:" + ",".join(cves_titulo)

    cves_cuerpo = sorted(_cves_de(contenido))
    if 1 <= len(cves_cuerpo) <= 3:
        return "cve:" + ",".join(cves_cuerpo)

    # Normalizar título sin acentos: solo letras/números/espacios, colapsar espacios
    norm = re.sub(r'[^a-z0-9 ]', ' ', _norm_dedup(titulo_original))
    norm = re.sub(r'\s+', ' ', norm).strip()
    # Si el titular es un banner muy corto ("🚨 BREAKING 🚨"), ampliar con el inicio del cuerpo
    if (len(norm.split()) < 3 or len(norm) < 15) and contenido:
        extra = re.sub(r'[^a-z0-9 ]', ' ', _norm_dedup(contenido[:140]))
        norm = re.sub(r'\s+', ' ', f"{norm} {extra}").strip()[:95].strip()
    if len(norm.split()) < 2 or len(norm) < 10:
        return ""
    return "txt:" + norm

# Agrupación por MEDIO (no por source): varios canales de Telegram cuentan como
# un solo medio "Telegram" para que no acaparen todos los slots del run.
MEDIO_CAPS = {
    "Telegram": 2,
    "Exploit-DB": 2,
    "NVD (NIST)": 2,
    "GreyNoise": 1,
    "Vulners": 2,
}
MEDIO_CAP_DEFAULT = 1  # cada outlet RSS individual: máximo 1 por run para máxima diversidad

# ── Diversidad dinámica por ejecución (run) ─────────────────────────────────────
# El cap absoluto de arriba no basta: los runs reales publican ~5 noticias (no 10),
# así que 3 Telegram sobre 5 = 60% aunque el cap "parezca" razonable. Estos límites
# son PROPORCIONALES al tamaño real del run:
#   - Ningún medio supera MEDIO_MAX_SHARE de lo publicado en el run.
#   - El conjunto "underground" (Telegram + Exploit-DB) no supera UNDERGROUND_MAX_SHARE,
#     lo que reserva implícitamente el resto de slots para prensa/RSS mainstream
#     (cuota mínima mainstream).
# El FLOOR garantiza que en runs muy pequeños siempre entre al menos 1 (evita bloqueo).
UNDERGROUND_MEDIOS = {"Telegram", "Exploit-DB"}
MEDIO_MAX_SHARE = 0.40        # un medio individual <= 40% del run real
UNDERGROUND_MAX_SHARE = 0.50  # TG + Exploit-DB juntos <= 50% del run real
DIVERSIDAD_FLOOR = 1          # siempre permitir al menos 1 por (grupo de) medio

def medio_de_fuente(source):
    """Mapea un 'source' a su 'medio' para aplicar cuotas de diversidad."""
    if source.startswith("TG:"):
        return "Telegram"
    # Limpiar el sufijo de fallback "(Fallback)" que añade scrape_rss2json
    return source.replace(" (Fallback)", "").strip()

def cap_para_medio(medio):
    return MEDIO_CAPS.get(medio, MEDIO_CAP_DEFAULT)

def _cap_dinamico(share, count):
    """Máximo permitido para un (grupo de) medio si añadimos un item más.

    Se proyecta sobre (count+1) = tamaño del run tras incluir este item, de modo
    que el ratio resultante no supere `share`. El FLOOR evita bloquear runs pequeños.
    """
    return max(DIVERSIDAD_FLOOR, round(share * (count + 1)))

def pasa_diversidad(medio, medio_counts, count, ultimo_medio="", otros_medios_disponibles=False):
    """Decide si un item de `medio` puede publicarse sin romper la diversidad.

    `count` es el nº de noticias ya publicadas en este run. Devuelve (ok, motivo).
    """
    actual = medio_counts.get(medio, 0)
    # 0) Anti-repetición consecutiva con el último publicado en el historial.
    if count == 0 and actual == 0 and ultimo_medio and medio == ultimo_medio and otros_medios_disponibles:
        return False, f"anti-repetición consecutiva (último publicado en historial: {ultimo_medio})"
    # 1) Cap absoluto por medio.
    if actual >= cap_para_medio(medio):
        return False, f"cap absoluto del medio ({cap_para_medio(medio)})"
    # 2) Cap dinámico proporcional por medio.
    if actual + 1 > _cap_dinamico(MEDIO_MAX_SHARE, count):
        return False, f"cuota dinámica del medio (<= {int(MEDIO_MAX_SHARE*100)}% del run)"
    # 3) Cuota del grupo "underground" (reserva slots para mainstream).
    if medio in UNDERGROUND_MEDIOS:
        ug = sum(v for m, v in medio_counts.items() if m in UNDERGROUND_MEDIOS)
        if ug + 1 > _cap_dinamico(UNDERGROUND_MAX_SHARE, count):
            return False, f"cuota underground (<= {int(UNDERGROUND_MAX_SHARE*100)}% del run)"
    return True, ""

VENTANA_SIMILITUD = 400
MAX_DIAS_MISMA_HISTORIA = 30

def _cves_de_noticia(n):
    """Extrae los CVE principales asociados a una noticia publicada.

    Prioriza los mencionados en título/resumen; si la IA omitió el identificador
    al redactar en español, recurre a `dedup_key` (`cve:...`) o a `iocs['cve']`
    (solo cuando hay pocos CVEs para no arrastrar listas de contexto).
    """
    cves = _cves_de(f"{n.get('titulo', '')} {n.get('resumen', '')}")
    if cves:
        return cves
    dk = n.get("dedup_key", "")
    if isinstance(dk, str) and dk.startswith("cve:"):
        cves_dk = _cves_de(dk)
        if cves_dk:
            return cves_dk
    ioc_cves = (n.get("iocs") or {}).get("cve") or []
    if isinstance(ioc_cves, list) and 1 <= len(ioc_cves) <= 3:
        return _cves_de(" ".join(str(c) for c in ioc_cves))
    return set()

def _cves_recientes(noticias):
    """CVEs mencionados en la ventana que revisa es_noticia_similar."""
    return set().union(*(_cves_de_noticia(n) for n in noticias[:VENTANA_SIMILITUD]))

def es_noticia_similar(titulo_nuevo, resumen_nuevo, noticias_existentes, umbral=0.35,
                       source_nuevo="", cves_extra=None):
    texto_nuevo = f"{titulo_nuevo} {resumen_nuevo}"
    cves_nuevo = _cves_de(texto_nuevo)
    if cves_extra:
        cves_nuevo |= _cves_de(" ".join(str(c) for c in cves_extra))
    propios_nuevo = _nombres_propios(texto_nuevo)
    candidata = {
        "titulo": titulo_nuevo,
        "resumen": resumen_nuevo,
        "fuente": source_nuevo,
        "dedup_key": ("cve:" + ",".join(sorted(cves_nuevo))) if cves_nuevo else "",
    }
    rasgos_candidata = _rasgos_dedup(candidata)
    ventana = noticias_existentes[:VENTANA_SIMILITUD]
    # Frecuencia documental sobre todo el historial disponible para medir rareza real.
    df_propios = _df_nombres_propios(noticias_existentes)
    for noticia in ventana:
        texto_existente = f"{noticia.get('titulo', '')} {noticia.get('resumen', '')}"
        cves_existente = _cves_de_noticia(noticia)
        # VETO de CVE: si ambas tienen CVE(s) y son DISJUNTOS, son vulnerabilidades
        # DISTINTAS → nunca es la misma noticia (aunque el resumen IA sea calcado,
        # p.ej. "Vulnerabilidad SQL en X permite..."). Evita matar CVEs nuevos.
        if cves_nuevo and cves_existente and not (cves_nuevo & cves_existente):
            continue
        # Chequeo 1: similitud por palabras
        similitud = calcular_similitud(texto_nuevo, texto_existente)
        if similitud >= umbral:
            return True, noticia.get('titulo', '')
        # Chequeo 2: mismo CVE = siempre duplicado
        if cves_nuevo and (cves_nuevo & cves_existente):
            return True, noticia.get('titulo', '')
        # Chequeo 3: mismos productos/actores específicos (nombres propios) + solape de
        # contexto (aplica tanto con CVE como sin CVE; exige al menos una entidad no genérica).
        propios_comunes = propios_nuevo & _nombres_propios(texto_existente)
        if (len(propios_comunes) >= 2
                and (propios_comunes - _VENDORS_FRECUENTES)
                and similitud >= 0.25):
            return True, noticia.get('titulo', '')
        # Chequeo 4: duplicado estructural de titular o misma historia desde otra fuente
        # (incluyendo canales distintos de Telegram) por nombres propios raros.
        if _son_duplicadas_rasgos(rasgos_candidata, _rasgos_dedup(noticia), df=df_propios):
            return True, noticia.get('titulo', '')
    return False, ""

# ── Deduplicación retroactiva de alta confianza ───────────────────────────────
# Limpia duplicados que ya se colaron en noticias.json (misma historia desde
# URLs/fuentes distintas con títulos reformulados por la IA, p.ej. SmartLoader).
# Conserva la noticia MÁS RECIENTE y elimina las más antiguas.

_STOPWORDS_DEDUP = {
    "el", "la", "los", "las", "un", "una", "unos", "unas", "y", "o", "de", "en",
    "a", "que", "por", "para", "con", "del", "al", "se", "es", "su", "como", "sobre", "le",
}
# Palabras NO distintivas: comunes en titulares de seguridad/IA. Una entidad
# distintiva es un token de 4+ letras que NO está aquí (nombre de producto,
# malware, vendor, etc.). Sirve para no fusionar historias distintas que solo
# comparten una palabra genérica.
_PALABRAS_GENERICAS = _STOPWORDS_DEDUP | {
    "vulnerabilidad", "vulnerabilidades", "ataque", "ataques", "malware", "ransomware",
    "campana", "codigo", "exploit", "exploits", "nuevo", "nueva", "nuevos", "nuevas",
    "alerta", "alertas", "amenaza", "amenazas", "seguridad", "ciberseguridad", "ciberataque",
    "hacker", "hackers", "grupo", "critico", "critica", "critical", "brecha", "brechas",
    "datos", "fuga", "filtracion", "leak", "robo", "robos", "zero", "day", "parche",
    "parches", "actualizacion", "error", "fallo", "fallos", "riesgo", "urgente",
    "detectado", "descubierto", "analisis", "informe", "transforma", "evita", "usan",
    "usa", "utiliza", "utilizan", "despliega", "lanza", "lanzan", "sufre", "expone",
    "exposicion", "phishing", "spyware", "troyano", "backdoor", "botnet", "firewall",
    "firewalls", "server", "servidor", "software", "hardware", "sistema", "sistemas",
    "aplicacion", "app", "apps", "millones", "miles", "pese", "contra", "mediante",
    "traves", "cadena", "suministro", "operacion",
}
# Jerga de boletines de vulnerabilidades: aparece en casi todo aviso de CVE. Solo
# para la similitud por palabras (es_noticia_similar); fuera de _PALABRAS_GENERICAS
# para no alterar las entidades del dedup retroactivo ("MacOS" vs "macOS explotada").
_JERGA_VULN = {
    "vulnerabilidades", "criticas", "criticos", "permite", "permiten", "remota", "remoto",
    "ejecucion", "ejecutar", "atacante", "atacantes", "explota", "explotan", "explotada",
    "explotadas", "explotado", "explotados", "activa", "activamente", "afecta", "afectan",
    "privilegios", "escalada", "autenticacion", "acceso", "control", "total", "version",
    "versiones", "usuarios", "corrige", "corrigen", "advierte", "plugin", "inyeccion",
    "arbitrario", "arbitraria", "autenticado", "fallas", "zero-day",
}

def _norm_dedup(texto):
    """minúsculas + sin acentos (para comparar entidades de forma estable)."""
    mapa = {"á": "a", "é": "e", "í": "i", "ó": "o", "ú": "u", "ñ": "n"}
    return re.sub(r"[áéíóúñ]", lambda m: mapa[m.group()], texto.translate(_UNICODE_RARO).lower())

def _tokens_dedup(texto):
    return set(re.findall(r'\b\w+\b', _norm_dedup(texto))) - _STOPWORDS_DEDUP

def _entidades_distintivas(titulo):
    """Tokens de 4+ letras que NO son palabras genéricas (nombres propios/productos)."""
    return {w for w in _tokens_dedup(titulo) if len(w) >= 4 and w not in _PALABRAS_GENERICAS}

def _cves_de(texto):
    # translate: "CVE‑2022‑27666" con U+2011 no casaba y el veto de CVE fallaba.
    return set(re.findall(r'cve-\d{4}-\d+', texto.translate(_UNICODE_RARO).lower()))

# ── Dedup por NOMBRES PROPIOS raros (misma historia desde medios distintos) ─────
# El caso que ni la clave de contenido (títulos distintos), ni el CVE (campañas
# sin CVE), ni el Jaccard de títulos atrapaban: la MISMA historia cubierta por
# varios medios con titulares reformulados (FortiBleed, Mistic, WhatsApp/VBScript,
# Operación Endgame, Huione, npm-PostCSS...). La señal limpia es un NOMBRE PROPIO
# (mayúscula/CamelCase/ALLCAPS) RARO en el corpus: 'fortibleed' aparece en pocos
# artículos; 'cisa'/'vulnerabilidad' en decenas.
_NOMBRES_PROPIOS_STOP = {
    "una", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve", "diez",
    "este", "esta", "estos", "estas", "ese", "esa", "para", "como", "desde", "tras", "segun",
    "con", "por", "sin", "cuando", "aunque", "ademas", "varios", "varias", "nueva",
    "nuevo", "nuevos", "nuevas", "agencia", "ahora", "estados", "unidos", "reino", "unido",
    "norte", "sur", "oeste", "central", "research", "multiples", "gran", "mas", "menos",
    "todo", "toda", "todos", "todas", "otro", "otra", "otros", "otras", "cada", "solo",
    "hasta", "entre", "ante", "bajo", "durante",
    # palabras comunes de inicio de oración en español
    "investigadores", "expertos", "analistas", "clientes", "empresas", "organizaciones",
    "autoridades", "gobierno", "gobiernos", "hospital", "hospitales", "banco", "bancos",
    "descubren", "detectan", "alertan", "advierten", "revelan", "publican", "corrigen",
    "parchean", "comprometen", "filtran", "roban", "falla",
    # genéricos y siglas de seguridad/protocolos que van en mayúsculas pero no son entidades únicas
    "seguridad", "vulnerabilidad", "vulnerabilidades", "ataque", "ataques", "alerta",
    "urgente", "campana", "campa", "infraestructura", "cibernetica", "ciberseguridad",
    "exploit", "malware", "cve", "rce", "xss", "sqli", "sql", "ssrf", "csrf", "ddos", "dos",
    "apt", "kev", "poc", "ioc", "iocs", "edr", "xdr", "siem", "soc", "mfa", "2fa", "vpn",
    "waf", "cti", "ttp", "ttps", "api", "apis", "url", "dns", "bgp", "tls", "ssl", "ssh",
    "smb", "rdp", "ftp", "tcp", "udp", "http", "https", "jwt", "xml", "json", "html", "pdf",
    "apk", "exe", "dll", "sdk", "cli", "cpu", "gpu", "tpu", "usb", "iot", "llm", "llms",
    "agi", "rag", "cisa", "nist", "mitre", "incibe", "cert", "cvss", "usa", "eeuu", "ue",
}
# Vendors, plataformas y países paraguas muy frecuentes: nunca bastan por sí solos
# como nombre propio "raro" aunque el corpus en memoria sea pequeño.
_VENDORS_FRECUENTES = {
    "microsoft", "windows", "google", "android", "chrome", "apple", "macos", "iphone", "ios",
    "linux", "ubuntu", "debian", "redhat", "cisco", "fortinet", "openai", "chatgpt",
    "anthropic", "claude", "gemini", "nvidia", "meta", "amazon", "aws", "cloudflare",
    "github", "gitlab", "wordpress", "apache", "oracle", "vmware", "citrix", "ivanti",
    "juniper", "adobe", "samsung", "intel", "amd", "ibm", "sap", "docker", "kubernetes",
    "python", "rust", "telegram", "whatsapp", "rusia", "china", "iran", "corea", "europa",
    "espana", "fbi", "nsa", "europol",
}
# Un nombre propio se considera "raro" (distintivo) si aparece en <= este nº de
# noticias del corpus. Por encima es un término recurrente (vendor común, CISA...).
DF_PROPIO_RARO = 6
DF_PROPIO_ULTRARARO = 2  # casi único de la historia → señal muy fuerte

def _nombres_propios(texto):
    """Tokens en mayúscula/CamelCase/ALLCAPS (nombres propios) normalizados."""
    out = set()
    for m in re.finditer(r'[A-Za-zÁÉÍÓÚÑáéíóúñ][A-Za-zÁÉÍÓÚÑáéíóúñ0-9+]{2,}', texto):
        w = m.group()
        # Tokens de 3 letras solo si tienen 2+ mayúsculas (SAP, AMD, IBM, iOS...);
        # evita capturar palabras iniciales cortas ("Una", "Los", "Red", "Ver").
        if len(w) == 3:
            es_propio = bool(re.search(r'[A-ZÁÉÍÓÚÑ]{2}', w))
        else:
            es_propio = bool(re.search(r'[a-záéíóúñ][A-ZÁÉÍÓÚÑ]|[A-ZÁÉÍÓÚÑ]{2}', w) or w[0].isupper())
        if es_propio:
            nw = _norm_dedup(w)
            if (nw not in _NOMBRES_PROPIOS_STOP
                    and nw not in _PALABRAS_GENERICAS
                    and nw not in _JERGA_VULN):
                out.add(nw)
    return out

def _df_nombres_propios(noticias):
    """Frecuencia documental de cada nombre propio sobre el corpus dado."""
    df = {}
    for n in noticias:
        for w in _nombres_propios(f"{n.get('titulo','')}. {n.get('resumen','')}"):
            df[w] = df.get(w, 0) + 1
    return df

def _fuente_dedup(source):
    """Fuente individual para dedup: unifica '(Fallback)', pero mantiene separados
    los distintos canales de Telegram ('TG: vx-underground' != 'TG: CVE Notify')."""
    if not source:
        return None
    return source.replace(" (Fallback)", "").strip() or None

def _parse_fecha_iso(fecha):
    if not fecha or not isinstance(fecha, str):
        return None
    try:
        return datetime.fromisoformat(fecha.replace("Z", "+00:00"))
    except ValueError:
        return None

def _rasgos_dedup(n):
    """Rasgos de una noticia para el dedup, calculados UNA vez por noticia."""
    titulo, resumen = n.get("titulo", ""), n.get("resumen", "")
    return {
        "cves": _cves_de_noticia(n),
        "tok_titulo": _tokens_dedup(titulo),
        "entidades": _entidades_distintivas(titulo),
        "propios": _nombres_propios(f"{titulo}. {resumen}"),
        "tok_contenido": _tokens_dedup(f"{titulo} {resumen}"),
        "medio": _fuente_dedup(n.get("fuente")),
        "fecha_dt": _parse_fecha_iso(n.get("fecha")),
    }

def _jaccard(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0

def _misma_historia_rasgos(r1, r2, df):
    if r1["medio"] and r2["medio"] and r1["medio"] == r2["medio"]:
        return False
    if r1["fecha_dt"] and r2["fecha_dt"]:
        if abs((r1["fecha_dt"] - r2["fecha_dt"]).total_seconds()) > MAX_DIAS_MISMA_HISTORIA * 86400:
            return False
    comunes = {
        w for w in (r1["propios"] & r2["propios"])
        if w not in _VENDORS_FRECUENTES and df.get(w, 0) <= DF_PROPIO_RARO
    }
    if not comunes:
        return False
    ultra = any(df.get(w, 0) <= DF_PROPIO_ULTRARARO for w in comunes)
    jc = _jaccard(r1["tok_contenido"], r2["tok_contenido"])
    # Nombre casi único + solape; 2+ propios raros con paráfrasis; varios raros; o solape alto.
    return ((ultra and len(comunes) >= 2 and jc >= 0.08)
            or (ultra and jc >= 0.15)
            or (len(comunes) >= 2 and jc >= 0.16)
            or jc >= 0.28)

def _misma_historia_propios(n1, n2, df):
    """True si comparten nombre(s) propio(s) raro(s) + solape de contenido.

    Requiere `df` (frecuencia documental del corpus) para medir rareza.
    Solo aplica a pares de FUENTES DISTINTAS (incluyendo canales TG distintos):
    historias del mismo medio (p.ej. digests diarios "Stormcast") las cubren otras capas.
    """
    return _misma_historia_rasgos(_rasgos_dedup(n1), _rasgos_dedup(n2), df)

def _son_duplicadas_rasgos(r1, r2, df=None):
    if r1["cves"] and r2["cves"]:
        return bool(r1["cves"] & r2["cves"])  # mismo CVE = sí; CVEs distintos = no (veto)
    j = _jaccard(r1["tok_titulo"], r2["tok_titulo"])
    if j >= 0.85:
        return True
    if j >= 0.6 and r1["entidades"] and r1["entidades"] == r2["entidades"]:
        return True
    ent_comunes = r1["entidades"] & r2["entidades"]
    if len(ent_comunes) >= 4 and _jaccard(r1["entidades"], r2["entidades"]) >= 0.65:
        return True
    # Capa de nombres propios raros (solo con contexto de corpus para medir rareza).
    return df is not None and _misma_historia_rasgos(r1, r2, df)

def son_duplicadas(n1, n2, df=None):
    """True si dos noticias son la MISMA historia (alta confianza, pocos falsos +).

    Señales (con veto de CVE para no fusionar vulnerabilidades distintas):
      - VETO: ambas tienen CVEs y son disjuntos → NUNCA es duplicado.
      - mismo CVE → duplicado.
      - títulos casi idénticos (Jaccard ≥ 0.85) → duplicado.
      - Jaccard ≥ 0.6 Y mismas entidades distintivas, o ≥ 4 entidades con Jaccard ≥ 0.65.
      - (si se pasa `df`) comparten nombre(s) propio(s) raro(s) + solape de contenido.
    """
    return _son_duplicadas_rasgos(_rasgos_dedup(n1), _rasgos_dedup(n2), df)

MAX_ALIAS_DEDUP = 20

def _claves_dedup(n):
    """URLs y claves de contenido que representan a una noticia (incluye las
    heredadas de duplicados eliminados, para no volver a publicarlas)."""
    claves = {n.get("enlace_original", ""), n.get("dedup_key", "")}
    claves.update(n.get("dedup_alias", []))
    return {c for c in claves if c}

def _claves_indice_dedup(rasgos, df):
    """Claves de índice invertido: todo par duplicado comparte al menos una."""
    claves = {("cve", c) for c in rasgos["cves"]}
    claves.update(("tit", t) for t in rasgos["tok_titulo"])
    claves.update(
        ("prop", p) for p in rasgos["propios"]
        if p not in _VENDORS_FRECUENTES and df.get(p, 0) <= DF_PROPIO_RARO
    )
    return claves

def deduplicar_noticias(noticias):
    """Recorre la lista (orden newest-first) y elimina las noticias MÁS ANTIGUAS
    que sean duplicado de una más reciente ya conservada.

    Usa un índice invertido exacto sobre CVEs, tokens de título y nombres propios
    raros para escalar a 3000+ noticias sin coste cuadrático completo.

    Devuelve (lista_limpia, eliminadas).
    """
    df = _df_nombres_propios(noticias)
    kept, kept_sent, eliminadas = [], [], []
    indice = {}
    for n in noticias:
        rasgos = _rasgos_dedup(n)
        # Never discard a queued or unresolved delivery during history cleanup.
        sent = n.get("telegram", {}).get("status", "sent") == "sent"
        original = None
        if sent and kept_sent:
            cand_idxs = set()
            for key in _claves_indice_dedup(rasgos, df):
                idxs = indice.get(key)
                if idxs:
                    cand_idxs.update(idxs)
            for idx in sorted(cand_idxs):
                k, rk = kept_sent[idx]
                if _son_duplicadas_rasgos(rasgos, rk, df=df):
                    original = k
                    break
        if original is not None:
            alias = list(original.get("dedup_alias", []))
            alias.extend(sorted(_claves_dedup(n) - _claves_dedup(original)))
            if alias:
                original["dedup_alias"] = alias[-MAX_ALIAS_DEDUP:]
            eliminadas.append(n)
        else:
            kept.append(n)
            if sent:
                nuevo_idx = len(kept_sent)
                kept_sent.append((n, rasgos))
                for key in _claves_indice_dedup(rasgos, df):
                    indice.setdefault(key, []).append(nuevo_idx)
    return kept, eliminadas

def build_noticia(item, titulo, resumen, categoria, noticias_actuales,
                  severity="", ttps=None, iocs=None, dedup_key=""):
    """Construye el dict de una noticia nueva en memoria (sin tocar la red).

    `noticias_actuales` se usa para asignar id incremental y evitar reusar imágenes.
    """
    nuevo_id = (max((n.get("id", 0) for n in noticias_actuales), default=0) + 1)
    ahora = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    used_images = [n.get("url_imagen", "") for n in noticias_actuales[:20]]
    used_images = [img for img in used_images if img]

    return {
        "id": nuevo_id,
        "fecha": ahora,
        "categoria": categoria,
        "severidad": severity,
        "titulo": titulo,
        "resumen": resumen,
        "url_imagen": get_image_url(categoria, used_images),
        "enlace_original": item["link"],
        "fuente": item["source"],
        "dedup_key": dedup_key,
        "ttps": [{"id": t["id"], "name": t["name"]} for t in (ttps or [])],
        "iocs": iocs or {},
    }

def commit_noticias(noticias, sha, nuevas=0, *, branch=GITHUB_STATE_BRANCH):
    """Persist a snapshot using compare-and-swap; return its new SHA or fail closed."""
    token = GIT_TOKEN.strip()
    if not token:
        raise RuntimeError("GIT_TOKEN no configurado")

    url = f"https://api.github.com/repos/{GITHUB_REPO}/contents/{GITHUB_FILE}"
    public = branch == GITHUB_PUBLIC_BRANCH
    # bot-state recibe ~2 commits por entrega: JSON compacto para que la rama no
    # crezca con ~3 MB por checkpoint. El sitio público conserva el formato legible.
    content = (json.dumps(noticias, ensure_ascii=False, indent=2) if public
               else json.dumps(noticias, ensure_ascii=False, separators=(",", ":")))
    payload = {
        "message": ("feat: publish news snapshot" if public
                    else "chore: checkpoint Telegram deliveries"),
        "branch": branch,
        "content": base64.b64encode(content.encode()).decode(),
    }
    if sha:  # omitir sha solo si el archivo no existía (404)
        payload["sha"] = sha

    for attempt in range(3):
        retryable = True
        try:
            r = requests.put(url, headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json"
            }, json=payload, timeout=30)
            retryable = r.status_code == 429 or r.status_code >= 500
            r.raise_for_status()
            new_sha = r.json().get("content", {}).get("sha")
            if isinstance(new_sha, str) and new_sha:
                return new_sha
            retryable = True
        except (requests.RequestException, ValueError) as exc:
            logger.warning("GitHub escritura fallo (%s)", type(exc).__name__)

        # A timed-out PUT may already have committed. Reconcile before retrying.
        current, current_sha = get_github_file(branch)
        if current is not None and current == noticias and current_sha:
            return current_sha
        if current is None or current_sha != sha or not retryable or attempt == 2:
            raise RuntimeError("No se pudo persistir el historial; no se continuara enviando")
        time.sleep(2 ** (attempt + 1))


def publish_news(noticias, nuevas=0):
    """Write one public snapshot, never delivery checkpoints, to the site branch."""
    public = [{key: value for key, value in n.items() if key not in ("telegram", "dedup_alias")}
              for n in noticias if n.get("telegram", {}).get("status", "sent") == "sent"][:MAX_HISTORIAL_NOTICIAS]
    current, sha = get_github_file(GITHUB_PUBLIC_BRANCH)
    if current is None:
        raise RuntimeError("No se pudo leer el historial publico; publicacion pendiente")
    if current != public:
        commit_noticias(public, sha, nuevas, branch=GITHUB_PUBLIC_BRANCH)

# ── Logic ─────────────────────────────────────────────────────────────────────

# ── Clasificación por categoría ───────────────────────────────────────────────
# El clasificador anterior era "primer match gana" con IA evaluada ANTES que
# seguridad: cualquier titular que mencionara "IA"/"AI"/"agente" se etiquetaba IA
# aunque fuera un ransomware ("Ransomware ENCFORGE ataca modelos AI" → IA).
# Auditoría sobre noticias.json: 159 de 252 "IA" venían de medios de seguridad.
#
# Reglas actuales:
#   1. Se puntúan AMBAS categorías (no hay orden privilegiado).
#   2. Señal FUERTE (define el tema) = 3 pts; DÉBIL (puede ser contexto) = 1 pt.
#   3. Lo que aparece en el TÍTULO vale el doble que lo que solo sale en el resumen:
#      el título es el tema, el resumen suele arrastrar contexto de la otra categoría.
#   4. El medio aporta un prior de 2 pts a su categoría habitual.
#   5. La SEGURIDAD gana los empates: en este feed la IA suele ser el vehículo o
#      la víctima del ataque, no el tema ("Vulnerabilidad en ChatGPT").
# Matching por palabra completa (\b) siempre: como substring, "ia" pega en
# "historia", "ai" en "email", "apt" en "laptop", "soc" en "social".

PESO_FUERTE = 3
PESO_DEBIL = 1
PESO_FUENTE = 2
PESO_TITULO = 2    # multiplicador de las señales encontradas en el título
TOPE_RESUMEN = 4   # el resumen aporta contexto, no decide: máximo 4 pts por categoría

# Señal fuerte de seguridad: si aparece, la noticia va DE un ataque/fallo.
_SEC_FUERTE = [
    "ransomware", "malware", "spyware", "stalkerware", "troyano", "trojan", "rootkit",
    "botnet", "backdoor", "puerta trasera", "phishing", "smishing", "vishing",
    "exploit", "exploits", "zero-day", "0-day", "0day", "cve", "poc",
    "vulnerabilidad", "vulnerabilidades", "vulnerable", "vulnerables",
    "rce", "xss", "sqli", "ssrf", "csrf", "inyeccion", "prompt injection",
    "malicioso", "maliciosa", "maliciosos", "maliciosas",
    "ciberataque", "ciberataques", "ciberdelincuentes", "ciberdelincuencia", "cibercrimen",
    "hacker", "hackers", "hackeo", "hackeado", "hacking", "hackean", "hackea",
    "intrusion", "comprometido", "comprometidos", "comprometida", "comprometidas",
    "exfiltracion", "exfiltrar", "secuestro",
    # "brecha" sola es ambigua en español ("brecha global/digital/salarial" no es
    # seguridad), así que va como señal DÉBIL y aquí solo sus usos inequívocos.
    "brecha de datos", "brecha de seguridad", "brechas de seguridad", "brecha en",
    "filtracion", "data breach", "breach", "breachada", "breacheada",
    "fuga de datos", "robo de datos", "leak", "abuso", "abusada", "abusado",
    "infostealer", "stealer", "keylogger", "wiper", "dropper", "loader", "cryptojacking",
    "extorsion", "credenciales", "credential", "contrasena", "contrasenas", "password",
    "escalada de privilegios", "privilege escalation", "bypass", "sandbox escape",
    "supply chain", "cadena de suministro", "cisa", "kev", "apt", "ddos", "c2",
    "comando y control", "spoofing", "mitm", "troyanizado", "webshell",
    # Privacidad/fraude/vigilancia son tema propio del sitio, no contexto:
    # "Chat Control", "MIT implementa vigilancia AI", deepfakes de estafa.
    "privacidad", "vigilancia", "espionaje", "fraude", "fraudulento", "fraudulenta",
    "estafa", "estafas", "estafador", "estafadores", "deepfake",
]
# Señal débil: entorno de seguridad, pero también aparece en noticias de negocio/IA.
_SEC_DEBIL = [
    "seguridad", "ciberseguridad", "amenaza", "amenazas", "threat", "brecha", "brechas",
    "incidente", "parche", "parches", "parcheo", "cifrado", "encriptacion",
    "autenticacion", "mfa", "2fa", "firewall", "antivirus", "soc", "siem", "xdr", "edr",
    "vpn", "nist", "gdpr", "compliance", "iso 27001", "forense", "pentest",
    "red team", "blue team",
    "ataque", "ataques", "atacantes", "victimas", "riesgo", "riesgos", "jailbreak",
]
# Señal fuerte de IA: nombra el producto, la empresa o la técnica.
_IA_FUERTE = [
    "inteligencia artificial", "openai", "anthropic", "chatgpt", "claude", "gemini",
    "copilot", "midjourney", "stable diffusion", "dall-e", "sora", "mistral", "deepseek",
    "grok", "llama", "llm", "llms", "gpt", "agi", "machine learning", "deep learning",
    "aprendizaje automatico", "red neuronal", "redes neuronales", "neural", "transformer",
    "modelo de lenguaje", "modelos de lenguaje", "hugging face", "langchain",
    "pytorch", "tensorflow", "embeddings", "fine-tuning", "rag",
]
# Señal débil de IA: infraestructura y palabras que la IA comparte con otros temas.
_IA_DEBIL = [
    "ia", "ai", "agente", "agentes", "agentic", "robot", "robots", "robotica",
    "autonomo", "autonoma", "nvidia", "gpu", "gpus", "tpu", "chip", "chips", "amd",
    "asml", "semiconductor", "semiconductores", "acelerador", "modelo", "modelos",
    "algoritmo", "algoritmos", "datacenter", "centro de datos", "computacion",
]

def _re_keywords(palabras):
    """Regex de palabras completas a partir de una lista de keywords."""
    return re.compile(r'\b(?:' + '|'.join(re.escape(p) for p in palabras) + r')\b')

_SEC_FUERTE_RE = _re_keywords(_SEC_FUERTE)
_SEC_DEBIL_RE = _re_keywords(_SEC_DEBIL)
_IA_FUERTE_RE = _re_keywords(_IA_FUERTE)
_IA_DEBIL_RE = _re_keywords(_IA_DEBIL)

# Prior por MEDIO (tras limpiar "TG: " y "(Fallback)" con medio_de_fuente).
CATEGORIA_POR_MEDIO = {
    "CyberSecurity News": "Ciberseguridad",
    "WeLiveSecurity": "Ciberseguridad",
    "INCIBE-CERT": "Ciberseguridad",
    "DragonJAR": "Ciberseguridad",
    "El Lado Del Mal": "Ciberseguridad",
    "Una al Día (Hispasec)": "Ciberseguridad",
    "The Hacker News": "Ciberseguridad",
    "Bleeping Computer": "Ciberseguridad",
    "Krebs on Security": "Ciberseguridad",
    "Dark Reading": "Ciberseguridad",
    "Schneier on Security": "Ciberseguridad",
    "SANS ISC": "Ciberseguridad",
    "The Record": "Ciberseguridad",
    "Wired Security": "Ciberseguridad",
    "CISA Advisories": "Ciberseguridad",
    "Unit 42": "Ciberseguridad",
    "Cisco Talos": "Ciberseguridad",
    "Microsoft Security": "Ciberseguridad",
    "NVD (NIST)": "Ciberseguridad",
    "Exploit-DB": "Ciberseguridad",
    "Vulners": "Ciberseguridad",
    "GreyNoise": "Ciberseguridad",
    "Telegram": "Ciberseguridad",   # los 5 canales monitorizados son de threat intel
    "IA en Español": "IA",
    "Xataka IA": "IA",
    "Hugging Face": "IA",
}

def categoria_de_fuente(source):
    """Categoría habitual del medio, o "" si es desconocido.

    Antes esto era un dict con lookup exacto sobre `source`, así que "TG: vx-underground"
    y "Dark Reading (Fallback)" no matcheaban y caían en "Tech" (7 noticias de
    seguridad publicadas como Tech).
    """
    medio = medio_de_fuente(source or "")
    if medio in CATEGORIA_POR_MEDIO:
        return CATEGORIA_POR_MEDIO[medio]
    m = medio.lower()
    if any(p in m for p in ("security", "seguridad", "hacker", "cve", "malware",
                            "threat", "cyber", "ciber", "exploit", "vuln")):
        return "Ciberseguridad"
    if re.search(r'\b(ia|ai)\b', m):
        return "IA"
    return ""

def _puntuar(text, fuerte_re, debil_re):
    """Puntúa un texto ya normalizado. Cuenta keywords DISTINTAS, no repeticiones."""
    return (PESO_FUERTE * len(set(fuerte_re.findall(text)))
            + PESO_DEBIL * len(set(debil_re.findall(text))))

def detectar_categoria(title, source, resumen=""):
    """Clasifica una noticia en Ciberseguridad / IA / Tech.

    Usa título Y resumen: el título que genera la IA son 3-6 palabras, demasiado
    poca señal para decidir el tema por sí solo. El título pesa el doble.
    """
    t_tit = _norm_dedup(title or "")
    t_res = _norm_dedup(resumen or "")

    prior = categoria_de_fuente(source)

    # Atajo: una señal FUERTE de seguridad en el título (brecha, vulnerabilidad,
    # ransomware, inyección...) significa que la noticia va DEL ataque, aunque la
    # víctima sea un producto de IA. "Vulnerabilidad en API Keys de LLM" y "Hugging
    # Face breachada" son Ciberseguridad; sin este atajo el resumen —lleno de jerga
    # de IA— las volcaba a IA. Es la regla editorial del sitio: si hay ataque o fallo
    # en el titular, es seguridad, aunque la víctima o el arma sea un modelo.
    if _SEC_FUERTE_RE.search(t_tit):
        return "Ciberseguridad"

    # El tope del resumen evita que un resumen largo (varias keywords distintas)
    # arrolle al título: "Brecha en Hugging Face" es una brecha, no una noticia de IA.
    sec = (PESO_TITULO * _puntuar(t_tit, _SEC_FUERTE_RE, _SEC_DEBIL_RE)
           + min(TOPE_RESUMEN, _puntuar(t_res, _SEC_FUERTE_RE, _SEC_DEBIL_RE))
           + (PESO_FUENTE if prior == "Ciberseguridad" else 0))
    ia = (PESO_TITULO * _puntuar(t_tit, _IA_FUERTE_RE, _IA_DEBIL_RE)
          + min(TOPE_RESUMEN, _puntuar(t_res, _IA_FUERTE_RE, _IA_DEBIL_RE))
          + (PESO_FUENTE if prior == "IA" else 0))

    if sec == 0 and ia == 0:
        return prior or "Tech"
    return "Ciberseguridad" if sec >= ia else "IA"

def reclasificar_noticias(noticias):
    """Recalcula la categoría del historial con las reglas actuales y sanea títulos defectuosos.

    - Sanea títulos del historial que terminen con puntos suspensivos (...) o términos cortados.
    - Recalcula la categoría del historial con las reglas actuales.
    - Normaliza la severidad si falta o no es estándar.
    """
    cambios = []
    for n in noticias:
        nid = n.get("id")
        tit_orig = n.get("titulo", "")

        # Si cuenta con una formulación histórica perfeccionada, aplicarla
        if nid in _REFINED_HISTORICAL_TITLES:
            tit_refinado = _REFINED_HISTORICAL_TITLES[nid]
            if tit_refinado != tit_orig:
                n["titulo"] = tit_refinado
                cambios.append((nid, tit_orig, tit_refinado, "titulo_refinado"))
        elif tit_orig and re.search(r'(\.{2,}|…|\.)\s*$', tit_orig):
            # Saneamiento retroactivo de títulos con puntos suspensivos o cortados al final
            truncado = bool(re.search(r'(\.{2,}|…)\s*$', tit_orig))
            tit_limpio = clean_title(tit_orig, truncado=truncado)
            if tit_limpio and tit_limpio != tit_orig:
                n["titulo"] = tit_limpio
                cambios.append((nid, tit_orig, tit_limpio, "titulo"))
        elif tit_orig and tit_orig.translate(_UNICODE_RARO) != tit_orig:
            n["titulo"] = tit_orig.translate(_UNICODE_RARO)
            cambios.append((nid, tit_orig, n["titulo"], "titulo_unicode"))

        antes = n.get("categoria", "")
        nueva = detectar_categoria(n.get("titulo", ""), n.get("fuente", ""), n.get("resumen", ""))
        if nueva != antes:
            n["categoria"] = nueva
            cambios.append((n.get("id"), antes, nueva, n.get("titulo", "")))
        sev_antes = n.get("severidad", "")
        if not sev_antes or sev_antes not in SEVERITY_CONFIG:
            n["severidad"] = normalize_severity(sev_antes) if sev_antes else classify_severity(n.get("titulo", ""), n.get("resumen", ""))
            # Registrar el cambio: si solo cambiaba la severidad no se persistía.
            if n["severidad"] != sev_antes:
                cambios.append((nid, sev_antes, n["severidad"], "severidad"))
    return noticias, cambios

def get_image_url(categoria, used_images=None):
    if used_images is None:
        used_images = []

    keyword = {
        "Ciberseguridad": "cybersecurity hacker",
        "IA": "artificial intelligence technology",
        "Tech": "technology digital"
    }.get(categoria, "technology")

    # Sin key no tiene sentido intentar Unsplash (5 requests fallidas por noticia).
    for _ in range(5 if UNSPLASH_ACCESS_KEY else 0):
        try:
            r = requests.get(
                "https://api.unsplash.com/photos/random",
                params={"query": keyword, "orientation": "landscape"},
                headers={"Authorization": f"Client-ID {UNSPLASH_ACCESS_KEY}"},
                timeout=5
            )
            if r.ok:
                url = r.json()["urls"]["regular"]
                base_url = url.split("?")[0]
                if not any(base_url in used_url for used_url in used_images):
                    return url
        except (requests.RequestException, ValueError, KeyError, TypeError):
            pass

    # Fallback: antes había 5 seeds por categoría y se repetían constantemente.
    prefix = {"Ciberseguridad": "cybersec", "IA": "aitech"}.get(categoria, "tech")
    url = ""
    for _ in range(10):
        url = f"https://picsum.photos/seed/{prefix}{random.randint(1, 1000)}/800/450"
        if url not in used_images:
            break
    return url

# ── Groq ──────────────────────────────────────────────────────────────────────
# La rotación de keys vive en groq_rotation.py (compartida con mitre_tagger).

def summarize_news(title, content):
    if not GROQ_API_KEYS and not NVIDIA_API_KEY:
        logger.error("Ni GROQ_API_KEY ni NVIDIA_API_KEY configuradas")
        return None, None

    # Truncar el contenido: para un resumen de 2 frases sobran 4000 chars
    # (~1000 tokens); a 8000 cada llamada gastaba el doble de cuota diaria.
    max_content_length = 4000
    if len(content) > max_content_length:
        content = content[:max_content_length] + "..."

    try:
        request = dict(
            model=GROQ_PRIMARY_MODEL,
            messages=[
                {"role": "system", "content": """Eres un analista senior de inteligencia de ciberseguridad e IA con 15 años de experiencia en SOCs de nivel 3. Tu estilo es técnico, preciso y directo — como un briefing para un CISO.

CRITERIOS DE ACEPTACIÓN (noticia debe cumplir AL MENOS uno):
- IA: Modelos de lenguaje (GPT, Claude, Gemini, LLaMA), empresas AI (OpenAI, Anthropic, Google AI, Meta AI), herramientas AI (ChatGPT, Copilot, Midjourney), hardware AI (NVIDIA GPUs, TPUs, chips especializados), frameworks ML/DL, agentes autónomos, RAG, embeddings.
- Ciberseguridad: Vulnerabilidades (CVE, exploits, zero-days), malware/ransomware, ataques (phishing, DDoS, APT), brechas de datos, herramientas de seguridad (firewalls, VPN, EDR, SIEM), compliance (GDPR, ISO 27001), incidentes de seguridad, privacidad digital.

RECHAZAR si:
- Tech genérica (apps, e-commerce, social media sin relación IA/seguridad)
- Noticias corporativas/financieras sin aspecto técnico
- Hardware/software general sin enfoque IA o seguridad
- Tutoriales básicos de programación

Si cumple criterios: responde EN ESPAÑOL con este formato exacto:
TÍTULO: [Titular conciso y de alto impacto de entre 60 y 85 caracteres (MÁXIMO 95). Debe ser una frase cerrada con sentido completo y estilo briefing CTI. PROHIBIDO terminantemente usar puntos suspensivos (...) o dejar oraciones cortadas a medias. Sin comillas ni emojis.]
RESUMEN: [Resumen técnico de máximo 2 frases. Incluye impacto real, vectores de ataque si aplica, y contexto relevante. Habla como analista, no como periodista.]
SECTOR: [Sector afectado: Gobierno, Finanzas, Salud, Tecnología, Telecomunicaciones, Energía, Educación, Todos, N/A]

REGLAS CRÍTICAS DE CALIDAD:
1. El TÍTULO NUNCA debe terminar en puntos suspensivos ('...') ni puntos finales. Debe ser un titular de prensa cerrado, directo y completo de menos de 95 caracteres.
2. Si el contenido original está en inglés, tradúcelo al español manteniendo términos técnicos en inglés cuando sea estándar (e.g., zero-day, ransomware, phishing).
3. Si la noticia trata sobre uno o varios CVE concretos (p.ej. CVE-2026-1234), conserva el identificador CVE exacto en el TÍTULO o en el RESUMEN.

Si NO cumple criterios: responde ÚNICAMENTE 'RECHAZAR'."""},
                {"role": "user", "content": f"Título original: {title}\nContenido: {content}"}
            ],
            temperature=0.3,
            max_tokens=500,
        )
        # GPT-OSS usa tokens internos de razonamiento; con el valor por defecto
        # puede consumir el límite antes de emitir TÍTULO + RESUMEN completos.
        if GROQ_PRIMARY_MODEL in {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}:
            request["reasoning_effort"] = "low"
        r = groq_chat(**request)
        if r is None:
            return None, None
        choice = r.choices[0]
        if getattr(choice, "finish_reason", None) == "length":
            logger.warning("Respuesta IA truncada por límite de tokens; no se publica")
            return None, None
        response = (choice.message.content or "").strip()
        return parse_news_response(response)

    except Exception as e:
        logger.error(f"Groq error: {e}")
        return None, None

# ── Telegram ──────────────────────────────────────────────────────────────────

def _escape_telegram_md(text):
    """Escapa caracteres especiales de Telegram Markdown v1 fuera de entidades."""
    if not text:
        return ""
    return re.sub(r'([_*`\[])', r'\\\1', str(text))

def _bold_telegram_md(text):
    """Envuelve texto en negrita Markdown v1 sin romper entidades si contiene '_'."""
    if not text:
        return ""
    safe = str(text).replace("*", "").replace("`", "'").replace("[", "(")
    return "*" + safe.replace("_", "*\\_*") + "*"

def send_to_telegram(message):
    """Return a delivery outcome; never retry a possibly accepted request."""
    token = TELEGRAM_TOKEN.strip()
    if token.lower().startswith("bot"):
        token = token[3:]
    if not token or not TELEGRAM_CHAT_ID:
        return {"status": "failed", "error": "missing_configuration"}

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message,
               "parse_mode": "Markdown", "disable_web_page_preview": False}
    if len(message.encode("utf-16-le")) > 8192:
        payload["text"] = message.encode("utf-16-le")[:8186].decode("utf-16-le", errors="ignore") + "..."
        payload.pop("parse_mode")
    try:
        r = requests.post(url, json=payload, timeout=(10, 30))
        data = r.json()
        if (r.status_code == 400 and data.get("ok") is False
                and "parse_mode" in payload
                and "parse entities" in str(data.get("description", "")).lower()):
            payload.pop("parse_mode", None)
            r = requests.post(url, json=payload, timeout=(10, 30))
            data = r.json()
        if r.status_code == 200 and data.get("ok") is True:
            message_id = data.get("result", {}).get("message_id")
            if isinstance(message_id, int) and not isinstance(message_id, bool) and message_id > 0:
                return {"status": "sent", "message_id": message_id}
        if data.get("ok") is False:
            outcome = {"status": "failed", "error": f"telegram_http_{r.status_code}"}
            retry_after = data.get("parameters", {}).get("retry_after")
            if isinstance(retry_after, int) and not isinstance(retry_after, bool) and retry_after > 0:
                outcome["retry_at"] = time.time() + retry_after
            return outcome
        return {"status": "uncertain", "error": "unconfirmed_response"}
    except requests.ConnectTimeout:
        return {"status": "failed", "error": "connect_timeout"}
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        # Exception strings may contain the bot token in the request URL.
        logger.error("Telegram respuesta no confirmada (%s)", type(exc).__name__)
        return {"status": "uncertain", "error": "unconfirmed_transport"}


STUCK_ALERT_WINDOW_HOURS = 1
MAX_SCRAPER_WORKERS = 6


def _stuck_should_alert(noticia, *, now=None):
    """Alerta con fallo de job durante las primeras 24h; después degrada a warning
    para no dejar GitHub Actions fallando indefinidamente cada 3h (sigue sin reenviar)."""
    dt = _parse_fecha_iso(noticia.get("fecha"))
    if dt is None:
        return True
    now_dt = now or datetime.now(timezone.utc)
    return (now_dt - dt).total_seconds() <= STUCK_ALERT_WINDOW_HOURS * 3600


def _drain_outbox(noticias, sha):
    """Drain the durable outbox oldest-first. Legacy records are already sent.

    Returns (sha, problems, telegram_down). A stuck record (uncertain or out of
    attempts) is reported and SKIPPED, never resent, so one bad message no longer
    blocks every later delivery. A failed send or a Telegram wait request stops
    the drain for this run (`telegram_down`), leaving the rest pending.

    A crash after `sending` is persisted is ambiguous: manual reconciliation is
    required, since Telegram sendMessage has no idempotency key.
    """
    problems = []
    for noticia in reversed(noticias):
        delivery = noticia.get("telegram")
        if delivery is None or delivery["status"] == "sent":
            continue
        if delivery["status"] == "sending":
            delivery.update(status="uncertain", error="interrupted_delivery")
            sha = commit_noticias(noticias, sha)
        if delivery["status"] == "uncertain":
            if _stuck_should_alert(noticia):
                logger.error("Entrega incierta id=%s; revisar Telegram e historial", noticia.get("id"))
                problems.append(f"Entrega incierta de noticia {noticia.get('id')}; revisar Telegram antes de reintentar")
            else:
                logger.warning(
                    "Entrega incierta antigua (>%sh) id=%s sigue omitida; reconciliar con tools/reconcile_outbox.py",
                    STUCK_ALERT_WINDOW_HOURS, noticia.get("id"),
                )
            continue
        if delivery.get("attempts", 0) >= 5:
            if _stuck_should_alert(noticia):
                logger.error("Entrega agotada id=%s; requiere revision", noticia.get("id"))
                problems.append(f"Entrega agotada de noticia {noticia.get('id')}; requiere revision")
            else:
                logger.warning(
                    "Entrega agotada antigua (>%sh) id=%s sigue omitida; reconciliar con tools/reconcile_outbox.py",
                    STUCK_ALERT_WINDOW_HOURS, noticia.get("id"),
                )
            continue
        if delivery.get("retry_at", 0) > time.time():
            problems.append("Telegram solicito esperar antes del proximo intento")
            return sha, problems, True

        # Unique ownership prevents two writers from reconciling the same claim.
        delivery.update(status="sending", attempts=delivery.get("attempts", 0) + 1,
                        attempt_id=uuid4().hex)
        delivery.pop("retry_at", None)
        delivery.pop("error", None)
        sha = commit_noticias(noticias, sha)
        outcome = send_to_telegram(delivery["text"])
        delivery.update(outcome)
        if delivery["status"] == "sent":
            delivery["sent_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            delivery.pop("text", None)
        sha = commit_noticias(noticias, sha)
        if delivery["status"] != "sent":
            logger.error("Entrega %s id=%s error=%s", delivery["status"], noticia.get("id"), delivery.get("error"))
            problems.append(f"Entrega {delivery['status']} de noticia {noticia.get('id')}")
            return sha, problems, True
        time.sleep(3)
    return sha, problems, False


def reconcile_outbox_record(noticias, sha, record_id, action, *, message_id=None):
    """Reconcilia de forma segura (CAS en bot-state) una entrega bloqueada (`uncertain`/`failed`).

    Acciones soportadas:
      - 'mark_sent': confirma que ya salió en Telegram, limpia `text` y publica en `main`.
      - 'retry':     confirma que NO salió en Telegram, devuelve a `pending` con `attempts=0`.
      - 'drop':      descarta una entrega no enviada del outbox.
    """
    if action not in {"mark_sent", "retry", "drop"}:
        raise ValueError(f"Acción inválida: {action!r}")
    idx_target = next((idx for idx, n in enumerate(noticias) if n.get("id") == record_id), None)
    if idx_target is None:
        raise ValueError(f"No existe noticia con id={record_id} en bot-state")
    target = noticias[idx_target]
    delivery = target.get("telegram")
    if not isinstance(delivery, dict) or delivery.get("status") == "sent":
        raise ValueError(f"La noticia id={record_id} ya figura como enviada")

    if action == "mark_sent":
        delivery["status"] = "sent"
        delivery["sent_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        delivery["reconciled"] = True
        if message_id is not None:
            delivery["message_id"] = int(message_id)
        delivery.pop("text", None)
        delivery.pop("error", None)
        delivery.pop("retry_at", None)
    elif action == "retry":
        if not delivery.get("text"):
            raise ValueError(f"La noticia id={record_id} no conserva texto para reintentar")
        delivery["status"] = "pending"
        delivery["attempts"] = 0
        delivery.pop("error", None)
        delivery.pop("retry_at", None)
        delivery.pop("attempt_id", None)
    elif action == "drop":
        noticias.pop(idx_target)

    new_sha = commit_noticias(noticias, sha)
    if action == "mark_sent":
        publish_news(noticias)
    return new_sha


def _raise_problems(problems):
    if problems:
        extra = f" (+{len(problems) - 1} más)" if len(problems) > 1 else ""
        raise RuntimeError(problems[0] + extra)


def deliver_pending(noticias, sha):
    """Drain the outbox; fail after the drain if any record needs attention."""
    sha, problems, _ = _drain_outbox(noticias, sha)
    _raise_problems(problems)
    return sha

# ── Main ──────────────────────────────────────────────────────────────────────

def job():
    logger.info("=== Iniciando job ===")

    # Obtener noticias actuales de GitHub para deduplicación.
    # IMPORTANTE: si la lectura FALLA (None), abortamos. Tratarlo como historial
    # vacío republicaría todo (causa del incidente de duplicados tipo YAMCS).
    ensure_state_branch()
    noticias_existentes, sha = get_github_file()
    if noticias_existentes is None:
        raise RuntimeError("No se pudo leer noticias.json; se aborta para evitar duplicados")

    if not TELEGRAM_TOKEN.strip() or not TELEGRAM_CHAT_ID.strip():
        raise RuntimeError("Falta configurar Telegram")

    error = None
    try:
        _process_news(noticias_existentes, sha)
    except Exception as exc:
        error = exc
    # Publish once, including confirmed sends before a later delivery failed.
    # Reload durable state: the in-memory copy may contain an uncommitted ACK.
    try:
        persisted, _ = get_github_file()
        if persisted is None:
            raise RuntimeError("No se pudo verificar el estado persistido para publicar")
        publish_news(persisted)
    except Exception as exc:
        if error is None:
            raise
        # No tapar la causa original con el fallo de publicación.
        logger.error("Publicacion tambien fallo (%s) tras el error del proceso", type(exc).__name__)
    if error is not None:
        raise error
    logger.info("=== Job completado ===")


def _es_raw_similar_intra_run(item, evaluados_raw):
    """True si el candidato crudo repite una historia ya evaluada por IA en este mismo run."""
    titulo = item.get("title", "")
    ent = _entidades_distintivas(titulo)
    if len(ent) < 3:
        return False
    cves = _cves_de(f"{titulo} {item.get('content', '')[:300]}")
    for ent_prev, cves_prev in evaluados_raw:
        if cves and cves_prev and not (cves & cves_prev):
            continue
        if len(ent & ent_prev) >= 3 and _jaccard(ent, ent_prev) >= 0.65:
            return True
    return False


def _collect_rss_feeds(scrapers):
    """Ejecuta los scrapers RSS en paralelo conservando el orden determinista."""
    if not scrapers:
        return []
    if len(scrapers) == 1:
        try:
            return list(scrapers[0]())
        except Exception as e:
            logger.error(f"Scraper error: {e}")
            return []
    collected = []
    workers = min(MAX_SCRAPER_WORKERS, len(scrapers))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(fn) for fn in scrapers]
        for fut in futures:
            try:
                collected.extend(fut.result())
            except Exception as e:
                logger.error(f"Scraper error: {e}")
    return collected


def _process_news(noticias_existentes, sha):
    # Stuck records are skipped, not fatal: new news is still collected and staged.
    sha, problems, telegram_down = _drain_outbox(noticias_existentes, sha)

    # Estructuras de deduplicación (3 capas). `dedup_alias` guarda URLs y claves
    # de duplicados ya eliminados del historial; cada una va al set que le toca.
    alias = {a for n in noticias_existentes for a in n.get("dedup_alias", []) if a}
    raw_links = {n.get("enlace_original", "") for n in noticias_existentes if n.get("enlace_original")}
    raw_links.update(a for a in alias if a.startswith(("http://", "https://")))
    published_links = raw_links | {normalizar_url(u) for u in raw_links if u}

    raw_claves = {n.get("dedup_key", "") for n in noticias_existentes if n.get("dedup_key")}
    raw_claves.update(a for a in alias if not a.startswith(("http://", "https://")))
    claves_publicadas = set()
    for c in raw_claves:
        claves_publicadas.add(c)
        if c.startswith("txt:"):
            norm_c = re.sub(r'\s+', ' ', re.sub(r'[^a-z0-9 ]', ' ', _norm_dedup(c[4:]))).strip()
            if norm_c:
                claves_publicadas.add("txt:" + norm_c)
    logger.info(f"URLs ya publicadas: {len(published_links)} | claves de contenido: {len(claves_publicadas)}")

    # Stage new records before any external delivery.
    noticias_actualizadas = list(noticias_existentes)

    # ── FASE 1: Recolección de todas las fuentes ──────────────────────────────
    logger.info("--- Fase 1: Recolección de fuentes ---")
    
    all_news = []
    
    # RSS feeds en paralelo (orden determinista)
    all_news.extend(_collect_rss_feeds(ALL_RSS_SCRAPERS))
    
    # NVD CVE API
    try:
        cve_items = scrape_nvd_cves(hours_back=48, min_cvss=7.0, limit=8)
        all_news.extend(cve_items)
        logger.info(f"NVD: {len(cve_items)} CVEs añadidos")
    except Exception as e:
        logger.error(f"NVD Error: {e}")
    
    # Exploit-DB RSS
    try:
        exploitdb_items = scrape_exploitdb()
        all_news.extend(exploitdb_items)
        logger.info(f"Exploit-DB: {len(exploitdb_items)} items añadidos")
    except Exception as e:
        logger.error(f"Exploit-DB Error: {e}")
    
    # Vulners API — DESACTIVADO: la API anónima fue descontinuada (devuelve 403).
    # NVD + Exploit-DB ya cubren CVEs/exploits recientes. Reactivar requiere VULNERS_API_KEY.

    # GreyNoise
    try:
        greynoise_items = scrape_greynoise_trends()
        all_news.extend(greynoise_items)
        logger.info(f"GreyNoise: {len(greynoise_items)} items añadidos")
    except Exception as e:
        logger.error(f"GreyNoise Error: {e}")
    
    # Telegram Channels
    try:
        telegram_items = scrape_telegram_channels()
        all_news.extend(telegram_items)
        logger.info(f"Telegram Channels: {len(telegram_items)} items añadidos")
    except Exception as e:
        logger.error(f"Telegram Monitor Error: {e}")
    
    logger.info(f"Total items recolectados: {len(all_news)}")

    # ── Pre-filtro de duplicados (barato, antes de gastar llamadas a la IA) ────
    # Capa 1: URL ya publicada.  Capa 2: clave de contenido (mismo CVE / mismo
    # título original) — colapsa la misma historia llegada desde fuentes distintas,
    # tanto contra el historial como entre sí dentro de este mismo run.
    new_items = []
    claves_vistas_run = set()
    descartados_url = 0
    descartados_clave = 0
    for i in all_news:
        link_raw = i.get('link', '')
        link_norm = normalizar_url(link_raw)
        if link_raw in published_links or (link_norm and link_norm in published_links):
            descartados_url += 1
            continue
        clave = clave_contenido(i.get('title', ''), i.get('content', ''))
        if clave and (clave in claves_publicadas or clave in claves_vistas_run):
            descartados_clave += 1
            continue
        if clave:
            claves_vistas_run.add(clave)
        new_items.append(i)

    logger.info(f"Items candidatos nuevos: {len(new_items)} "
                f"(descartados: {descartados_url} por URL, {descartados_clave} por clave de contenido)")

    # Intercalar por fuente (Round-Robin) para maximizar la diversidad de medios
    new_items = interleave_by_source(new_items)

    # ── FASE 2 + 3: Procesamiento con IA + Distribución ──────────────────────
    logger.info("--- Fase 2+3: Análisis IA + Distribución ---")

    MAX_NOTICIAS = 5
    # Hay una llamada para relevancia/resumen por candidato y otra opcional para
    # MITRE por noticia publicada. Con 2 keys Groq y fallback NVIDIA funcional,
    # 18 llamadas permite absorber rechazos sin cortar el run antes de completar el cupo.
    MAX_LLAMADAS_IA = 18
    llamadas_ia = 0
    count = 0
    medio_counts = {}      # cuántas publicadas por medio (Telegram, Exploit-DB, outlet...)
    # Métricas de descarte para el resumen del run
    drop_stats = {"cap_medio": 0, "ia_rechazo": 0, "resumen_incompleto": 0, "similar": 0}

    # Último medio publicado en el historial (para evitar publicar el mismo medio consecutivamente entre runs)
    ultimo_medio = medio_de_fuente(noticias_existentes[0].get("fuente", "")) if noticias_existentes else ""
    new_items = aplazar_ultimo_medio(new_items, ultimo_medio)
    raw_evaluados_ia = []

    for position, item in enumerate(new_items):
        if count >= MAX_NOTICIAS:
            break
        if llamadas_ia >= MAX_LLAMADAS_IA:
            logger.info(f"Presupuesto de llamadas IA agotado ({MAX_LLAMADAS_IA}/run). Cortando para preservar cuota.")
            break

        source = item['source']
        medio = medio_de_fuente(source)
        medios_restantes = {
            medio_de_fuente(it.get("source", ""))
            for it in new_items[position + 1:]
            if it.get("source")
        }
        otros_disp = len(medios_restantes - {ultimo_medio}) > 0
        ok_div, motivo_div = pasa_diversidad(medio, medio_counts, count, ultimo_medio=ultimo_medio, otros_medios_disponibles=otros_disp)
        if not ok_div:
            drop_stats["cap_medio"] += 1
            logger.info(f"[Diversidad] Saltando '{item['title'][:50]}' — medio '{medio}': {motivo_div}")
            continue


        logger.info(f"Procesando [{medio}] {item['title']}")

        # Pre-filtro rápido para descartar entradas no técnicas sin gastar cuota IA
        if is_offtopic_candidate(item['title'], item.get('content', '')):
            drop_stats["ia_rechazo"] += 1
            logger.info(f"Noticia descartada por pre-filtro off-topic: {item['title']}")
            continue

        # Pre-chequeo barato antes de IA: CVE principal ya publicado o misma historia
        # cruda ya evaluada por IA en este mismo run.
        dedup_key = clave_contenido(item.get('title', ''), item.get('content', ''))
        cves_cand = _cves_de(item['title'])
        if not cves_cand and dedup_key.startswith("cve:"):
            cves_clave = _cves_de(dedup_key)
            if len(cves_clave) == 1:
                cves_cand = cves_clave
        if cves_cand & _cves_recientes(noticias_actualizadas):
            drop_stats["similar"] += 1
            logger.info(f"Noticia omitida antes de IA (CVE ya publicado): {item['title']}")
            continue

        if _es_raw_similar_intra_run(item, raw_evaluados_ia):
            drop_stats["similar"] += 1
            logger.info(f"Noticia omitida antes de IA (historia ya evaluada en este run): {item['title']}")
            continue

        # ── Resumen y filtro de relevancia con Groq ───────────────────────────
        llamadas_ia += 1
        titulo_ai, resumen_ai = summarize_news(item['title'], item.get('content') or item['title'])

        if titulo_ai == "RECHAZAR":
            raw_evaluados_ia.append((_entidades_distintivas(item.get('title', '')), cves_cand))
            drop_stats["ia_rechazo"] += 1
            logger.info(f"Noticia rechazada por irrelevante: {item['title']}")
            continue

        if not titulo_ai or not resumen_ai:
            drop_stats["resumen_incompleto"] += 1
            logger.info(f"Noticia descartada por resumen incompleto: {item['title']}")
            continue

        raw_evaluados_ia.append((_entidades_distintivas(item.get('title', '')), cves_cand))

        # Filtrar similitud (capa 3: semántica, sobre el título ya resumido)
        es_similar, titulo_similar = es_noticia_similar(
            titulo_ai, resumen_ai, noticias_actualizadas,
            source_nuevo=item["source"], cves_extra=cves_cand)
        if es_similar:
            drop_stats["similar"] += 1
            logger.info(f"Noticia omitida por demasiada similitud con: {titulo_similar}")
            continue

        categoria = detectar_categoria(titulo_ai, item["source"], resumen_ai)
        
        # ── Enriquecimiento de inteligencia ───────────────────────────────────
        
        # Extraer IoCs
        full_text = f"{item['title']} {item.get('content', '')} {titulo_ai} {resumen_ai}"
        iocs = extract_iocs(full_text, source_url=item.get('link'))
        iocs_text = format_iocs_telegram(iocs)
        
        # Clasificar TTPs MITRE (solo seguridad: en IA/Tech gastaba cuota para "NONE")
        ttps = []
        if categoria == "Ciberseguridad" and llamadas_ia < MAX_LLAMADAS_IA:
            llamadas_ia += 1
            ttp_context = f"{resumen_ai}\n{(item.get('content') or '')[:1000]}".strip()
            ttps = tag_ttps(titulo_ai, ttp_context)
        ttps_text = format_ttps_telegram(ttps)
        
        # Clasificar severidad
        cvss_score = item.get('cvss_score')
        content_for_severity = f"{resumen_ai} {item.get('title', '')} {item.get('content', '')}"
        severity = classify_severity(titulo_ai, content_for_severity, cvss_score=cvss_score, iocs=iocs)
        severity = normalize_severity(severity)
        severity_emoji = get_severity_emoji(severity)
        severity_text = format_severity_telegram(severity)
        
        # ── Construir mensaje de Telegram enriquecido ─────────────────────────
        safe_link = (item.get('link') or '').replace('(', '%28').replace(')', '%29')
        msg_parts = [
            f"{severity_emoji} {_bold_telegram_md(item['source'])}",
            f"\n{_bold_telegram_md(titulo_ai)}",
            f"\n{_escape_telegram_md(resumen_ai)}",
        ]
        
        # Añadir severidad
        msg_parts.append(f"\n{severity_text}")
        
        # Añadir TTPs si existen
        if ttps_text:
            safe_ttps = re.sub(r'(`[^`]*`)|([_*\[])', lambda m: m.group(1) or f"\\{m.group(2)}", ttps_text)
            msg_parts.append(f"\n📋 *MITRE ATT&CK:*\n{safe_ttps}")
        
        # Añadir IoCs si existen
        if iocs_text:
            msg_parts.append(f"\n🔍 *IoCs:*\n{_escape_telegram_md(iocs_text)}")
        
        msg_parts.append(f"\n🔗 [Leer más]({safe_link})")
        
        final_message = "\n".join(msg_parts)
        
        # Outbox: persist the prepared message before attempting delivery.
        nueva = build_noticia(
            item, titulo_ai, resumen_ai, categoria, noticias_actualizadas,
            severity=severity, ttps=ttps, iocs=iocs, dedup_key=dedup_key,
        )
        nueva["telegram"] = {"status": "pending", "text": final_message, "attempts": 0}
        noticias_actualizadas.insert(0, nueva)

        # Actualizar estructuras de dedup en memoria para el resto del run
        published_links.add(item['link'])
        link_norm_pub = normalizar_url(item['link'])
        if link_norm_pub:
            published_links.add(link_norm_pub)
        if dedup_key:
            claves_publicadas.add(dedup_key)

        medio_counts[medio] = medio_counts.get(medio, 0) + 1
        count += 1

    # ── Dedup retroactivo ─────────────────────────────────────────────────────
    # Limpia duplicados de alta confianza que se hayan colado en el historial
    # (misma historia con título reformulado por la IA, mismo CVE, etc.).
    noticias_actualizadas, dups = deduplicar_noticias(noticias_actualizadas)
    for dn in dups:
        logger.info(f"[Dedup retro] eliminada id{dn.get('id')} — {dn.get('titulo')!r} ({dn.get('fuente')})")

    # ── Reclasificación retroactiva ───────────────────────────────────────────
    # Las categorías del historial se asignaron con las reglas viejas (IA ganaba a
    # seguridad por orden de evaluación); esta pasada las corrige en el sitio.
    noticias_actualizadas, recats = reclasificar_noticias(noticias_actualizadas)
    for rid, antes, despues, tit in recats[:20]:
        logger.info(f"[Recategoriza] id{rid}: {antes} → {despues} — {tit!r}")
    if len(recats) > 20:
        logger.info(f"[Recategoriza] ... y {len(recats) - 20} más")

    # Keep unresolved delivery records even when trimming the public history.
    retained = []
    historical = 0
    for noticia in noticias_actualizadas:
        if noticia.get("telegram", {}).get("status", "sent") != "sent":
            retained.append(noticia)
        elif historical < MAX_HISTORIAL_NOTICIAS:
            retained.append(noticia)
            historical += 1
    noticias_actualizadas = retained

    # ── Persistencia + distribucion + resumen ─────────────────────────────────
    if count == 0 and not dups and not recats:
        logger.info("Sin noticias nuevas, duplicados ni categorías que corregir.")
        logger.info(f"=== Resumen descartes: {drop_stats} ===")
        _raise_problems(problems)
        return

    sha = commit_noticias(noticias_actualizadas, sha, nuevas=count)
    if telegram_down:
        logger.warning("Telegram no disponible en este run; las noticias nuevas quedan en cola")
    else:
        # Full rescan: reports stuck records again, plus any new send failure.
        sha, problems, _ = _drain_outbox(noticias_actualizadas, sha)
    logger.info(f"Publicadas: {count} | por medio: {dict(medio_counts)} | dups eliminados: {len(dups)}"
                f" | recategorizadas: {len(recats)}")
    logger.info(f"Descartes: {drop_stats}")
    # Fail the run (alert) only after everything else was collected and staged.
    _raise_problems(problems)

if __name__ == "__main__":
    try:
        job()
    except Exception as exc:
        logger.error("Job fallido (%s); revisar estados persistentes y logs anteriores", type(exc).__name__)
        raise SystemExit(1) from None
