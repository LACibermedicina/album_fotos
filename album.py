#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Álbum de Fotos — aplicativo standalone (servidor local + interface web).

Uso:
    python album.py                      # abre no navegador em http://127.0.0.1:8765
    python album.py --dir "D:/Fotos"     # define a pasta de mídia
    python album.py --lan                # permite acesso de outros aparelhos da rede
    python album.py --port 9000 --no-browser

Requisitos: Python 3.8+ (somente biblioteca padrão).
Opcionais:  Pillow (miniaturas rápidas de fotos), pillow-heif (fotos HEIC do iPhone),
            ffmpeg no PATH (miniaturas de vídeos).

Todos os dados (configurações, usuários, álbuns, favoritos, índice de mídia, registro)
ficam em ./album_dados/album.db e são mantidos entre sessões e para todos os usuários.
"""
import argparse, datetime, hashlib, hmac, io, json, mimetypes, os, re, secrets, shutil, socket
import sqlite3, struct, subprocess, sys, tempfile, threading, time, traceback, urllib.parse, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from PIL import Image, ImageOps
    HAS_PIL = True
    try:
        import pillow_heif  # type: ignore
        pillow_heif.register_heif_opener()
    except Exception:
        pass
except Exception:
    HAS_PIL = False

FFMPEG = shutil.which('ffmpeg')
SIPS = shutil.which('sips') if sys.platform == 'darwin' else None  # conversor nativo do macOS (HEIC etc.)
VERSION = '1.0.0'
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, 'frozen', False) else __file__))

IMG_EXT = {'.jpg', '.jpeg', '.jpe', '.png', '.gif', '.webp', '.bmp', '.avif', '.heic', '.heif', '.tif', '.tiff'}
VID_EXT = {'.mp4', '.m4v', '.mov', '.webm', '.ogv', '.mkv', '.3gp', '.avi', '.mts', '.m2ts', '.wmv'}
CONVERT_EXT = {'.heic', '.heif', '.tif', '.tiff'}
MIME_OVERRIDE = {'.mov': 'video/mp4', '.m4v': 'video/mp4', '.mkv': 'video/webm', '.3gp': 'video/3gpp',
                 '.heic': 'image/heic', '.heif': 'image/heif', '.avif': 'image/avif', '.webp': 'image/webp',
                 '.mts': 'video/mp2t', '.m2ts': 'video/mp2t', '.ogv': 'video/ogg', '.webm': 'video/webm'}

DEFAULTS = {
    'app_title': 'Meu Álbum',
    'media_dir': '',
    'allow_registration': '1',
    'include_subdirs': '1',
    'exclude_dirs': '@eaDir,.thumbnails,$RECYCLE.BIN,System Volume Information',
    'scan_interval': '300',
    'thumb_size': '360',
    'organize_pattern': '{Y}/{m}',
    'organize_dest': '',
    'upload_policy': 'all',              # quem pode enviar: off | admin | all
    'upload_pattern': 'Enviadas/{Y}/{m}', # subpasta (dentro da pasta de mídia) onde os envios são gravados
    'upload_max_mb': '2048',
}
PREF_DEFAULTS = {'theme': 'dark', 'grid': 'm', 'group_by': 'month', 'sort': 'desc',
                 'slideshow': '4', 'show_names': '0'}
PREF_VALID = {'theme': {'dark', 'light', 'auto'}, 'grid': {'s', 'm', 'l'}, 'group_by': {'day', 'month', 'year'},
              'sort': {'asc', 'desc'}, 'show_names': {'0', '1'}}

SCHEMA = """
CREATE TABLE IF NOT EXISTS config(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE COLLATE NOCASE, pw TEXT, salt TEXT,
    role TEXT DEFAULT 'user', active INTEGER DEFAULT 1, created INTEGER, last_login INTEGER);
CREATE TABLE IF NOT EXISTS prefs(user_id INTEGER, key TEXT, value TEXT, PRIMARY KEY(user_id, key));
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER, expires INTEGER);
CREATE TABLE IF NOT EXISTS media(id INTEGER PRIMARY KEY, path TEXT UNIQUE, name TEXT, kind TEXT, size INTEGER,
    mtime REAL, taken TEXT, src TEXT, added INTEGER);
CREATE INDEX IF NOT EXISTS ix_media_taken ON media(taken);
CREATE TABLE IF NOT EXISTS favorites(user_id INTEGER, media_id INTEGER, PRIMARY KEY(user_id, media_id));
CREATE TABLE IF NOT EXISTS albums(id INTEGER PRIMARY KEY, name TEXT, owner INTEGER, shared INTEGER DEFAULT 1, created INTEGER);
CREATE TABLE IF NOT EXISTS album_items(album_id INTEGER, media_id INTEGER, added INTEGER, PRIMARY KEY(album_id, media_id));
CREATE TABLE IF NOT EXISTS log(id INTEGER PRIMARY KEY, ts INTEGER, user TEXT, action TEXT, detail TEXT);
"""


def now():
    return int(time.time())


def fmt_local(ts):
    return datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')


# ---------------------------------------------------------------- datas (EXIF / vídeo / nome)
DT_RE = re.compile(r'(\d{4})[:\-/](\d{2})[:\-/](\d{2})[ T](\d{2}):(\d{2}):(\d{2})')
FN_RE = re.compile(r'(?<!\d)(19[7-9]\d|20\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])'
                   r'(?:(?:\s+at\s+|[-_ T.])?([01]\d|2[0-3])[-_.:h]?([0-5]\d)[-_.:m]?([0-5]\d))?')


def valid_dt(y, mo, d, h=0, mi=0, s=0):
    try:
        y, mo, d, h, mi, s = map(int, (y, mo, d, h, mi, s))
        if not (1970 <= y <= 2100):
            return None
        return datetime.datetime(y, mo, d, h, mi, s).strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return None


def norm_exif_dt(s):
    m = DT_RE.search(s or '')
    return valid_dt(*m.groups()) if m else None


def parse_tiff_date(t):
    if len(t) < 8:
        return None
    e = '<' if t[:2] == b'II' else '>' if t[:2] == b'MM' else None
    if not e:
        return None

    def ifd(off):
        out = {}
        if off <= 0 or off + 2 > len(t):
            return out
        n = struct.unpack(e + 'H', t[off:off + 2])[0]
        for i in range(min(n, 500)):
            p = off + 2 + i * 12
            if p + 12 > len(t):
                break
            tag, typ, cnt = struct.unpack(e + 'HHI', t[p:p + 8])
            out[tag] = (typ, cnt, t[p + 8:p + 12])
        return out

    def text(entry):
        typ, cnt, val = entry
        if cnt <= 4:
            s = val[:cnt]
        else:
            o = struct.unpack(e + 'I', val)[0]
            s = t[o:o + cnt]
        return s.split(b'\x00')[0].decode('ascii', 'ignore')

    i0 = ifd(struct.unpack(e + 'I', t[4:8])[0])
    cands = []
    if 0x8769 in i0:
        ex = ifd(struct.unpack(e + 'I', i0[0x8769][2])[0])
        for tg in (0x9003, 0x9004):
            if tg in ex:
                cands.append(text(ex[tg]))
    if 0x0132 in i0:
        cands.append(text(i0[0x0132]))
    for c in cands:
        d = norm_exif_dt(c)
        if d:
            return d
    return None


def exif_date_jpeg(path):
    with open(path, 'rb') as f:
        if f.read(2) != b'\xff\xd8':
            return None
        for _ in range(64):
            b = f.read(1)
            while b and b != b'\xff':
                b = f.read(1)
            while b == b'\xff':
                b = f.read(1)
            if not b:
                return None
            marker = b[0]
            if marker in (0xD9, 0xDA):
                return None
            raw = f.read(2)
            if len(raw) < 2:
                return None
            ln = struct.unpack('>H', raw)[0]
            if marker == 0xE1:
                data = f.read(ln - 2)
                if data[:6] == b'Exif\x00\x00':
                    d = parse_tiff_date(data[6:])
                    if d:
                        return d
            else:
                f.seek(ln - 2, 1)
    return None


def pil_exif_date(path):
    with Image.open(path) as im:
        ex = im.getexif()
        vals = []
        try:
            sub = ex.get_ifd(0x8769)
            vals += [sub.get(0x9003), sub.get(0x9004)]
        except Exception:
            pass
        vals.append(ex.get(0x0132))
        for v in vals:
            if isinstance(v, bytes):
                v = v.decode('ascii', 'ignore')
            d = norm_exif_dt(v) if v else None
            if d:
                return d
    return None


def mp4_date(path):
    with open(path, 'rb') as f:
        size = os.fstat(f.fileno()).st_size

        def find(start, end, name):
            pos = start
            while pos + 8 <= end:
                f.seek(pos)
                h = f.read(8)
                if len(h) < 8:
                    return None
                sz, typ = struct.unpack('>I4s', h)
                hl = 8
                if sz == 1:
                    sz = struct.unpack('>Q', f.read(8))[0]
                    hl = 16
                elif sz == 0:
                    sz = end - pos
                if sz < hl:
                    return None
                if typ == name:
                    return pos + hl, pos + sz
                pos += sz
            return None

        moov = find(0, size, b'moov')
        if not moov:
            return None
        mv = find(moov[0], moov[1], b'mvhd')
        if not mv:
            return None
        f.seek(mv[0])
        ver = f.read(4)[0]
        ct = struct.unpack('>Q', f.read(8))[0] if ver == 1 else struct.unpack('>I', f.read(4))[0]
        ts = ct - 2082844800
        if ts < 315532800 or ts > time.time() + 86400 * 366:
            return None
        return fmt_local(ts)


def date_from_name(name):
    m = FN_RE.search(name)
    if not m:
        return None
    g = [x or 0 for x in m.groups()]
    return valid_dt(*g)


def extract_date(full, kind, name, mtime):
    ext = os.path.splitext(name)[1].lower()
    try:
        if kind == 'image':
            d = None
            if ext in ('.jpg', '.jpeg', '.jpe'):
                d = exif_date_jpeg(full)
            if not d and HAS_PIL and ext not in ('.gif', '.bmp'):
                d = pil_exif_date(full)
            if d:
                return d, 'exif'
        elif ext in ('.mp4', '.mov', '.m4v', '.3gp'):
            d = mp4_date(full)
            if d:
                return d, 'video'
    except Exception:
        pass
    d = date_from_name(name)
    if d:
        return d, 'nome'
    return fmt_local(mtime), 'arquivo'


# ---------------------------------------------------------------- app Fotos do Mac
def mac_photos_library():
    """Pacote da biblioteca do app Fotos do macOS (~/Pictures/*.photoslibrary) ou None."""
    pics = os.path.expanduser('~/Pictures')
    try:
        cands = [os.path.join(pics, d) for d in os.listdir(pics) if d.endswith('.photoslibrary')]
    except OSError:
        return None
    cands.sort(key=lambda p: (os.path.basename(p) != 'Photos Library.photoslibrary', p.lower()))
    return cands[0] if cands else None


def photos_originals(lib):
    """Pasta dos arquivos originais dentro da biblioteca (macOS 10.15+: originals; antigos: Masters)."""
    for sub in ('originals', 'Masters'):
        p = os.path.join(lib, sub)
        if os.path.isdir(p):
            return p
    return os.path.join(lib, 'originals')


def photoslibrary_of(path):
    """Se o caminho está dentro de um pacote .photoslibrary, devolve o pacote."""
    p = os.path.abspath(path or '/')
    while True:
        if p.lower().endswith('.photoslibrary'):
            return p
        n = os.path.dirname(p)
        if n == p:
            return None
        p = n


def read_photos_db(lib):
    """Lê o Photos.sqlite da biblioteca (numa cópia temporária, sem tocar no original).
    Retorna {caminho_relativo_em_originals: (nome_original, data_local, oculta_ou_lixeira, favorita)}."""
    src = os.path.join(lib, 'database', 'Photos.sqlite')
    if not os.path.isfile(src):
        return {}
    tmpd = tempfile.mkdtemp(prefix='album_fotos_')
    try:
        for suf in ('', '-wal', '-shm'):
            if os.path.exists(src + suf):
                shutil.copy2(src + suf, os.path.join(tmpd, 'p.sqlite' + suf))
        con = sqlite3.connect(os.path.join(tmpd, 'p.sqlite'))
        tabs = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        at = 'ZASSET' if 'ZASSET' in tabs else 'ZGENERICASSET' if 'ZGENERICASSET' in tabs else None
        if not at:
            return {}
        cols = {r[1] for r in con.execute(f'PRAGMA table_info({at})')}
        if 'ZFILENAME' not in cols:
            return {}
        col = lambda n, d='0': f'a.{n}' if n in cols else d
        join, orig = '', 'NULL'
        if 'ZADDITIONALASSETATTRIBUTES' in tabs:
            acols = {r[1] for r in con.execute('PRAGMA table_info(ZADDITIONALASSETATTRIBUTES)')}
            if {'ZORIGINALFILENAME', 'ZASSET'} <= acols:
                join, orig = 'LEFT JOIN ZADDITIONALASSETATTRIBUTES aa ON aa.ZASSET = a.Z_PK', 'aa.ZORIGINALFILENAME'
        sql = (f"SELECT {col('ZDIRECTORY', 'NULL')}, a.ZFILENAME, {orig}, {col('ZDATECREATED', 'NULL')}, "
               f"{col('ZTRASHEDSTATE')}, {col('ZHIDDEN')}, {col('ZFAVORITE')} FROM {at} a {join}")
        out = {}
        for d, fn, on, dc, tr, hid, fav in con.execute(sql):
            if not fn:
                continue
            taken = None
            if dc is not None:
                try:
                    taken = fmt_local(float(dc) + 978307200)  # Core Data: segundos desde 2001-01-01 UTC
                except Exception:
                    pass
            out[f'{d}/{fn}' if d else fn] = (on or None, taken, bool(tr) or bool(hid), bool(fav))
        con.close()
        return out
    except Exception:
        traceback.print_exc()
        return {}
    finally:
        shutil.rmtree(tmpd, ignore_errors=True)


# ---------------------------------------------------------------- banco de dados
class DB:
    def __init__(self, path):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute('PRAGMA journal_mode=WAL')
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def q(self, sql, args=(), one=False):
        with self.lock:
            rows = self.conn.execute(sql, args).fetchall()
        if one:
            return rows[0] if rows else None
        return rows

    def x(self, sql, args=()):
        with self.lock:
            cur = self.conn.execute(sql, args)
            self.conn.commit()
            return cur

    def many(self, sql, seq):
        with self.lock:
            self.conn.executemany(sql, seq)
            self.conn.commit()


class ApiError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code, self.msg = code, msg


def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    return hashlib.pbkdf2_hmac('sha256', pw.encode('utf-8'), bytes.fromhex(salt), 200_000).hex(), salt


def sips_convert(src, dst, size=None):
    """Converte uma imagem para JPEG com o sips do macOS (lê HEIC sem precisar de Pillow)."""
    cmd = [SIPS, '-s', 'format', 'jpeg', '-s', 'formatOptions', '85']
    if size:
        cmd += ['-Z', str(size)]
    subprocess.run(cmd + [src, '--out', dst], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
    return os.path.exists(dst) and os.path.getsize(dst) > 0


def human_size(n):
    for u in ('B', 'KB', 'MB', 'GB', 'TB'):
        if n < 1024 or u == 'TB':
            return f'{n:.0f} {u}' if u == 'B' else f'{n:.1f} {u}'
        n /= 1024


# ---------------------------------------------------------------- aplicação
class App:
    def __init__(self, data_dir):
        os.makedirs(data_dir, exist_ok=True)
        self.data_dir = data_dir
        self.thumb_dir = os.path.join(data_dir, 'miniaturas')
        os.makedirs(self.thumb_dir, exist_ok=True)
        self.db = DB(os.path.join(data_dir, 'album.db'))
        for k, v in DEFAULTS.items():
            self.db.x('INSERT OR IGNORE INTO config VALUES(?,?)', (k, v))
        self.fs_lock = threading.Lock()
        self.thumb_sem = threading.Semaphore(3)
        self.scan_status = {'running': False, 'found': 0, 'added': 0, 'updated': 0, 'removed': 0,
                            'started': 0, 'finished': 0, 'error': '', 'changed': False}
        self.org_status = {'running': False, 'total': 0, 'done': 0, 'errors': 0, 'mode': '', 'last_error': '',
                           'finished': 0}

    # config
    def cfg(self, k):
        r = self.db.q('SELECT value FROM config WHERE key=?', (k,), one=True)
        return r['value'] if r else DEFAULTS.get(k, '')

    def set_cfg(self, k, v):
        self.db.x('INSERT OR REPLACE INTO config VALUES(?,?)', (k, str(v)))

    def all_cfg(self):
        d = dict(DEFAULTS)
        d.update({r['key']: r['value'] for r in self.db.q('SELECT key, value FROM config')})
        return d

    def prefs(self, uid):
        d = dict(PREF_DEFAULTS)
        d.update({r['key']: r['value'] for r in self.db.q('SELECT key, value FROM prefs WHERE user_id=?', (uid,))})
        return d

    def log(self, user, action, detail=''):
        self.db.x('INSERT INTO log(ts, user, action, detail) VALUES(?,?,?,?)', (now(), user or '', action, detail))
        if secrets.randbelow(50) == 0:
            self.db.x('DELETE FROM log WHERE id < (SELECT MAX(id) - 5000 FROM log)')

    def no_users(self):
        return self.db.q('SELECT COUNT(*) c FROM users', one=True)['c'] == 0

    def root(self):
        return self.cfg('media_dir')

    # usuários / sessões
    def create_user(self, username, password, role='user'):
        username = (username or '').strip()
        if not re.fullmatch(r'[\w.\-@]{3,32}', username):
            raise ApiError(400, 'Nome de usuário inválido (3 a 32 letras, números, . - _ @).')
        if len(password or '') < 4:
            raise ApiError(400, 'A senha precisa ter pelo menos 4 caracteres.')
        if self.db.q('SELECT id FROM users WHERE username=?', (username,), one=True):
            raise ApiError(409, 'Esse nome de usuário já existe.')
        h, s = hash_pw(password)
        cur = self.db.x('INSERT INTO users(username, pw, salt, role, created) VALUES(?,?,?,?,?)',
                        (username, h, s, role, now()))
        return cur.lastrowid

    def new_session(self, uid):
        tok = secrets.token_urlsafe(32)
        self.db.x('DELETE FROM sessions WHERE expires < ?', (now(),))
        self.db.x('INSERT INTO sessions VALUES(?,?,?)', (tok, uid, now() + 30 * 86400))
        self.db.x('UPDATE users SET last_login=? WHERE id=?', (now(), uid))
        return tok

    # escaneamento
    def start_scan(self, who='sistema'):
        if self.scan_status['running'] or self.org_status['running']:
            return False
        self.scan_status.update(running=True)
        threading.Thread(target=self._scan, args=(who,), daemon=True).start()
        return True

    def _scan(self, who):
        st = self.scan_status
        st.update(found=0, added=0, updated=0, removed=0, started=now(), error='', changed=False)
        try:
            with self.fs_lock:
                root = self.root()
                if not root or not os.path.isdir(root):
                    st['error'] = 'Pasta de mídia não definida ou inexistente.'
                    return
                subdirs = self.cfg('include_subdirs') == '1'
                excl = {x.strip().lower() for x in self.cfg('exclude_dirs').split(',') if x.strip()}
                existing = {r['path']: (r['size'], r['mtime'], r['id'])
                            for r in self.db.q('SELECT id, path, size, mtime FROM media')}
                seen, ins, upd, walk_err = set(), [], [], []
                lib = photoslibrary_of(root)          # biblioteca do app Fotos do Mac?
                pmeta = read_photos_db(lib) if lib else {}

                def flush():
                    if ins:
                        self.db.many('INSERT OR IGNORE INTO media(path, name, kind, size, mtime, taken, src, added) '
                                     'VALUES(?,?,?,?,?,?,?,?)', ins)
                        ins.clear()
                    if upd:
                        self.db.many('UPDATE media SET size=?, mtime=?, taken=?, src=?, name=? WHERE id=?', upd)
                        upd.clear()

                for dirpath, dirnames, filenames in os.walk(root, onerror=walk_err.append):
                    if subdirs:
                        dirnames[:] = [d for d in dirnames if not d.startswith('.') and d.lower() not in excl]
                    else:
                        dirnames[:] = []
                    for fn in filenames:
                        if fn.startswith('.'):
                            continue
                        ext = os.path.splitext(fn)[1].lower()
                        kind = 'image' if ext in IMG_EXT else 'video' if ext in VID_EXT else None
                        if not kind:
                            continue
                        full = os.path.join(dirpath, fn)
                        try:
                            s = os.stat(full)
                        except OSError:
                            continue
                        rel = os.path.relpath(full, root).replace(os.sep, '/')
                        meta = pmeta.get(rel) if pmeta else None
                        if pmeta and meta is None and re.search(r'_\d+\.mov$', fn, re.I):
                            continue                  # parte de vídeo de uma Live Photo
                        if meta and meta[2]:
                            continue                  # oculta ou na lixeira do app Fotos
                        seen.add(rel)
                        st['found'] += 1
                        ex = existing.get(rel)
                        if ex and ex[0] == s.st_size and abs(ex[1] - s.st_mtime) < 1:
                            continue
                        name = (meta[0] if meta and meta[0] else fn)
                        if meta and meta[1]:
                            taken, src = meta[1], 'fotos-mac'
                        else:
                            taken, src = extract_date(full, kind, fn, s.st_mtime)
                        if ex:
                            upd.append((s.st_size, s.st_mtime, taken, src, name, ex[2]))
                            st['updated'] += 1
                        else:
                            ins.append((rel, name, kind, s.st_size, s.st_mtime, taken, src, now()))
                            st['added'] += 1
                        if len(ins) + len(upd) >= 300:
                            flush()
                flush()
                if not seen and walk_err:
                    e0 = walk_err[0]
                    if lib and isinstance(e0, PermissionError):
                        raise PermissionError('Sem permissão para ler a biblioteca do app Fotos. No Mac, abra Ajustes do '
                                              'Sistema → Privacidade e Segurança → Acesso Total ao Disco e ative o '
                                              'Terminal (ou o Python); depois reinicie o álbum.')
                    raise e0
                gone = [v[2] for k, v in existing.items() if k not in seen]
                for i in range(0, len(gone), 500):
                    chunk = gone[i:i + 500]
                    marks = ','.join('?' * len(chunk))
                    self.db.x(f'DELETE FROM media WHERE id IN ({marks})', chunk)
                    self.db.x(f'DELETE FROM favorites WHERE media_id IN ({marks})', chunk)
                    self.db.x(f'DELETE FROM album_items WHERE media_id IN ({marks})', chunk)
                st['removed'] = len(gone)
                if pmeta:
                    self.sync_mac_favorites([k for k, v in pmeta.items() if v[3] and not v[2]])
                st['changed'] = bool(st['added'] or st['updated'] or st['removed'])
        except Exception as e:
            st['error'] = str(e)
            traceback.print_exc()
        finally:
            st['running'] = False
            st['finished'] = now()
            if st['changed'] or st['error'] or who != 'automático':
                det = st['error'] or f"{st['found']} itens · +{st['added']} novos · {st['updated']} atualizados · -{st['removed']} removidos"
                self.log(who, 'escaneamento', det)

    def sync_mac_favorites(self, rels):
        """Mantém o álbum compartilhado "Favoritas do app Fotos" igual às favoritas da biblioteca do Mac."""
        adm = self.db.q("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1", one=True)
        if not adm:
            return
        name = 'Favoritas do app Fotos'
        a = self.db.q('SELECT id FROM albums WHERE name=? ORDER BY id LIMIT 1', (name,), one=True)
        if not a:
            if not rels:
                return
            aid = self.db.x('INSERT INTO albums(name, owner, shared, created) VALUES(?,?,1,?)', (name, adm['id'], now())).lastrowid
        else:
            aid = a['id']
        ids = []
        for i in range(0, len(rels), 500):
            chunk = rels[i:i + 500]
            ids += [r['id'] for r in self.db.q(f"SELECT id FROM media WHERE path IN ({','.join('?' * len(chunk))})", chunk)]
        self.db.x('DELETE FROM album_items WHERE album_id=?', (aid,))
        self.db.many('INSERT OR IGNORE INTO album_items VALUES(?,?,?)', [(aid, i, now()) for i in ids])

    # miniaturas
    def full_path(self, r):
        root = self.root()
        if not root:
            raise ApiError(404, 'Biblioteca não configurada')
        rootr = os.path.realpath(root)
        full = os.path.realpath(os.path.join(rootr, r['path']))
        if not full.startswith(rootr + os.sep):
            raise ApiError(403, 'Acesso negado')
        if not os.path.isfile(full):
            raise ApiError(404, 'Arquivo não encontrado (rode um novo escaneamento)')
        return full

    def thumb(self, r, full):
        size = max(120, min(800, int(self.cfg('thumb_size') or 360)))
        out = os.path.join(self.thumb_dir, f"{r['id']}_{int(r['mtime'])}_{size}.jpg")
        if os.path.exists(out):
            return out
        if r['kind'] == 'image' and not (HAS_PIL or SIPS):
            return None
        if r['kind'] == 'video' and not FFMPEG:
            return None
        with self.thumb_sem:
            if os.path.exists(out):
                return out
            tmp = out + f'.{threading.get_ident()}.tmp.jpg'
            try:
                if r['kind'] == 'image':
                    ok = False
                    if HAS_PIL:
                        try:
                            with Image.open(full) as im:
                                try:
                                    im.draft('RGB', (size * 2, size * 2))
                                except Exception:
                                    pass
                                im = ImageOps.exif_transpose(im).convert('RGB')
                                im.thumbnail((size, size), getattr(Image, 'Resampling', Image).LANCZOS)
                                im.save(tmp, 'JPEG', quality=82)
                            ok = True
                        except Exception:
                            ok = False
                    if not ok and SIPS:
                        sips_convert(full, tmp, size)
                else:
                    for ss in ('1', '0'):
                        subprocess.run([FFMPEG, '-v', 'error', '-ss', ss, '-i', full, '-frames:v', '1', '-vf',
                                        f'scale={size}:{size}:force_original_aspect_ratio=decrease',
                                        '-f', 'image2', '-c:v', 'mjpeg', '-y', tmp],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60,
                                       creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                        if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                            break
                if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                    os.replace(tmp, out)
                    return out
            except Exception:
                pass
            finally:
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
        return None

    # organizador por data
    def plan_organize(self, dest, pattern):
        root = self.root()
        if not root or not os.path.isdir(root):
            raise ApiError(400, 'Pasta de mídia não configurada.')
        dest = os.path.abspath(dest or root)
        pattern = (pattern or '{Y}/{m}').strip().strip('/\\') or '{Y}/{m}'
        meses = ['01-Janeiro', '02-Fevereiro', '03-Março', '04-Abril', '05-Maio', '06-Junho', '07-Julho',
                 '08-Agosto', '09-Setembro', '10-Outubro', '11-Novembro', '12-Dezembro']
        plans, used = [], set()
        for r in self.db.q('SELECT id, path, name, taken FROM media ORDER BY taken'):
            t = r['taken'] or '1970-01-01'
            y, m, d = t[0:4], t[5:7], t[8:10]
            sub = pattern
            for k, v in (('{Y}', y), ('{y}', y[2:]), ('{m}', m), ('{d}', d), ('{M}', meses[int(m) - 1])):
                sub = sub.replace(k, v)
            parts = [p for p in re.split(r'[\\/]+', sub) if p and p not in ('.', '..')]
            src = os.path.join(root, r['path'])
            tgt = os.path.normpath(os.path.join(dest, *parts, r['name']))
            if os.path.normcase(tgt) == os.path.normcase(os.path.normpath(src)):
                continue
            base, ext = os.path.splitext(tgt)
            n = 1
            while os.path.exists(tgt) or os.path.normcase(tgt) in used:
                tgt = f'{base}_{n}{ext}'
                n += 1
            used.add(os.path.normcase(tgt))
            plans.append((r['id'], src, tgt))
        return root, dest, plans

    def run_organize(self, mode, plans, root, who):
        st = self.org_status
        rootr = os.path.realpath(root)
        src_dirs = set()
        try:
            with self.fs_lock:
                st.update(running=True, total=len(plans), done=0, errors=0, mode=mode, last_error='')
                for mid, src, tgt in plans:
                    try:
                        os.makedirs(os.path.dirname(tgt), exist_ok=True)
                        if mode == 'copy':
                            shutil.copy2(src, tgt)
                        else:
                            shutil.move(src, tgt)
                            src_dirs.add(os.path.dirname(src))
                            tr = os.path.realpath(tgt)
                            if tr.startswith(rootr + os.sep):
                                rel = os.path.relpath(tr, rootr).replace(os.sep, '/')
                                self.db.x('UPDATE media SET path=?, name=? WHERE id=?', (rel, os.path.basename(tgt), mid))
                            else:
                                self.db.x('DELETE FROM media WHERE id=?', (mid,))
                                self.db.x('DELETE FROM favorites WHERE media_id=?', (mid,))
                                self.db.x('DELETE FROM album_items WHERE media_id=?', (mid,))
                    except Exception as e:
                        st['errors'] += 1
                        st['last_error'] = f'{os.path.basename(src)}: {e}'
                    st['done'] += 1
                for d in sorted(src_dirs, key=len, reverse=True):
                    cur = os.path.realpath(d)
                    while cur.startswith(rootr + os.sep):
                        try:
                            if os.listdir(cur):
                                break
                            os.rmdir(cur)
                        except OSError:
                            break
                        cur = os.path.dirname(cur)
        finally:
            st['running'] = False
            st['finished'] = now()
            self.log(who, 'organização', f"{'cópia' if mode == 'copy' else 'movimentação'}: "
                                         f"{st['done'] - st['errors']} ok, {st['errors']} erros")
            self.start_scan(who)


APP: App = None  # type: ignore
ROUTES = []


def route(method, pattern, auth='user'):
    def deco(f):
        ROUTES.append((method, re.compile('^' + pattern + '$'), f, auth))
        return f
    return deco


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = 'AlbumFotos/' + VERSION
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_GET(self):
        self.dispatch('GET')

    def do_POST(self):
        self.dispatch('POST')

    def do_DELETE(self):
        self.dispatch('DELETE')

    def dispatch(self, method):
        u = urllib.parse.urlsplit(self.path)
        self.qs = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        self._body = None
        self.user = self.get_user()
        if method != 'GET':
            origin = self.headers.get('Origin')
            if origin and urllib.parse.urlsplit(origin).netloc != self.headers.get('Host'):
                return self.send_json({'error': 'Origem não permitida'}, 403)
        for m, rx, f, auth in ROUTES:
            if m != method:
                continue
            mt = rx.match(u.path)
            if not mt:
                continue
            try:
                if auth == 'user' and not self.user:
                    raise ApiError(401, 'Faça login para continuar.')
                if auth == 'admin' and (not self.user or self.user['role'] != 'admin'):
                    raise ApiError(403, 'Somente administradores.')
                return f(self, *mt.groups())
            except ApiError as e:
                return self.send_json({'error': e.msg}, e.code)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return
            except Exception as e:
                traceback.print_exc()
                return self.send_json({'error': f'Erro interno: {e}'}, 500)
        self.send_json({'error': 'Não encontrado'}, 404)

    # helpers
    def get_user(self):
        c = self.headers.get('Cookie') or ''
        m = re.search(r'(?:^|;\s*)sid=([\w\-]+)', c)
        if not m:
            return None
        return APP.db.q('SELECT u.id, u.username, u.role FROM sessions s JOIN users u ON u.id=s.user_id '
                        'WHERE s.token=? AND s.expires>? AND u.active=1', (m.group(1), now()), one=True)

    def body(self):
        if self._body is None:
            n = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(n) if n else b''
            try:
                self._body = json.loads(raw or b'{}')
            except Exception:
                raise ApiError(400, 'JSON inválido')
        return self._body

    def send_json(self, obj, code=200, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_bytes(self, data, ctype, cache='no-store'):
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        self.end_headers()
        self.wfile.write(data)

    def send_file(self, path, ctype, download_name=None, cache='private, max-age=3600', etag=None):
        if etag and self.headers.get('If-None-Match') == etag:
            self.send_response(304)
            self.send_header('ETag', etag)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        size = os.path.getsize(path)
        start, end, status = 0, size - 1, 200
        rng = self.headers.get('Range')
        if rng and size:
            m = re.match(r'bytes=(\d*)-(\d*)', rng)
            if m:
                a, b = m.groups()
                if a == '':
                    start = max(0, size - int(b or 0))
                else:
                    start = int(a)
                    end = int(b) if b else size - 1
                end = min(end, size - 1)
                if start > end:
                    self.send_response(416)
                    self.send_header('Content-Range', f'bytes */{size}')
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                status = 206
        self.send_response(status)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(end - start + 1))
        self.send_header('Accept-Ranges', 'bytes')
        self.send_header('Cache-Control', cache)
        if etag:
            self.send_header('ETag', etag)
        if status == 206:
            self.send_header('Content-Range', f'bytes {start}-{end}/{size}')
        if download_name:
            self.send_header('Content-Disposition',
                             "attachment; filename*=UTF-8''" + urllib.parse.quote(download_name))
        self.end_headers()
        try:
            with open(path, 'rb') as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(262144, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except OSError:
            pass

    def require_admin_or_setup(self):
        if not (APP.no_users() or (self.user and self.user['role'] == 'admin')):
            raise ApiError(403, 'Somente administradores.')


def default_media_dir():
    """Pasta padrão: a biblioteca do app Fotos do Mac, quando existir."""
    lib = mac_photos_library() if sys.platform == 'darwin' else None
    return photos_originals(lib) if lib else None


def set_cookie(tok, maxage=30 * 86400):
    return {'Set-Cookie': f'sid={tok}; Path=/; HttpOnly; SameSite=Lax; Max-Age={maxage}'}


def media_row(mid):
    r = APP.db.q('SELECT * FROM media WHERE id=?', (int(mid),), one=True)
    if not r:
        raise ApiError(404, 'Mídia não encontrada')
    return r


def album_visible(aid, user):
    a = APP.db.q('SELECT * FROM albums WHERE id=?', (int(aid),), one=True)
    if not a or (not a['shared'] and a['owner'] != user['id'] and user['role'] != 'admin'):
        raise ApiError(404, 'Álbum não encontrado')
    return a


def album_editable(aid, user):
    a = album_visible(aid, user)
    if a['owner'] != user['id'] and user['role'] != 'admin':
        raise ApiError(403, 'Somente o dono do álbum pode alterá-lo.')
    return a


# ---------------------------------------------------------------- rotas: página
@route('GET', '/', auth=None)
def r_index(h):
    h.send_bytes(INDEX_HTML.encode('utf-8'), 'text/html; charset=utf-8')


@route('GET', '/favicon.svg', auth=None)
def r_favicon(h):
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" '
           'fill="#f0a45a"/><path d="M14 46l12-14 8 9 6-7 10 12z" fill="#1a1006"/><circle cx="42" cy="22" r="5" '
           'fill="#1a1006"/></svg>')
    h.send_bytes(svg.encode(), 'image/svg+xml', 'max-age=86400')


