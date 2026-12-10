"""Native Windows ECDSA signing for the offline release manifest."""
from contextlib import contextmanager
import ctypes as C
from hashlib import sha256
import os

from credential_store import _protect, _unprotect


def _check(result):
    if result:
        raise OSError(f"Error de firma de Windows (0x{result & 0xFFFFFFFF:08X})")


@contextmanager
def _provider():
    if os.name != "nt":
        raise OSError("La firma de actualizaciones requiere Windows.")
    api = C.windll.bcrypt
    provider = C.c_void_p()
    _check(api.BCryptOpenAlgorithmProvider(C.byref(provider), C.c_wchar_p("ECDSA_P256"), None, 0))
    try:
        yield api, provider
    finally:
        api.BCryptCloseAlgorithmProvider(provider, 0)


def generate_keys():
    with _provider() as (api, provider):
        key = C.c_void_p()
        _check(api.BCryptGenerateKeyPair(provider, C.byref(key), 256, 0))
        try:
            _check(api.BCryptFinalizeKeyPair(key, 0))
            blobs = []
            for name in ("ECCPUBLICBLOB", "ECCPRIVATEBLOB"):
                kind = C.c_wchar_p(name)
                size = C.c_uint32()
                _check(api.BCryptExportKey(key, None, kind, None, 0, C.byref(size), 0))
                buffer = C.create_string_buffer(size.value)
                _check(api.BCryptExportKey(key, None, kind, buffer, len(buffer), C.byref(size), 0))
                blobs.append(buffer.raw[:size.value])
            return tuple(blobs)
        finally:
            api.BCryptDestroyKey(key)


@contextmanager
def _import(blob, private):
    kind = C.c_wchar_p("ECCPRIVATEBLOB" if private else "ECCPUBLICBLOB")
    with _provider() as (api, provider):
        key = C.c_void_p()
        _check(api.BCryptImportKeyPair(provider, None, kind, C.byref(key), blob, len(blob), 0))
        try:
            yield api, key
        finally:
            api.BCryptDestroyKey(key)


def sign(private_blob, data):
    digest = sha256(data).digest()
    signature = C.create_string_buffer(64)
    size = C.c_uint32()
    with _import(private_blob, True) as (api, key):
        _check(api.BCryptSignHash(key, None, digest, len(digest), signature, len(signature), C.byref(size), 0))
    return signature.raw[:size.value]


def verifies(public_blob, data, signature):
    if len(signature) != 64:
        return False
    digest = sha256(data).digest()
    with _import(public_blob, False) as (api, key):
        return api.BCryptVerifySignature(key, None, digest, len(digest), signature, len(signature), 0) == 0


def load_private(path):
    return _unprotect(path.read_bytes())


def provision(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    public, private = generate_keys()
    with path.open("xb") as stream:
        stream.write(_protect(private))
    return public
