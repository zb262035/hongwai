"""Isolated FFmpeg encoder and SRT acceptance probe; never prints child stderr."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
FF = str(ROOT / 'dist/cast-tools/ffmpeg.exe')


def arguments(encoder, simulated=False, seconds=2):
    pixel = 'yuv420p' if encoder == 'libx264' else 'nv12'
    args = [FF, '-hide_banner', '-loglevel', 'error', '-nostats', '-progress', 'pipe:1', '-abort_on', 'empty_output',
            '-re', '-f', 'lavfi', '-i', 'testsrc2=size=1920x1080:rate=60']
    if simulated:
        args += ['-filter_complex', f'format=bgra,scale=out_color_matrix=bt709:out_range=tv,format={pixel}']
    args += ['-an', '-c:v', encoder, '-color_range', 'tv', '-colorspace', 'bt709', '-color_primaries', 'bt709',
             '-color_trc', 'bt709', '-g', '30', '-bf', '0', '-b:v', '12M', '-maxrate', '12M', '-bufsize', '400k']
    args += ['-preset', 'ultrafast', '-tune', 'zerolatency', '-threads', '3'] if encoder == 'libx264' else ['-scenario', 'video_conference']
    args += ['-t', str(seconds)]
    if not simulated:
        args += ['-pix_fmt', pixel]
    return args + ['-fps_mode', 'cfr', '-r', '60', '-muxdelay', '0', '-muxpreload', '0', '-flush_packets', '1', '-f', 'mpegts']


def main():
    result = {'ffmpeg_version': subprocess.run([FF, '-version'], capture_output=True, text=True).stdout.splitlines()[0], 'encoders': []}
    for encoder in ['libx264', 'h264_mf']:
        for simulated in [False, True]:
            args = arguments(encoder, simulated) + ['-y', os.devnull]
            run = subprocess.run(args, capture_output=True, timeout=40)
            result['encoders'].append({'encoder': encoder, 'simulated_bgra': simulated, 'exit_code': run.returncode})
    # Check all ports before starting our own process; no existing process is touched.
    for port, kind in [(35990, socket.SOCK_STREAM), (35991, socket.SOCK_STREAM)] + [(p, socket.SOCK_DGRAM) for p in range(23118, 23122)]:
        with socket.socket(socket.AF_INET, kind) as probe:
            probe.bind(('127.0.0.1', port))
    env = os.environ.copy()
    for role in ['OPERATOR', 'SUPERVISOR', 'RECOGNITION', 'BRIDGE']:
        env[f'HONGWAI_{role}_TOKEN'] = secrets.token_hex(32)
    exe = ROOT / 'director-runtime/target-cast-validation/release/hongwai-director.exe'
    director = subprocess.Popen([str(exe), '--bind', '127.0.0.1:35990', '--deck-bind', '127.0.0.1:35991',
        '--cast-listen', '127.0.0.1:23118', '--output-windows', 'off', '--com-mode', 'disabled',
        '--receiver-backend', 'mock', '--state-dir', str(ROOT / 'data/cast-validation'),
        '--deck-root', str(ROOT / 'data/cast-validation/decks'), '--exit-on-stdin-eof'],
        cwd=ROOT, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sender = None
    def get(path):
        request = urllib.request.Request('http://127.0.0.1:35990' + path, headers={'Authorization': 'Bearer ' + env['HONGWAI_OPERATOR_TOKEN']})
        with urllib.request.urlopen(request, timeout=2) as response:
            return json.load(response)
    try:
        for _ in range(60):
            try:
                get('/api/cast/status')
                break
            except Exception:
                time.sleep(.2)
        sender = subprocess.Popen(arguments('libx264', seconds=12) + ['srt://127.0.0.1:23118?mode=caller&transtype=live&latency=20000&connect_timeout=6000&timeout=5000000&pkt_size=1316'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(80):
            sources = get('/api/sources')
            entries = sources if isinstance(sources, list) else sources.get('sources', [])
            live = next((s for s in entries if s['source_id'] == 'win_1' and s['status'] == 'receiving' and s.get('last_frame_seq', 0) > 0), None)
            if live:
                result['srt'] = {k: live[k] for k in ['source_id', 'status', 'last_frame_seq']}
                break
            time.sleep(.2)
        result['sender_exit_code'] = sender.wait(timeout=30)
    finally:
        if sender and sender.poll() is None:
            sender.kill()
            sender.wait()
        director.stdin.close()
        director.stdin = None
        _, stderr = director.communicate(timeout=20)
        result['director_exit_code'] = director.returncode
        result['events'] = []
        for line in stderr.splitlines():
            try:
                event = json.loads(line)
                if event.get('event', '').startswith('cast_'):
                    result['events'].append(event)
            except ValueError:
                pass
        (ROOT / 'data/cast-validation-result.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
        print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
