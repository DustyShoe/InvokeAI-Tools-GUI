"""Offline SQLite maintenance for InvokeAI v7."""
import argparse
from collections import Counter
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from uuid import uuid4


SNAPSHOTS = """
SELECT i.image_name, COALESCE(i.file_size_bytes, 0), i.image_origin
FROM images i
WHERE i.image_category = 'other'
  AND i.is_intermediate = 0 AND i.deleted_at IS NULL
  AND NOT EXISTS (SELECT 1 FROM media_references r WHERE r.media_kind = 'image' AND r.media_name = i.image_name)
  AND NOT EXISTS (SELECT 1 FROM intermediates_browser_holds h WHERE h.media_kind = 'image' AND h.media_name = i.image_name)
  AND NOT EXISTS (SELECT 1 FROM board_images bi WHERE bi.image_name = i.image_name)
  AND NOT EXISTS (SELECT 1 FROM boards b WHERE b.cover_image_name = i.image_name)
"""


def check_stop():
    marker = os.environ.get('INVOKEAI_TOOLS_STOP_FILE')
    if marker and Path(marker).exists():
        raise InterruptedError('Maintenance stopped.')


def backup(database):
    folder = database.parent / 'backup'
    folder.mkdir(exist_ok=True)
    target = folder / f'{database.stem}-maintenance-{uuid4().hex}.db'
    with closing(sqlite3.connect(database.as_uri() + '?mode=ro', uri=True)) as source:
        with closing(sqlite3.connect(target)) as destination:
            source.backup(destination)
    print(f'[INFO] Backup: {target}')


def delete_project(connection, project_id, dry_run):
    project = connection.execute(
        'SELECT name, user_id, board_id FROM projects WHERE project_id = ?', (project_id,)
    ).fetchone()
    if project is None:
        raise ValueError('The selected project no longer exists.')
    name, owner, inbox_id = project
    shared_inbox = connection.execute(
        'SELECT 1 FROM projects WHERE board_id = ? AND project_id != ?', (inbox_id, project_id)
    ).fetchone()
    if shared_inbox:
        raise ValueError('The inbox is also claimed by another project.')
    print(f'Project: {name} | Owner: {owner} | ID: {project_id}')
    print('Release project boards and remove the inbox, workspaces and project references. Keep media files and records.')
    if dry_run:
        return
    connection.execute('UPDATE boards SET project_id = NULL WHERE project_id = ? AND board_id != ?', (project_id, inbox_id))
    connection.execute(
        "DELETE FROM media_references WHERE owner_id = ? AND owner_kind IN ('project', 'project_workspace')",
        (project_id,),
    )
    connection.execute('DELETE FROM projects WHERE project_id = ?', (project_id,))
    connection.execute('DELETE FROM boards WHERE board_id = ?', (inbox_id,))


def mark_snapshots(connection, dry_run):
    candidates = connection.execute(SNAPSHOTS).fetchall()
    size = sum(size for _, size, _ in candidates)
    print(f'Unused other images: {len(candidates)} ({size / 1024**2:.1f} MiB by recorded size)')
    if dry_run:
        origins = Counter(origin for _, _, origin in candidates)
        print(f"  Internal (created by InvokeAI): {origins['internal']}")
        print(f"  External (uploaded): {origins['external']}")
        unknown = len(candidates) - origins['internal'] - origins['external']
        if unknown:
            print(f'  Unknown origin: {unknown}')
        return
    if not candidates:
        return
    connection.executemany('UPDATE images SET is_intermediate = 1 WHERE image_name = ?', (
        (name,) for name, _, _ in candidates if not check_stop()
    ))
    print('Marked as intermediates. Use InvokeAI Intermediates cleanup to reclaim disk space.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db-path', required=True, type=Path)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--project-id')
    action.add_argument('--snapshots', action='store_true', help='Mark unused images in the other category')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    database = args.db_path.resolve()
    try:
        check_stop()
        mode = 'ro' if args.dry_run else 'rw'
        with closing(sqlite3.connect(database.as_uri() + f'?mode={mode}', uri=True)) as connection, connection:
            connection.execute('PRAGMA foreign_keys=ON')
            if not args.dry_run:
                connection.execute('BEGIN IMMEDIATE')
                backup(database)
            if args.snapshots:
                mark_snapshots(connection, args.dry_run)
            else:
                delete_project(connection, args.project_id, args.dry_run)
            check_stop()
    except InterruptedError as exc:
        print(f'[STOPPED] {exc}')
        return 130
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(f'[ERROR] {exc}')
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