# ---------------------------------------------------------------- rotas: estado e autenticação
@route('GET', '/api/state', auth=None)
def r_state(h):
    u = h.user
    h.send_json({
        'setup': APP.no_users(), 'title': APP.cfg('app_title'),
        'allow_registration': APP.cfg('allow_registration') == '1',
        'user': dict(u) if u else None, 'prefs': APP.prefs(u['id']) if u else None,
        'caps': {'pil': HAS_PIL or bool(SIPS), 'pillow': HAS_PIL, 'sips': bool(SIPS), 'ffmpeg': bool(FFMPEG)}, 'version': VERSION,
        'scan': APP.scan_status if u else None,
        'default_dir': (APP.root() or default_media_dir() or '') if APP.no_users() else None,
        'mac_library': bool(photoslibrary_of(APP.root())) if APP.root() else False,
        'upload': upload_info(u) if u else None,
    })


@route('POST', '/api/setup', auth=None)
def r_setup(h):
    if not APP.no_users():
        raise ApiError(409, 'O app já foi configurado.')
    b = h.body()
    md = (b.get('media_dir') or '').strip()
    if md and not os.path.isdir(md):
        raise ApiError(400, 'A pasta de mídia informada não existe.')
    uid = APP.create_user(b.get('username'), b.get('password'), 'admin')
    if b.get('title'):
        APP.set_cfg('app_title', b['title'].strip()[:60])
    if md:
        APP.set_cfg('media_dir', os.path.abspath(md))
    APP.log(b.get('username'), 'configuração inicial', f'pasta: {md or "(não definida)"}')
    tok = APP.new_session(uid)
    if md:
        APP.start_scan(b.get('username'))
    h.send_json({'ok': True}, headers=set_cookie(tok))


@route('POST', '/api/login', auth=None)
def r_login(h):
    b = h.body()
    r = APP.db.q('SELECT * FROM users WHERE username=?', ((b.get('username') or '').strip(),), one=True)
    if not r or not hmac.compare_digest(hash_pw(b.get('password') or '', r['salt'])[0], r['pw']):
        time.sleep(0.6)
        raise ApiError(401, 'Usuário ou senha incorretos.')
    if not r['active']:
        raise ApiError(403, 'Esta conta está desativada.')
    APP.log(r['username'], 'login')
    h.send_json({'ok': True}, headers=set_cookie(APP.new_session(r['id'])))


@route('POST', '/api/register', auth=None)
def r_register(h):
    if APP.cfg('allow_registration') != '1':
        raise ApiError(403, 'O cadastro de novos usuários está desativado.')
    b = h.body()
    uid = APP.create_user(b.get('username'), b.get('password'), 'user')
    APP.log(b.get('username'), 'cadastro')
    h.send_json({'ok': True}, headers=set_cookie(APP.new_session(uid)))


@route('POST', '/api/logout')
def r_logout(h):
    c = h.headers.get('Cookie') or ''
    m = re.search(r'(?:^|;\s*)sid=([\w\-]+)', c)
    if m:
        APP.db.x('DELETE FROM sessions WHERE token=?', (m.group(1),))
    APP.log(h.user['username'], 'logout')
    h.send_json({'ok': True}, headers=set_cookie('', 0))


@route('POST', '/api/me/password')
def r_mypw(h):
    b = h.body()
    r = APP.db.q('SELECT * FROM users WHERE id=?', (h.user['id'],), one=True)
    if not hmac.compare_digest(hash_pw(b.get('old') or '', r['salt'])[0], r['pw']):
        raise ApiError(400, 'Senha atual incorreta.')
    if len(b.get('new') or '') < 4:
        raise ApiError(400, 'A nova senha precisa ter pelo menos 4 caracteres.')
    pw, s = hash_pw(b['new'])
    APP.db.x('UPDATE users SET pw=?, salt=? WHERE id=?', (pw, s, r['id']))
    APP.log(r['username'], 'senha alterada')
    h.send_json({'ok': True})


@route('POST', '/api/prefs')
def r_prefs(h):
    for k, v in h.body().items():
        v = str(v)
        if k not in PREF_DEFAULTS:
            continue
        if k == 'slideshow':
            v = str(max(1, min(60, int(float(v or 4)))))
        elif v not in PREF_VALID.get(k, {v}):
            continue
        APP.db.x('INSERT OR REPLACE INTO prefs VALUES(?,?,?)', (h.user['id'], k, v))
    h.send_json({'prefs': APP.prefs(h.user['id'])})


# ---------------------------------------------------------------- rotas: mídia
@route('GET', '/api/media')
def r_media(h):
    q, uid = h.qs, h.user['id']
    where, args, join, jargs = [], [], '', []
    if q.get('kind') in ('image', 'video'):
        where.append('m.kind=?'); args.append(q['kind'])
    if q.get('fav') == '1':
        where.append('f.media_id IS NOT NULL')
    if q.get('album'):
        album_visible(q['album'], h.user)
        join = 'JOIN album_items ai ON ai.media_id=m.id AND ai.album_id=?'
        jargs.append(int(q['album']))
    if q.get('year'):
        where.append('substr(m.taken,1,4)=?'); args.append(q['year'])
    if q.get('month'):
        where.append('substr(m.taken,6,2)=?'); args.append(q['month'].zfill(2))
    if q.get('q'):
        for term in q['q'].split():
            where.append('m.path LIKE ?'); args.append(f'%{term}%')
    order = 'ASC' if q.get('sort') == 'asc' else 'DESC'
    sql = (f'SELECT m.id, m.kind, m.taken, m.name, m.path, (f.media_id IS NOT NULL) fav FROM media m '
           f'LEFT JOIN favorites f ON f.media_id=m.id AND f.user_id=? {join} '
           f'{"WHERE " + " AND ".join(where) if where else ""} ORDER BY m.taken {order}, m.id {order}')
    rows = APP.db.q(sql, [uid] + jargs + args)
    items = [[r['id'], 'v' if r['kind'] == 'video' else 'i', r['taken'], r['name'],
              os.path.dirname(r['path']), int(r['fav'])] for r in rows]
    h.send_json({'items': items})


@route('GET', '/api/timeline')
def r_timeline(h):
    uid = h.user['id']
    months = [dict(r) for r in APP.db.q('SELECT substr(taken,1,7) ym, COUNT(*) n FROM media GROUP BY ym ORDER BY ym DESC')]
    c = APP.db.q("SELECT COUNT(*) total, SUM(kind='image') image, SUM(kind='video') video FROM media", one=True)
    fav = APP.db.q('SELECT COUNT(*) c FROM favorites f JOIN media m ON m.id=f.media_id WHERE f.user_id=?', (uid,), one=True)['c']
    h.send_json({'months': months, 'total': c['total'] or 0, 'image': c['image'] or 0, 'video': c['video'] or 0, 'fav': fav})


SRC_LABEL = {'exif': 'Metadados EXIF da foto', 'video': 'Metadados do vídeo', 'nome': 'Nome do arquivo',
             'arquivo': 'Data de modificação do arquivo', 'manual': 'Definida manualmente',
             'fotos-mac': 'Biblioteca do app Fotos (Mac)'}


@route('GET', r'/api/media/(\d+)')
def r_media_info(h, mid):
    r = media_row(mid)
    info = {'id': r['id'], 'name': r['name'], 'path': r['path'], 'kind': r['kind'], 'size': human_size(r['size']),
            'taken': r['taken'], 'src': SRC_LABEL.get(r['src'], r['src']),
            'modified': fmt_local(r['mtime']), 'dims': None}
    if r['kind'] == 'image' and HAS_PIL:
        try:
            with Image.open(APP.full_path(r)) as im:
                info['dims'] = f'{im.width} × {im.height}'
        except Exception:
            pass
    info['albums'] = [dict(a) for a in APP.db.q(
        'SELECT a.id, a.name FROM albums a JOIN album_items ai ON ai.album_id=a.id WHERE ai.media_id=? '
        'AND (a.shared=1 OR a.owner=? OR ?)', (r['id'], h.user['id'], h.user['role'] == 'admin'))]
    h.send_json(info)


@route('POST', r'/api/media/(\d+)/date', auth='admin')
def r_media_date(h, mid):
    r = media_row(mid)
    t = (h.body().get('taken') or '').replace('T', ' ')
    if len(t) == 16:
        t += ':00'
    d = norm_exif_dt(t)
    if not d:
        raise ApiError(400, 'Data inválida.')
    APP.db.x("UPDATE media SET taken=?, src='manual' WHERE id=?", (d, r['id']))
    APP.log(h.user['username'], 'data corrigida', f"{r['path']} → {d}")
    h.send_json({'taken': d})


