"""HTML 演示桥管理器：通过 WebSocket 精确控制 HTML 演示文稿（页+动画步）。

架构: 演示页内嵌 ppt-bridge.js → 连服务端 /ws/ppt_bridge →
本管理器持有连接, 向演示页下发 goto/next/prev 指令, 接收状态回报。
演示页在线时 ListenManager 的 PPT 动作路由到这里；离线自动回退 COM 模式。

线程模型: 命令来自识别管线的 executor 线程 → 用 run_coroutine_threadsafe
调度到事件循环发送; 连接建立时记录 loop。
"""
import asyncio
import logging
import threading
import time

logger = logging.getLogger(__name__)


class HtmlPptManager:
    def __init__(self):
        self._lock = threading.Lock()
        self._ws = None            # 当前演示页 WebSocket
        self._loop = None          # 事件循环引用(连接建立时捕获)
        # 演示页最近一次上报的状态
        self._page = None
        self._step = None
        self._total = None
        self._last_seen = 0.0      # 最近收到状态/心跳的时间

    # --- 连接生命周期 (由 /ws/ppt_bridge 处理器调用, 事件循环内) ---

    def attach(self, ws):
        loop = asyncio.get_running_loop()
        with self._lock:
            self._ws = ws
            self._loop = loop
        logger.info("HTML presentation bridge connected")

    def detach(self, ws):
        with self._lock:
            if self._ws is ws:
                self._ws = None
                self._loop = None
                self._page = self._step = self._total = None
                logger.info("HTML presentation bridge disconnected")

    def on_status(self, msg: dict):
        """演示页状态回报 {page, step, total_pages}。"""
        with self._lock:
            self._page = msg.get("page")
            self._step = msg.get("step", 0)
            self._total = msg.get("total_pages")
            self._last_seen = time.time()

    # --- 状态查询 ---

    @property
    def connected(self) -> bool:
        with self._lock:
            return self._ws is not None

    def get_status(self) -> dict:
        with self._lock:
            return {
                "connected": self._ws is not None,
                "page": self._page,
                "step": self._step,
                "total_pages": self._total,
                "last_seen": round(self._last_seen, 1) if self._last_seen else None,
            }

    # --- 命令下发 ---

    def _send(self, payload: dict) -> tuple:
        """线程安全发送: 管线线程用 run_coroutine_threadsafe; 已在事件循环则直接发。
        超时 0.3s: 局域网内 send_json 正常 <10ms; 跳页是 best-effort,
        不让演示页卡顿把识别/采集线程挂住 3s。"""
        with self._lock:
            ws, loop = self._ws, self._loop
        if ws is None:
            return False, "HTML 演示未连接（演示页需嵌入 ppt-bridge.js 并保持打开）"
        try:
            fut = asyncio.run_coroutine_threadsafe(
                ws.send_json(payload), loop)
            fut.result(timeout=0.3)
            return True, "ok"
        except Exception as e:
            logger.warning(f"bridge send failed: {e}")
            return False, f"发送失败: {e}"

    def goto_state(self, page, click=0):
        try:
            page, click = int(page), int(click or 0)
        except (TypeError, ValueError):
            return False, f"Invalid target: page={page}, click={click}"
        if page < 1:
            return False, "page must be >= 1"
        ok, msg = self._send({"action": "goto", "page": page, "click": click})
        if ok:
            return True, f"已发送: 第{page}页第{click}步"
        return False, msg

    def next_step(self):
        ok, msg = self._send({"action": "next"})
        return (ok, "已前进一步") if ok else (False, msg)

    def prev_step(self):
        ok, msg = self._send({"action": "prev"})
        return (ok, "已后退一步") if ok else (False, msg)
