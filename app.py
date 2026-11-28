"""
Servicio independiente: envía archivos y avisos de texto por WhatsApp (Twilio).
No comparte código ni base de datos con el bot. Guarda los archivos solo en
memoria unas horas, lo justo para que Twilio los descargue.

Variables (Railway): TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_WA_NUMBER,
INFORME_PDF_TOKEN. Opcional: DESTINO (por defecto +34690875940).

Todos los POST admiten "destino" opcional (si no viene se usa DESTINO; a los
números de 9 cifras se les añade +34).

POST /enviar          cabecera X-Api-Token; JSON {"pdf_base64", "nombre", "destino"?}
POST /enviar-texto    cabecera X-Api-Token; JSON {"texto", "destino"?}  (aviso de OT nuevas)
POST /enviar-archivo  cabecera X-Api-Token; cualquier archivo admitido (máx. 16 MB)
                      JSON {"archivo_base64", "nombre", "destino"?, "texto"?}
                      o multipart con el campo "archivo" (+ "nombre", "destino", "texto" opcionales)
                      "texto" se envía como pie del archivo.
GET  /estado/<sid>    cabecera X-Api-Token; estado de entrega en Twilio
GET  /archivo/<clave>/<nombre>  sirve el archivo a Twilio (clave aleatoria)
GET  /pdf/<clave>/<nombre>      igual que /archivo (se mantiene por compatibilidad)
GET  /health
"""
import base64, binascii, hmac, os, re, secrets, threading, time
from flask import Flask, Response, request

app = Flask(__name__)
# Margen para el base64 (+33 %) y el resto del JSON/multipart.
app.config['MAX_CONTENT_LENGTH'] = 24 * 1024 * 1024

_ARCHIVOS = {}           # clave -> (timestamp, nombre, mimetype, bytes)
_LOCK = threading.Lock()
RETENCION = 6 * 3600
MAX_BYTES = 10 * 1024 * 1024          # /enviar (PDF), como hasta ahora
MAX_BYTES_ARCHIVO = 16 * 1024 * 1024  # /enviar-archivo (límite de WhatsApp)
MAX_TEXTO = 1500

TIPOS = {
    'pdf': 'application/pdf',
    'jpg': 'image/jpeg',
    'jpeg': 'image/jpeg',
    'png': 'image/png',
    'mp3': 'audio/mpeg',
    'ogg': 'audio/ogg',
    'amr': 'audio/amr',
    'aac': 'audio/aac',
    'm4a': 'audio/mp4',
    'mp4': 'video/mp4',
    'doc': 'application/msword',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'xls': 'application/vnd.ms-excel',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'ppt': 'application/vnd.ms-powerpoint',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'txt': 'text/plain; charset=utf-8',
}
# Comprobación básica del contenido para los tipos con firma clara.
FIRMAS = {
    'pdf': (b'%PDF',),
    'jpg': (b'\xff\xd8\xff',),
    'jpeg': (b'\xff\xd8\xff',),
    'png': (b'\x89PNG\r\n\x1a\n',),
}


@app.errorhandler(413)
def demasiado_grande(_e):
    return {'error': 'archivo demasiado grande (máximo 16 MB)'}, 413


def _auth():
    token = os.environ.get('INFORME_PDF_TOKEN', '')
    if not token:
        return {'error': 'falta INFORME_PDF_TOKEN'}, 503
    if not hmac.compare_digest(request.headers.get('X-Api-Token', '').encode(), token.encode()):
        return {'error': 'no autorizado'}, 401
    return None


def _twilio():
    from twilio.rest import Client
    return Client(os.environ['TWILIO_ACCOUNT_SID'], os.environ['TWILIO_AUTH_TOKEN'])


def _destino(valor):
    """Devuelve el número en formato +XXXXXXXX, o None si no es válido.
    Sin valor -> DESTINO. 9 cifras -> +34. 00XX... -> +XX..."""
    valor = str(valor or '').strip()
    if not valor:
        valor = os.environ.get('DESTINO', '+34690875940')
    if valor.lower().startswith('whatsapp:'):
        valor = valor[len('whatsapp:'):]
    valor = re.sub(r'[\s().-]', '', valor)
    if valor.startswith('00'):
        valor = '+' + valor[2:]
    if re.fullmatch(r'\d{9}', valor):
        return '+34' + valor
    if re.fullmatch(r'\+\d{8,15}', valor):
        return valor
    return None


def _nombre_seguro(nombre, por_defecto):
    nombre = re.sub(r'[^A-Za-z0-9._-]', '_', str(nombre or '').strip())
    nombre = nombre.lstrip('.')[-100:] or por_defecto
    return nombre


def _extension(nombre):
    return nombre.rsplit('.', 1)[-1].lower() if '.' in nombre else ''


