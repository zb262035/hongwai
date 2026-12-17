//! Headless receiver probe built with Flutter features, without initializing Dart or its renderer.
use crate::{
    client::{LoginConfigHandler, QualityStatus},
    ui_session_interface::InvokeUiSession,
};
use base::message_proto::{
    CursorData, CursorPosition, DisplayInfo, FileEntry, PeerInfo, SwitchDisplay, TerminalResponse,
    WindowsSession,
};
use hbb_common::{
    config::{Config, APP_DIR, APP_NAME},
    rendezvous_proto::ConnType,
};
use std::{
    collections::{HashMap, VecDeque},
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Condvar, Mutex, RwLock,
    },
};

static HEADLESS_ACTIVE: AtomicBool = AtomicBool::new(false);
static HEADLESS_INIT: Mutex<()> = Mutex::new(());

pub fn is_headless() -> bool {
    HEADLESS_ACTIVE.load(Ordering::Acquire)
}

/// Call once at process startup, before any configuration is loaded or sessions are started.
pub fn init_headless(profile_dir: &Path) -> Result<PathBuf, String> {
    if profile_dir.as_os_str().is_empty() || !profile_dir.is_absolute() {
        return Err("Headless profile directory must be a non-empty absolute path".to_owned());
    }
    let _init = HEADLESS_INIT.lock().unwrap_or_else(|e| e.into_inner());
    if is_headless() {
        return Err("Headless profile is already initialized".to_owned());
    }
    std::fs::create_dir_all(profile_dir).map_err(|e| format!("Create headless profile: {e}"))?;
    let profile_dir = std::fs::canonicalize(profile_dir)
        .map_err(|e| format!("Canonicalize headless profile: {e}"))?;
    let profile = profile_dir
        .to_str()
        .ok_or("Headless profile path must be UTF-8")?;
    let old_name = {
        let mut name = APP_NAME.write().unwrap_or_else(|e| e.into_inner());
        std::mem::replace(&mut *name, "HongwaiDirector".to_owned())
    };
    let old_dir = {
        let mut dir = APP_DIR.write().unwrap_or_else(|e| e.into_inner());
        std::mem::replace(&mut *dir, profile.to_owned())
    };
    if !Config::path("probe").starts_with(&profile_dir)
        || !Config::log_path().starts_with(&profile_dir)
    {
        *APP_NAME.write().unwrap_or_else(|e| e.into_inner()) = old_name;
        *APP_DIR.write().unwrap_or_else(|e| e.into_inner()) = old_dir;
        return Err("Headless config/log isolation verification failed".to_owned());
    }
    HEADLESS_ACTIVE.store(true, Ordering::Release);
    Ok(profile_dir)
}

pub const HONGWAI_RX_ABI_VERSION: u32 = 1;
pub const PIXEL_FORMAT_RGBA8: u32 = 1;
pub const PIXEL_FORMAT_BGRA8: u32 = 2;
pub const PIXEL_FORMAT_ABGR8: u32 = 3;
pub const PIXEL_FORMAT_ARGB8: u32 = 4;

/// `data_ptr` is borrowed and valid only during the callback; consumers must copy synchronously.
#[repr(C)]
#[derive(Debug, Clone, Copy)]
pub struct HongwaiVideoFrameV1 {
    pub struct_size: u32,
    pub abi_version: u32,
    pub session_id: u64,
    pub session_epoch: u64,
    pub remote_display: u32,
    pub width: u32,
    pub height: u32,
    pub stride: u32,
    pub pixel_format: u32,
    pub data_ptr: *const u8,
    pub data_len: usize,
}

pub fn map_scrap_format(fmt: scrap::ImageFormat) -> Option<u32> {
    // This checkout has no RGBA/BGRA variants. Raw is three bytes per pixel, outside ABI v1.
    match fmt {
        scrap::ImageFormat::ABGR => Some(PIXEL_FORMAT_ABGR8),
        scrap::ImageFormat::ARGB => Some(PIXEL_FORMAT_ARGB8),
        scrap::ImageFormat::Raw => None,
    }
}

#[derive(Default)]
struct CallbackState {
    cancelled: bool,
    inflight: usize,
}

#[derive(Default)]
pub struct CallbackGate {
    state: Mutex<CallbackState>,
    quiesced: Condvar,
}

struct CallbackGuard<'a>(&'a CallbackGate);

impl Drop for CallbackGuard<'_> {
    fn drop(&mut self) {
        let mut state = self.0.state.lock().unwrap_or_else(|e| e.into_inner());
        state.inflight -= 1;
        if state.inflight == 0 {
            self.0.quiesced.notify_all();
        }
    }
}

impl CallbackGate {
    pub fn try_dispatch(&self, f: impl FnOnce()) -> bool {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if state.cancelled {
            return false;
        }
        state.inflight += 1;
        drop(state);
        let _callback = CallbackGuard(self);
        f();
        true
    }

    /// Call from outside a callback, before releasing callback-owned resources.
    pub fn cancel_and_wait(&self) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        state.cancelled = true;
        while state.inflight > 0 {
            state = self.quiesced.wait(state).unwrap_or_else(|e| e.into_inner());
        }
    }
}

pub type FrameCallback = Arc<dyn Fn(&HongwaiVideoFrameV1) + Send + Sync>;
pub type StatusCallback = Arc<dyn Fn(&str, &str) + Send + Sync>;

const MAX_CURSOR_SHAPES: usize = 64;

#[derive(Clone, Copy)]
struct CursorDisplay {
    x: i32,
    y: i32,
    width: i32,
    height: i32,
    embedded: bool,
    scale: f64,
}

#[derive(Default)]
struct CursorState {
    shapes: VecDeque<Arc<CursorData>>,
    current_id: Option<u64>,
    position: Option<CursorPosition>,
    current_display: usize,
    displays: HashMap<usize, CursorDisplay>,
}

impl CursorState {
    fn select(&mut self, id: Option<u64>) {
        self.current_id = id;
        if let Some(index) = self.shapes.iter().position(|shape| Some(shape.id) == id) {
            let shape = self.shapes.remove(index).unwrap();
            self.shapes.push_back(shape);
        }
    }
}

