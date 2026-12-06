//! Local TV3 placement of operator-selected third-party windows.
use hongwai_director::OutputRect;
use std::collections::HashSet;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;
use windows::Win32::Foundation::{BOOL, FALSE, TRUE, HWND, LPARAM, POINT, RECT, ERROR_ACCESS_DENIED};
use windows::Win32::UI::WindowsAndMessaging::*;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PlacementMode { Maximize, Fit }
impl PlacementMode {
    pub fn parse(s: &str) -> Result<Self, LocalWindowError> {
        match s { "maximize" => Ok(Self::Maximize), "fit" => Ok(Self::Fit), _ => Err(LocalWindowError::InvalidMode) }
    }
    pub fn as_str(&self) -> &'static str { match self { Self::Maximize => "maximize", Self::Fit => "fit" } }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LocalWindowInfo {
    pub hwnd: usize, pub pid: u32, pub thread_id: u32, pub class_name: String, pub process_name: String, pub title: String,
    pub minimized: bool, pub bounds: OutputRect,
}
pub fn format_hwnd(hwnd: usize) -> String { format!("0x{hwnd:x}") }
pub fn parse_hwnd(raw: &str) -> Result<usize, LocalWindowError> {
    let digits = raw.strip_prefix("0x").or_else(|| raw.strip_prefix("0X")).ok_or(LocalWindowError::InvalidHwnd)?;
    if digits.is_empty() || digits.len() > 16 || !digits.bytes().all(|b| b.is_ascii_hexdigit()) { return Err(LocalWindowError::InvalidHwnd); }
    usize::from_str_radix(digits, 16).ok().filter(|n| *n != 0).ok_or(LocalWindowError::InvalidHwnd)
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SavedPlacement {
    pub flags: u32, pub show_cmd: u32, pub min_x: i32, pub min_y: i32,
    pub max_x: i32, pub max_y: i32, pub normal_left: i32, pub normal_top: i32,
    pub normal_right: i32, pub normal_bottom: i32,
}
impl SavedPlacement {
    fn from_native(p: &WINDOWPLACEMENT) -> Self {
        Self { flags: p.flags.0, show_cmd: p.showCmd, min_x: p.ptMinPosition.x, min_y: p.ptMinPosition.y,
            max_x: p.ptMaxPosition.x, max_y: p.ptMaxPosition.y, normal_left: p.rcNormalPosition.left,
            normal_top: p.rcNormalPosition.top, normal_right: p.rcNormalPosition.right, normal_bottom: p.rcNormalPosition.bottom }
    }
    fn to_native(&self) -> WINDOWPLACEMENT {
        WINDOWPLACEMENT { length: std::mem::size_of::<WINDOWPLACEMENT>() as u32,
            flags: WINDOWPLACEMENT_FLAGS(self.flags), showCmd: self.show_cmd,
            ptMinPosition: POINT { x: self.min_x, y: self.min_y }, ptMaxPosition: POINT { x: self.max_x, y: self.max_y },
            rcNormalPosition: RECT { left: self.normal_left, top: self.normal_top, right: self.normal_right, bottom: self.normal_bottom } }
    }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlacedWindowSummary { pub hwnd: usize, pub pid: u32, pub thread_id: u32, pub class_name: String, pub process_name: String, pub title: String, pub mode: PlacementMode }
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RestoreOutcome { pub restored: bool, pub reason: &'static str, pub hwnd: usize, pub pid: u32 }
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LocalWindowError { WindowHung, WindowTimedOut, InvalidHwnd, InvalidPid, InvalidThreadId, InvalidClassName, InvalidMode, WindowNotFound, WindowForbidden, WindowAccessDenied, NoPlacedWindow, RestoreStackFull, PlaceFailed, RestoreFailed }
impl LocalWindowError {
    pub fn code(&self) -> &'static str {
        match self {
            Self::WindowHung => "window_hung", Self::WindowTimedOut => "window_timeout",
            Self::InvalidHwnd => "invalid_hwnd", Self::InvalidPid => "invalid_pid",
            Self::InvalidThreadId => "invalid_thread_id", Self::InvalidClassName => "invalid_class_name",
            Self::InvalidMode => "invalid_mode",
            Self::WindowNotFound => "window_not_found", Self::WindowForbidden => "window_forbidden",
            Self::WindowAccessDenied => "window_access_denied", Self::NoPlacedWindow => "no_placed_window",
            Self::RestoreStackFull => "restore_stack_full",
            Self::PlaceFailed => "window_place_failed", Self::RestoreFailed => "window_restore_failed",
        }
    }
}
pub const WS_EX_TOOLWINDOW_BITS: u32 = WS_EX_TOOLWINDOW.0;
#[allow(clippy::too_many_arguments)]
pub fn is_eligible_window(pid: u32, current_pid: u32, visible: bool, title: &str, class_name: &str,
    ex_style: u32, has_owner: bool, is_root: bool, minimized: bool, width: i32, height: i32) -> bool {
    pid != 0 && pid != current_pid && visible && !title.trim().is_empty()
        && ex_style & WS_EX_TOOLWINDOW_BITS == 0 && !has_owner && is_root
        && !["Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow", "ApplicationFrameInputSinkWindow"]
            .iter().any(|c| class_name.eq_ignore_ascii_case(c))
        && (minimized || (width > 0 && height > 0))
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct WindowIdentity { pub hwnd: usize, pub pid: u32, pub thread_id: u32, pub class_name: String }
impl LocalWindowInfo {
    fn identity(&self) -> WindowIdentity { WindowIdentity { hwnd: self.hwnd, pid: self.pid, thread_id: self.thread_id, class_name: self.class_name.clone() } }
}
pub trait LocalWindowDriver: Send + Sync {
    fn list_windows(&self) -> Result<Vec<LocalWindowInfo>, LocalWindowError>;
    fn inspect_window(&self, hwnd: usize, expected_pid: u32, expected_thread_id: Option<u32>, expected_class: Option<&str>) -> Result<LocalWindowInfo, LocalWindowError>;
    fn get_placement(&self, id: &WindowIdentity) -> Result<SavedPlacement, LocalWindowError>;
    fn move_and_place(&self, id: &WindowIdentity, target: OutputRect, mode: PlacementMode, previous: &SavedPlacement) -> Result<(), LocalWindowError>;
    fn restore_placement(&self, id: &WindowIdentity, placement: &SavedPlacement) -> Result<bool, LocalWindowError>;
}
#[link(name = "kernel32")]
extern "system" {
    fn GetCurrentProcessId() -> u32;
    fn OpenProcess(dwDesiredAccess: u32, bInheritHandle: i32, dwProcessId: u32) -> isize;
    fn QueryFullProcessImageNameW(hProcess: isize, dwFlags: u32, lpExeName: *mut u16, lpdwSize: *mut u32) -> i32;
    fn CloseHandle(hObject: isize) -> i32;
}
struct ProcessHandle(isize);
impl Drop for ProcessHandle { fn drop(&mut self) { unsafe { CloseHandle(self.0); } } }
fn process_name(pid: u32) -> String {
    unsafe {
        let raw = OpenProcess(0x1000, 0, pid);
        if raw == 0 { return String::new(); }
        let handle = ProcessHandle(raw);
        let mut buf = [0u16; 1024];
        let mut len = buf.len() as u32;
        if QueryFullProcessImageNameW(handle.0, 0, buf.as_mut_ptr(), &mut len) == 0 { return String::new(); }
        String::from_utf16_lossy(&buf[..(len as usize).min(buf.len())]).rsplit(['\\', '/']).next().unwrap_or("").to_owned()
    }
}
fn same_window_identity(hwnd: HWND, pid: u32, thread_id: Option<u32>, class_name: Option<&str>) -> bool {
    unsafe {
        if pid == 0 || !IsWindow(hwnd).as_bool() { return false; }
        let mut actual_pid = 0;
        let actual_tid = GetWindowThreadProcessId(hwnd, Some(&mut actual_pid));
        if actual_pid != pid || actual_tid == 0 { return false; }
        if let Some(tid) = thread_id { if actual_tid != tid { return false; } }
        if let Some(expected_class) = class_name {
            let mut class = [0u16; 256];
            let n = GetClassNameW(hwnd, &mut class).max(0) as usize;
            if n == 0 || String::from_utf16_lossy(&class[..n.min(class.len())]) != expected_class { return false; }
        }
        true
    }
}
fn operation_error(err: windows::core::Error, fallback: LocalWindowError) -> LocalWindowError {
    if err.code() == ERROR_ACCESS_DENIED.to_hresult() { LocalWindowError::WindowAccessDenied } else { fallback }
}
pub struct Win32LocalWindowDriver;
impl Win32LocalWindowDriver {
    fn read_window(&self, hwnd: HWND, pid: u32) -> Result<LocalWindowInfo, LocalWindowError> {
        if !same_window_identity(hwnd, pid, None, None) { return Err(LocalWindowError::WindowNotFound); }
        unsafe {
            if pid == GetCurrentProcessId() || !IsWindowVisible(hwnd).as_bool() { return Err(LocalWindowError::WindowForbidden); }
            let mut text = [0u16; 257];
            let count = GetWindowTextW(hwnd, &mut text).max(0) as usize;
            let title = String::from_utf16_lossy(&text[..count.min(256)]).chars()
                .map(|c| if c.is_control() { ' ' } else { c }).collect::<String>().trim().to_owned();
            let mut class = [0u16; 256];
            let n = GetClassNameW(hwnd, &mut class).max(0) as usize;
            let class_name = String::from_utf16_lossy(&class[..n.min(class.len())]);
            let mut actual_pid = 0;
            let thread_id = GetWindowThreadProcessId(hwnd, Some(&mut actual_pid));
            let minimized = IsIconic(hwnd).as_bool();
            let mut rect = RECT::default();
            if GetWindowRect(hwnd, &mut rect).is_err() && !minimized { return Err(LocalWindowError::WindowForbidden); }
            let width = rect.right.saturating_sub(rect.left);
            let height = rect.bottom.saturating_sub(rect.top);
            if !is_eligible_window(pid, GetCurrentProcessId(), IsWindowVisible(hwnd).as_bool(), &title, &class_name,
                GetWindowLongPtrW(hwnd, GWL_EXSTYLE) as u32, GetWindow(hwnd, GW_OWNER).0 != 0,
                GetAncestor(hwnd, GA_ROOT) == hwnd, minimized, width, height) { return Err(LocalWindowError::WindowForbidden); }
            if !same_window_identity(hwnd, pid, Some(thread_id), Some(&class_name)) { return Err(LocalWindowError::WindowNotFound); }
            Ok(LocalWindowInfo { hwnd: hwnd.0 as usize, pid, thread_id, class_name, process_name: process_name(pid), title, minimized,
                bounds: OutputRect { x: rect.left, y: rect.top, width: width.max(0) as u32, height: height.max(0) as u32 } })
        }
    }
}
struct Enumeration { windows: Vec<LocalWindowInfo>, panicked: bool }
unsafe extern "system" fn enum_window(hwnd: HWND, param: LPARAM) -> BOOL {
    let state = &mut *(param.0 as *mut Enumeration);
    let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        let mut pid = 0;
        GetWindowThreadProcessId(hwnd, Some(&mut pid));
        if let Ok(info) = Win32LocalWindowDriver.read_window(hwnd, pid) { state.windows.push(info); }
    }));
    if result.is_err() { state.panicked = true; FALSE } else { TRUE }
}
const WIN32_OP_TIMEOUT: Duration = Duration::from_millis(800);
const MAX_INFLIGHT_WIN32_OPS: usize = 4;
fn inflight_windows() -> &'static Mutex<HashSet<usize>> {
    static INFLIGHT: OnceLock<Mutex<HashSet<usize>>> = OnceLock::new();
    INFLIGHT.get_or_init(|| Mutex::new(HashSet::new()))
}
struct InflightGuard(usize);
impl Drop for InflightGuard {
    fn drop(&mut self) { inflight_windows().lock().unwrap_or_else(|e| e.into_inner()).remove(&self.0); }
}
fn run_bounded_win32<T: Send + 'static>(
    hwnd_key: usize,
    timeout: Duration,
    work: impl FnOnce() -> Result<T, LocalWindowError> + Send + 'static,
) -> Result<T, LocalWindowError> {
    {
        let mut inflight = inflight_windows().lock().unwrap_or_else(|e| e.into_inner());
        if inflight.contains(&hwnd_key) || inflight.len() >= MAX_INFLIGHT_WIN32_OPS {
            return Err(LocalWindowError::WindowHung);
        }
        inflight.insert(hwnd_key);
    }
    let (tx, rx) = std::sync::mpsc::sync_channel(1);
    let spawned = std::thread::Builder::new().name("tv3-window-op".into()).spawn(move || {
        let _guard = InflightGuard(hwnd_key);
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(work)).unwrap_or(Err(LocalWindowError::PlaceFailed));
        let _ = tx.send(result);
    });
    if spawned.is_err() {
        inflight_windows().lock().unwrap_or_else(|e| e.into_inner()).remove(&hwnd_key);
        return Err(LocalWindowError::PlaceFailed);
    }
    match rx.recv_timeout(timeout) {
        Ok(result) => result,
        Err(_) => Err(LocalWindowError::WindowTimedOut),
    }
}
impl LocalWindowDriver for Win32LocalWindowDriver {
    fn list_windows(&self) -> Result<Vec<LocalWindowInfo>, LocalWindowError> {
        let mut state = Enumeration { windows: Vec::new(), panicked: false };
        let result = unsafe { EnumWindows(Some(enum_window), LPARAM(&mut state as *mut Enumeration as isize)) };
        if state.panicked { return Err(LocalWindowError::WindowNotFound); }
        // On a locked or empty desktop, Windows EnumWindows returns FALSE with GetLastError()==0 (S_OK).
        if let Err(err) = result {
            if !err.code().is_ok() { return Err(LocalWindowError::WindowNotFound); }
        }
        state.windows.sort_by_key(|w| (w.process_name.to_lowercase(), w.title.to_lowercase(), w.hwnd));
        Ok(state.windows)
    }
    fn inspect_window(&self, hwnd: usize, expected_pid: u32, expected_thread_id: Option<u32>, expected_class: Option<&str>) -> Result<LocalWindowInfo, LocalWindowError> {
        if !same_window_identity(HWND(hwnd as isize), expected_pid, expected_thread_id, expected_class) { return Err(LocalWindowError::WindowNotFound); }
        let info = self.read_window(HWND(hwnd as isize), expected_pid)?;
        if expected_thread_id.is_some_and(|tid| tid != info.thread_id) || expected_class.is_some_and(|class| class != info.class_name) { return Err(LocalWindowError::WindowNotFound); }
        Ok(info)
    }
    fn get_placement(&self, id: &WindowIdentity) -> Result<SavedPlacement, LocalWindowError> {
        let hwnd = HWND(id.hwnd as isize);
        if !same_window_identity(hwnd, id.pid, Some(id.thread_id), Some(&id.class_name)) { return Err(LocalWindowError::WindowNotFound); }
        if unsafe { IsHungAppWindow(hwnd).as_bool() } { return Err(LocalWindowError::WindowHung); }
        let mut wp = WINDOWPLACEMENT { length: std::mem::size_of::<WINDOWPLACEMENT>() as u32, ..Default::default() };
        unsafe { GetWindowPlacement(hwnd, &mut wp) }.map_err(|e| operation_error(e, LocalWindowError::PlaceFailed))?;
        Ok(SavedPlacement::from_native(&wp))
    }
    fn move_and_place(&self, id: &WindowIdentity, target: OutputRect, mode: PlacementMode, previous: &SavedPlacement) -> Result<(), LocalWindowError> {
        let hwnd_raw = id.hwnd;
        let hwnd = HWND(hwnd_raw as isize);
        if !same_window_identity(hwnd, id.pid, Some(id.thread_id), Some(&id.class_name)) { return Err(LocalWindowError::WindowNotFound); }
        if unsafe { IsHungAppWindow(hwnd).as_bool() } { return Err(LocalWindowError::WindowHung); }
        let width = i32::try_from(target.width).ok().filter(|v| *v > 0).ok_or(LocalWindowError::PlaceFailed)?;
        let height = i32::try_from(target.height).ok().filter(|v| *v > 0).ok_or(LocalWindowError::PlaceFailed)?;
        let id = id.clone();
        let previous = previous.clone();
        // Run synchronous Win32 placement on a bounded worker so completion is strictly
        // ordered while a hung target window never blocks the HTTP runtime.
        run_bounded_win32(hwnd_raw, WIN32_OP_TIMEOUT, move || {
            let hwnd = HWND(hwnd_raw as isize);
            if !same_window_identity(hwnd, id.pid, Some(id.thread_id), Some(&id.class_name)) { return Err(LocalWindowError::WindowNotFound); }
            unsafe {
                SetWindowPos(hwnd, HWND_TOP, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
                    .map_err(|e| operation_error(e, LocalWindowError::PlaceFailed))?;
                let _ = ShowWindow(hwnd, SW_RESTORE);
                if let Err(e) = SetWindowPos(hwnd, HWND_TOP, target.x, target.y, width, height, SWP_NOOWNERZORDER | SWP_SHOWWINDOW) {
                    let _ = SetWindowPlacement(hwnd, &previous.to_native());
                    return Err(operation_error(e, LocalWindowError::PlaceFailed));
                }
                if mode == PlacementMode::Maximize { let _ = ShowWindow(hwnd, SW_MAXIMIZE); }
            }
            Ok(())
        })
    }
    fn restore_placement(&self, id: &WindowIdentity, placement: &SavedPlacement) -> Result<bool, LocalWindowError> {
        let hwnd_raw = id.hwnd;
        let hwnd = HWND(hwnd_raw as isize);
        if !same_window_identity(hwnd, id.pid, Some(id.thread_id), Some(&id.class_name)) { return Ok(false); }
        if unsafe { IsHungAppWindow(hwnd).as_bool() } { return Err(LocalWindowError::WindowHung); }
        let id = id.clone();
        let placement = placement.clone();
        run_bounded_win32(hwnd_raw, WIN32_OP_TIMEOUT, move || {
            let hwnd = HWND(hwnd_raw as isize);
            if !same_window_identity(hwnd, id.pid, Some(id.thread_id), Some(&id.class_name)) { return Ok(false); }
            unsafe { SetWindowPlacement(hwnd, &placement.to_native()) }.map_err(|e| operation_error(e, LocalWindowError::RestoreFailed))?;
            Ok(true)
        })
    }
}
const MAX_RESTORE_STACK: usize = 16;
#[derive(Clone)]
struct PlacedRecord { summary: PlacedWindowSummary, previous_placement: SavedPlacement }
impl PlacedRecord {
    fn identity(&self) -> WindowIdentity { WindowIdentity { hwnd: self.summary.hwnd, pid: self.summary.pid, thread_id: self.summary.thread_id, class_name: self.summary.class_name.clone() } }
}
pub struct LocalWindowManager { driver: Arc<dyn LocalWindowDriver>, mutation_lock: Mutex<()>, placed_stack: Mutex<Vec<PlacedRecord>> }
impl LocalWindowManager {
    pub fn win32() -> Self { Self::with_driver(Arc::new(Win32LocalWindowDriver)) }
    pub fn with_driver(driver: Arc<dyn LocalWindowDriver>) -> Self { Self { driver, mutation_lock: Mutex::new(()), placed_stack: Mutex::new(Vec::new()) } }
    fn prune_dead(&self, known_live: Option<&[LocalWindowInfo]>) -> (Option<PlacedWindowSummary>, usize) {
        let identities: Vec<_> = self.placed_stack.lock().unwrap_or_else(|e| e.into_inner()).iter().map(PlacedRecord::identity).collect();
        let dead: Vec<_> = identities.into_iter().filter(|id| {
            !known_live.is_some_and(|ws| ws.iter().any(|w| w.identity() == *id))
                && self.driver.inspect_window(id.hwnd, id.pid, Some(id.thread_id), Some(&id.class_name)) == Err(LocalWindowError::WindowNotFound)
        }).collect();
        let mut stack = self.placed_stack.lock().unwrap_or_else(|e| e.into_inner());
        stack.retain(|r| !dead.contains(&r.identity()));
        (stack.last().map(|r| r.summary.clone()), stack.len())
    }
    pub fn list_windows(&self) -> Result<(Vec<LocalWindowInfo>, Option<PlacedWindowSummary>, usize), LocalWindowError> {
        let windows = self.driver.list_windows()?;
        let (top, len) = self.prune_dead(Some(&windows));
        Ok((windows, top, len))
    }
    pub fn place_window(&self, hwnd: usize, pid: u32, expected_thread_id: u32, expected_class: &str, target: OutputRect, mode: PlacementMode) -> Result<(PlacedWindowSummary, usize), LocalWindowError> {
        if hwnd == 0 { return Err(LocalWindowError::InvalidHwnd); }
        if pid == 0 { return Err(LocalWindowError::InvalidPid); }
        if expected_thread_id == 0 { return Err(LocalWindowError::InvalidThreadId); }
        if expected_class.trim().is_empty() { return Err(LocalWindowError::InvalidClassName); }
        let _mutation = self.mutation_lock.lock().unwrap_or_else(|e| e.into_inner());
        let info = self.driver.inspect_window(hwnd, pid, Some(expected_thread_id), Some(expected_class))?;
        let id = info.identity();
        let (existing_previous, current_len) = {
            let stack = self.placed_stack.lock().unwrap_or_else(|e| e.into_inner());
            (stack.iter().find(|r| r.identity() == id).map(|r| r.previous_placement.clone()), stack.len())
        };
        if existing_previous.is_none() && current_len >= MAX_RESTORE_STACK {
            let (_, live_len) = self.prune_dead(None);
            if live_len >= MAX_RESTORE_STACK { return Err(LocalWindowError::RestoreStackFull); }
        }
        let previous_placement = match existing_previous { Some(p) => p, None => self.driver.get_placement(&id)? };
        let summary = PlacedWindowSummary { hwnd, pid, thread_id: info.thread_id, class_name: info.class_name, process_name: info.process_name, title: info.title, mode };
        match self.driver.move_and_place(&id, target, mode, &previous_placement) {
            Ok(()) => {
                let mut stack = self.placed_stack.lock().unwrap_or_else(|e| e.into_inner());
                stack.retain(|r| r.identity() != id);
                stack.push(PlacedRecord { summary: summary.clone(), previous_placement });
                Ok((summary, stack.len()))
            }
            Err(LocalWindowError::WindowTimedOut) => {
                // Worker may have already mutated the window before/after timing out;
                // retain the original placement so recovery state is never lost.
                let mut stack = self.placed_stack.lock().unwrap_or_else(|e| e.into_inner());
                stack.retain(|r| r.identity() != id);
                stack.push(PlacedRecord { summary, previous_placement });
                Err(LocalWindowError::WindowTimedOut)
            }
            Err(err) => Err(err),
        }
    }
    pub fn restore_placed(&self) -> Result<(RestoreOutcome, usize), LocalWindowError> {
        let _mutation = self.mutation_lock.lock().unwrap_or_else(|e| e.into_inner());
        let rec = self.placed_stack.lock().unwrap_or_else(|e| e.into_inner()).last().cloned().ok_or(LocalWindowError::NoPlacedWindow)?;
        let restored = self.driver.restore_placement(&rec.identity(), &rec.previous_placement)?;
        let mut stack = self.placed_stack.lock().unwrap_or_else(|e| e.into_inner());
        stack.retain(|r| r.identity() != rec.identity());
        Ok((RestoreOutcome { restored, reason: if restored { "restored" } else { "window_closed" }, hwnd: rec.summary.hwnd, pid: rec.summary.pid }, stack.len()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::BTreeMap;
    fn rect() -> OutputRect { OutputRect { x: -1920, y: 20, width: 1920, height: 1080 } }
    fn original() -> SavedPlacement {
        SavedPlacement { flags: 5, show_cmd: 3, min_x: -11, min_y: 12, max_x: 23, max_y: -24,
            normal_left: -500, normal_top: 100, normal_right: 800, normal_bottom: 900 }
    }
    struct MockState {
        windows: BTreeMap<usize, LocalWindowInfo>, placements: BTreeMap<usize, SavedPlacement>,
        denied: bool, hung: bool, partial_failure: bool, rollbacks: usize, moves: usize, restores: usize, gets: usize,
    }
    struct Mock(Mutex<MockState>, Mutex<Option<std::sync::Weak<LocalWindowManager>>>);
    impl Mock {
        fn assert_stack_unlocked(&self) {
            if let Some(manager) = self.1.lock().unwrap().as_ref().and_then(std::sync::Weak::upgrade) {
                assert!(manager.placed_stack.try_lock().is_ok(), "driver call must not hold stack mutex");
            }
        }
        fn new() -> Self {
            let windows = [1, 2].into_iter().map(|hwnd| (hwnd, LocalWindowInfo { hwnd, pid: hwnd as u32 + 10,
                thread_id: hwnd as u32 + 100, class_name: "DemoClass".into(), process_name: "demo.exe".into(), title: "Demo".into(), minimized: false, bounds: rect() })).collect();
            Self(Mutex::new(MockState { windows, placements: [(1, original()), (2, original())].into_iter().collect(), denied: false, hung: false, partial_failure: false, rollbacks: 0, moves: 0, restores: 0, gets: 0 }), Mutex::new(None))
        }
    }
    impl LocalWindowDriver for Mock {
        fn list_windows(&self) -> Result<Vec<LocalWindowInfo>, LocalWindowError> { self.assert_stack_unlocked(); Ok(self.0.lock().unwrap().windows.values().cloned().collect()) }
        fn inspect_window(&self, hwnd: usize, pid: u32, tid: Option<u32>, class: Option<&str>) -> Result<LocalWindowInfo, LocalWindowError> {
            self.assert_stack_unlocked();
            self.0.lock().unwrap().windows.get(&hwnd).filter(|w| w.pid == pid && tid.map_or(true, |t| t == w.thread_id) && class.map_or(true, |c| c == w.class_name)).cloned().ok_or(LocalWindowError::WindowNotFound)
        }
        fn get_placement(&self, id: &WindowIdentity) -> Result<SavedPlacement, LocalWindowError> {
            self.inspect_window(id.hwnd, id.pid, Some(id.thread_id), Some(&id.class_name))?;
            let hwnd = id.hwnd;
            let mut s = self.0.lock().unwrap(); if s.hung { return Err(LocalWindowError::WindowHung); } s.gets += 1; Ok(s.placements[&hwnd].clone())
        }
        fn move_and_place(&self, id: &WindowIdentity, _: OutputRect, _: PlacementMode, previous: &SavedPlacement) -> Result<(), LocalWindowError> {
            self.inspect_window(id.hwnd, id.pid, Some(id.thread_id), Some(&id.class_name))?;
            let hwnd = id.hwnd;
            let mut s = self.0.lock().unwrap();
            if s.hung { return Err(LocalWindowError::WindowHung); }
            if s.denied { return Err(LocalWindowError::WindowAccessDenied); }
            s.moves += 1; s.placements.get_mut(&hwnd).unwrap().normal_left = 999;
            if s.partial_failure { s.placements.insert(hwnd, previous.clone()); s.rollbacks += 1; return Err(LocalWindowError::PlaceFailed); }
            Ok(())
        }
        fn restore_placement(&self, id: &WindowIdentity, placement: &SavedPlacement) -> Result<bool, LocalWindowError> {
            if self.inspect_window(id.hwnd, id.pid, Some(id.thread_id), Some(&id.class_name)).is_err() { return Ok(false); }
            let mut s = self.0.lock().unwrap();
            if s.hung { return Err(LocalWindowError::WindowHung); }
            if s.denied { return Err(LocalWindowError::WindowAccessDenied); }
            s.restores += 1; s.placements.insert(id.hwnd, placement.clone()); Ok(true)
        }
    }
    #[test]
    fn hwnd_hex_formatting_and_strict_parsing() {
        assert_eq!(format_hwnd(0xAbC), "0xabc");
        assert_eq!(parse_hwnd("0XAbC"), Ok(0xabc));
        assert_eq!(parse_hwnd("0x0001"), Ok(1));
        assert_eq!(parse_hwnd(&format_hwnd(usize::MAX)), Ok(usize::MAX));
        for raw in ["", "0x", "123", "0x0", "0x000", " 0x1", "0x1 ", "0x+1", "0x-1", "-0x1", "0xg", "0x１", "0x10000000000000000"] {
            assert_eq!(parse_hwnd(raw), Err(LocalWindowError::InvalidHwnd), "{raw}");
        }
        if usize::BITS == 32 { assert_eq!(parse_hwnd("0x100000000"), Err(LocalWindowError::InvalidHwnd)); }
        assert_eq!(PlacementMode::parse("fit"), Ok(PlacementMode::Fit));
        assert_eq!(PlacementMode::parse("maximize").unwrap().as_str(), "maximize");
        assert_eq!(PlacementMode::parse("Fit"), Err(LocalWindowError::InvalidMode));
    }
    #[test]
    fn window_eligibility_filter_excludes_own_pid_shell_tool_owned_and_blank_titles() {
        let eligible = |pid, visible, title: &str, class: &str, style, owner, root, minimized, w, h|
            is_eligible_window(pid, 42, visible, title, class, style, owner, root, minimized, w, h);
        assert!(eligible(9, true, "Demo", "Normal", 0, false, true, false, 100, 100));
        for pid in [0, 42] { assert!(!eligible(pid, true, "Demo", "Normal", 0, false, true, false, 100, 100)); }
        for class in ["progman", "WORKERW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow", "ApplicationFrameInputSinkWindow"] {
            assert!(!eligible(9, true, "Demo", class, 0, false, true, false, 100, 100));
        }
        for (visible, title, style, owner, root, w, h) in [
            (false, "Demo", 0, false, true, 100, 100), (true, " \t\n", 0, false, true, 100, 100),
            (true, "Demo", WS_EX_TOOLWINDOW_BITS, false, true, 100, 100),
            (true, "Demo", 0, true, true, 100, 100), (true, "Demo", 0, false, false, 100, 100),
            (true, "Demo", 0, false, true, 0, 100), (true, "Demo", 0, false, true, 100, -1),
        ] { assert!(!eligible(9, visible, title, "Normal", style, owner, root, false, w, h)); }
        assert!(eligible(9, true, "Demo", "Normal", 0, false, true, true, 0, 0));
    }
    #[test]
    fn place_repeat_preserves_original_placement_and_restore_roundtrips() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        assert_eq!(SavedPlacement::from_native(&original().to_native()), original());
        assert_eq!(run_bounded_win32(0xdead, Duration::from_millis(20), || { std::thread::sleep(Duration::from_millis(80)); Ok(()) }), Err(LocalWindowError::WindowTimedOut));
        // While the timed-out worker for 0xdead is still running, overlapping ops on 0xdead are fenced.
        assert_eq!(run_bounded_win32(0xdead, Duration::from_millis(20), || Ok(())), Err(LocalWindowError::WindowHung));
        std::thread::sleep(Duration::from_millis(100));
        // Once the worker exits, 0xdead is unfenced cleanly.
        assert_eq!(run_bounded_win32(0xdead, Duration::from_millis(50), || Ok(7usize)), Ok(7));
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Maximize).unwrap();
        assert_eq!(driver.0.lock().unwrap().gets, 1);
        assert_eq!(manager.list_windows().unwrap().1.unwrap().mode, PlacementMode::Maximize);
        assert_eq!(manager.restore_placed().unwrap(), (RestoreOutcome { restored: true, reason: "restored", hwnd: 1, pid: 11 }, 0));
        assert_eq!(driver.0.lock().unwrap().placements[&1], original());
        assert!(manager.list_windows().unwrap().1.is_none());
        assert_eq!(manager.restore_placed(), Err(LocalWindowError::NoPlacedWindow));
    }
    #[test]
    fn pid_mismatch_and_closed_window_never_touch_reused_hwnd() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        assert_eq!(manager.place_window(1, 99, 101, "DemoClass", rect(), PlacementMode::Fit), Err(LocalWindowError::WindowNotFound));
        assert_eq!(manager.place_window(1, 11, 0, "DemoClass", rect(), PlacementMode::Fit), Err(LocalWindowError::InvalidThreadId));
        assert_eq!(manager.place_window(1, 11, 101, "  ", rect(), PlacementMode::Fit), Err(LocalWindowError::InvalidClassName));
        assert_eq!(driver.0.lock().unwrap().moves, 0);
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        driver.0.lock().unwrap().windows.get_mut(&1).unwrap().pid = 99;
        assert_eq!(manager.restore_placed().unwrap().0.reason, "window_closed");
        assert_eq!(driver.0.lock().unwrap().restores, 0);
        manager.place_window(2, 12, 102, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        driver.0.lock().unwrap().windows.remove(&2);
        let (outcome, _) = manager.restore_placed().unwrap(); assert!(!outcome.restored); assert_eq!(outcome.reason, "window_closed");
        driver.0.lock().unwrap().windows.get_mut(&1).unwrap().pid = 11;
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        driver.0.lock().unwrap().windows.remove(&1);
        assert!(manager.list_windows().unwrap().1.is_none());
    }
    #[test]
    fn access_denied_error_preserves_prior_placed_record() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        let prior = manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        driver.0.lock().unwrap().denied = true;
        for (hwnd, pid, tid) in [(1, 11, 101), (2, 12, 102)] {
            assert_eq!(manager.place_window(hwnd, pid, tid, "DemoClass", rect(), PlacementMode::Maximize), Err(LocalWindowError::WindowAccessDenied));
            assert_eq!(manager.list_windows().unwrap().1, Some(prior.0.clone()));
        }
        assert_eq!(manager.restore_placed(), Err(LocalWindowError::WindowAccessDenied));
        assert_eq!(manager.list_windows().unwrap().1, Some(prior.0));
        driver.0.lock().unwrap().denied = false;
        manager.restore_placed().unwrap();
        assert_eq!(driver.0.lock().unwrap().placements[&1], original());
    }
    #[test]
    fn all_driver_calls_run_outside_stack_lock() {
        let driver = Arc::new(Mock::new());
        let manager = Arc::new(LocalWindowManager::with_driver(driver.clone()));
        *driver.1.lock().unwrap() = Some(Arc::downgrade(&manager));
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        manager.list_windows().unwrap();
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Maximize).unwrap();
        driver.0.lock().unwrap().windows.remove(&1);
        manager.list_windows().unwrap();
        manager.place_window(2, 12, 102, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        manager.restore_placed().unwrap();
    }
    #[test]
    fn same_process_handle_reuse_rejects_thread_and_class_mismatches() {
        for change_thread in [true, false] {
            let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
            manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
            {
                let mut state = driver.0.lock().unwrap();
                let replacement = state.windows.get_mut(&1).unwrap();
                if change_thread { replacement.thread_id += 1; } else { replacement.class_name = "Replacement".into(); }
            }
            assert_eq!(manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit), Err(LocalWindowError::WindowNotFound));
            assert_eq!(manager.restore_placed().unwrap().0.reason, "window_closed");
            let state = driver.0.lock().unwrap(); assert_eq!(state.moves, 1); assert_eq!(state.restores, 0);
        }
    }
    #[test]
    fn hung_window_never_mutates_placement_or_stack() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        driver.0.lock().unwrap().hung = true;
        assert_eq!(manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit), Err(LocalWindowError::WindowHung));
        assert_eq!(manager.list_windows().unwrap().2, 0);
        assert_eq!(driver.0.lock().unwrap().placements[&1], original());
        driver.0.lock().unwrap().hung = false;
        let prior = manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        driver.0.lock().unwrap().hung = true;
        assert_eq!(manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Maximize), Err(LocalWindowError::WindowHung));
        assert_eq!(manager.restore_placed(), Err(LocalWindowError::WindowHung));
        assert_eq!(manager.list_windows().unwrap().1, Some(prior.0));
        let state = driver.0.lock().unwrap(); assert_eq!(state.moves, 1); assert_eq!(state.restores, 0);
        assert_eq!(LocalWindowError::WindowHung.code(), "window_hung");
    }
    #[test]
    fn stack_restores_b_then_a_and_replacing_a_preserves_original() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        for re_place_a in [false, true] {
            manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
            assert_eq!(manager.place_window(2, 12, 102, "DemoClass", rect(), PlacementMode::Fit).unwrap().1, 2);
            if re_place_a {
                assert_eq!(manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Maximize).unwrap().1, 2);
            }
            let first = if re_place_a { 1 } else { 2 };
            let (outcome, count) = manager.restore_placed().unwrap(); assert_eq!(outcome.hwnd, first); assert!(outcome.restored); assert_eq!(count, 1);
            let (outcome, count) = manager.restore_placed().unwrap(); assert_eq!(outcome.hwnd, 3 - first); assert!(outcome.restored); assert_eq!(count, 0);
            let state = driver.0.lock().unwrap(); assert_eq!(state.placements[&1], original()); assert_eq!(state.placements[&2], original());
        }
        assert_eq!(driver.0.lock().unwrap().gets, 4);
    }
    #[test]
    fn partial_failure_rolls_back_and_preserves_prior_stack() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        let prior = manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        driver.0.lock().unwrap().partial_failure = true;
        assert_eq!(manager.place_window(2, 12, 102, "DemoClass", rect(), PlacementMode::Fit), Err(LocalWindowError::PlaceFailed));
        let (_, top, count) = manager.list_windows().unwrap(); assert_eq!(top, Some(prior.0)); assert_eq!(count, 1);
        let state = driver.0.lock().unwrap(); assert_eq!(state.rollbacks, 1); assert_eq!(state.placements[&2], original());
    }
    #[test]
    fn full_stack_refuses_eviction_and_prunes_reused_identities() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        for hwnd in 1..=17 {
            let mut state = driver.0.lock().unwrap();
            let mut info = state.windows[&1].clone(); info.hwnd = hwnd;
            state.windows.insert(hwnd, info); state.placements.insert(hwnd, original());
        }
        for hwnd in 1..=16 {
            assert_eq!(manager.place_window(hwnd, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap().1, hwnd);
        }
        // Re-placing an already tracked window succeeds even at capacity.
        assert_eq!(manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Maximize).unwrap().1, 16);
        // Placing a 17th live distinct window must fail without evicting or mutating.
        assert_eq!(manager.place_window(17, 11, 101, "DemoClass", rect(), PlacementMode::Fit), Err(LocalWindowError::RestoreStackFull));
        assert_eq!(driver.0.lock().unwrap().placements[&17], original());
        // Once an entry's class changes (window replaced), pruning frees a slot.
        driver.0.lock().unwrap().windows.get_mut(&16).unwrap().class_name = "Replacement".into();
        assert_eq!(manager.place_window(17, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap().1, 16);
        let (_, top, count) = manager.list_windows().unwrap(); assert_eq!(count, 16); assert_eq!(top.unwrap().hwnd, 17);
    }
    #[test]
    fn unconfirmed_restore_retains_recovery_and_confirmed_restore_respects_user_move() {
        let driver = Arc::new(Mock::new()); let manager = LocalWindowManager::with_driver(driver.clone());
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        // If restore does not confirm completion (WindowHung), stack retains original placement.
        driver.0.lock().unwrap().hung = true;
        assert_eq!(manager.restore_placed(), Err(LocalWindowError::WindowHung));
        assert_eq!(manager.list_windows().unwrap().2, 1);
        driver.0.lock().unwrap().hung = false;
        // Re-placing still preserves original placement, and confirmed restore restores it.
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Maximize).unwrap();
        manager.restore_placed().unwrap();
        assert_eq!(driver.0.lock().unwrap().placements[&1], original());
        // After confirmed restore, a user-initiated move becomes the new baseline on the next place.
        let mut user_moved = original(); user_moved.normal_left = 123;
        driver.0.lock().unwrap().placements.insert(1, user_moved.clone());
        manager.place_window(1, 11, 101, "DemoClass", rect(), PlacementMode::Fit).unwrap();
        manager.restore_placed().unwrap();
        assert_eq!(driver.0.lock().unwrap().placements[&1], user_moved);
    }
    #[test]
    fn read_only_win32_window_enumeration_smoke() {
        let own_pid = unsafe { GetCurrentProcessId() };
        for w in Win32LocalWindowDriver.list_windows().unwrap() {
            assert_ne!(w.pid, own_pid); assert_ne!(w.pid, 0); assert_ne!(w.hwnd, 0); assert!(!w.title.trim().is_empty());
        }
    }
}
