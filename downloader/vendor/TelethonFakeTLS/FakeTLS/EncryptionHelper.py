import random

try:
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    from cryptography.hazmat.backends import default_backend
except ImportError:                      # 无 cryptography 时的纯 Python 兜底
    Cipher = algorithms = modes = default_backend = None


def try_use_cryptography_module():
    class CryptographyEncryptorAdapter:
        __slots__ = ('encryptor', 'decryptor')

        def __init__(self, cipher):
            self.encryptor = cipher.encryptor()
            self.decryptor = cipher.decryptor()

        def encrypt(self, data):
            return self.encryptor.update(data)

        def decrypt(self, data):
            return self.decryptor.update(data)

    def create_aes_ctr(key, iv):
        iv_bytes = iv.to_bytes(16, "big")
        cipher = Cipher(algorithms.AES(key), modes.CTR(iv_bytes), default_backend())
        return CryptographyEncryptorAdapter(cipher)

    def create_aes_cbc(key, iv):
        cipher = Cipher(algorithms.AES(key), modes.CBC(iv), default_backend())
        return CryptographyEncryptorAdapter(cipher)

    return create_aes_ctr, create_aes_cbc


def try_use_pyaes_module():
    import pyaes

    class PyAesCtrAdapter:
        __slots__ = ('ctr',)

        def __init__(self, key, iv):
            self.ctr = pyaes.AESModeOfOperationCTR(key, pyaes.Counter(int.from_bytes(ii := iv.to_bytes(16, "big"), "big")))

        def encrypt(self, data):
            return self.ctr.encrypt(data)

        def decrypt(self, data):
            return self.ctr.encrypt(data)      # CTR 加解密同一操作

    class PyAesCbcAdapter:
        __slots__ = ('aes', 'prev')

        def __init__(self, key, iv):
            self.aes = pyaes.AES(key)
            self.prev = iv

        def encrypt(self, data):
            out = bytearray()
            for i in range(0, len(data), 16):
                block = bytes(a ^ b for a, b in zip(data[i:i + 16], self.prev))
                enc = self.aes.encrypt(block)
                out += enc
                self.prev = enc
            return bytes(out)

        def decrypt(self, data):
            out = bytearray()
            for i in range(0, len(data), 16):
                dec = self.aes.decrypt(data[i:i + 16])
                out += bytes(a ^ b for a, b in zip(dec, self.prev))
                self.prev = data[i:i + 16]
            return bytes(out)

    def create_aes_ctr(key, iv):
        return PyAesCtrAdapter(key, iv)

    def create_aes_cbc(key, iv):
        return PyAesCbcAdapter(key, iv)

    return create_aes_ctr, create_aes_cbc


if Cipher is not None:
    create_aes_ctr, create_aes_cbc = try_use_cryptography_module()
else:
    create_aes_ctr, create_aes_cbc = try_use_pyaes_module()


class MyRandom(random.Random):
    def __init__(self):
        super().__init__()
        key = bytes([random.randrange(256) for _ in range(32)])
        iv = random.randrange(256 ** 16)

        self.encryptor = create_aes_ctr(key, iv)
        self.buffer = bytearray()

    def getrandbits(self, k):
        numbytes = (k + 7) // 8
        return int.from_bytes(self.getrandbytes(numbytes), 'big') >> (numbytes * 8 - k)

    def getrandbytes(self, n):
        chunk_size = 512

        while n > len(self.buffer):
            data = super().getrandbits(chunk_size * 8).to_bytes(chunk_size, "big")
            self.buffer += self.encryptor.encrypt(data)

        result = self.buffer[:n]
        self.buffer = self.buffer[n:]
        return bytes(result)


myrandom = MyRandom()


def gen_x25519_public_key() -> bytes:
    # generates some number which has square root by modulo P
    P = 2 ** 255 - 19
    n = myrandom.randrange(P)
    return n.to_bytes(32, byteorder="little")