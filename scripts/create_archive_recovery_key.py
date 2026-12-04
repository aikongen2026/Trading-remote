"""Owner computer only. Print only the public PEM."""
import os
from pathlib import Path
from getpass import getpass
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import rsa,padding

def create(folder,password):
    if len(password)<16: raise ValueError('Use a passphrase of at least 16 characters.')
    folder=Path(folder)
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    private=folder/'archive-recovery-private.pem'
    public=folder/'archive-recovery-public.pem'
    if private.exists() or public.exists():
        raise FileExistsError('Existing recovery key preserved. Do not overwrite.')
    key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
    secret=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.BestAvailableEncryption(password))
    pub=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
    recovered=serialization.load_pem_private_key(secret,password=password)
    oaep=padding.OAEP(mgf=padding.MGF1(hashes.SHA256()),algorithm=hashes.SHA256(),label=None)
    test=os.urandom(32)
    if recovered.decrypt(key.public_key().encrypt(test,oaep),oaep)!=test: raise RuntimeError('Recovery self-test failed.')
    fd=os.open(private,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,'wb') as f:f.write(secret)
    with public.open('xb') as f:f.write(pub)
    return public

def main():
    if os.getenv('GITHUB_ACTIONS') or os.getenv('RENDER'):raise RuntimeError('Run only on the owner computer.')
    folder=Path(os.environ.get('LOCALAPPDATA') or Path.home())/'Tradingbot'/'Recovery'
    password=getpass('Choose recovery passphrase (at least 16 characters): ')
    if password!=getpass('Repeat passphrase: '):raise ValueError('Passphrases differ.')
    p=create(folder,password.encode('utf-8'))
    print('Encrypted private key saved locally in:',folder)
    print('Keep private PEM and passphrase separate. Make an independent secure copy.')
    print('Copy ONLY the following PUBLIC KEY to Render or ChatGPT:')
    print(p.read_text(encoding='ascii'))
if __name__=='__main__':main()
