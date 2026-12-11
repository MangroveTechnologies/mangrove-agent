"""Exercise identity encoding without optional x402 extension dependencies."""
import base64
import json
import subprocess
import sys
from pathlib import Path

from src.shared.x402.siwx import build_siwx_header_for_wallet


def test_identity_encoding_does_not_import_optional_extensions():
    program = '''import importlib.abc,sys
class RefuseExtensions(importlib.abc.MetaPathFinder):
 def find_spec(self,fullname,path=None,target=None):
  if fullname == 'jsonschema' or fullname.startswith('x402.extensions'):
   raise ImportError('Optional dependency deliberately unavailable')
sys.meta_path.insert(0,RefuseExtensions())
sys.path.insert(0,sys.argv[1])
from src.custody.runtime_check import check_identity_encoding
check_identity_encoding()
'''
    result = subprocess.run([sys.executable, '-I', '-c', program,
                             str(Path(__file__).resolve().parents[2])],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_identity_encoding_matches_sdk_wire_payload():
    from x402.extensions.sign_in_with_x import encode_siwx_header
    from x402.extensions.sign_in_with_x.types import SIWxPayload
    encoded = build_siwx_header_for_wallet(
        'http://127.0.0.1:5013/api/v1/x402/channel-status?challenge=' + 'a'*64,
        '0x'+'11'*20, 'eip155:84532', lambda **args: '0x'+'22'*65)
    payload = json.loads(base64.b64decode(encoded, validate=True))
    reference = encode_siwx_header(SIWxPayload(**payload))
    assert json.loads(base64.b64decode(reference)) == payload
