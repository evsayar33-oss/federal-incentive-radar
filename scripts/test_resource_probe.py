import tempfile
from pathlib import Path
import unittest

import resource_probe


class ResourceProbeTests(unittest.TestCase):
    def test_process_snapshot_selects_largest_rss_and_skips_invalid_entries(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc_root = Path(temporary)
            (proc_root / '101').mkdir()
            (proc_root / '101' / 'status').write_text('Name:\tworker\nVmRSS:\t512 kB\n')
            (proc_root / '202').mkdir()
            (proc_root / '202' / 'status').write_text('Name:\tengine\nVmRSS:\t2048 kB\n')
            (proc_root / '303').mkdir()
            (proc_root / '303' / 'status').write_text('Name:\tbroken\n')

            self.assertEqual(
                resource_probe.process_snapshot(proc_root),
                {'rss_bytes': 2048 * 1024, 'name': 'engine', 'pid': 202},
            )

    def test_accumulate_retains_peak_process_rss_and_existing_minima(self):
        previous = {
            'samples': 1,
            'memory_total': 4096,
            'disk_total': 8192,
            'min_memory_available': 2048,
            'min_disk_free': 4096,
            'max_sampled_process': {'rss_bytes': 3072, 'name': 'worker', 'pid': 10},
        }
        current = {
            'memory_total': 4096,
            'memory_available': 1024,
            'disk_total': 8192,
            'disk_free': 2048,
            'sampled_process': {'rss_bytes': 2048, 'name': 'worker', 'pid': 11},
        }

        result = resource_probe.accumulate(previous, current)

        self.assertEqual(result['samples'], 2)
        self.assertEqual(result['min_memory_available'], 1024)
        self.assertEqual(result['min_disk_free'], 2048)
        self.assertEqual(result['max_sampled_process'], previous['max_sampled_process'])

    def test_accumulate_records_process_peak_when_no_prior_sample_exists(self):
        current = {
            'memory_total': 4096,
            'memory_available': 2048,
            'disk_total': 8192,
            'disk_free': 4096,
            'sampled_process': {'rss_bytes': 1024, 'name': 'worker', 'pid': 10},
        }

        self.assertEqual(
            resource_probe.accumulate({}, current)['max_sampled_process'],
            current['sampled_process'],
        )

    def test_process_snapshot_returns_none_when_no_rss_is_readable(self):
        with tempfile.TemporaryDirectory() as temporary:
            proc_root = Path(temporary)
            (proc_root / '101').mkdir()
            (proc_root / '101' / 'status').write_text('Name:\tworker\n')

            self.assertIsNone(resource_probe.process_snapshot(proc_root))


if __name__ == '__main__':
    unittest.main()
