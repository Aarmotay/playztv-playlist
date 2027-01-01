import base64
import sys
import unittest
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import playztv_auto_update as updater


def _aes_encrypt(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    return AES.new(key, AES.MODE_CBC, iv).encrypt(pad(plaintext, AES.block_size))


def _wrap_outer(inner: str) -> str:
    """Build the BA@GB outer envelope: swap(reverse(b64(inner + BA@GB)))."""
    encoded = base64.b64encode((inner + updater.PLAYZ_OUTER_MARKER).encode("ascii"))
    swapped = bytearray(encoded[::-1])
    for i in range(0, len(swapped) - 1, 2):
        swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
    return swapped.decode("ascii")


def _xor_token(text: str, key: bytes) -> str:
    raw = text.encode("utf-8")
    out = bytes(byte ^ key[i % len(key)] for i, byte in enumerate(raw))
    return base64.b64encode(out).decode("ascii")


class PlayZDecryptionTests(unittest.TestCase):
    def setUp(self):
        self.plaintext = '[{"event":"decoder test"}]'
        self.playlist = (
            '#EXTM3U\n'
            '#EXTINF:-1 group-title="Sports",Probe Live\n'
            'https://example.com/live.m3u8'
        )

    def _px_token(self, plaintext: bytes) -> str:
        encrypted = base64.b64encode(_aes_encrypt(plaintext, updater.PX_KEY, updater.PX_IV))
        px_data = bytearray(encrypted)
        for i in range(0, len(px_data) - 1, 2):
            px_data[i], px_data[i + 1] = px_data[i + 1], px_data[i]
        px_data.reverse()
        return base64.b64encode(px_data).decode("ascii")

    def test_px_app_format(self):
        token = self._px_token(self.plaintext.encode("utf-8"))
        self.assertEqual(updater.decrypt_other(token), self.plaintext)

    def test_px_app_format_in_outer_envelope(self):
        # Current events.txt / categories.txt / highlights.txt shape.
        token = self._px_token(self.plaintext.encode("utf-8"))
        for prefix in ("", "==", "I="):
            with self.subTest(prefix=prefix):
                self.assertEqual(
                    updater.decrypt_other(prefix + _wrap_outer(token)),
                    self.plaintext,
                )

    def test_fallback_format_in_outer_envelope(self):
        inner = base64.b64encode(
            _aes_encrypt(self.plaintext.encode("utf-8"), updater.KEY2, updater.IV2)
        ).decode("ascii")
        self.assertEqual(updater.decrypt_other(_wrap_outer(inner)), self.plaintext)

    def test_xor_playlist_format(self):
        token = _xor_token(self.playlist, updater.PLAYZ_XOR_KEY)
        self.assertEqual(updater.decrypt_other(token), self.playlist)

    def test_category_xor_format(self):
        key = ("ABC123" + updater.PLAYZ_CATEGORY_XOR_SUFFIX).encode("utf-8")
        token = _xor_token(self.playlist, key)
        self.assertEqual(updater.playz_decrypt_category(token, "ABC123"), self.playlist)

    def test_plaintext_passthrough(self):
        self.assertEqual(updater.decrypt_other(self.plaintext), self.plaintext)
        self.assertEqual(updater.decrypt_other(self.playlist), self.playlist)


if __name__ == "__main__":
    unittest.main()
