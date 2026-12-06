"""Offline flood-mask polygonization, exposure checks, and file exports.

Requires the PyQGIS, GDAL, NumPy packages provided by a QGIS Desktop install.
Does NOT interpret raw SAR backscatter or infer what categorical pixel codes mean.
"""

from datetime import datetime, timezone
import hashlib
import os
from tempfile import TemporaryDirectory
from shutil import copy2
from contextlib import nullcontext
from pathlib import Path

import numpy as np
from osgeo import gdal, ogr
from qgis.PyQt.QtCore import QMetaType, QVariant
from qgis.core import (
    QgsCoordinateTransform, QgsDistanceArea, QgsFeature, QgsField, QgsGeometry,
    QgsProject, QgsSpatialIndex, QgsFeatureRequest, QgsVectorFileWriter, QgsVectorLayer, Qgis,
)

from .mask_ops import extract_mask, raster_statistics
from .report import write_reports
from .coverage_semantics import classify_observed_result
from .output import publish_bundle
from .validation import validate_request
from .gfm_import import read_provenance
from .input_workflows import inspect_classified_values
from .local_sar import read_sar_provenance
from .gee_drive_import import read_gee_provenance
from .windowed_flood import (MAX_WINDOWED_PIXELS, check_large_budget,
                            write_windowed_mask, bounded_preview, polygonize_to_gpkg)


def _read_local_raster(layer, label):
    if not layer or not layer.isValid():
        raise ValueError(f"{label}: invalid QGIS raster layer")
    uri = layer.source().split("|")[0]
    if uri.lower().startswith(("http://", "https://", "/vsicurl/", "/vsis3/")):
        raise ValueError(f"{label}: remote raster not supported in offline beta")
    dataset = gdal.Open(uri, gdal.GA_ReadOnly)
    if not dataset:
        raise ValueError(f"{label}: open a local GDAL-compatible raster, e.g. GeoTIFF")
    if dataset.RasterCount != 1:
        raise ValueError(f"{label}: expected single-band raster, got {dataset.RasterCount} bands")
    if not dataset.GetProjection():
        raise ValueError(f"{label}: raster must have a valid CRS")
    return dataset


def _assert_same_grid(reference, candidate):
    if (reference.RasterXSize != candidate.RasterXSize or
            reference.RasterYSize != candidate.RasterYSize or
            not np.allclose(reference.GetGeoTransform(), candidate.GetGeoTransform(), rtol=0, atol=1e-8) or
            reference.GetSpatialRef().IsSame(candidate.GetSpatialRef()) != 1):
        raise ValueError("Permanent-water raster must match the flood raster CRS, pixel grid and dimensions. Reproject/resample with nearest neighbour first.")


def _rasterize_aoi(aoi_layer, dataset, target_crs):
    if not aoi_layer:
        return None
    if not aoi_layer.isValid() or aoi_layer.geometryType() != 2:
        raise ValueError("AOI must be a valid polygon layer")
    transform = QgsCoordinateTransform(aoi_layer.crs(), target_crs, QgsProject.instance())
    memory = gdal.GetDriverByName("MEM").Create("", dataset.RasterXSize, dataset.RasterYSize, 1, gdal.GDT_Byte)
    memory.SetGeoTransform(dataset.GetGeoTransform())
    memory.SetProjection(dataset.GetProjection())
    source = ogr.GetDriverByName("Memory").CreateDataSource("aoi")
    ogr_layer = source.CreateLayer("aoi", geom_type=ogr.wkbUnknown)
    inserted = 0
    for feature in aoi_layer.getFeatures():
        geom = QgsGeometry(feature.geometry())
        if geom.isNull() or geom.isEmpty():
            continue
        geom.transform(transform)
        if not geom.isGeosValid():
            geom = geom.makeValid()
        if geom.isNull() or geom.isEmpty():
            continue
        ogr_geom = ogr.CreateGeometryFromWkt(geom.asWkt())
        if not ogr_geom:
            continue
        ogr_feature = ogr.Feature(ogr_layer.GetLayerDefn())
        ogr_feature.SetGeometry(ogr_geom)
        if ogr_layer.CreateFeature(ogr_feature) != 0:
            raise RuntimeError("Failed to rasterize AOI feature")
        inserted += 1
    if not inserted:
        raise ValueError("AOI has no usable polygon geometries")
    if gdal.RasterizeLayer(memory, [1], ogr_layer, burn_values=[1]) != gdal.CE_None:
        raise RuntimeError("AOI rasterization failed")
    return memory.ReadAsArray().astype(bool)



