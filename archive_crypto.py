"""Streaming authenticated envelope; RSA-OAEP SHA256 + AES-256-GCM.
Only the public recovery key is deployed. Private key stays with owner.
"""
import hashlib
import os
import struct
from pathlib import Path

MAGIC=b'TRBKENC1'
CHUNK=1024*1024
def configured_public_key():
    # No bundled fallback: never encrypt real archives to a key whose owner
    # has not confirmed possession of the matching private recovery key.
    raw=os.getenv('TRADINGBOT_ARCHIVE_RECOVERY_PUBLIC_KEY','').strip()
    if not raw or len(raw)>4096: raise ValueError('recovery_key_not_configured')
    _,serialization,_,rsa,_,_,_=_primitives()
    pub=serialization.load_pem_public_key(raw.encode())
    if not isinstance(pub,rsa.RSAPublicKey) or pub.key_size!=3072:
        raise ValueError('invalid_recovery_key')
    return raw.encode()

def _primitives():
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    return hashes,serialization,padding,rsa,Cipher,algorithms,modes

def encrypt_stream(source, expected_sha, public_key=None):
    hashes,serialization,padding,rsa,Cipher,algorithms,modes=_primitives()
    pub=serialization.load_pem_public_key(public_key or configured_public_key())
    if not isinstance(pub,rsa.RSAPublicKey) or pub.key_size<3072:
        raise ValueError('invalid_recovery_key')
    key=os.urandom(32);nonce=os.urandom(12)
    wrapped=pub.encrypt(key,padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),algorithm=hashes.SHA256(),label=None))
    header=MAGIC+struct.pack('>H',len(wrapped))+wrapped+nonce+bytes.fromhex(expected_sha)
    enc=Cipher(algorithms.AES(key),modes.GCM(nonce)).encryptor()
    enc.authenticate_additional_data(header)
    digest=hashlib.sha256()
    yield header
    for block in iter(lambda:source.read(CHUNK),b''):
        digest.update(block)
        yield enc.update(block)
    if digest.hexdigest()!=expected_sha:
        raise ValueError('source_hash_mismatch')
    yield enc.finalize()+enc.tag

def decrypt_file(source, destination, private_key, password=None):
    hashes,serialization,padding,rsa,Cipher,algorithms,modes=_primitives()
    priv=serialization.load_pem_private_key(Path(private_key).read_bytes(),password=password)
    dest=Path(destination)
    if dest.exists(): raise FileExistsError('destination_exists')
    pending=dest.with_suffix(dest.suffix+'.partial')
    if pending.exists(): raise FileExistsError('pending_destination_exists')
    created=False
    try:
        with Path(source).open('rb') as src:
            first=src.read(10)
            if len(first)!=10 or first[:8]!=MAGIC: raise ValueError('archive_magic')
            size=struct.unpack('>H',first[8:])[0]
            if size!=priv.key_size//8 or size>1024: raise ValueError('wrapped_key_size')
            rest=src.read(size+44)
            if len(rest)!=size+44: raise ValueError('truncated_header')
            header=first+rest
            key=priv.decrypt(rest[:size],padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),algorithm=hashes.SHA256(),label=None))
            nonce=rest[size:size+12];expected=rest[-32:]
            start=src.tell();src.seek(0,2);remaining=src.tell()-start-16
            if remaining<0: raise ValueError('truncated_payload')
            src.seek(-16,2);tag=src.read(16);src.seek(start)
            dec=Cipher(algorithms.AES(key),modes.GCM(nonce,tag)).decryptor()
            dec.authenticate_additional_data(header)
            digest=hashlib.sha256()
            with pending.open('xb') as out:
                created=True
                while remaining:
                    block=src.read(min(CHUNK,remaining))
                    if not block: raise ValueError('truncated_payload')
                    remaining-=len(block);plain=dec.update(block);digest.update(plain);out.write(plain)
                tail=dec.finalize();digest.update(tail);out.write(tail)
                if digest.digest()!=expected: raise ValueError('plaintext_hash')
            # Do not overwrite any existing recovery destination.
            if dest.exists(): raise FileExistsError('destination_exists')
            os.replace(pending,dest)
        return digest.hexdigest()
    finally:
        if created: pending.unlink(missing_ok=True)