@route('GET', r'/media/(\d+)')
def r_file(h, mid):
    r = media_row(mid)
    full = APP.full_path(r)
    ext = os.path.splitext(full)[1].lower()
    if h.qs.get('jpg') == '1' and SIPS and r['kind'] == 'image' and not HAS_PIL:
        tmpf = os.path.join(tempfile.gettempdir(), f'album_view_{r["id"]}_{threading.get_ident()}.jpg')
        try:
            if sips_convert(full, tmpf, 4096):
                with open(tmpf, 'rb') as f:
                    return h.send_bytes(f.read(), 'image/jpeg', 'private, max-age=3600')
        finally:
            if os.path.exists(tmpf):
                os.remove(tmpf)
    if h.qs.get('jpg') == '1' and HAS_PIL and r['kind'] == 'image':
        try:
            with Image.open(full) as im:
                im = ImageOps.exif_transpose(im).convert('RGB')
                im.thumbnail((4096, 4096))
                buf = io.BytesIO()
                im.save(buf, 'JPEG', quality=90)
            return h.send_bytes(buf.getvalue(), 'image/jpeg', 'private, max-age=3600')
        except Exception:
            pass
    ctype = MIME_OVERRIDE.get(ext) or mimetypes.guess_type(full)[0] or 'application/octet-stream'
    h.send_file(full, ctype, download_name=r['name'] if h.qs.get('dl') == '1' else None,
                etag=f'"m{r["id"]}-{int(r["mtime"])}-{r["size"]}"')


@route('GET', r'/thumb/(\d+)')
def r_thumb(h, mid):
    r = media_row(mid)
    full = APP.full_path(r)
    t = APP.thumb(r, full)
    if t:
        return h.send_file(t, 'image/jpeg', cache='private, max-age=604800', etag=f'"t{r["id"]}-{int(r["mtime"])}"')
    if r['kind'] == 'image':
        ext = os.path.splitext(full)[1].lower()
        return h.send_file(full, MIME_OVERRIDE.get(ext) or mimetypes.guess_type(full)[0] or 'image/jpeg',
                           cache='private, max-age=3600')
    raise ApiError(404, 'Sem miniatura')


@route('POST', '/api/fav')
def r_fav(h):
    b = h.body()
    ids = [int(i) for i in b.get('ids') or []]
    if b.get('on'):
        APP.db.many('INSERT OR IGNORE INTO favorites VALUES(?,?)', [(h.user['id'], i) for i in ids])
    else:
        APP.db.many('DELETE FROM favorites WHERE user_id=? AND media_id=?', [(h.user['id'], i) for i in ids])
    h.send_json({'ok': True})


# ---------------------------------------------------------------- rotas: envio de fotos (upload)
MESES_PASTA = ['01-Janeiro', '02-Fevereiro', '03-Março', '04-Abril', '05-Maio', '06-Junho', '07-Julho',
               '08-Agosto', '09-Setembro', '10-Outubro', '11-Novembro', '12-Dezembro']


def safe_name(n):
    n = os.path.basename((n or '').replace('\\', '/')).strip()
    n = re.sub(r'[^\w.\- ()]+', '_', n).strip(' .')
    base, ext = os.path.splitext(n or 'arquivo')
    return (base[:140] or 'arquivo') + ext.lower()[:10]


def upload_allowed(user):
    pol = APP.cfg('upload_policy')
    return bool(user) and (pol == 'all' or (pol == 'admin' and user['role'] == 'admin'))


def upload_problem():
    """Motivo pelo qual não dá para gravar envios na pasta de mídia ('' = tudo certo)."""
    root = APP.root()
    if not root or not os.path.isdir(root):
        return 'A pasta de mídia não está configurada.'
    if photoslibrary_of(root):
        return 'A biblioteca do app Fotos do Mac é somente leitura. Para enviar fotos, escolha outra pasta em Configurações → Biblioteca.'
    if not os.access(root, os.W_OK):
        return 'O álbum não tem permissão de escrita na pasta de mídia (na VPS: sudo bash deploy/criar_pasta_albuns.sh).'
    return ''


def upload_info(user):
    return {'allowed': upload_allowed(user), 'error': upload_problem() if upload_allowed(user) else '',
            'max_mb': int(APP.cfg('upload_max_mb') or 2048), 'pattern': APP.cfg('upload_pattern')}


def same_content(a, b):
    if os.path.getsize(a) != os.path.getsize(b):
        return False
    ha, hb = hashlib.sha1(), hashlib.sha1()
    for path, hh in ((a, ha), (b, hb)):
        with open(path, 'rb') as f:
            for chunk in iter(lambda: f.read(1 << 20), b''):
                hh.update(chunk)
    return ha.digest() == hb.digest()


@route('POST', '/api/upload')
def r_upload(h):
    h.close_connection = True   # em caso de erro antes de ler o corpo, não reaproveitar a conexão
    if not upload_allowed(h.user):
        raise ApiError(403, 'Você não tem permissão para enviar fotos.')
    prob = upload_problem()
    if prob:
        raise ApiError(400, prob)
    name = safe_name(h.qs.get('name'))
    ext = os.path.splitext(name)[1].lower()
    kind = 'image' if ext in IMG_EXT else 'video' if ext in VID_EXT else None
    if not kind:
        raise ApiError(415, f'Tipo de arquivo não suportado: {name}')
    size = int(h.headers.get('Content-Length') or 0)
    if size <= 0:
        raise ApiError(400, 'Arquivo vazio.')
    if size > int(APP.cfg('upload_max_mb') or 2048) * 1048576:
        raise ApiError(413, f'Arquivo maior que o limite de {APP.cfg("upload_max_mb")} MB.')
    alb = album_editable(h.qs['album'], h.user) if h.qs.get('album') else None
    root = APP.root()
    tmpdir = os.path.join(root, '.album_envio')
    os.makedirs(tmpdir, exist_ok=True)
    tmp = os.path.join(tmpdir, secrets.token_hex(8) + ext)
    try:
        left = size
        with open(tmp, 'wb') as f:
            while left > 0:
                chunk = h.rfile.read(min(1 << 20, left))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            raise ApiError(400, 'O envio foi interrompido.')
        h.close_connection = False
        try:
            mt = float(h.qs.get('mtime') or 0) / 1000
            if 315532800 < mt < time.time() + 86400:
                os.utime(tmp, (mt, mt))
        except ValueError:
            pass
        taken, src = extract_date(tmp, kind, name, os.stat(tmp).st_mtime)
        y, m, d = taken[0:4], taken[5:7], taken[8:10]
        sub = APP.cfg('upload_pattern') or 'Enviadas/{Y}/{m}'
        for k, v in (('{Y}', y), ('{y}', y[2:]), ('{m}', m), ('{d}', d), ('{M}', MESES_PASTA[int(m) - 1]),
                     ('{u}', safe_name(h.user['username']))):
            sub = sub.replace(k, v)
        parts = [safe_name(x) for x in re.split(r'[\\/]+', sub) if x and x not in ('.', '..')]
        dest_dir = os.path.join(root, *parts)
        os.makedirs(dest_dir, exist_ok=True)
        target = os.path.join(dest_dir, name)
        base, _ = os.path.splitext(target)
        n, dup = 1, False
        while os.path.exists(target):
            if same_content(target, tmp):
                dup = True
                break
            target = f'{base}_{n}{ext}'
            n += 1
        if dup:
            os.remove(tmp)
        else:
            os.replace(tmp, target)
        rel = os.path.relpath(target, root).replace(os.sep, '/')
        st = os.stat(target)
        APP.db.x('INSERT OR IGNORE INTO media(path, name, kind, size, mtime, taken, src, added) VALUES(?,?,?,?,?,?,?,?)',
                 (rel, os.path.basename(target), kind, st.st_size, st.st_mtime, taken, src, now()))
        r = APP.db.q('SELECT id, kind, taken, name, path FROM media WHERE path=?', (rel,), one=True)
        if alb:
            APP.db.x('INSERT OR IGNORE INTO album_items VALUES(?,?,?)', (alb['id'], r['id'], now()))
        if not dup:
            APP.log(h.user['username'], 'envio', rel + (f" → álbum {alb['name']}" if alb else ''))
        h.send_json({'id': r['id'], 'duplicate': dup, 'path': rel, 'taken': r['taken']})
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------- rotas: álbuns
@route('GET', '/api/albums')
def r_albums(h):
    u = h.user
    rows = APP.db.q(
        'SELECT a.*, u.username owner_name, COUNT(ai.media_id) n, '
        '(SELECT ai2.media_id FROM album_items ai2 JOIN media m ON m.id=ai2.media_id WHERE ai2.album_id=a.id '
        ' ORDER BY m.taken DESC LIMIT 1) cover '
        'FROM albums a LEFT JOIN users u ON u.id=a.owner LEFT JOIN album_items ai ON ai.album_id=a.id '
        'WHERE a.shared=1 OR a.owner=? OR ? GROUP BY a.id ORDER BY a.name COLLATE NOCASE',
        (u['id'], u['role'] == 'admin'))
    h.send_json({'albums': [{'id': r['id'], 'name': r['name'], 'shared': r['shared'], 'n': r['n'],
                             'cover': r['cover'], 'owner': r['owner_name'] or '?',
                             'mine': r['owner'] == u['id'],
                             'can_edit': r['owner'] == u['id'] or u['role'] == 'admin'} for r in rows]})


@route('POST', '/api/albums')
def r_album_new(h):
    b = h.body()
    name = (b.get('name') or '').strip()[:80]
    if not name:
        raise ApiError(400, 'Informe um nome para o álbum.')
    cur = APP.db.x('INSERT INTO albums(name, owner, shared, created) VALUES(?,?,?,?)',
                   (name, h.user['id'], 1 if b.get('shared', True) else 0, now()))
    APP.log(h.user['username'], 'álbum criado', name)
    h.send_json({'id': cur.lastrowid})


@route('POST', r'/api/albums/(\d+)')
def r_album_edit(h, aid):
    a = album_editable(aid, h.user)
    b = h.body()
    if 'name' in b and b['name'].strip():
        APP.db.x('UPDATE albums SET name=? WHERE id=?', (b['name'].strip()[:80], a['id']))
    if 'shared' in b:
        APP.db.x('UPDATE albums SET shared=? WHERE id=?', (1 if b['shared'] else 0, a['id']))
    h.send_json({'ok': True})


@route('DELETE', r'/api/albums/(\d+)')
def r_album_del(h, aid):
    a = album_editable(aid, h.user)
    APP.db.x('DELETE FROM album_items WHERE album_id=?', (a['id'],))
    APP.db.x('DELETE FROM albums WHERE id=?', (a['id'],))
    APP.log(h.user['username'], 'álbum excluído', a['name'])
    h.send_json({'ok': True})


@route('POST', r'/api/albums/(\d+)/items')
def r_album_items(h, aid):
    a = album_editable(aid, h.user)
    b = h.body()
    ids = [int(i) for i in b.get('ids') or []]
    if b.get('remove'):
        APP.db.many('DELETE FROM album_items WHERE album_id=? AND media_id=?', [(a['id'], i) for i in ids])
    else:
        APP.db.many('INSERT OR IGNORE INTO album_items VALUES(?,?,?)', [(a['id'], i, now()) for i in ids])
    h.send_json({'ok': True})


# ---------------------------------------------------------------- rotas: administração
@route('GET', '/api/scan')
def r_scan_status(h):
    h.send_json(APP.scan_status)


@route('POST', '/api/admin/scan', auth='admin')
def r_scan(h):
    if not APP.start_scan(h.user['username']):
        raise ApiError(409, 'Já existe uma tarefa em andamento.')
    h.send_json({'ok': True})


@route('GET', '/api/admin/config', auth='admin')
def r_cfg(h):
    h.send_json({'config': APP.all_cfg(), 'caps': {'pil': HAS_PIL or bool(SIPS), 'pillow': HAS_PIL, 'sips': bool(SIPS), 'ffmpeg': bool(FFMPEG)},
                 'data_dir': APP.data_dir, 'media_count': APP.db.q('SELECT COUNT(*) c FROM media', one=True)['c']})


@route('POST', '/api/admin/config', auth='admin')
def r_cfg_save(h):
    b = h.body()
    changed = []
    for k, v in b.items():
        if k not in DEFAULTS:
            continue
        v = str(v).strip()
        if k == 'media_dir' and v:
            if not os.path.isdir(v):
                raise ApiError(400, 'A pasta de mídia não existe.')
            v = os.path.abspath(v)
        if k == 'upload_policy' and v not in ('off', 'admin', 'all'):
            raise ApiError(400, 'Valor inválido para quem pode enviar.')
        if k in ('scan_interval', 'thumb_size', 'upload_max_mb'):
            try:
                v = str(int(v))
            except ValueError:
                raise ApiError(400, f'Valor inválido para {k}.')
        if k in ('allow_registration', 'include_subdirs'):
            v = '1' if v in ('1', 'true', 'True') else '0'
        if APP.cfg(k) != v:
            APP.set_cfg(k, v)
            changed.append(k)
    if changed:
        APP.log(h.user['username'], 'configuração', ', '.join(changed))
    if any(k in changed for k in ('media_dir', 'include_subdirs', 'exclude_dirs')):
        APP.start_scan(h.user['username'])
    h.send_json({'ok': True, 'changed': changed})


@route('POST', '/api/admin/thumbs/clear', auth='admin')
def r_thumbs_clear(h):
    n = 0
    for f in os.listdir(APP.thumb_dir):
        try:
            os.remove(os.path.join(APP.thumb_dir, f))
            n += 1
        except OSError:
            pass
    APP.log(h.user['username'], 'miniaturas limpas', f'{n} arquivos')
    h.send_json({'removed': n})


@route('GET', '/api/fs', auth=None)
def r_fs(h):
    h.require_admin_or_setup()
    p = h.qs.get('path') or os.path.expanduser('~')
    p = os.path.abspath(os.path.expanduser(p))
    if not os.path.isdir(p):
        raise ApiError(400, 'Pasta não encontrada.')
    try:
        dirs = sorted([d for d in os.listdir(p) if not d.startswith('.') and os.path.isdir(os.path.join(p, d))],
                      key=str.lower)
    except PermissionError:
        dirs = []
    parent = os.path.dirname(p)
    roots = []
    if os.name == 'nt':
        roots = [f'{c}:\\' for c in 'CDEFGHIJKLMNOPQRSTUVWXYZ' if os.path.exists(f'{c}:\\')]
    else:
        roots = ['/', os.path.expanduser('~')] + [x for x in ('/media', '/mnt', '/Volumes') if os.path.isdir(x)]
    n = 0
    try:
        n = sum(1 for f in os.listdir(p) if os.path.splitext(f)[1].lower() in IMG_EXT | VID_EXT)
    except OSError:
        pass
    h.send_json({'path': p, 'parent': parent if parent != p else None, 'dirs': dirs[:1000], 'roots': roots,
                 'sep': os.sep, 'media_here': n})


@route('GET', '/api/admin/users', auth='admin')
def r_users(h):
    rows = APP.db.q('SELECT id, username, role, active, created, last_login FROM users ORDER BY username COLLATE NOCASE')
    h.send_json({'users': [dict(r) for r in rows]})


@route('POST', '/api/admin/users', auth='admin')
def r_user_new(h):
    b = h.body()
    role = 'admin' if b.get('role') == 'admin' else 'user'
    uid = APP.create_user(b.get('username'), b.get('password'), role)
    APP.log(h.user['username'], 'usuário criado', f"{b.get('username')} ({role})")
    h.send_json({'id': uid})


def admins_left(excluding):
    return APP.db.q("SELECT COUNT(*) c FROM users WHERE role='admin' AND active=1 AND id<>?", (excluding,), one=True)['c']


@route('POST', r'/api/admin/users/(\d+)', auth='admin')
def r_user_edit(h, uid):
    uid = int(uid)
    r = APP.db.q('SELECT * FROM users WHERE id=?', (uid,), one=True)
    if not r:
        raise ApiError(404, 'Usuário não encontrado.')
    b = h.body()
    if 'role' in b:
        role = 'admin' if b['role'] == 'admin' else 'user'
        if role != 'admin' and r['role'] == 'admin' and not admins_left(uid):
            raise ApiError(400, 'É preciso manter pelo menos um administrador.')
        APP.db.x('UPDATE users SET role=? WHERE id=?', (role, uid))
    if 'active' in b:
        if not b['active'] and (uid == h.user['id'] or (r['role'] == 'admin' and not admins_left(uid))):
            raise ApiError(400, 'Não é possível desativar esta conta.')
        APP.db.x('UPDATE users SET active=? WHERE id=?', (1 if b['active'] else 0, uid))
        if not b['active']:
            APP.db.x('DELETE FROM sessions WHERE user_id=?', (uid,))
    if b.get('password'):
        if len(b['password']) < 4:
            raise ApiError(400, 'A senha precisa ter pelo menos 4 caracteres.')
        pw, s = hash_pw(b['password'])
        APP.db.x('UPDATE users SET pw=?, salt=? WHERE id=?', (pw, s, uid))
    APP.log(h.user['username'], 'usuário alterado', r['username'])
    h.send_json({'ok': True})


@route('DELETE', r'/api/admin/users/(\d+)', auth='admin')
def r_user_del(h, uid):
    uid = int(uid)
    r = APP.db.q('SELECT * FROM users WHERE id=?', (uid,), one=True)
    if not r:
        raise ApiError(404, 'Usuário não encontrado.')
    if uid == h.user['id']:
        raise ApiError(400, 'Você não pode excluir a própria conta.')
    if r['role'] == 'admin' and not admins_left(uid):
        raise ApiError(400, 'É preciso manter pelo menos um administrador.')
    for sql in ('DELETE FROM sessions WHERE user_id=?', 'DELETE FROM prefs WHERE user_id=?',
                'DELETE FROM favorites WHERE user_id=?', 'DELETE FROM users WHERE id=?'):
        APP.db.x(sql, (uid,))
    APP.db.x('UPDATE albums SET owner=? WHERE owner=?', (h.user['id'], uid))
    APP.log(h.user['username'], 'usuário excluído', r['username'])
    h.send_json({'ok': True})


@route('GET', '/api/admin/log', auth='admin')
def r_log(h):
    lim = max(10, min(1000, int(h.qs.get('limit') or 200)))
    h.send_json({'log': [dict(r) for r in APP.db.q('SELECT * FROM log ORDER BY id DESC LIMIT ?', (lim,))]})


@route('GET', '/api/admin/organize', auth='admin')
def r_org_status(h):
    h.send_json(APP.org_status)


@route('POST', '/api/admin/organize', auth='admin')
def r_organize(h):
    b = h.body()
    mode = b.get('mode')
    if mode not in ('preview', 'copy', 'move'):
        raise ApiError(400, 'Modo inválido.')
    if APP.org_status['running'] or APP.scan_status['running']:
        raise ApiError(409, 'Aguarde a tarefa atual terminar.')
    dest = (b.get('dest') or '').strip()
    pattern = (b.get('pattern') or '{Y}/{m}').strip()
    APP.set_cfg('organize_pattern', pattern)
    APP.set_cfg('organize_dest', dest)
    root, dest_abs, plans = APP.plan_organize(dest, pattern)
    lib = photoslibrary_of(root)
    if lib and mode == 'move':
        raise ApiError(400, 'Os arquivos da biblioteca do app Fotos não podem ser movidos (isso corromperia a biblioteca). '
                            'Use "Copiar" para uma pasta fora dela.')
    if lib and photoslibrary_of(dest_abs):
        raise ApiError(400, 'Escolha um destino fora da biblioteca do app Fotos.')
    rootr, destr = os.path.realpath(root), os.path.realpath(dest_abs)
    inside = destr == rootr or destr.startswith(rootr + os.sep)
    if mode == 'copy' and inside:
        raise ApiError(400, 'Para copiar, escolha um destino FORA da pasta da biblioteca (senão as fotos ficariam duplicadas).')
    if mode == 'preview':
        sample = [[os.path.relpath(s, root), os.path.relpath(t, dest_abs)] for _, s, t in plans[:400]]
        return h.send_json({'count': len(plans), 'dest': dest_abs, 'inside': inside, 'sample': sample})
    threading.Thread(target=APP.run_organize, args=(mode, plans, root, h.user['username']), daemon=True).start()
    h.send_json({'ok': True, 'count': len(plans)})


# ---------------------------------------------------------------- tarefas de fundo
def ticker():
    while True:
        time.sleep(5)
        try:
            iv = int(APP.cfg('scan_interval') or 0)
            if iv > 0 and APP.root() and not APP.scan_status['running'] and not APP.org_status['running'] \
                    and time.time() - APP.scan_status.get('finished', 0) >= iv:
                APP.start_scan('automático')
        except Exception:
            pass


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return '127.0.0.1'


