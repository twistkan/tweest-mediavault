"""Local catalog. Original media is only ever opened for reading."""
from __future__ import annotations
import hashlib
import json
import os
import re
import sqlite3
import threading
import tempfile
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

PHOTO_EXT = {'.jpg', '.jpeg', '.png', '.webp', '.bmp', '.tif', '.tiff', '.heic', '.heif'}
VIDEO_EXT = {'.mp4', '.mov', '.m4v', '.avi', '.mkv', '.3gp', '.mts', '.m2ts', '.wmv'}

MONTH_NAMES=('January','February','March','April','May','June','July','August','September','October','November','December')
LIBRARY_YEAR = "COALESCE(substr(m.manual_date,1,4),substr(NULLIF(m.taken_date,''),1,4),NULLIF(m.folder_year,''),substr(m.date,1,4))"
LIBRARY_MONTH = "COALESCE(substr(m.manual_date,6,2),substr(NULLIF(m.taken_date,''),6,2),NULLIF(m.folder_month,''),substr(m.date,6,2))"


def validated_photo_date(value):
    if not isinstance(value, str):
        raise ValueError('Enter a valid date in YYYY-MM-DD format.')
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError('Enter a valid date in YYYY-MM-DD format.') from None
    if parsed.isoformat() != value:
        raise ValueError('Enter a valid date in YYYY-MM-DD format.')
    return value

def folder_month(path):
    """Read archive month folders without touching the original media."""
    parts=Path(path).parts[:-1]
    for index in range(len(parts)-1,-1,-1):
        part=parts[index].lower()
        for number,name in enumerate(MONTH_NAMES,1):
            if re.search(r'(?<![a-z])'+name[:3].lower()+r'(?:'+name[3:].lower()+r')?(?![a-z])',part):return f'{number:02}'
        match=re.fullmatch(r'(?:19|20)\d{2}[-_ .](0?[1-9]|1[0-2])',part)
        if match:return f'{int(match[1]):02}'
        if re.fullmatch(r'0?[1-9]|1[0-2]',part) and index>0 and re.fullmatch(r'(?:19|20)\d{2}',parts[index-1]):return f'{int(part):02}'
    return ''

def file_key(path):
    return hashlib.sha256(os.path.normcase(os.path.abspath(path)).encode('utf-8')).hexdigest()

def folder_year(path):
    for part in reversed(Path(path).parts[:-1]):
        found=re.findall(r'(?<!\d)((?:19|20)\d{2})(?!\d)',part)
        if found:return found[-1]
    return ''

