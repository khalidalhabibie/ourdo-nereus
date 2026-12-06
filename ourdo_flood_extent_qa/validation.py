"""Pure-Python checks reused by QGIS processing, UI and unit tests."""

from datetime import date
from pathlib import Path

OUTPUT_FILES = ("flood_extent.gpkg", "asset_exposure.csv", "evidence.json", "evidence.pdf",
                "analysis_summary.csv", "QUALITY_README.txt")


def validate_request(*, flood_value, nodata, source_label, observation_date, min_area_ha):
    """Fail closed when the operator cannot explain the input classification."""
    if isinstance(flood_value, bool) or int(flood_value) != flood_value:
        raise ValueError("Flood class must be an integer pixel code")
    if nodata is not None and nodata == flood_value:
        raise ValueError("Flood class equals raster NoData: check the source legend")
    if min_area_ha < 0:
        raise ValueError("Minimum polygon area must not be negative")
    if not source_label or len(source_label.strip()) < 5:
        raise ValueError("Enter the dataset name, origin and classification method")
    try:
        recorded = date.fromisoformat(observation_date)
    except (ValueError, TypeError) as exc:
        raise ValueError("Acquisition date must use YYYY-MM-DD") from exc
    if recorded > date.today():
        raise ValueError("Acquisition date cannot be in the future")


def inspect_output_folder(folder):
    """Return the names of existing report outputs without touching them."""
    root = Path(folder).expanduser()
    if not str(folder).strip():
        raise ValueError("Select an output folder")
    if root.exists() and not root.is_dir():
        raise ValueError("Output destination is not a folder")
    return [name for name in OUTPUT_FILES if (root / name).exists()]


def spreadsheet_safe(value):
    """Prevent CSV formula execution in Excel/LibreOffice for untrusted labels."""
    text = str(value)
    if text.lstrip().startswith(("=", "+", "-", "@")) or text.startswith(("\t", "\r", "\n")):
        return "'" + text
    return text
