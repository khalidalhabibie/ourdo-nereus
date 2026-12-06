"""Opt-in, profile-private Google Earth Engine SDK installer for QGIS.

Does NOT install to QGIS/OSGeo4W/system site-packages.  Never executes
pip with sys.executable blindly: on Windows that can be qgis-bin.exe.

No code automatically installs dependencies at startup; users must confirm
in the QGIS UI.  The SDK is from Google's public PyPI package.
"""

from pathlib import Path
import importlib
import hashlib
import io
import os
import shutil
import subprocess
import sys
import time
import uuid
import stat
import zipfile
from urllib.parse import urlparse
from urllib.request import urlopen

# Versions checked against official PyPI release metadata on 2026-11-24.
# Older QGIS Python 3.9 needs SDK <=1.6 series; 1.7 series needs >=3.10.
SDK_PY39 = 'earthengine-api==1.6.14'
SDK_PY310 = 'earthengine-api==1.7.53'
INSTALL_TIMEOUT_SECONDS = 600

# Audited on PyPI on 2026-11-25. pip 26.1.2 supports Python >=3.10.
# Pinned URL + SHA256 avoid executing unverified get-pip.py or mutable latest.
PIP_BOOTSTRAP_VERSION = '26.1.2'
PIP_BOOTSTRAP_URL = (
    'https://files.pythonhosted.org/packages/5d/95/'
    '6b5cb3461ea5673ba0995989746db58eb18b91b54dbf331e72f569540946/'
    'pip-26.1.2-py3-none-any.whl'
)
# SHA-256 of a public pinned pip wheel; not an authentication credential.
PIP_BOOTSTRAP_SHA256 = '382ff9f685ee3bc25864f820aa50505825f10f5458ffff07e30a6d96e5715cab'  # pragma: allowlist secret
MAX_PIP_WHEEL_BYTES = 8 * 1024 * 1024
MAX_PIP_UNPACKED_BYTES = 40 * 1024 * 1024


class DependencyInstallError(RuntimeError):
    """Safe public error; never contain raw pip output or secrets."""


def sdk_requirement(python_version):
    major, minor = python_version[:2]
    if major != 3 or minor < 9:
        raise DependencyInstallError(
            'Mode C automatic SDK installer requires QGIS Python 3.9 or newer. '
            'Install a supported QGIS release to use this feature.'
        )
    return SDK_PY39 if minor == 9 else SDK_PY310


def dependency_dir(qgis_profile_dir, python_version=None):
    """Per-profile, per-Python directory; cannot overwrite host Python packages."""
    version = python_version or sys.version_info[:2]
    major, minor = version[:2]
    return Path(qgis_profile_dir).expanduser().resolve() / 'ourdo' / 'flood-extent-qa' / f'ee-sdk-py{major}{minor}'


def add_sdk_path(destination):
    """Append rather than prepend: keep QGIS/Qt/GDAL dependencies authoritative."""
    location = Path(destination).expanduser().resolve()
    if (location / 'ee' / '__init__.py').is_file():
        canonical = str(location)
        if canonical not in sys.path:
            sys.path.append(canonical)
            importlib.invalidate_caches()
        return True
    return False


def _candidate_interpreters(executable, prefix, base_prefix, osgeo_root=None, python_version=None):
    """Only explicitly associated QGIS/OSGeo4W interpreters, never PATH Python."""
    paths = []
    # QGIS macOS runs sys.executable=.../Contents/MacOS/QGIS. The matching
    # Python is commonly a sibling python3.12 or python3, not Frameworks/bin.
    # Only inspect this *same QGIS.app bundle*, never a PATH/Homebrew Python.
    bundle_executable = Path(executable) if executable else None
    if (bundle_executable is not None and
            bundle_executable.parent.name == 'MacOS' and
            bundle_executable.parent.parent.name == 'Contents' and
            bundle_executable.parent.parent.parent.suffix == '.app'):
        folder = bundle_executable.parent
        version = python_version or sys.version_info[:2]
        paths.extend((folder / f'python{version[0]}.{version[1]}',
                      folder / 'python3', folder / 'python',
                      folder / 'bin' / f'python{version[0]}.{version[1]}',
                      folder / 'bin' / 'python3'))
    for base in (prefix, base_prefix):
        if not base:
            continue
        directory = Path(base)
        for rel in ('python.exe', 'bin/python.exe', 'bin/python3', 'bin/python3.exe', 'python3'):
            paths.append(directory / rel)
    if osgeo_root:
        root = Path(osgeo_root)
        for rel in ('bin/python.exe', 'bin/python3.exe'):
            paths.append(root / rel)
    if executable and Path(executable).name.lower().startswith(('python', 'pypy')):
        paths.append(Path(executable))
    unique = []
    seen = set()
    for path in paths:
        key = os.path.normcase(str(path))
        if key not in seen:
            unique.append(path)
            seen.add(key)
    return unique


