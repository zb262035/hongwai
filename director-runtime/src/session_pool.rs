//! Single receiver per source, with callbacks fenced before stop or replacement.
//! Backend error strings are never forwarded: they may contain credentials.
use crate::credential_vault::CredentialVault;
use hongwai_director::{FrameDistributor, FrameInput, SourceConfig, SourceRegistry, SourceStatus, ConsumerFrameState};
use std::collections::HashMap;
use std::sync::{atomic::{AtomicU64,AtomicUsize,Ordering},Arc,Mutex};
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ReceiverStatusEvent { Connected, Fatal(&'static str), Ignored }
pub fn classify_receiver_status(kind: &str, text: &str) -> ReceiverStatusEvent {
    match kind {
        "connected" => ReceiverStatusEvent::Connected,
        "input-password" => ReceiverStatusEvent::Fatal("password_required"),
        "re-input-password" => ReceiverStatusEvent::Fatal("auth_failed"),
        "restarting" | "restarting-show" => ReceiverStatusEvent::Fatal("peer_restarting"),
        "error" => {
            let lower = text.to_lowercase();
            let code = if lower.contains("password") { "auth_failed" }
                else if lower.contains("display") { "remote_display_unavailable" }
                else if lower.contains("timeout") || lower.contains("timed out") { "connection_timeout" }
                else if ["reset", "closed", "eof"].iter().any(|s|lower.contains(s)) { "peer_disconnected" }
                else if ["refused", "unreachable", "direct"].iter().any(|s|lower.contains(s)) { "connection_refused" }
                else if ["rejected", "declined", "not allowed"].iter().any(|s|lower.contains(s)) { "peer_rejected" }
                else { "receiver_error" };
            ReceiverStatusEvent::Fatal(code)
        }
        _ => ReceiverStatusEvent::Ignored,
    }
}

pub type SessionPoolError = String;

pub trait ReceiverBackend:Send+Sync {
    fn start_session(&self,session_id:u64,session_epoch:u64,config:&SourceConfig,secret:Option<&str>,sink:FrameSink)->Result<(),String>;
    fn stop_session(&self,session_id:u64)->Result<(),String>;
}
#[derive(Clone,Copy)]
struct Active {id:u64,epoch:u64,remote_display:usize,failed:bool}
#[derive(Default)]
struct Sessions {active:HashMap<String,Active>,retiring:HashMap<String,Active>,epochs:HashMap<String,u64>}
pub struct SessionPoolInner {pub registry:Arc<SourceRegistry>,pub frames:Arc<FrameDistributor>,sessions:Mutex<Sessions>,stale_epoch_dropped:AtomicU64,wrong_display_dropped:AtomicU64}
impl SessionPoolInner {
    pub fn poll_source_for_render(&self, source_id: &str, consumer_id: &str, now: Instant) -> ConsumerFrameState {
        // Serialize snapshot and frame polling with session admission/fencing.
        // Lock order: sessions -> registry -> frames, as in push_frame.
        let sessions = self.sessions.lock().unwrap_or_else(|e| e.into_inner());
        let snapshot = match self.registry.snapshot(source_id, now) {
            Some(s) => s,
            None => return ConsumerFrameState::Waiting,
        };
        let active_live = sessions.active.get(source_id).map_or(false, |a| !a.failed);
        let force_stale = if snapshot.status == SourceStatus::Receiving && active_live {
            false
        } else if matches!(snapshot.status, SourceStatus::Connecting | SourceStatus::Connected) && active_live {
            return ConsumerFrameState::Waiting;
        } else {
            true
        };
        let stale_after = if force_stale { Duration::ZERO } else { Duration::MAX };
        let state = self.frames.subscribe(source_id, consumer_id)
            .map(|mut sub| sub.poll_latest(now, stale_after))
            .unwrap_or(ConsumerFrameState::Waiting);
        // Retain the guard through polling, including the zero-age stale conversion.
        let state = match state {
            ConsumerFrameState::Fresh { frame, .. } | ConsumerFrameState::Unchanged { frame } if force_stale => ConsumerFrameState::Stale {
                frame_seq: frame.frame_seq,
                age_ms: now.saturating_duration_since(frame.received_at).as_millis().min(u64::MAX as u128) as u64,
                last_frame: frame,
            },
            state => state,
        };
        drop(sessions);
        state
    }
}
#[derive(Clone)]
pub struct FrameSink {pub source_id:String,pub session_id:u64,pub session_epoch:u64,inner:Arc<SessionPoolInner>}
impl FrameSink {
    pub fn report_status(&self, kind: &str, text: &str, now: Instant) -> bool {
        let mut sessions = self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
        let s = match sessions.active.get_mut(&self.source_id) {
            Some(s) if s.id == self.session_id && s.epoch == self.session_epoch => s,
            _ => return false,
        };
        match classify_receiver_status(kind, text) {
            ReceiverStatusEvent::Connected => {
                if !s.failed && self.inner.registry.snapshot(&self.source_id, now).map_or(false, |s|s.status == SourceStatus::Connecting) {
                    let _ = self.inner.registry.mark_connected(&self.source_id);
                }
            }
            ReceiverStatusEvent::Fatal(code) => {
                s.failed = true;
                let _ = self.inner.registry.mark_disconnected(&self.source_id, Some(code.into()), now, 0.0);
                eprintln!("{}", serde_json::json!({"event":"receiver_status","source_id":self.source_id,"status":code}));
            }
            ReceiverStatusEvent::Ignored => {}
        }
        true
    }

    pub fn push_frame(&self,input:FrameInput,now:Instant)->bool {
        // Keep the admission guard until publication and registry update finish.
        // disconnect cannot return having fenced a callback that later publishes.
        let sessions=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
        match sessions.active.get(&self.source_id) {
            Some(s) if s.id==self.session_id && s.epoch==self.session_epoch=>{
                if s.failed {self.inner.stale_epoch_dropped.fetch_add(1,Ordering::Relaxed);return false}
                if s.remote_display!=input.remote_display {self.inner.wrong_display_dropped.fetch_add(1,Ordering::Relaxed);return false}
            },_=>{self.inner.stale_epoch_dropped.fetch_add(1,Ordering::Relaxed);return false},
        }
        if self.inner.registry.snapshot(&self.source_id,now).is_none() {return false}
        match self.inner.frames.publish(&self.source_id,input,now) {
            Ok(frame)=>self.inner.registry.mark_frame_received(&self.source_id,frame.frame_seq,now).is_ok(),Err(_)=>false,
        }
    }
}
#[derive(Debug,Clone,Copy,Default,PartialEq,Eq)]
pub struct SessionPoolMetrics {pub stale_epoch_dropped:u64,pub wrong_display_dropped:u64}
pub struct SessionPool {
    pub inner:Arc<SessionPoolInner>,backend:Arc<dyn ReceiverBackend>,vault:Option<Arc<CredentialVault>>,
    operations:Mutex<HashMap<String,Arc<Mutex<()>>>>,
}
impl SessionPool {
    pub fn new(registry:Arc<SourceRegistry>,frames:Arc<FrameDistributor>,backend:Arc<dyn ReceiverBackend>,vault:Option<Arc<CredentialVault>>)->Self {
        Self {inner:Arc::new(SessionPoolInner {registry,frames,sessions:Mutex::new(Sessions::default()),stale_epoch_dropped:AtomicU64::new(0),wrong_display_dropped:AtomicU64::new(0)}),backend,vault,operations:Mutex::new(HashMap::new())}
    }
    pub fn metrics(&self)->SessionPoolMetrics {SessionPoolMetrics {stale_epoch_dropped:self.inner.stale_epoch_dropped.load(Ordering::Relaxed),wrong_display_dropped:self.inner.wrong_display_dropped.load(Ordering::Relaxed)}}
    fn operation(&self,id:&str)->Arc<Mutex<()>> {self.operations.lock().unwrap_or_else(|e|e.into_inner()).entry(id.into()).or_default().clone()}
    pub fn connect(&self,source_id:&str)->Result<(u64,u64),String> {
        let operation=self.operation(source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        let failed={
            let sessions=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            if let Some(s)=sessions.active.get(source_id) {if !s.failed {return Ok((s.id,s.epoch))}}
            if sessions.retiring.contains_key(source_id) {return Err("session_stop_pending".into())}
            sessions.active.contains_key(source_id)
        };
        if failed {self.disconnect_locked(source_id)?;}
        let snapshot=self.inner.registry.snapshot(source_id,Instant::now()).ok_or("source_not_found")?;
        let config=SourceConfig {source_id:snapshot.source_id,alias:snapshot.alias,endpoint:snapshot.endpoint};
        let secret=match &config.endpoint.credential_ref {
            Some(reference)=>Some(self.vault.as_ref().ok_or("credential_vault_unavailable")?.get(reference).map_err(|_|"credential_unavailable")?.ok_or("credential_not_found")?),None=>None,
        };
        static NEXT:AtomicU64=AtomicU64::new(1);let id=NEXT.fetch_add(1,Ordering::Relaxed);
        let epoch={let mut s=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            let epoch=s.epochs.entry(source_id.into()).or_default();*epoch=epoch.checked_add(1).ok_or("session_epoch_exhausted")?;let epoch=*epoch;
            s.active.insert(source_id.into(),Active {id,epoch,remote_display:config.endpoint.remote_display,failed:false});epoch};
        if self.inner.registry.mark_connecting(source_id).is_err() {
            self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).active.remove(source_id);
            return Err("source_not_found".into());
        }
        let sink=FrameSink {source_id:source_id.into(),session_id:id,session_epoch:epoch,inner:self.inner.clone()};
        if self.backend.start_session(id,epoch,&config,secret.as_deref(),sink).is_err() {
            let active=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).active.remove(source_id);
            if self.backend.stop_session(id).is_err() {if let Some(active)=active {self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).retiring.insert(source_id.into(),active);}}
            let _=self.inner.registry.mark_disconnected(source_id,Some("backend_start_failed".into()),Instant::now(),0.0);return Err("backend_start_failed".into())
        }
        {
            let sessions=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            if sessions.active.get(source_id).map_or(false,|s|s.id==id && s.epoch==epoch && !s.failed)
                && self.inner.registry.snapshot(source_id,Instant::now()).map_or(false,|s|s.status==SourceStatus::Connecting) {
                let _=self.inner.registry.mark_connected(source_id);
            }
        }
        Ok((id,epoch))
    }
    // The callback owns config locking, unregister, durable persistence and
    // rollback. The source lifecycle lock spans teardown and that transaction.
    pub fn remove_source<F,E>(&self,source_id:&str,_reason:&str,on_removed_under_config_lock:F)->Result<(),SessionPoolError>
    where F:FnOnce()->Result<(),E> {
        let operation=self.operation(source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        self.disconnect_locked(source_id)?;
        if on_removed_under_config_lock().is_err() { return Err("source_persist_failed".into()); }
        self.inner.frames.remove_source(source_id);Ok(())
    }
    pub fn disconnect(&self,source_id:&str,_reason:&str)->Result<(),String> {
        let operation=self.operation(source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        self.disconnect_locked(source_id)
    }
    fn disconnect_locked(&self,source_id:&str)->Result<(),String> {
        let active={let mut s=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            let epoch=s.epochs.entry(source_id.into()).or_default();*epoch=epoch.saturating_add(1);
            s.active.remove(source_id).or_else(||s.retiring.remove(source_id))};
        // Publish the fence and disconnected status before potentially slow teardown.
        self.inner.registry.mark_disconnected(source_id,Some("session_disconnected".into()),Instant::now(),0.0).map_err(|_|"source_not_found")?;
        let failed=active.map_or(false,|a| {
            if self.backend.stop_session(a.id).is_err() {self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).retiring.insert(source_id.into(),a);true} else {false}
        });
        if failed {Err("backend_stop_failed".into())} else {Ok(())}
    }
}
impl Drop for SessionPool {
    fn drop(&mut self) {
        let sessions={let mut s=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());let mut values=s.active.drain().map(|(_,v)|v).collect::<Vec<_>>();values.extend(s.retiring.drain().map(|(_,v)|v));values};
        for session in sessions {let _=self.backend.stop_session(session.id);}
    }
}
#[derive(Default)]
pub struct MockReceiverBackend {starts:AtomicUsize,stops:AtomicUsize,sinks:Mutex<HashMap<u64,FrameSink>>}
impl MockReceiverBackend {
    pub fn start_count(&self)->usize {self.starts.load(Ordering::SeqCst)}
    pub fn stop_count(&self)->usize {self.stops.load(Ordering::SeqCst)}
    pub fn sink(&self,id:u64)->Option<FrameSink> {self.sinks.lock().unwrap_or_else(|e|e.into_inner()).get(&id).cloned()}
}
impl ReceiverBackend for MockReceiverBackend {
    fn start_session(&self,id:u64,_epoch:u64,_config:&SourceConfig,_secret:Option<&str>,sink:FrameSink)->Result<(),String> {
        self.starts.fetch_add(1,Ordering::SeqCst);self.sinks.lock().unwrap_or_else(|e|e.into_inner()).insert(id,sink);Ok(())
    }
    fn stop_session(&self,id:u64)->Result<(),String> {self.stops.fetch_add(1,Ordering::SeqCst);self.sinks.lock().unwrap_or_else(|e|e.into_inner()).remove(&id);Ok(())}
}

