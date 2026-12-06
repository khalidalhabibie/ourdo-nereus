"""QGIS-free release rule: zero valid pixels cannot mean no flood candidates."""


def classify_observed_result(selected_pixels, valid_pixels, candidate_pixels):
    counts = (selected_pixels, valid_pixels, candidate_pixels)
    if any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in counts):
        raise ValueError('Coverage counts must be non-negative integer pixel counts')
    if valid_pixels > selected_pixels or candidate_pixels > valid_pixels:
        raise ValueError('Candidate/valid counts exceed the selected raster coverage')
    coverage = ('NO_OBSERVATIONS' if valid_pixels == 0 else
                'PARTIAL_COVERAGE' if valid_pixels < selected_pixels else 'FULL_COVERAGE')
    result = ('NOT_ASSESSED_NO_OBSERVATIONS' if valid_pixels == 0 else
              'NO_CANDIDATES' if candidate_pixels == 0 else 'CANDIDATES')
    return coverage, result
