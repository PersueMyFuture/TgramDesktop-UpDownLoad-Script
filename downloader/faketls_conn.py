
"""Fake-TLS (ee) MTProxy connection for Telethon, timestamp-digest compliant."""
import asyncio, hashlib, hmac, os, struct, time

from telethon.network.connection.tcpmtproxy import (
    TcpMTProxy, MTProxyIO,
)
from telethon.network.connection.tcpintermediate import RandomizedIntermediatePacketCodec
from TelethonFakeTLS.FakeTLS import FakeTLSHello as _H

CH = _H.MTProxyFakeTLSClientCodec


def build_hello(secret16: bytes, domain: str) -> bytes:
    cdc = CH((secret16 + domain.encode()).hex())
    cdc.gen_set_key_share()
    cdc.fix_padding()
    pkt = bytearray(cdc.glue_pkt())
    pkt[11:43] = b"\x00" * 32
    digest = bytearray(hmac.new(secret16, bytes(pkt), hashlib.sha256).digest())
    ts = int(time.time())
    digest[28:32] = (int.from_bytes(digest[28:32], "little") ^ ts).to_bytes(4, "little")
    pkt[11:43] = digest
    return bytes(pkt)


def _parse_record_header(h: bytes):
    typ = h[0]
    ln = int.from_bytes(h[3:5], "big")
    return typ, ln


class FakeTLSReader:
    __slots__ = ("upstream", "buf")

    def __init__(self, upstream):
        self.upstream = upstream
        self.buf = bytearray()

    async def read_record(self):
        h = await self.upstream.readexactly(5)
        typ, ln = _parse_record_header(h)
        data = await self.upstream.readexactly(ln) if ln else b""
        return typ, h + data

    async def read(self, n):
        while not self.buf:
            typ, rec = await self.read_record()
            if typ == 0x14:
                continue
            if typ != 0x17:
                raise ConnectionError(f"faketls: unexpected record type {typ:#x}")
            self.buf += rec[5:]
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    async def readexactly(self, n):
        while len(self.buf) < n:
            typ, rec = await self.read_record()
            if typ == 0x14:
                continue
            if typ != 0x17:
                raise ConnectionError(f"faketls: unexpected record type {typ:#x}")
            self.buf += rec[5:]
        out = bytes(self.buf[:n])
        del self.buf[:n]
        return out

    def get_extra_info(self, name, default=None):
        return self.upstream.get_extra_info(name, default)

    @property
    def transport(self):
        return self.upstream.transport


class FakeTLSWriter:
    __slots__ = ("upstream", "_first")

    def __init__(self, upstream):
        self.upstream = upstream
        self._first = True

    def write(self, data):
        if self._first:
            self.upstream.write(b"\x14\x03\x03\x00\x01\x01")
            self._first = False
        for i in range(0, len(data), 16384):
            chunk = data[i:i + 16384]
            self.upstream.write(b"\x17\x03\x03" + len(chunk).to_bytes(2, "big") + chunk)

    async def drain(self):
        await self.upstream.drain()

    def close(self):
        self.upstream.close()

    def write_eof(self):
        self.upstream.write_eof()

    def get_extra_info(self, name, default=None):
        return self.upstream.get_extra_info(name, default)

    @property
    def transport(self):
        return self.upstream.transport


async def handshake(reader, writer, secret16: bytes, domain: str, timeout=None):
    hello = build_hello(secret16, domain)
    writer.write(hello)
    await writer.drain()

    r = FakeTLSReader(reader)
    client_random = hello[11:43]

    typ, server_hello = await asyncio.wait_for(r.read_record(), timeout=timeout)
    if typ != 0x16:
        raise ConnectionError(f"faketls: expected ServerHello, got type {typ:#x}")
    collected = bytearray(server_hello)

    ccs = None
    for _ in range(16):
        t, rec = await asyncio.wait_for(r.read_record(), timeout=timeout)
        collected += rec
        if t == 0x14:
            ccs = rec
            break
        if t != 0x16:
            raise ConnectionError(f"faketls: unexpected record {t:#x} before CCS")
    if ccs is None:
        raise ConnectionError("faketls: no ChangeCipherSpec")

    t, cert = await asyncio.wait_for(r.read_record(), timeout=timeout)
    if t != 0x17:
        raise ConnectionError(f"faketls: expected cert record, got {t:#x}")
    collected += cert

    body = bytearray(collected)
    body[11:43] = b"\x00" * 32
    mac = hmac.new(secret16, client_random + bytes(body), hashlib.sha256).digest()
    if mac != bytes(server_hello[11:43]):
        raise ConnectionError("faketls: server hello digest mismatch")

    return FakeTLSReader(reader), FakeTLSWriter(writer)


class ConnectionTcpMTProxyFakeTLS(TcpMTProxy):
    packet_codec = RandomizedIntermediatePacketCodec
    obfuscated_io = MTProxyIO

    def __init__(self, ip, port, dc_id, *, loggers, proxy=None, local_addr=None):
        super().__init__(ip, port, dc_id, loggers=loggers, proxy=proxy, local_addr=local_addr)
        self._domain = (proxy[3] if len(proxy) > 3 else "") or ""

    async def _connect(self, timeout=None, ssl=None):
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host=self._ip, port=self._port), timeout=timeout
        )
        try:
            self._reader, self._writer = await handshake(
                reader, writer, self._secret, self._domain, timeout=timeout
            )
        except Exception:
            writer.close()
            raise
        self._codec = self.packet_codec(self)
        self._init_conn()
        await self._writer.drain()