impl CursorDisplay {
    fn composite(
        self,
        frame: &HongwaiVideoFrameV1,
        pixels: &[u8],
        shape: &CursorData,
        position: &CursorPosition,
    ) -> Option<Vec<u8>> {
        // Subtract the origin and hotspot in desktop units before mapping to
        // frame pixels. macOS Retina reports points for the cursor and origin.
        let scale = if self.scale.is_finite() && self.scale > 0.0 {
            self.scale
        } else {
            1.0
        };
        let x = f64::from(position.x) - f64::from(self.x) - f64::from(shape.hotx);
        let y = f64::from(position.y) - f64::from(self.y) - f64::from(shape.hoty);
        let left = (x * scale).round();
        let top = (y * scale).round();
        let right = ((x + f64::from(shape.width)) * scale)
            .round()
            .min(f64::from(frame.width).min(f64::from(self.width))) as usize;
        let bottom = ((y + f64::from(shape.height)) * scale)
            .round()
            .min(f64::from(frame.height).min(f64::from(self.height))) as usize;
        let start_x = left as usize;
        let start_y = top as usize;
        if start_x >= right || start_y >= bottom || !left.is_finite() || !top.is_finite() {
            return None;
        }

        let channels = if frame.pixel_format == PIXEL_FORMAT_ABGR8 {
            [0, 1, 2] // libyuv ABGR in memory is RGBA
        } else {
            [2, 1, 0] // libyuv ARGB in memory is BGRA
        };
        let mut output = pixels.to_vec();
        for y in start_y..bottom {
            let src_y = (((y as f64 - top) / scale) as usize).min(shape.height as usize - 1);
            for x in start_x..right {
                let src_x = (((x as f64 - left) / scale) as usize).min(shape.width as usize - 1);
                let src = (src_y * shape.width as usize + src_x) * 4;
                let dst = y * frame.stride as usize + x * 4;
                let source = &shape.colors[src..src + 4];
                let target = &mut output[dst..dst + 4];
                // Straight RGBA over opaque video. The presenter treats video as
                // opaque, so preserve the decoded frame's fourth byte.
                let alpha = u16::from(source[3]);
                for (dst_channel, src_channel) in channels.into_iter().enumerate() {
                    let value = u16::from(source[src_channel]) * alpha
                        + u16::from(target[dst_channel]) * (255 - alpha);
                    target[dst_channel] = ((value + 127) / 255) as u8;
                }
            }
        }
        Some(output)
    }
}

#[derive(Clone)]
pub struct DirectorUiSession {
    session_id: u64,
    session_epoch: u64,
    peer_id: String,
    pub lc: Arc<RwLock<LoginConfigHandler>>,
    gate: Arc<CallbackGate>,
    cursor: Arc<Mutex<CursorState>>,
    on_frame: FrameCallback,
    on_status: Option<StatusCallback>,
    initial_display: Option<(i32, Arc<RwLock<Option<hbb_common::tokio::sync::mpsc::UnboundedSender<crate::client::Data>>>>)>,
}

impl Default for DirectorUiSession {
    fn default() -> Self {
        Self::new(
            0,
            0,
            String::new(),
            Default::default(),
            Arc::new(|_| {}),
            None,
        )
    }
}

impl DirectorUiSession {
    pub fn new(
        session_id: u64,
        session_epoch: u64,
        peer_id: String,
        lc: Arc<RwLock<LoginConfigHandler>>,
        on_frame: FrameCallback,
        on_status: Option<StatusCallback>,
    ) -> Self {
        lc.write().unwrap_or_else(|e| e.into_inner()).conn_type = ConnType::DEFAULT_CONN;
        Self {
            session_id,
            session_epoch,
            peer_id,
            lc,
            gate: Default::default(),
            cursor: Default::default(),
            on_frame,
            on_status,
            initial_display: None,
        }
    }

    pub fn is_default(&self) -> bool {
        true
    }
    pub fn is_file_transfer(&self) -> bool {
        false
    }
    pub fn is_view_camera(&self) -> bool {
        false
    }
    pub fn is_terminal(&self) -> bool {
        false
    }
    pub fn is_port_forward(&self) -> bool {
        false
    }
    pub fn is_rdp(&self) -> bool {
        false
    }

    pub fn get_toggle_option(&self, name: &str) -> bool {
        crate::p0_receiver::fixed_option(name).unwrap_or_else(|| {
            self.lc
                .read()
                .unwrap_or_else(|e| e.into_inner())
                .get_toggle_option(name)
        })
    }

    pub fn get_option(&self, name: &str) -> String {
        match crate::p0_receiver::fixed_option(name) {
            Some(true) => "Y".to_owned(),
            Some(false) => String::new(),
            None => self
                .lc
                .read()
                .unwrap_or_else(|e| e.into_inner())
                .get_option(name),
        }
    }

    pub fn cancel_and_wait(&self) {
        self.gate.cancel_and_wait();
        crate::p0_video_metrics::remove_consumer(
            &self.peer_id,
            &format!("director-{}", self.session_id),
        );
    }

    fn status(&self, kind: &str, text: &str) {
        if let Some(callback) = &self.on_status {
            self.gate.try_dispatch(|| callback(kind, text));
        }
    }

    fn cursor_overlay(&self, display: usize) -> Option<(CursorDisplay, Arc<CursorData>, CursorPosition)> {
        let state = self.cursor.lock().unwrap_or_else(|e| e.into_inner());
        let geometry = *state.displays.get(&display)?;
        if geometry.embedded {
            return None;
        }
        let id = state.current_id?;
        let shape = state.shapes.back().filter(|shape| shape.id == id)?;
        Some((geometry, shape.clone(), state.position.clone()?))
    }
}

