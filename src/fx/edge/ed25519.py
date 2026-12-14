"""純 Python Ed25519（RFC 8032 §5.1；設計：docs/工作站自治執行設計草案-2026-12-13.md §12.2）。

策略包的簽名用它：私鑰只在 Mac（總台），公鑰推到工作站。兩邊都不必另裝庫。

本模組只用標準庫（工作站 Windows 與 Mac 都能 import）。按 RFC 8032 §6 的參考實作寫成，
以 §7.1 的測試向量驗證（tests/test_edge_ed25519.py）。不追求常數時間：簽名只在總台本機做，
私鑰不經網路，驗簽只用公鑰。

公開 API：
- ``generate_keypair() -> (secret32, public32)``：用 ``secrets`` 產生 32 位元組種子與其公鑰；
- ``public_key(secret) -> public32``：由種子算公鑰；
- ``sign(secret, msg) -> sig64``：確定性簽名；種子不是 32 位元組 ⟹ ``ValueError``；
- ``verify(public, msg, sig) -> bool``：任何壞輸入（型別、長度、點解碼失敗、S ≥ L）一律回 False，不拋。
"""
from __future__ import annotations

import hashlib
import secrets as _secrets

__all__ = ["SECRET_LEN", "PUBLIC_LEN", "SIG_LEN", "generate_keypair", "public_key", "sign", "verify"]

SECRET_LEN = 32
PUBLIC_LEN = 32
SIG_LEN = 64

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493       # 基點的階（RFC 8032 的 L）


def _inv(x: int) -> int:
    return pow(x, _P - 2, _P)


_D = -121665 * _inv(121666) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _sha512(data: bytes) -> bytes:
    return hashlib.sha512(data).digest()


def _sha512_modl(data: bytes) -> int:
    return int.from_bytes(_sha512(data), "little") % _L


# ── 曲線運算（擴展座標 X, Y, Z, T；x = X/Z, y = Y/Z, xy = T/Z）────────────
def _add(p1, p2):
    a = (p1[1] - p1[0]) * (p2[1] - p2[0]) % _P
    b = (p1[1] + p1[0]) * (p2[1] + p2[0]) % _P
    c = 2 * p1[3] * p2[3] * _D % _P
    d = 2 * p1[2] * p2[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _mul(s: int, pt):
    q = (0, 1, 1, 0)                                  # 中性元
    while s > 0:
        if s & 1:
            q = _add(q, pt)
        pt = _add(pt, pt)
        s >>= 1
    return q


def _equal(p1, p2) -> bool:
    if (p1[0] * p2[2] - p2[0] * p1[2]) % _P != 0:
        return False
    return (p1[1] * p2[2] - p2[1] * p1[2]) % _P == 0


def _recover_x(y: int, sign: int):
    if y >= _P:
        return None
    x2 = (y * y - 1) * _inv(_D * y * y + 1) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


_GY = 4 * _inv(5) % _P
_GX = _recover_x(_GY, 0)
_G = (_GX, _GY, 1, _GX * _GY % _P)


def _compress(pt) -> bytes:
    zinv = _inv(pt[2])
    x, y = pt[0] * zinv % _P, pt[1] * zinv % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _decompress(data: bytes):
    if len(data) != 32:
        return None
    y = int.from_bytes(data, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, x * y % _P)


def _expand(secret: bytes):
    if not isinstance(secret, (bytes, bytearray)) or len(secret) != SECRET_LEN:
        raise ValueError("Ed25519 私鑰必須是 32 位元組")
    h = _sha512(bytes(secret))
    a = int.from_bytes(h[:32], "little")
    a &= (1 << 254) - 8
    a |= 1 << 254
    return a, h[32:]


# ── 公開 API ───────────────────────────────────────────
def public_key(secret: bytes) -> bytes:
    """32 位元組種子 → 32 位元組公鑰。"""
    a, _ = _expand(secret)
    return _compress(_mul(a, _G))


def generate_keypair() -> tuple[bytes, bytes]:
    """(私鑰種子 32 位元組, 公鑰 32 位元組)；種子來自 ``secrets.token_bytes``。"""
    secret = _secrets.token_bytes(SECRET_LEN)
    return secret, public_key(secret)


def sign(secret: bytes, msg: bytes) -> bytes:
    """RFC 8032 §5.1.6 的確定性簽名，回 64 位元組（R ‖ S）。"""
    if not isinstance(msg, (bytes, bytearray)):
        raise TypeError("要簽的訊息必須是位元組")
    msg = bytes(msg)
    a, prefix = _expand(secret)
    pub = _compress(_mul(a, _G))
    r = _sha512_modl(prefix + msg)
    big_r = _compress(_mul(r, _G))
    h = _sha512_modl(big_r + pub + msg)
    s = (r + h * a) % _L
    return big_r + int.to_bytes(s, 32, "little")


def verify(public: bytes, msg: bytes, sig: bytes) -> bool:
    """RFC 8032 §5.1.7 驗簽。壞輸入（型別、長度、點解碼失敗、S ≥ L）回 False，不拋。"""
    try:
        if not all(isinstance(v, (bytes, bytearray)) for v in (public, msg, sig)):
            return False
        public, msg, sig = bytes(public), bytes(msg), bytes(sig)
        if len(public) != PUBLIC_LEN or len(sig) != SIG_LEN:
            return False
        big_a = _decompress(public)
        if big_a is None:
            return False
        r_bytes = sig[:32]
        big_r = _decompress(r_bytes)
        if big_r is None:
            return False
        s = int.from_bytes(sig[32:], "little")
        if s >= _L:
            return False
        h = _sha512_modl(r_bytes + public + msg)
        return _equal(_mul(s, _G), _add(big_r, _mul(h, big_a)))
    except Exception:                                  # noqa: BLE001 — 驗簽永不拋
        return False
