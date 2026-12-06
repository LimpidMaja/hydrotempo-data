import gzip
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import xarray as xr

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from precip_monthly import aggregate, encoded, load_release, sha, update


class MonthlyPrecipitationTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.weights = self.root / 'weights.npz'
        self.grid = self.root / 'leap-month.nc'
        self.seed = self.root / 'seed.json.gz'
        np.savez(self.weights, countries=['AA', 'BB'], latitude=[0, .25], longitude=[0, .25],
                 indices=[0, 1, 2, 3], offsets=[0, 2, 4], weights=[.25, .75, .5, .5])
        xr.Dataset({
            'tp': (('valid_time', 'latitude', 'longitude'), np.array([[[1, 5], [2, 6]]]) / 1000),
            'sf': (('valid_time', 'latitude', 'longitude'), np.array([[[0, 2], [0, 2]]]) / 1000),
        }, coords={'valid_time': [np.datetime64('2020-02-01')], 'expver': ('valid_time', ['0005']), 'latitude': [0, .25], 'longitude': [0, .25]}).to_netcdf(self.grid, engine='h5netcdf')
        release = 'era5-precip-2020-2020-01'
        records = {cc: encoded({'cc': cc, 'release': release, 'first': 2020, 'lastComplete': '2020-01',
                                'total': [10], 'snow': [5]}) for cc in ['AA', 'BB']}
        manifest = {'release': release, 'first': 2020, 'lastComplete': '2020-01', 'countries': ['AA', 'BB'],
                    'downloads': {}, 'weightsSha256': sha(self.weights.read_bytes()), 'files': [{'path': f'countries/{cc.lower()}.json', 'sha256': sha(text.encode())}
                                             for cc, text in records.items()]}
        self.seed.write_bytes(gzip.compress(encoded({'manifest': encoded(manifest), 'countries': records}).encode()))

    def test_leap_month_and_append_preserve_existing_months(self):
        output = self.root / 'updated.json.gz'
        update(self.seed, self.weights, '2020-02', output, lambda month, target: target.write_bytes(self.grid.read_bytes()))
        manifest, records = load_release(output)
        self.assertEqual(manifest['lastComplete'], '2020-02')
        self.assertEqual(manifest['monthVersions']['2020-02'], '0005')
        self.assertEqual(records['AA']['total'], [10, 4 * 29 * 10])
        self.assertEqual(records['AA']['snow'], [5, 435])
        self.assertEqual(records['BB']['total'], [10, 4 * 29 * 10])
        self.assertEqual(records['BB']['snow'], [5, 290])
        self.assertEqual(manifest['downloads']['era5-monthly-2020-02.nc'], sha(self.grid.read_bytes()))

    def test_new_seed_at_the_same_month_replaces_the_old_baseline(self):
        manifest, records = load_release(self.seed)
        records['AA']['total'][0] = 12
        revised = {cc: encoded(record) for cc, record in records.items()}
        manifest['files'] = [{'path': f'countries/{cc.lower()}.json', 'sha256': sha(text.encode())}
                             for cc, text in revised.items()]
        new_seed = self.root / 'revised.json.gz'
        new_seed.write_bytes(gzip.compress(encoded({'manifest': encoded(manifest), 'countries': revised}).encode()))
        output = self.root / 'updated.json.gz'
        update(self.seed, self.weights, '2020-02', output, lambda month, target: target.write_bytes(self.grid.read_bytes()), seed_file=new_seed)
        _, records = load_release(output)
        self.assertEqual(records['AA']['total'][0], 12)

    def test_wrong_month_blocks_publication(self):
        with np.load(self.weights) as weights, self.assertRaisesRegex(ValueError, 'Unexpected valid month'):
            aggregate(self.grid, '2020-03', weights)


if __name__ == '__main__':
    unittest.main()