impl InvokeUiSession for DirectorUiSession {
    fn on_rgba(&self, display: usize, rgba: &mut scrap::ImageRgb) {
        if rgba.w == 0 || rgba.h == 0 {
            return;
        }
        let Some(pixel_format) = map_scrap_format(rgba.fmt()) else {
            return;
        };
        let align = rgba.align();
        if !align.is_power_of_two() {
            return;
        }
        // Match scrap::TraitYuvImage::get_bytes_per_row without unchecked arithmetic.
        let Some(stride) = rgba
            .w
            .checked_mul(4)
            .and_then(|w| w.checked_add(align - 1))
            .map(|w| w & !(align - 1))
        else {
            return;
        };
        let Some(data_len) = stride.checked_mul(rgba.h) else {
            return;
        };
        if rgba.raw.len() < data_len {
            return;
        }
        let (Ok(remote_display), Ok(width), Ok(height), Ok(stride)) = (
            u32::try_from(display),
            u32::try_from(rgba.w),
            u32::try_from(rgba.h),
            u32::try_from(stride),
        ) else {
            return;
        };
        let mut frame = HongwaiVideoFrameV1 {
            struct_size: std::mem::size_of::<HongwaiVideoFrameV1>() as u32,
            abi_version: HONGWAI_RX_ABI_VERSION,
            session_id: self.session_id,
            session_epoch: self.session_epoch,
            remote_display,
            width,
            height,
            stride,
            pixel_format,
            data_ptr: rgba.raw.as_ptr(),
            data_len,
        };
        self.gate.try_dispatch(|| {
            let composited = self.cursor_overlay(display).and_then(|(geometry, shape, position)| {
                geometry.composite(&frame, &rgba.raw[..data_len], &shape, &position)
            });
            if let Some(ref pixels) = composited {
                frame.data_ptr = pixels.as_ptr();
            }
            (self.on_frame)(&frame);
            crate::p0_video_metrics::texture_upload_for(
                &self.peer_id,
                display,
                &format!("director-{}", self.session_id),
            );
        });
    }

    #[cfg(all(feature = "vram", feature = "flutter"))]
    fn on_texture(&self, _display: usize, _texture: *mut std::ffi::c_void) {
        static WARNED: AtomicBool = AtomicBool::new(false);
        if !WARNED.swap(true, Ordering::Relaxed) {
            hbb_common::log::warn!("Headless CPU frame ABI v1 rejected an opaque GPU texture");
        }
    }

    fn on_connected(&self, _conn_type: ConnType) {
        self.status("connected", "");
    }
    fn msgbox(&self, msgtype: &str, _title: &str, text: &str, _link: &str, _retry: bool) {
        self.status(msgtype, text);
    }
    fn new_message(&self, msg: String) {
        self.status("message", &msg);
    }
    fn get_rgba(&self, _display: usize) -> *const u8 {
        std::ptr::null()
    }
    #[cfg(feature = "flutter")]
    fn is_multi_ui_session(&self) -> bool {
        false
    }
    fn set_cursor_data(&self, cd: CursorData) {
        // The receive loop has already decompressed the cursor into straight RGBA.
        let mut state = self.cursor.lock().unwrap_or_else(|e| e.into_inner());
        state.current_id = Some(cd.id);
        state.shapes.retain(|shape| shape.id != cd.id);
        if !(1..=512).contains(&cd.width)
            || !(1..=512).contains(&cd.height)
            || !(0..cd.width).contains(&cd.hotx)
            || !(0..cd.height).contains(&cd.hoty)
            || cd.colors.len() != cd.width as usize * cd.height as usize * 4
        {
            return;
        }
        if state.shapes.len() == MAX_CURSOR_SHAPES {
            state.shapes.pop_front();
        }
        state.shapes.push_back(Arc::new(cd));
    }
    fn set_cursor_id(&self, id: String) {
        self.cursor.lock().unwrap_or_else(|e| e.into_inner()).select(id.parse().ok());
    }
    fn set_cursor_position(&self, cp: CursorPosition) {
        self.cursor.lock().unwrap_or_else(|e| e.into_inner()).position = Some(cp);
    }
    fn set_display(&self, x: i32, y: i32, w: i32, h: i32, cursor_embedded: bool, scale: f64) {
        let mut state = self.cursor.lock().unwrap_or_else(|e| e.into_inner());
        let display = state.current_display;
        state.displays.insert(display, CursorDisplay {
            x, y, width: w, height: h, embedded: cursor_embedded, scale,
        });
    }
    fn switch_display(&self, display: &SwitchDisplay) {
        if let Ok(index) = usize::try_from(display.display) {
            let mut state = self.cursor.lock().unwrap_or_else(|e| e.into_inner());
            state.current_display = index;
            // The receive loop calls set_display next with the new geometry.
            state.displays.remove(&index);
        }
    }
    fn set_peer_info(&self, peer_info: &PeerInfo) {
        {
            let mut state = self.cursor.lock().unwrap_or_else(|e| e.into_inner());
            state.current_display = peer_info.current_display as usize;
            state.displays = peer_info.displays.iter().enumerate().map(|(index, display)| {
                (index, CursorDisplay {
                    x: display.x, y: display.y, width: display.width, height: display.height,
                    embedded: display.cursor_embedded, scale: display.scale,
                })
            }).collect();
        }
        if let Some((display, sender)) = &self.initial_display {
            if *display < 0 || (*display as usize) >= peer_info.displays.len() {
                self.status("error", "Requested remote display out of range");
                return;
            }
            if *display != peer_info.current_display {
                let mut misc = base::message_proto::Misc::new();
                misc.set_switch_display(SwitchDisplay { display: *display, ..Default::default() });
                let mut message = base::message_proto::Message::new();
                message.set_misc(misc);
                if let Some(sender) = &*sender.read().unwrap_or_else(|e| e.into_inner()) {
                    if sender.send(crate::client::Data::Message(message)).is_err() {
                        self.status("error", "Session closed before display selection");
                        return;
                    }
                    let mut misc = base::message_proto::Misc::new();
                    misc.set_capture_displays(base::message_proto::CaptureDisplays {
                        set: vec![*display], ..Default::default()
                    });
                    let mut message = base::message_proto::Message::new();
                    message.set_misc(misc);
                    if sender.send(crate::client::Data::Message(message)).is_err() {
                        self.status("error", "Session closed before display selection");
                    }
                } else {
                    self.status("error", "Session closed before display selection");
                }
            }
        }
    }
    fn set_displays(&self, _displays: &Vec<DisplayInfo>) {}
    fn set_platform_additions(&self, _data: &str) {}
    fn update_privacy_mode(&self) {}
    fn set_permission(&self, _name: &str, _value: bool) {}
    fn close_success(&self) {}
    fn update_quality_status(&self, _qs: QualityStatus) {}
    fn set_connection_type(&self, _is_secured: bool, _direct: bool, _stream_type: &str) {}
    fn set_fingerprint(&self, _fingerprint: String) {}
    fn job_error(&self, _id: i32, _err: String, _file_num: i32) {}
    fn job_done(&self, _id: i32, _file_num: i32) {}
    fn clear_all_jobs(&self) {}
    fn update_transfer_list(&self) {}
    fn load_last_job(&self, _cnt: i32, _job_json: &str, _auto_start: bool) {}
    fn update_folder_files(
        &self,
        _id: i32,
        _entries: &Vec<FileEntry>,
        _path: String,
        _is_local: bool,
        _only_count: bool,
    ) {
    }
    fn confirm_delete_files(&self, _id: i32, _i: i32, _name: String) {}
    fn override_file_confirm(
        &self,
        _id: i32,
        _file_num: i32,
        _to: String,
        _is_upload: bool,
        _is_identical: bool,
    ) {
    }
    fn update_block_input_state(&self, _on: bool) {}
    fn job_progress(&self, _id: i32, _file_num: i32, _speed: f64, _finished_size: f64) {}
    fn adapt_size(&self) {}
    #[cfg(any(target_os = "android", target_os = "ios"))]
    fn clipboard(&self, _content: String) {}
    fn cancel_msgbox(&self, _tag: &str) {}
    fn switch_back(&self, _id: &str) {}
    fn portable_service_running(&self, _running: bool) {}
    fn on_voice_call_started(&self) {}
    fn on_voice_call_closed(&self, _reason: &str) {}
    fn on_voice_call_waiting(&self) {}
    fn on_voice_call_incoming(&self) {}
    fn next_rgba(&self, _display: usize) {}
    fn set_multiple_windows_session(&self, _sessions: Vec<WindowsSession>) {}
    fn set_current_display(&self, _disp_idx: i32) {}
    fn update_record_status(&self, _start: bool) {}
    fn printer_request(&self, _id: i32, _path: String) {}
    fn handle_screenshot_resp(&self, _sid: String, _msg: String) {}
    fn handle_terminal_response(&self, _response: TerminalResponse) {}
}

