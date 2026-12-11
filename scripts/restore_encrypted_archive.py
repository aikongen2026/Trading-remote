"""Offline decryption and optional database verification. Never restores live state."""
import argparse
from getpass import getpass
import json
import sys
import zipfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from archive_crypto import decrypt_file
from archive_restore_verify import verify_evidence_zip

def verify_analysis_zip(path):
    # decrypt_file already authenticates the complete plaintext SHA256.
    # Verify the expected one-member ZIP and CRC without loading the JSON.
    with zipfile.ZipFile(path) as archive:
        if archive.namelist()!=["AI_ANALYSE.json"] or archive.getinfo("AI_ANALYSE.json").file_size<=0:
            raise ValueError("analysis_zip_contract")
        if archive.testzip() is not None:
            raise ValueError("analysis_zip_crc")
    return {"state":"ANALYSIS_ZIP_VERIFIED","remote_readback_verified":False,
            "retention_deletion_authorized":False}


def main():
    p=argparse.ArgumentParser()
    p.add_argument('archive');p.add_argument('recovery_key');p.add_argument('output_zip')
    modes=p.add_mutually_exclusive_group()
    modes.add_argument('--probe',action='store_true',help='Verify only the known small recovery fixture, not a database ZIP.')
    modes.add_argument('--analysis',action='store_true',help='Verify the authenticated AI analysis ZIP, not a database backup.')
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
    elif a.analysis:
        print(json.dumps(verify_analysis_zip(a.output_zip),sort_keys=True))
    else:
        print(json.dumps(verify_evidence_zip(a.output_zip),sort_keys=True))

if __name__=='__main__':
    main()
