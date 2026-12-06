"""Bounded, dependency-free EODC Copernicus GFM STAC discovery.

This is *not* a Sentinel-1 GRD processor. Each item represents a particular
GFM observation/tile. Never silently merge tiles, dates or claim full AOI
coverage from one selected STAC item.
"""

from datetime import date, datetime, timedelta, timezone
import ipaddress
import json
import math
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

COLLECTION = 'GFM'
ASSET = 'ensemble_flood_extent'
ENDPOINT = 'https://stac.eodc.eu/api/v1/collections/GFM/items'
SEARCH_ENDPOINT = 'https://stac.eodc.eu/api/v1/search'
MAX_ITEMS = 50
MAX_RESPONSE_BYTES = 5_000_000


def valid_public_https(url):
    """Reject non-TLS, credentials, local IP and local-domain URLs."""
    if not isinstance(url, str):
        return False
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 443):
        return False
    host = parsed.hostname.lower().strip('.')
    if host in ('localhost',) or host.endswith(('.localhost', '.local', '.internal')):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return host.count('.') >= 1
    return ip.is_global


def public_gfm_asset_url(url):
    """Retain a non-secret GFM asset identity for shared evidence provenance.

    The network downloader may need signed parameters, but output sidecars and
    client reports must never persist expiring tokens or URL user information.
    """
    if not valid_public_https(url):
        raise ValueError('GFM asset URL must use public HTTPS without credentials')
    parts = urlsplit(url)
    if parts.hostname != 'data.eodc.eu':
        raise ValueError('Unsupported GFM asset origin')
    return 'https://data.eodc.eu' + parts.path


def validate_bbox(bbox):
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError('Map extent must be [west, south, east, north] in WGS84')
    try:
        west, south, east, north = (float(x) for x in bbox)
    except (TypeError, ValueError) as exc:
        raise ValueError('Invalid WGS84 bbox coordinates') from exc
    if not all(map(math.isfinite, (west, south, east, north))):
        raise ValueError('BBox coordinates must be finite')
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError('Bounding box must be within WGS84 bounds; dateline-crossing extents are unsupported')
    # Keep a single COG crop within a modest analysis region. The polygonizer
    # has its own independent 25-million-pixel cap after download.
    if (east-west) * (north-south) > 1:
        raise ValueError('Map extent too large for a single-tile beta import. Zoom in (<=1 square degree).')
    return (west, south, east, north)


def validate_dates(start, end):
    try:
        begin = date.fromisoformat(start)
        finish = date.fromisoformat(end)
    except (TypeError, ValueError) as exc:
        raise ValueError('Use YYYY-MM-DD for both dates') from exc
    if finish < begin or finish - begin > timedelta(days=31):
        raise ValueError('Choose an inclusive date range of 1–32 days')
    if finish > date.today():
        raise ValueError('GFM search end date cannot be in the future')
    return begin, finish


def build_search_url(bbox, start, end, *, limit=MAX_ITEMS):
    west, south, east, north = validate_bbox(bbox)
    begin, finish = validate_dates(start, end)
    if not 1 <= limit <= MAX_ITEMS:
        raise ValueError('Search limit must be 1–50')
    query = {'bbox': ','.join(format(v, '.8f') for v in (west, south, east, north)),
             'datetime': f'{begin.isoformat()}T00:00:00Z/{finish.isoformat()}T23:59:59Z',
             'limit': int(limit)}
    return ENDPOINT + '?' + urlencode(query)


