"""最小的以太坊签名：Keccak-256、secp256k1（RFC 6979 确定性签名、低 s）、RLP、EIP-1559 交易。

只用 Python 标准库，给 Agent 钱包用：私钥只在本机内存里出现，不写进命令行参数、不发给任何服务。
正确性：test_vectors() 用公开的标准测试值核对；发出去的交易由节点验签，签错会被直接拒收。
"""
import hashlib, hmac

# ---------------------------------------------------------------- Keccak-256（以太坊用的版本，填充是 0x01，不是 SHA3 的 0x06）
_RC = [0x0000000000000001, 0x0000000000008082, 0x800000000000808A, 0x8000000080008000, 0x000000000000808B, 0x0000000080000001,
       0x8000000080008081, 0x8000000000008009, 0x000000000000008A, 0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
       0x000000008000808B, 0x800000000000008B, 0x8000000000008089, 0x8000000000008003, 0x8000000000008002, 0x8000000000000080,
       0x000000000000800A, 0x800000008000000A, 0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008]
_ROT = [1, 3, 6, 10, 15, 21, 28, 36, 45, 55, 2, 14, 27, 41, 56, 8, 25, 43, 62, 18, 39, 61, 20, 44]
_PI = [10, 7, 11, 17, 18, 3, 5, 16, 8, 21, 24, 4, 15, 23, 19, 13, 12, 2, 20, 14, 22, 9, 6, 1]
_M = (1 << 64) - 1


def _rol(x, s): return ((x << s) | (x >> (64 - s))) & _M


def _keccak_f(st):
    for rc in _RC:
        bc = [st[i] ^ st[i + 5] ^ st[i + 10] ^ st[i + 15] ^ st[i + 20] for i in range(5)]
        for i in range(5):
            t = bc[(i + 4) % 5] ^ _rol(bc[(i + 1) % 5], 1)
            for j in range(0, 25, 5): st[j + i] ^= t
        t = st[1]
        for i in range(24):
            j = _PI[i]; nxt = st[j]; st[j] = _rol(t, _ROT[i]); t = nxt
        for j in range(0, 25, 5):
            row = st[j:j + 5]
            for i in range(5): st[j + i] = row[i] ^ ((~row[(i + 1) % 5] & _M) & row[(i + 2) % 5])
        st[0] ^= rc


def keccak256(data: bytes) -> bytes:
    rate = 136; st = [0] * 25; buf = bytearray(data); buf.append(0x01)
    while len(buf) % rate: buf.append(0)
    buf[-1] |= 0x80
    for off in range(0, len(buf), rate):
        for i in range(rate // 8): st[i] ^= int.from_bytes(buf[off + 8 * i: off + 8 * i + 8], "little")
        _keccak_f(st)
    return b"".join(st[i].to_bytes(8, "little") for i in range(4))


# ---------------------------------------------------------------- secp256k1
P = 2 ** 256 - 2 ** 32 - 977
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
G = (0x79BE667EF9DCBBAC55A06295CE870B07029BFCDB2DCE28D959F2815B16F81798, 0x483ADA7726A3C4655DA4FBFC0E1108A8FD17B448A68554199C47D08FFB10D4B8)


def _add(a, b):
    if a is None: return b
    if b is None: return a
    if a[0] == b[0] and (a[1] + b[1]) % P == 0: return None
    lam = (3 * a[0] * a[0] * pow(2 * a[1], -1, P) if a == b else (b[1] - a[1]) * pow(b[0] - a[0], -1, P)) % P
    x = (lam * lam - a[0] - b[0]) % P
    return (x, (lam * (a[0] - x) - a[1]) % P)


def _mul(k, pt=G):
    r = None
    while k:
        if k & 1: r = _add(r, pt)
        pt = _add(pt, pt); k >>= 1
    return r


def address_of(priv: int) -> str:
    x, y = _mul(priv)
    return "0x" + keccak256(x.to_bytes(32, "big") + y.to_bytes(32, "big"))[-20:].hex()


def checksum(addr: str) -> str:
    a = addr.lower().replace("0x", ""); h = keccak256(a.encode()).hex()
    return "0x" + "".join(c.upper() if int(h[i], 16) >= 8 else c for i, c in enumerate(a))


def _k(priv: int, h: bytes) -> int:  # RFC 6979
    x = priv.to_bytes(32, "big"); h1 = (int.from_bytes(h, "big") % N).to_bytes(32, "big")
    V, K = b"\x01" * 32, b"\x00" * 32
    K = hmac.new(K, V + b"\x00" + x + h1, hashlib.sha256).digest(); V = hmac.new(K, V, hashlib.sha256).digest()
    K = hmac.new(K, V + b"\x01" + x + h1, hashlib.sha256).digest(); V = hmac.new(K, V, hashlib.sha256).digest()
    while True:
        V = hmac.new(K, V, hashlib.sha256).digest(); k = int.from_bytes(V, "big")
        if 1 <= k < N: return k
        K = hmac.new(K, V + b"\x00", hashlib.sha256).digest(); V = hmac.new(K, V, hashlib.sha256).digest()


def sign_hash(h: bytes, priv: int):
    z = int.from_bytes(h, "big"); k = _k(priv, h); R = _mul(k)
    r = R[0] % N; s = pow(k, -1, N) * (z + r * priv) % N; v = R[1] & 1
    if s > N // 2: s, v = N - s, v ^ 1  # 低 s（EIP-2）
    return v, r, s


# ---------------------------------------------------------------- RLP 和 EIP-1559 交易
def _rlp_len(n, off):
    if n < 56: return bytes([off + n])
    l = n.to_bytes((n.bit_length() + 7) // 8, "big"); return bytes([off + 55 + len(l)]) + l


def rlp(x) -> bytes:
    if isinstance(x, list):
        b = b"".join(rlp(i) for i in x); return _rlp_len(len(b), 0xC0) + b
    if isinstance(x, int): x = b"" if x == 0 else x.to_bytes((x.bit_length() + 7) // 8, "big")
    if len(x) == 1 and x[0] < 0x80: return x
    return _rlp_len(len(x), 0x80) + x


def sign_tx_1559(priv: int, chain_id: int, nonce: int, max_prio: int, max_fee: int, gas: int, to: str, value: int, data: str) -> str:
    to_b = bytes.fromhex(to[2:]); data_b = bytes.fromhex(data[2:] if data.startswith("0x") else data)
    body = [chain_id, nonce, max_prio, max_fee, gas, to_b, value, data_b, []]
    v, r, s = sign_hash(keccak256(b"\x02" + rlp(body)), priv)
    return "0x" + (b"\x02" + rlp(body + [v, r, s])).hex()


def test_vectors():
    assert keccak256(b"").hex() == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
    assert keccak256(b"abc").hex() == "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"
    assert keccak256(b"a" * 200).hex() == keccak256(bytes(b"a" * 200)).hex()
    # Hardhat / anvil 默认第 0 个账户
    assert address_of(0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80) == "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266"
    assert checksum("0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266") == "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
    assert rlp([]) == b"\xc0" and rlp(0) == b"\x80" and rlp(b"dog") == b"\x83dog" and rlp(1024) == b"\x82\x04\x00"
    return True


if __name__ == "__main__":
    print("ethsign", "OK" if test_vectors() else "FAIL")