// Callers must supply valid readable buffers and destroy each live handle exactly once,
// outside its callbacks. No borrowed C buffers are retained after create returns.
#[cfg(feature = "hongwai-p0")]
mod cabi {
    use super::*;
    use std::{ffi::c_void, panic::{catch_unwind, AssertUnwindSafe}};

    const INVALID: i32 = -1;
    const NOT_HEADLESS: i32 = -2;
    const FAILED: i32 = -3;
    const PANIC: i32 = -4;
    static ABI_INIT: Mutex<()> = Mutex::new(());

    #[repr(C)]
    pub struct HongwaiSessionConfigV1 {
        pub struct_size: u32,
        pub abi_version: u32,
        pub session_id: u64,
        pub session_epoch: u64,
        pub remote_display: u32,
        pub port: u16,
        pub connect_immediately: u8,
        pub reserved: u8,
        pub peer_id_ptr: *const u8,
        pub peer_id_len: usize,
        pub host_ptr: *const u8,
        pub host_len: usize,
        pub password_ptr: *const u8,
        pub password_len: usize,
        pub user_data: *mut c_void,
        pub on_frame: Option<extern "C" fn(*mut c_void, *const HongwaiVideoFrameV1)>,
        pub on_status: Option<extern "C" fn(*mut c_void, *const u8, usize, *const u8, usize)>,
    }

    pub(super) struct DirectorSessionHandle {
        pub(super) session: crate::ui_session_interface::Session<DirectorUiSession>,
        worker: Option<std::thread::JoinHandle<()>>,
    }

    impl Drop for DirectorSessionHandle {
        fn drop(&mut self) {
            self.session.ui_handler.cancel_and_wait();
            if let Some(worker) = self.worker.take() {
                // io_loop installs its sender inside the worker, after create returns.
                while !worker.is_finished() {
                    if self.session.sender.read().unwrap_or_else(|e| e.into_inner()).is_some() {
                        self.session.close();
                        break;
                    }
                    std::thread::sleep(std::time::Duration::from_millis(1));
                }
                if worker.join().is_err() {
                    hbb_common::log::error!("Director session worker panicked");
                }
            }
        }
    }

    fn ffi_result(f: impl FnOnce() -> Result<(), i32>) -> i32 {
        catch_unwind(AssertUnwindSafe(f)).map(|r| r.err().unwrap_or(0)).unwrap_or(PANIC)
    }

    unsafe fn utf8(ptr: *const u8, len: usize) -> Result<String, i32> {
        if len == 0 { return Ok(String::new()); }
        if ptr.is_null() || len > isize::MAX as usize { return Err(INVALID); }
        std::str::from_utf8(std::slice::from_raw_parts(ptr, len))
            .map(str::to_owned).map_err(|_| INVALID)
    }

    #[no_mangle]
    pub extern "C" fn hongwai_rx_abi_version() -> u32 {
        catch_unwind(|| HONGWAI_RX_ABI_VERSION).unwrap_or(0)
    }

    #[no_mangle]
    pub extern "C" fn hongwai_rx_init(ptr: *const u8, len: usize) -> i32 {
        ffi_result(|| {
            if ptr.is_null() { return Err(INVALID); }
            let path = unsafe { utf8(ptr, len)? };
            let path = Path::new(&path);
            if !path.is_absolute() { return Err(INVALID); }
            let _init = ABI_INIT.lock().unwrap_or_else(|e| e.into_inner());
            if is_headless() {
                let canonical = std::fs::canonicalize(path).map_err(|_| FAILED)?;
                let current = APP_DIR.read().unwrap_or_else(|e| e.into_inner());
                return if canonical == Path::new(&*current) { Ok(()) } else { Err(FAILED) };
            }
            init_headless(path).map(|_| ()).map_err(|_| FAILED)
        })
    }

    #[no_mangle]
    pub extern "C" fn hongwai_rx_is_headless() -> i32 {
        catch_unwind(|| i32::from(is_headless())).unwrap_or(PANIC)
    }

