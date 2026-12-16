"""Offline test for the DevCode parsing in tools/find_devcode.py (no network)."""
import importlib.util, json, os, unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "tools", "find_devcode.py")
_spec = importlib.util.spec_from_file_location("find_devcode", _PATH)
fd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fd)


class DevcodeOf(unittest.TestCase):
    def test_reads_the_devcode_of_a_status_frame(self):
        frame = json.dumps({"Cmd": 100, "DevCode": "PC-TEST-DEVCODE-1", "Bms": {"Soc": 500}}).encode()
        self.assertEqual(fd.devcode_of(frame), "PC-TEST-DEVCODE-1")

    def test_trailing_zero_bytes_are_ignored(self):
        frame = json.dumps({"DevCode": "PC-TEST-DEVCODE-1"}).encode() + b"\x00\x00"
        self.assertEqual(fd.devcode_of(frame), "PC-TEST-DEVCODE-1")

    def test_frames_without_a_devcode_are_ignored(self):
        for raw in (b"not json", b"[1, 2]", b"{}", json.dumps({"DevCode": ""}).encode(),
                    json.dumps({"DevCode": {"a": 1}}).encode()):
            self.assertIsNone(fd.devcode_of(raw), raw)


if __name__ == "__main__":
    unittest.main()
