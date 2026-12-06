# -*- coding: utf-8 -*-
"""交互式测试: 红外发射器是否支持高于 9600 的波特率。

流程: 先在当前固件波特率(默认 9600)发一次做对照——确认测试环境正常;
再逐个测试更高的波特率, 每次发送后由你观察红外发射管/受控电器是否动作,
按 y/n 记录, 最后汇总出可用的最高波特率。

用法:
    conda activate hongwai
    python scripts/test_baud.py                       # COM3, 测 9600 115200 57600 19200
    python scripts/test_baud.py COM4                  # 指定串口
    python scripts/test_baud.py COM3 115200 19200     # 指定串口和波特率
    python scripts/test_baud.py --hex=AABBCC...       # 手动指定红外码(默认取库里第一条)

注意:
    1. 测试前先停掉主服务(python -m app.main), 否则串口被占用打不开。
    2. 发送是真实红外: 受控电器(幕布/投影/电视等)可能真的动作, 请瞄准后再发。
    3. 波特率不匹配时设备收到的是乱码, 正常固件会忽略; 若设备行为异常, 拔插 USB 即可恢复。
"""
import argparse
import sqlite3
import sys
import time
from pathlib import Path

import serial

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DB_PATH = PROJECT_ROOT / 'data' / 'data.db'

# 兼容 send_hex 的清洗规则
def clean_hex(raw: str) -> bytes:
    cleaned = raw.replace(' ', '').replace('0x', '').replace('0X', '')
    if not cleaned or not all(c in '0123456789abcdefABCDEF' for c in cleaned) or len(cleaned) % 2:
        raise ValueError(f'无效红外码: {raw[:64]}...')
    return bytes.fromhex(cleaned)


def load_code_from_db() -> tuple[str, bytes]:
    """取库里第一条绑定做测试码(通常就是日常用的那条, 观察最直观)。"""
    conn = sqlite3.connect(f'file:{DB_PATH}?mode=ro', uri=True)
    try:
        row = conn.execute(
            'SELECT username, prompt, ir_code FROM ir_codes ORDER BY rowid LIMIT 1').fetchone()
    finally:
        conn.close()
    if not row:
        print(f'库里没有红外码({DB_PATH}), 用 --hex=... 手动指定');  sys.exit(1)
    user, prompt, raw = row
    return f'[{user}] {prompt}', clean_hex(raw)


def ask_fire(port_name: str, baud: int, data: bytes) -> str | None:
    """按指定波特率发送一次, 返回设备应答字节(可能有 ACK)或 None。"""
    try:
        s = serial.Serial(port_name, baud, timeout=0.3)
    except serial.SerialException as e:
        print(f'  ✗ 打不开 {port_name}@{baud}: {e}')
        print('    (主服务在运行会占用串口——先停掉 python -m app.main 再测)')
        return 'PORT_ERROR'
    try:
        s.setDTR(False); s.setRTS(False)
        time.sleep(0.05)
        s.reset_input_buffer()
        t0 = time.perf_counter()
        s.write(data)
        # 线上传输耗时(仅供参考): bytes*10/baud
        wire_ms = len(data) * 10 / baud * 1000
        print(f'  已发送 {len(data)} 字节 (线上耗时约 {wire_ms:.0f}ms), 监听设备应答...')
        time.sleep(max(0.35, wire_ms / 1000 + 0.2))   # 等线上发完 + 设备可能的 ACK
        ack = s.read(256)
        return ack or None
    finally:
        s.close()


def main():
    ap = argparse.ArgumentParser(description='测试红外发射器支持的最高波特率')
    ap.add_argument('port', nargs='?', default='COM3', help='串口号 (默认 COM3)')
    ap.add_argument('rates', nargs='*', default=[9600, 115200, 57600, 19200],
                    type=int, help='要测试的波特率列表 (默认 9600 115200 57600 19200)')
    ap.add_argument('--hex', help='手动指定红外码 hex (默认取 data.db 第一条)')
    args = ap.parse_args()

    if args.hex:
        label, data = '手动指定', clean_hex(args.hex)
    else:
        label, data = load_code_from_db()

    print(f'测试码: {label} ({len(data)} 字节)')
    print(f'串口: {args.port}   波特率序列: {args.rates}')
    print('=' * 60)

    results: dict[int, bool] = {}
    for i, baud in enumerate(args.rates):
        role = '对照(已知可用)' if i == 0 else '测试'
        print(f'\n[{i + 1}/{len(args.rates)}] {baud} 波特率 ({role})')
        input(f'  瞄准好后按回车发射, 或 Ctrl+C 退出... ')
        ack = ask_fire(args.port, baud, data)
        if ack == 'PORT_ERROR':
            results[baud] = False
            continue
        if ack:
            print(f'  设备应答: {ack.hex(" ")}')
        fired = input('  红外有发射吗? (设备灯闪/电器动作) [y/N]: ').strip().lower()
        results[baud] = (fired == 'y')

    print('\n' + '=' * 60)
    print('结果汇总:')
    worked = sorted([b for b, ok in results.items() if ok], reverse=True)
    for baud in args.rates:
        mark = '✓ 有发射' if results[baud] else '✗ 无发射'
        print(f'  {baud:>7d}: {mark}')

    if not worked:
        print('\n没有任何波特率发射成功——请先确认 9600 对照组为何失败(串口占用/码不对/设备断电)。')
    elif worked[0] == args.rates[0]:
        print(f'\n只有 {worked[0]} 可用: 设备固件锁死该波特率, 保持 SERIAL_BAUD_RATE=9600 不变。')
    else:
        best = worked[0]
        gain = 9600 / best
        print(f'\n✅ 最高可用波特率: {best} (线上传输提速约 {gain:.1f} 倍)')
        print(f'   落地: app/config.py 里 SERIAL_BAUD_RATE 改为 {best}, 重启服务即可。')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\n已中止。')