def _guardar(nombre, mimetype, datos):
    """Guarda el archivo en memoria y devuelve la URL pública para Twilio."""
    clave = secrets.token_urlsafe(24)
    ahora = time.time()
    with _LOCK:
        for k in [k for k, v in _ARCHIVOS.items() if ahora - v[0] > RETENCION]:
            _ARCHIVOS.pop(k, None)
        _ARCHIVOS[clave] = (ahora, nombre, mimetype, datos)
    dominio = os.environ.get('RAILWAY_PUBLIC_DOMAIN') or request.host
    return f'https://{dominio}/archivo/{clave}/{nombre}'


def _mandar(destino, body=None, media_url=None):
    kwargs = {'from_': os.environ.get('TWILIO_WA_NUMBER', ''), 'to': f'whatsapp:{destino}'}
    if body:
        kwargs['body'] = body[:MAX_TEXTO]
    if media_url:
        kwargs['media_url'] = [media_url]
    try:
        msg = _twilio().messages.create(**kwargs)
    except Exception as e:
        return {'error': f'Twilio: {e}', 'code': getattr(e, 'code', None)}, 502
    return {'status': str(msg.status), 'sid': msg.sid, 'destino': destino}, 200


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.post('/enviar')
def enviar():
    err = _auth()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    try:
        pdf = base64.b64decode(str(data.get('pdf_base64', '')))
    except Exception:
        return {'error': 'pdf_base64 no válido'}, 400
    if not pdf.startswith(b'%PDF'):
        return {'error': 'el archivo no es un PDF'}, 400
    if len(pdf) > MAX_BYTES:
        return {'error': 'PDF demasiado grande'}, 413
    destino = _destino(data.get('destino'))
    if not destino:
        return {'error': 'destino no válido'}, 400
    nombre = re.sub(r'[^A-Za-z0-9._-]', '_', str(data.get('nombre') or 'informe.pdf'))[:100]
    if not nombre.lower().endswith('.pdf'):
        nombre += '.pdf'
    return _mandar(destino, media_url=_guardar(nombre, TIPOS['pdf'], pdf))


@app.post('/enviar-texto')
def enviar_texto():
    """Añadido para el aviso de OT nuevas: manda un mensaje de texto (sin PDF)."""
    err = _auth()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    texto = str(data.get('texto') or '').strip()
    if not texto:
        return {'error': 'falta texto'}, 400
    destino = _destino(data.get('destino'))
    if not destino:
        return {'error': 'destino no válido'}, 400
    return _mandar(destino, body=texto)


@app.post('/enviar-archivo')
def enviar_archivo():
    err = _auth()
    if err:
        return err
    subido = request.files.get('archivo')
    if subido is not None:
        # multipart/form-data
        datos = subido.read()
        campos = request.form
        nombre = campos.get('nombre') or subido.filename
    else:
        campos = request.get_json(silent=True) or {}
        b64 = str(campos.get('archivo_base64') or '')
        if ',' in b64[:100] and b64.startswith('data:'):
            b64 = b64.split(',', 1)[1]          # admite "data:...;base64,XXXX"
        try:
            datos = base64.b64decode(b64, validate=True)
        except (binascii.Error, ValueError):
            return {'error': 'archivo_base64 no válido'}, 400
        nombre = campos.get('nombre')
    if not datos:
        return {'error': 'falta el archivo ("archivo_base64" en JSON o campo "archivo" en multipart)'}, 400
    if len(datos) > MAX_BYTES_ARCHIVO:
        return {'error': 'archivo demasiado grande (máximo 16 MB)'}, 413
    if not nombre:
        return {'error': 'falta nombre (con extensión)'}, 400
    nombre = _nombre_seguro(nombre, 'archivo')
    ext = _extension(nombre)
    if ext not in TIPOS:
        return {'error': f'tipo no admitido: .{ext or "?"}',
                'admitidos': sorted(TIPOS)}, 415
    firmas = FIRMAS.get(ext)
    if firmas and not datos.startswith(firmas):
        return {'error': f'el contenido no corresponde a un .{ext}'}, 400
    destino = _destino(campos.get('destino'))
    if not destino:
        return {'error': 'destino no válido'}, 400
    texto = str(campos.get('texto') or '').strip()
    return _mandar(destino, body=texto or None, media_url=_guardar(nombre, TIPOS[ext], datos))


@app.get('/estado/<sid>')
def estado(sid):
    err = _auth()
    if err:
        return err
    try:
        m = _twilio().messages(sid).fetch()
    except Exception as e:
        return {'error': str(e)}, 502
    return {'status': str(m.status), 'error_code': m.error_code, 'error_message': m.error_message}


@app.get('/archivo/<clave>/<nombre>')
@app.get('/pdf/<clave>/<nombre>')
def servir(clave, nombre):
    with _LOCK:
        item = _ARCHIVOS.get(clave)
    if not item or time.time() - item[0] > RETENCION:
        return 'No encontrado', 404
    return Response(item[3], headers={
        'Content-Type': item[2],
        'Content-Disposition': f'inline; filename="{item[1]}"'})
