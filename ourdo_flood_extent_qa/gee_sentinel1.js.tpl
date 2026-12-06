/**
 * OURDO Flood Extent QA — Sentinel-1 SAR before/after in Google Earth Engine.
 * Adapted from the GIS tester's working GEE methodology (November 2026).
 * Analyst-assisted experimental output, NOT a field-verified flood map.
 *
 * Generates SINGLE-BAND categorical GeoTIFF for Ourdo QGIS Input 1:
 * 0=observed eligible non-candidate, 1=potential flood, 255=NoData/excluded.
 * Earth Engine runs this script in the user's own registered Cloud project;
 * Ourdo QGIS does not transmit private AOI or credentials to Ourdo servers.
 */

// Prepared by the QGIS plugin. AOI is WGS84 map extent or exported polygon geometry.
var aoiGeom = ee.Geometry(__OURDO_AOI_GEOJSON__);
var aoiFC = ee.FeatureCollection([ee.Feature(aoiGeom)]);

// Date ranges entered by the analyst; Earth Engine filterDate end is EXCLUSIVE.
var beforeStart = __OURDO_BEFORE_START__;
var beforeEndExclusive = __OURDO_BEFORE_END_EXCLUSIVE__;
var afterStart = __OURDO_AFTER_START__;
var afterEndExclusive = __OURDO_AFTER_END_EXCLUSIVE__;
var orbitPass = __OURDO_ORBIT_PASS__;
// Set a specific relative orbit for stronger scene comparability, or null to review available orbits.
var relativeOrbit = __OURDO_RELATIVE_ORBIT__;
var floodThreshold = __OURDO_FLOOD_THRESHOLD__;   // dB; not globally calibrated
var slopeThreshold = __OURDO_SLOPE_THRESHOLD__;   // degrees
var connectivityThreshold = __OURDO_CONNECTIVITY_THRESHOLD__; // minimum 8-connected flood pixels
var smoothingRadius = __OURDO_SMOOTHING_RADIUS__; // metres
var noDataValue = 255;

// COPERNICUS/S1_GRD in GEE is ALREADY calibrated, noise-handled and terrain-corrected in dB.
// Do not reapply those steps as if these were raw GRD amplitude pixels.
var collection = ee.ImageCollection('COPERNICUS/S1_GRD')
  .filter(ee.Filter.eq('instrumentMode', 'IW'))
  .filter(ee.Filter.listContains('transmitterReceiverPolarisation', 'VH'))
  .filter(ee.Filter.eq('orbitProperties_pass', orbitPass))
  .filterBounds(aoiGeom)
  .select('VH');
if (relativeOrbit !== null) {
  collection = collection.filter(ee.Filter.eq('relativeOrbitNumber_start', relativeOrbit));
}

var beforeCollection = collection.filterDate(beforeStart, beforeEndExclusive);
var afterCollection = collection.filterDate(afterStart, afterEndExclusive);
print('Before/after scene counts', beforeCollection.size(), afterCollection.size());
print('Before relative orbits', beforeCollection.aggregate_histogram('relativeOrbitNumber_start'));
print('After relative orbits', afterCollection.aggregate_histogram('relativeOrbitNumber_start'));
print('Before product IDs', beforeCollection.aggregate_array('system:index'));
print('After product IDs', afterCollection.aggregate_array('system:index'));

// Fail explicitly rather than exporting a misleading empty mask.
var beforeCount = beforeCollection.size().getInfo();
var afterCount = afterCollection.size().getInfo();
if (beforeCount === 0 || afterCount === 0) {
  throw new Error('Empty before/after Sentinel-1 collection. Adjust dates, AOI, orbit or relative orbit.');
}
if (relativeOrbit === null) {
  print('WARNING: A common ascending/descending pass alone does NOT ensure the same relative orbit. Compare the histogram above; choose one relative orbit if necessary.');
}
// Preserve the tested analyst approach: date-window mosaics, not an automatic matched-pair model.
// Multiple acquisitions and dates within a mosaic should be reviewed by the analyst.
var before = beforeCollection.mosaic().clip(aoiGeom);
var after = afterCollection.mosaic().clip(aoiGeom);
var beforeFiltered = before.focal_median(smoothingRadius, 'circle', 'meters');
var afterFiltered = after.focal_median(smoothingRadius, 'circle', 'meters');
var difference = afterFiltered.subtract(beforeFiltered).rename('difference_db');
var observed = beforeFiltered.mask().and(afterFiltered.mask());

