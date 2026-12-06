"""PowerPoint binding and control management, backed by SQLite."""

import difflib
import logging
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


class PPTManager:
    def __init__(self):
        self._bindings_cache = {}    # username -> (bindings, timestamp)
        self._cache_ttl = PPT_CACHE_TTL
        self._cache_lock = threading.Lock()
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
        now = time.time()
        with self._cache_lock:
            if username in self._bindings_cache:
                bindings, ts = self._bindings_cache[username]
                if now - ts < self._cache_ttl:
                    return bindings
        bindings = storage.get_ppt_bindings(username)
        with self._cache_lock:
            self._bindings_cache[username] = (bindings, time.time())
        return bindings

    def invalidate_cache(self, username=None):
        with self._cache_lock:
            if username:
                self._bindings_cache.pop(username, None)
            else:
                self._bindings_cache.clear()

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
        """Returns (prompt, page, click) or (None, None, None)."""
        bindings = self._get_cached_bindings(username)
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

    def _get_show_view(self, ppt):
        """取当前放映视图; 未放映返回 None。"""
        try:
            if ppt.SlideShowWindows.Count > 0:
                return ppt.SlideShowWindows(1).View
        except Exception:
            pass
        return None

    def _get_edit_view(self, ppt):
        """取编辑视图 (普通/编辑模式) 的当前 View; 无打开文稿或无活动窗口返回 None。
        WPS 演示常见"不开放映直接在编辑模式讲"的用法, 页码检测与跳页都走这里。"""
        try:
            if ppt.Presentations.Count > 0:
                win = ppt.ActiveWindow
                if win is not None:
                    return win.View
        except Exception:
            pass
        return None

    def _edit_current_page(self, ppt):
        """编辑视图当前页码; 取不到返回 None。"""
        try:
            return int(self._get_edit_view(ppt).Slide.SlideIndex)
        except Exception:
            return None

    def next_step(self):
        """前进一步 (一个动画组或下一页), 等价演示时点一下鼠标。
        编辑模式下等价于切到下一页。"""
        with self._ppt_com(allow_launch=True) as ppt:
            view = self._get_show_view(ppt) if ppt else None
            if view is not None:
                try:
                    cur = None
                    try:
                        cur = int(view.Slide.SlideIndex)
                    except Exception:
                        pass
                    view.Next()
                    if cur is not None:
                        self._note_cmd_page(cur + 1)
                    return True, "已前进一步"
                except Exception as e:
                    return False, f"步进失败: {e}"
            if ppt is not None:
                cur = self._effective_page(self._edit_current_page(ppt))
                if cur is not None:
                    try:
                        total = int(ppt.ActivePresentation.Slides.Count)
                    except Exception:
                        total = cur
                    if cur >= total:
                        return False, "已是最后一页"
                    self._get_edit_view(ppt).GotoSlide(cur + 1)
                    self._note_cmd_page(cur + 1)
                    return True, f"已切到第 {cur + 1} 页（编辑模式）"
            return False, "PPT 未在放映状态且无打开的文稿"

    def prev_step(self):
        """后退一步。编辑模式下等价于切到上一页。"""
        with self._ppt_com(allow_launch=True) as ppt:
            view = self._get_show_view(ppt) if ppt else None
            if view is not None:
                try:
                    cur = None
                    try:
                        cur = int(view.Slide.SlideIndex)
                    except Exception:
                        pass
                    if cur == 1:
                        return False, "已是第一页"
                    view.Previous()
                    if cur:
                        self._note_cmd_page(cur - 1)
                    return True, "已后退一步"
                except Exception as e:
                    return False, f"步退失败: {e}"
            if ppt is not None:
                cur = self._effective_page(self._edit_current_page(ppt))
                if cur is not None:
                    if cur <= 1:
                        return False, "已是第一页"
                    self._get_edit_view(ppt).GotoSlide(cur - 1)
                    self._note_cmd_page(cur - 1)
                    return True, f"已切到第 {cur - 1} 页（编辑模式）"
            return False, "PPT 未在放映状态且无打开的文稿"

    def goto_state(self, page, click=0):
        """精确跳转到 (第 page 页, 第 click 步动画)。
        click=0 表示到页即止; 越界步数自动钳制到该页最大步数。"""
        try:
            page = int(page)
            click = int(click or 0)
        except (TypeError, ValueError):
            return False, f"Invalid target: page={page}, click={click}"
        if page < 1:
            return False, f"Page must be >= 1, got {page}"
        if click < 0:
            click = 0

        with self._ppt_com(allow_launch=True) as ppt:
            if ppt is None:
                return False, "PowerPoint 未运行"
            try:
                slide_count = ppt.ActivePresentation.Slides.Count
            except Exception:
                slide_count = None
            if slide_count and page > slide_count:
                return False, f"Page {page} exceeds slide count ({slide_count})"

            view = self._get_show_view(ppt)
            if view is None:
                # 无放映 (WPS 编辑模式常用): 直接在编辑视图切页, 动画步无意义忽略
                edit = self._get_edit_view(ppt)
                if edit is None:
                    return False, "PPT 未在放映状态且无打开的文稿"
                try:
                    edit.GotoSlide(page)
                    self._note_cmd_page(page)
                    return True, f"已跳转到第 {page} 页（编辑模式）"
                except Exception as e:
                    return False, f"编辑模式跳页失败: {e}"

            # 判断当前是否已在目标页: 是则只调步数, 避免整页重播
            try:
                current_slide = view.Slide.SlideIndex
            except Exception:
                current_slide = None

            if current_slide != page:
                view.GotoSlide(page)
            if click > 0:
                try:
                    max_click = int(view.GetClickCount())
                    click = min(click, max_click)
                except Exception:
                    max_click = None  # 旧版本无 GetClickCount: 逐步推进兜底
                try:
                    view.GotoClick(click)
                except Exception:
                    # GotoClick 不可用时: 相对当前步数逐步 Next 推进
                    if max_click is None:
                        try:
                            cur = int(view.GetClickIndex())
                        except Exception:
                            cur = 0
                        for _ in range(max(0, click - cur)):
                            view.Next()
            self._note_cmd_page(page)
            return True, f"已跳转到第 {page} 页第 {click} 步"

    def jump_to_page(self, page_number):
        logger.info(f"[PPTManager] jump_to_page: {page_number}")
        try:
            page = int(page_number)
        except Exception:
            return False, f"Invalid page number: {page_number}"

        if page < 1:
            return False, f"Page number must be >= 1, got {page}"

        with self._ppt_com(allow_launch=True) as ppt:
            if ppt is None:
                return False, "PowerPoint is not running or no presentation is open"
            try:
                if ppt.SlideShowWindows.Count > 0:
                    # Validate page against actual slide count
                    try:
                        slide_count = ppt.ActivePresentation.Slides.Count
                        if page > slide_count:
                            return False, f"Page {page} exceeds slide count ({slide_count})"
                    except Exception:
                        pass
                    target = None
                    for i in range(1, ppt.SlideShowWindows.Count + 1):
                        try:
                            sw = ppt.SlideShowWindows(i)
                            if sw.Active:
                                target = sw
                                break
                        except Exception:
                            continue
                    if target is None:
                        target = ppt.SlideShowWindows(1)
                    target.View.GotoSlide(page)
                    self._note_cmd_page(page)
                    return True, f"Jumped to slide {page}"
                elif ppt.Presentations.Count > 0:
                    pres = ppt.Presentations(1)
                    if pres.SlideShowWindow:
                        pres.SlideShowWindow.View.GotoSlide(page)
                        self._note_cmd_page(page)
                        return True, f"Jumped to slide {page} (slideshow)"
                    # 编辑模式 (WPS 常用): 直接在编辑视图切页, 不强行拉起放映
                    try:
                        slide_count = int(pres.Slides.Count)
                        if page > slide_count:
                            return False, f"Page {page} exceeds slide count ({slide_count})"
                    except Exception:
                        pass
                    try:
                        ppt.ActiveWindow.View.GotoSlide(page)
                        self._note_cmd_page(page)
                        return True, f"Jumped to slide {page} (edit mode)"
                    except Exception as e:
                        return False, f"Edit-mode jump failed: {e}"
            except Exception as e:
                logger.error(f"PPT COM error: {e}")
                return False, f"PPT COM error: {e}"
            return False, "PowerPoint is not running or no presentation is open"

    def get_status(self):
        # 状态查询绝不启动 PowerPoint (每秒轮询会造出幽灵进程)
        with self._ppt_com(allow_launch=False) as ppt:
            if ppt is None:
                return {"running": False}
            try:
                result = {
                    "running": True,
                    "presentation_count": ppt.Presentations.Count,
                    "slideshow_active": ppt.SlideShowWindows.Count > 0
                }
                # Extract active presentation details
                try:
                    pres = ppt.ActivePresentation
                    result["presentation_name"] = pres.Name
                    result["total_slides"] = pres.Slides.Count
                except Exception:
                    pass
                # Extract current slide position during slideshow
                if result.get("slideshow_active"):
                    try:
                        sw = ppt.SlideShowWindows(1)
                        try:
                            result["current_slide"] = sw.View.CurrentShowPosition
                        except (AttributeError, Exception):
                            result["current_slide"] = sw.View.Slide.SlideIndex
                        # 动画步进度 (步 = 点击触发的动画组)
                        try:
                            result["click_index"] = int(sw.View.GetClickIndex())
                            result["click_count"] = int(sw.View.GetClickCount())
                        except Exception:
                            pass
                    except Exception:
                        pass
                # 无放映时的编辑模式当前页 (WPS 演示"不开放映直接讲"的用法):
                # 漂移对齐/排练翻页事件依赖这个页码
                if not result.get("slideshow_active"):
                    page = self._edit_current_page(ppt)
                    if page is not None:
                        result["current_slide"] = page
                        result["edit_mode"] = True
                return result
            except Exception as e:
                return {"running": False, "error": str(e)}
