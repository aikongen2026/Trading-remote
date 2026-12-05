"""Offline decryption and optional database verification. Never restores live state."""
import argparse
from getpass import getpass
import json
import sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from archive_crypto import decrypt_file
from archive_restore_verify import verify_evidence_zip

def main():
    p=argparse.ArgumentParser()
    p.add_argument('archive');p.add_argument('recovery_key');p.add_argument('output_zip')
    p.add_argument('--probe',action='store_true',help='Verify only the known small recovery fixture, not a database ZIP.')
    a=p.parse_args()
    with Path(a.recovery_key).open('rb') as f:
        protected=b'ENCRYPTED PRIVATE KEY' in f.readline()
    password=getpass('Recovery key passphrase: ').encode('utf-8') if protected else None
    digest=decrypt_file(a.archive,a.output_zip,a.recovery_key,password=password)
    print('Authenticated plaintext SHA256:',digest)
    if a.probe:
        expected=b'Tradingbot recovery probe v1. No trading or personal data.\n'
        with Path(a.output_zip).open('rb') as f:
            if f.read(len(expected)+1)!=expected:raise ValueError('recovery_probe_mismatch')
        print('Recovery probe verified. No database restore verified.')
    else:
        print(json.dumps(verify_evidence_zip(a.output_zip),sort_keys=True))

if __name__=='__main__':
    main()
