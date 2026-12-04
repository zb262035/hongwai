//! One owning thread per output: HWND, message dispatch, presenter, repaint and
//! destruction all live on that thread. Producers retain only a wakeup handle.
//! Frames coalesce in a single Arc slot; control commands use a bounded channel.
use hongwai_director::{
    CanvasBuffer, Compositor, CompositorConfig, ConsumerFrameState, FitMode, OutputRect, OutputRole,
};
use std::fmt;
use std::marker::PhantomData;
use std::rc::Rc;
use std::sync::{
    mpsc::{self, Receiver, SyncSender, TrySendError},
    Arc, Condvar, Mutex, OnceLock,
};
use std::thread::{self, JoinHandle};
use windows::core::{w, PCWSTR};
use windows::Win32::Foundation::{HINSTANCE, HWND, LPARAM, LRESULT, WPARAM};
use windows::Win32::Graphics::Gdi::{
    GetDC, ReleaseDC, StretchDIBits, BITMAPINFO, BITMAPINFOHEADER, BI_RGB, DIB_RGB_COLORS, SRCCOPY,
};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::UI::WindowsAndMessaging::*;

const WAKE: u32 = WM_APP + 1;
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum WindowError {
    InvalidBounds,
    InvalidCanvas,
    InvalidTitle,
    QueueFull,
    Closed,
    ThreadFailed,
    Windows(i32),
}
impl fmt::Display for WindowError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{self:?}")
    }
}
impl std::error::Error for WindowError {}
fn win(e: windows::core::Error) -> WindowError {
    WindowError::Windows(e.code().0)
}
fn last_error() -> WindowError {
    win(windows::core::Error::from_win32())
}
fn dimensions(w: u32, h: u32) -> Result<usize, WindowError> {
    if w == 0 || h == 0 || w > 7680 || h > 4320 {
        return Err(WindowError::InvalidBounds);
    }
    (w as usize)
        .checked_mul(h as usize)
        .and_then(|n| n.checked_mul(4))
        .ok_or(WindowError::InvalidBounds)
}
fn validate_canvas(canvas: &CanvasBuffer) -> Result<(), WindowError> {
    if dimensions(canvas.width, canvas.height).map_err(|_| WindowError::InvalidCanvas)?
        != canvas.bgra.len()
    {
        return Err(WindowError::InvalidCanvas);
    }
    Ok(())
}
pub trait WindowPresenter {
    fn backend_name(&self) -> &'static str;
    fn resize(&mut self, width: u32, height: u32) -> Result<(), WindowError>;
    fn present_bgra(&mut self, canvas: &CanvasBuffer) -> Result<(), WindowError>;
}
/// Deliberately !Send/!Sync: construct and use on the HWND owning thread.
pub struct GdiDibPresenter {
    hwnd: HWND,
    width: u32,
    height: u32,
    _owner: PhantomData<Rc<()>>,
}
impl GdiDibPresenter {
    /// Caller must supply a live HWND created on the current thread and keep it
    /// alive until this presenter is dropped. The window handle is not owned here.
    ///
    /// # Safety
    /// The HWND must satisfy the lifetime and thread ownership requirements above.
    pub unsafe fn new(hwnd: HWND, width: u32, height: u32) -> Result<Self, WindowError> {
        dimensions(width, height)?;
        if hwnd.0 == 0 {
            return Err(WindowError::Closed);
        }
        Ok(Self {
            hwnd,
            width,
            height,
            _owner: PhantomData,
        })
    }
}
impl WindowPresenter for GdiDibPresenter {
    fn backend_name(&self) -> &'static str {
        "gdi-dib"
    }
    fn resize(&mut self, width: u32, height: u32) -> Result<(), WindowError> {
        dimensions(width, height)?;
        self.width = width;
        self.height = height;
        Ok(())
    }
    fn present_bgra(&mut self, canvas: &CanvasBuffer) -> Result<(), WindowError> {
        validate_canvas(canvas)?;
        let info = BITMAPINFO {
            bmiHeader: BITMAPINFOHEADER {
                biSize: std::mem::size_of::<BITMAPINFOHEADER>() as u32,
                biWidth: canvas.width as i32,
                biHeight: -(canvas.height as i32),
                biPlanes: 1,
                biBitCount: 32,
                biCompression: BI_RGB.0,
                biSizeImage: canvas.bgra.len() as u32,
                ..Default::default()
            },
            ..Default::default()
        };
        // SAFETY: live owning-thread HWND; bitmap storage remains alive throughout
        // the synchronous blit. DC acquisition and release occur on this thread.
        unsafe {
            let dc = GetDC(self.hwnd);
            if dc.0 == 0 {
                return Err(last_error());
            }
            let result = StretchDIBits(
                dc,
                0,
                0,
                self.width as i32,
                self.height as i32,
                0,
                0,
                canvas.width as i32,
                canvas.height as i32,
                Some(canvas.bgra.as_ptr().cast()),
                &info,
                DIB_RGB_COLORS,
                SRCCOPY,
            );
            ReleaseDC(self.hwnd, dc);
            // A fully clipped (hidden) window legitimately copies zero scanlines.
            if result == -1 {
                return Err(last_error());
            }
        }
        Ok(())
    }
}
#[derive(Debug, Clone)]
pub struct OutputWindowConfig {
    pub role: OutputRole,
    pub title: String,
    pub bounds: OutputRect,
    pub visible: bool,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OutputWindowStatus {
    pub role: OutputRole,
    pub backend_name: &'static str,
    pub bounds: OutputRect,
    pub presented_frames: u64,
    pub pending_rebind: bool,
    pub pending_reason: Option<String>,
    pub alive: bool,
    pub last_error: Option<WindowError>,
}
enum Command {
    Present,
    Bounds(OutputRect),
    Pending(String),
}
struct Shared {
    status: OutputWindowStatus,
    latest: Option<Arc<CanvasBuffer>>,
    hwnd: isize,
    wake_pending: bool,
    stop: bool,
}
type SharedState = Arc<(Mutex<Shared>, Condvar)>;
pub struct OutputWindowHandle {
    shared: SharedState,
    commands: SyncSender<Command>,
    thread: Mutex<Option<JoinHandle<()>>>,
}
impl OutputWindowHandle {
    pub fn spawn(config: OutputWindowConfig) -> Result<Self, WindowError> {
        dimensions(config.bounds.width, config.bounds.height)?;
        if config.title.contains('\0') {
            return Err(WindowError::InvalidTitle);
        }
        let shared = Arc::new((
            Mutex::new(Shared {
                status: OutputWindowStatus {
                    role: config.role,
                    backend_name: "gdi-dib",
                    bounds: config.bounds,
                    presented_frames: 0,
                    pending_rebind: false,
                    pending_reason: None,
                    alive: false,
                    last_error: None,
                },
                latest: None,
                hwnd: 0,
                wake_pending: false,
                stop: false,
            }),
            Condvar::new(),
        ));
        let (commands, rx) = mpsc::sync_channel(16);
        let (ready_tx, ready_rx) = mpsc::sync_channel(1);
        let worker_state = shared.clone();
        let thread = thread::Builder::new()
            .name(format!("output-{}", config.role.as_str()))
            .spawn(move || {
                let result = run(config, rx, &worker_state, ready_tx);
                let mut s = worker_state.0.lock().unwrap_or_else(|e| e.into_inner());
                s.status.alive = false;
                s.hwnd = 0;
                s.latest = None;
                if let Err(e) = result {
                    s.status.last_error = Some(e);
                }
                worker_state.1.notify_all();
            })
            .map_err(|_| WindowError::ThreadFailed)?;
        match ready_rx.recv() {
            Ok(Ok(())) => Ok(Self {
                shared,
                commands,
                thread: Mutex::new(Some(thread)),
            }),
            Ok(Err(error)) => {
                let _ = thread.join();
                Err(error)
            }
            Err(_) => {
                let _ = thread.join();
                Err(WindowError::ThreadFailed)
            }
        }
    }
    pub fn present(&self, canvas: Arc<CanvasBuffer>) -> Result<(), WindowError> {
        validate_canvas(&canvas)?;
        let mut s = self.shared.0.lock().unwrap_or_else(|e| e.into_inner());
        if !s.status.alive || s.stop {
            return Err(WindowError::Closed);
        }
        if s.status.pending_rebind {
            return Ok(());
        } // Fail closed until explicit rebind/recreation.
        s.latest = Some(canvas);
        match self.commands.try_send(Command::Present) {
            Ok(()) | Err(TrySendError::Full(_)) => {}
            Err(TrySendError::Disconnected(_)) => return Err(WindowError::Closed),
        }
        wake(&mut s)
    }
    fn send(&self, command: Command) -> Result<(), WindowError> {
        let mut s = self.shared.0.lock().unwrap_or_else(|e| e.into_inner());
        if !s.status.alive || s.stop {
            return Err(WindowError::Closed);
        }
        self.commands.try_send(command).map_err(|e| match e {
            TrySendError::Full(_) => WindowError::QueueFull,
            TrySendError::Disconnected(_) => WindowError::Closed,
        })?;
        wake(&mut s)
    }
    pub fn set_bounds(&self, bounds: OutputRect) -> Result<(), WindowError> {
        dimensions(bounds.width, bounds.height)?;
        self.send(Command::Bounds(bounds))
    }
    /// Pending is latched: queued/new live frames cannot replace the warning.
    /// A deliberate new binding should create a new window for that physical output.
    pub fn set_pending_rebind(&self, reason: String) -> Result<(), WindowError> {
        self.send(Command::Pending(reason))
    }
    pub fn status(&self) -> OutputWindowStatus {
        self.shared
            .0
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .status
            .clone()
    }
    pub fn shutdown(&self) -> Result<(), WindowError> {
        {
            let mut s = self.shared.0.lock().unwrap_or_else(|e| e.into_inner());
            s.stop = true;
            if s.status.alive {
                wake(&mut s)?;
            }
        }
        if let Some(thread) = self.thread.lock().unwrap_or_else(|e| e.into_inner()).take() {
            thread.join().map_err(|_| WindowError::ThreadFailed)?;
        }
        Ok(())
    }
}
impl Drop for OutputWindowHandle {
    fn drop(&mut self) {
        let _ = self.shutdown();
    }
}
fn wake(s: &mut Shared) -> Result<(), WindowError> {
    if !s.wake_pending {
        // SAFETY: callers hold the shared lock. Teardown clears hwnd under the
        // same lock before DestroyWindow, preventing posts to a reused HWND.
        unsafe { PostMessageW(HWND(s.hwnd), WAKE, WPARAM(0), LPARAM(0)) }.map_err(win)?;
        s.wake_pending = true;
    }
    Ok(())
}
unsafe extern "system" fn window_proc(hwnd: HWND, msg: u32, w: WPARAM, l: LPARAM) -> LRESULT {
    if msg == WM_CLOSE {
        PostQuitMessage(0);
        return LRESULT(0);
    }
    DefWindowProcW(hwnd, msg, w, l)
}
fn register_class() -> Result<(), WindowError> {
    static CLASS: OnceLock<Result<(), WindowError>> = OnceLock::new();
    CLASS
        .get_or_init(|| {
            // SAFETY: static class name and callback outlive all windows.
            unsafe {
                let module = GetModuleHandleW(None).map_err(win)?;
                let class = WNDCLASSW {
                    lpfnWndProc: Some(window_proc),
                    hInstance: HINSTANCE(module.0),
                    lpszClassName: w!("HongwaiDirectorOutputV1"),
                    ..Default::default()
                };
                if RegisterClassW(&class) == 0 {
                    Err(last_error())
                } else {
                    Ok(())
                }
            }
        })
        .clone()
}
struct OwnedWindow(HWND);
impl Drop for OwnedWindow {
    fn drop(&mut self) {
        // SAFETY: constructed and dropped exclusively on the window's owning thread.
        unsafe {
            let _ = DestroyWindow(self.0);
        }
    }
}
fn run(
    config: OutputWindowConfig,
    commands: Receiver<Command>,
    shared: &SharedState,
    ready: SyncSender<Result<(), WindowError>>,
) -> Result<(), WindowError> {
    let initialized = (|| {
        register_class()?;
        let title: Vec<u16> = config.title.encode_utf16().chain(Some(0)).collect();
        // SAFETY: class registered, title NUL terminated, dimensions validated.
        let hwnd = unsafe {
            CreateWindowExW(
                WINDOW_EX_STYLE(0),
                w!("HongwaiDirectorOutputV1"),
                PCWSTR(title.as_ptr()),
                WS_POPUP,
                config.bounds.x,
                config.bounds.y,
                config.bounds.width as i32,
                config.bounds.height as i32,
                HWND(0),
                HMENU(0),
                HINSTANCE(GetModuleHandleW(None).map_err(win)?.0),
                None,
            )
        };
        if hwnd.0 == 0 {
            return Err(last_error());
        }
        let window = OwnedWindow(hwnd);
        let presenter =
            unsafe { GdiDibPresenter::new(hwnd, config.bounds.width, config.bounds.height) }?;
        Ok((window, presenter))
    })();
    let (window, mut presenter) = match initialized {
        Ok(pair) => pair,
        Err(e) => {
            let _ = ready.send(Err(e.clone()));
            return Err(e);
        }
    };
    {
        let mut s = shared.0.lock().unwrap_or_else(|e| e.into_inner());
        s.hwnd = window.0 .0;
        s.status.alive = true;
    }
    if config.visible {
        unsafe {
            ShowWindow(window.0, SW_SHOWNOACTIVATE);
        }
    }
    let _ = ready.send(Ok(()));
    shared.1.notify_all();
    let result = pump(window.0, &mut presenter, commands, shared);
    // Presenter is dropped before its HWND. Clear shared handle before destruction.
    {
        let mut s = shared.0.lock().unwrap_or_else(|e| e.into_inner());
        s.hwnd = 0;
        s.status.alive = false;
        s.latest = None;
        shared.1.notify_all();
    }
    drop(presenter);
    drop(window);
    result
}
fn pending_canvas(bounds: OutputRect) -> Result<Arc<CanvasBuffer>, WindowError> {
    let config = CompositorConfig {
        waiting_bgra: CompositorConfig::default().stale_bgra,
        ..Default::default()
    };
    Compositor::compose_single(
        bounds.width,
        bounds.height,
        "pending-rebind",
        &ConsumerFrameState::Waiting,
        FitMode::Stretch,
        &config,
    )
    .map(|r| Arc::new(r.canvas))
    .map_err(|_| WindowError::InvalidCanvas)
}
fn pump(
    hwnd: HWND,
    presenter: &mut dyn WindowPresenter,
    commands: Receiver<Command>,
    shared: &SharedState,
) -> Result<(), WindowError> {
    let mut retained: Option<Arc<CanvasBuffer>> = None;
    loop {
        let mut msg = MSG::default();
        // Blocking wait: no polling timer or busy spin when no frames arrive.
        let result = unsafe { GetMessageW(&mut msg, HWND(0), 0, 0) }.0;
        if result == -1 {
            return Err(last_error());
        }
        if result == 0 {
            break;
        }
        let mut repaint = false;
        for index in 0..64 {
            if msg.message == WM_QUIT {
                return Ok(());
            }
            repaint |= msg.message == WM_PAINT;
            unsafe {
                TranslateMessage(&msg);
                DispatchMessageW(&msg);
            }
            if index == 63 || !unsafe { PeekMessageW(&mut msg, HWND(0), 0, 0, PM_REMOVE) }.as_bool()
            {
                break;
            }
        }
        {
            let mut s = shared.0.lock().unwrap_or_else(|e| e.into_inner());
            s.wake_pending = false;
            if s.stop {
                break;
            }
        }
        for _ in 0..16 {
            match commands.try_recv() {
                Ok(Command::Present) => {}
                Ok(Command::Bounds(bounds)) => {
                    unsafe {
                        SetWindowPos(
                            hwnd,
                            HWND(0),
                            bounds.x,
                            bounds.y,
                            bounds.width as i32,
                            bounds.height as i32,
                            SWP_NOZORDER | SWP_NOACTIVATE,
                        )
                    }
                    .map_err(win)?;
                    presenter.resize(bounds.width, bounds.height)?;
                    let mut s = shared.0.lock().unwrap_or_else(|e| e.into_inner());
                    s.status.bounds = bounds;
                    if s.status.pending_rebind {
                        retained = Some(pending_canvas(bounds)?);
                    }
                    repaint = true;
                    shared.1.notify_all();
                }
                Ok(Command::Pending(reason)) => {
                    let mut s = shared.0.lock().unwrap_or_else(|e| e.into_inner());
                    s.status.pending_rebind = true;
                    s.status.pending_reason = Some(reason);
                    s.latest = None;
                    retained = Some(pending_canvas(s.status.bounds)?);
                    repaint = true;
                }
                Err(_) => break,
            }
        }
        let frame = {
            let mut s = shared.0.lock().unwrap_or_else(|e| e.into_inner());
            if s.status.pending_rebind {
                s.latest = None;
                None
            } else {
                s.latest.take()
            }
        };
        if let Some(frame) = frame {
            presenter.present_bgra(&frame)?;
            retained = Some(frame);
            let mut s = shared.0.lock().unwrap_or_else(|e| e.into_inner());
            s.status.presented_frames = s.status.presented_frames.saturating_add(1);
            shared.1.notify_all();
        } else if repaint {
            if let Some(frame) = &retained {
                presenter.present_bgra(frame)?;
            }
            shared.1.notify_all();
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, Instant};
    fn config() -> OutputWindowConfig {
        OutputWindowConfig {
            role: OutputRole::Tv2Program,
            title: "Director hidden test".into(),
            bounds: OutputRect {
                x: 0,
                y: 0,
                width: 64,
                height: 48,
            },
            visible: false,
        }
    }
    fn canvas(color: [u8; 4]) -> Arc<CanvasBuffer> {
        Arc::new(CanvasBuffer {
            width: 4,
            height: 4,
            bgra: color.repeat(16),
        })
    }
    fn wait(handle: &OutputWindowHandle, predicate: impl Fn(&OutputWindowStatus) -> bool) {
        let start = Instant::now();
        let mut s = handle.shared.0.lock().unwrap_or_else(|e| e.into_inner());
        while !predicate(&s.status) {
            assert!(s.status.alive, "window stopped: {:?}", s.status.last_error);
            let left = Duration::from_secs(5)
                .checked_sub(start.elapsed())
                .expect("bounded window operation timed out");
            s = handle
                .shared
                .1
                .wait_timeout(s, left)
                .unwrap_or_else(|e| e.into_inner())
                .0;
        }
    }
    #[test]
    fn hidden_window_present_resize_pending_shutdown() {
        let handle = OutputWindowHandle::spawn(config()).unwrap();
        assert_eq!(handle.status().backend_name, "gdi-dib");
        handle.present(canvas([0, 0, 255, 255])).unwrap();
        wait(&handle, |s| s.presented_frames >= 1);
        handle.present(canvas([255, 0, 0, 255])).unwrap();
        wait(&handle, |s| s.presented_frames >= 2);
        let bounds = OutputRect {
            x: 20,
            y: 30,
            width: 80,
            height: 60,
        };
        handle.set_bounds(bounds).unwrap();
        wait(&handle, |s| s.bounds == bounds);
        handle
            .set_pending_rebind("device_not_present".into())
            .unwrap();
        wait(&handle, |s| s.pending_rebind);
        assert_eq!(
            handle.status().pending_reason.as_deref(),
            Some("device_not_present")
        );
        let before = handle.status().presented_frames;
        handle.present(canvas([0, 255, 0, 255])).unwrap();
        assert_eq!(handle.status().presented_frames, before);
        handle.shutdown().unwrap();
        assert!(!handle.status().alive);
        assert!(handle.thread.lock().unwrap().is_none());
        assert_eq!(handle.present(canvas([0; 4])), Err(WindowError::Closed));
        handle.shutdown().unwrap();
    }
    #[test]
    fn validation_coalescing_and_raii_shutdown() {
        let mut invalid = config();
        invalid.bounds.width = 0;
        assert!(matches!(
            OutputWindowHandle::spawn(invalid),
            Err(WindowError::InvalidBounds)
        ));
        let handle = OutputWindowHandle::spawn(config()).unwrap();
        assert_eq!(
            handle.present(Arc::new(CanvasBuffer {
                width: 1,
                height: 1,
                bgra: vec![]
            })),
            Err(WindowError::InvalidCanvas)
        );
        for _ in 0..100 {
            handle.present(canvas([10, 20, 30, 255])).unwrap();
        }
        wait(&handle, |s| s.presented_frames >= 1);
        let state = handle.shared.clone();
        drop(handle);
        assert!(!state.0.lock().unwrap().status.alive);
    }
}
