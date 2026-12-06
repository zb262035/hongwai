//! Absolute-path, process-resident RustDesk C ABI v1 receiver.
use crate::session_pool::{FrameSink, ReceiverBackend};
use hongwai_director::{FrameInput, PixelFormat, SourceConfig};
use std::{collections::HashMap, ffi::c_void, os::windows::ffi::OsStrExt, path::{Path, PathBuf},
    panic::{catch_unwind, AssertUnwindSafe}, sync::{Mutex, Arc, atomic::{AtomicBool,Ordering}}, time::Instant};
use windows::{core::{PCSTR, PCWSTR}, Win32::{Foundation::HMODULE, System::LibraryLoader::{
    GetProcAddress, LoadLibraryExW, LOAD_LIBRARY_SEARCH_DEFAULT_DIRS, LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR}}};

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

type Init = unsafe extern "C" fn(*const u8, usize) -> i32;
type Create = unsafe extern "C" fn(*const HongwaiSessionConfigV1, *mut *mut c_void) -> i32;
type Destroy = unsafe extern "C" fn(*mut c_void) -> i32;
struct CallbackContext { sink: FrameSink, expected_remote_display: u32 }
enum SessionEntry { Active(Session), Destroying(Arc<AtomicBool>) }
struct Session { handle: usize, context: Box<CallbackContext> }

// The ABI caller owns valid allocations for non-null, in-range buffers and user.
// Length checks reject malformed buffers before constructing any slices.
extern "C" fn on_status(user: *mut c_void, kind_ptr: *const u8, kind_len: usize, text_ptr: *const u8, text_len: usize) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if user.is_null() || kind_len == 0 || kind_ptr.is_null() || kind_len > 64 { return; }
        let kind = match std::str::from_utf8(unsafe {std::slice::from_raw_parts(kind_ptr, kind_len)}) {Ok(s)=>s, Err(_)=>return};
        let text = if text_len == 0 || text_ptr.is_null() || text_len > 512 { "" } else {
            std::str::from_utf8(unsafe {std::slice::from_raw_parts(text_ptr, text_len)}).unwrap_or("")
        };
        let context = unsafe { &*user.cast::<CallbackContext>() };
        context.sink.report_status(kind, text, Instant::now());
    }));
}

extern "C" fn on_frame(user: *mut c_void, frame: *const HongwaiVideoFrameV1) {
    let _ = catch_unwind(AssertUnwindSafe(|| {
        if user.is_null() || frame.is_null() { return; }
        // Read only the prefix until the full layout is known to be present.
        if unsafe { std::ptr::read_unaligned(frame.cast::<u32>()) } as usize
            != std::mem::size_of::<HongwaiVideoFrameV1>() { return; }
        let frame = unsafe { std::ptr::read_unaligned(frame) };
        let context = unsafe { &*user.cast::<CallbackContext>() };
        if frame.abi_version != 1 || frame.data_ptr.is_null()
            || frame.remote_display != context.expected_remote_display
            || frame.session_id != context.sink.session_id
            || frame.session_epoch != context.sink.session_epoch { return; }
        let format = match frame.pixel_format {
            1 => PixelFormat::Rgba8, 2 => PixelFormat::Bgra8,
            3 => PixelFormat::Abgr8, 4 => PixelFormat::Argb8, _ => return,
        };
        let row = match frame.width.checked_mul(4) { Some(row) => row, None => return };
        let len = match (frame.stride as usize).checked_mul(frame.height as usize) { Some(len) => len, None => return };
        if frame.width == 0 || frame.height == 0 || frame.stride < row
            || len != frame.data_len || len > isize::MAX as usize { return; }
        let bytes = unsafe { std::slice::from_raw_parts(frame.data_ptr, len) }.to_vec();
        context.sink.push_frame(FrameInput {remote_display: frame.remote_display as usize,
            width: frame.width, height: frame.height, stride: frame.stride, format, bytes}, Instant::now());
    }));
}

