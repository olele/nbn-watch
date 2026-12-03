"""Small, dependency-free crypto for router drivers that need it.

nbn-watch ships with only ``niquests`` as a runtime dependency, so the TP-Link
web login (RSA + AES, see :mod:`nbn_watch.routers.tplink_archer`) is served by
these pure-Python primitives instead of a crypto library. They implement the
textbook algorithms (AES-128 from FIPS-197, RSA encryption with PKCS#1 v1.5
padding from RFC 8017) and are verified against published test vectors in the
test-suite — they are **not** written for side-channel resistance and are used
only to talk to a modem on the local network.
"""

from __future__ import annotations

import secrets

# --- AES-128 (FIPS-197) ----------------------------------------------------

_SBOX = bytes.fromhex(
    "637c777bf26b6fc53001672bfed7ab76ca82c97dfa5947f0add4a2af9ca472c0"
    "b7fd9326363ff7cc34a5e5f171d8311504c723c31896059a071280e2eb27b275"
    "09832c1a1b6e5aa0523bd6b329e32f8453d100ed20fcb15b6acbbe394a4c58cf"
    "d0efaafb434d338545f9027f503c9fa851a3408f929d38f5bcb6da2110fff3d2"
    "cd0c13ec5f974417c4a77e3d645d197360814fdc222a908846eeb814de5e0bdb"
    "e0323a0a4906245cc2d3ac629195e479e7c8376d8dd54ea96c56f4ea657aae08"
    "ba78252e1ca6b4c6e8dd741f4bbd8b8a703eb5664803f60e613557b986c11d9e"
    "e1f8981169d98e949b1e87e9ce5528df8ca1890dbfe6426841992d0fb054bb16"
)
_INV_SBOX = bytes(_SBOX.index(i) for i in range(256))
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    a <<= 1
    return (a ^ 0x11B) & 0xFF if a & 0x100 else a


def _mul(a: int, b: int) -> int:
    result = 0
    for _ in range(8):
        if b & 1:
            result ^= a
        a = _xtime(a)
        b >>= 1
    return result