def _evidence_fields():
    """Create the Evidence schema using the supported QgsField overload.

    QGIS 3.38 deprecated the QVariant-based constructor in favour of
    QMetaType.Type. Support QGIS 3.28+ as declared by the plugin metadata.
    The output schema, names and data values are unchanged.
    """
    if Qgis.QGIS_VERSION_INT >= 33800:
        return [QgsField("area_ha", QMetaType.Type.Double),
                QgsField("qa_status", QMetaType.Type.QString)]
    return [QgsField("area_ha", QVariant.Double),
            QgsField("qa_status", QVariant.String)]


def _polygonize(mask, dataset, crs, min_area_ha):
    raster = gdal.GetDriverByName("MEM").Create("", dataset.RasterXSize, dataset.RasterYSize, 1, gdal.GDT_Byte)
    raster.SetGeoTransform(dataset.GetGeoTransform())
    raster.SetProjection(dataset.GetProjection())
    band = raster.GetRasterBand(1)
    band.WriteArray(mask.astype(np.uint8))
    band.FlushCache()
    datasource = ogr.GetDriverByName("Memory").CreateDataSource("polygons")
    ogr_layer = datasource.CreateLayer("flood", geom_type=ogr.wkbPolygon)
    ogr_layer.CreateField(ogr.FieldDefn("class", ogr.OFTInteger))
    if gdal.Polygonize(band, band, ogr_layer, 0, ["8CONNECTED=YES"]) != gdal.CE_None:
        raise RuntimeError("GDAL polygonization failed")

    layer = QgsVectorLayer("Polygon", "Flood extent", "memory")
    layer.setCrs(crs)
    provider = layer.dataProvider()
    if not provider.addAttributes(_evidence_fields()):
        raise RuntimeError("Cannot create flood polygon fields")
    layer.updateFields()
    meter = QgsDistanceArea()
    meter.setSourceCrs(crs, QgsProject.instance().transformContext())
    meter.setEllipsoid("WGS84")
    features = []
    skipped = 0
    for source_feature in ogr_layer:
        if source_feature.GetField("class") != 1:
            continue
        geom = QgsGeometry.fromWkt(source_feature.GetGeometryRef().ExportToWkt())
        if geom.isNull() or geom.isEmpty():
            skipped += 1
            continue
        if not geom.isGeosValid():
            # Do not silently repair shape into a different geometry type.
            skipped += 1
            continue
        area_ha = meter.measureArea(geom) / 10000.0
        if area_ha < min_area_ha:
            skipped += 1
            continue
        feature = QgsFeature(layer.fields())
        feature.setGeometry(geom)
        feature.setAttributes([round(area_ha, 6), "unverified"])
        features.append(feature)
    # An empty result is valid when there are no observed flood candidates.
    if features and not provider.addFeatures(features)[0]:
        raise RuntimeError("Cannot populate QGIS flood vector layer")
    layer.updateExtents()
    return layer, skipped


