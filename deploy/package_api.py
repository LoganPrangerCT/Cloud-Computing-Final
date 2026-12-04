"""Build only the files Azure Functions needs for a remote Linux build."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

root = Path(__file__).resolve().parents[1]
api = root / 'api'
package = root / 'deploy' / 'api.zip'
files = [api / name for name in ('function_app.py', 'cloud.py', 'repository.py',
                                  'requirements.txt', 'host.json', 'fantasy/data/rankings.csv')]
files.extend(sorted((api / 'fantasy').glob('*.py')))
web = root / 'web'
entries = {file: file.relative_to(api).as_posix() for file in files}
entries.update({file: 'dashboard/' + file.relative_to(web).as_posix()
                for file in web.rglob('*') if file.is_file()})
with ZipFile(package, 'w', ZIP_DEFLATED) as archive:
    for file, name in entries.items():
        archive.write(file, name)
with ZipFile(package) as archive:
    assert archive.testzip() is None
    assert set(archive.namelist()) == set(entries.values())
print(f'PASS: packaged {len(entries)} files into {package}')