pub struct RustDeskDllBackend {
    // Intentionally no FreeLibrary, even on load errors: upstream detached workers
    // may retain code pointers for the remainder of the process (MASTER_PLAN §3.4).
    _module: HMODULE,
    pub abi_version: u32,
    headless: unsafe extern "C" fn() -> i32,
    create: Create,
    destroy: Destroy,
    connect_immediately: bool,
    sessions: Mutex<HashMap<u64, SessionEntry>>,
}
fn absolute_existing(path: &Path, directory: bool) -> Result<PathBuf, String> {
    if path.as_os_str().is_empty() || !path.is_absolute()
        || (if directory { !path.is_dir() } else { !path.is_file() }) {
        return Err("absolute_existing_path_required".into());
    }
    path.canonicalize().map_err(|_| "path_validation_failed".into())
}
impl RustDeskDllBackend {
    /// Live runs default to connecting; probes must explicitly pass false to load.
    pub fn load_live(dll: impl AsRef<Path>, profile: impl AsRef<Path>) -> Result<Self, String> {
        Self::load(dll, profile, true)
    }
    pub fn load(dll: impl AsRef<Path>, profile: impl AsRef<Path>, connect_immediately: bool) -> Result<Self, String> {
        let dll = absolute_existing(dll.as_ref(), false)?;
        let profile = absolute_existing(profile.as_ref(), true)?;
        // Require a dedicated directory inside the isolated workspace, never the
        // legacy installation or a shared user RustDesk profile.
        let workspace = Path::new("C:/hongwai-next").canonicalize().map_err(|_| "workspace_unavailable")?;
        if !profile.starts_with(&workspace) || profile == workspace || dll.parent() == Some(profile.as_path()) {
            return Err("isolated_profile_required".into());
        }
        let wide: Vec<u16> = dll.as_os_str().encode_wide().chain(Some(0)).collect();
        unsafe {
            let module = LoadLibraryExW(PCWSTR(wide.as_ptr()), None,
                LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_DEFAULT_DIRS).map_err(|_| "dll_load_failed")?;
            macro_rules! symbol { ($name:literal, $ty:ty) => {{
                let address = GetProcAddress(module, PCSTR(concat!($name, "\0").as_ptr())).ok_or("dll_symbol_missing")?;
                std::mem::transmute::<unsafe extern "system" fn() -> isize, $ty>(address)
            }}; }
            let version = symbol!("hongwai_rx_abi_version", unsafe extern "C" fn() -> u32);
            let abi_version = version();
            if abi_version != 1 { return Err("dll_abi_mismatch".into()); }
            let init = symbol!("hongwai_rx_init", Init);
            let headless = symbol!("hongwai_rx_is_headless", unsafe extern "C" fn() -> i32);
            let create = symbol!("hongwai_rx_create_session", Create);
            let destroy = symbol!("hongwai_rx_destroy_session", Destroy);
            let profile = profile.to_str().ok_or("profile_encoding_invalid")?;
            static INITIALIZED: Mutex<Option<(isize, String)>> = Mutex::new(None);
            let mut initialized = INITIALIZED.lock().unwrap_or_else(|e| e.into_inner());
            match &*initialized {
                Some((loaded, path)) if *loaded == module.0 && path == profile => {},
                Some(_) => return Err("dll_profile_already_initialized".into()),
                None => {
                    if init(profile.as_ptr(), profile.len()) != 0 { return Err("dll_init_failed".into()); }
                    *initialized = Some((module.0, profile.to_owned()));
                }
            }
            if headless() != 1 { return Err("dll_not_headless".into()); }
            Ok(Self {_module: module, abi_version, headless, create, destroy, connect_immediately, sessions: Mutex::new(HashMap::new())})
        }
    }
    pub fn is_headless(&self) -> bool { unsafe { (self.headless)() == 1 } }
}
impl ReceiverBackend for RustDeskDllBackend {
    fn start_session(&self, id: u64, epoch: u64, config: &SourceConfig, secret: Option<&str>, sink: FrameSink) -> Result<(), String> {
        let mut sessions = self.sessions.lock().unwrap_or_else(|e| e.into_inner());
        if sessions.contains_key(&id) { return Err("duplicate_session".into()); }
        let display = u32::try_from(config.endpoint.remote_display).map_err(|_| "invalid_remote_display")?;
        let mut context = Box::new(CallbackContext {sink, expected_remote_display: display});
        let password = secret.unwrap_or("");
        let cfg = HongwaiSessionConfigV1 {
            struct_size: std::mem::size_of::<HongwaiSessionConfigV1>() as u32, abi_version: 1,
            session_id: id, session_epoch: epoch, remote_display: display, port: config.endpoint.port,
            connect_immediately: u8::from(self.connect_immediately), reserved: 0,
            peer_id_ptr: config.source_id.as_ptr(), peer_id_len: config.source_id.len(),
            host_ptr: config.endpoint.host.as_ptr(), host_len: config.endpoint.host.len(),
            password_ptr: password.as_ptr(), password_len: password.len(),
            user_data: (&mut *context as *mut CallbackContext).cast(), on_frame: Some(on_frame), on_status: Some(on_status),
        };
        let mut handle = std::ptr::null_mut();
        let result = unsafe { (self.create)(&cfg, &mut handle) };
        if !handle.is_null() { sessions.insert(id, SessionEntry::Active(Session {handle: handle as usize, context})); }
        if result != 0 || handle.is_null() { return Err("dll_create_failed".into()); }
        Ok(())
    }
    fn stop_session(&self, id: u64) -> Result<(), String> {
        let mut sessions=self.sessions.lock().unwrap_or_else(|e|e.into_inner());
        match sessions.get(&id) {
            Some(SessionEntry::Destroying(done))=> {
                if !done.load(Ordering::Acquire) {return Err("destroy_in_progress".into());}
                sessions.remove(&id);return Ok(());
            },None=>return Ok(()),Some(SessionEntry::Active(_))=>{},
        }
        let session=match sessions.remove(&id).unwrap() {SessionEntry::Active(s)=>s,_=>unreachable!()};
        let done=Arc::new(AtomicBool::new(false));
        sessions.insert(id,SessionEntry::Destroying(done.clone()));drop(sessions);
        let destroy=self.destroy;
        let (tx,rx)=std::sync::mpsc::sync_channel(1);
        std::thread::spawn(move || {
            let result=unsafe {destroy(session.handle as *mut c_void)};
            if result==0 {drop(session.context);done.store(true,Ordering::Release);} else {std::mem::forget(session.context);}
            let _=tx.send(result);
        });
        match rx.recv_timeout(std::time::Duration::from_millis(1500)) {
            Ok(0)=>{self.sessions.lock().unwrap_or_else(|e|e.into_inner()).remove(&id);},
            Ok(_)=>return Err("dll_destroy_failed".into()),
            Err(_)=>return Err("destroy_in_progress".into()),
        }
        Ok(())
    }
}
impl Drop for RustDeskDllBackend {
    fn drop(&mut self) {
        let ids: Vec<_> = self.sessions.lock().unwrap_or_else(|e| e.into_inner()).keys().copied().collect();
        for id in ids { let _ = self.stop_session(id); }
    }
}


