import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
import bridge


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.source, self.ingest, self.state = [root / x for x in ('books', 'ingest', 'state')]
        for p in (self.source, self.ingest, self.state):
            p.mkdir()
        self.patcher = patch.multiple(bridge, SOURCE=self.source, INGEST=self.ingest,
                                      STATE=self.state, DRY=False, AGE=1, BATCH=5,
                                      PENDING=5, WEBHOOK='')
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.db = bridge.connect()
        self.addCleanup(lambda: self.db.close())
        self.previous, self.known = {}, {}

    def write(self, name='book.epub', data=b'example ebook content'):
        p = self.source / name
        p.write_bytes(data)
        t = time.time() - 60
        os.utime(p, (t, t))
        return p

    def scan(self):
        self.previous = bridge.scan(self.db, self.previous, self.known)

    def count(self):
        return self.db.execute('SELECT count(*) FROM submissions').fetchone()[0]

    def test_stability_and_copy(self):
        p = self.write()
        self.scan()
        self.assertEqual(list(self.ingest.iterdir()), [])
        self.scan()
        dest, = self.ingest.iterdir()
        self.assertEqual(dest.read_bytes(), p.read_bytes())
        self.assertEqual(dest.suffix, '.epub')
        self.assertEqual(self.count(), 1)
        self.assertTrue(p.exists())

    def test_dry_run(self):
        self.write()
        with patch.object(bridge, 'DRY', True):
            self.scan(); self.scan()
        self.assertEqual(self.count(), 0)
        self.assertEqual(list(self.ingest.iterdir()), [])

    def test_restart_and_rename(self):
        p = self.write()
        self.scan(); self.scan()
        for f in self.ingest.iterdir():
            f.unlink()
        p.rename(self.source / 'renamed.epub')
        self.db.close()
        self.db = bridge.connect()
        self.previous, self.known = {}, {}
        self.scan(); self.scan()
        self.assertEqual(self.count(), 1)
        self.assertEqual(list(self.ingest.iterdir()), [])

    def test_modified_content(self):
        self.write()
        self.scan(); self.scan()
        self.write(data=b'new content')
        self.scan(); self.scan()
        self.assertEqual(self.count(), 2)

    def test_backlog_limit(self):
        self.write()
        (self.ingest / 'existing.epub').write_bytes(b'pending')
        with patch.object(bridge, 'PENDING', 1):
            self.scan(); self.scan()
        self.assertEqual(self.count(), 0)

    def test_ignores_symlinks_and_unsupported_files(self):
        p = self.write()
        (self.source / 'alias.epub').symlink_to(p)
        self.write('unrelated.bin')
        self.scan(); self.scan()
        self.assertEqual(self.count(), 1)
        self.assertEqual(len(list(self.ingest.iterdir())), 1)


if __name__ == '__main__':
    unittest.main()
