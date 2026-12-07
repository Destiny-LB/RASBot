"""Install a small standard-library command for reviewers to identify source versions."""
from pathlib import Path

TOOL = r'''import hashlib,json
from pathlib import Path
root=Path(__file__).resolve().parent
candidate=root/'execution-package'
if candidate.is_symlink(): raise ValueError('Linked candidate rejected')
files={}
for p in sorted(candidate.rglob('*')):
    if p.is_symlink() or (hasattr(p,'is_junction') and p.is_junction()): raise ValueError('Linked source rejected')
    if p.is_file() and '__pycache__' not in p.parts:
        files[p.relative_to(candidate).as_posix()]=hashlib.sha256(p.read_bytes()).hexdigest()
version=hashlib.sha256(json.dumps(files,sort_keys=True,separators=(',',':')).encode('utf8')).hexdigest()
(root/'reviewed-version.json').write_text(json.dumps({'version':version,'file_hashes':files},indent=2),encoding='utf8')
print(version)
'''

def install(root):
    path=Path(root)/'candidate_version.py'
    path.write_text(TOOL,encoding='utf8')
    return path
