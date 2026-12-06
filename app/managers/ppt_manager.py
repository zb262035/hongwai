"""PowerPoint binding and control management, backed by SQLite."""

import difflib
import logging
import os
from typing import Optional
import threading
import time

from app import storage
from app.managers.user_manager import is_safe_username
from app.config import PPT_FUZZY_MATCH_THRESHOLD, PPT_CACHE_TTL
from app.textnorm import normalize as _t_normalize, negation_before as _t_negation

logger = logging.getLogger(__name__)

# 兼容 MS PowerPoint 与 WPS 演示 (KWPP.Application): 按顺序探测,
# WPS 兼容层不一定接管 PowerPoint.Application 这个 ProgID
_PPT_PROG_IDS = ("PowerPoint.Application", "KWPP.Application", "wpp.Application")
# WPS 演示可能跑在集成外壳 wps.exe 或独立组件 wpp.exe 里
_PPT_PROCESS_NAMES = ("powerpnt.exe", "wps.exe", "wpp.exe")

# ProgID → 宿主进程名: Dispatch 附加前逐一校验, 防止 "WPS 文字开着但
# PowerPoint 没跑" 时 Dispatch("PowerPoint.Application") 拉起幽灵 POWERPNT.EXE
_PPT_PROG_PROCESSES = {
    "PowerPoint.Application": ("powerpnt.exe",),
    "KWPP.Application": ("wps.exe", "wpp.exe"),
    "wpp.Application": ("wpp.exe",),
}

_proc_check_lock = threading.Lock()
_proc_check_cache = {"ts": 0.0, "procs": set()}
_PROC_CHECK_TTL_S = 10.0  # tasklist 子进程开销大, 结果缓存 10s 供高频路径复用


def _office_process_running_uncached():
    return bool(_office_processes_uncached())


def _office_processes_cached():
    """当前在跑的 office 进程名集合 (10s TTL 缓存)。"""
    now = time.time()
    with _proc_check_lock:
        if now - _proc_check_cache["ts"] < _PROC_CHECK_TTL_S:
            return _proc_check_cache["procs"]
    procs = _office_processes_uncached()
    with _proc_check_lock:
        _proc_check_cache["ts"] = now
        _proc_check_cache["procs"] = procs
    return procs


def _office_process_running():
    """PowerPoint/WPS 进程是否已在运行 (Dispatch 附加前的保险, 绝不拉起新进程)。"""
    return bool(_office_processes_cached())


def _office_processes_uncached():
    found = set()
    try:
        import psutil
        for p in psutil.process_iter(attrs=["name"]):
            try:
                n = (p.info.get("name") or "").lower()
                if n in _PPT_PROCESS_NAMES:
                    found.add(n)
            except Exception:
                continue
        return found
    except ImportError:
        pass
    except Exception:
        return found
    try:
        import subprocess
        out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], capture_output=True,
                             text=True, timeout=5)
        low = (out.stdout or "").lower()
        found = {n for n in _PPT_PROCESS_NAMES if n in low}
    except Exception:
        pass
    return found


def canonical_deck_id(pres) -> tuple[Optional[str], bool]:
    """Use document paths, never application focus, as saved deck identity."""
    full_name = str(pres.FullName or "")
    name = str(pres.Name or "")
    if "\\" in full_name or "/" in full_name:
        return os.path.normcase(os.path.abspath(full_name)), True
    return f"unsaved:{name}", False


_binding_cache = {}
_binding_cache_lock = threading.Lock()


def invalidate_ppt_binding_cache(username=None):
    with _binding_cache_lock:
        if username is None:
            _binding_cache.clear()
        else:
            _binding_cache.pop(username, None)


def _get_cached_ppt_bindings(username):
    with _binding_cache_lock:
        cached = _binding_cache.get(username)
        if cached is None or time.monotonic() - cached[1] >= PPT_CACHE_TTL:
            cached = (storage.get_ppt_bindings(username), time.monotonic())
            _binding_cache[username] = cached
        return cached[0]


def match_ppt_prompt_from_storage(username: str, text: str):
    """Returns (prompt, page, click) or (None, None, None)."""
    bindings = _get_cached_ppt_bindings(username)
    if not bindings:
        return None, None, None

    text_n = _t_normalize(text)
    for b in bindings:
        prompt_n = _t_normalize(b['prompt'])
        if text_n == prompt_n:
            return b['prompt'], b['page'], b.get('click', 0)
        if prompt_n in text_n:
            idx = text_n.index(prompt_n)
            if idx > 0 and _t_negation(text_n[:idx]):
                continue
            return b['prompt'], b['page'], b.get('click', 0)
        ratio = difflib.SequenceMatcher(None, text_n, prompt_n).ratio()
        if ratio >= PPT_FUZZY_MATCH_THRESHOLD:
            return b['prompt'], b['page'], b.get('click', 0)
    return None, None, None


