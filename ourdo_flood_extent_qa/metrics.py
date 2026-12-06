"""Pixel-class agreement metrics, independent of QGIS and external services.

This evaluates classification masks, not the geographic truth of flood events.
Reference classes: 1 water; 0 non-water; -1 invalid (Sen1Floods11).
"""
import numpy as np

def compare_binary_masks(prediction, reference, *, invalid_value=-1):
    pred = np.asarray(prediction)
    truth = np.asarray(reference)
    if pred.ndim != 2 or truth.ndim != 2 or pred.shape != truth.shape:
        raise ValueError("Both masks must be aligned single-band raster arrays")
    selected = np.isfinite(pred) & np.isfinite(truth)
    selected &= (pred != invalid_value) & (truth != invalid_value)
    selected &= np.isin(pred, [0, 1]) & np.isin(truth, [0, 1])
    total = int(np.count_nonzero(selected))
    if total == 0:
        raise ValueError("No comparable valid pixels")
    p, t = pred[selected] == 1, truth[selected] == 1
    tp = int(np.count_nonzero(p & t))
    fp = int(np.count_nonzero(p & ~t))
    fn = int(np.count_nonzero(~p & t))
    tn = int(np.count_nonzero(~p & ~t))
    def div(n, d):
        return n / d if d else None
    return {"valid_pixels": total, "excluded_pixels": int(pred.size) - total,
            "tp": tp, "fp": fp, "fn": fn, "tn": tn,
            "precision": div(tp, tp + fp), "recall": div(tp, tp + fn),
            "iou": div(tp, tp + fp + fn), "f1": div(2 * tp, 2 * tp + fp + fn)}

def aggregate_counts(measurements):
    values = list(measurements)
    if not values:
        raise ValueError("No evaluated chips")
    counts = {key: sum(int(row[key]) for row in values) for key in ("tp", "fp", "fn", "tn")}
    total = sum(counts.values())
    def div(n, d):
        return n / d if d else None
    return {"chip_count": len(values), "valid_pixels": total, **counts,
            "precision": div(counts["tp"], counts["tp"] + counts["fp"]),
            "recall": div(counts["tp"], counts["tp"] + counts["fn"]),
            "iou": div(counts["tp"], counts["tp"] + counts["fp"] + counts["fn"]),
            "f1": div(2 * counts["tp"], 2 * counts["tp"] + counts["fp"] + counts["fn"])}
