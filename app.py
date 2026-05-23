"""
INSPECTORIA v11.0 — Búsqueda semántica en normas técnicas
Listo para despliegue en Railway / Render / cualquier PaaS
"""

import os, sys, re, threading, hashlib, time, logging
from flask import Flask, request, jsonify, render_template, make_response
from functools import wraps
import sqlite3
from datetime import datetime
from collections import defaultdict
from math import log

# ── Logging ───────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler()]
)
logger = logging.getLogger('inspectoria')

# ── Rutas ─────────────────────────────────────────────────────
BASE_DIR                 = os.path.dirname(os.path.abspath(__file__))
RUTA_PDFS_NORMAS         = os.path.join(BASE_DIR, "normas_pdf")
RUTA_PDFS_CAPACITACIONES = os.path.join(BASE_DIR, "capacitaciones_pdf")
RUTA_DB                  = os.path.join(BASE_DIR, "inspectoria.db")
PORT                     = int(os.environ.get("PORT", 5000))
MAX_PREGUNTA             = 800
RATE_LIMIT               = 30   # solicitudes por minuto por IP
RATE_WINDOW              = 60

for r in [RUTA_PDFS_NORMAS, RUTA_PDFS_CAPACITACIONES]:
    os.makedirs(r, exist_ok=True)

# Auto-instalar pdfplumber si no está
try:
    import pdfplumber
except ImportError:
    import subprocess
    subprocess.run([sys.executable, "-m", "pip", "install", "pdfplumber", "--quiet"],
                   capture_output=True)
    import pdfplumber

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 0

_cache      = {'listo': False, 'cargando': False, 'progreso': []}
_rate_store : dict = defaultdict(list)
_rate_lock  = threading.Lock()


# ══════════════════════════════════════════════════════════════
#  SEGURIDAD
# ══════════════════════════════════════════════════════════════

@app.after_request
def security_headers(response):
    response.headers['X-Content-Type-Options']  = 'nosniff'
    response.headers['X-Frame-Options']         = 'DENY'
    response.headers['X-XSS-Protection']        = '1; mode=block'
    response.headers['Referrer-Policy']         = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy']      = 'geolocation=(), microphone=(), camera=()'
    response.headers['Content-Security-Policy'] = (
        "default-src 'self'; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src https://fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self';"
    )
    return response


