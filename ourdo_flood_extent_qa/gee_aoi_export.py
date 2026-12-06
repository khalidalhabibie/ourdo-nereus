"""Export the exact AOI stored in a local Nereus Earth Engine job receipt.

No Earth Engine credentials or Google Drive access are required.  A GeoTIFF
footprint is *not* interchangeable with the job AOI; only the saved job's
validated geometry/bounding rectangle is authoritative for that Nereus run.
"""
from .gee_aoi import validate_bbox, validate_geometry


def job_aoi_geojson(job):
    """Return one WGS84 GeoJSON feature with provenance of the saved AOI.

    A Nereus job with only a bbox has a rectangular AOI; export it as such.
    This does not reconstruct an AOI imported separately in a manual GEE script.
    """
    if not isinstance(job, dict):
        raise ValueError('Select a saved Nereus job first.')
    params = job.get('parameters')
    if not isinstance(params, dict) or not params.get('bbox'):
        raise ValueError('Selected job has no saved AOI geometry or bounding box.')
    w, s, e, n = validate_bbox(params['bbox'])
    geometry = params.get('geometry')
    if geometry is not None:
        geometry = validate_geometry(geometry, (w, s, e, n))
        aoitype = 'saved_polygon'
    else:
        geometry = {'type': 'Polygon', 'coordinates': [[
            [w, s], [e, s], [e, n], [w, n], [w, s]
        ]]}
        aoitype = 'saved_rectangle'
    task = job.get('task_id')
    if not isinstance(task, str) or not task or len(task) > 200:
        raise ValueError('Saved job task ID is missing or invalid.')
    return {
        'type': 'FeatureCollection',
        'name': 'Ourdo Nereus saved analysis AOI',
        'features': [{
            'type': 'Feature',
            'geometry': geometry,
            'properties': {
                'source': 'ourdo_nereus_saved_job',
                'task_id': task,
                'aoi_geometry_type': aoitype,
                'crs': 'EPSG:4326',
                'note': ('This is the AOI saved with this Nereus job. It is '
                         'not proof that another GEE script used the same AOI.'),
            },
        }],
    }