// 0 = observed eligible non-candidate; 1 = candidate; 255 = unknown/excluded.
// Water, steep terrain and missing ancillary observations are not negative results.
var waterSeasonality = ee.Image('JRC/GSW1_4/GlobalSurfaceWater').select('seasonality');
var slope = ee.Terrain.slope(ee.Image('WWF/HydroSHEDS/03VFDEM'));
// JRC masks areas where water has never been detected. Those land pixels
// can still be assessed if SAR and slope are available. Preserve DEM gaps.
var permanentWater = waterSeasonality.gte(10).unmask(0);
var eligible = observed.and(slope.mask())
  .and(permanentWater.not()).and(slope.lt(slopeThreshold));
var classified = difference.lt(floodThreshold).updateMask(eligible).rename('flooded');
var connected = classified.selfMask().connectedPixelCount(25, true);
classified = classified.where(connected.lt(connectivityThreshold), 0);
classified = classified.updateMask(eligible).clip(aoiGeom).rename('flooded');

// IMPORTANT: previous tester script replaced all masked pixels with zero, which conflates
// 'not observed' with 'observed but not flood'. Preserve NoData=255 instead.
var exportMask = classified.unmask({value: noDataValue, sameFootprint: false})
  .toByte().rename('flooded');

var floodArea = ee.Image.pixelArea().updateMask(classified.eq(1)).reduceRegion({
  reducer: ee.Reducer.sum(), geometry: aoiGeom, scale: 10,
  maxPixels: 1e10, bestEffort: false
});
var floodAreaSqM = ee.Number(ee.Algorithms.If(floodArea.get('area'), floodArea.get('area'), 0));
var floodAreaHa = floodAreaSqM.divide(10000);
print('Candidate flood area (ha, NOT field verified)', floodAreaHa);

Map.centerObject(aoiFC, 11);
Map.addLayer(before, {min: -25, max: 0}, 'Before VH dB', false);
Map.addLayer(after, {min: -25, max: 0}, 'After VH dB', false);
Map.addLayer(difference, {min: -10, max: 10, palette: ['blue', 'white', 'red']}, 'Difference dB', false);
Map.addLayer(permanentWater.selfMask().clip(aoiGeom), {palette: ['0000FF']}, 'JRC permanent water', false);
Map.addLayer(classified.selfMask(), {palette: ['00BFFF']}, 'Potential flood — unverified');
Map.addLayer(aoiFC.style({color:'FFFF00',fillColor:'00000000',width:2}), {}, 'AOI');

// Use Tasks > RUN to start the export. The output goes to the USER'S Google Drive.
Export.image.toDrive({
  image: exportMask,
  description: 'ourdo_gee_sar_flood_mask',
  folder: 'earth_engine_exports',
  fileNamePrefix: 'ourdo_gee_sar_flood_mask',
  region: aoiGeom,
  scale: 10,
  maxPixels: 1e10,
  fileFormat: 'GeoTIFF',
  formatOptions: {cloudOptimized: true, noData: noDataValue}
});
Export.table.toDrive({
  collection: ee.FeatureCollection([ee.Feature(null, {
    candidate_flood_area_ha: floodAreaHa,
    before_start: beforeStart,
    before_end_exclusive: beforeEndExclusive,
    after_start: afterStart,
    after_end_exclusive: afterEndExclusive,
    orbit_pass: orbitPass,
    relative_orbit: relativeOrbit === null ? 'not fixed' : String(relativeOrbit),
    flood_threshold_db: floodThreshold,
    slope_threshold_deg: slopeThreshold,
    connectivity_pixels: connectivityThreshold,
    smoothing_radius_m: smoothingRadius,
    status: 'UNVERIFIED'
  })]),
  description: 'ourdo_gee_sar_processing_metadata',
  folder: 'earth_engine_exports',
  fileNamePrefix: 'ourdo_gee_sar_processing_metadata',
  fileFormat: 'CSV'
});
