"""Cooperative main-thread finalization for large flood Evidence.

The generator intentionally performs QgsGeometry, QgsDistanceArea and
QgsVectorLayer access ONLY when advanced by a Qt main-thread QTimer. It must
never be advanced in QgsTask. Each feature is a cancellation checkpoint.
"""
import math
import time


class CooperativeFinalization:
    """Advance an iterator for a bounded timeslice; cancel closes native handles.

    The iterator can return a final result via StopIteration.value. Each yield
    may describe (phase, processed, total); an unknown total uses None.
    """
    def __init__(self, iterator):
        self.iterator = iter(iterator)
        self.done = False
        self.value = None
        self.stage = ('Starting finalization', 0, None)

    def tick(self, *, max_items=64, max_seconds=0.012, clock=None):
        if self.done:
            return True
        if max_items < 1 or max_seconds <= 0:
            raise ValueError('Invalid finalization work budget.')
        clock = clock or time.perf_counter
        deadline = clock() + max_seconds
        for index in range(max_items):
            try:
                self.stage = next(self.iterator)
            except StopIteration as finished:
                self.done = True
                self.value = finished.value
                self.iterator = None
                return True
            except Exception:
                # A failed iterator must never be resumed or accidentally
                # published. Close it now, including native OGR handles.
                self.cancel()
                raise
            if clock() >= deadline:
                break
        return False

    def cancel(self):
        if self.done:
            return
        try:
            close = getattr(self.iterator, 'close', None)
            if close is not None:
                close()
        finally:
            self.iterator = None
            self.done = True


