"""Merge saved MediaVault labels from an old catalog. Run with Python 3."""
from contextlib import closing
from pathlib import Path
import json
import os
import sqlite3
import subprocess
import tempfile

from vault_core import validated_photo_date


def open_catalog(path, *, writable=False):
    path = Path(path).resolve(strict=True)
    mode = 'rw' if writable else 'ro'
    db = sqlite3.connect(path.as_uri() + '?mode=' + mode, uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db


def tags(value):
    result = json.loads(value)
    if not isinstance(result, list) or any(not isinstance(tag, str) for tag in result):
        raise ValueError('The catalog contains invalid tag data.')
    return result


def assign_name(db, face_id, name, feature):
    person = db.execute('SELECT id FROM people WHERE name=? COLLATE NOCASE ORDER BY id', (name,)).fetchone()
    person_id = person[0] if person else db.execute(
        'INSERT INTO people(name,feature) VALUES(?,?)', (name, feature)
    ).lastrowid
    db.execute('UPDATE faces SET person=?, confirmed=1 WHERE id=?', (person_id, face_id))


def labelled_items(db):
    columns = {row[1] for row in db.execute('PRAGMA table_info(media)')}
    active = 'm.recycled=0 AND ' if 'recycled' in columns else ''
    manual_date = 'm.manual_date' if 'manual_date' in columns else 'NULL'
    return db.execute(f"""
        SELECT m.key,m.path,m.size,m.mtime,m.kind,m.ai_done,m.embedding,a.tags,{manual_date} AS manual_date
        FROM media m LEFT JOIN annotations a USING(key)
        WHERE {active}((a.tags IS NOT NULL AND a.tags != '[]') OR EXISTS (
            SELECT 1 FROM faces f JOIN people p ON p.id=f.person
            WHERE f.media_key=m.key AND f.confirmed=1 AND trim(p.name)!='') OR {manual_date} IS NOT NULL)
        ORDER BY m.key
    """)


def merge(old, current, matches=None):
    counts = dict(tags_added=0, names_added=0, labels_already_present=0,
                  unmatched_items=0, faces_skipped=0, dates_added=0)
    supports_dates = 'manual_date' in {r[1] for r in current.execute('PRAGMA table_info(media)')}
    for item in labelled_items(old):
        if matches is None:
            target = current.execute(
                'SELECT key,ai_done,embedding FROM media WHERE key=? AND path=? COLLATE NOCASE'
                ' AND size=? AND mtime=? AND kind=?',
                (item['key'], item['path'], item['size'], item['mtime'], item['kind'])
            ).fetchone()
        else:
            target = current.execute(
                'SELECT key,ai_done,embedding FROM media WHERE key=?',
                (matches.get(item['key']),)
            ).fetchone()
        if target is None:
            counts['unmatched_items'] += 1
            continue
        key = target['key']
        if supports_dates and item['manual_date'] and item['kind']=='photo':
            value = validated_photo_date(item['manual_date'])
            changed = current.execute(
                "UPDATE media SET manual_date=? WHERE key=? AND kind='photo' AND manual_date IS NULL",
                (value, key),
            )
            counts['dates_added'] += changed.rowcount
        existing = current.execute('SELECT tags FROM annotations WHERE key=?', (key,)).fetchone()
        existing_tags = tags(existing[0]) if existing else []
        additions = list(dict.fromkeys(tag for tag in tags(item['tags'] or '[]') if tag not in existing_tags))
        if additions:
            current.execute(
                'INSERT INTO annotations(key,tags) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET tags=excluded.tags',
                (key, json.dumps(existing_tags + additions, ensure_ascii=False))
            )
            counts['tags_added'] += len(additions)
        saved = old.execute('''
            SELECT f.*,p.name FROM faces f LEFT JOIN people p ON p.id=f.person
            WHERE f.media_key=? ORDER BY f.id
        ''', (item['key'],)).fetchall()
        if not any(face['confirmed'] and face['name'] for face in saved):
            continue
        detections = current.execute('''
            SELECT f.*,p.name FROM faces f LEFT JOIN people p ON p.id=f.person
            WHERE f.media_key=? ORDER BY f.id
        ''', (key,)).fetchall()
        if not detections and not target['ai_done'] and item['ai_done'] and target['embedding'] is None:
            # Reuse completed analysis only on an item that has none, so later indexing
            # cannot replace newly restored names on these already analyzed detections.
            current.execute('UPDATE media SET ai_done=1,embedding=? WHERE key=?', (item['embedding'], key))
            for face in saved:
                face_id = current.execute(
                    'INSERT INTO faces(media_key,x,y,w,h,feature) VALUES(?,?,?,?,?,?)',
                    (key, face['x'], face['y'], face['w'], face['h'], face['feature'])
                ).lastrowid
                if face['confirmed'] and face['name']:
                    assign_name(current, face_id, face['name'], face['feature'])
                    counts['names_added'] += 1
            continue
        if not target['ai_done']:
            counts['faces_skipped'] += sum(bool(face['confirmed'] and face['name']) for face in saved)
            continue
        by_detection = {}
        for face in detections:
            signature = tuple(face[field] for field in ('x', 'y', 'w', 'h', 'feature'))
            by_detection.setdefault(signature, []).append(face)
        claimed = {}
        for face in saved:
            name = face['name']
            if not face['confirmed'] or not name:
                continue
            signature = tuple(face[field] for field in ('x', 'y', 'w', 'h', 'feature'))
            face_matches = by_detection.get(signature, [])
            if len(face_matches) != 1:
                counts['faces_skipped'] += 1
                continue
            detection = face_matches[0]
            existing_name = claimed.get(detection['id'], detection['name'])
            if existing_name:
                metric = 'labels_already_present' if existing_name.casefold() == name.casefold() else 'faces_skipped'
                counts[metric] += 1
            else:
                assign_name(current, detection['id'], name, face['feature'])
                claimed[detection['id']] = name
                counts['names_added'] += 1
    return counts


def migrate(old_path, current_path, *, expected=None, match=None):
    """Preview in memory or apply only if the reviewed counts are still valid."""
    old_path = Path(old_path).resolve(strict=True)
    current_path = Path(current_path).resolve(strict=True)
    if old_path.samefile(current_path):
        raise ValueError('Choose two different catalogs.')
    with closing(open_catalog(old_path)) as old:
        old.execute('PRAGMA trusted_schema=OFF')
        old.execute('BEGIN')
        if expected is None:
            with closing(open_catalog(current_path)) as source, closing(sqlite3.connect(':memory:')) as scratch:
                source.backup(scratch)
                scratch.row_factory = sqlite3.Row
                scratch.execute('PRAGMA foreign_keys=ON')
                matches = match(old, scratch) if match else None
                return merge(old, scratch, matches), None
        with closing(open_catalog(current_path, writable=True)) as current:
            current.execute('BEGIN IMMEDIATE')
            matches = match(old, current) if match else None
            counts = merge(old, current, matches)
            if counts != expected:
                raise ValueError('The results changed. Preview the merge again.')
            backup = None
            if counts['tags_added'] or counts['names_added'] or counts['dates_added']:
                backup_dir = current_path.parent / 'recovery-backups'
                backup_dir.mkdir(exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=backup_dir, prefix='before-label-merge-',
                                                 suffix='.sqlite3', delete=False) as file:
                    backup = Path(file.name)
                try:
                    # Read the pre-merge committed state, including committed WAL data.
                    with closing(open_catalog(current_path)) as source, closing(sqlite3.connect(backup)) as copy:
                        source.backup(copy)
                except Exception:
                    backup.unlink(missing_ok=True)
                    raise
            current.commit()
            return counts, backup


def app_is_open():
    result = subprocess.run(
        ['tasklist.exe', '/FI', 'IMAGENAME eq TweestMediaVault.exe', '/FO', 'CSV', '/NH'],
        check=True, capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    return '"tweestmediavault.exe"' in result.stdout.casefold()


def main():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    root = tk.Tk()
    root.title('Tweest MediaVault Label Recovery')
    root.columnconfigure(1, weight=1)
    current_default = Path(os.environ['LOCALAPPDATA']) / 'TweestMediaVault' / 'data' / 'library.sqlite3'
    old = tk.StringVar(value=r'D:\MediaVault-restore-test\data\library.sqlite3')
    current = tk.StringVar(value=str(current_default))

    def browse(field):
        path = filedialog.askopenfilename(parent=root, filetypes=[('MediaVault catalog', '*.sqlite3')])
        if path:
            field.set(path)

    for row, (title, field) in enumerate((('Old backup catalog', old), ('Current catalog', current))):
        ttk.Label(root, text=title).grid(row=row, column=0, padx=10, pady=8, sticky='w')
        ttk.Entry(root, textvariable=field, width=74).grid(row=row, column=1, sticky='ew')
        ttk.Button(root, text='Browse…', command=lambda value=field: browse(value)).grid(row=row, column=2, padx=10)

    def preview():
        old_path = old.get().strip()
        current_path = current.get().strip()
        try:
            counts, _ = migrate(old_path, current_path)
            summary = '\n'.join([
                f"Photo and video tags to add: {counts['tags_added']}",
                f"Saved face names to add: {counts['names_added']}",
                f"Date corrections to add: {counts['dates_added']}",
                f"Face names already present: {counts['labels_already_present']}",
                f"Old media entries without a matching current file record: {counts['unmatched_items']}",
                f"Face labels skipped because the detection differs or a name conflicts: {counts['faces_skipped']}",
            ])
            if not (counts['tags_added'] or counts['names_added'] or counts['dates_added']):
                messagebox.showinfo('Label merge preview', summary, parent=root)
                return
            if not messagebox.askyesno('Apply label merge?', summary + '\n\n'
                                       'Apply these additions and back up the current catalog first?',
                                       default='no', parent=root):
                return
            if app_is_open():
                messagebox.showwarning('Close MediaVault', 'Close all MediaVault windows, then preview again.', parent=root)
                return
            _, backup = migrate(old_path, current_path, expected=counts)
            messagebox.showinfo('Labels restored', f'Pre-merge catalog backup:\n{backup}', parent=root)
        except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError) as error:
            messagebox.showerror('Label recovery stopped', str(error), parent=root)

    ttk.Button(root, text='Preview merge…', command=preview).grid(row=2, column=1, pady=12)
    root.mainloop()


if __name__ == '__main__':
    main()