def find_compatible_python(*, executable=None, prefix=None, base_prefix=None,
                           python_version=None, osgeo_root=None, probe=None):
    """Never use a qgis-bin.exe process as pip's interpreter.

    Each candidate must report the SAME major/minor as running QGIS.  A probe
    is injectable for unit tests, no invocation of arbitrary PATH executables.
    """
    executable = executable if executable is not None else sys.executable
    prefix = prefix if prefix is not None else sys.prefix
    base_prefix = base_prefix if base_prefix is not None else sys.base_prefix
    python_version = python_version or sys.version_info[:2]
    osgeo_root = osgeo_root if osgeo_root is not None else os.environ.get('OSGEO4W_ROOT')
    sdk_requirement(python_version)
    if probe is None:
        def probe(path):
            # QGIS/OSGeo4W-bundled interpreter candidates, version-probed; never a shell.
            return subprocess.run([str(path), '-c',  # nosec B603
                'import sys;print(str(sys.version_info.major)+"."+str(sys.version_info.minor))'],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                timeout=8, check=False)
    expected = f'{python_version[0]}.{python_version[1]}'
    for candidate in _candidate_interpreters(executable, prefix, base_prefix, osgeo_root, python_version):
        if not candidate.is_file():
            continue
        try:
            result = probe(candidate)
            if result.returncode == 0 and result.stdout.strip() == expected:
                # Keep the invocation path! macOS QGIS ships MacOS/python as a
                # symlink to Resources/scripts/python. That launcher locates its
                # Python runtime relative to $0. resolve() breaks this contract.
                return candidate.absolute()
        except (OSError, subprocess.TimeoutExpired):
            continue
    raise DependencyInstallError(
        'Cannot identify a safe Python interpreter matching QGIS. '
        'No SDK was installed. Ask GIS/IT support to configure QGIS Python/OSGeo4W.'
    )


def _private_pip_env(private_pip=None):
    """Supply isolated pip without touching site-packages, process sys.path or PATH."""
    # Prevent injected pip index URLs, trusted hosts, credentials and arbitrary
    # Python packages from silently affecting the installer. Keep OS proxy vars
    # for managed networks, but pip is forced to the public PyPI index.
    env = {key: value for key, value in os.environ.items()
           if not key.upper().startswith('PIP_') and
           key.upper() not in ('PYTHONPATH', 'PYTHONHOME', 'PYTHONSTARTUP',
                               'PYTHONINSPECT')}
    env['PIP_DISABLE_PIP_VERSION_CHECK'] = '1'
    env['PIP_NO_INPUT'] = '1'
    env['PYTHONNOUSERSITE'] = '1'
    if private_pip is not None:
        env['PYTHONPATH'] = str(private_pip)
    return env


def _verify_pip_available(interpreter, timeout_seconds=10, private_pip=None):
    """Probe the exact launcher, optionally with a profile-private pip directory."""
    try:
        # The matched QGIS Python binary; literal pip module/option, shell disabled.
        result = subprocess.run(  # nosec B603
            [str(interpreter), '-m', 'pip', '--version'],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, check=False,
            env=_private_pip_env(private_pip), timeout=timeout_seconds)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DependencyInstallError(
            'Bundled QGIS Python cannot execute pip. Check the QGIS app installation.') from exc
    if result.returncode != 0 or not result.stdout.strip().lower().startswith('pip '):
        raise DependencyInstallError(
            'Bundled QGIS Python cannot run python -m pip. '
            'No packages were installed.')
    return True


def _read_verified_bootstrap_wheel(*, canceled=None, downloader=None):
    """Return a pinned official pip wheel; never execute remote bootstrap scripts.

    Network downloads are HTTPS-only and constrained to official pythonhosted;
    SHA256 is checked against a *pinned* release digest, not remote metadata.
    """
    url = PIP_BOOTSTRAP_URL
    if (urlparse(url).scheme != 'https' or
            urlparse(url).hostname != 'files.pythonhosted.org'):
        raise DependencyInstallError('Untrusted private pip bootstrap source.')
    getter = downloader or urlopen
    try:
        with getter(url, timeout=20) as response:
            final_url = response.geturl() if hasattr(response, 'geturl') else url
            if final_url != url:
                raise DependencyInstallError('Private pip download redirected unexpectedly.')
            blob = bytearray()
            while True:
                if canceled and canceled():
                    raise DependencyInstallError('SDK installation cancelled during pip bootstrap.')
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                blob.extend(chunk)
                if len(blob) > MAX_PIP_WHEEL_BYTES:
                    raise DependencyInstallError('Private pip wheel exceeds safety size limit.')
    except DependencyInstallError:
        raise
    except (OSError, TimeoutError, ValueError) as exc:
        raise DependencyInstallError('Cannot download verified pip from PyPI. '
                                     'Check HTTPS access to files.pythonhosted.org.') from exc
    if hashlib.sha256(blob).hexdigest() != PIP_BOOTSTRAP_SHA256:
        raise DependencyInstallError('Private pip wheel SHA-256 mismatch; installation blocked.')
    return bytes(blob)


