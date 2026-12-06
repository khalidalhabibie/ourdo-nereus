"""Stage evidence files and preserve existing deliverables on an export failure."""

from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory

from .validation import OUTPUT_FILES, inspect_output_folder


def publish_bundle(folder, builder, *, overwrite=False):
    """Call builder(stage: Path), then publish the four staged outputs.

    Back up existing outputs and attempt rollback on error. Multi-file replacement
    is not strictly atomic across crashes; never claim crash-atomicity.
    """
    existing = inspect_output_folder(folder)
    if existing and not overwrite:
        raise FileExistsError("Output files already exist: {}. Select a new folder or explicitly allow overwrite.".format(", ".join(existing)))
    root = Path(folder).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".ourdo-stage-", dir=str(root)) as stage_dir:
        stage = Path(stage_dir)
        builder(stage)
        for name in OUTPUT_FILES:
            candidate = stage / name
            if not candidate.is_file() or candidate.stat().st_size == 0:
                raise RuntimeError("Export incomplete: expected non-empty {}".format(name))
        backup = stage / "backup"
        backup.mkdir()
        for name in existing:
            copy2(root / name, backup / name)
        replaced = []
        try:
            for name in OUTPUT_FILES:
                (stage / name).replace(root / name)
                replaced.append(name)
        except OSError:
            for name in reversed(replaced):
                dest = root / name
                previous = backup / name
                if previous.exists():
                    previous.replace(dest)
                elif dest.exists():
                    dest.unlink()
            raise
    return root
