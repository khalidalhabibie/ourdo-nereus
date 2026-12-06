"""Evaluate candidate 0/1/255 flood masks against independent 0/1/255 reference.

NOT a scientific validation by itself: reference scenes must be genuinely
independent and stratified before outcomes are inspected. No automatic resampling.
Runs only when GDAL + NumPy are available in the analyst's Python environment.
"""
import argparse
import json
from pathlib import Path

import numpy as np

VALID = (0, 1, 255)


def empty_counts():
    return {key: 0 for key in ('pixels', 'classified', 'reference_known', 'evaluated',
                               'tp', 'fp', 'fn', 'tn', 'excluded_reference_flood')}


def count_block(candidate, reference, *, stratum=None):
    candidate = np.asarray(candidate)
    reference = np.asarray(reference)
    if candidate.shape != reference.shape or candidate.ndim != 2:
        raise ValueError('Candidate and reference require identical 2D pixel grids')
    if not np.isin(candidate, VALID).all() or not np.isin(reference, VALID).all():
        raise ValueError('Both rasters must contain ONLY 0=noncandidate, 1=flood, 255=unknown')
    selection = np.ones(candidate.shape, dtype=bool)
    if stratum is not None:
        selection = np.asarray(stratum, dtype=bool)
        if selection.shape != candidate.shape:
            raise ValueError('Stratum pixels must match candidate grid')
    valid = (candidate != 255) & (reference != 255) & selection
    result = empty_counts()
    result['pixels'] = int(selection.sum())
    result['classified'] = int(((candidate != 255) & selection).sum())
    result['reference_known'] = int(((reference != 255) & selection).sum())
    result['evaluated'] = int(valid.sum())
    for label, x, y in [('tp',1,1),('fp',1,0),('fn',0,1),('tn',0,0)]:
        result[label] = int((valid & (candidate == x) & (reference == y)).sum())
    result['excluded_reference_flood'] = int(((candidate == 255) & (reference == 1) & selection).sum())
    return result


def merge_counts(total, part):
    for name in total:
        total[name] += part[name]
    return total


def rates(counts):
    tp, fp, fn = (counts[k] for k in ('tp', 'fp', 'fn'))
    return dict(counts,
        precision=None if tp + fp == 0 else tp / (tp + fp),
        recall=None if tp + fn == 0 else tp / (tp + fn),
        iou=None if tp + fn + fp == 0 else tp / (tp + fn + fp),
        evaluated_fraction=None if counts['pixels'] == 0 else counts['evaluated'] / counts['pixels'],
        candidate_coverage_fraction=None if counts['pixels'] == 0 else counts['classified'] / counts['pixels'])


def run(candidate_path, reference_path, strata_path=None, tile=512):
    from osgeo import gdal
    paths=[candidate_path, reference_path] + ([strata_path] if strata_path else [])
    datasets=[gdal.Open(str(p), gdal.GA_ReadOnly) for p in paths]
    if any(ds is None or ds.RasterCount != 1 for ds in datasets):
        raise ValueError('Every input must be a readable single-band raster')
    reference=datasets[0]
    for ds in datasets[1:]:
        if ds.RasterXSize != reference.RasterXSize or ds.RasterYSize != reference.RasterYSize:
            raise ValueError('Raster dimensions differ; externally align with nearest-neighbour')
        if ds.GetGeoTransform() != reference.GetGeoTransform() or ds.GetProjection() != reference.GetProjection():
            raise ValueError('Raster grids/CRS differ; auto-resampling is prohibited')
    stats={'all':empty_counts()}
    categories={1:'urban',2:'coastal',3:'vegetation'}
    if strata_path:
        for category in categories.values():
            stats[category]=empty_counts()
    xsize,ysize=reference.RasterXSize,reference.RasterYSize
    for y in range(0,ysize,tile):
        for x in range(0,xsize,tile):
            w,h=min(tile,xsize-x),min(tile,ysize-y)
            cand=datasets[0].GetRasterBand(1).ReadAsArray(x,y,w,h)
            ground=datasets[1].GetRasterBand(1).ReadAsArray(x,y,w,h)
            merge_counts(stats['all'],count_block(cand,ground))
            if strata_path:
                strata=datasets[2].GetRasterBand(1).ReadAsArray(x,y,w,h)
                if not np.isin(strata,(0,1,2,3)).all():
                    raise ValueError('Strata codes must be 0=unassigned; 1=urban; 2=coastal; 3=vegetation')
                for code,name in categories.items():
                    merge_counts(stats[name],count_block(cand,ground,stratum=strata==code))
    return {'schema':'ourdo-flood-reference-qa/v1','independent_validation_completed':False,
            'note':'Quantitative comparison only; the independent origin of reference datasets must be reviewed.',
            'candidate':Path(candidate_path).name,'reference':Path(reference_path).name,
            'strata':Path(strata_path).name if strata_path else None,
            'classes':{'0':'noncandidate','1':'candidate','255':'excluded/unobservable'},
            'metrics':{key:rates(value) for key,value in stats.items()}}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidate',required=True)
    parser.add_argument('--reference',required=True)
    parser.add_argument('--strata')
    parser.add_argument('--output',required=True)
    args=parser.parse_args()
    out=Path(args.output)
    if out.exists():
        parser.error('Report already exists; choose a new output path')
    out.write_text(json.dumps(run(args.candidate,args.reference,args.strata),indent=2),encoding='utf-8')
    print('Wrote comparison metrics (scientific validation remains reviewer-dependent):',out)

if __name__=='__main__':
    main()
