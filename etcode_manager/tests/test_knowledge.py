"""The knowledge image in the manager: fetch, verify, cache, fallback and the VM's read-only drive.

The fetch tests run against the real backend application over HTTP (a thread running the WSGI app), so the
wire format is exercised end to end.
"""

import hashlib
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from wsgiref.simple_server import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "etcode_backend"
if BACKEND.is_dir():
    sys.path.insert(0, str(BACKEND))
# The fetch tests need the real backend app. The manager itself does not depend on it: without the backend
# source tree these tests are skipped, and the rest still run.
HAVE_BACKEND = (BACKEND / "etcode_backend").is_dir()

from etcode_manager import knowledge  # noqa: E402
from etcode_manager.config import Settings  # noqa: E402
from etcode_manager.knowledge import KnowledgeError, cached_path, ensure_image, fetch_info  # noqa: E402
from etcode_manager.vm import VM, VMError, VMManager  # noqa: E402


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, *args):
        pass


def _backend(knowledge_dir: Path, data_dir: Path):
    """Start the real backend app on a free port and return (server, base_url)."""
    from etcode_backend.api import create_app
    from etcode_backend.config import Settings as BackendSettings, parse_tokens

    app = create_app(BackendSettings(api_tokens=parse_tokens("desktop:tok-ok"), data_dir=data_dir,
                                     knowledge_dir=knowledge_dir))
    server = make_server("127.0.0.1", 0, app, handler_class=_QuietHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


@unittest.skipUnless(HAVE_BACKEND, "the etcode_backend source tree is not present")
class KnowledgeFetchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        src = cls.tmp / "knowledge"
        (src / "minecraft" / "vanilla" / "wiki").mkdir(parents=True)
        (src / "minecraft" / "vanilla" / "wiki" / "Creeper.wiki").write_text("Creeper\n", encoding="utf-8")
        cls.server, cls.url = _backend(src, cls.tmp / "backend-data")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.vms = Path(tempfile.mkdtemp())
        self.cache = Path(tempfile.mkdtemp())
        self.settings = Settings(vms_dir=self.vms, knowledge_cache_dir=self.cache,
                                 backend_url=self.url, backend_token="tok-ok")

    def tearDown(self):
        shutil.rmtree(self.vms, ignore_errors=True)
        shutil.rmtree(self.cache, ignore_errors=True)

    def test_downloads_and_verifies_the_image(self):
        info = ensure_image(self.settings)
        self.assertTrue(info.path.is_file())
        self.assertEqual(hashlib.sha256(info.path.read_bytes()).hexdigest(), info.sha256)
        self.assertEqual(info.path, cached_path(self.settings, info.sha256))
        self.assertEqual(info.path.stat().st_mode & 0o777, 0o600)

    def test_second_call_uses_cache_without_downloading(self):
        first = ensure_image(self.settings)
        with patch.object(knowledge, "_download") as download:
            again = ensure_image(self.settings)
        download.assert_not_called()
        self.assertEqual(again.path, first.path)

    def test_corrupt_cache_is_replaced(self):
        info = ensure_image(self.settings)
        with open(info.path, "r+b") as stream:
            stream.write(b"\0\0\0\0")
        repaired = ensure_image(self.settings)
        self.assertEqual(hashlib.sha256(repaired.path.read_bytes()).hexdigest(), repaired.sha256)

    def test_wrong_token_is_reported_without_the_token(self):
        self.settings.backend_token = "not-the-token"
        with self.assertRaises(KnowledgeError) as ctx:
            fetch_info(self.settings)
        self.assertIn("rejected the token", str(ctx.exception))
        self.assertNotIn("not-the-token", str(ctx.exception))

    def test_unreachable_backend_is_reported(self):
        self.settings.backend_url = "http://127.0.0.1:9"  # nothing listens on the discard port
        with self.assertRaisesRegex(KnowledgeError, "Could not reach the backend"):
            fetch_info(self.settings)

    def test_empty_backend_url_is_reported(self):
        self.settings.backend_url = ""
        with self.assertRaisesRegex(KnowledgeError, "No backend URL"):
            fetch_info(self.settings)

    def test_qemu_host_alias_is_rewritten_to_loopback_only(self):
        from etcode_manager.knowledge import _endpoint

        cases = (
            ("http://10.0.2.2:8765", "http://127.0.0.1:8765/knowledge"),
            ("https://10.0.2.2:8443/api/", "https://127.0.0.1:8443/api/knowledge"),
            ("http://10.0.2.2", "http://127.0.0.1/knowledge"),
            ("http://192.168.1.10:8765", "http://192.168.1.10:8765/knowledge"),
            ("http://10.0.2.20:8765", "http://10.0.2.20:8765/knowledge"),
            ("http://10.0.2.2.example.com:8765", "http://10.0.2.2.example.com:8765/knowledge"),
            ("https://backend.example/prefix/", "https://backend.example/prefix/knowledge"),
        )
        for backend_url, expected in cases:
            with self.subTest(backend_url=backend_url):
                s = Settings(vms_dir=self.vms, knowledge_cache_dir=self.cache,
                             backend_url=backend_url, backend_token="tok-ok")
                self.assertEqual(_endpoint(s, "/knowledge"), expected)
                self.assertEqual(s.backend_url, backend_url)

    def test_hash_mismatch_discards_download(self):
        info = fetch_info(self.settings)
        wrong = knowledge.KnowledgeInfo(sha256="0" * 64, size=info.size, version="", file_count=0,
                                        generated_at="", path=cached_path(self.settings, "0" * 64))
        with patch.object(knowledge, "fetch_info", return_value=wrong):
            with self.assertRaisesRegex(KnowledgeError, "did not match"):
                ensure_image(self.settings)
        self.assertFalse(wrong.path.exists())
        self.assertFalse(list(self.cache.glob("*.part")))

    def test_old_images_are_pruned_unless_a_vm_uses_them(self):
        first = ensure_image(self.settings)
        stale = self.cache / ("1" * 64 + ".iso")
        stale.write_bytes(b"old")
        # A VM still refers to `stale`, so it is kept; an unreferenced file is removed.
        vm_dir = self.vms / "vm1"
        vm_dir.mkdir(parents=True)
        (vm_dir / "vm.json").write_text(json.dumps({"knowledge_sha256": "1" * 64}))
        orphan = self.cache / ("2" * 64 + ".iso")
        orphan.write_bytes(b"orphan")
        ensure_image(self.settings)  # cached, so no download, but pruning runs on download only
        with patch.object(knowledge, "verify_file", return_value=False):
            ensure_image(self.settings)  # forces a download -> prune
        self.assertTrue(stale.exists())
        self.assertFalse(orphan.exists())
        self.assertTrue(first.path.exists())


class VMKnowledgeDriveTest(unittest.TestCase):
    """The VM gets the knowledge image as a read-only drive, and a start never reads stale data silently."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.settings = Settings(vms_dir=self.tmp / "vms", knowledge_cache_dir=self.tmp / "cache",
                                 qemu_system=Path("qemu-system-x86_64"), qemu_img=Path("qemu-img"),
                                 backend_url="http://127.0.0.1:9", backend_token="x")
        self.manager = VMManager(self.settings)
        self.vm = VM(id="vm-k", name="k")
        vm_dir = self.manager.vm_dir(self.vm.id)
        vm_dir.mkdir(parents=True)
        (vm_dir / "disk.qcow2").touch()
        (vm_dir / "seed.iso").touch()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _start(self, knowledge_path: Path):
        with (patch.object(self.settings, "require_tools"),
              patch.object(VMManager, "_knowledge_for_start", return_value=knowledge_path),
              patch("etcode_manager.vm._free_port", return_value=4444),
              patch("etcode_manager.vm._free_vnc_display", return_value=(0, 5900)),
              patch("etcode_manager.vm.QMPClient"),
              patch("etcode_manager.vm.subprocess.Popen") as popen):
            popen.return_value.pid = 1
            popen.return_value.poll.return_value = None
            self.manager.start(self.vm)
            return popen.call_args.args[0]

    def test_qemu_gets_knowledge_as_third_readonly_drive(self):
        argv = self._start(Path("/cache/abc.iso"))
        drives = [argv[i + 1] for i, a in enumerate(argv) if a == "-drive"]
        self.assertEqual(len(drives), 3)
        self.assertEqual(drives[2], "file=/cache/abc.iso,format=raw,if=virtio,readonly=on")

    def test_start_fails_clearly_without_knowledge_and_without_cache(self):
        self.vm.knowledge_sha256 = ""
        with self.assertRaisesRegex(VMError, "Knowledge base unavailable"):
            self.manager._knowledge_for_start(self.vm)

    def test_start_uses_cached_image_when_backend_is_down(self):
        sha = "a" * 64
        cache = self.settings.knowledge_cache_dir
        cache.mkdir(parents=True)
        image = cache / f"{sha}.iso"
        image.write_bytes(b"x" * 10)
        self.vm.knowledge_sha256, self.vm.knowledge_size = sha, 10
        # verify_file must confirm the stored size and hash; here the hash is wrong, so no fallback.
        self.assertIsNone(self.manager._cached_knowledge(self.vm))
        with patch("etcode_manager.vm.verify_file", return_value=True):
            self.assertEqual(self.manager._cached_knowledge(self.vm), image)

    def test_recorded_hash_follows_the_newest_image(self):
        info = knowledge.KnowledgeInfo(sha256="b" * 64, size=5, version="", file_count=0, generated_at="",
                                       path=self.settings.knowledge_cache_dir / ("b" * 64 + ".iso"))
        with patch("etcode_manager.vm.ensure_image", return_value=info):
            path = self.manager._knowledge_for_start(self.vm)
        self.assertEqual(path, info.path)
        self.assertEqual(self.vm.knowledge_sha256, "b" * 64)
        self.assertEqual(self.vm.knowledge_size, 5)
        saved = json.loads((self.manager.vm_dir(self.vm.id) / "vm.json").read_text())
        self.assertEqual(saved["knowledge_sha256"], "b" * 64)


class KnowledgeConfigTest(unittest.TestCase):
    def test_default_cache_is_inside_manager_root_and_not_in_vm_dirs(self):
        from etcode_manager.config import DEFAULT_KNOWLEDGE_CACHE_DIR, DEFAULT_VMS_DIR
        self.assertNotEqual(DEFAULT_KNOWLEDGE_CACHE_DIR.parent, DEFAULT_VMS_DIR)
        self.assertEqual(DEFAULT_KNOWLEDGE_CACHE_DIR.parent, DEFAULT_VMS_DIR.parent)


if __name__ == "__main__":
    unittest.main()
