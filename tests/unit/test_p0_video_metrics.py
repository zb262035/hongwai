import unittest
from scripts.p0_collect_video_metrics import summarize


def sample(packets, workers, active, decoded, uploads):
    return (f'HONGWAI_P0_VIDEO packets={packets} workers_started={workers} '
            f'workers_active={active} decoded_batches={decoded} '
            f'texture_uploads_accepted={uploads} rgba_notifications_attempted=0')


class VideoCounterTests(unittest.TestCase):
    def test_packets_without_decoding_are_not_video_evidence(self):
        result = summarize(['unrelated log', sample(50, 1, 1, 0, 0)])
        self.assertFalse(result['has_decode_evidence'])
        self.assertFalse(result['acceptance_assessed'])

    def test_worker_shutdown_does_not_reset_cumulative_run(self):
        result = summarize([sample(10, 1, 1, 8, 14), sample(20, 1, 0, 18, 34)])
        self.assertEqual(result['counter_resets'], 0)
        self.assertEqual(result['deltas']['decoded_batches'], 10)
        self.assertEqual(result['deltas']['texture_uploads_accepted'], 20)
        self.assertEqual(result['workers_active_peak'], 1)

    def test_process_counter_reset_keeps_newest_run_separate(self):
        result = summarize([sample(100, 2, 2, 90, 180), sample(3, 1, 1, 2, 2)])
        self.assertEqual(result['counter_resets'], 1)
        self.assertEqual(result['sample_count'], 1)
        self.assertEqual(result['last']['decoded_batches'], 2)
        self.assertEqual(result['deltas']['decoded_batches'], 0)
