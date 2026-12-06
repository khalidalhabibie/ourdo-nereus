"""Build a fail-closed QGIS Plugin Repository Install-from-ZIP artifact.

Only reviewed source assets are allowed. A leaked .env, credential file,
symlink to a developer's home directory or arbitrary dataset must STOP the
release rather than silently enter the published ZIP. This is not a substitute
for dedicated secret scanners and manual release review.
"""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED, ZipInfo
import ast
import configparser
import hashlib
import re

PLUGIN = 'ourdo_flood_extent_qa'
ALLOWED_SUFFIX = frozenset({'.py', '.txt', '.md', '.svg', '.png', '.tpl'})
REQUIRED = ('__init__.py', 'README.md', 'LICENSE', 'metadata.txt')
MAX_MEMBER_BYTES = 8 * 1024 * 1024
# QGIS docs have stated 20/25 MB at different times. Use the conservative cap.
MAX_ZIP_BYTES = 20 * 1024 * 1024
MAX_FILES = 250


def _safe_plugin_entries(root):
    folder = root / PLUGIN
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError('Plugin directory must be a regular directory')
    entries = []
    for entry in sorted(folder.rglob('*')):
        relative = entry.relative_to(folder)
        if entry.is_symlink():
            raise ValueError('Unsafe or unreviewed plugin path: ' + relative.as_posix())
        if '__pycache__' in relative.parts or entry.suffix.lower() in {'.pyc', '.pyo'}:
            continue
        if any(part.startswith('.') or part in {'dist', 'handover', '.git'}
               for part in relative.parts):
            raise ValueError('Unsafe or unreviewed plugin path: ' + relative.as_posix())
        if entry.is_dir():
            continue
        if not entry.is_file():
            raise ValueError('Non-regular plugin file: ' + relative.as_posix())
        if entry.name != 'LICENSE' and entry.suffix.lower() not in ALLOWED_SUFFIX:
            raise ValueError('Unreviewed file type in plugin: ' + relative.as_posix())
        if entry.stat().st_size > MAX_MEMBER_BYTES:
            raise ValueError('Plugin file exceeds 8 MiB: ' + relative.as_posix())
        entries.append((f'{PLUGIN}/{relative.as_posix()}', entry))
    if not entries or len(entries) > MAX_FILES:
        raise ValueError('Invalid or unusually large plugin file count')
    for name in REQUIRED:
        if not (folder / name).is_file() or (folder / name).is_symlink():
            raise ValueError('Missing or unsafe plugin file: ' + name)
    return entries


def build_archive(root):
    root = Path(root)
    folder = root / PLUGIN
    entries = _safe_plugin_entries(root)
    cfg = configparser.ConfigParser(interpolation=None)
    if not cfg.read(folder / 'metadata.txt', encoding='utf-8') or 'general' not in cfg:
        raise ValueError('Plugin metadata missing')
    meta = cfg['general']
    for key in ('version', 'name', 'author', 'email', 'description', 'about',
                'qgisMinimumVersion', 'homepage', 'tracker', 'repository'):
        if not meta.get(key, '').strip():
            raise ValueError('Missing metadata: ' + key)
    version = meta['version'].strip()
    if not re.fullmatch(r'[0-9]+(?:\.[0-9]+){2}', version):
        raise ValueError('Invalid plugin version; expected major.minor.patch')
    icon = meta.get('icon', '').strip()
    if (not icon or icon.startswith('/') or '\\' in icon or
            '..' in Path(icon).parts or
            not (folder / icon).is_file() or (folder / icon).is_symlink() or
            not any(name == f'{PLUGIN}/{icon}' for name, _ in entries)):
        raise ValueError('Missing or unsafe icon in plugin metadata')
    for name, file in entries:
        if file.suffix.lower() == '.py':
            ast.parse(file.read_text(encoding='utf-8'), filename=name)

    output = root / f'{PLUGIN}-{version}.zip'
    if output.exists():
        raise FileExistsError('Release file already exists; never overwrite signed-off artifacts')
    with ZipFile(output, 'w', compression=ZIP_DEFLATED, compresslevel=8) as z:
        for name, file in entries:
            # Fixed ZIP timestamps/permission bits yield reproducible builds.
            info = ZipInfo(name, date_time=(2020, 1, 1, 0, 0, 0))
            info.compress_type = ZIP_DEFLATED
            info.external_attr = 0o100644 << 16
            z.writestr(info, file.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=8)
    try:
        if output.stat().st_size > MAX_ZIP_BYTES:
            raise ValueError('QGIS plugin ZIP exceeds conservative 20 MiB cap')
        with ZipFile(output) as z:
            if z.testzip() is not None:
                raise ValueError('ZIP CRC failed')
            if z.namelist() != [name for name, _ in entries]:
                raise ValueError('ZIP paths mismatch source manifest')
            for name, file in entries:
                if hashlib.sha256(z.read(name)).digest() != hashlib.sha256(file.read_bytes()).digest():
                    raise ValueError('ZIP file bytes do not match reviewed source: ' + name)
    except Exception:
        output.unlink(missing_ok=True)
        raise
    return output


if __name__ == '__main__':
    print(build_archive(Path(__file__).resolve().parents[1]))