    #[no_mangle]
    pub extern "C" fn hongwai_rx_create_session(cfg: *const HongwaiSessionConfigV1, out_handle: *mut *mut c_void) -> i32 {
        ffi_result(|| {
            if out_handle.is_null() { return Err(INVALID); }
            unsafe { *out_handle = std::ptr::null_mut(); }
            if cfg.is_null() { return Err(INVALID); }
            // Read only the size prefix until the caller's layout has been validated.
            if unsafe { std::ptr::read_unaligned(cfg.cast::<u32>()) } as usize != std::mem::size_of::<HongwaiSessionConfigV1>() {
                return Err(INVALID);
            }
            let cfg = unsafe { std::ptr::read_unaligned(cfg) };
            if cfg.abi_version != HONGWAI_RX_ABI_VERSION { return Err(INVALID); }
            let on_frame = cfg.on_frame.ok_or(INVALID)?;
            let peer = unsafe { utf8(cfg.peer_id_ptr, cfg.peer_id_len)? };
            let host = unsafe { utf8(cfg.host_ptr, cfg.host_len)? };
            let password = unsafe { utf8(cfg.password_ptr, cfg.password_len)? };
            if peer.is_empty() || host.is_empty() { return Err(INVALID); }
            if !is_headless() { return Err(NOT_HEADLESS); }
            let user_data = cfg.user_data as usize;
            let status: Option<StatusCallback> = cfg.on_status.map(|callback| {
                Arc::new(move |kind: &str, text: &str| callback(user_data as *mut c_void,
                    kind.as_ptr(), kind.len(), text.as_ptr(), text.len())) as StatusCallback
            });
            let ui = DirectorUiSession::new(cfg.session_id, cfg.session_epoch, peer.clone(),
                Default::default(), Arc::new(move |frame| on_frame(user_data as *mut c_void, frame)), status);
            let target = if cfg.port == 0 { peer } else {
                format!("{}:{}", if host.contains(':') && !host.starts_with('[') { format!("[{host}]") } else { host }, cfg.port)
            };
            ui.lc.write().unwrap_or_else(|e| e.into_inner()).initialize(
                target, ConnType::DEFAULT_CONN, None, false, None, None, None, "");
            ui.lc.write().unwrap_or_else(|e| e.into_inner()).get_config().image_quality = "best".to_owned();
            let display = i32::try_from(cfg.remote_display).map_err(|_| INVALID)?;
            let mut session = crate::ui_session_interface::Session {
                password, lc: ui.lc.clone(), ui_handler: ui, ..Default::default()
            };
            session.ui_handler.initial_display = Some((display, session.sender.clone()));
            let mut handle = Box::new(DirectorSessionHandle { session, worker: None });
            if cfg.connect_immediately != 0 {
                let session = handle.session.clone();
                let round = session.connection_round_state.lock().unwrap_or_else(|e| e.into_inner()).new_round();
                handle.worker = Some(std::thread::Builder::new().name("hongwai-rx".to_owned()).spawn(move || {
                    crate::ui_session_interface::io_loop(session, round);
                }).map_err(|_| FAILED)?);
            }
            unsafe { *out_handle = Box::into_raw(handle).cast(); }
            Ok(())
        })
    }

    #[no_mangle]
    pub extern "C" fn hongwai_rx_destroy_session(handle: *mut c_void) -> i32 {
        ffi_result(|| {
            if !handle.is_null() { unsafe { drop(Box::from_raw(handle.cast::<DirectorSessionHandle>())); } }
            Ok(())
        })
    }
}

