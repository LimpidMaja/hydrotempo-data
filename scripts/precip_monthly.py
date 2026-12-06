#!/usr/bin/env python3
"""Extend Hydrotempo's validated ERA5 country series, using frozen country weights."""

import argparse
import calendar
import gzip
import hashlib
import json
import os
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import xarray as xr

DATASET = 'reanalysis-era5-single-levels-monthly-means'
CDS_URL = 'https://cds.climate.copernicus.eu/api'
ASSET = 'precip-release.json.gz'
TOLERANCE = 2  # tenths of a millimetre, as in Hydrotempo's historical build


def encoded(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n'


def sha(data):
    return hashlib.sha256(data).hexdigest()


def download(month: str, file: Path):
    import cdsapi

    key = os.environ.get('CDSAPI_KEY')
    if not key:
        raise ValueError('CDSAPI_KEY is missing')
    cdsapi.Client(url=CDS_URL, key=key, quiet=True).retrieve(DATASET, {
        'product_type': ['monthly_averaged_reanalysis'],
        'variable': ['total_precipitation', 'snowfall'],
        'year': [month[:4]], 'month': [month[5:]], 'time': ['00:00'],
        'data_format': 'netcdf', 'download_format': 'unarchived',
    }, str(file))


def load_release(file: Path):
    with gzip.open(file, 'rt', encoding='utf-8') as stream:
        bundle = json.load(stream)
    manifest = json.loads(bundle['manifest'])
    records = bundle['countries']
    checksums = {entry['path']: entry['sha256'] for entry in manifest['files']}
    if set(records) != set(manifest['countries']) or len(checksums) != len(records):
        raise ValueError('Release country list and files differ')
    end = datetime.strptime(manifest['lastComplete'], '%Y-%m')
    length = (end.year - manifest['first']) * 12 + end.month
    out = {}
    for cc, text in records.items():
        if sha(text.encode()) != checksums.get(f'countries/{cc.lower()}.json'):
            raise ValueError(f'{cc}: release hash mismatch')
        row = json.loads(text)
        if (row['cc'], row['release'], row['first'], row['lastComplete']) != (cc, manifest['release'], manifest['first'], manifest['lastComplete']):
            raise ValueError(f'{cc}: previous release metadata disagrees')
        if len(row['total']) != length or len(row['snow']) != length:
            raise ValueError(f'{cc}: previous release months are incomplete')
        out[cc] = row
    return manifest, out


def aggregate(file: Path, month: str, weights):
    with xr.open_dataset(file, engine='h5netcdf') as raw:
        if raw.sizes.get('valid_time') != 1 or str(raw.valid_time.values[0].astype('datetime64[M]')) != month:
            raise ValueError(f'Unexpected valid month in the ERA5 response for {month}')
        expver = raw.expver.values.item() if 'expver' in raw and raw.expver.size == 1 else None
        if isinstance(expver, bytes):
            expver = expver.decode()
        version = str(expver).strip().zfill(4)
        if version not in ('0001', '0005'):
            version = 'unknown'
        grid = raw.assign_coords(longitude=((raw.longitude + 180) % 360) - 180).sortby('longitude').sortby('latitude')
        for axis in ('latitude', 'longitude'):
            if not np.array_equal(grid[axis].values, weights[axis]):
                raise ValueError(f'ERA5 {axis} grid changed')
        days = calendar.monthrange(int(month[:4]), int(month[5:]))[1]
        indices, offsets, factors = (weights[name] for name in ('indices', 'offsets', 'weights'))
        values = []
        for code in ('tp', 'sf'):
            field = grid[code].transpose('valid_time', 'latitude', 'longitude').values[0].ravel()[indices].astype(np.float64)
            if not np.isfinite(field).all():
                raise ValueError(f'{month} {code}: missing ERA5 cells inside country weights')
            means = np.add.reduceat(field * factors, offsets[:-1])
            values.append(np.rint(means * days * 10_000).astype(np.int64))
    total, snow = values
    if np.any(total < 0) or np.any(snow < 0) or np.any(snow - total > TOLERANCE):
        raise ValueError(f'{month}: ERA5 country totals failed validation')
    return total.tolist(), snow.tolist(), version


def following(month: str):
    d = datetime.strptime(month, '%Y-%m')
    return (d.replace(day=28) + timedelta(days=4)).strftime('%Y-%m')


def update(previous: Path, weights_file: Path, last: str, output: Path, get_month=download, seed_file=None):
    manifest, countries = load_release(previous)
    if seed_file and seed_file != previous:
        seed, seed_countries = load_release(seed_file)
        if seed['lastComplete'] >= manifest['lastComplete']:
            manifest, countries = seed, seed_countries
        elif seed['countries'] != manifest['countries'] or any(
            row[measure] != countries[cc][measure][:len(row[measure])]
            for cc, row in seed_countries.items() for measure in ('total', 'snow')
        ):
            raise ValueError('Rebuild the seed through the latest published month before replacing the historical baseline')
    weights_hash = sha(weights_file.read_bytes())
    if manifest.get('weightsSha256') != weights_hash:
        raise ValueError('The previous release used different country weights')
    start = following(manifest['lastComplete'])
    if start > last:
        print(f"ERA5 release already covers {manifest['lastComplete']}")
        return
    with np.load(weights_file, allow_pickle=False) as weights, tempfile.TemporaryDirectory() as work:
        codes = weights['countries'].tolist()
        if codes != manifest['countries']:
            raise ValueError('ERA5 weights and release list different countries')
        if not np.allclose(np.add.reduceat(weights['weights'], weights['offsets'][:-1]), 1):
            raise ValueError('Country weights do not sum to one')
        month = start
        while month <= last:
            field = Path(work) / f'era5-monthly-{month}.nc'
            get_month(month, field)
            total, snow, version = aggregate(field, month, weights)
            manifest.setdefault('monthVersions', {})[month] = version
            manifest['downloads'][field.name] = sha(field.read_bytes())
            for i, cc in enumerate(codes):
                countries[cc]['total'].append(total[i])
                countries[cc]['snow'].append(snow[i])
            field.unlink()
            print(f'Validated ERA5 {month} for {len(codes)} countries', flush=True)
            month = following(month)

    release = f"era5-precip-{manifest['first']}-{last}"
    records = {cc: encoded({**row, 'release': release, 'lastComplete': last}) for cc, row in countries.items()}
    manifest.update(release=release, lastComplete=last, builtAt=datetime.now(timezone.utc).isoformat(timespec='seconds'),
                    weightsSha256=weights_hash, files=[{'path': f'countries/{cc.lower()}.json', 'sha256': sha(text.encode())}
                                                       for cc, text in sorted(records.items())])
    payload = {'manifest': encoded(manifest), 'countries': records}
    temporary = output.with_suffix('.tmp')
    temporary.write_bytes(gzip.compress(encoded(payload).encode(), mtime=0))
    load_release(temporary)
    temporary.replace(output)
    print(f'Wrote validated {release}', flush=True)


def main():
    prior_month = (datetime.now(timezone.utc).replace(day=1) - timedelta(days=1)).strftime('%Y-%m')
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('previous', type=Path)
    cli.add_argument('weights', type=Path)
    cli.add_argument('output', type=Path)
    cli.add_argument('--seed', type=Path, help='Local seed to use after a historical rebuild')
    cli.add_argument('--last', default=prior_month, help='Last month to fetch, YYYY-MM (defaults to previous UTC month)')
    args = cli.parse_args()
    if datetime.strptime(args.last, '%Y-%m').strftime('%Y-%m') != args.last or args.last > prior_month:
        cli.error('--last must name a complete month as YYYY-MM')
    update(args.previous, args.weights, args.last, args.output, seed_file=args.seed)


if __name__ == '__main__':
    main()
