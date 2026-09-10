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


class PPTManager:
    def __init__(self):
        self._bindings_cache = {}    # username -> (bindings, timestamp)
        self._cache_ttl = PPT_CACHE_TTL
        self._cache_lock = threading.Lock()
        self._com_cache = {}         # thread_id -> ppt COM 实例 (线程池常驻, 复用免重复 GetActiveObject)
        self._com_cache_lock = threading.Lock()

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
        """Get a PowerPoint COM instance.

        allow_launch=False (状态查询等高频调用): 只探测已运行的实例，
        绝不 Dispatch 启动——否则每次轮询都会拉起永不退出的 POWERPNT.EXE。
        allow_launch=True (用户主动跳页): 允许 Dispatch 兜底，但若启动后
        没有任何打开的演示文稿则立即 Quit，不留幽灵进程。

        线程级缓存: 识别管线是固定线程池, GetActiveObject 每次调用要几十
        毫秒; 缓存实例 + 廉价探针(ppt.Name)校验, 失效(用户关了 PPT)自动重建。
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
                return cached, False
            except Exception:
                with self._com_cache_lock:
                    self._com_cache.pop(tid, None)
        try:
            ppt = win32com.client.GetActiveObject("PowerPoint.Application")
            if ppt:
                with self._com_cache_lock:
                    self._com_cache[tid] = ppt
                return ppt, False
        except Exception as e:
            logger.debug(f"GetActiveObject failed: {e}")
        try:
            ppt = win32com.client.GetObject(Class="PowerPoint.Application")
            if ppt:
                with self._com_cache_lock:
                    self._com_cache[tid] = ppt
                return ppt, False
        except Exception as e:
            logger.debug(f"GetObject failed: {e}")
        if not allow_launch:
            return None, None
        # 用户主动操作才允许 Dispatch 启动
        try:
            ppt = win32com.client.Dispatch("PowerPoint.Application")
            if ppt.Presentations.Count > 0:
                with self._com_cache_lock:
                    self._com_cache[tid] = ppt
                return ppt, False
            # 启动了但没有任何演示文稿: 无用实例, 立即退出防幽灵进程
            try:
                ppt.Quit()
            except Exception:
                pass
        except Exception as e:
            logger.debug(f"Dispatch failed: {e}")
        return None, None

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

    def next_step(self):
        """前进一步 (一个动画组或下一页), 等价演示时点一下鼠标。"""
        with self._ppt_com(allow_launch=True) as ppt:
            view = self._get_show_view(ppt) if ppt else None
            if view is None:
                return False, "PPT 未在放映状态"
            try:
                view.Next()
                return True, "已前进一步"
            except Exception as e:
                return False, f"步进失败: {e}"

    def prev_step(self):
        """后退一步。"""
        with self._ppt_com(allow_launch=True) as ppt:
            view = self._get_show_view(ppt) if ppt else None
            if view is None:
                return False, "PPT 未在放映状态"
            try:
                view.Previous()
                return True, "已后退一步"
            except Exception as e:
                return False, f"步退失败: {e}"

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
                return False, "PPT 未在放映状态（请先开始放映）"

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
                    return True, f"Jumped to slide {page}"
                elif ppt.Presentations.Count > 0:
                    pres = ppt.Presentations(1)
                    if pres.SlideShowWindow:
                        pres.SlideShowWindow.View.GotoSlide(page)
                        return True, f"Jumped to slide {page} (slideshow)"
                    else:
                        try:
                            import pyautogui
                            pyautogui.press('escape')
                            time.sleep(0.5)
                            pres.SlideShowSettings.Run()
                            time.sleep(1)
                            ppt.SlideShowWindows(1).View.GotoSlide(page)
                            return True, f"Started slideshow at slide {page}"
                        except Exception as e:
                            return False, f"Failed to start slideshow: {e}"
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
                return result
            except Exception as e:
                return {"running": False, "error": str(e)}
