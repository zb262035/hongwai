"""Collect only P0 video counters. Counters do not constitute display acceptance."""
import argparse
from collections import deque
import json
import os
from pathlib import Path
import re

FIELDS = ('packets', 'workers_started', 'workers_active', 'decoded_batches',
          'texture_uploads_accepted', 'rgba_notifications_attempted')
CUMULATIVE = tuple(field for field in FIELDS if field != 'workers_active')
PATTERN = re.compile(r'HONGWAI_P0_VIDEO ' + r'\s+'.join(
    field + r'=(?P<' + field + r'>\d{1,20})\b' for field in FIELDS))


def summarize(lines):
    samples = deque(maxlen=600)
    resets = 0
    for line in lines:
        match = PATTERN.search(line)
        if not match:
            continue
        sample = {field: int(match[field]) for field in FIELDS}
        if any(value > 2**64 - 1 for value in sample.values()):
            continue
        if samples and any(sample[key] < samples[-1][key] for key in CUMULATIVE):
            samples.clear()
            resets += 1
        samples.append(sample)
    result = {'sample_count': len(samples), 'counter_resets': resets,
              'has_decode_evidence': bool(samples and samples[-1]['decoded_batches']),
              'acceptance_assessed': False,
              'scope': 'Latest counter run only. Not proof of connection count, visible TV frames, fps or latency.'}
    if samples:
        result['first'] = samples[0]
        result['last'] = samples[-1]
        result['deltas'] = {key: samples[-1][key] - samples[0][key] for key in CUMULATIVE}
        result['workers_active_peak'] = max(sample['workers_active'] for sample in samples)
    return result


def read_lines(paths):
    for path in paths:
        with path.open(encoding='utf-8-sig', errors='replace') as stream:
            yield from stream


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log-file', type=Path, action='append')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    logs = args.log_file
    if logs is None:
        directory = Path(os.environ['APPDATA']) / 'HongwaiP0/log'
        logs = sorted(directory.rglob('*.log'), key=lambda path: path.stat().st_mtime)
    result = summarize(read_lines(logs))
    result['log_file_count'] = len(logs)
    if args.output:
        output = args.output.resolve()
        allowed = (Path(__file__).resolve().parents[1], Path('C:/hongwai-next-tools'))
        if not any(output.is_relative_to(root) for root in allowed):
            parser.error('Output must stay inside the isolated project/tools directories')
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2), encoding='utf-8')
    print(json.dumps(result, indent=2))
    return 0 if result['has_decode_evidence'] else 2


if __name__ == '__main__':
    raise SystemExit(main())