class PPTManager:
    def __init__(self, *, require_saved_or_bound=True, window_placement_hook=None):
        self._bound_deck_id = None
        self.require_saved_or_bound = require_saved_or_bound
        # MoveWindow-compatible hook: (hwnd, x, y, width, height, repaint).
        self._window_placement_hook = window_placement_hook
        self._command_deck_id = None
        self._com_cache = {}         # thread_id -> ppt COM 实例 (线程池常驻, 复用免重复 GetActiveObject)
        self._com_cache_lock = threading.Lock()
        self._last_cmd = {"page": 0, "ts": 0.0}  # 最近一次成功换页指令:
        # WPS 编辑视图的页码回报滞后于刚下达的 GotoSlide, 连按两次下一页时
        # 第二次会读到旧页码导致只 +1 —— 1.5s 内以最近指令页为准

    def _effective_page(self, read_page):
        """读到的当前页与 1.5s 内的换页指令冲突时, 以指令页为准。"""
        last = self._last_cmd
        if (last["page"] and read_page is not None
                and time.time() - last["ts"] <= 1.5 and last["page"] != read_page):
            return last["page"]
        return read_page

    def _note_cmd_page(self, page):
        if page:
            self._last_cmd = {"page": int(page), "ts": time.time()}

    def _get_cached_bindings(self, username):
        return _get_cached_ppt_bindings(username)

    def invalidate_cache(self, username=None):
        invalidate_ppt_binding_cache(username)

    def get_user_bindings(self, username):
        return storage.get_ppt_bindings(username)

    def get_all_bindings(self):
        return storage.get_all_ppt_bindings()

    def add_binding(self, username, prompt, page_number, click=0):
        if not is_safe_username(username):
            return False, "Invalid username"
        result = storage.add_ppt_binding(username, prompt, page_number, click)
        self.invalidate_cache(username)
        return result

    def delete_binding(self, username, prompt):
        result = storage.delete_ppt_binding(username, prompt)
        self.invalidate_cache(username)
        return result

    def match_ppt_prompt(self, username, text):
        return match_ppt_prompt_from_storage(username, text)

    def _get_ppt_instance(self, allow_launch=False):
        """Get a PowerPoint/WPS Presentation COM instance.

        allow_launch=False (状态查询等高频调用): 只探测已运行的实例，
        绝不 Dispatch 启动——否则每次轮询都会拉起永不退出的 POWERPNT.EXE/wps.exe。
        allow_launch=True (用户主动跳页): 允许 Dispatch 兜底，但若进程原本没在
        运行且启动后没有任何打开的演示文稿则立即 Quit，不留幽灵进程。

        探测顺序:
        ① ProgID ROT (GetActiveObject/GetObject): MS PowerPoint 正常路径;
        ② ROT 文档 moniker 兜底: WPS 集成外壳打开 pptx 时, ProgID ROT 里是
           Presentations=0 的空壳, 但文档本身有注册 —— 枚举拿到文档后经
           doc.Application 得到真正的宿主实例 (实测可见文稿/编辑页/放映窗口);
        ③ 进程已在运行时的 Dispatch 附加 (绝不主动拉起进程)。

        线程级缓存: 识别管线是固定线程池, 探测每次要几十毫秒; 缓存实例 +
        廉价探针(Name + Presentations.Count)校验, 失效自动重建。
        Presentations=0 的空壳一律不缓存不返回 (WPS 空壳会挡住真实例)。
        """
        try:
            import win32com.client
            import pythoncom
        except ImportError:
            logger.error("win32com not installed")
            return None, None
        try:
            pythoncom.CoInitialize()
        except Exception:
            pass
        tid = threading.get_ident()
        with self._com_cache_lock:
            cached = self._com_cache.get(tid)
        if cached is not None:
            try:
                _ = cached.Name  # 廉价健全性探针
                if cached.Presentations.Count > 0:
                    return cached, False
                # 实例还活着但文稿已关 (或 WPS 空壳): 丢弃缓存重新探测,
                # 可能文稿换到另一组件/另一程序里打开了
            except Exception:
                pass
            with self._com_cache_lock:
                self._com_cache.pop(tid, None)

        def _accept(ppt):
            """有文稿的实例才可用; Presentations=0 的空壳返回 None。"""
            try:
                if ppt.Presentations.Count > 0:
                    return ppt
            except Exception:
                return ppt  # 文稿数都探不到: 按可用处理
            return None

        def _keep(ppt):
            if ppt is not None:
                with self._com_cache_lock:
                    self._com_cache[tid] = ppt
                return ppt, False
            return None, None

        # ① ProgID ROT 探测 (不启动任何进程)。
        # 注: win32com 的 GetObject(Class=X) 与 GetActiveObject(X) 等价, 只探一轮。
        for prog_id in _PPT_PROG_IDS:
            try:
                got = _accept(win32com.client.GetActiveObject(prog_id))
                if got:
                    return _keep(got)
            except Exception as e:
                logger.debug(f"GetActiveObject({prog_id}) failed: {e}")
        # ② 进程都不在场时跳过 ROT 全量枚举 (枚举是跨进程 RPC, 空转纯浪费)
        if not _office_process_running():
            return None, None
        # ③ ROT 文档 moniker 兜底 (WPS 集成外壳; 纯枚举, 无副作用)
        got = _accept(self._app_from_doc_rot())
        if got:
            logger.info("[PPT] 经 ROT 文档 moniker 附加到 WPS/PowerPoint 实例")
            return _keep(got)
        if not allow_launch:
            # ④ 逐 ProgID 校验宿主进程已在运行才 Dispatch 附加 (绝不拉起)
            procs = _office_processes_cached()
            for prog_id in _PPT_PROG_IDS:
                if not (set(_PPT_PROG_PROCESSES.get(prog_id, ())) & procs):
                    continue
                try:
                    got = _accept(win32com.client.Dispatch(prog_id))
                    if got:
                        return _keep(got)
                except Exception as e:
                    logger.debug(f"Dispatch attach({prog_id}) failed: {e}")
            return None, None
        # 用户主动操作才允许 Dispatch 启动; 该 ProgID 宿主进程原本没跑且启动后
        # 无文稿则 Quit 防幽灵
        procs = _office_processes_cached()
        for prog_id in _PPT_PROG_IDS:
            was_running = bool(set(_PPT_PROG_PROCESSES.get(prog_id, ())) & procs)
            try:
                got = _accept(win32com.client.Dispatch(prog_id))
                if got:
                    return _keep(got)
                if not was_running:
                    try:
                        win32com.client.Dispatch(prog_id).Quit()
                    except Exception:
                        pass
            except Exception as e:
                logger.debug(f"Dispatch({prog_id}) failed: {e}")
        return None, None

    @staticmethod
    def _rot_open_presentations():
        """枚举 ROT 中以文件 moniker 注册、当前打开着的演示文稿文档对象。
        WPS 集成外壳打开 pptx 时 ProgID ROT 是空壳, 但文档本身有注册;
        MS PowerPoint 打开的文档同样会被枚举到 (作为 ① 之外的兜底)。"""
        if not _office_process_running():
            return []  # 进程都不在场, 免掉跨进程 RPC 枚举 (10s TTL 缓存, 开销极低)
        try:
            import pythoncom
            import win32com.client
            rot = pythoncom.GetRunningObjectTable()
            ctx = pythoncom.CreateBindCtx(0)
        except Exception as e:
            logger.debug(f"ROT unavailable: {e}")
            return []
        docs = []
        try:
            enum = rot.EnumRunning()
            while True:
                chunk = enum.Next(1)
                if not chunk:
                    break
                try:
                    name = chunk[0].GetDisplayName(ctx, None)
                except Exception:
                    continue
                if not name or not name.lower().endswith(
                        (".ppt", ".pptx", ".pps", ".ppsx")):
                    continue
                try:
                    unk = rot.GetObject(chunk[0])
                    doc = win32com.client.Dispatch(
                        unk.QueryInterface(pythoncom.IID_IDispatch))
                    _ = doc.Slides.Count  # 确认是演示文稿对象
                    docs.append(doc)
                except Exception:
                    continue
        except Exception as e:
            logger.debug(f"ROT enum failed: {e}")
        return docs

    def _app_from_doc_rot(self):
        """从 ROT 打开文档反查可用的 Application 实例; 放映中的文稿优先。"""
        docs = self._rot_open_presentations()
        if not docs:
            return None
        try:
            for d in docs:
                if d.SlideShowWindow:
                    return d.Application
        except Exception:
            pass
        try:
            return docs[0].Application
        except Exception:
            return None

    from contextlib import contextmanager

    @contextmanager
    def _ppt_com(self, allow_launch=False):
        """COM 会话统一入口: yield 的 ppt 可能为 None。
        实例线程级缓存复用, CoInitialize 引用随常驻线程池保留到进程退出,
        不再每次 CoUninitialize (省掉重复 GetActiveObject 的几十毫秒)。"""
        ppt, _com = self._get_ppt_instance(allow_launch)
        try:
            yield ppt
        finally:
            pass

    # --- 动画步进控制 (放映状态下, "步"= 一次鼠标点击触发的动画组) ---

    @property
    def bound_deck_id(self) -> Optional[str]:
        return self._bound_deck_id

    def bind_deck(self, deck_id: Optional[str]) -> Optional[str]:
        self._bound_deck_id = deck_id
        self._last_cmd = {"page": 0, "ts": 0.0}
        return deck_id

    @staticmethod
    def _items(collection):
        return [collection(i) for i in range(1, int(collection.Count) + 1)]

    @staticmethod
    def _same_owner(owner, records):
        # Identity first; COM can expose different Python wrappers for one document.
        matches = [r for r in records if r["presentation"] is owner]
        if not matches:
            deck_id, saved = canonical_deck_id(owner)
            matches = [r for r in records if r["deck_id"] == deck_id]
        if not matches:
            matches = [r for r in records
                       if r["name"].casefold() == str(owner.Name).casefold()]
        return matches[0] if len(matches) == 1 else None

    def _open_targets(self, ppt):
        records = []
        for pres in self._items(ppt.Presentations):
            deck_id, saved = canonical_deck_id(pres)
            records.append(dict(presentation=pres, deck_id=deck_id, name=str(pres.Name),
                                full_name=str(pres.FullName), saved=saved,
                                has_slideshow=False, slideshow_hwnd=None, window=None))
        for window in self._items(ppt.SlideShowWindows):
            record = self._same_owner(window.Presentation, records)
            if record is not None:
                if record["window"] is not None:
                    raise RuntimeError("ambiguous_slideshow_windows")
                record["window"] = window
                record["has_slideshow"] = True
                try:
                    record["slideshow_hwnd"] = int(window.HWND) or None
                except Exception:
                    pass
        return records

    def list_open_presentations(self) -> list[dict]:
        with self._ppt_com(allow_launch=False) as ppt:
            if ppt is None:
                return []
            return [{k: v for k, v in r.items() if k not in ("presentation", "window")}
                    for r in self._open_targets(ppt)]

    def _resolve_bound_target(self, ppt_app, *, require_slideshow=False):
        if ppt_app is None:
            return None, "bound_deck_not_open" if self._bound_deck_id else "no_presentation_open"
        try:
            records = self._open_targets(ppt_app)
            binding = self._bound_deck_id
            if binding is not None:
                matches = [r for r in records if r["deck_id"] == binding]
                if not matches:
                    matches = [r for r in records if r["name"].casefold() == binding.casefold()]
                if not matches:
                    return None, "bound_deck_not_open"
                if len(matches) > 1:
                    return None, "ambiguous_bound_deck"
                target = matches[0]
            else:
                if not records:
                    return None, "no_presentation_open"
                if len(records) > 1:
                    return None, "ambiguous_open_presentations: bind a deck explicitly"
                target = records[0]
            if (not target["saved"] and self.require_saved_or_bound
                    and binding != target["deck_id"]):
                return None, "unsaved_deck_requires_explicit_binding"
            if require_slideshow and not target["has_slideshow"]:
                return None, "slideshow_not_running"
            if self._command_deck_id != target["deck_id"]:
                self._last_cmd = {"page": 0, "ts": 0.0}
                self._command_deck_id = target["deck_id"]
            return target, None
        except Exception as exc:
            return None, f"target_resolution_failed: {exc}"

    def _target_view(self, target):
        if target["window"] is not None:
            return target["window"].View
        # Never use Application.ActiveWindow: it may belong to another deck.
        windows = self._items(target["presentation"].Windows)
        return windows[0].View if windows else None

    def _step(self, direction):
        with self._ppt_com(allow_launch=True) as ppt:
            target, error = self._resolve_bound_target(ppt)
            if error:
                return False, error
            try:
                view = self._target_view(target)
                if view is None:
                    return False, "no_presentation_window"
                if target["has_slideshow"]:
                    (view.Next if direction > 0 else view.Previous)()
                else:
                    page = self._effective_page(int(view.Slide.SlideIndex)) + direction
                    if not 1 <= page <= int(target["presentation"].Slides.Count):
                        return False, "page_out_of_range"
                    view.GotoSlide(page)
                    self._note_cmd_page(page)
                return True, "Step sent"
            except Exception as exc:
                return False, f"PPT COM error: {exc}"

    def next_step(self):
        return self._step(1)

    def prev_step(self):
        return self._step(-1)

    def goto_state(self, page, click=0):
        try:
            page, click = int(page), max(0, int(click or 0))
        except (TypeError, ValueError):
            return False, "Invalid target"
        with self._ppt_com(allow_launch=True) as ppt:
            target, error = self._resolve_bound_target(ppt)
            if error:
                return False, error
            if click > 0 and not target["has_slideshow"]:
                return False, "slideshow_not_running"
            try:
                total = int(target["presentation"].Slides.Count)
                if not 1 <= page <= total:
                    return False, f"Page {page} outside slide count ({total})"
                view = self._target_view(target)
                if view is None:
                    return False, "no_presentation_window"
                if not target["has_slideshow"] or int(view.Slide.SlideIndex) != page:
                    view.GotoSlide(page)
                requested_click = click
                if target["has_slideshow"]:
                    if requested_click > 0:
                        try:
                            click_count = int(view.GetClickCount())
                        except Exception:
                            click_count = None
                        if click_count is not None and requested_click > click_count:
                            return False, "click_out_of_range"
                        try:
                            view.GotoClick(requested_click)
                        except Exception:
                            # Relative advancement requires an observed starting step.
                            try:
                                current = int(view.GetClickIndex())
                            except Exception:
                                return False, "step_unverified"
                            if current > requested_click:
                                return False, "goto_click_unavailable"
                            for _ in range(requested_click - current):
                                view.Next()
                    else:
                        try:
                            current = int(view.GetClickIndex())
                        except Exception:
                            current = None
                        if current != 0:
                            try:
                                view.GotoClick(0)
                            except Exception:
                                try:
                                    view.GotoSlide(page)
                                except Exception:
                                    return False, "step_reset_failed"
                    # Every slideshow jump must confirm the requested animation step.
                    try:
                        actual = int(view.GetClickIndex())
                    except Exception:
                        return False, "step_unverified"
                    if actual != requested_click:
                        return False, "step_reset_failed" if requested_click == 0 else "step_position_failed"
                self._note_cmd_page(page)
                return True, f"Jump sent to slide {page}, step {click}"
            except Exception as exc:
                return False, f"PPT COM error: {exc}"

    def jump_to_page(self, page_number):
        return self.goto_state(page_number)

    def place_slideshow_on_rect(self, x: int, y: int, width: int, height: int,
                                *, dpi: int = 96) -> tuple[bool, str]:
        if width <= 0 or height <= 0 or dpi <= 0:
            return False, "invalid_rectangle_or_dpi"
        with self._ppt_com(allow_launch=False) as ppt:
            target, error = self._resolve_bound_target(ppt, require_slideshow=True)
            if error:
                return False, error
            try:
                hwnd = target["slideshow_hwnd"]
                if hwnd:
                    try:
                        hook = self._window_placement_hook
                        if hook is None:
                            import win32gui
                            hook = win32gui.MoveWindow
                        result = hook(hwnd, x, y, width, height, True)
                        if result is not False:
                            return True, "Slideshow placed (physical pixels)"
                    except Exception:
                        pass
                window = target["window"]
                scale = 72.0 / dpi
                window.Left, window.Top = x * scale, y * scale
                window.Width, window.Height = width * scale, height * scale
                return True, "Slideshow placed (points)"
            except Exception as exc:
                return False, f"Slideshow placement failed: {exc}"

    def get_status(self):
        with self._ppt_com(allow_launch=False) as ppt:
            target, error = self._resolve_bound_target(ppt)
            result = dict(running=ppt is not None, current_slide=None, total_slides=None,
                          click_index=None, presentation_name=None, deck_id=None,
                          bound_deck_id=self._bound_deck_id, full_name=None, saved=None,
                          slideshow_hwnd=None, ambiguity_error=error, slideshow_active=False)
            if error:
                return result
            result.update({k: target[k] for k in
                           ("deck_id", "full_name", "saved", "slideshow_hwnd")})
            result.update(presentation_name=target["name"],
                          total_slides=int(target["presentation"].Slides.Count),
                          presentation_count=int(ppt.Presentations.Count),
                          slideshow_active=target["has_slideshow"])
            try:
                view = self._target_view(target)
                result["current_slide"] = int(view.Slide.SlideIndex)
                if target["has_slideshow"]:
                    for key, method in (("click_index", "GetClickIndex"),
                                        ("click_count", "GetClickCount")):
                        try:
                            result[key] = int(getattr(view, method)())
                        except Exception:
                            pass
                else:
                    result["edit_mode"] = True
            except Exception:
                pass
            return result