class Catalog:
    def __init__(self, home):
        self.home = Path(home).resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.thumbs = self.home / 'thumbnails'
        self.thumbs.mkdir(exist_ok=True)
        self.database = self.home / 'library.sqlite3'
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, path TEXT UNIQUE NOT NULL);
            CREATE TABLE IF NOT EXISTS media(
                key TEXT PRIMARY KEY, source INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
                path TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL,
                mtime INTEGER NOT NULL, date TEXT, duration REAL DEFAULT 0,
                width INTEGER DEFAULT 0, height INTEGER DEFAULT 0, thumb TEXT, error TEXT,
                embedding BLOB, ai_done INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS media_date ON media(date);
            CREATE INDEX IF NOT EXISTS media_source ON media(source);
            CREATE TABLE IF NOT EXISTS annotations(key TEXT PRIMARY KEY, tags TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS favourites(key TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS people(id INTEGER PRIMARY KEY, name TEXT, feature BLOB NOT NULL);
            CREATE TABLE IF NOT EXISTS faces(id INTEGER PRIMARY KEY,
                media_key TEXT REFERENCES media(key) ON DELETE CASCADE,
                person INTEGER REFERENCES people(id), x INTEGER,y INTEGER,w INTEGER,h INTEGER,
                feature BLOB NOT NULL, confirmed INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS faces_media ON faces(media_key);
            CREATE INDEX IF NOT EXISTS faces_person ON faces(person);
            CREATE TABLE IF NOT EXISTS folder_checks(path TEXT PRIMARY KEY,completed TEXT NOT NULL);
            ''')
            if 'taken_date' not in {r[1] for r in db.execute('PRAGMA table_info(media)')}:
                # NULL means the capture metadata has not been checked by this version.
                db.execute('ALTER TABLE media ADD COLUMN taken_date TEXT')
            if 'manual_date' not in {r[1] for r in db.execute('PRAGMA table_info(media)')}:
                db.execute('ALTER TABLE media ADD COLUMN manual_date TEXT')
            if 'recycled' not in {r[1] for r in db.execute('PRAGMA table_info(media)')}:
                db.execute('ALTER TABLE media ADD COLUMN recycled INTEGER NOT NULL DEFAULT 0')
            if 'folder_month' not in {r[1] for r in db.execute('PRAGMA table_info(media)')}:
                db.execute("ALTER TABLE media ADD COLUMN folder_month TEXT NOT NULL DEFAULT ''")
                # Upgrade cached paths only; keep all face embeddings and thumbnails.
                rows=db.execute('SELECT key,path FROM media').fetchall()
                db.executemany('UPDATE media SET folder_month=? WHERE key=?',[(folder_month(r['path']),r['key']) for r in rows])
            if 'folder_year' not in {r[1] for r in db.execute('PRAGMA table_info(media)')}:
                db.execute("ALTER TABLE media ADD COLUMN folder_year TEXT NOT NULL DEFAULT ''")
                rows=db.execute('SELECT key,path FROM media').fetchall()
                db.executemany('UPDATE media SET folder_year=? WHERE key=?',[(folder_year(r['path']),r['key']) for r in rows])

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA journal_mode=WAL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def sources(self):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT * FROM sources ORDER BY path')]

    def add_source(self, path):
        path = str(Path(path).resolve())
        if Path(path).is_relative_to(self.home):
            raise ValueError("The app's cache cannot be added as a source folder.")
        if not Path(path).is_dir():
            raise ValueError('Choose a folder that is currently connected.')
        # Overlapping roots would give ambiguous ownership of cached items.
        for source in self.sources():
            a, b = os.path.normcase(source['path']), os.path.normcase(path)
            if a == b:
                return source['id']
            try:
                if os.path.commonpath([a, b]) in (a, b):
                    raise ValueError('This folder overlaps an existing source. Choose its parent or remove the overlapping source first.')
            except ValueError as error:
                if 'overlaps' in str(error):
                    raise
        with self.connect() as db:
            return db.execute('INSERT INTO sources(path) VALUES(?)', (path,)).lastrowid

    def row(self, key, *, include_recycled=False):
        with self.connect() as db:
            r = db.execute('SELECT media.*,COALESCE(annotations.tags,\'[]\') tags,EXISTS(SELECT 1 FROM favourites f WHERE f.key=media.key) favourite FROM media LEFT JOIN annotations USING(key) WHERE key=? AND (recycled=0 OR ?)', (key, include_recycled)).fetchone()
            if r is None:
                return None
            result = dict(r)
            result['date'] = result['manual_date'] or result['date']
            return result

    def set_photo_date(self, key, corrected_date):
        if corrected_date is not None:
            corrected_date = validated_photo_date(corrected_date)
        with self.connect() as db:
            result = db.execute(
                "UPDATE media SET manual_date=? WHERE key=? AND kind='photo' AND recycled=0",
                (corrected_date, key),
            )
            if not result.rowcount:
                raise ValueError('Select an indexed photo to set its date.')

    def years(self):
        with self.connect() as db:
            return [row[0] for row in db.execute(
                f"SELECT DISTINCT {LIBRARY_YEAR} year FROM media m "
                "WHERE m.recycled=0 "
                "ORDER BY year DESC"
            ) if row[0]]

    def items(self, text='', kind='', source=None, year='', limit=500, offset=0, favourite_only=False, month='', count_only=False, place=''):
        terms, args = ['m.recycled=0'], []
        if kind:
            terms.append('m.kind=?'); args.append(kind)
        if source:
            terms.append('m.source=?'); args.append(source)
        if year:
            terms.append(LIBRARY_YEAR+'=?'); args.append(str(year))
        if month:
            terms.append(LIBRARY_MONTH+'=?'); args.append(str(month).zfill(2))
        if favourite_only:
            terms.append('EXISTS(SELECT 1 FROM favourites f WHERE f.key=m.key)')
        if place:
            terms.append("""EXISTS(SELECT 1 FROM json_each(
                CASE WHEN json_valid(a.tags) THEN a.tags ELSE '[]' END) tag
                WHERE tag.type='text' AND lower(substr(tag.value,1,6))='place:'
                AND trim(substr(tag.value,7)) = ? COLLATE NOCASE)""")
            args.append(place)
        if text.strip():
            # Literal substring matching. User underscores and percent signs are not SQL wildcards.
            q = '%'+text.strip().replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
            terms.append("(m.name LIKE ? ESCAPE '\\' OR a.tags LIKE ? ESCAPE '\\' OR EXISTS(SELECT 1 FROM faces f JOIN people p ON p.id=f.person WHERE f.media_key=m.key AND p.name LIKE ? ESCAPE '\\'))")
            args += [q, q, q]
        where = ' WHERE '+' AND '.join(terms) if terms else ''
        with self.connect() as db:
            if count_only:return db.execute('SELECT COUNT(*) FROM media m LEFT JOIN annotations a ON a.key=m.key'+where,args).fetchone()[0]
            columns='m.key,m.source,m.path,m.name,m.kind,m.size,m.mtime,COALESCE(m.manual_date,m.date) date,m.manual_date,m.duration,m.width,m.height,m.thumb,m.error,m.ai_done'
            return [dict(r) for r in db.execute('SELECT '+columns+',COALESCE(a.tags,\'[]\') tags,EXISTS(SELECT 1 FROM favourites f WHERE f.key=m.key) favourite FROM media m LEFT JOIN annotations a ON a.key=m.key'+where+' ORDER BY COALESCE(m.manual_date,m.date) DESC,m.path LIMIT ? OFFSET ?', args+[limit, offset])]

    def places(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute('''
                SELECT MIN(place) AS name, COUNT(DISTINCT key) AS count FROM (
                    SELECT m.key, trim(substr(tag.value,7)) AS place
                    FROM media m JOIN annotations a ON a.key=m.key
                    JOIN json_each(CASE WHEN json_valid(a.tags) THEN a.tags ELSE '[]' END) tag
                    WHERE m.recycled=0 AND tag.type='text' AND lower(substr(tag.value,1,6))='place:'
                )
                WHERE place != '' GROUP BY place COLLATE NOCASE ORDER BY name COLLATE NOCASE
            ''')]

    def set_favourite(self,key,value):
        with self.connect() as db:
            if value: db.execute('INSERT OR IGNORE INTO favourites SELECT key FROM media WHERE key=?',(key,))
            else: db.execute('DELETE FROM favourites WHERE key=?',(key,))

    def ai_pending(self):
        with self.connect() as db:
            return db.execute("SELECT COUNT(*) FROM media WHERE recycled=0 AND kind='photo' AND error IS NULL AND ai_done=0").fetchone()[0]

    def people_search(self,text,**filters):
        """Literal name/tag text hits first, then tentative faces, within all filters."""
        limit=filters.pop('limit',500)
        candidates=self.items(limit=1000000,**filters)
        lookup={r['key']:r for r in candidates}
        exact=self.items(text=text,limit=1000000,**filters)
        confirmed={r['key'] for r in exact}
        keys=list(dict.fromkeys([r['key'] for r in exact]+self.person_matches(text)))
        rows=[]
        for key in keys:
            if key in lookup:
                row=lookup[key]; row['_possible']=key not in confirmed; rows.append(row)
        return rows[:limit]

    def count(self):
        with self.connect() as db:
            return db.execute('SELECT COUNT(*) FROM media WHERE recycled=0').fetchone()[0]

    def recycle(self, key, expected_path, expected_stamp, device, inode):
        from media_actions import recycle_original

        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT path,size,mtime FROM media WHERE key=? AND recycled=0',(key,)).fetchone()
            if not row or tuple(row) != (expected_path, *expected_stamp):
                raise ValueError('The catalog entry changed. Open the item again.')
            path=Path(row['path'])
            if path.is_symlink() or not path.is_file():
                raise ValueError('The original file is unavailable.')
            info=path.stat()
            if (info.st_size,info.st_mtime_ns,info.st_dev,info.st_ino)!=(*expected_stamp,device,inode):
                raise ValueError('The original changed. Rescan its folder before deleting it.')
            recycle_original(path.resolve(strict=True))
            db.execute('UPDATE media SET recycled=1 WHERE key=?',(key,))

    def set_tags(self, key, tags):
        values = list(dict.fromkeys(t.strip() for t in tags if t.strip()))
        with self.connect() as db:
            db.execute('INSERT OR REPLACE INTO annotations VALUES(?,?)', (key, json.dumps(values, ensure_ascii=False)))

    def forget(self, source_id=None, keep_labels=True):
        """Unregister sources and remove owned cache only, never original media."""
        with self.connect() as db:
            where, args = (' WHERE source=?', (source_id,)) if source_id else ('', ())
            keys = [r[0] for r in db.execute('SELECT key FROM media'+where, args)]
            if not keep_labels:
                db.executemany('DELETE FROM annotations WHERE key=?', [(k,) for k in keys])
                db.executemany('DELETE FROM favourites WHERE key=?',[(k,) for k in keys])
                if source_id is None:
                    db.execute('DELETE FROM annotations')
                    db.execute('DELETE FROM favourites')
            if source_id:
                db.execute('DELETE FROM sources WHERE id=?', (source_id,))
            else:
                db.execute('DELETE FROM sources')
            if not keep_labels:
                db.execute('DELETE FROM people WHERE id NOT IN (SELECT person FROM faces WHERE person IS NOT NULL)')
        for key in keys:
            # Never trust a database-supplied file path for deletion.
            if len(key)==64 and all(c in '0123456789abcdef' for c in key):
                (self.thumbs / (key+'.jpg')).unlink(missing_ok=True)
        return len(keys)

    def faces(self, key):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT f.*,p.name FROM faces f LEFT JOIN people p ON p.id=f.person WHERE media_key=? ORDER BY f.x', (key,))]

    def name_face(self, face_id, name):
        name = name.strip()
        if not name:
            raise ValueError('Enter a name.')
        with self.connect() as db:
            face = db.execute('SELECT * FROM faces WHERE id=?', (face_id,)).fetchone()
            person = db.execute('SELECT id FROM people WHERE name=? COLLATE NOCASE', (name,)).fetchone()
            if person:
                person_id = person[0]
            else:
                # Only the chosen face is confirmed. Other matches remain suggestions.
                person_id = db.execute('INSERT INTO people(name,feature) VALUES(?,?)', (name, face['feature'])).lastrowid
            db.execute('UPDATE faces SET person=?,confirmed=1 WHERE id=?', (person_id, face_id))

    def unname_face(self, face_id):
        with self.connect() as db:
            db.execute('UPDATE faces SET person=NULL,confirmed=0 WHERE id=?', (face_id,))

    def has_named_person(self, text):
        if not text.strip():return False
        q='%'+text.strip().replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        with self.connect() as db:
            return bool(db.execute("SELECT 1 FROM people WHERE name LIKE ? ESCAPE '\\' LIMIT 1",(q,)).fetchone())

    def person_matches(self, name, minimum=.50):
        import numpy as np
        if not name.strip():return []
        q='%'+name.strip().replace('\\','\\\\').replace('%','\\%').replace('_','\\_')+'%'
        with self.connect() as db:
            templates = [np.frombuffer(r[0], dtype=np.float32) for r in db.execute("SELECT feature FROM people WHERE name LIKE ? ESCAPE '\\'", (q,))]
            templates += [np.frombuffer(r[0], dtype=np.float32) for r in db.execute("SELECT f.feature FROM faces f JOIN people p ON p.id=f.person WHERE p.name LIKE ? ESCAPE '\\' AND f.confirmed=1", (q,))]
            if not templates:
                return []
            results = {}
            for face in db.execute('SELECT media_key,feature FROM faces'):
                f = np.frombuffer(face['feature'], dtype=np.float32)
                score = max(float(f @ t) for t in templates)
                if score >= minimum:
                    results[face['media_key']] = max(results.get(face['media_key'], 0), score)
            return sorted(results, key=results.get, reverse=True)

def photo_metadata_date(image):
    try:
        exif = image.getexif()
        original = exif.get_ifd(0x8769).get(36867)
    except (OSError, ValueError, TypeError, IndexError, SyntaxError):
        return ''
    for raw in (original, exif.get(36867), exif.get(306)):
        if isinstance(raw, bytes):
            raw = raw.decode('ascii', errors='ignore')
        if isinstance(raw, str):
            value = raw.strip()[:10].replace(':', '-')
            try:
                return validated_photo_date(value)
            except ValueError:
                continue
    return ''


def catalog_date(metadata_date, path, mtime):
    if metadata_date:
        return metadata_date
    # A dated folder is more useful than the write time for a restored archive.
    for part in reversed(path.parts[:-1]):
        if len(part) == 4 and part.isdigit() and 1900 <= int(part) <= 2100:
            return part + '-' + (folder_month(path) or '01') + '-01'
    return datetime.fromtimestamp(mtime).date().isoformat()


def make_thumbnail(path, output, kind):
    from PIL import Image, ImageOps
    duration = 0
    if kind == 'video':
        import cv2
        capture = cv2.VideoCapture(str(path))
        try:
            count, fps = capture.get(cv2.CAP_PROP_FRAME_COUNT), capture.get(cv2.CAP_PROP_FPS)
            duration = count/fps if fps else 0
            if count > 2:
                capture.set(cv2.CAP_PROP_POS_FRAMES, min(int(count*.1), 90))
            ok, frame = capture.read()
            if not ok:
                raise ValueError('This video could not be decoded.')
            image = Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            date = ''
        finally:
            capture.release()
    else:
        with Image.open(path) as original:
            date = photo_metadata_date(original)
            image = ImageOps.exif_transpose(original).convert('RGB')
    width, height = image.size
    ImageOps.fit(image, (320, 320), method=Image.Resampling.LANCZOS).save(output, 'JPEG', quality=82)
    return width, height, duration, date

def repair_thumbnail(catalog, key):
    row = catalog.row(key)
    if not row or not re.fullmatch(r'[0-9a-f]{64}', key):
        raise ValueError('Select a media item first.')
    original = Path(row['path'])
    destination = catalog.thumbs / (key + '.jpg')
    if (destination.resolve() == original.resolve()
            or (destination.exists() and destination.samefile(original))):
        raise ValueError('The thumbnail path points to the original.')
    stamp = (row['size'], row['mtime'])
    with tempfile.TemporaryDirectory(prefix='.thumbnail-', dir=catalog.thumbs) as staging:
        temporary = Path(staging) / 'preview.jpg'
        info = original.stat()
        if (info.st_size, info.st_mtime_ns) != stamp:
            raise ValueError('The original changed. Rescan its folder first.')
        make_thumbnail(original, temporary, row['kind'])
        with catalog.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT path,size,mtime FROM media WHERE key=?', (key,)).fetchone()
            info = original.stat()
            if (current is None or tuple(current) != (row['path'], *stamp)
                    or (info.st_size, info.st_mtime_ns) != stamp):
                raise ValueError('The original or its catalog entry changed. Rescan its folder first.')
            temporary.replace(destination)
            db.execute('UPDATE media SET thumb=? WHERE key=?', (str(destination), key))
    return key


class Indexer:
    def __init__(self, catalog, notify=lambda *args: None):
        self.catalog, self.notify = catalog, notify
        self.pause = threading.Event()
        self.stop = threading.Event()

    def checkpoint(self):
        while self.pause.is_set() and not self.stop.wait(.15):
            pass
        return not self.stop.is_set()

    def backfill_photo_date(self, path, key, info):
        from PIL import Image
        with Image.open(path) as original:
            metadata_date = photo_metadata_date(original)
        indexed_date = catalog_date(metadata_date, path, info.st_mtime)
        latest = path.stat()
        stamp = (info.st_size, info.st_mtime_ns)
        if (latest.st_size, latest.st_mtime_ns) != stamp:
            return False
        with self.catalog.connect() as db:
            changed = db.execute(
                "UPDATE media SET taken_date=?,date=? "
                "WHERE key=? AND size=? AND mtime=? AND taken_date IS NULL",
                (metadata_date, indexed_date, key, *stamp),
            )
            return bool(changed.rowcount)

    def scan(self,paths=None):
        processed = changed = errors = 0
        sources=self.catalog.sources()
        if paths is not None:
            selected=[]
            for value in paths:
                target=Path(value).resolve()
                owner=next((source for source in sources if target.is_relative_to(Path(source['path']).resolve())),None)
                if owner is None:raise ValueError('The selected folder must belong to an existing library source.')
                if any(target.is_relative_to(Path(s['path'])) for s in selected):continue
                selected=[s for s in selected if not Path(s['path']).is_relative_to(target)]
                selected.append({**owner,'path':str(target)})
            sources=selected
        for source in sources:
            root = Path(source['path'])
            self.notify('status',f'Checking {root}…')
            if not root.is_dir():
                self.notify('status', f"Drive unavailable: {root}. Cached items kept.")
                continue
            # No missing-file pruning: an interrupted/disconnected drive must never erase records.
            walk_errors = []
            for directory, folders, files in os.walk(root, followlinks=False, onerror=walk_errors.append):
                folders[:] = [f for f in folders if not (Path(directory)/f).is_symlink() and not (Path(directory)/f).is_junction() and (Path(directory)/f).resolve()!=self.catalog.home]
                for filename in files:
                    if not self.checkpoint():
                        return
                    path = Path(directory)/filename
                    ext = path.suffix.lower()
                    if ext not in PHOTO_EXT | VIDEO_EXT or path.is_symlink():
                        continue
                    key = file_key(path)
                    try:
                        info = path.stat()
                        old = self.catalog.row(key, include_recycled=True)
                        unchanged = old and (old['size'], old['mtime']) == (info.st_size, info.st_mtime_ns)
                        if unchanged and old['recycled']:
                            # A Recycle Bin restore at the original path revives its saved labels.
                            with self.catalog.connect() as db:
                                db.execute('UPDATE media SET recycled=0 WHERE key=?',(key,))
                            changed += 1
                        if unchanged and (old['recycled'] or
                                          (not old['error'] and (self.catalog.thumbs/(key+'.jpg')).exists())):
                            if old['kind']=='photo' and old['taken_date'] is None:
                                if self.backfill_photo_date(path,key,info):
                                    changed += 1
                            processed += 1
                            if processed%100==0:self.notify('progress',f'{processed:,} checked · {changed:,} updated · {errors:,} unsupported')
                            continue
                        kind = 'video' if ext in VIDEO_EXT else 'photo'
                        output = self.catalog.thumbs/(key+'.jpg')
                        try:
                            width, height, duration, date = make_thumbnail(path, output, kind)
                            error = None
                        except Exception as exc:
                            width = height = duration = 0; date = ''; error = str(exc)[:250]; errors += 1
                        metadata_date = date
                        date = catalog_date(metadata_date,path,info.st_mtime)
                        with self.catalog.connect() as db:
                            db.execute('DELETE FROM faces WHERE media_key=?', (key,))
                            db.execute('''INSERT INTO media(key,source,path,name,kind,size,mtime,date,duration,width,height,thumb,error,folder_month,folder_year,taken_date) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                            ON CONFLICT(key) DO UPDATE SET source=excluded.source,size=excluded.size,mtime=excluded.mtime,date=excluded.date,duration=excluded.duration,width=excluded.width,height=excluded.height,thumb=excluded.thumb,error=excluded.error,folder_month=excluded.folder_month,folder_year=excluded.folder_year,taken_date=excluded.taken_date,embedding=NULL,ai_done=0,recycled=0''',
                            (key, source['id'], str(path), path.name, kind, info.st_size, info.st_mtime_ns, date, duration, width, height, str(output) if not error else '', error,folder_month(path),folder_year(path),metadata_date))
                        changed += 1; processed += 1
                        self.notify('progress', f'{processed:,} checked · {changed:,} updated · {errors:,} unsupported')
                    except OSError as exc:
                        self.notify('status', f'Unavailable file: {filename}: {exc}')
            if walk_errors:
                self.notify('status', f'{len(walk_errors)} folders could not be read; cached items were kept.')
            else:
                with self.catalog.connect() as db:db.execute('INSERT OR REPLACE INTO folder_checks VALUES(?,?)',(str(root.resolve()),datetime.now().isoformat()))
        self.notify('done', f'Scan finished · {processed:,} checked · {changed:,} updated · {errors:,} unsupported')