def _extract_private_pip_wheel(blob, destination):
    """Safely expand a verified wheel within a profile-private staging folder."""
    destination = Path(destination)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as wheel:
            entries = wheel.infolist()
            if len(entries) > 5000 or sum(e.file_size for e in entries) > MAX_PIP_UNPACKED_BYTES:
                raise DependencyInstallError('pip wheel archive exceeds extraction limits.')
            for entry in entries:
                path = entry.filename.replace('\\', '/')
                parts = path.split('/')
                kind = (entry.external_attr >> 16) & 0o170000
                if (not path or path.startswith('/') or ':' in parts[0] or
                        any(part in ('.', '..') for part in parts) or
                        kind == stat.S_IFLNK):
                    raise DependencyInstallError('Unsafe pip wheel entry; installation blocked.')
            for entry in entries:
                relative = entry.filename.replace('\\', '/')
                target = destination / relative
                if entry.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with wheel.open(entry) as src, target.open('wb') as dest:
                    shutil.copyfileobj(src, dest)
    except (OSError, zipfile.BadZipFile) as exc:
        raise DependencyInstallError('Private pip wheel is invalid or cannot be unpacked.') from exc
    if not (destination / 'pip' / '__main__.py').is_file():
        raise DependencyInstallError('Verified pip wheel has no executable module.')


