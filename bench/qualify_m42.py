"""Qualify C01, C08, the two legacy-created SQLite inputs and reverse interoperability."""
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
from contextlib import closing
from tempfile import TemporaryDirectory

from qualify_m41 import ROOT, digest, main, require
from phase1 import storage


def verify_files(executable, out, commit):
    folder = ROOT/'contracts/C08'
    cases = {p.stem:json.loads(p.read_bytes()) for p in (folder/'cases').glob('*.json')}
    case = cases['roundtrip']
    original = case['document']
    require(all(c['document'] == original and c['save_width'] == case['save_width'] for c in cases.values()),
            'The compatibility fixtures no longer cover every input revision')
    changed = json.loads(json.dumps(original))
    width, = (pair for pair in changed['parameters'] if pair[0] == 'breedte')
    width[1] = case['save_width']
    manifest = [('plate-120.opus', original, '52392eee4b935a005212349bebd79e6040e967082fd6f91387d884c96badc19b'),
                ('plate-121.opus', changed, 'e889523a4702350f7fa53a014ad2c59308083003865ca2044e42b77c97b69435')]
    require({p.name for p in (folder/'sources').glob('*.opus')} == {n for n,_,_ in manifest}, 'Uncovered source')
    evidence = []
    for name, wanted, pinned in manifest:
        src = folder/'sources'/name
        before = digest(src.read_bytes())
        require(before == pinned, f'{name}: source checksum mismatch')
        with closing(sqlite3.connect(f'{src.resolve().as_uri()}?mode=ro', uri=True)) as db:
            (format_id, payload, checksum), = db.execute('SELECT format,payload,sha256 FROM part')
        require(format_id == 'opus.part.v1' and digest(payload) == checksum, 'Invalid SQLite input')
        rust = subprocess.check_output([executable, '--read-part', src])
        require(json.loads(rust) == json.loads(payload) == wanted, f'{name}: reopened content differs')
        require(digest(src.read_bytes()) == before, f'{name}: read modified original')
        # The historic reverse test requires an explicit v1 export since M5.4.
        # The default v2 writer and old-reader refusal are exercised in m54_storage.
        with TemporaryDirectory() as work:
            part = Path(work)/name
            document = Path(work)/'decoded.json'
            document.write_bytes(rust)
            subprocess.run([executable, '--write-part-v1', document, part], check=True)
            reopened = json.loads(json.dumps(storage.load(part).data()))
            require(reopened == wanted, f'{name}: reverse compatibility failed')
            reverse_hash = digest(part.read_bytes())
        evidence.append({'source':name,'file_sha256':before,'payload_sha256':checksum,'format':format_id,
                         'rust_reopened':True,'original_unchanged':True,'legacy_reopened_rust_file':True,
                         'rust_file_sha256':reverse_hash, 'width':dict(wanted['parameters'])['breedte']})
    negative = []
    with TemporaryDirectory() as work:
        for label, sql, code in [('future', "UPDATE part SET format='opus.part.v2'", 'storage.format'),
                                 ('duplicate', 'INSERT INTO part SELECT * FROM part', 'storage.format'),
                                 ('checksum', "UPDATE part SET sha256='wrong'", 'storage.checksum')]:
            path = Path(work)/f'{label}.opus'
            shutil.copyfile(folder/'sources'/manifest[0][0], path)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute(sql)
            before = digest(path.read_bytes())
            proc = subprocess.run([executable, '--read-part', path], capture_output=True, text=True)
            require(proc.returncode != 0 and not proc.stdout and proc.stderr.startswith(code+' ')
                    and before == digest(path.read_bytes()), f'{label}: wrong rejection')
            negative.append({'fault':label, 'exit':proc.returncode, 'stderr':proc.stderr.strip(), 'unchanged':True})
    for adapter in ('legacy','rust'):
        report = json.loads((out/f'{adapter}.json').read_bytes())
        for family in ('C01','C08'):
            rows = report['contracts'][family]['cases']
            require(len(rows) == 4 and all(r['passed'] for r in rows), f'{adapter}/{family}: failed')
    result = {'git_commit':commit, 'dirty':False, 'reopened':evidence, 'negative_controls':negative}
    (out/'storage-compatibility.json').write_text(json.dumps(result, indent=2)+'\n', encoding='utf8', newline='\n')
    print(f'{len(evidence)} frozen files reopened in Rust and round-tripped through legacy; {len(negative)} invalid files rejected')
    return {'compatibility':'storage-compatibility.json'}


if __name__ == '__main__':
    main(supported=('C01','C08'), extra_check=verify_files)