def _exposures(asset_layer, flood_layer, crs):
    if not asset_layer:
        return []
    if not asset_layer.isValid() or asset_layer.geometryType() not in (0, 1, 2):
        raise ValueError("Assets must be a valid point, line, or polygon layer")
    transform = QgsCoordinateTransform(asset_layer.crs(), crs, QgsProject.instance())
    geodesic = QgsDistanceArea()
    geodesic.setSourceCrs(crs, QgsProject.instance().transformContext())
    geodesic.setEllipsoid("WGS84")
    features = list(flood_layer.getFeatures())
    index = QgsSpatialIndex()
    for item in features:
        index.addFeature(item)
    lookup = {item.id(): item.geometry() for item in features}
    names = set(asset_layer.fields().names())
    name_field = next((name for name in ("name", "Name", "NAME", "asset_name", "nama") if name in names), None)
    rows = []
    for asset in asset_layer.getFeatures():
        geom = QgsGeometry(asset.geometry())
        if geom.isNull() or geom.isEmpty():
            continue
        try:
            geom.transform(transform)
        except Exception as exc:
            raise ValueError(f"Cannot transform asset feature {asset.id()}: {exc}") from exc
        overlap = []
        for fid in index.intersects(geom.boundingBox()):
            flood_geom = lookup[fid]
            if geom.intersects(flood_geom):
                intersected = geom.intersection(flood_geom)
                if not intersected.isEmpty():
                    overlap.append(intersected)
        if not overlap:
            continue
        geometry_kind = asset_layer.geometryType()
        area = sum(geodesic.measureArea(g) for g in overlap) / 10000 if geometry_kind == 2 else 0.0
        length = sum(geodesic.measureLength(g) for g in overlap) if geometry_kind == 1 else 0.0
        rows.append({
            "asset_id": str(asset.id()), "asset_name": str(asset[name_field]) if name_field else "",
            "geometry_type": ("point", "line", "polygon")[geometry_kind] if geometry_kind in (0, 1, 2) else "other",
            "overlap_area_ha": round(area, 6), "overlap_length_m": round(length, 2),
        })
    return rows


def _save_gpkg(layer, destination):
    options = QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "GPKG"
    options.layerName = "flood_extent"
    options.fileEncoding = "UTF-8"
    result = QgsVectorFileWriter.writeAsVectorFormatV3(
        layer, str(destination), QgsProject.instance().transformContext(), options
    )
    if result[0] != QgsVectorFileWriter.NoError:
        raise RuntimeError(f"GeoPackage export failed: {result[1]}")



def _rasterize_aoi_disk(aoi_layer, dataset, target_crs, path):
    """Same center-of-pixel rasterize semantics as legacy, but disk-backed."""
    if not aoi_layer:
        return None
    if not aoi_layer.isValid() or aoi_layer.geometryType() != 2:
        raise ValueError('AOI must be a valid polygon layer')
    raster = gdal.GetDriverByName('GTiff').Create(
        str(path), dataset.RasterXSize, dataset.RasterYSize, 1, gdal.GDT_Byte,
        options=['TILED=YES', 'COMPRESS=LZW', 'SPARSE_OK=YES', 'BIGTIFF=IF_SAFER'])
    if raster is None:
        raise RuntimeError('Cannot create disk-backed AOI raster.')
    raster.SetGeoTransform(dataset.GetGeoTransform())
    raster.SetProjection(dataset.GetProjection())
    raster.GetRasterBand(1).Fill(0)
    transform = QgsCoordinateTransform(aoi_layer.crs(), target_crs, QgsProject.instance())
    source = ogr.GetDriverByName('Memory').CreateDataSource('aoi')
    vector = source.CreateLayer('aoi', geom_type=ogr.wkbUnknown)
    inserted = 0
    for feature in aoi_layer.getFeatures():
        geom = QgsGeometry(feature.geometry())
        if geom.isNull() or geom.isEmpty():
            continue
        geom.transform(transform)
        if not geom.isGeosValid():
            geom = geom.makeValid()
        if geom.isNull() or geom.isEmpty():
            continue
        ogr_geom = ogr.CreateGeometryFromWkt(geom.asWkt())
        if not ogr_geom:
            continue
        ogr_feature = ogr.Feature(vector.GetLayerDefn())
        ogr_feature.SetGeometry(ogr_geom)
        if vector.CreateFeature(ogr_feature) != 0:
            raise RuntimeError('Failed to stage AOI geometry.')
        inserted += 1
    if not inserted:
        raise ValueError('AOI has no usable polygon geometries')
    if gdal.RasterizeLayer(raster, [1], vector, burn_values=[1]) != gdal.CE_None:
        raise RuntimeError('AOI disk rasterization failed.')
    raster.FlushCache()
    vector = source = None
    return raster