def rate_limit(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        ip  = request.headers.get('X-Forwarded-For', request.remote_addr or 'unknown').split(',')[0].strip()
        now = time.time()
        with _rate_lock:
            ventana = [t for t in _rate_store[ip] if now - t < RATE_WINDOW]
            if len(ventana) >= RATE_LIMIT:
                logger.warning(f"Rate limit: {ip[:10]}…")
                resp = make_response(jsonify({'error': 'Demasiadas solicitudes. Espera un momento.'}), 429)
                resp.headers['Retry-After'] = str(RATE_WINDOW)
                return resp
            ventana.append(now)
            _rate_store[ip] = ventana
        return fn(*args, **kwargs)
    return wrapper


def sanitizar(texto: str, max_len: int = MAX_PREGUNTA) -> str:
    if not isinstance(texto, str):
        return ''
    texto = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', texto)
    texto = re.sub(r'\s+', ' ', texto).strip()
    return texto[:max_len]


def ip_hash(ip: str) -> str:
    return hashlib.sha256(ip.encode()).hexdigest()[:10]


# ══════════════════════════════════════════════════════════════
#  BASE DE DATOS
# ══════════════════════════════════════════════════════════════

def init_db():
    conn = sqlite3.connect(RUTA_DB)
    conn.executescript('''
        CREATE TABLE IF NOT EXISTS documentos (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            nombre         TEXT UNIQUE,
            tipo           TEXT,
            tiene_texto    INTEGER DEFAULT 0,
            num_paginas    INTEGER DEFAULT 0,
            fecha_indexado TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS chunks (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            documento_id INTEGER,
            pagina       INTEGER DEFAULT 0,
            texto        TEXT,
            FOREIGN KEY (documento_id) REFERENCES documentos(id)
        );
        CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(documento_id);
        CREATE TABLE IF NOT EXISTS consultas_log (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            ip_hash   TEXT,
            pregunta  TEXT,
            fuentes   TEXT,
            timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    ''')
    conn.commit()
    conn.close()


# ══════════════════════════════════════════════════════════════
#  INDEXACIÓN
# ══════════════════════════════════════════════════════════════

def extraer_texto_pdf(ruta):
    paginas = []
    try:
        with pdfplumber.open(ruta) as pdf:
            for i, page in enumerate(pdf.pages):
                t = (page.extract_text() or '').strip()
                if t:
                    paginas.append((i + 1, t))
    except Exception as e:
        logger.error(f"Error {ruta}: {e}")
    return paginas


def crear_chunks(paginas, size=1200, overlap=200):
    chunks = []
    for num, texto in paginas:
        words = texto.split()
        paso  = size - overlap
        for i in range(0, len(words), paso):
            frag = ' '.join(words[i:i + size])
            if len(frag) > 80:
                chunks.append((num, frag))
    return chunks


def indexar_pdfs():
    archivos = []
    for carpeta, tipo in [(RUTA_PDFS_NORMAS, 'norma'),
                          (RUTA_PDFS_CAPACITACIONES, 'capacitacion')]:
        if os.path.exists(carpeta):
            for f in os.listdir(carpeta):
                if f.lower().endswith('.pdf'):
                    archivos.append((os.path.join(carpeta, f), f, tipo))

    logger.info(f"Indexando {len(archivos)} PDFs…")
    conn = sqlite3.connect(RUTA_DB)
    c    = conn.cursor()
    ok, skip = [], []

    for ruta, nombre, tipo in archivos:
        paginas = extraer_texto_pdf(ruta)
        if not paginas:
            c.execute('INSERT OR REPLACE INTO documentos (nombre,tipo,tiene_texto,num_paginas,fecha_indexado) VALUES (?,?,0,0,?)',
                      (nombre, tipo, datetime.now()))
            conn.commit()
            skip.append(nombre)
            continue

        chunks = crear_chunks(paginas)
        c.execute('DELETE FROM chunks WHERE documento_id IN (SELECT id FROM documentos WHERE nombre=?)', (nombre,))
        c.execute('DELETE FROM documentos WHERE nombre=?', (nombre,))
        c.execute('INSERT INTO documentos (nombre,tipo,tiene_texto,num_paginas,fecha_indexado) VALUES (?,?,1,?,?)',
                  (nombre, tipo, len(paginas), datetime.now()))
        doc_id = c.lastrowid
        for num, texto in chunks:
            c.execute('INSERT INTO chunks (documento_id,pagina,texto) VALUES (?,?,?)', (doc_id, num, texto))
        conn.commit()
        ok.append(nombre)
        logger.info(f"✅ {nombre} — {len(chunks)} chunks")

    conn.close()
    _cache.update({'listo': True, 'cargando': False,
                   'progreso': [f'✅ {len(ok)} indexados, {len(skip)} sin texto']})
    logger.info("Indexación completa")


def inicializar():
    if _cache['listo'] or _cache['cargando']:
        return
    _cache['cargando'] = True
    init_db()
    conn  = sqlite3.connect(RUTA_DB)
    count = conn.execute('SELECT COUNT(*) FROM documentos WHERE tiene_texto=1').fetchone()[0]
    conn.close()
    if count == 0:
        threading.Thread(target=indexar_pdfs, daemon=True).start()
    else:
        _cache.update({'listo': True, 'cargando': False, 'progreso': ['✅ Listo']})


# ══════════════════════════════════════════════════════════════
#  BÚSQUEDA TF-IDF
# ══════════════════════════════════════════════════════════════

STOPWORDS = {
    'de','la','el','en','y','a','los','del','se','las','por','un','para',
    'con','una','su','al','lo','como','mas','pero','sus','le','ya','o',
    'fue','este','ha','si','sobre','ser','tiene','que','es','no','me',
    'mi','tu','nos','les','te','esto','eso','hay','son','era','cual',
    'cuando','donde','quien','porque','aunque'
}

def tokenizar(texto: str) -> list:
    t = texto.lower()
    t = re.sub(r'[^a-záéíóúüñ0-9\s]', ' ', t)
    return [w for w in t.split() if len(w) > 2 and w not in STOPWORDS]


def buscar(pregunta: str, top_k: int = 6):
    tokens_q = tokenizar(pregunta)
    if not tokens_q:
        return []

    conn = sqlite3.connect(RUTA_DB)
    rows = conn.execute(
        'SELECT c.texto, c.pagina, d.nombre FROM chunks c '
        'JOIN documentos d ON c.documento_id=d.id WHERE d.tiene_texto=1'
    ).fetchall()
    conn.close()

    if not rows:
        return []

    N  = len(rows)
    df : dict = defaultdict(int)
    tokenized = []
    for (texto, _, _) in rows:
        toks = set(tokenizar(texto))
        tokenized.append(toks)
        for t in toks:
            df[t] += 1

    scores = []
    for idx, (texto, pagina, nombre) in enumerate(rows):
        score = 0.0
        palabras = tokenizar(texto)
        total    = max(len(palabras), 1)
        for tok in tokens_q:
            if tok in tokenized[idx]:
                tf  = palabras.count(tok) / total
                idf = log((N + 1) / (df.get(tok, 0) + 1)) + 1
                score += tf * idf
        if score > 0:
            scores.append((score, texto, pagina, nombre))

    scores.sort(key=lambda x: x[0], reverse=True)
    return scores[:top_k]


# ══════════════════════════════════════════════════════════════
#  RUTAS
# ══════════════════════════════════════════════════════════════

@app.route('/')
def index():
    inicializar()
    return render_template('index.html')


@app.route('/api/estado')
def estado():
    conn   = sqlite3.connect(RUTA_DB)
    normas = conn.execute('SELECT COUNT(*) FROM documentos WHERE tipo="norma" AND tiene_texto=1').fetchone()[0]
    caps   = conn.execute('SELECT COUNT(*) FROM documentos WHERE tipo="capacitacion" AND tiene_texto=1').fetchone()[0]
    escan  = conn.execute('SELECT COUNT(*) FROM documentos WHERE tiene_texto=0').fetchone()[0]
    conn.close()
    return jsonify({'listo': _cache['listo'], 'normas': normas,
                    'capacitaciones': caps, 'escaneados': escan,
                    'progreso': _cache['progreso'][-5:]})


@app.route('/api/consulta', methods=['POST'])
@rate_limit
def consulta():
    data     = request.get_json(silent=True) or {}
    pregunta = sanitizar(data.get('pregunta', ''))
    if not pregunta:
        return jsonify({'error': 'Consulta vacía'}), 400
    if not _cache['listo']:
        return jsonify({'error': 'El sistema aún está indexando. Espera un momento.'}), 503

    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '?').split(',')[0].strip()
    logger.info(f"Consulta [{ip_hash(ip)}]: {pregunta[:80]}")

    resultados  = buscar(pregunta)
    fuentes     = []
    fragmentos  = []
    vistos      = set()

    for score, texto, pagina, nombre in resultados:
        if nombre not in fuentes:
            fuentes.append(nombre)
        clave = (nombre, pagina)
        if clave not in vistos:
            vistos.add(clave)
            fragmentos.append({'documento': nombre, 'pagina': pagina,
                                'extracto': texto[:700], 'score': round(score, 4)})

    conn = sqlite3.connect(RUTA_DB)
    conn.execute('INSERT INTO consultas_log (ip_hash,pregunta,fuentes,timestamp) VALUES (?,?,?,?)',
                 (ip_hash(ip), pregunta[:200], ','.join(fuentes[:5]), datetime.now()))
    conn.commit()
    conn.close()

    return jsonify({'pregunta': pregunta, 'fragmentos': fragmentos,
                    'fuentes': fuentes, 'total': len(fragmentos)})


@app.route('/api/reindexar', methods=['POST'])
@rate_limit
def reindexar():
    conn = sqlite3.connect(RUTA_DB)
    conn.execute('DELETE FROM chunks')
    conn.execute('DELETE FROM documentos')
    conn.commit()
    conn.close()
    _cache.update({'listo': False, 'cargando': False, 'progreso': []})
    inicializar()
    return jsonify({'ok': True})


@app.route('/api/documentos')
def listar_documentos():
    conn = sqlite3.connect(RUTA_DB)
    docs = conn.execute(
        'SELECT nombre,tipo,tiene_texto,num_paginas,fecha_indexado FROM documentos ORDER BY tipo,nombre'
    ).fetchall()
    conn.close()
    return jsonify([{'nombre': d[0], 'tipo': d[1], 'tiene_texto': bool(d[2]),
                     'paginas': d[3], 'fecha': d[4]} for d in docs])


# ══════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════

if __name__ == '__main__':
    print("=" * 60)
    print("🔍 INSPECTORIA v11.0")
    print(f"   Puerto: {PORT}")
    print("=" * 60)
    inicializar()
    app.run(host='0.0.0.0', port=PORT, debug=False)