#[cfg(test)]
mod tests {
    use super::*;
    use crate::session_pool::{MockReceiverBackend, SessionPool};
    use hongwai_director::{FrameDistributor, SourceEndpoint, SourceRegistry};
    use std::sync::Arc;
    fn config() -> SourceConfig {
        SourceConfig {source_id:"offline-probe".into(), alias:"probe".into(),
            endpoint:SourceEndpoint {host:"127.0.0.1".into(), remote_display:2, ..Default::default()}}
    }
    #[test]
    fn status_callback_rejects_malformed_input_and_sanitizes_errors() {
        let registry=Arc::new(SourceRegistry::default());registry.register(config()).unwrap();
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry.clone(),Arc::new(FrameDistributor::new()),backend.clone(),None);
        let (id,_)=pool.connect("offline-probe").unwrap();
        let mut context=Box::new(CallbackContext {sink:backend.sink(id).unwrap(),expected_remote_display:2});
        let user=(&mut *context as *mut CallbackContext).cast();let kind=b"error";let bad=[0xff];
        on_status(std::ptr::null_mut(),kind.as_ptr(),5,bad.as_ptr(),1);
        on_status(user,std::ptr::null(),5,bad.as_ptr(),1);
        on_status(user,kind.as_ptr(),65,bad.as_ptr(),1);
        on_status(user,bad.as_ptr(),1,std::ptr::null(),0);
        on_status(user,kind.as_ptr(),0,bad.as_ptr(),1);
        assert_eq!(registry.snapshot("offline-probe",Instant::now()).unwrap().status,hongwai_director::SourceStatus::Connected);
        // Oversized diagnostics must not be read, even from this one-byte allocation.
        for (text_ptr,text_len) in [(bad.as_ptr(),513),(std::ptr::null(),1),(bad.as_ptr(),1),(std::ptr::null(),0)] {
            on_status(user,kind.as_ptr(),kind.len(),text_ptr,text_len);
            let snapshot=registry.snapshot("offline-probe",Instant::now()).unwrap();
            assert_eq!(snapshot.status,hongwai_director::SourceStatus::Disconnected);
            assert_eq!(snapshot.last_error.as_deref(),Some("receiver_error"));
            let (id,_)=pool.connect("offline-probe").unwrap();
            context.sink=backend.sink(id).unwrap();
            assert_eq!(registry.snapshot("offline-probe",Instant::now()).unwrap().status,hongwai_director::SourceStatus::Connected);
        }
        let stops=backend.stop_count();
        let text=b"password fake-secret-do-not-log";
        on_status(user,kind.as_ptr(),5,text.as_ptr(),text.len());
        let snapshot=registry.snapshot("offline-probe",Instant::now()).unwrap();
        assert_eq!(snapshot.status,hongwai_director::SourceStatus::Disconnected);
        assert_eq!(snapshot.last_error.as_deref(),Some("auth_failed"));assert_eq!(backend.stop_count(),stops);
    }
    #[test]
    fn timed_out_destroy_stays_pending_until_cleanup_returns() {
        static RELEASE:AtomicBool=AtomicBool::new(false);
        unsafe extern "C" fn destroy(_: *mut c_void)->i32 {while !RELEASE.load(Ordering::Acquire) {std::thread::sleep(std::time::Duration::from_millis(2));}0}
        unsafe extern "C" fn create(_: *const HongwaiSessionConfigV1,_: *mut *mut c_void)->i32 {0}
        unsafe extern "C" fn headless()->i32 {1}
        let registry=Arc::new(SourceRegistry::default());registry.register(config()).unwrap();
        let mock=Arc::new(MockReceiverBackend::default());let pool=SessionPool::new(registry,Arc::new(FrameDistributor::new()),mock.clone(),None);
        let (id,_)=pool.connect("offline-probe").unwrap();
        let context=Box::new(CallbackContext {sink:mock.sink(id).unwrap(),expected_remote_display:2});
        let backend=RustDeskDllBackend {_module:HMODULE(0),abi_version:1,headless,create,destroy,connect_immediately:false,sessions:Mutex::new(HashMap::from([(id,SessionEntry::Active(Session {handle:1,context}))]))};
        assert_eq!(backend.stop_session(id),Err("destroy_in_progress".into()));
        for _ in 0..3 {assert_eq!(backend.stop_session(id),Err("destroy_in_progress".into()));}
        RELEASE.store(true,Ordering::Release);
        let started=Instant::now();
        while backend.stop_session(id).is_err() {assert!(started.elapsed()<std::time::Duration::from_secs(2));std::thread::sleep(std::time::Duration::from_millis(2));}
        assert!(backend.sessions.lock().unwrap().is_empty());
    }
    #[test]
    fn rejects_invalid_paths_before_loading() {
        for path in ["", "librustdesk.dll", "C:/hongwai-next/does-not-exist.dll"] {
            assert!(RustDeskDllBackend::load(path, "C:/hongwai-next", false).is_err());
        }
        assert!(absolute_existing(Path::new("relative-profile"),true).is_err());
        assert!(absolute_existing(Path::new("C:/hongwai-next/missing-profile"),true).is_err());
    }
    #[test]
    fn callback_validates_prefix_metadata_and_copies_borrowed_bytes() {
        let registry=Arc::new(SourceRegistry::default());registry.register(config()).unwrap();
        let frames=Arc::new(FrameDistributor::new());let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry,frames.clone(),backend.clone(),None);
        let (id,epoch)=pool.connect("offline-probe").unwrap();
        let mut context=Box::new(CallbackContext {sink:backend.sink(id).unwrap(),expected_remote_display:2});
        let user=(&mut *context as *mut CallbackContext).cast();
        let mut bytes=vec![1,2,3,255];
        let frame=HongwaiVideoFrameV1 {struct_size:std::mem::size_of::<HongwaiVideoFrameV1>() as u32,
            abi_version:1,session_id:id,session_epoch:epoch,remote_display:2,width:1,height:1,stride:4,
            pixel_format:1,data_ptr:bytes.as_ptr(),data_len:4};
        let mut invalid=frame;invalid.struct_size=4;on_frame(user,&invalid);
        let mut invalid=frame;invalid.abi_version=2;on_frame(user,&invalid);
        let mut invalid=frame;invalid.pixel_format=99;on_frame(user,&invalid);
        let mut invalid=frame;invalid.remote_display=3;on_frame(user,&invalid);
        let mut invalid=frame;invalid.data_ptr=std::ptr::null();on_frame(user,&invalid);
        let mut invalid=frame;invalid.session_epoch+=1;on_frame(user,&invalid);
        let mut invalid=frame;invalid.data_len=usize::MAX;on_frame(user,&invalid);
        on_frame(user,std::ptr::null());on_frame(std::ptr::null_mut(),&frame);
        assert!(frames.source_stats("offline-probe",Instant::now(),std::time::Duration::from_secs(1)).is_none());
        for pixel_format in 1..=4 {let mut valid=frame;valid.pixel_format=pixel_format;on_frame(user,&valid);}
        bytes.fill(0);
        let mut subscription=frames.subscribe("offline-probe","copy-check").unwrap();
        match subscription.poll_latest(Instant::now(),std::time::Duration::from_secs(1)) {
            hongwai_director::ConsumerFrameState::Fresh {frame,..} => {
                assert_eq!(frame.bytes,vec![1,2,3,255]);assert_eq!(frame.format,PixelFormat::Argb8);
            }, other => panic!("expected copied frame: {other:?}"),
        }
        assert_eq!(frames.source_stats("offline-probe",Instant::now(),std::time::Duration::from_secs(1)).unwrap().published_frames,4);
        pool.disconnect("offline-probe","done").unwrap();
        on_frame(user,&frame);
        assert_eq!(pool.metrics().stale_epoch_dropped,1);
    }
    #[test]
    fn real_dll_offline_probe() {
        let dll=Path::new("C:/hongwai-next/rustdesk-p0/target/debug/librustdesk.dll");
        if !dll.exists() {eprintln!("DLL probe skipped: DLL absent");return;}
        let profile=PathBuf::from(format!("C:/hongwai-next/director-runtime/target/dll-probe-{}-{}",
            std::process::id(),std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()));
        std::fs::create_dir_all(&profile).unwrap();
        let backend=Arc::new(RustDeskDllBackend::load(dll,&profile,false).unwrap());
        assert_eq!(backend.abi_version,1);assert!(backend.is_headless());
        let registry=Arc::new(SourceRegistry::default());registry.register(config()).unwrap();
        let frames=Arc::new(FrameDistributor::new());
        let pool=SessionPool::new(registry,frames.clone(),backend.clone(),None);
        let (id,_)=pool.connect("offline-probe").unwrap();
        assert_eq!(backend.sessions.lock().unwrap().len(),1);
        pool.disconnect("offline-probe","probe").unwrap();
        assert!(!backend.sessions.lock().unwrap().contains_key(&id));
        assert!(frames.source_stats("offline-probe",Instant::now(),std::time::Duration::from_secs(1)).is_none());
        drop(pool);drop(backend);std::fs::remove_dir_all(profile).unwrap();
    }
}