def _filter_disk_polygons(raw_path, clean_path, crs, min_area_ha):
    """Stream OGR polygons into final disk GPKG; never collect their geometries."""
    source = ogr.Open(str(raw_path), 0)
    if source is None:
        raise RuntimeError('Cannot open raw GDAL polygon GeoPackage.')
    reader = source.GetLayerByName('flood_extent')
    if reader is None:
        raise RuntimeError('Raw polygon layer missing.')
    if reader.GetFeatureCount() > 2_000_000:
        raise ValueError('Over 2 million polygons; data too fragmented for this beta. Increase minimum patch area or clip the study.')
    output = ogr.GetDriverByName('GPKG').CreateDataSource(str(clean_path))
    if output is None:
        raise RuntimeError('Cannot create final GeoPackage.')
    dest = output.CreateLayer('flood_extent', srs=reader.GetSpatialRef(),
                              geom_type=ogr.wkbPolygon, options=['SPATIAL_INDEX=YES'])
    dest.CreateField(ogr.FieldDefn('area_ha', ogr.OFTReal))
    dest.CreateField(ogr.FieldDefn('qa_status', ogr.OFTString))
    meter = QgsDistanceArea()
    meter.setSourceCrs(crs, QgsProject.instance().transformContext())
    meter.setEllipsoid('WGS84')
    count, rejected, total_area = 0, 0, 0.0
    for item in reader:
        if item.GetField('class') != 1:
            continue
        raw_geom = item.GetGeometryRef()
        if raw_geom is None:
            rejected += 1
            continue
        geom = QgsGeometry.fromWkt(raw_geom.ExportToWkt())
        if geom.isNull() or geom.isEmpty() or not geom.isGeosValid():
            rejected += 1
            continue
        area = meter.measureArea(geom) / 10000.0
        if not np.isfinite(area) or area < min_area_ha:
            rejected += 1
            continue
        out_feature = ogr.Feature(dest.GetLayerDefn())
        out_feature.SetGeometry(raw_geom)
        out_feature.SetField('area_ha', round(area, 6))
        out_feature.SetField('qa_status', 'unverified')
        if dest.CreateFeature(out_feature) != 0:
            raise RuntimeError('Cannot write flood polygon feature to disk.')
        count += 1
        total_area += area
    dest.SyncToDisk()
    reader = source = dest = output = None
    return count, rejected, total_area