def main():
    global APP
    ap = argparse.ArgumentParser(description='Álbum de Fotos — app standalone')
    ap.add_argument('--dir', help='pasta com as fotos e vídeos')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--lan', action='store_true', help='aceitar conexões de outros aparelhos da rede local')
    ap.add_argument('--data', default=os.path.join(APP_DIR, 'album_dados'), help='pasta dos dados do app')
    ap.add_argument('--no-browser', action='store_true')
    ap.add_argument('--fotos-mac', action='store_true', help='usar a biblioteca do app Fotos do Mac como pasta de mídia')
    ap.add_argument('--porta-fixa', action='store_true',
                    help='não tentar outra porta se a escolhida estiver ocupada (uso em servidor)')
    a = ap.parse_args()
    APP = App(os.path.abspath(a.data))
    if a.dir:
        if not os.path.isdir(a.dir):
            sys.exit(f'Pasta não encontrada: {a.dir}')
        d = os.path.abspath(a.dir)
        # --dir só vale quando muda (1ª vez ou /etc/album.env alterado): a pasta escolhida
        # em Configurações → Biblioteca continua valendo depois de reiniciar o serviço.
        if APP.cfg('cli_dir') != d:
            APP.set_cfg('media_dir', d)
            APP.set_cfg('cli_dir', d)
    elif a.fotos_mac or not APP.root():
        d = default_media_dir()
        if d:
            APP.set_cfg('media_dir', d)
            print(f'  Usando a biblioteca do app Fotos: {d}')
        elif a.fotos_mac:
            sys.exit('Biblioteca do app Fotos não encontrada em ~/Pictures.')
    host = '0.0.0.0' if a.lan else a.host
    srv = None
    if not (1024 < a.port < 65536):
        sys.exit(f'Porta inválida: {a.port} (use um número entre 1025 e 65535).')
    for port in range(a.port, a.port + (1 if a.porta_fixa else 20)):
        try:
            srv = ThreadingHTTPServer((host, port), Handler)
            break
        except OSError:
            continue
    if not srv:
        sys.exit(f'A porta {a.port} já está em uso por outro programa.' if a.porta_fixa else 'Nenhuma porta livre encontrada.')
    srv.daemon_threads = True
    port = srv.server_address[1]
    url = f'http://127.0.0.1:{port}/'
    print(f'\n  Álbum de Fotos {VERSION}')
    print(f'  Abra no navegador:  {url}')
    if a.lan:
        print(f'  Na rede local:      http://{lan_ip()}:{port}/')
    print(f'  Dados do app:       {APP.data_dir}')
    print(f'  Pasta de mídia:     {APP.root() or "(defina na primeira tela)"}')
    print(f'  Miniaturas:         fotos {"Pillow ✓" if HAS_PIL else "sem Pillow (pip install pillow)"} · '
          f'vídeos {"ffmpeg ✓" if FFMPEG else "sem ffmpeg"}')
    print('  Pressione Ctrl+C para encerrar.\n')
    if APP.root():
        APP.start_scan('inicialização')
    threading.Thread(target=ticker, daemon=True).start()
    if not a.no_browser:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print('\n  Encerrado.')


