import base64
import sys
import unittest
from pathlib import Path

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import playztv_auto_update as updater


class PlayZDecryptionTests(unittest.TestCase):
    def test_px_app_format(self):
        plaintext = b'[{"event":"decoder test"}]'
        ciphertext = AES.new(
            updater.PX_KEY,
            AES.MODE_CBC,
            updater.PX_IV,
        ).encrypt(pad(plaintext, AES.block_size))

        encoded_ciphertext = base64.b64encode(ciphertext)
        px_data = bytearray(encoded_ciphertext)
        for i in range(0, len(px_data) - 1, 2):
            px_data[i], px_data[i + 1] = px_data[i + 1], px_data[i]
        px_data.reverse()
        token = base64.b64encode(px_data).decode("ascii")

        for prefix in ("", "I="):
            with self.subTest(prefix=prefix):
                self.assertEqual(
                    updater.decrypt_other(prefix + token),
                    plaintext.decode("utf-8"),
                )


if __name__ == "__main__":
    unittest.main()