def _expand_key(key: bytes) -> list[list[int]]:
    words = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(words[i - 1])
        if i % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[b] for b in temp]
            temp[0] ^= _RCON[i // 4 - 1]
        words.append([a ^ b for a, b in zip(words[i - 4], temp, strict=False)])
    return words


def _add_round_key(state: list[int], words: list[list[int]], rnd: int) -> None:
    for col in range(4):
        for row in range(4):
            state[row + 4 * col] ^= words[4 * rnd + col][row]


def _encrypt_block(block: bytes, words: list[list[int]]) -> bytes:
    state = list(block)
    _add_round_key(state, words, 0)
    for rnd in range(1, 10):
        state = [_SBOX[b] for b in state]
        state = _shift_rows(state)
        state = _mix_columns(state)
        _add_round_key(state, words, rnd)
    state = [_SBOX[b] for b in state]
    state = _shift_rows(state)
    _add_round_key(state, words, 10)
    return bytes(state)


def _decrypt_block(block: bytes, words: list[list[int]]) -> bytes:
    state = list(block)
    _add_round_key(state, words, 10)
    for rnd in range(9, 0, -1):
        state = _inv_shift_rows(state)
        state = [_INV_SBOX[b] for b in state]
        _add_round_key(state, words, rnd)
        state = _inv_mix_columns(state)
    state = _inv_shift_rows(state)
    state = [_INV_SBOX[b] for b in state]
    _add_round_key(state, words, 0)
    return bytes(state)


def _shift_rows(s: list[int]) -> list[int]:
    return [s[r + 4 * ((c + r) % 4)] for c in range(4) for r in range(4)]


def _inv_shift_rows(s: list[int]) -> list[int]:
    return [s[r + 4 * ((c - r) % 4)] for c in range(4) for r in range(4)]


def _mix_columns(s: list[int]) -> list[int]:
    out = list(s)
    for c in range(4):
        col = s[4 * c : 4 * c + 4]
        out[4 * c + 0] = _mul(col[0], 2) ^ _mul(col[1], 3) ^ col[2] ^ col[3]
        out[4 * c + 1] = col[0] ^ _mul(col[1], 2) ^ _mul(col[2], 3) ^ col[3]
        out[4 * c + 2] = col[0] ^ col[1] ^ _mul(col[2], 2) ^ _mul(col[3], 3)
        out[4 * c + 3] = _mul(col[0], 3) ^ col[1] ^ col[2] ^ _mul(col[3], 2)
    return out


def _inv_mix_columns(s: list[int]) -> list[int]:
    out = list(s)
    for c in range(4):
        col = s[4 * c : 4 * c + 4]
        out[4 * c + 0] = _mul(col[0], 14) ^ _mul(col[1], 11) ^ _mul(col[2], 13) ^ _mul(col[3], 9)
        out[4 * c + 1] = _mul(col[0], 9) ^ _mul(col[1], 14) ^ _mul(col[2], 11) ^ _mul(col[3], 13)
        out[4 * c + 2] = _mul(col[0], 13) ^ _mul(col[1], 9) ^ _mul(col[2], 14) ^ _mul(col[3], 11)
        out[4 * c + 3] = _mul(col[0], 11) ^ _mul(col[1], 13) ^ _mul(col[2], 9) ^ _mul(col[3], 14)
    return out


def aes128_encrypt_block(block: bytes, key: bytes) -> bytes:
    return _encrypt_block(block, _expand_key(key))


def aes128_decrypt_block(block: bytes, key: bytes) -> bytes:
    return _decrypt_block(block, _expand_key(key))


def _pkcs7_pad(data: bytes) -> bytes:
    n = 16 - len(data) % 16
    return data + bytes([n]) * n


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16:
        raise ValueError("bad AES block length")
    n = data[-1]
    if not 1 <= n <= 16 or data[-n:] != bytes([n]) * n:
        raise ValueError("bad PKCS#7 padding")
    return data[:-n]


def aes_cbc_encrypt(plaintext: bytes, key: bytes, iv: bytes) -> bytes:
    words = _expand_key(key)
    out, prev = bytearray(), iv
    for i in range(0, len(_pkcs7_pad(plaintext)), 16):
        block = bytes(a ^ b for a, b in zip(_pkcs7_pad(plaintext)[i : i + 16], prev, strict=False))
        prev = _encrypt_block(block, words)
        out += prev
    return bytes(out)


def aes_cbc_decrypt(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    if len(ciphertext) % 16:
        raise ValueError("bad AES ciphertext length")
    words = _expand_key(key)
    out, prev = bytearray(), iv
    for i in range(0, len(ciphertext), 16):
        block = ciphertext[i : i + 16]
        out += bytes(a ^ b for a, b in zip(_decrypt_block(block, words), prev, strict=False))
        prev = block
    return _pkcs7_unpad(bytes(out))


# --- RSA encryption, PKCS#1 v1.5 (RFC 8017 EME-PKCS1-v1_5) -----------------


def rsa_pkcs1_encrypt(message: bytes, modulus: int, exponent: int) -> str:
    """Encrypt one short ``message`` to lowercase hex (zero-padded to key size)."""
    k = (modulus.bit_length() + 7) // 8
    if len(message) > k - 11:
        raise ValueError("message too long for RSA key")
    pad_len = k - 3 - len(message)
    padding = bytearray()
    while len(padding) < pad_len:
        padding += bytes(b for b in secrets.token_bytes(pad_len - len(padding)) if b)
    block = b"\x00\x02" + bytes(padding[:pad_len]) + b"\x00" + message
    cipher = pow(int.from_bytes(block, "big"), exponent, modulus)
    return format(cipher, "x").zfill(k * 2)


def rsa_encrypt_long(message: bytes, modulus: int, exponent: int, chunk: int) -> str:
    """Encrypt ``message`` in ``chunk``-byte pieces, concatenating the hex blocks."""
    return "".join(
        rsa_pkcs1_encrypt(message[i : i + chunk], modulus, exponent)
        for i in range(0, max(len(message), 1), chunk)
    )