#[cfg(feature = "hongwai-p0")]
pub use cabi::{HongwaiSessionConfigV1, hongwai_rx_abi_version, hongwai_rx_init,
    hongwai_rx_is_headless, hongwai_rx_create_session, hongwai_rx_destroy_session};

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::{
        sync::{mpsc, Barrier},
        thread,
        time::Duration,
    };

    pub(crate) static PROFILE_TEST: Mutex<()> = Mutex::new(());

    fn cursor_frame(
        format: scrap::ImageFormat,
        embedded: bool,
        position: (i32, i32),
        hotspot: (i32, i32),
    ) -> (bool, Vec<u8>) {
        cursor_frame_with_scale(format, embedded, position, hotspot, 1.0)
    }

    fn cursor_frame_with_scale(
        format: scrap::ImageFormat,
        embedded: bool,
        position: (i32, i32),
        hotspot: (i32, i32),
        scale: f64,
    ) -> (bool, Vec<u8>) {
        let mut rgba = scrap::ImageRgb::new(format, 16);
        rgba.w = 2;
        rgba.h = 2;
        rgba.raw = [10, 20, 30, 255, 10, 20, 30, 255, 99, 99, 99, 99, 99, 99, 99, 99].repeat(2);
        let original = rgba.raw.clone();
        let input_pointer = rgba.raw.as_ptr() as usize;
        let output = Arc::new(Mutex::new(None));
        let captured = output.clone();
        let session = DirectorUiSession::new(
            100, 1, String::new(), Default::default(),
            Arc::new(move |frame| {
                let pixels = unsafe { std::slice::from_raw_parts(frame.data_ptr, frame.data_len) };
                *captured.lock().unwrap() = Some((frame.data_ptr as usize == input_pointer, pixels.to_vec()));
            }),
            None,
        );
        session.set_display(-100, 20, 2, 2, embedded, scale);
        session.set_cursor_data(CursorData {
            id: u64::MAX,
            width: 2,
            height: 2,
            hotx: hotspot.0,
            hoty: hotspot.1,
            colors: vec![
                210, 100, 50, 128, 200, 201, 202, 0,
                210, 100, 50, 255, 100, 80, 60, 255,
            ].into(),
            ..Default::default()
        });
        session.set_cursor_id("123".into());
        session.set_cursor_id(u64::MAX.to_string());
        session.set_cursor_position(CursorPosition {
            x: position.0,
            y: position.1,
            ..Default::default()
        });
        session.on_rgba(0, &mut rgba);
        assert_eq!(rgba.raw, original);
        let (borrowed, bytes) = output.lock().unwrap().take().unwrap();
        if borrowed {
            assert_eq!(bytes, original);
        }
        (borrowed, bytes)
    }

    #[test]
    fn embedded_cursor_keeps_zero_copy() {
        assert!(cursor_frame(scrap::ImageFormat::ABGR, true, (-100, 20), (0, 0)).0);
    }

    #[test]
    fn separate_cursor_blends_rgba_without_mutating_input() {
        let (borrowed, bytes) = cursor_frame(scrap::ImageFormat::ABGR, false, (-100, 20), (0, 0));
        assert!(!borrowed);
        assert_eq!(&bytes[..8], &[110, 60, 40, 255, 10, 20, 30, 255]);
        assert_eq!(&bytes[8..16], &[99; 8]);
        assert_eq!(&bytes[16..24], &[210, 100, 50, 255, 100, 80, 60, 255]);
    }

    #[test]
    fn separate_cursor_blends_bgra() {
        let (borrowed, bytes) = cursor_frame(scrap::ImageFormat::ARGB, false, (-100, 20), (0, 0));
        assert!(!borrowed);
        assert_eq!(&bytes[..8], &[30, 60, 120, 255, 10, 20, 30, 255]);
        assert_eq!(&bytes[16..24], &[50, 100, 210, 255, 60, 80, 100, 255]);
    }

    #[test]
    fn separate_cursor_clips_at_frame_edges() {
        let (_, bytes) = cursor_frame(scrap::ImageFormat::ABGR, false, (-100, 20), (1, 1));
        assert_eq!(&bytes[..8], &[100, 80, 60, 255, 10, 20, 30, 255]);
        let (_, bytes) = cursor_frame(scrap::ImageFormat::ABGR, false, (-99, 21), (0, 0));
        assert_eq!(&bytes[16..24], &[10, 20, 30, 255, 110, 60, 40, 255]);
        assert_eq!(&bytes[24..32], &[99; 8]);
        assert!(cursor_frame(scrap::ImageFormat::ABGR, false, (i32::MIN, i32::MAX), (1, 1)).0);
    }

    #[test]
    fn separate_cursor_scales_retina_coordinates_and_shape() {
        let (_, bytes) = cursor_frame_with_scale(scrap::ImageFormat::ABGR, false, (-99, 20), (1, 0), 2.0);
        for row in bytes.chunks_exact(16) {
            assert_eq!(&row[..8], &[110, 60, 40, 255, 110, 60, 40, 255]);
        }
        assert!(cursor_frame_with_scale(scrap::ImageFormat::ABGR, false, (-99, 20), (0, 0), 2.0).0);
    }

    struct RestoreProfile(String, String, bool);
    impl RestoreProfile {
        fn save() -> Self {
            Self(
                APP_NAME.read().unwrap().clone(),
                APP_DIR.read().unwrap().clone(),
                is_headless(),
            )
        }
    }
    impl Drop for RestoreProfile {
        fn drop(&mut self) {
            *APP_NAME.write().unwrap_or_else(|e| e.into_inner()) = self.0.clone();
            *APP_DIR.write().unwrap_or_else(|e| e.into_inner()) = self.1.clone();
            HEADLESS_ACTIVE.store(self.2, Ordering::Release);
        }
    }

    #[cfg(feature = "hongwai-p0")]
    fn cabi_config(user_data: *mut std::ffi::c_void) -> HongwaiSessionConfigV1 {
        HongwaiSessionConfigV1 {
            struct_size: std::mem::size_of::<HongwaiSessionConfigV1>() as u32,
            abi_version: 1, session_id: 42, session_epoch: 7, remote_display: 3,
            port: 21118, connect_immediately: 0, reserved: 0,
            peer_id_ptr: b"peer".as_ptr(), peer_id_len: 4,
            host_ptr: b"127.0.0.1".as_ptr(), host_len: 9,
            password_ptr: std::ptr::null(), password_len: 0,
            user_data, on_frame: Some(cabi_frame), on_status: None,
        }
    }

    #[cfg(feature = "hongwai-p0")]
    extern "C" fn cabi_frame(data: *mut std::ffi::c_void, frame: *const HongwaiVideoFrameV1) {
        let output = unsafe { &mut *data.cast::<Vec<(Vec<u64>, Vec<u8>)>>() };
        let frame = unsafe { &*frame };
        output.push((vec![frame.struct_size as u64, frame.abi_version as u64,
            frame.session_id, frame.session_epoch, frame.remote_display as u64,
            frame.width as u64, frame.height as u64, frame.stride as u64,
            frame.pixel_format as u64, frame.data_ptr as u64, frame.data_len as u64],
            unsafe { std::slice::from_raw_parts(frame.data_ptr, frame.data_len) }.to_vec()));
    }

    #[cfg(feature = "hongwai-p0")]
    #[test]
    fn p0_director_cabi_abi_version_and_struct_validation() {
        assert_eq!(hongwai_rx_abi_version(), 1);
        assert!(hongwai_rx_init(std::ptr::null(), 0) < 0);
        assert!(hongwai_rx_init(b"relative".as_ptr(), 8) < 0);
        assert!(hongwai_rx_init([255].as_ptr(), 1) < 0);
        let mut out = std::ptr::null_mut();
        assert!(hongwai_rx_create_session(std::ptr::null(), &mut out) < 0);
        let mut cfg = cabi_config(std::ptr::null_mut());
        assert!(hongwai_rx_create_session(&cfg, std::ptr::null_mut()) < 0);
        cfg.struct_size = 4;
        assert!(hongwai_rx_create_session(&cfg, &mut out) < 0);
        cfg.struct_size = std::mem::size_of_val(&cfg) as u32;
        cfg.abi_version = 2;
        assert!(hongwai_rx_create_session(&cfg, &mut out) < 0);
        cfg.abi_version = 1;
        cfg.peer_id_ptr = std::ptr::null();
        assert!(hongwai_rx_create_session(&cfg, &mut out) < 0);
        assert!(out.is_null());
        assert_eq!(hongwai_rx_destroy_session(std::ptr::null_mut()), 0);
    }

    #[cfg(feature = "hongwai-p0")]
    #[test]
    fn p0_director_cabi_create_dispatch_and_destroy_lifecycle() {
        let _serial = PROFILE_TEST.lock().unwrap_or_else(|e| e.into_inner());
        let _restore = RestoreProfile::save();
        HEADLESS_ACTIVE.store(false, Ordering::Release);
        let temp = std::env::temp_dir().join(format!("hongwai-cabi-{}", uuid::Uuid::new_v4()));
        let path = temp.to_str().unwrap();
        assert_eq!(hongwai_rx_init(path.as_ptr(), path.len()), 0);
        assert_eq!(hongwai_rx_init(path.as_ptr(), path.len()), 0);
        let other = temp.join("other");
        std::fs::create_dir_all(&other).unwrap();
        let other = other.to_str().unwrap();
        assert!(hongwai_rx_init(other.as_ptr(), other.len()) < 0);
        assert_eq!(hongwai_rx_is_headless(), 1);
        let mut output: Vec<(Vec<u64>, Vec<u8>)> = Vec::new();
        let cfg = cabi_config((&mut output as *mut Vec<(Vec<u64>, Vec<u8>)>).cast());
        let mut handle = std::ptr::null_mut();
        assert_eq!(hongwai_rx_create_session(&cfg, &mut handle), 0);
        let session = unsafe { &*handle.cast::<cabi::DirectorSessionHandle>() }.session.clone();
        assert!(session.sender.read().unwrap().is_none());
        assert!(session.ui_handler.get_toggle_option("view-only"));
        let mut rgba = scrap::ImageRgb::new(scrap::ImageFormat::ABGR, 8);
        rgba.w = 1; rgba.h = 2; rgba.raw = (0..16).collect();
        session.on_rgba(3, &mut rgba);
        assert_eq!(output, vec![(vec![std::mem::size_of::<HongwaiVideoFrameV1>() as u64,
            1, 42, 7, 3, 1, 2, 8, PIXEL_FORMAT_ABGR8 as u64, rgba.raw.as_ptr() as u64, 16], rgba.raw.clone())]);
        assert_eq!(hongwai_rx_destroy_session(handle), 0);
        session.on_rgba(3, &mut rgba);
        session.ui_handler.new_message("after destroy".to_owned());
        assert_eq!(output.len(), 1);
        std::fs::remove_dir_all(temp).unwrap();
    }

    #[cfg(feature = "hongwai-p0")]
    #[test]
    fn p0_director_headless_uses_cpu_rendering() {
        let _serial = PROFILE_TEST.lock().unwrap_or_else(|e| e.into_inner());
        let _restore = RestoreProfile::save();
        HEADLESS_ACTIVE.store(true, Ordering::Release);
        assert!(!crate::ui_interface::use_texture_render());
    }

    #[cfg(feature = "hongwai-p0")]
    #[hbb_common::tokio::test]
    async fn p0_director_cabi_best_quality_and_view_only_login() {
        use base::message_proto::{option_message::BoolOption, ImageQuality, Message};
        use hbb_common::{protobuf::Message as _, tcp::FramedStream, tokio, Stream};
        let _serial = PROFILE_TEST.lock().unwrap_or_else(|e| e.into_inner());
        let _restore = RestoreProfile::save();
        HEADLESS_ACTIVE.store(true, Ordering::Release);
        let cfg = cabi_config(std::ptr::null_mut());
        let mut handle = std::ptr::null_mut();
        assert_eq!(hongwai_rx_create_session(&cfg, &mut handle), 0);
        let lc = unsafe { &*handle.cast::<cabi::DirectorSessionHandle>() }.session.lc.clone();
        let quality = lc.read().unwrap().image_quality.clone();
        assert_eq!(hongwai_rx_destroy_session(handle), 0);
        assert_eq!(quality, "best");
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let socket = tokio::net::TcpStream::connect(addr).await.unwrap();
        let (remote, _) = listener.accept().await.unwrap();
        let mut peer = Stream::Tcp(FramedStream::from(socket, addr));
        let mut remote = Stream::Tcp(FramedStream::from(remote, addr));
        crate::client::handle_login_from_ui(lc, String::new(), String::new(),
            String::new(), false, &mut Default::default(), &mut peer).await.unwrap();
        let bytes = tokio::time::timeout(Duration::from_secs(5), remote.next()).await.unwrap().unwrap().unwrap();
        let message = Message::parse_from_bytes(&bytes).unwrap();
        let option = message.login_request().option.as_ref().unwrap();
        assert_eq!(option.image_quality.enum_value().unwrap(), ImageQuality::Best);
        assert_eq!(option.disable_keyboard.enum_value().unwrap(), BoolOption::Yes);
        assert_eq!(option.disable_audio.enum_value().unwrap(), BoolOption::Yes);
        assert_eq!(option.disable_clipboard.enum_value().unwrap(), BoolOption::Yes);
        assert_ne!(option.enable_file_transfer.enum_value().unwrap(), BoolOption::Yes);
    }

    #[test]
    fn p0_director_initial_display_selection() {
        use base::message_proto::misc;
        let (sender, mut receiver) = hbb_common::tokio::sync::mpsc::unbounded_channel();
        let statuses = Arc::new(Mutex::new(Vec::new()));
        let output = statuses.clone();
        let mut ui = DirectorUiSession::new(0, 0, String::new(), Default::default(),
            Arc::new(|_| {}), Some(Arc::new(move |kind, text| {
                output.lock().unwrap().push((kind.to_owned(), text.to_owned()));
            })));
        let sender = Arc::new(RwLock::new(Some(sender)));
        ui.initial_display = Some((1, sender.clone()));
        let mut peer = PeerInfo { displays: vec![Default::default(), Default::default()],
            current_display: 0, ..Default::default() };
        ui.set_peer_info(&peer);
        let crate::client::Data::Message(switch) = receiver.try_recv().unwrap() else { panic!("expected message") };
        assert!(matches!(&switch.misc().union, Some(misc::Union::SwitchDisplay(display)) if display.display == 1));
        let crate::client::Data::Message(capture) = receiver.try_recv().unwrap() else { panic!("expected message") };
        assert!(matches!(&capture.misc().union, Some(misc::Union::CaptureDisplays(displays)) if displays.set == vec![1]));
        peer.current_display = 1;
        ui.set_peer_info(&peer);
        assert!(receiver.try_recv().is_err());
        for display in [-1, 2] {
            ui.initial_display = Some((display, sender.clone()));
            ui.set_peer_info(&peer);
            assert_eq!(statuses.lock().unwrap().pop().unwrap(),
                ("error".to_owned(), "Requested remote display out of range".to_owned()));
            assert!(receiver.try_recv().is_err());
        }
        assert!(statuses.lock().unwrap().is_empty());
    }

    #[test]
    fn p0_director_isolated_profile_never_touches_default_rustdesk_dir() {
        let _serial = PROFILE_TEST.lock().unwrap_or_else(|e| e.into_inner());
        let _restore = RestoreProfile::save();
        HEADLESS_ACTIVE.store(false, Ordering::Release);
        assert!(init_headless(Path::new("")).is_err());
        assert!(init_headless(Path::new("relative-profile")).is_err());
        let temp = std::env::temp_dir().join(format!("hongwai-director-{}", uuid::Uuid::new_v4()));
        let profile = init_headless(&temp).unwrap();
        assert!(is_headless());
        assert_eq!(&*APP_NAME.read().unwrap(), "HongwaiDirector");
        for path in [
            Config::path("test.toml"),
            Config::file(),
            Config::log_path(),
        ] {
            assert!(path.starts_with(&profile), "{path:?} escaped {profile:?}");
            assert!(path != profile);
            assert!(!path
                .strip_prefix(&profile)
                .unwrap()
                .components()
                .any(|c| c.as_os_str() == "RustDesk"));
        }
        assert!(init_headless(&temp).is_err());
        std::fs::remove_dir_all(temp).unwrap();
    }

    #[test]
    fn p0_director_headless_adapter_luid_avoids_flutter_plugin() {
        let _serial = PROFILE_TEST.lock().unwrap_or_else(|e| e.into_inner());
        let _restore = RestoreProfile::save();
        HEADLESS_ACTIVE.store(true, Ordering::Release);
        assert_eq!(crate::client::VideoHandler::get_adapter_luid(), None);
    }

    #[test]
    fn p0_director_pixel_format_mapping_and_frame_dispatch() {
        assert_eq!(
            map_scrap_format(scrap::ImageFormat::ABGR),
            Some(PIXEL_FORMAT_ABGR8)
        );
        assert_ne!(PIXEL_FORMAT_ABGR8, PIXEL_FORMAT_BGRA8);
        assert_eq!(
            map_scrap_format(scrap::ImageFormat::ARGB),
            Some(PIXEL_FORMAT_ARGB8)
        );
        assert_eq!(map_scrap_format(scrap::ImageFormat::Raw), None);
        let copied = Arc::new(Mutex::new(Vec::new()));
        let output = copied.clone();
        let ui = DirectorUiSession::new(
            42,
            7,
            "peer-director".to_owned(),
            Default::default(),
            Arc::new(move |frame| {
                assert_eq!(
                    frame.struct_size as usize,
                    std::mem::size_of::<HongwaiVideoFrameV1>()
                );
                assert_eq!(frame.abi_version, HONGWAI_RX_ABI_VERSION);
                assert_eq!(
                    (frame.session_id, frame.session_epoch, frame.remote_display),
                    (42, 7, 3)
                );
                assert_eq!((frame.width, frame.height, frame.stride), (1, 2, 8));
                assert_eq!(frame.pixel_format, PIXEL_FORMAT_ABGR8);
                assert_eq!(frame.data_len, 16);
                assert!(!frame.data_ptr.is_null());
                let bytes =
                    unsafe { std::slice::from_raw_parts(frame.data_ptr, frame.data_len) }.to_vec();
                output.lock().unwrap().push(bytes);
            }),
            None,
        );
        let session = crate::ui_session_interface::Session {
            lc: ui.lc.clone(),
            ui_handler: ui.clone(),
            ..Default::default()
        };
        assert!(session.is_default());
        assert!(ui.is_default());
        assert!(
            !ui.is_file_transfer()
                && !ui.is_view_camera()
                && !ui.is_terminal()
                && !ui.is_port_forward()
                && !ui.is_rdp()
        );
        assert!(ui.get_toggle_option("view-only"));
        assert!(ui.get_toggle_option("disable-clipboard"));
        assert!(ui.get_toggle_option("disable-audio"));
        assert!(!ui.get_toggle_option("enable-file-copy-paste"));
        assert_eq!(ui.get_option("view-only"), "Y");
        let mut rgba = scrap::ImageRgb::new(scrap::ImageFormat::ABGR, 8);
        rgba.w = 1;
        rgba.h = 2;
        rgba.raw = (0..16).collect();
        session.on_rgba(3, &mut rgba);
        assert_eq!(&*copied.lock().unwrap(), &[rgba.raw.clone()]);
        #[cfg(all(feature = "vram", feature = "flutter"))]
        {
            ui.on_texture(3, std::ptr::null_mut());
            ui.on_texture(3, std::ptr::NonNull::<u8>::dangling().as_ptr().cast());
        }
        rgba.raw.truncate(7);
        ui.on_rgba(3, &mut rgba);
        assert_eq!(copied.lock().unwrap().len(), 1);
        ui.cancel_and_wait();
        rgba.raw.resize(16, 0);
        ui.on_rgba(3, &mut rgba);
        assert_eq!(copied.lock().unwrap().len(), 1);
    }

    #[test]
    fn p0_director_callback_gate_quiesces_and_blocks_post_destroy() {
        let gate = Arc::new(CallbackGate::default());
        let entered = Arc::new(Barrier::new(2));
        let release = Arc::new(Barrier::new(2));
        let worker = {
            let (gate, entered, release) = (gate.clone(), entered.clone(), release.clone());
            thread::spawn(move || {
                gate.try_dispatch(|| {
                    entered.wait();
                    release.wait();
                })
            })
        };
        entered.wait();
        let (started_tx, started_rx) = mpsc::channel();
        let (done_tx, done_rx) = mpsc::channel();
        let cancel = {
            let gate = gate.clone();
            thread::spawn(move || {
                started_tx.send(()).unwrap();
                gate.cancel_and_wait();
                done_tx.send(()).unwrap();
            })
        };
        started_rx.recv().unwrap();
        let blocked = done_rx.recv_timeout(Duration::from_millis(50));
        release.wait();
        assert!(matches!(blocked, Err(mpsc::RecvTimeoutError::Timeout)));
        done_rx.recv_timeout(Duration::from_secs(5)).unwrap();
        assert!(worker.join().unwrap());
        cancel.join().unwrap();
        assert!(!gate.try_dispatch(|| panic!("callback ran after teardown")));
        let panic_gate = CallbackGate::default();
        assert!(std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
            panic_gate.try_dispatch(|| panic!("callback panic"))
        }))
        .is_err());
        panic_gate.cancel_and_wait();
        assert!(!panic_gate.try_dispatch(|| panic!("callback ran after panic teardown")));
    }
}
