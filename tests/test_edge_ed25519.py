"""純 Python Ed25519（RFC 8032 §5.1）：§7.1 測試向量、竄改即不過、壞輸入回 False 不拋。"""
import pytest

from fx.edge import ed25519

# RFC 8032 §7.1：TEST 1、TEST 2、TEST 3、TEST SHA(abc)（私鑰, 公鑰, 訊息, 簽名）
VECTORS = [
    ("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
     "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
     "",
     "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd2"
     "5bf5f0595bbe24655141438e7a100b"),
    ("4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
     "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
     "72",
     "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c38"
     "7b2eaeb4302aeeb00d291612bb0c00"),
    ("c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
     "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
     "af82",
     "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a"
     "7c15e9716ed28dc027beceea1ec40a"),
    ("833fe62409237b9d62ec77587520911e9a759cec1d19755b7da901b96dca3d42",
     "ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf",
     "ddaf35a193617abacc417349ae20413112e6fa4e89a97ea20a9eeee64b55d39a2192992a274fc1a836ba3c23a3feebbd"
     "454d4423643ce80e2a9ac94fa54ca49f",
     "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b58909351fc9ac90b3ecfdfbc7c66431e0303d"
     "ca179c138ac17ad9bef1177331a704"),
]
L = 2 ** 252 + 27742317777372353535851937790883648493


@pytest.mark.parametrize("sk,pk,msg,sig", VECTORS, ids=["test1", "test2", "test3", "sha_abc"])
def test_rfc8032_vectors(sk, pk, msg, sig):
    sk, pk, msg, sig = map(bytes.fromhex, (sk, pk, msg, sig))
    assert ed25519.public_key(sk) == pk
    assert ed25519.sign(sk, msg) == sig
    assert ed25519.verify(pk, msg, sig) is True


@pytest.mark.parametrize("sk,pk,msg,sig", VECTORS[1:], ids=["test2", "test3", "sha_abc"])
def test_flipping_any_single_byte_fails(sk, pk, msg, sig):
    sk, pk, msg, sig = map(bytes.fromhex, (sk, pk, msg, sig))
    for i in range(len(msg)):
        bad = bytearray(msg)
        bad[i] ^= 0x01
        assert ed25519.verify(pk, bytes(bad), sig) is False
    for i in (0, 31, 32, 63):
        bad = bytearray(sig)
        bad[i] ^= 0x80
        assert ed25519.verify(pk, msg, bytes(bad)) is False
    bad_pk = bytearray(pk)
    bad_pk[0] ^= 0x01
    assert ed25519.verify(bytes(bad_pk), msg, sig) is False


def test_generated_keypair_roundtrip_and_other_key_fails():
    sk, pk = ed25519.generate_keypair()
    assert len(sk) == 32 and len(pk) == 32 and ed25519.public_key(sk) == pk
    msg = "策略包 v1".encode("utf-8")
    sig = ed25519.sign(sk, msg)
    assert len(sig) == 64 and ed25519.verify(pk, msg, sig)
    _, other = ed25519.generate_keypair()
    assert not ed25519.verify(other, msg, sig)


def test_s_not_reduced_is_rejected():
    sk, pk, msg, sig = map(bytes.fromhex, VECTORS[1])
    s = int.from_bytes(sig[32:], "little")
    malleable = sig[:32] + (s + L).to_bytes(32, "little")          # 同一個 s mod L，但 S ≥ L
    assert ed25519.verify(pk, msg, malleable) is False


@pytest.mark.parametrize("pub,msg,sig", [
    (b"\x00" * 31, b"", b"\x00" * 64),                 # 公鑰長度錯
    (None, b"", b"\x00" * 64),                          # 型別錯
    (bytes.fromhex(VECTORS[0][1]), "text", bytes.fromhex(VECTORS[0][3])),
    (bytes.fromhex(VECTORS[0][1]), b"", b"\x00" * 63),  # 簽名長度錯
    (b"\xff" * 32, b"", bytes.fromhex(VECTORS[0][3])),  # y ≥ p：點解碼失敗
    (bytes.fromhex(VECTORS[0][1]), b"", b"\xff" * 32 + b"\x00" * 32),  # R 點解碼失敗
])
def test_bad_inputs_return_false_without_raising(pub, msg, sig):
    assert ed25519.verify(pub, msg, sig) is False


def test_sign_rejects_bad_secret():
    with pytest.raises(ValueError):
        ed25519.sign(b"short", b"m")
    with pytest.raises(TypeError):
        ed25519.sign(b"\x00" * 32, "not bytes")
