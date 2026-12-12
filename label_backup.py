"""Portable, local backups of explicitly saved tags and face names."""
from collections import defaultdict
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import tempfile

from library_audit import file_hash
from recover_labels import labelled_items, migrate

APPLICATION_ID = 0x4D564C42
EXTENSION = '.mvlabels'
SCHEMA = """
CREATE TABLE media(key TEXT PRIMARY KEY,path TEXT,size INTEGER,mtime INTEGER,kind TEXT,
                   ai_done INTEGER,embedding BLOB,digest BLOB,manual_date TEXT);
CREATE TABLE annotations(key TEXT PRIMARY KEY,tags TEXT);
CREATE TABLE people(id INTEGER PRIMARY KEY,name TEXT);
CREATE TABLE faces(id INTEGER PRIMARY KEY,media_key TEXT,person INTEGER,
                   x INTEGER,y INTEGER,w INTEGER,h INTEGER,feature BLOB,confirmed INTEGER);
CREATE INDEX faces_media ON faces(media_key);
"""


def indexed_digest(row, stop):
    path = Path(row['path'])
    try:
        before = path.stat()
        if (before.st_size, before.st_mtime_ns) != (row['size'], row['mtime']):
            return None
        digest = file_hash(path, stop)
        after = path.stat()
        if (after.st_size, after.st_mtime_ns) == (before.st_size, before.st_mtime_ns):
            return digest
    except InterruptedError:
        raise
    except OSError:
        pass
    return None


def export_labels(catalog, destination, stop=lambda: False):
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError('Choose a new backup filename.')
    counts = {'saved': 0, 'unavailable': 0}
    with tempfile.TemporaryDirectory(prefix='.labels-', dir=destination.parent) as staging:
        temporary = Path(staging) / 'backup'
        with closing(sqlite3.connect(temporary)) as backup, catalog.connect() as source:
            source.execute('BEGIN')
            backup.executescript(SCHEMA)
            backup.execute(f'PRAGMA application_id={APPLICATION_ID}')
            backup.execute('PRAGMA user_version=2')
            for item in labelled_items(source):
                if stop():
                    raise InterruptedError('Label backup cancelled.')
                digest = indexed_digest(item, stop)
                if digest is None:
                    counts['unavailable'] += 1
                    continue
                # Store only the content fingerprint, size and type for matching.
                key = str(counts['saved'] + 1)
                backup.execute('INSERT INTO media VALUES(?,?,?,?,?,?,?,?,?)',
                               (key, '', item['size'], 0, item['kind'], item['ai_done'],
                                item['embedding'], digest, item['manual_date']))
                if item['tags']:
                    backup.execute('INSERT INTO annotations VALUES(?,?)', (key, item['tags']))
                faces = source.execute('''
                    SELECT f.*,p.name FROM faces f LEFT JOIN people p ON p.id=f.person
                    WHERE f.media_key=? ORDER BY f.id
                ''', (item['key'],)).fetchall()
                if any(face['confirmed'] and face['name'] for face in faces):
                    for face in faces:
                        person = face['person'] if face['confirmed'] and face['name'] else None
                        if person is not None:
                            backup.execute('INSERT OR IGNORE INTO people VALUES(?,?)', (person, face['name']))
                        backup.execute('''
                            INSERT INTO faces(media_key,person,x,y,w,h,feature,confirmed) VALUES(?,?,?,?,?,?,?,?)
                        ''', (key, person, face['x'], face['y'], face['w'], face['h'],
                              face['feature'], int(person is not None)))
                counts['saved'] += 1
            backup.commit()
        if not counts['saved']:
            return counts
        # Publish without overwriting another backup. Windows rename is exclusive.
        if os.name == 'nt':
            temporary.rename(destination)
        else:
            os.link(temporary, destination)
    return counts


def portable_matches(backup, current, stop):
    if (backup.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID
            or backup.execute('PRAGMA user_version').fetchone()[0] not in (1, 2)):
        raise ValueError('Choose a MediaVault label backup (.mvlabels).')
    tables = {row[0] for row in backup.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    if not {'media', 'annotations', 'people', 'faces'} <= tables:
        raise ValueError('This MediaVault label backup is incomplete.')
    by_shape = defaultdict(dict)
    for row in backup.execute('SELECT key,size,kind,digest FROM media'):
        by_shape[(row['size'], row['kind'])].setdefault(row['digest'], []).append(row['key'])
    matches = defaultdict(list)
    for row in current.execute('SELECT key,path,size,mtime,kind FROM media WHERE recycled=0'):
        if stop():
            raise InterruptedError('Label restore cancelled.')
        expected = by_shape.get((row['size'], row['kind']))
        if not expected:
            continue
        keys = expected.get(indexed_digest(row, stop))
        if keys and len(keys) == 1:
            matches[keys[0]].append(row['key'])
    return {key: candidates[0] for key, candidates in matches.items() if len(candidates) == 1}


def restore_labels(catalog, backup, *, expected=None, stop=lambda: False):
    return migrate(backup, catalog.database, expected=expected,
                   match=lambda source, current: portable_matches(source, current, stop))