def _exposures_disk(asset_layer, gpkg_layer, crs):
    """Spatially query only matching polygons per asset, avoiding geometry cache."""
    if not asset_layer:
        return []
    if not asset_layer.isValid() or asset_layer.geometryType() not in (0, 1, 2):
        raise ValueError('Assets must be a valid point, line, or polygon layer')
    transform = QgsCoordinateTransform(asset_layer.crs(), crs, QgsProject.instance())
    geodesic = QgsDistanceArea()
    geodesic.setSourceCrs(crs, QgsProject.instance().transformContext())
    geodesic.setEllipsoid('WGS84')
    names = set(asset_layer.fields().names())
    name_field = next((name for name in ('name', 'Name', 'NAME', 'asset_name', 'nama') if name in names), None)
    rows = []
    for asset in asset_layer.getFeatures():
        geom = QgsGeometry(asset.geometry())
        if geom.isNull() or geom.isEmpty():
            continue
        try:
            geom.transform(transform)
        except Exception as exc:
            raise ValueError(f'Cannot transform asset feature {asset.id()}: {exc}') from exc
        area, length, matched = 0.0, 0.0, False
        request = QgsFeatureRequest().setFilterRect(geom.boundingBox())
        for flood in gpkg_layer.getFeatures(request):
            if not geom.intersects(flood.geometry()):
                continue
            overlap = geom.intersection(flood.geometry())
            if overlap.isEmpty():
                continue
            matched = True
            if asset_layer.geometryType() == 2:
                area += geodesic.measureArea(overlap) / 10000.0
            elif asset_layer.geometryType() == 1:
                length += geodesic.measureLength(overlap)
        if matched:
            if len(rows) >= 100_000:
                raise ValueError('Over 100,000 exposed assets: split the exposure assessment into smaller areas.')
            rows.append({'asset_id':str(asset.id()),
                         'asset_name':str(asset[name_field]) if name_field else '',
                         'geometry_type':('point','line','polygon')[asset_layer.geometryType()],
                         'overlap_area_ha':round(area,6), 'overlap_length_m':round(length,2)})
    return rows


def run_analysis(flood_layer, flood_value, water_layer, aoi_layer, asset_layer,
                 min_area_ha, event_date, source_label, output_dir, overwrite=False,
                 windowed_prepared=None, windowed_finalized=None):
    if not output_dir or not output_dir.strip():
        raise ValueError('Output folder is required')
    dataset = _read_local_raster(flood_layer, 'Flood mask')
    nodata = dataset.GetRasterBand(1).GetNoDataValue()
    validate_request(flood_value=flood_value, nodata=nodata, source_label=source_label,
                     observation_date=event_date, min_area_ha=min_area_ha)
    grid_pixels = dataset.RasterXSize * dataset.RasterYSize
    if grid_pixels > MAX_WINDOWED_PIXELS:
        raise ValueError(f'Raster exceeds {MAX_WINDOWED_PIXELS:,} pixels for windowed beta; clip or resample first.')
    large = grid_pixels > 25_000_000
    # Same output filesystem as stage: disk quota and permissions are consistent.
    root = Path(output_dir).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise ValueError('Output destination is not a folder.')
    if large:
        root.mkdir(parents=True, exist_ok=True)
        if windowed_prepared is None:
            check_large_budget(dataset, root)
    if windowed_prepared is not None and not large:
        raise ValueError("A windowed preparation cannot be used on a small raster.")
    if windowed_finalized is not None and windowed_prepared is None:
        raise ValueError('Finalization without a prepared background raster is invalid.')
    if windowed_prepared is not None:
        scratch = Path(windowed_prepared["scratch"]).resolve()
        if (not scratch.is_dir() or scratch.parent != root or
                scratch.is_symlink() or not scratch.name.startswith(".ourdo-large-")):
            raise ValueError("Invalid or stale background Evidence workspace.")
        if not all((scratch / name).is_file() for name in ("flood_mask.tif", "raw.gpkg")):
            raise ValueError("Incomplete background Evidence preparation; nothing was published.")
        if windowed_finalized is not None:
            finalized_path = scratch / 'flood_extent.gpkg'
            if (windowed_finalized.get('final_gpkg_path') != str(finalized_path) or
                    not finalized_path.is_file() or finalized_path.is_symlink() or
                    finalized_path.stat().st_size == 0):
                raise ValueError('Finalized flood polygons are missing or from another task.')
            if not isinstance(windowed_finalized.get('exposures'), list):
                raise ValueError('Finalized asset exposure records are invalid.')
    with (nullcontext(str(scratch)) if windowed_prepared is not None else
          TemporaryDirectory(prefix='.ourdo-large-', dir=str(root))
          if large else nullcontext(None)) as scratch_dir:
        return _run_analysis_body(
            dataset, flood_layer, flood_value, water_layer, aoi_layer, asset_layer,
            min_area_ha, event_date, source_label, output_dir, overwrite, nodata,
            grid_pixels, large, Path(scratch_dir) if large else None,
            windowed_prepared=windowed_prepared,
            windowed_finalized=windowed_finalized)