def _bootstrap_private_pip(interpreter, root, python_version, *, canceled=None,
                           stage_callback=None, downloader=None):
    """Install only pip into the Ourdo profile; never use ensurepip on QGIS system.

    Reuses a previously verified private copy. A failed attempt leaves no
    published bootstrap, and a broken existing copy is preserved on failure.
    """
    major, minor = python_version[:2]
    if major != 3 or minor < 10:
        raise DependencyInstallError(
            'Automatic private pip bootstrap requires Python 3.10+. '
            'The existing QGIS Python 3.9 must supply pip separately.')
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    destination = root / f'pip-bootstrap-py{major}{minor}'
    if destination.is_dir():
        try:
            _verify_pip_available(interpreter, private_pip=destination)
            return destination
        except DependencyInstallError:
            pass
    staging = root / ('.pip-bootstrap-' + uuid.uuid4().hex)
    backup = root / ('.pip-backup-' + uuid.uuid4().hex)
    try:
        if stage_callback:
            stage_callback('Downloading verified private pip ' + PIP_BOOTSTRAP_VERSION)
        wheel = _read_verified_bootstrap_wheel(canceled=canceled, downloader=downloader)
        if canceled and canceled():
            raise DependencyInstallError('SDK installation cancelled before pip bootstrap.')
        staging.mkdir()
        if stage_callback:
            stage_callback('Verifying and preparing private pip')
        _extract_private_pip_wheel(wheel, staging)
        _verify_pip_available(interpreter, private_pip=staging)
        if canceled and canceled():
            raise DependencyInstallError('SDK installation cancelled before publishing private pip.')
        moved_old = False
        if destination.exists():
            destination.rename(backup)
            moved_old = True
        try:
            staging.rename(destination)
        except OSError:
            if moved_old and backup.exists():
                backup.rename(destination)
            raise
        if moved_old:
            shutil.rmtree(backup, ignore_errors=True)
        return destination
    except OSError as exc:
        raise DependencyInstallError('Cannot write private pip bootstrap to QGIS profile.') from exc
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def install_sdk(qgis_profile_dir, *, python_version=None, python_finder=None,
                pip_runner=None, canceled=None, timeout_seconds=INSTALL_TIMEOUT_SECONDS,
                on_stage=None):
    """Explicit user-initiated installation of pinned EE SDK into private folder.

    The installer avoids modifying QGIS/OSGeo4W binaries and site-packages.
    --only-binary prevents source-build execution. Errors point to local log
    but never display raw pip text (which can include URLs/proxy credentials).
    """
    python_version = python_version or sys.version_info[:2]
    requirement = sdk_requirement(python_version)
    target = dependency_dir(qgis_profile_dir, python_version)
    if (target / 'ee' / '__init__.py').is_file():
        return {'path':str(target), 'requirement':requirement, 'already_present':True}
    finder = python_finder or find_compatible_python
    root = target.parent
    root.mkdir(parents=True, exist_ok=True)
    logfile = root / 'ee-sdk-install.log'
    # Create the log BEFORE interpreter discovery, so early failures do not
    # leave the GUI displaying Installing with no diagnostic file.
    # Create with owner-only permissions; this is on a user's local QGIS profile.
    # The log contains only Ourdo stage labels, not raw subprocess output.
    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY
    if hasattr(os, 'O_NOFOLLOW'):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(logfile), flags, 0o600)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write('Ourdo Earth Engine SDK install (QGIS profile-private)\n')
    finally:
        if os.name != 'nt':
            os.chmod(logfile, 0o600)

    def stage(message):
        with logfile.open('a', encoding='utf-8') as handle:
            handle.write('[Ourdo] ' + message + '\n')
        if on_stage is not None:
            on_stage(message)

    stage('Checking bundled QGIS Python ' + '.'.join(map(str, python_version[:2])))
    try:
        interpreter = finder(python_version=python_version)
    except Exception as exc:
        stage('Python interpreter check failed: ' + type(exc).__name__)
        raise
    stage('QGIS Python found: ' + interpreter.name)
    private_pip = None
    if pip_runner is None:
        stage('Checking QGIS Python pip support')
        try:
            _verify_pip_available(interpreter)
            stage('QGIS pip available')
        except DependencyInstallError:
            stage('pip missing; preparing private Ourdo pip')
            try:
                private_pip = _bootstrap_private_pip(
                    interpreter, root, python_version, canceled=canceled,
                    stage_callback=stage)
            except DependencyInstallError as exc:
                stage('Private pip bootstrap failed: ' + type(exc).__name__)
                raise
            stage('Private pip ready')
    temp = root / ('.ee-sdk-' + uuid.uuid4().hex)
    backup = root / ('.ee-sdk-backup-' + uuid.uuid4().hex)
    command = [str(interpreter), '-m', 'pip', '--isolated', 'install',
               '--disable-pip-version-check', '--no-input',
               '--no-cache-dir', '--index-url', 'https://pypi.org/simple/',
               '--only-binary=:all:', '--target', str(temp), requirement]
    moved_old = False
    try:
        temp.mkdir()
        stage('Installing earthengine-api packages (see local log)')
        if pip_runner is not None:
            code = pip_runner(command, logfile, canceled, timeout_seconds)
        else:
            code = _run_pip(command, logfile, canceled, timeout_seconds, private_pip=private_pip)
        if code != 0:
            raise DependencyInstallError(
                'Google Earth Engine SDK installation failed. Check the local ee-sdk-install.log '
                'for pip/package/network details. QGIS system packages were not changed.'
            )
        stage('Verifying Earth Engine SDK')
        if not (temp / 'ee' / '__init__.py').is_file():
            raise DependencyInstallError(
                'pip returned success but the Google Earth Engine module was not found. '
                'No incomplete SDK was published.'
            )
        if canceled and canceled():
            raise DependencyInstallError('SDK installation was cancelled; no SDK was published.')
        if target.exists():
            target.rename(backup)
            moved_old = True
        try:
            temp.rename(target)
        except OSError:
            if moved_old and backup.exists():
                backup.rename(target)
            raise
        if moved_old:
            shutil.rmtree(backup, ignore_errors=True)
        stage('SDK installed; checking import in QGIS')
        return {'path':str(target), 'requirement':requirement, 'already_present':False}
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DependencyInstallError(
            'Could not complete the SDK installation. Check QGIS profile write access, '
            'pip availability, connectivity and the local installation log.'
        ) from exc
    finally:
        if temp.exists():
            shutil.rmtree(temp, ignore_errors=True)


def _run_pip(command, logfile, canceled, timeout_seconds, *, private_pip=None):
    """Run pip silently; write no raw credentials/URLs into persistent logs."""
    env = _private_pip_env(private_pip)
    flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    # Do not persist raw pip output: it can contain signed/proxy URLs.
    # The caller writes a bounded status stage and exit code instead.
    # The only runtime caller constructs fixed `python -m pip` options and an
    # explicit pinned earthengine-api requirement; no shell is involved.
    with subprocess.Popen(command, stdin=subprocess.DEVNULL,  # nosec B603
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          env=env, shell=False, creationflags=flags) as proc:  # nosec B603
        deadline = time.monotonic() + timeout_seconds
        while proc.poll() is None:
            if canceled and canceled():
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=8)
                raise DependencyInstallError('SDK install cancelled; no SDK published.')
            if time.monotonic() >= deadline:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=8)
                raise DependencyInstallError(
                    'SDK installation exceeded the safety timeout; see local installation log.'
                )
            time.sleep(0.3)
        return proc.returncode
