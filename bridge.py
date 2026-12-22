#!/usr/bin/env python3
"""Copy completed ebooks to CWA; never modify source files."""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SOURCE = Path(os.getenv('SOURCE_DIR', '/books'))
INGEST = Path(os.getenv('INGEST_DIR', '/ingest'))
STATE = Path(os.getenv('STATE_DIR', '/state'))
DRY = os.getenv('DRY_RUN', 'true').lower() in ('true', '1', 'yes')
INTERVAL = max(5, int(os.getenv('SCAN_INTERVAL', '60')))
AGE = max(1, int(os.getenv('MIN_AGE_SECONDS', '30')))
BATCH = max(1, int(os.getenv('MAX_PER_SCAN', '1')))
PENDING = max(1, int(os.getenv('MAX_PENDING', '3')))
PORT = int(os.getenv('HEALTH_PORT', '8795'))
FORMATS = {'.' + x.strip().lower().lstrip('.') for x in os.getenv('FORMATS', 'epub,mobi,azw3,azw,pdf,fb2,docx,rtf,odt,lit,html,txt').split(',') if x.strip()}
WEBHOOK = os.getenv('SLACK_WEBHOOK_FILE', '')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('bridge')
health = {'mode': 'dry-run' if DRY else 'live', 'last_scan': None, 'submitted_total': 0, 'eligible': 0, 'pending': 0, 'errors': 0}
lock = threading.Lock()


def connect():
    db = sqlite3.connect(STATE / 'ledger.sqlite3')
    db.execute('CREATE TABLE IF NOT EXISTS submissions (digest TEXT PRIMARY KEY, source TEXT NOT NULL, destination TEXT NOT NULL, submitted_at INTEGER NOT NULL)')
    db.commit()
    return db


def fingerprint(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def candidates():
    def fail(exc):
        raise exc
    for root, dirs, files in os.walk(SOURCE, followlinks=False, onerror=fail):
        dirs[:] = sorted(d for d in dirs if not d.startswith('.') and not (Path(root) / d).is_symlink())
        for name in sorted(files):
            p = Path(root) / name
            if name.startswith('.') or p.suffix.lower() not in FORMATS:
                continue
            try:
                st = p.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode) and st.st_size > 0:
                yield p, fingerprint(st), st.st_mtime


def digest_or_copy(p, sig, temp=None):
    h = hashlib.sha256()
    fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as src:
        if fingerprint(os.fstat(src.fileno())) != sig:
            raise RuntimeError('Source changed before copy')
        out = temp.open('xb') if temp is not None else None
        try:
            while block := src.read(1024 * 1024):
                h.update(block)
                if out is not None:
                    out.write(block)
            if out is not None:
                out.flush()
                os.fsync(out.fileno())
            if fingerprint(os.fstat(src.fileno())) != sig or fingerprint(p.lstat()) != sig:
                raise RuntimeError('Source changed during copy')
        finally:
            if out is not None:
                out.close()
    return h.hexdigest()


def notify(name):
    if not WEBHOOK:
        return
    try:
        url = Path(WEBHOOK).read_text().strip()
        if not url.startswith('https://hooks.slack.com/services/'):
            raise ValueError('Not a Slack incoming webhook URL')
        body = json.dumps({'text': 'Ebook submitted to Calibre ingestion: ' + name.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')}).encode()
        req = urllib.request.Request(url, data=body, headers={'Content-Type': 'application/json'}, method='POST')
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.status != 200:
                raise RuntimeError('Unexpected response')
    except Exception:
        log.warning('Slack notification failed (submission remains recorded)')


def scan(db, previous, known):
    if not SOURCE.is_dir() or not os.access(SOURCE, os.R_OK | os.X_OK):
        raise RuntimeError('Source directory unavailable')
    if not INGEST.is_dir() or not os.access(INGEST, os.W_OK | os.X_OK):
        raise RuntimeError('Ingest directory unavailable or not writable')
    pending = sum(1 for p in INGEST.rglob('*') if p.is_file() and p.suffix.lower() in FORMATS)
    slots = min(BATCH, max(0, PENDING - pending))
    current = {}
    eligible = submitted = errors = 0
    preview = []
    for p, sig, mtime in candidates():
        current[p] = sig
        if previous.get(p) != sig or time.time() - mtime < AGE or known.get(p) == sig:
            continue
        temp = None
        try:
            digest = digest_or_copy(p, sig)
            if db.execute('SELECT 1 FROM submissions WHERE digest=?', (digest,)).fetchone():
                known[p] = sig
                continue
            eligible += 1
            if DRY:
                if len(preview) < 10:
                    preview.append(str(p.relative_to(SOURCE)))
                continue
            if slots <= 0:
                continue
            stem = re.sub(r'[^\w .()\-]', '_', p.stem, flags=re.ASCII).strip(' .')[:90] or 'book'
            name = f'{digest[:16]}-{stem}{p.suffix.lower()}'
            dest = INGEST / name
            if not dest.exists():
                temp = INGEST / f'.bridge-{digest}.uploading'
                # Only this single bridge instance may write its own temporary files.
                temp.unlink(missing_ok=True)
                if digest_or_copy(p, sig, temp) != digest:
                    raise RuntimeError('Source content changed between reads')
                os.replace(temp, dest)
                temp = None
            # A crash between rename and commit may cause a repeat handoff.
            db.execute('INSERT OR IGNORE INTO submissions VALUES (?,?,?,?)', (digest, str(p.relative_to(SOURCE)), name, int(time.time())))
            db.commit()
            known[p] = sig
            submitted += 1
            slots -= 1
            log.info('Submitted %s', str(p.relative_to(SOURCE)))
            notify(p.name)
        except (OSError, RuntimeError, sqlite3.Error) as exc:
            db.rollback()
            errors += 1
            log.warning('Skipped %s: %s', p.name, exc)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
    for p in list(known):
        if p not in current:
            del known[p]
    total = db.execute('SELECT count(*) FROM submissions').fetchone()[0]
    with lock:
        health.update(last_scan=time.time(), submitted_total=total, eligible=eligible, pending=pending+submitted, errors=errors)
    log.info('Scan: files=%d eligible=%d submitted=%d ledger=%d pending_before=%d errors=%d', len(current), eligible, submitted, total, pending, errors)
    if DRY and preview:
        log.info('Dry-run examples: %s', json.dumps(preview, ensure_ascii=False))
    return current


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/health':
            self.send_error(404)
            return
        with lock:
            data = dict(health)
        last = data['last_scan']
        ok = last is not None and time.time() - last < max(180, 3 * INTERVAL) and data['errors'] == 0
        data['status'] = 'ok' if ok else 'unhealthy'
        body = json.dumps(data).encode()
        self.send_response(200 if ok else 503)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def main():
    os.umask(0o022)
    db = connect()
    server = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    previous, known = {}, {}
    log.info('Started in %s mode', health['mode'])
    while True:
        try:
            previous = scan(db, previous, known)
        except Exception:
            db.rollback()
            with lock:
                health['errors'] = 1
            log.exception('Scan failed; will retry')
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()