def parse_items(payload):
    """Convert a STAC FeatureCollection into valid single-tile choices."""
    if not isinstance(payload, dict) or payload.get('type') != 'FeatureCollection':
        raise ValueError('Provider response is not a STAC FeatureCollection')
    features = payload.get('features')
    if not isinstance(features, list):
        raise ValueError('STAC response is missing features')
    output = []
    for feature in features:
        if not isinstance(feature, dict) or feature.get('type') != 'Feature':
            continue
        collection = feature.get('collection')
        if collection != COLLECTION:
            continue
        item_id = feature.get('id')
        if not isinstance(item_id, str) or not item_id or len(item_id) > 512:
            continue
        props = feature.get('properties') or {}
        assets = feature.get('assets') or {}
        if not isinstance(props, dict) or not isinstance(assets, dict):
            continue
        asset = assets.get(ASSET)
        if not isinstance(asset, dict) or not valid_public_https(asset.get('href')):
            continue
        timestamp = props.get('datetime') or props.get('start_datetime')
        if not isinstance(timestamp, str):
            continue
        try:
            datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
        except ValueError:
            continue
        item_bbox = feature.get('bbox')
        if not isinstance(item_bbox, list) or len(item_bbox) < 4:
            continue
        output.append({'id': item_id, 'datetime': timestamp,
                       'href': asset['href'], 'bbox': item_bbox[:4],
                       'collection': COLLECTION, 'asset_key': ASSET})
    output.sort(key=lambda item: (item['datetime'], item['id']), reverse=True)
    return output


def search_gfm(bbox, start, end, *, opener=urlopen):
    """Official STAC Item Search POST, falling back to collection items GET.

    Limit one page, disclose truncation; no silent temporal or spatial mosaic.
    """
    validated_bbox = validate_bbox(bbox)
    begin, finish = validate_dates(start, end)
    window = f'{begin.isoformat()}T00:00:00Z/{finish.isoformat()}T23:59:59Z'
    body = {'bbox': list(validated_bbox), 'datetime': window,
            'collections': ['GFM'], 'limit': MAX_ITEMS}
    headers = {'Accept': 'application/geo+json, application/json',
               'Content-Type': 'application/json',
               'User-Agent': 'Ourdo-FloodExtentQA/0.3 (QGIS beta)'}
    request = Request(SEARCH_ENDPOINT, headers=headers,
                      data=json.dumps(body).encode('utf-8'), method='POST')
    query_url = SEARCH_ENDPOINT

    def _read(request, expected):
        try:
            with opener(request, timeout=25) as response:
                actual = urlsplit(response.geturl())
                if (actual.scheme != 'https' or actual.hostname != 'stac.eodc.eu'
                        or actual.path.rstrip('/') != urlsplit(expected).path.rstrip('/')):
                    raise ValueError('STAC API redirected away from the official EODC endpoint')
                return response.read(MAX_RESPONSE_BYTES + 1)
        except HTTPError:
            raise
        except (URLError, TimeoutError) as exc:
            raise RuntimeError('Could not reach EODC STAC. Check internet access and try again.') from exc

    try:
        try:
            blob = _read(request, SEARCH_ENDPOINT)
        except HTTPError as exc:
            if exc.code not in (404, 405, 501):
                raise RuntimeError(f'EODC STAC HTTP {exc.code}') from exc
            query_url = build_search_url(validated_bbox, start, end)
            fallback = Request(query_url, headers=headers)
            try:
                blob = _read(fallback, ENDPOINT)
            except HTTPError as fallback_exc:
                raise RuntimeError(f'EODC STAC HTTP {fallback_exc.code} (GET fallback)') from fallback_exc
    except HTTPError as exc:
        raise RuntimeError(f'EODC STAC HTTP {exc.code}') from exc
    if len(blob) > MAX_RESPONSE_BYTES:
        raise ValueError('EODC STAC response unexpectedly large')
    try:
        payload = json.loads(blob.decode('utf-8'))
    except (UnicodeError, ValueError) as exc:
        raise ValueError('Invalid JSON from EODC STAC') from exc
    items = parse_items(payload)
    links = payload.get('links') or []
    has_more = any(isinstance(link, dict) and link.get('rel') == 'next' for link in links)
    return {'items': items, 'has_more': bool(has_more), 'query_url': query_url,
            'records_found_page': len(payload.get('features') or [])}