def iter_finalize_windowed(raw_path, clean_path, crs, min_area_ha, asset_layer,
                           *, raw_polygon_limit=2_000_000,
                           exposure_limit=100_000, expected_raw_count=None):
    """Yield after each raw polygon/exposure intersection; return compact stats.

    This runs on the QGIS GUI thread; no QgsTask worker may call it. Native
    OGR handles are cleaned on normal finish, failure and generator.close().
    """
    from osgeo import ogr
    from qgis.core import (QgsProject, QgsDistanceArea, QgsGeometry, QgsVectorLayer,
                           QgsCoordinateTransform, QgsFeatureRequest)

    reader_ds = writer_ds = reader = target = vector = None
    count = rejected = processed = 0
    total_area = 0.0
    exposures = []
    raw_total = int(expected_raw_count) if expected_raw_count is not None else None
    if raw_total is not None and (raw_total < 0 or raw_total > raw_polygon_limit):
        raise ValueError('Too many raw flood polygons; clip the AOI or increase minimum patch area.')
    try:
        reader_ds = ogr.Open(str(raw_path), 0)
        if reader_ds is None:
            raise RuntimeError('Cannot open raw GDAL polygon GeoPackage.')
        reader = reader_ds.GetLayerByName('flood_extent')
        if reader is None:
            raise RuntimeError('Raw polygon layer is missing.')
        if raw_total is None:
            raw_total = reader.GetFeatureCount()
        if raw_total < 0 or raw_total > raw_polygon_limit:
            raise ValueError('Too many raw flood polygons; clip the AOI or increase minimum patch area.')
        writer_ds = ogr.GetDriverByName('GPKG').CreateDataSource(str(clean_path))
        if writer_ds is None:
            raise RuntimeError('Cannot create final flood GeoPackage.')
        target = writer_ds.CreateLayer('flood_extent', srs=reader.GetSpatialRef(),
                                      geom_type=ogr.wkbPolygon,
                                      options=['SPATIAL_INDEX=YES'])
        if target is None:
            raise RuntimeError('Cannot create flood polygon layer in GeoPackage.')
        if target.CreateField(ogr.FieldDefn('area_ha', ogr.OFTReal)) != 0 or \
                target.CreateField(ogr.FieldDefn('qa_status', ogr.OFTString)) != 0:
            raise RuntimeError('Cannot create flood attribute fields.')
        meter = QgsDistanceArea()
        meter.setSourceCrs(crs, QgsProject.instance().transformContext())
        meter.setEllipsoid('WGS84')
        for feature in reader:
            processed += 1
            if feature.GetField('class') == 1:
                geometry = feature.GetGeometryRef()
                if geometry is None:
                    rejected += 1
                else:
                    qgeometry = QgsGeometry.fromWkt(geometry.ExportToWkt())
                    if qgeometry.isNull() or qgeometry.isEmpty() or not qgeometry.isGeosValid():
                        rejected += 1
                    else:
                        area = meter.measureArea(qgeometry) / 10000.0
                        if not math.isfinite(area) or area < min_area_ha:
                            rejected += 1
                        else:
                            item = ogr.Feature(target.GetLayerDefn())
                            item.SetGeometry(geometry)
                            item.SetField('area_ha', round(area, 6))
                            item.SetField('qa_status', 'unverified')
                            if target.CreateFeature(item) != 0:
                                raise RuntimeError('Cannot write final flood polygon to disk.')
                            count += 1
                            total_area += area
            yield ('Filtering flood polygons', processed, raw_total)
        target.SyncToDisk()
        target = writer_ds = reader = reader_ds = None

        if asset_layer:
            if not asset_layer.isValid() or asset_layer.geometryType() not in (0, 1, 2):
                raise ValueError('Assets must be a valid point, line, or polygon layer.')
            vector = QgsVectorLayer(str(clean_path), 'Flood extent (staged)', 'ogr')
            if not vector.isValid():
                raise RuntimeError('Cannot open staged GeoPackage for exposure analysis.')
            transform = QgsCoordinateTransform(asset_layer.crs(), crs, QgsProject.instance())
            geodesic = QgsDistanceArea()
            geodesic.setSourceCrs(crs, QgsProject.instance().transformContext())
            geodesic.setEllipsoid('WGS84')
            fields = set(asset_layer.fields().names())
            name_field = next((key for key in ('name','Name','NAME','asset_name','nama')
                               if key in fields), None)
            asset_type = asset_layer.geometryType()
            asset_done = 0
            for asset in asset_layer.getFeatures():
                asset_done += 1
                geom = QgsGeometry(asset.geometry())
                if geom.isNull() or geom.isEmpty():
                    yield ('Checking asset exposure', asset_done, None)
                    continue
                try:
                    geom.transform(transform)
                except Exception as exc:
                    raise ValueError('Cannot transform asset {}: {}'.format(asset.id(), exc)) from exc
                area = length = 0.0
                matched = False
                request = QgsFeatureRequest().setFilterRect(geom.boundingBox())
                for candidate in vector.getFeatures(request):
                    other = candidate.geometry()
                    if geom.intersects(other):
                        intersected = geom.intersection(other)
                        if not intersected.isEmpty():
                            matched = True
                            if asset_type == 2:
                                area += geodesic.measureArea(intersected) / 10000.0
                            elif asset_type == 1:
                                length += geodesic.measureLength(intersected)
                    # One potentially expensive geometry operation per checkpoint.
                    yield ('Checking asset intersections', asset_done, None)
                if matched:
                    if len(exposures) >= exposure_limit:
                        raise ValueError('Over 100,000 intersecting assets; split this study.')
                    exposures.append({
                        'asset_id': str(asset.id()),
                        'asset_name': str(asset[name_field]) if name_field else '',
                        'geometry_type': ('point', 'line', 'polygon')[asset_type],
                        'overlap_area_ha': round(area, 6),
                        'overlap_length_m': round(length, 2),
                    })
                yield ('Checking asset exposure', asset_done, None)
        return {
            'polygon_count': count, 'rejected_polygons': rejected,
            'total_polygon_area_ha': total_area, 'exposures': exposures,
            'final_gpkg_path': str(clean_path),
        }
    finally:
        # Guarantee Windows can remove temporary GeoPackages after Cancel/error.
        target = writer_ds = reader = reader_ds = vector = None
