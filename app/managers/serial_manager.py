"""Serial port management for IR transmitter."""
import logging
import threading
import time

import serial
import serial.tools.list_ports

from app.config import SERIAL_BAUD_RATE, SERIAL_WRITE_TIMEOUT_S

logger = logging.getLogger(__name__)

# Known USB-Serial chip VID:PID pairs used in IR transmitters
_IR_USB_IDS = {
    (0x1A86, 0x7523),  # CH340 (most common)
    (0x1A86, 0x5523),  # CH341
    (0x10C4, 0xEA60),  # CP210x
    (0x0403, 0x6001),  # FT232
    (0x067B, 0x2303),  # PL2303
}


class SerialManager:
    def __init__(self):
        self.current_port = None
        self.serial_conn = None
        self._lock = threading.Lock()

    def list_ports(self, ir_only=False):
        """List COM ports. If ir_only, return only USB-Serial devices likely to be IR transmitters."""
        ports = serial.tools.list_ports.comports()
        if ir_only:
            filtered = [p for p in ports
                        if (p.vid, p.pid) in _IR_USB_IDS
                        or (p.hwid and p.hwid.startswith('USB'))]
            return [p.device for p in filtered]
        return [p.device for p in ports]

    def list_ports_detailed(self):
        """List all ports with details for UI display."""
        ports = serial.tools.list_ports.comports()
        result = []
        for p in ports:
            result.append({
                "device": p.device,
                "description": p.description,
                "hwid": p.hwid,
                "manufacturer": p.manufacturer,
                "vid": hex(p.vid) if p.vid else None,
                "pid": hex(p.pid) if p.pid else None,
                "is_usb": p.vid is not None,
            })
        return result

    def bind(self, port_name):
        with self._lock:
            if self.serial_conn and self.serial_conn.is_open:
                self._unbind_internal()
            try:
                self.serial_conn = serial.Serial(port_name, SERIAL_BAUD_RATE, timeout=1,
                                                 write_timeout=SERIAL_WRITE_TIMEOUT_S)
                self.current_port = port_name
                logger.info(f"Bound to {port_name}")
                return True, f"Successfully bound to {port_name}"
            except Exception as e:
                logger.error(f"Failed to bind {port_name}: {e}")
                return False, str(e)

    def _unbind_internal(self):
        if self.serial_conn:
            try:
                self.serial_conn.close()
            except Exception as e:
                # L6: 拔设备瞬间 close 抛异常, 仍要清引用否则端口永远无法恢复
                logger.warning(f"Serial close error (ignored): {e}")
            finally:
                self.serial_conn = None
            port = self.current_port
            self.current_port = None
            logger.info(f"Unbound from {port}")
            return True, "Unbound successfully"
        return True, "No port bound"

    def unbind(self):
        with self._lock:
            return self._unbind_internal()

    def send_hex(self, hex_string):
        with self._lock:
            if not self.serial_conn or not self.serial_conn.is_open:
                logger.warning("[SerialManager] Port not open, cannot send data")
                return False, "Port not open"
            try:
                # Normalize: strip whitespace and optional 0x/0X prefix
                cleaned = hex_string.replace(" ", "").replace("0x", "").replace("0X", "")
                if not cleaned:
                    return False, "Empty hex data"
                # Hard cap to avoid runaway writes — IR protocols are <256 bytes
                if len(cleaned) > 2048:
                    return False, f"Hex data too large: {len(cleaned)} chars (max 2048)"
                data = bytes.fromhex(cleaned)
                logger.info(f"[SerialManager] Sending IR data:")
                logger.info(f"  Port: {self.current_port}")
                logger.info(f"  Data length: {len(data)} bytes")
                t0 = time.perf_counter()
                bytes_written = self.serial_conn.write(data)
                if bytes_written != len(data):
                    raise IOError(f"Incomplete serial write: {bytes_written}/{len(data)} bytes; "
                                  "delivery unknown, not retried")
                write_ms = (time.perf_counter() - t0) * 1000
                # write 返回 = 字节已交给驱动; 波特率线路传输另计, 设备收满才发红外
                wire_ms = len(data) * 10 / SERIAL_BAUD_RATE * 1000
                logger.info(f"[SerialManager] Sent {bytes_written} bytes successfully "
                            f"(write {write_ms:.1f}ms, 线上传输约 {wire_ms:.0f}ms @ {SERIAL_BAUD_RATE})")
                return True, f"Sent {bytes_written} bytes via {self.current_port}"
            except ValueError as e:
                logger.error(f"[SerialManager] Invalid hex format: {e}")
                return False, f"Invalid hex format: {e}"
            except Exception as e:
                logger.error(f"[SerialManager] Send failed: {e}")
                if self.serial_conn:
                    try:
                        self.serial_conn.close()
                    except Exception:
                        pass
                    self.serial_conn = None
                    self.current_port = None
                return False, str(e)

    def get_status(self):
        with self._lock:
            return {
                "is_bound": self.serial_conn is not None and self.serial_conn.is_open,
                "current_port": self.current_port
            }