#[cfg(test)]
mod tests {
    use super::*;
    use hongwai_director::{PixelFormat,SourceEndpoint};
    fn input()->FrameInput {FrameInput {remote_display:2,width:1,height:1,stride:4,format:PixelFormat::Bgra8,bytes:vec![0,0,255,255]}}
    #[test]
    fn status_codes_are_allowlisted() {
        for (text,code) in [("PASSWORD fake-secret","auth_failed"),("display secret","remote_display_unavailable"),("timed out","connection_timeout"),("timeout","connection_timeout"),("reset","peer_disconnected"),("closed","peer_disconnected"),("eof","peer_disconnected"),("direct","connection_refused"),("refused","connection_refused"),("unreachable","connection_refused"),("rejected","peer_rejected"),("declined","peer_rejected"),("not allowed","peer_rejected"),("fake-secret","receiver_error")] {
            assert_eq!(classify_receiver_status("error",text),ReceiverStatusEvent::Fatal(code));
        }
        assert_eq!(classify_receiver_status("input-password","secret"),ReceiverStatusEvent::Fatal("password_required"));
        assert_eq!(classify_receiver_status("re-input-password","Do you want to enter again?"),ReceiverStatusEvent::Fatal("auth_failed"));
        for kind in ["success","message",""] {assert_eq!(classify_receiver_status(kind,"password secret"),ReceiverStatusEvent::Ignored);}
        for kind in ["restarting","restarting-show"] {assert_eq!(classify_receiver_status(kind,"secret"),ReceiverStatusEvent::Fatal("peer_restarting"));}
    }
    #[test]
    fn fatal_fences_frames_reconnects_and_retains_live_static_frames() {
        let registry=Arc::new(SourceRegistry::default());let frames=Arc::new(FrameDistributor::new());
        registry.register(SourceConfig {source_id:"s".into(),alias:"s".into(),endpoint:SourceEndpoint {host:"sender".into(),remote_display:2,..Default::default()}}).unwrap();
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry.clone(),frames.clone(),backend.clone(),None);
        let (id,epoch)=pool.connect("s").unwrap();let sink=backend.sink(id).unwrap();let now=Instant::now();
        assert!(sink.push_frame(input(),now));let later=now+Duration::from_secs(11);
        assert!(matches!(pool.inner.poll_source_for_render("s","test",later),ConsumerFrameState::Fresh{..}));
        assert!(sink.report_status("error","PASSWORD fake-secret",later));
        let snapshot=registry.snapshot("s",later).unwrap();assert_eq!(snapshot.status,SourceStatus::Disconnected);
        assert_eq!(snapshot.last_error.as_deref(),Some("auth_failed"));
        assert_eq!(backend.stop_count(),0);
        assert!(!sink.push_frame(input(),later));assert_eq!(pool.metrics().stale_epoch_dropped,1);
        assert!(sink.report_status("connected","",later));assert_eq!(registry.snapshot("s",later).unwrap().status,SourceStatus::Disconnected);
        assert!(matches!(pool.inner.poll_source_for_render("s","test",later),ConsumerFrameState::Stale{..}));
        assert!(matches!(pool.inner.poll_source_for_render("s","same-instant",now),ConsumerFrameState::Stale { age_ms: 0, last_frame, .. } if last_frame.received_at == now));
        let (new_id,new_epoch)=pool.connect("s").unwrap();assert_ne!(id,new_id);assert!(new_epoch>epoch);
        assert_eq!(backend.stop_count(),1);assert_eq!(backend.start_count(),2);
        assert!(!sink.report_status("error","password secret",later));
        assert!(!sink.report_status("connected","",later));
        assert_eq!(registry.snapshot("s",later).unwrap().status,SourceStatus::Connected);
        assert!(matches!(pool.inner.poll_source_for_render("unknown","test",later),ConsumerFrameState::Waiting));
    }
    #[test]
    fn restart_statuses_fence_frames_and_allow_reconnect() {
        for kind in ["restarting", "restarting-show"] {
            let registry=Arc::new(SourceRegistry::default());let frames=Arc::new(FrameDistributor::new());
            registry.register(SourceConfig {source_id:"s".into(),alias:"s".into(),endpoint:SourceEndpoint {host:"sender".into(),remote_display:2,..Default::default()}}).unwrap();
            let backend=Arc::new(MockReceiverBackend::default());
            let pool=SessionPool::new(registry.clone(),frames.clone(),backend.clone(),None);
            let (id,epoch)=pool.connect("s").unwrap();let old=backend.sink(id).unwrap();let now=Instant::now();
            assert!(old.push_frame(input(),now));
            assert!(old.report_status(kind,"fake-secret",now));
            let snapshot=registry.snapshot("s",now).unwrap();
            assert_eq!(snapshot.status,SourceStatus::Disconnected);
            assert_eq!(snapshot.last_error.as_deref(),Some("peer_restarting"));
            assert!(!old.push_frame(input(),now));
            let (new_id,new_epoch)=pool.connect("s").unwrap();
            assert_ne!(id,new_id);assert!(new_epoch>epoch);
            assert_eq!(backend.stop_count(),1);assert_eq!(backend.start_count(),2);
            assert!(!old.push_frame(input(),now));
            assert!(!old.report_status("connected","",now));
            assert_eq!(registry.snapshot("s",now).unwrap().status,SourceStatus::Connected);
            assert!(matches!(pool.inner.poll_source_for_render("s","restart",now),ConsumerFrameState::Waiting));
            assert!(backend.sink(new_id).unwrap().push_frame(input(),now));
            assert!(matches!(pool.inner.poll_source_for_render("s","restart",now),ConsumerFrameState::Fresh {..}));
        }
    }
    #[test]
    fn reconnect_waits_for_a_frame_from_the_new_session() {
        let registry=Arc::new(SourceRegistry::default());let frames=Arc::new(FrameDistributor::new());
        registry.register(SourceConfig {source_id:"s".into(),alias:"s".into(),endpoint:SourceEndpoint {host:"sender".into(),remote_display:2,..Default::default()}}).unwrap();
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry.clone(),frames.clone(),backend.clone(),None);
        let (id,_)=pool.connect("s").unwrap();let now=Instant::now();
        assert!(backend.sink(id).unwrap().push_frame(input(),now));
        assert!(matches!(pool.inner.poll_source_for_render("s","render",now),ConsumerFrameState::Fresh {..}));
        pool.disconnect("s","test").unwrap();
        let (new_id,_)=pool.connect("s").unwrap();
        assert_eq!(registry.snapshot("s",now).unwrap().status,SourceStatus::Connected);
        for consumer in ["render", "new-consumer"] {
            assert!(matches!(pool.inner.poll_source_for_render("s",consumer,now),ConsumerFrameState::Waiting));
        }
        registry.mark_connecting("s").unwrap();
        assert!(matches!(pool.inner.poll_source_for_render("s","render",now),ConsumerFrameState::Waiting));
        let sink=backend.sink(new_id).unwrap();
        let mut wrong=input();wrong.remote_display=99;
        assert!(!sink.push_frame(wrong,now));
        assert!(matches!(pool.inner.poll_source_for_render("s","render",now),ConsumerFrameState::Waiting));
        assert!(sink.push_frame(input(),now));
        assert!(matches!(pool.inner.poll_source_for_render("s","render",now),ConsumerFrameState::Fresh { frame, .. } if frame.frame_seq == 2));
    }
    #[test]
    fn render_poll_waits_for_session_fence_and_reconnect() {
        use std::sync::mpsc;
        let registry=Arc::new(SourceRegistry::default());
        registry.register(SourceConfig {source_id:"s".into(),alias:"s".into(),endpoint:SourceEndpoint {host:"sender".into(),remote_display:2,..Default::default()}}).unwrap();
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry.clone(),Arc::new(FrameDistributor::new()),backend.clone(),None);
        let (id,_)=pool.connect("s").unwrap();let now=Instant::now();
        assert!(backend.sink(id).unwrap().push_frame(input(),now));
        let mut sessions=pool.inner.sessions.lock().unwrap();
        let (started_tx,started_rx)=mpsc::channel();
        let (result_tx,result_rx)=mpsc::channel();
        let inner=pool.inner.clone();
        let render=std::thread::spawn(move || {
            started_tx.send(()).unwrap();
            result_tx.send(inner.poll_source_for_render("s","racing-render",now)).unwrap();
        });
        started_rx.recv().unwrap();
        // Receiving and the retained frame are both visible, but polling must block.
        assert!(matches!(result_rx.recv_timeout(Duration::from_millis(50)),Err(mpsc::RecvTimeoutError::Timeout)));
        // Apply the disconnect admission fence while the render is queued.
        sessions.active.remove("s");
        registry.mark_disconnected("s",Some("session_disconnected".into()),now,0.0).unwrap();
        drop(sessions);
        assert!(matches!(result_rx.recv_timeout(Duration::from_secs(5)).unwrap(),ConsumerFrameState::Stale { age_ms:0,.. }));
        render.join().unwrap();
        // Complete real teardown/reconnect without publishing a new frame.
        backend.stop_session(id).unwrap();
        pool.disconnect("s","test").unwrap();
        pool.connect("s").unwrap();
        for status in [SourceStatus::Connecting,SourceStatus::Connected] {
            if status==SourceStatus::Connecting {registry.mark_connecting("s").unwrap();}
            else {registry.mark_connected("s").unwrap();}
            let inner=pool.inner.clone();
            std::thread::spawn(move || {
                for _ in 0..100 {
                    assert!(matches!(inner.poll_source_for_render("s","racing-render",now),ConsumerFrameState::Waiting));
                }
            }).join().unwrap();
        }
    }
    #[test]
    fn removal_serializes_reconnect_and_rolls_back_persistence_failure() {
        let registry=Arc::new(SourceRegistry::default());
        registry.register(SourceConfig {source_id:"s".into(),alias:"s".into(),endpoint:SourceEndpoint {host:"sender".into(),remote_display:2,..Default::default()}}).unwrap();
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=Arc::new(SessionPool::new(registry.clone(),Arc::new(FrameDistributor::new()),backend.clone(),None));
        let (id,_)=pool.connect("s").unwrap();let old=backend.sink(id).unwrap();
        assert!(pool.remove_source("s","test",||Err::<(),_>(())).is_err());
        assert!(registry.snapshot("s",Instant::now()).is_some());assert!(!old.push_frame(input(),Instant::now()));
        pool.connect("s").unwrap();
        let (entered_tx,entered_rx)=std::sync::mpsc::channel();let (release_tx,release_rx)=std::sync::mpsc::channel();
        let removal={let pool=pool.clone();std::thread::spawn(move||pool.remove_source("s","test",|| {entered_tx.send(()).unwrap();release_rx.recv().unwrap();pool.inner.registry.unregister("s").unwrap();Ok::<_,()>(())}))};
        entered_rx.recv().unwrap();
        let reconnect={let pool=pool.clone();std::thread::spawn(move||pool.connect("s"))};
        assert!(!reconnect.is_finished());release_tx.send(()).unwrap();removal.join().unwrap().unwrap();
        assert_eq!(reconnect.join().unwrap(),Err("source_not_found".into()));
        assert_eq!(backend.start_count(),backend.stop_count());assert!(pool.inner.sessions.lock().unwrap().active.is_empty());
    }
    #[test]
    fn concurrent_connect_is_single_and_stale_callbacks_are_fenced() {
        let registry=Arc::new(SourceRegistry::default());let frames=Arc::new(FrameDistributor::new());
        registry.register(SourceConfig {source_id:"s".into(),alias:"s".into(),endpoint:SourceEndpoint {host:"sender".into(),remote_display:2,..Default::default()}}).unwrap();
        let backend=Arc::new(MockReceiverBackend::default());let pool=Arc::new(SessionPool::new(registry,frames.clone(),backend.clone(),None));
        let threads:Vec<_>=(0..8).map(|_|{let p=pool.clone();std::thread::spawn(move||p.connect("s").unwrap())}).collect();
        let ids:Vec<_>=threads.into_iter().map(|t|t.join().unwrap()).collect();assert!(ids.iter().all(|id|*id==ids[0]));assert_eq!(backend.start_count(),1);
        let old=backend.sink(ids[0].0).unwrap();assert!(old.push_frame(input(),Instant::now()));pool.disconnect("s","test").unwrap();
        let fresh=pool.connect("s").unwrap();assert!(fresh.1>ids[0].1);assert!(!old.push_frame(input(),Instant::now()));
        assert_eq!(frames.source_stats("s",Instant::now(),std::time::Duration::from_secs(2)).unwrap().published_frames,1);
        let sink=backend.sink(fresh.0).unwrap();let mut wrong=input();wrong.remote_display=99;assert!(!sink.push_frame(wrong,Instant::now()));
        assert_eq!(pool.metrics(),SessionPoolMetrics {stale_epoch_dropped:1,wrong_display_dropped:1});
        drop(pool);assert!(!sink.push_frame(input(),Instant::now()));
    }
    #[test]
    fn reconnect_storm_and_disconnect_release_every_session() {
        let registry=Arc::new(SourceRegistry::default());
        registry.register(SourceConfig {source_id:"s".into(),alias:"s".into(),endpoint:SourceEndpoint {host:"sender".into(),remote_display:2,..Default::default()}}).unwrap();
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=Arc::new(SessionPool::new(registry,Arc::new(FrameDistributor::new()),backend.clone(),None));
        let threads:Vec<_>=(0..8).map(|_| {let pool=pool.clone();std::thread::spawn(move || {
            for _ in 0..100 {pool.connect("s").unwrap();pool.disconnect("s","storm").unwrap();}
        })}).collect();
        for thread in threads {thread.join().unwrap();}
        assert_eq!(backend.start_count(),backend.stop_count());
        assert!(backend.sinks.lock().unwrap().is_empty());
        assert!(pool.inner.sessions.lock().unwrap().active.is_empty());
        let (id,_)=pool.connect("s").unwrap();let sink=backend.sink(id).unwrap();
        pool.disconnect("s","done").unwrap();
        assert!(!sink.push_frame(input(),Instant::now()));
        assert_eq!(pool.metrics().stale_epoch_dropped,1);
        assert!(backend.sinks.lock().unwrap().is_empty());
        pool.disconnect("s","again").unwrap();
        assert_eq!(backend.start_count(),backend.stop_count());
    }

}
