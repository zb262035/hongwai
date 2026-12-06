"""Offline evidence replay; synthetic runs never satisfy the real microphone gate.

Latency is measured from the first clip start of a labeled target turn until its
first correct confirmation (including processing delay). Misses count turns with
no correct confirmed identity before that turn ends. Percentiles use linear
interpolation; missing all expected confirmations produces infinite latency.
Bindings are a username -> source_id (or binding dict) mapping.
"""
import argparse
import json
import math
from pathlib import Path
import sys

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.control.speaker_tracker import IdentityEvidence, SpeakerTracker


def _percentile(values, fraction):
    if not values:
        return 0.0
    values = sorted(values)
    index = (len(values) - 1) * fraction
    low = math.floor(index)
    high = math.ceil(index)
    return values[low] + (values[high] - values[low]) * (index - low)


def evaluate_dataset(records, bindings, tracker_kwargs=None) -> dict:
    records = list(records)
    enabled = {user for user, binding in bindings.items()
               if binding and (not isinstance(binding, dict) or binding.get('enabled', True))}
    now = [0.0]
    kwargs = {'max_evidence_age_s': 5.0, **(tracker_kwargs or {})}
    kwargs['clock'] = lambda: now[0]
    tracker = SpeakerTracker(**kwargs)
    switches = wrong = non_target_switches = target = turns = missed = 0
    latencies = []
    previous_truth = None
    turn_start = None
    turn_confirmed = False
    kinds = set()
    for record in records:
        kind = record.get('corpus_kind', 'synthetic')
        if kind not in ('real', 'synthetic'):
            raise ValueError('corpus_kind must be real or synthetic')
        kinds.add(kind)
        truth = record.get('ground_truth_speaker')
        truth = truth if truth in enabled else None
        if truth != previous_truth:
            if previous_truth is not None and not turn_confirmed:
                missed += 1
            if truth is not None:
                turns += 1
                turn_start = record['started_at']
            turn_confirmed = False
        previous_truth = truth
        target += int(truth is not None)
        now[0] = max(now[0], record['ended_at'] + record.get('processing_delay_s', 0.0))
        evidence = IdentityEvidence(**{key: record[key] for key in
            ('audio_id', 'started_at', 'ended_at', 'candidate_user', 'top1_score')},
            top2_score=record.get('top2_score', 0.0), margin=record.get('margin'),
            source=record.get('source', 'voiceprint'))
        decision = tracker.ingest(evidence)
        if decision.switched:
            switches += 1
            wrong += int(truth is None or decision.current_speaker != truth)
            non_target_switches += int(truth is None)
        if truth is not None and decision.current_speaker == truth and not turn_confirmed:
            turn_confirmed = True
            latencies.append(max(0.0, (now[0] - turn_start) * 1000.0))
    if previous_truth is not None and not turn_confirmed:
        missed += 1
    identity_error = wrong / switches if switches else 0.0
    p95 = _percentile(latencies, .95) if latencies or not turns else float('inf')
    miss_rate = missed / turns if turns else 0.0
    passed = (identity_error <= .005 and non_target_switches == 0 and p95 <= 2000.0
              and miss_rate <= .05 and (turns == 0 or switches > 0))
    corpus = next(iter(kinds)) if len(kinds) == 1 else ('mixed' if kinds else 'synthetic')
    reasons = [reason for condition, reason in (
        (corpus == 'real', 'corpus_not_real'), (len(records) >= 500, 'total_clips_below_500'),
        (target >= 100, 'target_clips_below_100'), (len(records) - target >= 50, 'non_target_clips_below_50'),
        (turns >= 10, 'turns_below_10'), (switches >= 10, 'switches_below_10'),
        (miss_rate <= .05, 'miss_rate_exceeded')) if not condition]
    return {'insufficient_evidence_reasons': reasons, 'total_clips': len(records), 'target_clips': target,
            'non_target_clips': len(records) - target, 'switches_total': switches,
            'identity_error_rate': identity_error, 'false_switch_rate': wrong / len(records) if records else 0.0,
            'non_target_switches': non_target_switches, 'miss_rate': missed / turns if turns else 0.0,
            'switch_latency_p50_ms': _percentile(latencies, .5) if latencies or not turns else float('inf'),
            'switch_latency_p95_ms': p95, 'thresholds_passed': passed,
            'corpus_kind': corpus,
            'field_gate_satisfied': bool(passed and not reasons)}


def generate_synthetic(count):
    """Deterministic turns with noise, impostors and sub-threshold dips."""
    records = []
    for index in range(count):
        offset = index % 20
        speaker = 'alice' if (index // 20) % 2 == 0 else 'bob'
        noise = offset >= 17
        dip = offset == 10
        records.append({'audio_id': f'synthetic-{index}', 'started_at': index * .6,
                        'ended_at': index * .6 + .4, 'ground_truth_speaker': None if noise else speaker,
                        'candidate_user': 'impostor' if noise else speaker,
                        'top1_score': .2 if noise or dip else .9, 'top2_score': .15 if noise or dip else .2,
                        'corpus_kind': 'synthetic', 'processing_delay_s': .05})
    return records


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--input', type=Path)
    source.add_argument('--generate-synthetic', type=int, metavar='N')
    parser.add_argument('--bindings', type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.generate_synthetic is not None:
        if args.generate_synthetic < 1:
            parser.error('N must be positive')
        records = generate_synthetic(args.generate_synthetic)
    else:
        if args.bindings is None:
            parser.error('--bindings required with --input')
        with args.input.open(encoding='utf-8-sig') as stream:
            records = [json.loads(line) for line in stream if line.strip()]
    bindings = json.loads(args.bindings.read_text(encoding='utf-8-sig')) if args.bindings else {'alice': 'video-a', 'bob': 'video-b'}
    report = evaluate_dataset(records, bindings)
    result = json.dumps(report, indent=2)
    if args.output:
        args.output.write_text(result + '\n', encoding='utf-8')
    print(result)
    return report


if __name__ == '__main__':
    main()
