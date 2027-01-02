"""PlayZ TV response decoder.

Formats (ported from CNCVerse PlayZTVProvider and Sports-App-Apis
api_recovery/apps_codec.py), tried in app order:

  1. Px.app   : b64 -> pair-swap -> reverse -> b64 -> AES-CBC (PX_KEY/PX_IV)
  2. Primary  : char-substitution -> b64 -> b64 -> AES-CBC (KEY1/IV1)
  3. Fallback : b64 -> AES-CBC (KEY2/IV2)
  4. XOR      : b64 -> repeating-key XOR (JSON or M3U output)
  5. Outer    : pair-swap -> reverse -> b64 -> must end with "BA@GB";
                strip the marker, then retry formats 1-4 on the inner token
"""
import base64
from Crypto.Cipher import AES
from Crypto.Util.Padding import unpad

KEY1 = bytes([98, 47, 49, 106, 109, 108, 53, 110, 107, 52, 120, 53, 107, 55, 112, 78])
IV1  = bytes([49, 52, 110, 77, 107, 56, 109, 78, 53, 75, 108, 53, 75, 76, 55, 108])
KEY2 = bytes([109, 53, 75, 108, 53, 110, 107, 52, 120, 75, 49, 107, 78, 55, 112, 78])
IV2  = bytes([107, 53, 75, 52, 110, 77, 56, 109, 75, 108, 78, 76, 55, 108, 49, 53])
PX_KEY = b"cz14RStkN01PVE5w"
PX_IV = b"WTlEvckd2UR41sdk"

SRC = "aAbBcCdDeEfFgGhHiIjJkKlLmMnNoOpPqQrRsStTuUvVwWxXyYzZ"
DST = "fFgGjJkKaApPbBmMoOzZeEnNcCdDrRqQtTvVuUxXhHiIwWyYlLsS"
INV_MAP = {c: SRC[i] for i, c in enumerate(DST)}
for _i in range(128):
    INV_MAP.setdefault(chr(_i), chr(_i))

PLAYZ_XOR_KEY = b"7hshXvxE74K7mP2xQ9vL"
PLAYZ_CATEGORY_XOR_SUFFIX = "K7mP2xQ9vL"
PLAYZ_OUTER_MARKER = "BA@GB"


def aes_decrypt(data, key, iv):
    dec = AES.new(key, AES.MODE_CBC, iv).decrypt(data)
    try:
        dec = unpad(dec, 16)
    except ValueError:
        pass
    return dec


def _normalize_b64(value):
    text = "".join(value.split())
    text = text.replace("-", "+").replace("_", "/").rstrip("=")
    return text + "=" * (-len(text) % 4)


def _b64_decode(value):
    return base64.b64decode(_normalize_b64(value), validate=False)


def _looks_json_text(text):
    return text.lstrip("\ufeff \t\r\n").startswith(("{", "["))


def _looks_playlist_text(text):
    return text.lstrip().startswith(("#EXTM3U", "#EXTINF", "#KODIPROP")) or _looks_json_text(text)


def _playz_try_px(raw):
    swapped = bytearray(_b64_decode(raw))
    for i in range(0, len(swapped) - 1, 2):
        swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
    swapped.reverse()
    ciphertext = _b64_decode(bytes(swapped).decode("ascii", "ignore"))
    return aes_decrypt(ciphertext, PX_KEY, PX_IV).decode("utf-8").strip()


def _playz_try_primary(raw):
    restored = "".join(INV_MAP.get(char, char) for char in raw)
    stage1 = base64.b64decode(_normalize_b64(restored), validate=False)
    stage2 = _b64_decode(stage1.decode("utf-8"))
    return aes_decrypt(stage2, KEY1, IV1).decode("utf-8").strip()


def _playz_try_fallback(raw):
    return aes_decrypt(_b64_decode(raw), KEY2, IV2).decode("utf-8").strip()


def playz_decrypt_xor(token, key):
    """b64 -> repeating-key XOR. Accepts JSON or M3U output."""
    if not key:
        raise ValueError("playz xor: empty key")
    data = _b64_decode(token)
    out = bytes(byte ^ key[i % len(key)] for i, byte in enumerate(data))
    text = out.decode("utf-8").strip()
    if not _looks_playlist_text(text):
        raise ValueError("playz xor: output is not M3U/JSON")
    return text


def playz_decrypt_category(token, category_key):
    """Channel/playlist XOR: key = category xorKey + K7mP2xQ9vL."""
    key = (category_key or "").strip()
    if not key:
        raise ValueError("playz category: empty category key")
    return playz_decrypt_xor(token, (key + PLAYZ_CATEGORY_XOR_SUFFIX).encode("utf-8"))


def _playz_try_strategies(raw):
    for attempt in (_playz_try_px, _playz_try_primary, _playz_try_fallback):
        try:
            out = attempt(raw)
            if _looks_json_text(out):
                return out
        except Exception:
            continue
    try:
        return playz_decrypt_xor(raw, PLAYZ_XOR_KEY)
    except Exception:
        return None


def _playz_unwrap_outer(raw):
    stripped = "".join(raw.split()).encode("ascii", "ignore")
    swapped = bytearray(stripped)
    for i in range(0, len(swapped) - 1, 2):
        swapped[i], swapped[i + 1] = swapped[i + 1], swapped[i]
    swapped.reverse()
    decoded = _b64_decode(bytes(swapped).decode("ascii", "ignore")).decode("utf-8").strip()
    if not decoded.endswith(PLAYZ_OUTER_MARKER):
        return None
    return decoded[: -len(PLAYZ_OUTER_MARKER)].strip()


def decrypt_app_txt(raw):
    """app.txt: direct base64 + AES Key2/IV2 (legacy format)."""
    return aes_decrypt(base64.b64decode(raw), KEY2, IV2).decode("utf-8")


def decrypt_other(raw):
    """Decrypt events.txt, categories.txt, highlights.txt and per-event stream
    files.

    Formats are tried in app order (Px, primary, fallback, XOR). If all fail,
    the BA@GB outer envelope is unwrapped and the chain is retried on the
    inner token. Plaintext JSON/XML/M3U is returned unchanged.
    """
    if raw is None:
        raise ValueError("decrypt_other received None")

    text = raw.strip()
    if not text:
        raise ValueError("decrypt_other received an empty response")

    if text.startswith(("{", "[", "<", "#EXTM3U", "#EXTINF", "#KODIPROP")):
        return text

    direct = _playz_try_strategies(text)
    if direct is not None:
        return direct

    inner = _playz_unwrap_outer(text)
    if inner is not None:
        if inner.startswith(("{", "[", "<", "#EXTM3U", "#EXTINF", "#KODIPROP")):
            return inner
        out = _playz_try_strategies(inner)
        if out is not None:
            return out

    raise RuntimeError(
        "Unable to decrypt PlayZTV response: every format failed "
        "(Px, primary, fallback, XOR, and BA@GB outer envelope)"
    )
