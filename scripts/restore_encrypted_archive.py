"""Offline decryption only. Never restores or overwrites a live database."""
import argparse
from getpass import getpass
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from archive_crypto import decrypt_file
p=argparse.ArgumentParser()
p.add_argument('archive');p.add_argument('recovery_key');p.add_argument('output_zip')
a=p.parse_args()
with Path(a.recovery_key).open('rb') as f:
    protected=b'ENCRYPTED PRIVATE KEY' in f.readline()
password=getpass('Recovery key passphrase: ').encode('utf-8') if protected else None
print('Verified ZIP SHA256:',decrypt_file(a.archive,a.output_zip,a.recovery_key,password=password))
