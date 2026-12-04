# Ourdo Nereus

**Ourdo Nereus** is an experimental QGIS plugin developed by **Ourdo Indonesia** for analyst-guided Sentinel-1 candidate flood mapping, raster review, and geospatial reporting.

**Status: v0.12.20 source preview / internal UAT.** The plugin has **not** been approved by the QGIS Plugin Repository. Outputs are candidate flood areas, not verified flood extents, warnings, or proof of safety.

## Workflows

- **Review existing map:** inspect a classified flood-mask GeoTIFF and export polygons, summary CSV/JSON, and PDF evidence.
- **Create flood map:** use Google Earth Engine with appropriate imagery, account setup, dates, and orbit checks.
- **Advanced tools:** inspect Copernicus GFM products, calibrated local SAR imagery, or raw GRD workflows using ESA SNAP.

For Nereus categorical masks, `1` means a flood candidate, `0` means assessed without a candidate (not guaranteed dry), and `255` means excluded, unobserved or unresolved. Other sources may use a different classification scheme.

## Development and installation

The repository contains public source code and offline tests. To build an installation archive after checking dependencies, run:

```sh
python -m pip install numpy
python -m unittest discover -s tests -v
python -m compileall -q ourdo_flood_extent_qa
python scripts/package_plugin.py
```

Build output: `ourdo_flood_extent_qa-0.12.20.zip`. For internal UAT, use the separately provided approved test installer, not an unverified build from this repository.

QGIS 3.28+ is the declared minimum. Native QGIS platform testing, cloud-service integration, security assessment, independent flood validation, and full legacy regression remain release gates. Google Earth Engine, Google Drive, Copernicus data services, and SNAP are optional external dependencies and may have their own limits and costs.

The Python package remains `ourdo_flood_extent_qa` to preserve QGIS plugin identity and imports. See [plugin details](ourdo_flood_extent_qa/README.md), [security policy](SECURITY.md) and [contribution guide](CONTRIBUTING.md).

## License

GNU General Public License v2; see [LICENSE](LICENSE). Third-party data and provider terms apply separately. Ourdo names and visual marks identify the project and are not permission to impersonate Ourdo Indonesia.

**No release is published from this repository without a separate owner approval and release verification.**