# ================================================================= INTERFACE (HTML/CSS/JS)
INDEX_HTML = r'''<!doctype html>
<html lang="pt-BR" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#0f0f10">
<title>Álbum</title>
<link rel="icon" href="/favicon.svg">
<style>
:root{--bg:#0f0f10;--bg2:#17171a;--bg3:#222226;--line:#2b2b31;--fg:#ececef;--mut:#9a9aa3;--acc:#f0a45a;--acc2:#e0773c;--on-acc:#1a1006;--danger:#ef5b5b;--ok:#4cc38a;--tile:160px;--side:250px;--top:60px}
[data-theme=light]{--bg:#f6f5f2;--bg2:#fff;--bg3:#eeebe5;--line:#e2ded6;--fg:#1d1c1a;--mut:#6f6b63;--acc:#c8691c;--acc2:#a9520c;--on-acc:#fff}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,Ubuntu,sans-serif;-webkit-tap-highlight-color:transparent}
button{font:inherit;color:inherit;cursor:pointer}
button:disabled{opacity:.45;cursor:default}
a{color:var(--acc)}
.i{width:18px;height:18px;flex:none}
.i.fill{fill:currentColor}
.hidden{display:none!important}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;border:1px solid var(--line);background:var(--bg3);padding:8px 14px;border-radius:10px;text-decoration:none;color:var(--fg);white-space:nowrap}
.btn:hover:not(:disabled){border-color:var(--mut)}
.btn.primary{background:var(--acc);border-color:var(--acc);color:var(--on-acc);font-weight:600}
.btn.ghost{background:transparent}
.btn.danger{color:var(--danger)}
.btn.sm{padding:5px 10px;font-size:13px}
.btn.block{width:100%}
.icon{display:inline-grid;place-items:center;width:38px;height:38px;border:0;background:transparent;border-radius:10px;flex:none;color:inherit;text-decoration:none}
.icon:hover{background:var(--bg3)}
input,select,textarea{font:inherit;color:var(--fg);background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:9px 12px;width:100%}
input:focus,select:focus,textarea:focus{outline:2px solid color-mix(in srgb,var(--acc) 45%,transparent);border-color:var(--acc)}
label.f{display:block;margin:0 0 12px}
label.f>span{display:block;font-size:12px;color:var(--mut);margin-bottom:5px;font-weight:500}
.row{display:flex;gap:8px;align-items:center}
.note{color:var(--mut);font-size:12.5px}
.mono{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:12px}
.err-t{color:var(--danger);font-size:13px;min-height:18px;margin:4px 0 8px}
/* autenticação */
.auth{min-height:100vh;display:grid;place-items:center;padding:24px;background:radial-gradient(900px 500px at 15% -10%,color-mix(in srgb,var(--acc) 20%,transparent),transparent),radial-gradient(700px 500px at 110% 110%,color-mix(in srgb,var(--acc2) 14%,transparent),transparent),var(--bg)}
.card{width:100%;max-width:430px;background:var(--bg2);border:1px solid var(--line);border-radius:20px;padding:30px;box-shadow:0 30px 80px #0005}
.logo{width:46px;height:46px;border-radius:13px;background:linear-gradient(135deg,var(--acc),var(--acc2));display:grid;place-items:center;color:var(--on-acc);margin-bottom:16px}
.logo .i{width:24px;height:24px}
.card h1{margin:0 0 4px;font-size:23px;letter-spacing:-.01em}
.card p.sub{margin:0 0 22px;color:var(--mut)}
.tabs{display:flex;gap:4px;background:var(--bg);padding:4px;border-radius:11px;margin-bottom:18px}
.tabs button{flex:1;border:0;background:transparent;padding:8px;border-radius:8px;color:var(--mut)}
.tabs button.on{background:var(--bg3);color:var(--fg)}
/* topo */
.top{position:fixed;inset:0 0 auto 0;height:var(--top);display:flex;align-items:center;gap:8px;padding:0 14px;background:color-mix(in srgb,var(--bg) 82%,transparent);backdrop-filter:blur(14px);-webkit-backdrop-filter:blur(14px);border-bottom:1px solid var(--line);z-index:30}
.brand{display:flex;align-items:center;gap:10px;font-weight:650;font-size:16px;white-space:nowrap;min-width:0;width:calc(var(--side) - 22px)}
.brand .logo{width:30px;height:30px;border-radius:9px;margin:0}
.brand .logo .i{width:17px;height:17px}
.brand span{overflow:hidden;text-overflow:ellipsis}
.search{flex:1;max-width:560px;position:relative}
.search input{padding-left:36px;background:var(--bg2);border-radius:99px}
.search>.i{position:absolute;left:12px;top:50%;transform:translateY(-50%);color:var(--mut);width:16px;height:16px}
.tsp{flex:1}
.scan{font-size:12px;color:var(--mut);display:flex;align-items:center;gap:6px;white-space:nowrap}
.scan .i{animation:spin 1.1s linear infinite;width:15px;height:15px}
@keyframes spin{to{transform:rotate(360deg)}}
.user{position:relative}
.avatar{width:34px;height:34px;border-radius:50%;border:0;background:linear-gradient(135deg,var(--acc),var(--acc2));color:var(--on-acc);font-weight:700;text-transform:uppercase}
.menu{position:absolute;right:0;top:44px;background:var(--bg2);border:1px solid var(--line);border-radius:12px;padding:6px;min-width:210px;box-shadow:0 14px 40px #0007;z-index:50}
.menu .who{padding:8px 10px 10px;color:var(--mut);font-size:12px;border-bottom:1px solid var(--line);margin-bottom:4px}
.menu .who b{display:block;color:var(--fg);font-size:14px}
.menu button{display:flex;gap:10px;align-items:center;width:100%;text-align:left;border:0;background:transparent;padding:9px 10px;border-radius:8px}
.menu button:hover{background:var(--bg3)}
/* barra lateral */
.side{position:fixed;top:var(--top);left:0;bottom:0;width:var(--side);overflow:auto;padding:12px 10px 40px;border-right:1px solid var(--line);background:var(--bg);z-index:20}
.side h4{margin:18px 10px 6px;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--mut);display:flex;justify-content:space-between;align-items:center}
.side h4 button{border:0;background:transparent;color:var(--mut);padding:2px;border-radius:6px;display:grid}
.side h4 button:hover{color:var(--acc)}
.nav{display:flex;align-items:center;gap:10px;width:100%;border:0;background:transparent;padding:8px 10px;border-radius:9px;text-align:left;color:var(--fg);min-width:0}
.nav>span:not(.n){overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.nav:hover{background:var(--bg2)}
.nav.on{background:var(--bg3);color:var(--acc)}
.nav .n{margin-left:auto;color:var(--mut);font-size:12px;font-variant-numeric:tabular-nums}
.nav.sub{padding:6px 10px 6px 38px;font-size:13px}
.nav .car{width:14px;height:14px;transition:transform .15s;color:var(--mut)}
.nav.open .car{transform:rotate(90deg)}
.athumb{width:22px;height:22px;border-radius:6px;object-fit:cover;background:var(--bg3);flex:none}
.side .empty-s{color:var(--mut);font-size:12.5px;padding:4px 10px}
.scrim{display:none}
/* conteúdo */
main{padding:calc(var(--top) + 6px) 22px 110px calc(var(--side) + 22px);min-height:100vh}
.viewhead{display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:14px 0 2px}
.viewhead h2{margin:0;font-size:24px;letter-spacing:-.01em}
.viewhead .cnt{color:var(--mut)}
.viewhead .sp{flex:1}
.chip{display:inline-flex;align-items:center;gap:4px;background:var(--bg3);border:1px solid var(--line);border-radius:99px;padding:3px 4px 3px 12px;font-size:13px}
.chip button{border:0;background:transparent;display:grid;place-items:center;padding:3px;border-radius:50%;color:var(--mut)}
.chip button:hover{color:var(--fg)}
.chip .i{width:14px;height:14px}
.grp h3{position:sticky;top:var(--top);z-index:5;margin:0;padding:16px 0 10px;display:flex;align-items:baseline;gap:10px;font-size:15px;font-weight:600;background:linear-gradient(var(--bg) 78%,transparent)}
.grp h3:first-letter{text-transform:uppercase}
.grp h3 small{color:var(--mut);font-weight:400;font-size:12.5px}
.grp h3 .gsel{margin-left:auto;border:0;background:transparent;color:var(--mut);font-size:12px;opacity:0;transition:opacity .15s;padding:2px 6px}
.grp:hover .gsel,.selecting .gsel{opacity:1}
.grp h3 .gsel:hover{color:var(--acc)}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(var(--tile),1fr));gap:4px}
.tile{position:relative;aspect-ratio:1;overflow:hidden;border-radius:6px;background:var(--bg3);cursor:pointer;user-select:none;-webkit-user-select:none;-webkit-touch-callout:none}
.tile img,.tile video{width:100%;height:100%;object-fit:cover;display:block;transition:transform .25s,opacity .3s;pointer-events:none}
.tile img{opacity:0}
.tile img.ld{opacity:1}
@media (hover:hover){.tile:hover img,.tile:hover video{transform:scale(1.04)}}
.tile .badge{position:absolute;right:6px;bottom:6px;background:#000a;color:#fff;border-radius:99px;padding:5px;display:grid}
.tile .badge .i{width:11px;height:11px;fill:#fff;stroke:none}
.tile .favb{position:absolute;left:6px;bottom:5px;color:#ff6b81;display:grid}
.tile .favb .i{fill:currentColor;width:16px;height:16px;filter:drop-shadow(0 1px 2px #0009)}
.tile .chk{position:absolute;left:6px;top:6px;width:22px;height:22px;border-radius:50%;border:2px solid #fff;background:#0004;display:grid;place-items:center;opacity:0;transition:opacity .12s}
.tile .chk .i{width:13px;height:13px;color:var(--on-acc);opacity:0;stroke-width:3}
.selecting .tile .chk{opacity:1}
@media (hover:hover){.tile:hover .chk{opacity:.9}}
.tile.sel{outline:3px solid var(--acc);outline-offset:-3px}
.tile.sel .chk{background:var(--acc);border-color:var(--acc);opacity:1}
.tile.sel .chk .i{opacity:1}
.tile.sel img,.tile.sel video{transform:scale(.9)!important}
.tile .nm{position:absolute;inset:auto 0 0 0;padding:18px 6px 4px;font-size:11px;color:#fff;background:linear-gradient(transparent,#000b);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tile.vid .nm{padding-right:30px}
.empty{text-align:center;color:var(--mut);padding:90px 20px}
.empty .i{width:52px;height:52px;opacity:.45;margin-bottom:10px}
.empty h3{color:var(--fg);margin:0 0 6px}
.empty .btn .i{width:18px;height:18px;opacity:1;margin:0}
.albums-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:16px;padding-top:14px}
.acard{border:0;background:transparent;text-align:left;padding:0}
.acard .cv{aspect-ratio:1;border-radius:14px;overflow:hidden;background:var(--bg3);display:grid;place-items:center;color:var(--mut);margin-bottom:8px}
.acard .cv img{width:100%;height:100%;object-fit:cover}
.acard .cv .i{width:40px;height:40px;opacity:.5}
.acard b{display:block}
.acard small{color:var(--mut)}
/* barra de seleção */
/* envio */
.drop{position:fixed;inset:0;z-index:150;background:color-mix(in srgb,var(--bg) 70%,transparent);backdrop-filter:blur(6px);display:grid;place-items:center;padding:24px;pointer-events:none;animation:fade .12s}
.drop>div{border:3px dashed var(--acc);border-radius:24px;padding:48px 40px;text-align:center;background:var(--bg2);max-width:520px;width:100%;box-shadow:0 30px 80px #0008}
.drop .i{width:54px;height:54px;color:var(--acc);margin-bottom:10px}
.drop b{display:block;font-size:22px;margin-bottom:6px}
.drop span{color:var(--mut)}
.uppanel{position:fixed;right:16px;bottom:16px;width:360px;max-width:calc(100vw - 20px);background:var(--bg2);border:1px solid var(--line);border-radius:14px;box-shadow:0 16px 50px #000a;z-index:60;overflow:hidden}
.uphead{display:flex;align-items:center;gap:8px;padding:10px 10px 10px 14px;border-bottom:1px solid var(--line)}
.uphead b{flex:1;font-size:13.5px}
.uphead .icon{width:30px;height:30px}
.uptot{height:3px;background:var(--bg3)}.uptot i{display:block;height:100%;background:var(--acc);width:0;transition:width .2s}
.uplist{max-height:280px;overflow:auto}
.uprow{display:grid;grid-template-columns:1fr auto;gap:2px 8px;padding:8px 14px;border-bottom:1px solid var(--line);font-size:12.5px}
.uprow:last-child{border:0}
.uprow .nm{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.uprow .s{color:var(--mut);font-size:12px}.uprow .s.ok{color:var(--ok)}.uprow .s.er{color:var(--danger)}
.uprow .bar{grid-column:1/-1;height:3px;background:var(--bg3);border-radius:9px;overflow:hidden}.uprow .bar i{display:block;height:100%;background:var(--acc)}
.uppanel.min .uplist{display:none}
body:has(#upPanel:not(.hidden)) #toasts{bottom:auto;top:calc(var(--top) + 12px)}
.selbar{position:fixed;left:50%;bottom:18px;transform:translateX(-50%);background:var(--bg2);border:1px solid var(--line);border-radius:14px;padding:8px;display:flex;gap:6px;align-items:center;box-shadow:0 14px 44px #0009;z-index:40;max-width:calc(100vw - 20px);overflow-x:auto}
.selbar b{padding:0 8px 0 10px;white-space:nowrap}
/* visualizador */
.viewer{position:fixed;inset:0;background:#000;z-index:100;color:#fff;overflow:hidden}
.vtop{position:absolute;inset:0 0 auto 0;display:flex;align-items:center;gap:10px;padding:10px 12px calc(28px);padding-top:max(10px,env(safe-area-inset-top));background:linear-gradient(#000d,#0000);z-index:4;transition:opacity .25s}
.vmeta{flex:1;min-width:0}
.vmeta b{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-weight:600}
.vmeta span{font-size:12px;color:#bbb;display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.vmeta span:first-letter{text-transform:uppercase}
.vact{display:flex;align-items:center;gap:0}
.vact .icon{color:#fff}
.vact .icon:hover{background:#ffffff22}
.vact .icon.on{color:#ff6b81}
.vact .icon.on .i{fill:currentColor}
.vact .icon.act{color:var(--acc)}
#vCount{font-size:12px;color:#bbb;margin-right:6px;font-variant-numeric:tabular-nums;white-space:nowrap}
.vstage{position:absolute;inset:0;display:grid;place-items:center;overflow:hidden;touch-action:none}
.vstage img{max-width:100vw;max-height:100vh;object-fit:contain;transform-origin:center;transition:transform .15s ease-out;user-select:none;-webkit-user-drag:none}
.vstage.drag img{transition:none}
.vstage.zoomed{cursor:grab}
.vstage.zoomed.drag{cursor:grabbing}
.vstage video{max-width:100vw;max-height:calc(100vh - 140px);outline:0}
.vnav{position:absolute;top:50%;transform:translateY(-50%);width:50px;height:50px;border-radius:50%;border:0;background:#ffffff1c;color:#fff;display:grid;place-items:center;z-index:4;transition:opacity .25s,background .15s}
.vnav:hover{background:#ffffff38}
.vnav.prev{left:16px}.vnav.next{right:16px}
.vnav .i{width:24px;height:24px}
.vstrip{position:absolute;inset:auto 0 0 0;display:flex;gap:4px;padding:26px 8px max(10px,env(safe-area-inset-bottom));overflow-x:auto;justify-content:center;background:linear-gradient(#0000,#000c);z-index:4;transition:opacity .25s;scrollbar-width:none}
.vstrip::-webkit-scrollbar{display:none}
.vstrip img{width:50px;height:50px;object-fit:cover;border-radius:7px;opacity:.45;cursor:pointer;flex:none;border:2px solid transparent;background:#222}
.vstrip img:hover{opacity:.8}
.vstrip img.on{opacity:1;border-color:var(--acc)}
.viewer.idle .vtop,.viewer.idle .vstrip,.viewer.idle .vnav{opacity:0;pointer-events:none}
.viewer.idle{cursor:none}
.vinfo{position:absolute;right:0;top:0;bottom:0;width:330px;background:#151517f4;border-left:1px solid #2c2c30;padding:72px 20px 20px;overflow:auto;z-index:3;font-size:13px;backdrop-filter:blur(10px)}
.vinfo h3{margin:0 0 6px;font-size:15px}
.vinfo dt{color:#8d8d95;font-size:11px;text-transform:uppercase;letter-spacing:.06em;margin-top:14px}
.vinfo dd{margin:3px 0 0;word-break:break-word}
.vinfo dd:first-letter{text-transform:uppercase}
.vinfo .tagl{display:inline-block;background:#ffffff14;border-radius:99px;padding:2px 9px;margin:3px 4px 0 0;font-size:12px}
.vinfo input{background:#0008;color:#fff;border-color:#333}
.viewer.withinfo .vstage{right:330px}.viewer.withinfo .vnav.next{right:346px}.viewer.withinfo .vstrip{right:330px}
.vinfo .row{flex-wrap:wrap}.vinfo .row input{flex:1;min-width:0}
.verr{color:#bbb;text-align:center;padding:20px;line-height:2}
.vspin{position:absolute;inset:0;display:grid;place-items:center;pointer-events:none;z-index:1}
.vspin .i{width:30px;height:30px;color:#fff8;animation:spin 1s linear infinite}
/* modais */
.mback{position:fixed;inset:0;background:#000a;display:grid;place-items:center;z-index:200;padding:16px;animation:fade .15s}
.modal{position:relative;background:var(--bg2);border:1px solid var(--line);border-radius:18px;padding:22px;width:100%;max-width:440px;max-height:calc(100vh - 32px);overflow:auto;box-shadow:0 30px 80px #0008}
.modal.wide{max-width:860px}
.modal h2{margin:0 0 14px;font-size:18px;padding-right:30px}
.mclose{position:absolute;right:12px;top:12px;border:0;background:transparent;width:34px;height:34px;border-radius:9px;display:grid;place-items:center;color:var(--mut)}
.mclose:hover{background:var(--bg3);color:var(--fg)}
.mfoot{display:flex;justify-content:flex-end;gap:8px;margin-top:18px;flex-wrap:wrap}
@keyframes fade{from{opacity:0}}
.stabs{display:flex;gap:2px;overflow-x:auto;border-bottom:1px solid var(--line);margin:0 -22px 14px;padding:0 18px;scrollbar-width:none}
.stabs button{border:0;background:transparent;padding:10px 12px;color:var(--mut);border-bottom:2px solid transparent;margin-bottom:-1px;white-space:nowrap}
.stabs button.on{color:var(--fg);border-color:var(--acc)}
.seg{display:inline-flex;background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:3px;gap:2px;flex:none}
.seg button{border:0;background:transparent;padding:6px 12px;border-radius:7px;color:var(--mut)}
.seg button.on{background:var(--bg3);color:var(--fg)}
.srow{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:13px 0;border-bottom:1px solid var(--line)}
.srow:last-child{border:0}
.srow .l{min-width:0}
.srow .l b{display:block;font-weight:550}
.srow .l small{color:var(--mut)}
.switch{position:relative;width:42px;height:24px;flex:none;display:inline-block}
.switch input{opacity:0;position:absolute;inset:0;margin:0;cursor:pointer;z-index:1;width:100%;height:100%}
.switch span{position:absolute;inset:0;background:var(--bg3);border:1px solid var(--line);border-radius:99px;transition:.15s}
.switch span:after{content:"";position:absolute;left:3px;top:3px;width:16px;height:16px;border-radius:50%;background:var(--mut);transition:.15s}
.switch input:checked+span{background:var(--acc);border-color:var(--acc)}
.switch input:checked+span:after{left:21px;background:var(--on-acc)}
table.t{width:100%;border-collapse:collapse;font-size:13px}
.t th{text-align:left;color:var(--mut);font-weight:500;font-size:12px;padding:6px}
.t td{padding:8px 6px;border-top:1px solid var(--line);vertical-align:middle}
.t select{padding:4px 8px;width:auto}
.twrap{overflow-x:auto}
.prog{height:6px;background:var(--bg3);border-radius:99px;overflow:hidden;margin:8px 0}
.prog i{display:block;height:100%;background:var(--acc);width:0;transition:width .3s}
.box{background:var(--bg);border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:10px 0}
.pre{max-height:280px;overflow:auto}
.pre div{display:flex;gap:8px;padding:3px 0;border-bottom:1px dashed var(--line)}
.pre div span{flex:1;min-width:0;word-break:break-all}
.presets{display:flex;gap:6px;flex-wrap:wrap;margin:-4px 0 12px}
.presets button{border:1px solid var(--line);background:var(--bg);border-radius:99px;padding:3px 10px;font-size:12px}
.presets button:hover{border-color:var(--acc)}
.okc{color:var(--ok)}.noc{color:var(--danger)}
.fppath{display:flex;gap:6px}
.fproots{display:flex;gap:6px;flex-wrap:wrap;margin:8px 0}
.fplist,.alist{max-height:340px;overflow:auto;border:1px solid var(--line);border-radius:12px}
.fplist button,.alist button{display:flex;gap:10px;align-items:center;width:100%;border:0;background:transparent;padding:9px 12px;text-align:left;border-bottom:1px solid var(--line)}
.fplist button:last-child,.alist button:last-child{border-bottom:0}
.fplist button:hover,.alist button:hover{background:var(--bg3)}
.fplist .i{color:var(--acc)}
.alist small{margin-left:auto;color:var(--mut)}
#toasts{position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:400;pointer-events:none}
.toast{background:var(--bg2);border:1px solid var(--line);border-left:3px solid var(--acc);padding:10px 14px;border-radius:10px;box-shadow:0 10px 28px #0007;animation:fade .2s;max-width:360px}
.toast.err{border-left-color:var(--danger)}
.toast.ok{border-left-color:var(--ok)}
@media (max-width:860px){
 .side{transform:translateX(-100%);transition:transform .22s;box-shadow:0 0 50px #000b;background:var(--bg2);z-index:35;top:0;padding-top:16px}
 body.drawer .side{transform:none}
 body.drawer .scrim{display:block;position:fixed;inset:0;background:#0008;z-index:34}
 main{padding-left:8px;padding-right:8px}
 .brand{width:auto}
 .brand span,.brand .logo{display:none}
 #selBtn span{display:none}
 #selBtn{padding:8px}
 .vinfo{width:100%}
 .viewer.withinfo .vstage,.viewer.withinfo .vstrip{right:0}
 .vnav{display:none}
 #vCount{display:none}
 .tiles{gap:2px}
 .tile{border-radius:2px}
 .modal{padding:18px}
 .stabs{margin:0 -18px 14px;padding:0 12px}
 .viewhead h2{font-size:20px}
 .scan b{display:none}
 #toasts{left:16px;right:16px;bottom:80px}
}
@media (min-width:861px){#menuBtn{display:none}}
@media (max-width:860px){#upBtn span{display:none}#upBtn{padding:8px}.uppanel{right:10px;left:10px;width:auto;bottom:10px}}
</style>
</head>
<body>
<div id="auth" class="auth hidden"></div>

<div id="app" class="hidden">
  <header class="top">
    <button class="icon" id="menuBtn" aria-label="Menu"></button>
    <div class="brand" id="brand"></div>
    <div class="search"><span id="qIc"></span><input id="q" type="search" placeholder="Buscar…" title="Buscar por nome de arquivo ou pasta" autocomplete="off"></div>
    <div class="tsp"></div>
    <div class="scan hidden" id="scanInd"></div>
    <button class="btn primary sm hidden" id="upBtn" title="Enviar fotos e vídeos (ou arraste para a janela)"></button>
    <input type="file" id="upIn" multiple accept="image/*,video/*,.heic,.heif,.mov,.mkv" class="hidden">
    <button class="btn ghost sm" id="selBtn"></button>
    <div class="user"><button class="avatar" id="userBtn"></button><div class="menu hidden" id="userMenu"></div></div>
  </header>
  <div class="scrim" id="scrim"></div>
  <aside class="side" id="side"></aside>
  <main>
    <div class="viewhead" id="viewHead"></div>
    <div id="grid"></div>
    <div id="sentinel" style="height:1px"></div>
    <div class="empty hidden" id="empty"></div>
  </main>
  <div class="selbar hidden" id="selBar"></div>
</div>

<div id="viewer" class="viewer hidden">
  <div class="vstage" id="vStage"></div>
  <div class="vtop">
    <button class="icon" data-v="close" aria-label="Fechar" style="color:#fff"></button>
    <div class="vmeta"><b id="vName"></b><span id="vDate"></span></div>
    <div class="vact">
      <span id="vCount"></span>
      <button class="icon" data-v="slide" title="Apresentação (espaço)"></button>
      <button class="icon" data-v="fav" title="Favorito (F)"></button>
      <button class="icon" data-v="album" title="Adicionar a álbum"></button>
      <button class="icon" data-v="info" title="Informações (I)"></button>
      <a class="icon" id="vDl" title="Baixar" download></a>
    </div>
  </div>
  <button class="vnav prev" data-v="prev" aria-label="Anterior"></button>
  <button class="vnav next" data-v="next" aria-label="Próxima"></button>
  <aside class="vinfo hidden" id="vInfo"></aside>
  <div class="vstrip" id="vStrip"></div>
</div>

<div id="drop" class="drop hidden"><div><span id="dropIc"></span><b>Solte para enviar</b><span id="dropTo"></span></div></div>
<div id="upPanel" class="uppanel hidden"><div class="uphead"><b id="upTitle"></b><button class="icon" id="upMin" title="Minimizar"></button><button class="icon" id="upX" title="Fechar / cancelar"></button></div><div class="uptot"><i id="upBar"></i></div><div class="uplist" id="upList"></div></div>
<div id="modalRoot"></div>
<div id="toasts"></div>

<script>
'use strict';
const $=(s,r=document)=>r.querySelector(s), $$=(s,r=document)=>[...r.querySelectorAll(s)];
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v));
const IC={
 menu:'M3 6h18M3 12h18M3 18h18', x:'M18 6L6 18M6 6l12 12', left:'M15 18l-6-6 6-6', right:'M9 18l6-6-6-6',
 heart:'M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21l7.8-7.5 1-1.1a5.5 5.5 0 0 0 0-7.8z',
 info:'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM12 16v-4M12 8h.01',
 download:'M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3',
 play:'M6 4l14 8-14 8z', pause:'M6 4h4v16H6zM14 4h4v16h-4z',
 image:'M5 3h14a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM8.5 10a1.5 1.5 0 1 0 0-3 1.5 1.5 0 0 0 0 3zM21 15l-5-5L5 21',
 video:'M23 7l-7 5 7 5V7zM3 5h11a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2z',
 grid:'M3 3h7v7H3zM14 3h7v7h-7zM14 14h7v7h-7zM3 14h7v7H3z',
 album:'M4 19.5A2.5 2.5 0 0 1 6.5 17H20M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z',
 clock:'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20zM12 6v6l4 2',
 settings:'M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3M1 14h6M9 8h6M17 16h6',
 logout:'M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9',
 check:'M20 6L9 17l-5-5', plus:'M12 5v14M5 12h14',
 trash:'M3 6h18M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6M10 11v6M14 11v6M9 6V4h6v2',
 folder:'M22 19a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5l2 3h9a2 2 0 0 1 2 2z',
 refresh:'M23 4v6h-6M1 20v-6h6M3.5 9a9 9 0 0 1 14.9-3.4L23 10M1 14l4.6 4.4A9 9 0 0 0 20.5 15',
 user:'M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2M12 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8z',
 search:'M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16zM21 21l-4.3-4.3',
 sort:'M3 6h13M3 12h9M3 18h5M18 8v12M15 17l3 3 3-3', sortup:'M3 6h5M3 12h9M3 18h13M18 16V4M15 7l3-3 3 3',
 edit:'M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z', share:'M4 12v8a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-8M16 6l-4-4-4 4M12 2v13',
 lock:'M5 11h14v10H5zM8 11V7a4 4 0 0 1 8 0v4', loader:'M12 2v4M12 18v4M4.9 4.9l2.8 2.8M16.3 16.3l2.8 2.8M2 12h4M18 12h4M4.9 19.1l2.8-2.8M16.3 7.7l2.8-2.8',
 home:'M3 9l9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
 upload:'M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M17 8l-5-5-5 5M12 3v12', minus:'M5 12h14'
};
const ic=(n,c='')=>`<svg class="i ${c}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="${IC[n]}"/></svg>`;
const PH='data:image/svg+xml,'+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24"><rect width="24" height="24" fill="#2a2a2e"/><path d="M9 7l8 5-8 5z" fill="#777"/></svg>');
const MES=['janeiro','fevereiro','março','abril','maio','junho','julho','agosto','setembro','outubro','novembro','dezembro'];
const MES3=['jan','fev','mar','abr','mai','jun','jul','ago','set','out','nov','dez'];
const S={me:null,prefs:{},title:'',caps:{},items:[],view:'all',album:null,year:null,month:null,q:'',albums:[],tl:null,
 sel:new Set(),selecting:false,cursor:0,lastKey:null,curTiles:null,gcount:{},idx:new Map(),vi:-1,slide:false,scanFin:-1,lastSel:null,openYears:new Set()};

async function api(path,opts={}){
  const o={method:opts.method||'GET',headers:{}};
  if(opts.body!==undefined){o.method=opts.method||'POST';o.headers['Content-Type']='application/json';o.body=JSON.stringify(opts.body)}
  const r=await fetch(path,o); let d=null; try{d=await r.json()}catch(e){}
  if(!r.ok){ if(r.status===401&&S.me){location.reload()} throw new Error((d&&d.error)||('Erro '+r.status)) }
  return d;
}
function toast(msg,type=''){const t=document.createElement('div');t.className='toast '+type;t.textContent=msg;$('#toasts').appendChild(t);setTimeout(()=>t.remove(),type==='err'?5000:3000)}
function fmtDate(t,withTime=true){ if(!t)return ''; const [d,h]=t.split(' '); const [y,m,dd]=d.split('-').map(Number); const dt=new Date(y,m-1,dd);
  let s=dt.toLocaleDateString('pt-BR',{weekday:'long',day:'numeric',month:'long',year:'numeric'}); if(withTime&&h)s+=' às '+h.slice(0,5); return s }

/* ---------- modais ---------- */
function modal(html,{wide=false,onClose}={}){
  const w=document.createElement('div'); w.className='mback';
  w.innerHTML=`<div class="modal ${wide?'wide':''}" role="dialog"><button class="mclose" aria-label="Fechar">${ic('x')}</button>${html}</div>`;
  $('#modalRoot').appendChild(w); let closed=false;
  w.close=()=>{ if(closed)return; closed=true; w.remove(); onClose&&onClose() };
  w.addEventListener('mousedown',e=>{ if(e.target===w) w._down=true });
  w.addEventListener('click',e=>{ if((e.target===w&&w._down)||e.target.closest('.mclose')||e.target.closest('[data-x]')) w.close(); w._down=false });
  setTimeout(()=>{const f=w.querySelector('input:not([type=checkbox]),select');f&&f.focus()},30);
  return w;
}
function confirmBox(msg,ok='Confirmar',danger=false){return new Promise(res=>{let v=false;const m=modal(`<h2>Confirmar</h2><p>${msg}</p><div class="mfoot"><button class="btn ghost" data-x>Cancelar</button><button class="btn ${danger?'danger':'primary'}" id="cOk">${esc(ok)}</button></div>`,{onClose:()=>res(v)});$('#cOk',m).onclick=()=>{v=true;m.close()}})}
function promptBox(title,value='',ph='',ok='Salvar'){return new Promise(res=>{let v=null;const m=modal(`<h2>${esc(title)}</h2><form><input id="pIn" value="${esc(value)}" placeholder="${esc(ph)}"><div class="mfoot"><button type="button" class="btn ghost" data-x>Cancelar</button><button class="btn primary">${esc(ok)}</button></div></form>`,{onClose:()=>res(v)});$('form',m).onsubmit=e=>{e.preventDefault();v=$('#pIn',m).value.trim();m.close()}})}

function pickFolder(start){return new Promise(res=>{
  let cur='',val=null;
  const m=modal(`<h2>Escolher pasta de mídia</h2>
   <div class="fppath"><input id="fpIn" class="mono"><button class="btn" id="fpGo">Ir</button></div>
   <div class="fproots" id="fpRoots"></div><div class="fplist" id="fpList"></div>
   <p class="note" id="fpInfo"></p>
   <div class="mfoot"><button class="btn ghost" data-x>Cancelar</button><button class="btn primary" id="fpOk">${ic('check')} Usar esta pasta</button></div>`,{wide:false,onClose:()=>res(val)});
  const load=async p=>{ try{ const d=await api('/api/fs?path='+encodeURIComponent(p||'')); cur=d.path; $('#fpIn',m).value=d.path;
     $('#fpRoots',m).innerHTML=d.roots.map(r=>`<button class="btn sm" data-p="${esc(r)}">${ic(r.length<=3||r==='/'?'home':'folder')} ${esc(r)}</button>`).join('');
     const join=n=>d.path+(d.path.endsWith(d.sep)?'':d.sep)+n;
     $('#fpList',m).innerHTML=(d.parent?`<button data-p="${esc(d.parent)}">${ic('left')} <span>.. (voltar)</span></button>`:'')+
       (d.dirs.map(n=>`<button data-p="${esc(join(n))}">${ic('folder')} <span>${esc(n)}</span></button>`).join('')||'<div class="note" style="padding:12px">Sem subpastas</div>');
     $('#fpInfo',m).textContent=d.media_here?`${d.media_here} foto(s)/vídeo(s) diretamente nesta pasta.`:'Nenhuma foto ou vídeo diretamente nesta pasta (subpastas também são incluídas).';
   }catch(e){toast(e.message,'err')} };
  m.addEventListener('click',e=>{const b=e.target.closest('[data-p]'); if(b) load(b.dataset.p)});
  $('#fpGo',m).onclick=()=>load($('#fpIn',m).value);
  $('#fpIn',m).onkeydown=e=>{if(e.key==='Enter'){e.preventDefault();load($('#fpIn',m).value)}};
  $('#fpOk',m).onclick=()=>{val=cur;m.close()};
  load(start||'');
})}

/* ---------- autenticação ---------- */
async function boot(){
  const st=await api('/api/state'); S.title=st.title; S.caps=st.caps; S.version=st.version; document.title=st.title;
  if(st.setup) return renderSetup(st);
  if(!st.user) return renderLogin(st);
  startApp(st);
}
function authShell(inner){ $('#app').classList.add('hidden'); const a=$('#auth'); a.classList.remove('hidden'); a.innerHTML=`<div class="card"><div class="logo">${ic('image')}</div>${inner}</div>`; return a }
function renderSetup(st){ st=st||{};
  const a=authShell(`<h1>Bem-vindo ao seu álbum</h1><p class="sub">Configuração inicial — você será o administrador.</p>
   <form id="fS"><label class="f"><span>Nome do álbum</span><input name="title" value="Meu Álbum" maxlength="60"></label>
   <label class="f"><span>Usuário administrador</span><input name="username" required autocomplete="username"></label>
   <label class="f"><span>Senha</span><input name="password" type="password" required autocomplete="new-password"></label>
   <label class="f"><span>Confirmar senha</span><input name="password2" type="password" required autocomplete="new-password"></label>
   <label class="f"><span>Pasta com fotos e vídeos</span><div class="row"><input name="media_dir" class="mono" value="${esc(st.default_dir||'')}" placeholder="ex.: C:\\Users\\Você\\Pictures"><button type="button" class="btn" id="brw">${ic('folder')}</button></div>${/\.photoslibrary/i.test(st.default_dir||'')?'<small class="note">Biblioteca do app Fotos do Mac encontrada e usada como padrão (somente leitura).</small>':''}</label>
   <div class="err-t" id="err"></div><button class="btn primary block">Começar</button></form>`);
  $('#brw',a).onclick=async()=>{const p=await pickFolder($('[name=media_dir]',a).value); if(p)$('[name=media_dir]',a).value=p};
  $('#fS',a).onsubmit=async e=>{e.preventDefault(); const f=Object.fromEntries(new FormData(e.target));
    if(f.password!==f.password2) return $('#err',a).textContent='As senhas não conferem.';
    try{ await api('/api/setup',{body:f}); boot() }catch(er){ $('#err',a).textContent=er.message } };
}
function renderLogin(st){
  let mode='login';
  const draw=()=>{ const a=authShell(`<h1>${esc(st.title)}</h1><p class="sub">${mode==='login'?'Entre para ver as fotos e vídeos.':'Crie sua conta para acessar o álbum.'}</p>
    ${st.allow_registration?`<div class="tabs"><button data-m="login" class="${mode==='login'?'on':''}">Entrar</button><button data-m="reg" class="${mode==='reg'?'on':''}">Criar conta</button></div>`:''}
    <form id="fL"><label class="f"><span>Usuário</span><input name="username" required autocomplete="username"></label>
    <label class="f"><span>Senha</span><input name="password" type="password" required autocomplete="${mode==='login'?'current-password':'new-password'}"></label>
    ${mode==='reg'?'<label class="f"><span>Confirmar senha</span><input name="password2" type="password" required></label>':''}
    <div class="err-t" id="err"></div><button class="btn primary block">${mode==='login'?'Entrar':'Criar conta'}</button></form>`);
    $$('[data-m]',a).forEach(b=>b.onclick=()=>{mode=b.dataset.m;draw()});
    setTimeout(()=>$('[name=username]',a).focus(),20);
    $('#fL',a).onsubmit=async e=>{e.preventDefault(); const f=Object.fromEntries(new FormData(e.target));
      if(mode==='reg'&&f.password!==f.password2) return $('#err',a).textContent='As senhas não conferem.';
      try{ await api(mode==='login'?'/api/login':'/api/register',{body:f}); boot() }catch(er){ $('#err',a).textContent=er.message } };
  }; draw();
}

/* ---------- app ---------- */
function startApp(st){
  S.me=st.user; S.prefs=st.prefs; S.scanFin=st.scan?st.scan.finished:0; S.upload=st.upload;
  $('#auth').classList.add('hidden'); $('#app').classList.remove('hidden');
  $('#brand').innerHTML=`<div class="logo">${ic('image')}</div><span>${esc(S.title)}</span>`;
  $('#menuBtn').innerHTML=ic('menu'); const qi=$('#qIc'); if(qi) qi.outerHTML=ic('search');
  $('#selBtn').innerHTML=ic('check')+'<span>Selecionar</span>';
  $('#userBtn').textContent=S.me.username[0];
  $('#userMenu').innerHTML=`<div class="who"><b>${esc(S.me.username)}</b>${S.me.role==='admin'?'Administrador':'Usuário'}</div>
   <button data-a="settings">${ic('settings')} Configurações</button>${S.me.role==='admin'?`<button data-a="scan">${ic('refresh')} Escanear agora</button>`:''}<button data-a="logout">${ic('logout')} Sair</button>`;
  $('#upBtn').innerHTML=ic('upload')+'<span>Enviar</span>'; $('#upBtn').classList.toggle('hidden',!(S.upload&&S.upload.allowed));
  applyPrefs(); bindApp(); refreshAll(); pollScan();
}
function applyPrefs(){
  const P=S.prefs; let th=P.theme; if(th==='auto') th=matchMedia('(prefers-color-scheme: light)').matches?'light':'dark';
  document.documentElement.dataset.theme=th; $('meta[name=theme-color]').content=th==='light'?'#f6f5f2':'#0f0f10';
  const mob=innerWidth<=860; const sz={s:mob?78:110,m:mob?108:160,l:mob?160:240}[P.grid||'m'];
  document.documentElement.style.setProperty('--tile',sz+'px');
}
let bound=false;
function bindApp(){
  if(bound)return; bound=true;
  $('#menuBtn').onclick=()=>document.body.classList.toggle('drawer');
  $('#scrim').onclick=()=>document.body.classList.remove('drawer');
  $('#userBtn').onclick=e=>{e.stopPropagation();$('#userMenu').classList.toggle('hidden')};
  document.addEventListener('click',()=>$('#userMenu').classList.add('hidden'));
  $('#userMenu').onclick=async e=>{const b=e.target.closest('[data-a]'); if(!b)return; const a=b.dataset.a;
    if(a==='settings')openSettings(); else if(a==='scan'){try{await api('/api/admin/scan',{body:{}});toast('Escaneamento iniciado');pollScan()}catch(er){toast(er.message,'err')}}
    else if(a==='logout'){await api('/api/logout',{body:{}});location.reload()} };
  let qt; $('#q').oninput=e=>{clearTimeout(qt);qt=setTimeout(()=>{S.q=e.target.value.trim();loadItems()},280)};
  $('#selBtn').onclick=()=>setSelecting(!S.selecting);
  $('#side').onclick=sideClick;
  $('#grid').addEventListener('click',gridClick);
  bindLongPress();
  new IntersectionObserver(es=>{ if(es[0].isIntersecting) fill() },{rootMargin:'1400px'}).observe($('#sentinel'));
  $('#selBar').onclick=selAction;
  $('#viewHead').onclick=headClick;
  bindViewer();
  bindUpload();
  addEventListener('resize',()=>applyPrefs());
  matchMedia('(prefers-color-scheme: light)').addEventListener('change',applyPrefs);
  document.addEventListener('keydown',keys);
  addEventListener('popstate',()=>{ if(!$('#viewer').classList.contains('hidden')) closeViewer(true) });
}
async function loadTL(){ S.tl=await api('/api/timeline') }
async function loadAlbums(){ S.albums=(await api('/api/albums')).albums }
async function refreshAll(keep){ await Promise.all([loadTL(),loadAlbums()]); renderSide(); if(S.view==='albums')renderAlbumsPage(); else await loadItems(keep) }

function renderSide(){
  const T=S.tl||{months:[]}; const years={};
  T.months.forEach(m=>{const y=m.ym.slice(0,4);(years[y]=years[y]||{n:0,months:[]}).n+=m.n;years[y].months.push(m)});
  const on=(v)=>S.view===v&&!S.year?'on':'';
  let h=`<button class="nav ${on('all')}" data-view="all">${ic('grid')}<span>Tudo</span><span class="n">${T.total||0}</span></button>
   <button class="nav ${on('image')}" data-view="image">${ic('image')}<span>Fotos</span><span class="n">${T.image||0}</span></button>
   <button class="nav ${on('video')}" data-view="video">${ic('video')}<span>Vídeos</span><span class="n">${T.video||0}</span></button>
   <button class="nav ${on('fav')}" data-view="fav">${ic('heart')}<span>Favoritos</span><span class="n">${T.fav||0}</span></button>
   <h4>Linha do tempo</h4>`;
  const ys=Object.keys(years).sort().reverse();
  if(!ys.length) h+='<div class="empty-s">Sem mídias ainda</div>';
  ys.forEach(y=>{ const open=S.openYears.has(y); const act=S.year===y&&!S.month;
    h+=`<button class="nav ${open?'open':''} ${act?'on':''}" data-year="${y}">${ic('right','car')}<span>${y}</span><span class="n">${years[y].n}</span></button>`;
    if(open) years[y].months.forEach(m=>{ const mo=m.ym.slice(5,7); h+=`<button class="nav sub ${S.year===y&&S.month===mo?'on':''}" data-year="${y}" data-month="${mo}"><span>${MES[+mo-1]}</span><span class="n">${m.n}</span></button>` });
  });
  h+=`<h4><span>Álbuns</span><button data-newalb title="Novo álbum">${ic('plus')}</button></h4>
    <button class="nav ${S.view==='albums'?'on':''}" data-view="albums">${ic('album')}<span>Todos os álbuns</span><span class="n">${S.albums.length}</span></button>`;
  S.albums.forEach(a=>{ h+=`<button class="nav ${S.view==='album'&&S.album==a.id?'on':''}" data-album="${a.id}">${a.cover?`<img class="athumb" src="/thumb/${a.cover}" onerror="this.src='${PH}'">`:ic('album')}<span>${esc(a.name)}</span>${a.shared?'':ic('lock')}<span class="n">${a.n}</span></button>` });
  $('#side').innerHTML=h;
}
function sideClick(e){
  const b=e.target.closest('button'); if(!b)return;
  if(b.hasAttribute('data-newalb')) return newAlbum();
  const close=()=>document.body.classList.remove('drawer');
  if(b.dataset.view){ S.view=b.dataset.view; S.year=S.month=null; S.album=null; close(); renderSide(); return S.view==='albums'?renderAlbumsPage():loadItems() }
  if(b.dataset.album){ S.view='album'; S.album=+b.dataset.album; S.year=S.month=null; close(); renderSide(); return loadItems() }
  if(b.dataset.year){ const y=b.dataset.year, mo=b.dataset.month||null;
    if(!mo){ if(S.year===y&&!S.month&&S.openYears.has(y)){S.openYears.delete(y)} else S.openYears.add(y) }
    if(S.view==='albums'||S.view==='album'){S.view='all';S.album=null}
    S.year=y; S.month=mo; if(mo)close(); renderSide(); loadItems() }
}
async function newAlbum(ids){
  const name=await promptBox('Novo álbum','','Nome do álbum','Criar'); if(!name)return null;
  try{ const r=await api('/api/albums',{body:{name,shared:true}}); if(ids&&ids.length) await api(`/api/albums/${r.id}/items`,{body:{ids}});
    await loadAlbums(); renderSide(); toast('Álbum “'+name+'” criado','ok'); if(S.view==='albums')renderAlbumsPage(); return r.id }catch(e){toast(e.message,'err')}
}

/* ---------- itens / grade ---------- */
async function loadItems(keep){
  const p=new URLSearchParams();
  if(S.view==='image'||S.view==='video')p.set('kind',S.view);
  if(S.view==='fav')p.set('fav','1');
  if(S.view==='album')p.set('album',S.album);
  if(S.year)p.set('year',S.year); if(S.month)p.set('month',S.month); if(S.q)p.set('q',S.q);
  p.set('sort',S.prefs.sort||'desc');
  const y=scrollY;
  try{ S.items=(await api('/api/media?'+p)).items }catch(e){ toast(e.message,'err'); S.items=[] }
  for(const id of [...S.sel]) if(!S.items.some(it=>it[0]===id)) S.sel.delete(id);
  renderHead(); renderGrid();
  if(keep){ while(S.cursor<S.items.length&&document.body.scrollHeight<y+innerHeight*2) renderMore(); scrollTo(0,y) } else scrollTo(0,0);
  renderSel();
}
function viewTitle(){
  if(S.view==='album'){const a=S.albums.find(a=>a.id==S.album);return a?a.name:'Álbum'}
  return {all:'Tudo',image:'Fotos',video:'Vídeos',fav:'Favoritos'}[S.view]||'Tudo';
}
function renderHead(){
  const n=S.items.length; let h=`<h2>${esc(viewTitle())}</h2><span class="cnt">${n} ${n===1?'item':'itens'}</span>`;
  if(S.year) h+=`<span class="chip">${S.month?MES[+S.month-1]+' de ':''}${S.year}<button data-h="clearDate" title="Limpar">${ic('x')}</button></span>`;
  if(S.q) h+=`<span class="chip">“${esc(S.q)}”<button data-h="clearQ">${ic('x')}</button></span>`;
  h+='<span class="sp"></span>';
  if(S.view==='album'){ const a=S.albums.find(a=>a.id==S.album);
    if(a){ h+=`<span class="note">por ${esc(a.owner)} · ${a.shared?'compartilhado':'privado'}</span>`;
      if(a.can_edit) h+=`<button class="btn sm ghost" data-h="renAlb">${ic('edit')} Renomear</button><button class="btn sm ghost" data-h="shareAlb">${ic(a.shared?'lock':'share')} ${a.shared?'Tornar privado':'Compartilhar'}</button><button class="btn sm ghost danger" data-h="delAlb">${ic('trash')}</button>`; } }
  h+=`<button class="btn sm ghost" data-h="sort" title="Ordem">${ic(S.prefs.sort==='asc'?'sortup':'sort')} ${S.prefs.sort==='asc'?'Antigas primeiro':'Recentes primeiro'}</button>`;
  h+=`<div class="seg" title="Agrupar por">${[['day','Dia'],['month','Mês'],['year','Ano']].map(([k,l])=>`<button data-h="grp" data-g="${k}" class="${S.prefs.group_by===k?'on':''}">${l}</button>`).join('')}</div>`;
  $('#viewHead').innerHTML=h;
}
async function headClick(e){
  const b=e.target.closest('[data-h]'); if(!b)return; const a=b.dataset.h; const alb=S.albums.find(x=>x.id==S.album);
  if(a==='clearDate'){S.year=S.month=null;renderSide();loadItems()}
  else if(a==='clearQ'){S.q='';$('#q').value='';loadItems()}
  else if(a==='sort'){setPref('sort',S.prefs.sort==='asc'?'desc':'asc')}
  else if(a==='grp'){setPref('group_by',b.dataset.g)}
  else if(a==='renAlb'){const n=await promptBox('Renomear álbum',alb.name); if(n){await api('/api/albums/'+alb.id,{body:{name:n}});await loadAlbums();renderSide();renderHead()}}
  else if(a==='shareAlb'){await api('/api/albums/'+alb.id,{body:{shared:!alb.shared}});await loadAlbums();renderSide();renderHead();toast(alb.shared?'Álbum agora é privado':'Álbum visível para todos os usuários','ok')}
  else if(a==='delAlb'){ if(await confirmBox(`Excluir o álbum “${esc(alb.name)}”? As fotos não serão apagadas.`,'Excluir',true)){await api('/api/albums/'+alb.id,{method:'DELETE'});S.view='all';S.album=null;await loadAlbums();renderSide();loadItems()} }
}
function groupKey(t){const g=S.prefs.group_by;return g==='year'?t.slice(0,4):g==='day'?t.slice(0,10):t.slice(0,7)}
function groupLabel(k){ if(k.length===4)return k; const [y,m,d]=k.split('-'); if(!d)return MES[+m-1]+' de '+y; return fmtDate(k,false) }
function renderGrid(){
  const g=$('#grid'); g.innerHTML=''; S.cursor=0; S.lastKey=null; S.curTiles=null; S.gcount={}; S.idx=new Map();
  S.items.forEach((it,i)=>{const k=groupKey(it[2]);S.gcount[k]=(S.gcount[k]||0)+1;S.idx.set(it[0],i)});
  const em=$('#empty');
  if(!S.items.length){
    const lib=(S.tl&&S.tl.total)||0; let msg;
    const upHint=canUpload()?`<p><button class="btn primary" onclick="$('#upIn').click()">${ic('upload')} Enviar fotos</button></p><p class="note">ou arraste fotos e pastas para esta janela</p>`:'';
    if(S.view==='album'&&canUpload()&&uploadAlbum()) msg='<h3>Álbum vazio</h3><p>Arraste fotos para cá: elas são enviadas e entram neste álbum.</p>'+upHint;
    else if(!lib&&upHint) msg=`<h3>Nenhuma foto ou vídeo ainda</h3>${upHint}`;
    else if(!lib) msg=`<h3>Nenhuma foto ou vídeo ainda</h3>`+`<p>${S.me.role==='admin'?'Defina a pasta de mídia em Configurações → Biblioteca, ou aguarde o escaneamento.':'O administrador ainda não adicionou mídias.'}</p>${S.me.role==='admin'?`<button class="btn primary" onclick="openSettings('lib')">${ic('folder')} Configurar biblioteca</button>`:''}`;
    else if(S.view==='fav') msg='<h3>Sem favoritos</h3><p>Toque no coração ao ver uma foto para guardá-la aqui.</p>';
    else if(S.view==='album') msg='<h3>Álbum vazio</h3><p>Selecione fotos na galeria e use “Álbum” para adicioná-las.</p>';
    else msg='<h3>Nada encontrado</h3><p>Tente outro filtro ou busca.</p>';
    em.innerHTML=ic(S.view==='fav'?'heart':S.view==='album'?'album':'image')+msg; em.classList.remove('hidden');
  } else em.classList.add('hidden');
  fill();
}
function renderMore(){
  const g=$('#grid'); let added=0;
  while(S.cursor<S.items.length&&added<180){
    const it=S.items[S.cursor], key=groupKey(it[2]);
    if(key!==S.lastKey){ S.lastKey=key; const sec=document.createElement('section'); sec.className='grp'; sec.dataset.key=key;
      sec.innerHTML=`<h3><span>${esc(groupLabel(key))}</span><small>${S.gcount[key]} ${S.gcount[key]===1?'item':'itens'}</small><button class="gsel" data-key="${key}">Selecionar grupo</button></h3><div class="tiles"></div>`;
      g.appendChild(sec); S.curTiles=sec.querySelector('.tiles') }
    S.curTiles.appendChild(tile(it,S.cursor)); S.cursor++; added++;
  }
}
function fill(){ renderMore(); requestAnimationFrame(()=>{ if(S.cursor<S.items.length&&$('#sentinel').getBoundingClientRect().top<innerHeight+1400) fill() }) }
function tile(it,idx){
  const d=document.createElement('div'); d.className='tile'+(it[1]==='v'?' vid':'')+(S.sel.has(it[0])?' sel':''); d.dataset.id=it[0]; d.dataset.idx=idx;
  const img=new Image(); img.loading='lazy'; img.decoding='async'; img.alt=''; img.onload=()=>img.classList.add('ld');
  img.onerror=()=>{ if(it[1]==='v'){ const v=document.createElement('video'); v.muted=true; v.preload='metadata'; v.playsInline=true; v.src='/media/'+it[0]+'#t=0.5'; img.replaceWith(v) } else { img.src=PH } };
  img.src='/thumb/'+it[0]; d.appendChild(img);
  d.insertAdjacentHTML('beforeend',(it[1]==='v'?`<span class="badge">${ic('play')}</span>`:'')+(it[5]?`<span class="favb">${ic('heart')}</span>`:'')+`<span class="chk">${ic('check')}</span>`+(S.prefs.show_names==='1'?`<span class="nm">${esc(it[3])}</span>`:''));
  return d;
}
function refreshTile(id){ const el=$(`.tile[data-id="${id}"]`); const i=S.idx.get(id); if(el&&i!=null) el.replaceWith(tile(S.items[i],i)) }
let lpFired=false;
function gridClick(e){
  if(lpFired){lpFired=false;return}
  const gs=e.target.closest('.gsel'); if(gs){ const k=gs.dataset.key; const ids=S.items.filter(it=>groupKey(it[2])===k).map(it=>it[0]); const all=ids.every(id=>S.sel.has(id));
    ids.forEach(id=>all?S.sel.delete(id):S.sel.add(id)); if(!S.selecting)S.selecting=true; syncSel(); return }
  const t=e.target.closest('.tile'); if(!t)return; const id=+t.dataset.id, idx=+t.dataset.idx;
  if(e.shiftKey&&S.lastSel!=null){ const a=Math.min(idx,S.lastSel),b=Math.max(idx,S.lastSel); for(let i=a;i<=b;i++)S.sel.add(S.items[i][0]); S.selecting=true; syncSel(); return }
  if(S.selecting||e.ctrlKey||e.metaKey||e.target.closest('.chk')){ toggleSel(id); S.lastSel=idx; return }
  openViewer(idx);
}
function bindLongPress(){
  let tm=null,sx=0,sy=0; const g=$('#grid');
  g.addEventListener('pointerdown',e=>{ if(e.pointerType==='mouse')return; const t=e.target.closest('.tile'); if(!t)return; sx=e.clientX;sy=e.clientY;
    tm=setTimeout(()=>{ lpFired=true; toggleSel(+t.dataset.id); S.lastSel=+t.dataset.idx; navigator.vibrate&&navigator.vibrate(15) },480) });
  const cancel=()=>{clearTimeout(tm);tm=null};
  g.addEventListener('pointermove',e=>{ if(tm&&Math.hypot(e.clientX-sx,e.clientY-sy)>10)cancel() });
  g.addEventListener('pointerup',cancel); g.addEventListener('pointercancel',cancel);
  g.addEventListener('contextmenu',e=>{ if(e.target.closest('.tile')&&matchMedia('(hover:none)').matches)e.preventDefault() });
}
function toggleSel(id){ S.sel.has(id)?S.sel.delete(id):S.sel.add(id); S.selecting=true; syncSel() }
function syncSel(){ $$('.tile').forEach(t=>t.classList.toggle('sel',S.sel.has(+t.dataset.id))); renderSel() }
function setSelecting(on){ S.selecting=on; if(!on){S.sel.clear();S.lastSel=null} syncSel() }
function renderSel(){
  $('#app').classList.toggle('selecting',S.selecting); const b=$('#selBar');
  $('#selBtn').innerHTML=S.selecting?ic('x')+'<span>Cancelar</span>':ic('check')+'<span>Selecionar</span>';
  if(!S.selecting){b.classList.add('hidden');return}
  const n=S.sel.size, dis=n?'':'disabled', alb=S.view==='album'?S.albums.find(a=>a.id==S.album):null;
  b.innerHTML=`<b>${n} selecionado${n===1?'':'s'}</b><button class="btn sm ghost" data-s="all">Tudo</button>
   <button class="btn sm" data-s="fav" ${dis}>${ic('heart')} Favoritar</button><button class="btn sm" data-s="unfav" ${dis}>Desfavoritar</button>
   <button class="btn sm" data-s="album" ${dis}>${ic('album')} Álbum</button>${alb&&alb.can_edit?`<button class="btn sm danger" data-s="rmalb" ${dis}>${ic('trash')} Remover do álbum</button>`:''}
   <button class="icon" data-s="cancel" title="Cancelar">${ic('x')}</button>`;
  b.classList.remove('hidden');
}
async function selAction(e){
  const b=e.target.closest('[data-s]'); if(!b)return; const a=b.dataset.s, ids=[...S.sel];
  try{
    if(a==='cancel') return setSelecting(false);
    if(a==='all'){ const all=S.items.length===S.sel.size; S.items.forEach(it=>all?S.sel.delete(it[0]):S.sel.add(it[0])); return syncSel() }
    if(a==='fav'||a==='unfav'){ await setFav(ids,a==='fav'); toast(a==='fav'?`${ids.length} adicionado(s) aos favoritos`:'Removido(s) dos favoritos','ok'); setSelecting(false) }
    if(a==='album'){ if(await albumPicker(ids)) setSelecting(false) }
    if(a==='rmalb'){ await api(`/api/albums/${S.album}/items`,{body:{ids,remove:true}}); toast('Removido(s) do álbum','ok'); setSelecting(false); await loadAlbums(); renderSide(); loadItems(true) }
  }catch(er){toast(er.message,'err')}
}
async function setFav(ids,on){
  await api('/api/fav',{body:{ids,on}});
  ids.forEach(id=>{const i=S.idx.get(id); if(i!=null){S.items[i][5]=on?1:0; refreshTile(id)}});
  await loadTL(); renderSide();
  if(S.view==='fav'&&!on) loadItems(true);
}
function albumPicker(ids){return new Promise(res=>{
  const ed=S.albums.filter(a=>a.can_edit); let done=false;
  const m=modal(`<h2>Adicionar ${ids.length} ${ids.length===1?'item':'itens'} a um álbum</h2>
   <div class="alist">${ed.map(a=>`<button data-a="${a.id}">${a.cover?`<img class="athumb" src="/thumb/${a.cover}">`:ic('album')}<span>${esc(a.name)}</span><small>${a.n}</small></button>`).join('')||'<div class="note" style="padding:12px">Você ainda não tem álbuns.</div>'}</div>
   <div class="mfoot"><button class="btn" id="nA">${ic('plus')} Novo álbum</button></div>`,{onClose:()=>res(done)});
  m.addEventListener('click',async e=>{const b=e.target.closest('[data-a]'); if(!b)return;
    try{ await api(`/api/albums/${b.dataset.a}/items`,{body:{ids}}); const a=S.albums.find(x=>x.id==b.dataset.a); toast(`Adicionado a “${a.name}”`,'ok'); done=true; m.close(); await loadAlbums(); renderSide() }catch(er){toast(er.message,'err')} });
  $('#nA',m).onclick=async()=>{ m.close(); const id=await newAlbum(ids); res(!!id) };
})}
function renderAlbumsPage(){
  $('#viewHead').innerHTML=`<h2>Álbuns</h2><span class="cnt">${S.albums.length}</span><span class="sp"></span><button class="btn sm primary" data-h2="new">${ic('plus')} Novo álbum</button>`;
  $('#viewHead').querySelector('[data-h2]').onclick=()=>newAlbum();
  S.items=[]; S.cursor=0; $('#empty').classList.add('hidden');
  $('#grid').innerHTML=S.albums.length?`<div class="albums-grid">${S.albums.map(a=>`<button class="acard" data-album="${a.id}"><div class="cv">${a.cover?`<img src="/thumb/${a.cover}" loading="lazy" onerror="this.src='${PH}'">`:ic('album')}</div><b>${esc(a.name)}</b><small>${a.n} ${a.n===1?'item':'itens'} · ${esc(a.owner)}${a.shared?'':' · privado'}</small></button>`).join('')}</div>`
    :`<div class="empty">${ic('album')}<h3>Nenhum álbum</h3><p>Crie álbuns para organizar e compartilhar fotos com os outros usuários.</p></div>`;
  $$('.acard').forEach(c=>c.onclick=()=>{S.view='album';S.album=+c.dataset.album;renderSide();loadItems()});
  renderSel();
}
async function setPref(k,v){
  S.prefs[k]=String(v); applyPrefs();
  try{ await api('/api/prefs',{body:{[k]:v}}) }catch(e){toast(e.message,'err')}
  if(S.view==='albums')return;
  if(k==='sort')loadItems(); else if(k==='group_by'||k==='show_names'){renderHead();renderGrid()}
}

/* ---------- escaneamento ---------- */
let scanT=null;
async function pollScan(){
  clearTimeout(scanT);
  try{ const d=await api('/api/scan'); const ind=$('#scanInd');
    if(d.running){ ind.innerHTML=ic('loader')+`<b>Escaneando… ${d.found}</b>`; ind.classList.remove('hidden') } else ind.classList.add('hidden');
    if(S.onScan) S.onScan(d);
    if(!d.running&&d.finished&&d.finished!==S.scanFin){ const prev=S.scanFin; S.scanFin=d.finished; if(d.changed&&prev!==-1){ await refreshAll(true); if(d.added)toast(`${d.added} nova(s) mídia(s) encontrada(s)`,'ok') } }
    scanT=setTimeout(pollScan,d.running?2000:15000);
  }catch(e){ scanT=setTimeout(pollScan,20000) }
}

/* ---------- visualizador ---------- */
const V={Z:{s:1,x:0,y:0},ptr:new Map(),start:null,pinch:null,lastTap:0,timer:null,idle:null};
function bindViewer(){
  const v=$('#viewer');
  $('[data-v=close]').innerHTML=ic('left'); $('[data-v=prev]').innerHTML=ic('left'); $('[data-v=next]').innerHTML=ic('right');
  $('[data-v=fav]').innerHTML=ic('heart'); $('[data-v=slide]').innerHTML=ic('play'); $('[data-v=info]').innerHTML=ic('info'); $('[data-v=album]').innerHTML=ic('album'); $('#vDl').innerHTML=ic('download');
  v.addEventListener('click',e=>{ const b=e.target.closest('[data-v]'); if(!b)return; e.stopPropagation(); const a=b.dataset.v;
    if(a==='close')closeViewer(); else if(a==='prev')go(-1); else if(a==='next')go(1); else if(a==='fav')favCur();
    else if(a==='info')toggleInfo(); else if(a==='slide')toggleSlide(); else if(a==='album')albumPicker([S.items[S.vi][0]]) });
  $('#vStrip').addEventListener('click',e=>{const im=e.target.closest('img'); if(im)showAt(+im.dataset.j)});
  v.addEventListener('mousemove',poke);
  const st=$('#vStage');
  st.addEventListener('wheel',e=>{ if(!st.querySelector('img'))return; e.preventDefault(); zoomBy(e.deltaY<0?1.18:1/1.18,e.clientX,e.clientY) },{passive:false});
  st.addEventListener('dblclick',e=>{ if(e.pointerType==='touch')return; toggleZoom(e.clientX,e.clientY) });
  st.addEventListener('pointerdown',e=>{
    if(e.target.tagName==='VIDEO'||e.target.closest('.verr'))return;
    st.setPointerCapture(e.pointerId); V.ptr.set(e.pointerId,{x:e.clientX,y:e.clientY});
    if(V.ptr.size===1) V.start={x:e.clientX,y:e.clientY,zx:V.Z.x,zy:V.Z.y,t:Date.now()};
    else if(V.ptr.size===2){ const [a,b]=[...V.ptr.values()]; V.pinch={d:Math.hypot(a.x-b.x,a.y-b.y)||1,s:V.Z.s}; V.start=null }
    st.classList.add('drag');
  });
  st.addEventListener('pointermove',e=>{
    if(!V.ptr.has(e.pointerId))return; V.ptr.set(e.pointerId,{x:e.clientX,y:e.clientY});
    if(V.ptr.size===2&&V.pinch){ const [a,b]=[...V.ptr.values()]; V.Z.s=clamp(V.pinch.s*Math.hypot(a.x-b.x,a.y-b.y)/V.pinch.d,1,6); if(V.Z.s===1){V.Z.x=V.Z.y=0} applyZ() }
    else if(V.ptr.size===1&&V.start){ const dx=e.clientX-V.start.x,dy=e.clientY-V.start.y;
      if(V.Z.s>1){V.Z.x=V.start.zx+dx;V.Z.y=V.start.zy+dy;applyZ()}
      else{ const im=st.querySelector('img'); if(im) im.style.transform=`translate(${dx}px,${Math.max(0,dy)*.7}px)` } }
  });
  st.addEventListener('pointerup',e=>{
    if(!V.ptr.has(e.pointerId))return; V.ptr.delete(e.pointerId);
    if(V.ptr.size===1){ const p=[...V.ptr.values()][0]; V.start={x:p.x,y:p.y,zx:V.Z.x,zy:V.Z.y,t:0}; V.pinch=null; return }
    if(V.ptr.size>0)return;
    st.classList.remove('drag'); const s=V.start; V.start=null; V.pinch=null; if(!s){applyZ();return}
    const dx=e.clientX-s.x, dy=e.clientY-s.y, tap=Math.abs(dx)<8&&Math.abs(dy)<8&&Date.now()-s.t<300;
    if(V.Z.s<=1&&!tap){
      if(Math.abs(dx)>60&&Math.abs(dx)>Math.abs(dy)){ go(dx<0?1:-1); return }
      if(dy>120&&dy>Math.abs(dx)){ closeViewer(); return }
    }
    applyZ();
    if(tap){ const t=Date.now();
      if(t-V.lastTap<300){ V.lastTap=0; toggleZoom(e.clientX,e.clientY) }
      else{ V.lastTap=t; if(e.pointerType!=='mouse') setTimeout(()=>{ if(V.lastTap===t) $('#viewer').classList.toggle('idle') },310) } }
  });
  st.addEventListener('pointercancel',e=>{ V.ptr.delete(e.pointerId); V.start=null; V.pinch=null; st.classList.remove('drag'); applyZ() });
}
function poke(){ const v=$('#viewer'); v.classList.remove('idle'); clearTimeout(V.idle); V.idle=setTimeout(()=>{ if(!$('#vInfo').classList.contains('hidden'))return; v.classList.add('idle') },2800) }
function applyZ(){ const im=$('#vStage img'); if(im) im.style.transform=`translate(${V.Z.x}px,${V.Z.y}px) scale(${V.Z.s})`; $('#vStage').classList.toggle('zoomed',V.Z.s>1) }
function resetZ(){ V.Z={s:1,x:0,y:0} }
function zoomBy(f,cx,cy){ const s0=V.Z.s, s=clamp(s0*f,1,6); if(cx!=null){ const r=$('#vStage').getBoundingClientRect(); const ox=cx-r.width/2, oy=cy-r.height/2; V.Z.x=ox-(ox-V.Z.x)*s/s0; V.Z.y=oy-(oy-V.Z.y)*s/s0 } V.Z.s=s; if(s===1){V.Z.x=V.Z.y=0} applyZ() }
function toggleZoom(cx,cy){ if(V.Z.s>1){resetZ();applyZ()} else zoomBy(2.5,cx,cy) }
function openViewer(i){ const v=$('#viewer'); v.classList.remove('hidden'); document.body.style.overflow='hidden'; history.pushState({viewer:1},''); showAt(i); poke() }
function closeViewer(fromPop){
  const v=$('#viewer'); if(v.classList.contains('hidden'))return; stopSlide(); v.classList.add('hidden'); $('#vStage').innerHTML=''; document.body.style.overflow='';
  if(!fromPop&&history.state&&history.state.viewer) history.back();
  while(S.cursor<=S.vi&&S.cursor<S.items.length) renderMore();
  const t=$(`.tile[data-idx="${S.vi}"]`); t&&t.scrollIntoView({block:'nearest'});
}
const needsJpg=n=>/\.(heic|heif|tiff?)$/i.test(n);
const srcFor=it=>'/media/'+it[0]+(needsJpg(it[3])?'?jpg=1':'');
function go(d){ showAt(S.vi+d) }
function showAt(i){
  const n=S.items.length; if(!n)return closeViewer(); i=((i%n)+n)%n; S.vi=i; const it=S.items[i];
  resetZ(); clearTimeout(V.timer); const st=$('#vStage'); st.innerHTML=`<div class="vspin">${ic('loader')}</div>`;
  const errHtml=msg=>`<div class="verr">${msg}<br><a class="btn sm" href="/media/${it[0]}?dl=1">${ic('download')} Baixar arquivo</a></div>`;
  let el;
  if(it[1]==='v'){ el=document.createElement('video'); el.controls=true; el.autoplay=true; el.playsInline=true; el.src='/media/'+it[0];
    el.onloadeddata=()=>{const s=st.querySelector('.vspin');s&&s.remove()};
    el.onerror=()=>{st.innerHTML=errHtml('Este formato de vídeo não pode ser reproduzido pelo navegador.')};
    el.onended=()=>{ if(S.slide) go(1) };
  } else { el=new Image(); el.draggable=false; el.alt=it[3];
    el.onload=()=>{const s=st.querySelector('.vspin');s&&s.remove(); if(S.slide) V.timer=setTimeout(()=>go(1),(+S.prefs.slideshow||4)*1000)};
    el.onerror=()=>{st.innerHTML=errHtml('Este formato de imagem não é suportado pelo navegador'+(S.caps.pil?'.':' (instale o Pillow para converter).'))};
    el.src=srcFor(it) }
  st.appendChild(el);
  $('#vName').textContent=it[3]; $('#vDate').textContent=fmtDate(it[2])+(it[4]?' · '+it[4]:'');
  $('#vCount').textContent=(i+1)+' / '+n;
  const fb=$('[data-v=fav]'); fb.classList.toggle('on',!!it[5]); fb.title=it[5]?'Remover dos favoritos (F)':'Favoritar (F)';
  $('#vDl').href='/media/'+it[0]+'?dl=1';
  [i+1,i-1].forEach(j=>{const x=S.items[((j%n)+n)%n]; if(x&&x[1]==='i'){const p=new Image();p.src=srcFor(x)}});
  strip(); if(!$('#vInfo').classList.contains('hidden')) loadInfo();
}
function strip(){ const s=$('#vStrip'),n=S.items.length,a=Math.max(0,S.vi-15),b=Math.min(n,S.vi+16); s.innerHTML='';
  for(let j=a;j<b;j++){ const im=new Image(); im.loading='lazy'; im.dataset.j=j; if(j===S.vi)im.className='on'; im.onerror=()=>{im.onerror=null;im.src=PH}; im.src='/thumb/'+S.items[j][0]; s.appendChild(im) }
  const on=s.querySelector('.on'); on&&on.scrollIntoView({inline:'center',block:'nearest'}) }
async function favCur(){ const it=S.items[S.vi]; try{ await setFav([it[0]],!it[5]); const fb=$('[data-v=fav]'); fb.classList.toggle('on',!!it[5]); toast(it[5]?'Adicionado aos favoritos':'Removido dos favoritos','ok'); if(S.view==='fav'&&!it[5]){ closeViewer() } }catch(e){toast(e.message,'err')} }
function toggleInfo(){ const p=$('#vInfo'); p.classList.toggle('hidden'); $('#viewer').classList.toggle('withinfo',!p.classList.contains('hidden')); $('[data-v=info]').classList.toggle('act',!p.classList.contains('hidden')); if(!p.classList.contains('hidden')){loadInfo();poke()} }
async function loadInfo(){
  const it=S.items[S.vi], p=$('#vInfo'); p.innerHTML='<p class="note">Carregando…</p>';
  try{ const d=await api('/api/media/'+it[0]); if(S.items[S.vi][0]!==it[0])return;
    p.innerHTML=`<h3>${esc(d.name)}</h3><dl>
     <dt>Data</dt><dd>${esc(fmtDate(d.taken))}</dd><dt>Origem da data</dt><dd>${esc(d.src)}</dd>
     ${S.me.role==='admin'?`<dd style="margin-top:8px"><div class="row"><input type="datetime-local" step="1" id="iDate" value="${esc(d.taken.replace(' ','T'))}"><button class="btn sm" id="iSave">Corrigir</button></div></dd>`:''}
     <dt>Caminho</dt><dd class="mono">${esc(d.path)}</dd><dt>Tamanho</dt><dd>${esc(d.size)}${d.dims?' · '+esc(d.dims):''}</dd>
     <dt>Modificado em</dt><dd>${esc(fmtDate(d.modified))}</dd>
     <dt>Álbuns</dt><dd>${d.albums.length?d.albums.map(a=>`<span class="tagl">${esc(a.name)}</span>`).join(''):'<span style="color:#888">Nenhum</span>'}</dd></dl>`;
    const sv=$('#iSave',p); if(sv) sv.onclick=async()=>{ try{ const r=await api(`/api/media/${it[0]}/date`,{body:{taken:$('#iDate',p).value}}); it[2]=r.taken; toast('Data corrigida — a galeria foi reorganizada','ok'); $('#vDate').textContent=fmtDate(r.taken); loadInfo(); const keepId=it[0]; await loadTL(); renderSide(); await loadItems(true); const ni=S.idx.get(keepId); if(ni!=null){S.vi=ni; $('#vCount').textContent=(ni+1)+' / '+S.items.length; strip()} }catch(e){toast(e.message,'err')} };
  }catch(e){ p.innerHTML=`<p class="note">${esc(e.message)}</p>` }
}
function toggleSlide(){ S.slide?stopSlide():startSlide() }
function startSlide(){ S.slide=true; $('[data-v=slide]').innerHTML=ic('pause'); $('[data-v=slide]').classList.add('act'); $('#viewer').classList.add('idle');
  const it=S.items[S.vi]; if(it&&it[1]==='i') V.timer=setTimeout(()=>go(1),(+S.prefs.slideshow||4)*1000) }
function stopSlide(){ S.slide=false; clearTimeout(V.timer); const b=$('[data-v=slide]'); b.innerHTML=ic('play'); b.classList.remove('act') }

function keys(e){
  if(e.target.matches('input,textarea,select'))return;
  if(!$('#viewer').classList.contains('hidden')){
    const vid=$('#vStage video');
    if(e.key==='ArrowRight')go(1); else if(e.key==='ArrowLeft')go(-1);
    else if(e.key==='Escape'){ if(!$('#vInfo').classList.contains('hidden'))toggleInfo(); else closeViewer() }
    else if(e.key===' '){ e.preventDefault(); if(vid&&!S.slide){vid.paused?vid.play():vid.pause()} else toggleSlide() }
    else if(e.key==='f'||e.key==='F')favCur(); else if(e.key==='i'||e.key==='I')toggleInfo();
    else if(e.key==='+'||e.key==='=')zoomBy(1.25); else if(e.key==='-')zoomBy(.8); else if(e.key==='0'){resetZ();applyZ()}
    poke(); return;
  }
  if(e.key==='Escape'){ const m=$$('.mback').pop(); if(m)m.close(); else if(S.selecting)setSelecting(false); else document.body.classList.remove('drawer') }
  if((e.ctrlKey||e.metaKey)&&e.key==='a'&&!$('.mback')&&S.items.length){ e.preventDefault(); S.items.forEach(it=>S.sel.add(it[0])); S.selecting=true; syncSel() }
}

/* ---------- envio (drag and drop + botão) ---------- */
const UP={q:[],active:0,max:3,changed:false,raf:0};
const EXT_OK=/\.(jpe?g|jpe|png|gif|webp|bmp|avif|heic|heif|tiff?|mp4|m4v|mov|webm|ogv|mkv|3gp|avi|mts|m2ts|wmv)$/i;
const canUpload=()=>!!(S.upload&&S.upload.allowed);
function uploadAlbum(){ if(S.view!=='album')return null; const a=S.albums.find(x=>x.id==S.album); return a&&a.can_edit?a:null }
const fmtMB=b=>b>=1073741824?(b/1073741824).toFixed(1)+' GB':(b/1048576).toFixed(1)+' MB';
function bindUpload(){
  $('#upBtn').onclick=()=>{ if(S.upload&&S.upload.error) return toast(S.upload.error,'err'); $('#upIn').click() };
  $('#upIn').onchange=e=>{ addFiles([...e.target.files]); e.target.value='' };
  $('#dropIc').innerHTML=ic('upload'); $('#upMin').innerHTML=ic('minus'); $('#upX').innerHTML=ic('x');
  $('#upMin').onclick=()=>$('#upPanel').classList.toggle('min');
  $('#upX').onclick=async()=>{ const pend=UP.q.filter(j=>j.st==='fila'||j.st==='enviando').length;
    if(pend&&!await confirmBox(`Cancelar ${pend} envio(s) em andamento?`,'Cancelar envios',true))return;
    UP.q.forEach(j=>{ if(j.st==='fila')j.st='cancelado'; if(j.x)j.x.abort() }); UP.q=[]; $('#upPanel').classList.add('hidden') };
  let depth=0; const hasFiles=e=>e.dataTransfer&&[...e.dataTransfer.types].includes('Files');
  const active=()=>!$('#app').classList.contains('hidden')&&$('#viewer').classList.contains('hidden');
  addEventListener('dragenter',e=>{ if(!hasFiles(e)||!active())return; e.preventDefault(); depth++;
    if(!canUpload())return; const a=uploadAlbum();
    $('#dropTo').textContent=S.upload.error?S.upload.error:a?`As fotos entram no álbum “${a.name}”`:`Serão organizadas por data em ${S.upload.pattern.replace('{Y}','AAAA').replace('{m}','MM').replace('{d}','DD')}`;
    $('#drop').classList.remove('hidden') });
  addEventListener('dragover',e=>{ if(!hasFiles(e))return; e.preventDefault(); e.dataTransfer.dropEffect=canUpload()&&active()?'copy':'none' });
  addEventListener('dragleave',e=>{ if(!hasFiles(e))return; depth=Math.max(0,depth-1); if(!depth)$('#drop').classList.add('hidden') });
  addEventListener('drop',async e=>{ if(!hasFiles(e))return; e.preventDefault(); depth=0; $('#drop').classList.add('hidden');
    if(!active())return; if(!canUpload())return toast('Você não tem permissão para enviar fotos.','err'); if(S.upload.error)return toast(S.upload.error,'err');
    addFiles(await filesFromDrop(e.dataTransfer)) });
  addEventListener('beforeunload',e=>{ if(UP.q.some(j=>j.st==='fila'||j.st==='enviando')){e.preventDefault();e.returnValue=''} });
}
async function filesFromDrop(dt){
  const entries=[...(dt.items||[])].filter(i=>i.kind==='file').map(i=>i.webkitGetAsEntry&&i.webkitGetAsEntry()).filter(Boolean);
  if(!entries.length) return [...dt.files];
  const out=[]; const walk=async en=>{
    if(en.isFile) out.push(await new Promise((res,rej)=>en.file(res,rej)));
    else if(en.isDirectory){ const r=en.createReader(); let b; do{ b=await new Promise((res,rej)=>r.readEntries(res,rej)); for(const c of b) await walk(c) }while(b.length) } };
  for(const en of entries){ try{ await walk(en) }catch(e){} }
  return out;
}
function addFiles(files){
  if(!files.length)return; const a=uploadAlbum(), max=(S.upload.max_mb||2048)*1048576; let skip=0, big=0;
  for(const f of files){ if(f.name.startsWith('.')||!EXT_OK.test(f.name)){skip++;continue} if(f.size>max){big++;continue} UP.q.push({f,alb:a?a.id:null,st:'fila',p:0}) }
  if(skip) toast(`${skip} arquivo(s) ignorado(s): só fotos e vídeos são aceitos`,'err');
  if(big) toast(`${big} arquivo(s) acima do limite de ${S.upload.max_mb} MB`,'err');
  $('#upPanel').classList.remove('hidden','min'); renderUp(); pump();
}
function pump(){
  while(UP.active<UP.max){ const j=UP.q.find(x=>x.st==='fila'); if(!j)break; sendFile(j) }
  if(!UP.active&&UP.q.length&&!UP.q.some(x=>x.st==='fila')) finishUp();
}
function sendFile(j){
  j.st='enviando'; UP.active++; const x=new XMLHttpRequest(); j.x=x;
  const q=new URLSearchParams({name:j.f.name,mtime:j.f.lastModified||0}); if(j.alb)q.set('album',j.alb);
  x.open('POST','/api/upload?'+q); x.setRequestHeader('Content-Type','application/octet-stream');
  x.upload.onprogress=e=>{ if(e.lengthComputable){ j.p=e.loaded/e.total; renderUpSoon() } };
  x.onload=()=>{ let d={}; try{d=JSON.parse(x.responseText)}catch(e){}
    if(x.status===200){ j.st=d.duplicate?'dup':'ok'; j.p=1; UP.changed=true } else { j.st='erro'; j.err=d.error||('Erro '+x.status) } fin(j) };
  x.onerror=()=>{ j.st='erro'; j.err='Falha de conexão'; fin(j) };
  x.onabort=()=>{ j.st='cancelado'; fin(j) };
  x.send(j.f);
}
function fin(j){ UP.active--; j.x=null; renderUp(); pump() }
async function finishUp(){
  const c=k=>UP.q.filter(j=>j.st===k).length, ok=c('ok'), dup=c('dup'), er=c('erro');
  if(ok||dup) toast(`${ok} enviado(s)${dup?` · ${dup} já existia(m)`:''}${er?` · ${er} com erro`:''}`,er?'err':'ok'); else if(er) toast(`${er} envio(s) com erro`,'err');
  if(UP.changed){ UP.changed=false; await refreshAll(true) }
  if(!er) setTimeout(()=>{ if(!UP.q.some(j=>j.st==='fila'||j.st==='enviando')){ UP.q=[]; $('#upPanel').classList.add('hidden') } },4000);
}
function renderUpSoon(){ if(!UP.raf) UP.raf=requestAnimationFrame(()=>{UP.raf=0;renderUp()}) }
function renderUp(){
  const q=UP.q, tot=q.reduce((a,j)=>a+j.f.size,0)||1, sent=q.reduce((a,j)=>a+j.f.size*(j.st==='ok'||j.st==='dup'?1:j.p),0);
  const pend=q.filter(j=>j.st==='fila'||j.st==='enviando').length, done=q.filter(j=>j.st==='ok'||j.st==='dup').length;
  $('#upTitle').textContent=pend?`Enviando ${done+1} de ${q.length} · ${Math.round(sent*100/tot)}% de ${fmtMB(tot)}`:`Envio concluído: ${done} de ${q.length}`;
  $('#upBar').style.width=(sent*100/tot)+'%';
  const lab={fila:'na fila',enviando:'',ok:'✓ enviado',dup:'já existia',erro:'erro',cancelado:'cancelado'};
  const rows=[...q.filter(j=>j.st==='erro'),...q.filter(j=>j.st==='enviando'),...q.filter(j=>j.st==='fila').slice(0,20),...q.filter(j=>j.st==='ok'||j.st==='dup').slice(-15).reverse()];
  $('#upList').innerHTML=rows.map(j=>`<div class="uprow"><span class="nm" title="${esc(j.f.name)}">${esc(j.f.name)}</span><span class="s ${j.st==='ok'||j.st==='dup'?'ok':j.st==='erro'?'er':''}">${j.st==='enviando'?Math.round(j.p*100)+'%':lab[j.st]}</span>${j.st==='enviando'?`<div class="bar"><i style="width:${j.p*100}%"></i></div>`:''}${j.err?`<span class="s er" style="grid-column:1/-1">${esc(j.err)}</span>`:''}</div>`).join('');
}

/* ---------- configurações ---------- */
const seg=(k,opts,cur)=>`<div class="seg">${opts.map(([v,l])=>`<button data-pref="${k}" data-val="${v}" class="${cur===v?'on':''}">${l}</button>`).join('')}</div>`;
const sw=(attr,on)=>`<label class="switch"><input type="checkbox" ${attr} ${on?'checked':''}><span></span></label>`;
function openSettings(tab='prefs'){
  const adm=S.me.role==='admin';
  const tabs=[['prefs','Preferências'],['acct','Conta']].concat(adm?[['gen','Geral'],['lib','Biblioteca'],['org','Organizar'],['users','Usuários'],['log','Registro']]:[]);
  const m=modal(`<h2>Configurações</h2><div class="stabs">${tabs.map(([k,l])=>`<button data-tab="${k}">${l}</button>`).join('')}</div><div id="stBody"></div>`,{wide:true,onClose:()=>{S.onScan=null;clearTimeout(orgT)}});
  const show=t=>{ $$('[data-tab]',m).forEach(b=>b.classList.toggle('on',b.dataset.tab===t)); S.onScan=null; clearTimeout(orgT); const body=$('#stBody',m); body.innerHTML='<p class="note">Carregando…</p>'; TABS[t](body,m) };
  $$('[data-tab]',m).forEach(b=>b.onclick=()=>show(b.dataset.tab)); show(tabs.some(t=>t[0]===tab)?tab:'prefs');
}
let orgT=null;
const TABS={
 prefs(b){ const P=S.prefs;
  b.innerHTML=`<p class="note">Estas preferências são suas e ficam salvas na sua conta (valem em qualquer aparelho).</p>
   <div class="srow"><div class="l"><b>Tema</b></div>${seg('theme',[['dark','Escuro'],['light','Claro'],['auto','Sistema']],P.theme)}</div>
   <div class="srow"><div class="l"><b>Tamanho das miniaturas</b></div>${seg('grid',[['s','Pequeno'],['m','Médio'],['l','Grande']],P.grid)}</div>
   <div class="srow"><div class="l"><b>Organizar galeria por</b><small>Agrupamento automático pela data da foto</small></div>${seg('group_by',[['day','Dia'],['month','Mês'],['year','Ano']],P.group_by)}</div>
   <div class="srow"><div class="l"><b>Ordem</b></div>${seg('sort',[['desc','Recentes primeiro'],['asc','Antigas primeiro']],P.sort)}</div>
   <div class="srow"><div class="l"><b>Apresentação de slides</b><small>Segundos em cada foto</small></div><input type="number" min="1" max="60" style="width:90px" id="pSl" value="${esc(P.slideshow)}"></div>
   <div class="srow"><div class="l"><b>Mostrar nomes dos arquivos</b><small>Exibe o nome sobre cada miniatura</small></div>${sw('id="pNm"',P.show_names==='1')}</div>`;
  b.onclick=e=>{const x=e.target.closest('[data-pref]'); if(!x)return; $$(`[data-pref="${x.dataset.pref}"]`,b).forEach(y=>y.classList.toggle('on',y===x)); setPref(x.dataset.pref,x.dataset.val)};
  $('#pSl',b).onchange=e=>setPref('slideshow',clamp(+e.target.value||4,1,60));
  $('#pNm',b).onchange=e=>setPref('show_names',e.target.checked?'1':'0');
 },
 acct(b){
  b.innerHTML=`<div class="box"><b>${esc(S.me.username)}</b> · ${S.me.role==='admin'?'Administrador':'Usuário'}</div>
   <form id="fP" style="max-width:380px"><h3 style="font-size:15px">Alterar senha</h3>
   <label class="f"><span>Senha atual</span><input name="old" type="password" required autocomplete="current-password"></label>
   <label class="f"><span>Nova senha</span><input name="new" type="password" required autocomplete="new-password"></label>
   <label class="f"><span>Confirmar nova senha</span><input name="new2" type="password" required></label>
   <button class="btn primary">Salvar senha</button></form>`;
  b.onclick=null;
  $('#fP',b).onsubmit=async e=>{e.preventDefault(); const f=Object.fromEntries(new FormData(e.target)); if(f.new!==f.new2)return toast('As senhas não conferem','err');
   try{await api('/api/me/password',{body:f});toast('Senha alterada','ok');e.target.reset()}catch(er){toast(er.message,'err')}};
 },
 async gen(b){ b.onclick=null; const d=await api('/api/admin/config'), c=d.config;
  b.innerHTML=`<form id="fG"><label class="f"><span>Nome do álbum</span><input name="app_title" value="${esc(c.app_title)}" maxlength="60"></label>
   <div class="srow"><div class="l"><b>Permitir cadastro de novos usuários</b><small>Qualquer pessoa com acesso ao endereço poderá criar uma conta</small></div>${sw('name="allow_registration"',c.allow_registration==='1')}</div>
   <div class="srow"><div class="l"><b>Tamanho das miniaturas (px)</b><small>Maior = mais nítido, ocupa mais espaço</small></div><input name="thumb_size" type="number" min="120" max="800" step="20" style="width:100px" value="${esc(c.thumb_size)}"></div>
   <h3 style="font-size:15px;margin:20px 0 4px">Envio de fotos (arrastar e soltar)</h3>
   <div class="srow"><div class="l"><b>Quem pode enviar</b><small>Botão “Enviar” e arrastar fotos/pastas para a janela</small></div>${seg('upload_policy',[['off','Ninguém'],['admin','Administradores'],['all','Todos']],c.upload_policy)}</div>
   <label class="f" style="margin-top:12px"><span>Pasta dos envios, dentro da pasta de mídia — {Y} ano · {m} mês · {M} mês por extenso · {d} dia · {u} usuário</span><input name="upload_pattern" class="mono" value="${esc(c.upload_pattern)}"></label>
   <div class="srow"><div class="l"><b>Tamanho máximo por arquivo (MB)</b></div><input name="upload_max_mb" type="number" min="1" max="20480" style="width:110px" value="${esc(c.upload_max_mb)}"></div>
   ${S.upload&&S.upload.error?`<div class="box note noc">${esc(S.upload.error)}</div>`:''}
   <div class="mfoot"><button class="btn primary">Salvar</button></div></form>
   <div class="box note">Dados do app: <span class="mono">${esc(d.data_dir)}</span><br>Versão ${esc(S.version||'')}</div>`;
  let pol=c.upload_policy;
  b.onclick=e=>{ const x=e.target.closest('[data-pref=upload_policy]'); if(!x)return; pol=x.dataset.val; $$('[data-pref=upload_policy]',b).forEach(y=>y.classList.toggle('on',y===x)) };
  $('#fG',b).onsubmit=async e=>{e.preventDefault(); const f=e.target; try{ await api('/api/admin/config',{body:{app_title:f.app_title.value,allow_registration:f.allow_registration.checked?'1':'0',thumb_size:f.thumb_size.value,upload_policy:pol,upload_pattern:f.upload_pattern.value,upload_max_mb:f.upload_max_mb.value}});
   S.title=f.app_title.value; document.title=S.title; $('#brand span').textContent=S.title;
   const st=await api('/api/state'); S.upload=st.upload; $('#upBtn').classList.toggle('hidden',!canUpload()); toast('Configurações salvas','ok') }catch(er){toast(er.message,'err')}};
 },
 async lib(b){ b.onclick=null; const d=await api('/api/admin/config'), c=d.config;
  const iv=[['0','Desligado'],['60','A cada 1 min'],['300','A cada 5 min'],['900','A cada 15 min'],['3600','A cada 1 hora'],['21600','A cada 6 horas']];
  if(!iv.some(x=>x[0]===c.scan_interval)) iv.push([c.scan_interval,c.scan_interval+' s']);
  b.innerHTML=`<form id="fB"><label class="f"><span>Pasta de fotos e vídeos</span><div class="row"><input name="media_dir" class="mono" value="${esc(c.media_dir)}" placeholder="Escolha uma pasta"><button type="button" class="btn" id="brw">${ic('folder')} Procurar</button></div></label>
   <div class="srow"><div class="l"><b>Incluir subpastas</b></div>${sw('name="include_subdirs"',c.include_subdirs==='1')}</div>
   <label class="f" style="margin-top:12px"><span>Ignorar pastas com estes nomes (separados por vírgula)</span><input name="exclude_dirs" value="${esc(c.exclude_dirs)}"></label>
   <div class="srow"><div class="l"><b>Verificar novas fotos automaticamente</b><small>Detecta arquivos adicionados, alterados ou removidos</small></div><select name="scan_interval" style="width:auto">${iv.map(([v,l])=>`<option value="${v}" ${v===c.scan_interval?'selected':''}>${l}</option>`).join('')}</select></div>
   <div class="mfoot"><button class="btn primary">Salvar</button></div></form>
   <div class="box"><div class="row" style="justify-content:space-between;flex-wrap:wrap"><div><b>Índice da biblioteca</b><div class="note" id="scSt"></div></div>
   <div class="row"><button class="btn sm" id="scGo">${ic('refresh')} Escanear agora</button><button class="btn sm ghost" id="thClr">Limpar miniaturas</button></div></div><div class="prog hidden" id="scPr"><i style="width:100%;opacity:.5"></i></div></div>
   <div class="box note">Miniaturas de fotos: ${d.caps.pillow?'<span class="okc">Pillow instalado ✓</span>':d.caps.sips?'<span class="okc">sips do macOS ✓</span> (HEIC suportado)':'<span class="noc">Pillow não instalado</span> — as fotos originais serão usadas (mais lento). Instale com <span class="mono">pip install pillow</span>'}<br>
   Miniaturas de vídeos: ${d.caps.ffmpeg?'<span class="okc">ffmpeg encontrado ✓</span>':'<span class="noc">ffmpeg não encontrado</span> — o navegador gera a prévia. Instale o ffmpeg e coloque-o no PATH.'}</div>`;
  $('#brw',b).onclick=async()=>{const p=await pickFolder($('[name=media_dir]',b).value); if(p)$('[name=media_dir]',b).value=p};
  $('#fB',b).onsubmit=async e=>{e.preventDefault(); const f=e.target; try{ const r=await api('/api/admin/config',{body:{media_dir:f.media_dir.value,include_subdirs:f.include_subdirs.checked?'1':'0',exclude_dirs:f.exclude_dirs.value,scan_interval:f.scan_interval.value}});
    toast(r.changed.length?'Salvo'+(r.changed.some(k=>['media_dir','include_subdirs','exclude_dirs'].includes(k))?' — reescaneando a biblioteca…':''):'Nada mudou','ok'); pollScan() }catch(er){toast(er.message,'err')}};
  $('#scGo',b).onclick=async()=>{try{await api('/api/admin/scan',{body:{}});pollScan()}catch(er){toast(er.message,'err')}};
  $('#thClr',b).onclick=async()=>{ if(!await confirmBox('Apagar todas as miniaturas em cache? Elas serão recriadas conforme você navegar.'))return; const r=await api('/api/admin/thumbs/clear',{body:{}}); toast(r.removed+' miniaturas removidas','ok') };
  const upd=s=>{ const el=$('#scSt',b); if(!el)return; $('#scPr',b).classList.toggle('hidden',!s.running); $('#scGo',b).disabled=s.running;
    el.innerHTML=s.running?`Escaneando… ${s.found} arquivos verificados`:s.error?`<span class="noc">${esc(s.error)}</span>`:s.finished?`${d.media_count!=null?'':''}Último escaneamento: ${new Date(s.finished*1000).toLocaleString('pt-BR')} · ${s.found} itens (+${s.added}, ${s.updated} atualizados, −${s.removed})`:'Ainda não escaneado' };
  S.onScan=upd; api('/api/scan').then(upd);
 },
 async org(b){ b.onclick=null; const d=await api('/api/admin/config'), c=d.config;
  b.innerHTML=`<p class="note" style="margin-top:0">Reorganiza os arquivos <b>no disco</b> em pastas por data (a galeria já é organizada automaticamente por data sem mexer nos arquivos). Use a prévia antes de executar.</p>
   <label class="f"><span>Pasta de destino (vazio = a própria biblioteca)</span><div class="row"><input id="oDest" class="mono" value="${esc(c.organize_dest)}" placeholder="${esc(c.media_dir)}"><button type="button" class="btn" id="oBrw">${ic('folder')}</button></div></label>
   <label class="f"><span>Padrão das pastas</span><input id="oPat" class="mono" value="${esc(c.organize_pattern)}"></label>
   <div class="presets">${['{Y}/{m}','{Y}/{M}','{Y}/{Y}-{m}-{d}','{Y}/{m}/{d}','{Y}'].map(p=>`<button data-p="${p}">${p}</button>`).join('')}</div>
   <p class="note">Marcadores: <span class="mono">{Y}</span> ano · <span class="mono">{y}</span> ano com 2 dígitos · <span class="mono">{m}</span> mês · <span class="mono">{M}</span> mês por extenso (ex.: 05-Maio) · <span class="mono">{d}</span> dia</p>
   <div class="srow"><div class="l"><b>Operação</b><small>Mover mantém favoritos e álbuns. Copiar exige destino fora da biblioteca.</small></div>${seg('omode',[['move','Mover'],['copy','Copiar']],'move')}</div>
   <div class="mfoot"><button class="btn" id="oPrev">Gerar prévia</button><button class="btn primary" id="oRun" disabled>Executar</button></div>
   <div id="oOut"></div>`;
  let mode='move';
  if(/\.photoslibrary/i.test(c.media_dir)){ mode='copy'; $$('[data-pref=omode]',b).forEach(y=>y.classList.toggle('on',y.dataset.val==='copy'));
    b.insertAdjacentHTML('afterbegin','<div class="box note">A pasta atual é a <b>biblioteca do app Fotos do Mac</b>: ela nunca é alterada. Use <b>Copiar</b> para gerar cópias organizadas por data numa pasta fora dela (com os nomes originais das fotos).</div>') }
  b.onclick=e=>{ const p=e.target.closest('.presets [data-p]'); if(p){$('#oPat',b).value=p.dataset.p; $('#oRun',b).disabled=true}
    const s=e.target.closest('[data-pref=omode]'); if(s){mode=s.dataset.val; $$('[data-pref=omode]',b).forEach(y=>y.classList.toggle('on',y===s)); $('#oRun',b).disabled=true} };
  $('#oBrw',b).onclick=async()=>{const p=await pickFolder($('#oDest',b).value||c.media_dir); if(p){$('#oDest',b).value=p;$('#oRun',b).disabled=true}};
  $('#oDest',b).oninput=$('#oPat',b).oninput=()=>$('#oRun',b).disabled=true;
  const body=()=>({dest:$('#oDest',b).value,pattern:$('#oPat',b).value});
  let last=null;
  $('#oPrev',b).onclick=async()=>{ try{ const r=await api('/api/admin/organize',{body:{...body(),mode:'preview'}}); last=r;
    $('#oOut',b).innerHTML=`<div class="box"><b>${r.count} arquivo(s) serão ${mode==='move'?'movidos':'copiados'}</b> para <span class="mono">${esc(r.dest)}</span>${r.count>r.sample.length?` (mostrando ${r.sample.length})`:''}
     <div class="pre mono" style="margin-top:8px">${r.sample.map(([s,t])=>`<div><span>${esc(s)}</span>→<span>${esc(t)}</span></div>`).join('')||'Tudo já está organizado neste padrão.'}</div></div>`;
    $('#oRun',b).disabled=!r.count }catch(er){toast(er.message,'err')} };
  $('#oRun',b).onclick=async()=>{ if(!last)return;
    const warn=mode==='move'?(last.inside?'Os arquivos serão movidos para novas pastas dentro da biblioteca. Favoritos e álbuns são mantidos.':'<b>Atenção:</b> o destino está fora da biblioteca — os arquivos sairão do álbum.'):'Os arquivos serão copiados para o destino.';
    if(!await confirmBox(`${warn}<br><br>Confirmar ${mode==='move'?'movimentação':'cópia'} de ${last.count} arquivo(s)?`,mode==='move'?'Mover arquivos':'Copiar arquivos',mode==='move'))return;
    try{ await api('/api/admin/organize',{body:{...body(),mode}}); $('#oRun',b).disabled=true; trackOrg(b) }catch(er){toast(er.message,'err')} };
  const st=await api('/api/admin/organize'); if(st.running) trackOrg(b);
 },
 async users(b){ b.onclick=null; const d=await api('/api/admin/users');
  const fmt=t=>t?new Date(t*1000).toLocaleString('pt-BR',{dateStyle:'short',timeStyle:'short'}):'—';
  b.innerHTML=`<div class="twrap"><table class="t"><thead><tr><th>Usuário</th><th>Papel</th><th>Ativo</th><th>Último acesso</th><th></th></tr></thead><tbody>
   ${d.users.map(u=>`<tr data-u="${u.id}"><td><b>${esc(u.username)}</b>${u.id===S.me.id?' <span class="note">(você)</span>':''}</td>
    <td><select data-f="role"><option value="user" ${u.role==='user'?'selected':''}>Usuário</option><option value="admin" ${u.role==='admin'?'selected':''}>Administrador</option></select></td>
    <td>${sw('data-f="active"',u.active)}</td><td class="note">${fmt(u.last_login)}</td>
    <td style="white-space:nowrap"><button class="btn sm ghost" data-f="pw">Nova senha</button>${u.id!==S.me.id?`<button class="icon" data-f="del" title="Excluir">${ic('trash')}</button>`:''}</td></tr>`).join('')}
   </tbody></table></div>
   <form id="fU" class="box"><b>Adicionar usuário</b><div class="row" style="margin-top:10px;flex-wrap:wrap"><input name="username" placeholder="Usuário" required style="flex:1;min-width:140px"><input name="password" type="password" placeholder="Senha" required style="flex:1;min-width:140px"><select name="role" style="width:auto"><option value="user">Usuário</option><option value="admin">Administrador</option></select><button class="btn primary">${ic('plus')} Adicionar</button></div></form>`;
  const tb=$('tbody',b);
  tb.onchange=async e=>{ const tr=e.target.closest('[data-u]'), f=e.target.dataset.f; const body=f==='role'?{role:e.target.value}:{active:e.target.checked};
    try{ await api('/api/admin/users/'+tr.dataset.u,{body}); toast('Usuário atualizado','ok') }catch(er){ toast(er.message,'err'); TABS.users(b) } };
  tb.onclick=async e=>{ const x=e.target.closest('[data-f]'); if(!x||x.tagName==='SELECT'||x.tagName==='INPUT')return; const tr=x.closest('[data-u]'), id=tr.dataset.u, name=$('b',tr).textContent;
    try{ if(x.dataset.f==='pw'){ const p=await promptBox('Nova senha para '+name,'','Mínimo 4 caracteres'); if(p){await api('/api/admin/users/'+id,{body:{password:p}});toast('Senha redefinida','ok')} }
     if(x.dataset.f==='del'&&await confirmBox(`Excluir o usuário <b>${esc(name)}</b>? Os álbuns dele passam para você.`,'Excluir',true)){ await api('/api/admin/users/'+id,{method:'DELETE'}); toast('Usuário excluído','ok'); TABS.users(b); loadAlbums().then(renderSide) } }catch(er){toast(er.message,'err')} };
  $('#fU',b).onsubmit=async e=>{e.preventDefault(); try{ await api('/api/admin/users',{body:Object.fromEntries(new FormData(e.target))}); toast('Usuário criado','ok'); TABS.users(b) }catch(er){toast(er.message,'err')}};
 },
 async log(b){ b.onclick=null; const d=await api('/api/admin/log?limit=300');
  b.innerHTML=`<div class="row" style="justify-content:space-between"><p class="note" style="margin:0">Registro de atividades (logins, cadastros, escaneamentos, alterações).</p><button class="btn sm" id="lR">${ic('refresh')} Atualizar</button></div>
   <div class="twrap"><table class="t" style="margin-top:8px"><thead><tr><th>Quando</th><th>Usuário</th><th>Ação</th><th>Detalhes</th></tr></thead><tbody>
   ${d.log.map(l=>`<tr><td class="note" style="white-space:nowrap">${new Date(l.ts*1000).toLocaleString('pt-BR',{dateStyle:'short',timeStyle:'short'})}</td><td>${esc(l.user)}</td><td>${esc(l.action)}</td><td class="note">${esc(l.detail)}</td></tr>`).join('')||'<tr><td colspan="4" class="note">Vazio</td></tr>'}</tbody></table></div>`;
  $('#lR',b).onclick=()=>TABS.log(b);
 }
};
async function trackOrg(b){
  clearTimeout(orgT); const out=$('#oOut',b); if(!out)return;
  try{ const s=await api('/api/admin/organize'); const pct=s.total?Math.round(s.done*100/s.total):0;
    out.innerHTML=`<div class="box"><b>${s.running?'Organizando…':'Concluído'}</b> ${s.done}/${s.total}${s.errors?` · <span class="noc">${s.errors} erro(s)</span>`:''}<div class="prog"><i style="width:${s.running?pct:100}%"></i></div>${s.last_error?`<div class="note">${esc(s.last_error)}</div>`:''}</div>`;
    if(s.running) orgT=setTimeout(()=>trackOrg(b),800); else { toast('Organização concluída','ok'); pollScan() }
  }catch(e){}
}

boot().catch(e=>{document.body.innerHTML='<p style="padding:30px">Erro ao iniciar: '+esc(e.message)+'</p>'});
</script>
</body>
</html>
'''

if __name__ == '__main__':
    main()