def _run_analysis_body(dataset, flood_layer, flood_value, water_layer, aoi_layer,
                       asset_layer, min_area_ha, event_date, source_label, output_dir,
                       overwrite, nodata, grid_pixels, large, scratch,
                       windowed_prepared=None, windowed_finalized=None):
    values = dataset.ReadAsArray() if not large else None
    # Headless-safe classification guard is applied to EVERY window for large data.
    # Standard path remains byte-for-byte semantically compatible with small UAT.
    crs = flood_layer.crs()
    if not crs.isValid():
        raise ValueError('Input flood CRS is invalid')
    water_dataset = None
    if water_layer:
        if water_layer.id() == flood_layer.id():
            raise ValueError('Flood mask cannot also be the permanent-water mask')
        water_dataset = _read_local_raster(water_layer, 'Permanent water')
        _assert_same_grid(dataset, water_dataset)
    if large:
        if windowed_prepared is not None:
            # The heavy GDAL phase was completed by a QGIS-independent worker.
            # Never rerun the full scan/polygonization in the main GUI thread.
            if windowed_prepared.get('grid_pixels') != grid_pixels:
                raise ValueError('Background Evidence raster dimensions changed.')
            aoi_path = scratch / 'aoi.tif'
            if bool(aoi_layer) != bool(windowed_prepared.get('aoi_raster_present')):
                raise ValueError('Background Evidence AOI selection changed.')
            aoi_ds = gdal.Open(str(aoi_path), gdal.GA_ReadOnly) if aoi_path.is_file() else None
            stats = dict(windowed_prepared['stats'])
        else:
            # Original synchronous fallback used only by the small-window UAT path.
            aoi_ds = _rasterize_aoi_disk(aoi_layer, dataset, crs, scratch / 'aoi.tif')
            stats = write_windowed_mask(dataset, flood_value, nodata,
                scratch / 'flood_mask.tif', water_dataset=water_dataset,
                aoi_dataset=aoi_ds)
            polygonize_to_gpkg(scratch / 'flood_mask.tif', scratch / 'raw.gpkg', dataset.GetProjection())
        if windowed_finalized is not None:
            count = int(windowed_finalized['polygon_count'])
            rejected_count = int(windowed_finalized['rejected_polygons'])
            total_area_ha = float(windowed_finalized['total_polygon_area_ha'])
            exposures = list(windowed_finalized['exposures'])
            if (count < 0 or rejected_count < 0 or not np.isfinite(total_area_ha) or
                    total_area_ha < 0):
                raise ValueError('Finalized polygon statistics are invalid.')
            flood_layer_output = None
        else:
            count, rejected_count, total_area_ha = _filter_disk_polygons(
                scratch / 'raw.gpkg', scratch / 'flood_extent.gpkg', crs, min_area_ha)
            flood_layer_output = QgsVectorLayer(str(scratch / 'flood_extent.gpkg'),
                                                  'Flood extent', 'ogr')
            if not flood_layer_output.isValid():
                raise RuntimeError('Cannot read windowed GeoPackage after polygonization.')
            exposures = _exposures_disk(asset_layer, flood_layer_output, crs)
        preview = bounded_preview(scratch / 'flood_mask.tif', dataset, nodata,
                                  aoi_dataset=aoi_ds)
        observed_classes = tuple(stats.pop('observed_raster_classes'))
        candidate_pixels = stats.pop('flood_pixels_after_masks')
        statistics = stats
    else:
        observed_classes = inspect_classified_values(values, nodata=nodata, allow_all_nodata=True)
        water = water_dataset.ReadAsArray() if water_dataset else None
        aoi = _rasterize_aoi(aoi_layer, dataset, crs)
        mask = extract_mask(values, flood_value, nodata, water, aoi)
        preview_valid = np.isfinite(values)
        if nodata is not None and np.isfinite(nodata):
            preview_valid &= values != nodata
        if aoi is not None:
            preview_valid &= aoi
        statistics = raster_statistics(values, nodata, aoi)
        flood_layer_output, rejected_count = _polygonize(mask, dataset, crs, min_area_ha)
        exposures = _exposures(asset_layer, flood_layer_output, crs)
        total_area_ha = sum(float(f['area_ha']) for f in flood_layer_output.getFeatures())
        candidate_pixels = int(np.count_nonzero(mask))
        preview = (mask, preview_valid)
        count = flood_layer_output.featureCount()
    raster_uri = Path(flood_layer.source().split("|")[0])
    digest = (windowed_prepared.get('input_raster_sha256')
              if windowed_prepared is not None else None)
    if digest is None and raster_uri.is_file():
        sha = hashlib.sha256()
        with raster_uri.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                sha.update(block)
        digest = sha.hexdigest()
    gfm_provenance = read_provenance(raster_uri)
    local_sar_provenance = read_sar_provenance(raster_uri)
    gee_provenance = read_gee_provenance(raster_uri)
    if gee_provenance and (not gee_provenance.get("sha256") or gee_provenance["sha256"] != digest):
        raise ValueError("Google Earth Engine flood mask SHA-256 does not match its provenance sidecar")
    if local_sar_provenance and local_sar_provenance.get("sha256") != digest:
        raise ValueError("Local SAR flood mask SHA-256 does not match its provenance")
    if local_sar_provenance and event_date != local_sar_provenance["acquisition"]["after_date"]:
        raise ValueError("Local SAR mask date must match the recorded after acquisition")
    if gfm_provenance and gfm_provenance.get("sha256") != digest:
        raise ValueError("GFM source raster SHA-256 does not match its provenance sidecar")
    if gfm_provenance and event_date != gfm_provenance["observation_utc"][:10]:
        raise ValueError("GFM date must match the actual satellite sensing date")
    # Four corners, so the reported axis-aligned extent also covers
    # non-north-up raster geotransforms. Units are those of the native CRS.
    gt = dataset.GetGeoTransform()
    grid_corners = [(0, 0), (dataset.RasterXSize, 0),
                    (dataset.RasterXSize, dataset.RasterYSize),
                    (0, dataset.RasterYSize)]
    coordinates = [(gt[0] + col * gt[1] + row * gt[2],
                    gt[3] + col * gt[4] + row * gt[5])
                   for col, row in grid_corners]
    map_extent = {'min_x': min(x for x, _ in coordinates),
                  'min_y': min(y for _, y in coordinates),
                  'max_x': max(x for x, _ in coordinates),
                  'max_y': max(y for _, y in coordinates)}
    # This is an adapted evidence product, not the unmodified CEMS raster.
    from .report import copernicus_attribution
    source_notice = copernicus_attribution(gfm_provenance)
    selected_pixels = int(statistics.get('pixels_in_aoi', 0))
    observed_pixels = int(statistics.get('valid_pixels', 0))
    coverage_status, result_status = classify_observed_result(
        selected_pixels, observed_pixels, int(candidate_pixels))
    metadata = {
        "coverage_status": coverage_status,
        "copernicus_attribution": source_notice or None,
        "class_legend": {"0": "Observed eligible non-candidate (when supported by source)",
                         "1": "Candidate inundation; needs independent review",
                         "255": "NoData / excluded; NOT evidence of dry land"},
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "event_date_entered_by_user": event_date,
        "source_entered_by_user": source_label,
        "input_raster_filename": raster_uri.name,
        "input_raster_sha256": digest,
        "gfm_provenance": gfm_provenance,
        "local_sar_provenance": local_sar_provenance,
        "gee_provenance": gee_provenance,
        "report_status": "UNVERIFIED",
        "result_status": result_status,
        "gee_coverage_preflight": (gee_provenance or {}).get('coverage_preflight'),
        "analysis_method": ("Windowed GDAL 8-connected categorical polygonization to disk-backed GeoPackage; WGS84 ellipsoidal area"
                            if large else "GDAL connected-component polygonization of operator-defined flood class; WGS84 ellipsoidal area"),
        "windowed_evidence": bool(large),
        "background_gdal_preparation": bool(windowed_prepared),
        "raster_grid_pixels": int(grid_pixels),
        "flood_class_value": int(flood_value),
        "observed_class_values": list(observed_classes),
        "observed_raster_classes": list(observed_classes),
        "water_mask_filename": Path(water_layer.source().split("|")[0]).name if water_layer else None,
        "aoi_layer": aoi_layer.name() if aoi_layer else None,
        "asset_layer": asset_layer.name() if asset_layer else None,
        "crs": crs.authid() or crs.toWkt(),
        "map_extent": map_extent,
        "polygon_count": count,
        "rejected_polygons": rejected_count,
        "flood_pixels_after_masks": candidate_pixels,
        "total_polygon_area_ha": round(total_area_ha, 6),
        "exposed_asset_count": len(exposures),
        **statistics,
        "limitations": [
            "Flood class is user-defined; confirm pixel codes against the official product legend.",
            "The categorical-raster check rejects obvious continuous SAR input but DOES NOT verify that selected pixels represent flood water.",
            "Flood polygons are unverified and may include false positives or missed water beneath vegetation and in urban areas.",
            ("The acquisition date and GFM source ID are checked against the local GFM provenance sidecar; verify the original STAC record independently."
             if gfm_provenance else
             "The acquisition date and source/method are operator-entered, not verified against the SAR processing workflow."),
            "Inputs must already be co-registered. Permanent-water exclusion assumes class 1 means permanent water.",
            "Intersected assets indicate spatial exposure only; not damage, flood depth, affected people, or confirmed impact.",
            "Source may be an analyst classified mask, local before/after SAR change detection, or Copernicus GFM; inspect provenance and processing limitations.",
            "Local raw GRD preprocessing requires ESA SNAP installed separately; the local change detector uses calibrated sigma0 and is not a field-validated flood map.",
            "One GFM STAC tile and one observation are imported; full AOI coverage is NOT guaranteed.",
            "No independent field validation, uncertainty analysis, or flood hazard forecasting is performed.",
            ("Windowed polygonization uses disk-backed raster and vector; highly fragmented/class-rich masks may still require substantial GDAL memory and processing time."
             if large else "This analysis is not an operational flood delineation."),
        ],
    }
    def build(stage):
        if large:
            # Scratch and staged bundle are always inside the same output root.
            # Prefer hard linking a potentially multi-GB GeoPackage instead of
            # freezing the GUI for a full synchronous copy. Publishing moves
            # the stage link; scratch cleanup removes only its other link.
            # Network/Windows filesystems without hardlinks use copy fallback.
            try:
                os.link(scratch / 'flood_extent.gpkg', stage / 'flood_extent.gpkg')
            except OSError:
                copy2(scratch / 'flood_extent.gpkg', stage / 'flood_extent.gpkg')
        else:
            _save_gpkg(flood_layer_output, stage / "flood_extent.gpkg")
        write_reports(stage, metadata, exposures, preview=preview)
    if large:
        # Release scratch provider before copying on Windows.
        flood_layer_output = None
    out = publish_bundle(output_dir, build, overwrite=overwrite)
    saved = QgsVectorLayer(str(out / "flood_extent.gpkg"), "Ourdo flood candidates (review required)", "ogr")
    if saved.isValid():
        QgsProject.instance().addMapLayer(saved)
    return metadata
