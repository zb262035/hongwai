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
        "cast_stream_closed" => ReceiverStatusEvent::Fatal("cast_stream_closed"),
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
#[derive(Debug,Clone,Copy,PartialEq,Eq)]
pub enum BackendKind { Pull, LanCast }
static NEXT:AtomicU64=AtomicU64::new(1);
fn identity()->u64 { NEXT.fetch_add(1,Ordering::SeqCst) }
#[derive(Clone,Copy)]
struct Active {backend:BackendKind,id:u64,epoch:u64,remote_display:usize,failed:bool}
#[derive(Default)]
struct Sessions {active:HashMap<String,Active>,retiring:HashMap<u64,(String,Active)>,epochs:HashMap<String,u64>}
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
    pub inner:Arc<SessionPoolInner>,backend:Arc<dyn ReceiverBackend>,push_backend:Mutex<Option<Arc<dyn ReceiverBackend>>>,vault:Option<Arc<CredentialVault>>,
    operations:Mutex<HashMap<String,Arc<Mutex<()>>>>,
}
impl SessionPool {
    pub fn new(registry:Arc<SourceRegistry>,frames:Arc<FrameDistributor>,backend:Arc<dyn ReceiverBackend>,vault:Option<Arc<CredentialVault>>)->Self {
        Self {inner:Arc::new(SessionPoolInner {registry,frames,sessions:Mutex::new(Sessions::default()),stale_epoch_dropped:AtomicU64::new(0),wrong_display_dropped:AtomicU64::new(0)}),backend,push_backend:Mutex::new(None),vault,operations:Mutex::new(HashMap::new())}
    }
    pub fn set_push_backend(&self, backend:Arc<dyn ReceiverBackend>) {
        *self.push_backend.lock().unwrap_or_else(|e|e.into_inner())=Some(backend);
    }
    pub fn with_push_backend(self, backend:Arc<dyn ReceiverBackend>)->Self {self.set_push_backend(backend);self}
    fn stop_record(&self, record:Active)->Result<(),String> {
        let backend=match record.backend {BackendKind::Pull=>self.backend.clone(),BackendKind::LanCast=>self.push_backend.lock().unwrap_or_else(|e|e.into_inner()).clone().ok_or("cast_backend_unavailable")?};
        backend.stop_session(record.id)
    }
    /// A candidate has no admission to the active frame stream until promotion.
    pub fn publisher_candidate(&self,source_id:&str)->FrameSink {
        FrameSink {source_id:source_id.into(),session_id:identity(),session_epoch:identity(),inner:self.inner.clone()}
    }
    /// Called only after the decoder has validated a complete first frame.
    pub fn promote_publisher(&self,sink:&FrameSink,first_frame:FrameInput,now:Instant)->Result<(),String> {
        if !Arc::ptr_eq(&sink.inner,&self.inner) {return Err("invalid_candidate".into());}
        if first_frame.remote_display != 0 || first_frame.format.min_buffer_len(first_frame.width,first_frame.height,first_frame.stride).map_or(true,|len|first_frame.bytes.len()<len) {return Err("invalid_cast_frame".into());}
        let operation=self.operation(&sink.source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        if self.push_backend.lock().unwrap_or_else(|e|e.into_inner()).is_none() {return Err("cast_backend_unavailable".into());}
        if self.inner.registry.snapshot(&sink.source_id,Instant::now()).is_none() {return Err("source_not_found".into());}
        let old={let mut sessions=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            if sessions.epochs.get(&sink.source_id).map_or(false,|epoch|*epoch>=sink.session_epoch) {return Err("stale_candidate".into());}
            sessions.epochs.insert(sink.source_id.clone(),sink.session_epoch);
            let old=sessions.active.insert(sink.source_id.clone(),Active {backend:BackendKind::LanCast,id:sink.session_id,epoch:sink.session_epoch,remote_display:0,failed:false});
            let frame=self.inner.frames.publish(&sink.source_id,first_frame,now).map_err(|_|"invalid_cast_frame")?;
            self.inner.registry.mark_frame_received(&sink.source_id,frame.frame_seq,now).map_err(|_|"source_not_found")?;old};
        if let Some(old)=old {if self.stop_record(old).is_err() {self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).retiring.insert(old.id,(sink.source_id.clone(),old));}}
        Ok(())
    }
    pub fn metrics(&self)->SessionPoolMetrics {SessionPoolMetrics {stale_epoch_dropped:self.inner.stale_epoch_dropped.load(Ordering::Relaxed),wrong_display_dropped:self.inner.wrong_display_dropped.load(Ordering::Relaxed)}}
    fn operation(&self,id:&str)->Arc<Mutex<()>> {self.operations.lock().unwrap_or_else(|e|e.into_inner()).entry(id.into()).or_default().clone()}
    pub fn connect(&self,source_id:&str)->Result<(u64,u64),String> {
        let operation=self.operation(source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        let failed={
            let sessions=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            if let Some(s)=sessions.active.get(source_id) {if !s.failed && s.backend==BackendKind::Pull {return Ok((s.id,s.epoch))}}
            if sessions.retiring.values().any(|(source,_)|source==source_id) {return Err("session_stop_pending".into())}
            sessions.active.contains_key(source_id)
        };
        if failed {self.disconnect_locked(source_id)?;}
        let snapshot=self.inner.registry.snapshot(source_id,Instant::now()).ok_or("source_not_found")?;
        let config=SourceConfig {source_id:snapshot.source_id,alias:snapshot.alias,endpoint:snapshot.endpoint};
        let secret=match &config.endpoint.credential_ref {
            Some(reference) if reference=="__cast_passphrase__"=>return Err("reserved_credential_ref".into()),
            Some(reference)=>Some(self.vault.as_ref().ok_or("credential_vault_unavailable")?.get(reference).map_err(|_|"credential_unavailable")?.ok_or("credential_not_found")?),None=>None,
        };
        let id=identity();
        let epoch={let mut s=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            let epoch=s.epochs.entry(source_id.into()).or_default();*epoch=identity();let epoch=*epoch;
            s.active.insert(source_id.into(),Active {backend:BackendKind::Pull,id,epoch,remote_display:config.endpoint.remote_display,failed:false});epoch};
        if self.inner.registry.mark_connecting(source_id).is_err() {
            self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).active.remove(source_id);
            return Err("source_not_found".into());
        }
        let sink=FrameSink {source_id:source_id.into(),session_id:id,session_epoch:epoch,inner:self.inner.clone()};
        if self.backend.start_session(id,epoch,&config,secret.as_deref(),sink).is_err() {
            let active=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).active.remove(source_id);
            if self.backend.stop_session(id).is_err() {if let Some(active)=active {self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).retiring.insert(active.id,(source_id.into(),active));}}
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
    /// operation -> config lock. Caller supplies the shared configuration lock.
    pub fn update_source<F,E>(&self, source_id:&str, new_config:SourceConfig, config_lock:&Mutex<()>, persist_under_config_lock:F)->Result<bool,SessionPoolError>
    where F:FnOnce()->Result<(),E> {
        let operation=self.operation(source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        let _config=config_lock.lock().unwrap_or_else(|e|e.into_inner());
        let old=self.inner.registry.snapshot(source_id,Instant::now()).ok_or("source_not_found")?;
        if new_config.source_id!=source_id || new_config.endpoint.host.trim().is_empty() || new_config.endpoint.port==0 {return Err("invalid_source".into());}
        let disconnected=old.endpoint!=new_config.endpoint && self.active_session(source_id).map_or(false,|(kind,_,_)|kind==BackendKind::Pull);
        if disconnected {self.disconnect_locked(source_id)?;}
        let previous=self.inner.registry.update(new_config).map_err(|_|"invalid_source")?;
        if persist_under_config_lock().is_err() {
            self.inner.registry.update(previous).expect("config lock protects rollback");
            return Err("source_persist_failed".into());
        }
        Ok(disconnected)
    }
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
    pub fn active_session(&self,source_id:&str)->Option<(BackendKind,u64,u64)> {
        self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).active.get(source_id).map(|s|(s.backend,s.id,s.epoch))
    }
    pub fn disconnect_if_current(&self,source_id:&str,id:u64)->Result<(),String> {
        let operation=self.operation(source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        let current=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).active.get(source_id).map_or(false,|s|s.id==id);
        if current {self.disconnect_locked(source_id)}else{Ok(())}
    }
    pub fn disconnect_backend(&self,source_id:&str,backend:BackendKind)->Result<(),String> {
        let operation=self.operation(source_id);let _operation=operation.lock().unwrap_or_else(|e|e.into_inner());
        let matches=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).active.get(source_id).map_or(false,|s|s.backend==backend);
        if matches {self.disconnect_locked(source_id)}else{Ok(())}
    }
    fn disconnect_locked(&self,source_id:&str)->Result<(),String> {
        let records={let mut s=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            s.epochs.insert(source_id.into(),identity());
            let mut records:Vec<_>=s.active.remove(source_id).into_iter().collect();
            let ids:Vec<_>=s.retiring.iter().filter(|(_, (source,_))|source==source_id).map(|(id,_)|*id).collect();
            for id in ids {if let Some((_,record))=s.retiring.remove(&id){records.push(record);}}records};
        let found=self.inner.registry.mark_disconnected(source_id,Some("session_disconnected".into()),Instant::now(),0.0).is_ok();
        let mut failed=false;
        for record in records {if self.stop_record(record).is_err() {self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner()).retiring.insert(record.id,(source_id.into(),record));failed=true;}}
        if !found {Err("source_not_found".into())}else if failed {Err("backend_stop_failed".into())}else{Ok(())}

    }
}
impl Drop for SessionPool {
    fn drop(&mut self) {
        let sessions={let mut s=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());let mut values=s.active.drain().map(|(_,v)|v).collect::<Vec<_>>();values.extend(s.retiring.drain().map(|(_,(_,v))|v));values};
        for session in sessions {let _=self.stop_record(session);}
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
    fn cast_frame()->FrameInput {let mut frame=input();frame.remote_display=0;frame}
    #[test]
    fn update_preserves_alias_connection_rolls_back_and_protects_cast() {
        let registry=Arc::new(SourceRegistry::default());
        let mut c=SourceConfig{source_id:"s".into(),alias:"old".into(),endpoint:SourceEndpoint{host:"sender".into(),remote_display:2,..Default::default()}};
        registry.register(c.clone()).unwrap();let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry.clone(),Arc::new(FrameDistributor::new()),backend.clone(),None).with_push_backend(Arc::new(MockReceiverBackend::default()));
        let lock=Mutex::new(());let (id,_)=pool.connect("s").unwrap();
        backend.sink(id).unwrap().push_frame(input(),Instant::now());
        c.alias="new".into();assert!(!pool.update_source("s",c.clone(),&lock,||Ok::<_,()>(())).unwrap());
        assert_eq!(pool.active_session("s").unwrap().1,id);assert_eq!(registry.snapshot("s",Instant::now()).unwrap().last_frame_seq,1);
        c.endpoint.host="other".into();c.endpoint.port=22222;
        assert!(pool.update_source("s",c.clone(),&lock,||Ok::<_,()>(())).unwrap());assert_eq!(backend.stop_count(),1);
        assert_eq!(registry.snapshot("s",Instant::now()).unwrap().source_id,"s");
        let previous=c.clone();c.alias="failed".into();assert_eq!(pool.update_source("s",c.clone(),&lock,||Err::<(),_>(())).unwrap_err(),"source_persist_failed");
        assert_eq!(registry.snapshot("s",Instant::now()).unwrap().alias,previous.alias);
        let candidate=pool.publisher_candidate("s");pool.promote_publisher(&candidate,cast_frame(),Instant::now()).unwrap();
        c.endpoint.remote_display=3;assert!(!pool.update_source("s",c.clone(),&lock,||Ok::<_,()>(())).unwrap());
        assert_eq!(pool.active_session("s").unwrap().0,BackendKind::LanCast);assert!(candidate.push_frame(cast_frame(),Instant::now()));
        assert_eq!(pool.update_source("missing",c,&lock,||Ok::<_,()>(())).unwrap_err(),"source_not_found");
    }
    #[test]
    fn cast_cross_backend_replacement_fences_old_callbacks_and_retains_source() {
        let registry=Arc::new(SourceRegistry::default());let frames=Arc::new(FrameDistributor::new());
        let config=SourceConfig{source_id:"s".into(),alias:"original".into(),endpoint:SourceEndpoint{host:"sender".into(),remote_display:2,..Default::default()}};
        registry.register(config.clone()).unwrap();let pull=Arc::new(MockReceiverBackend::default());let push=Arc::new(MockReceiverBackend::default());
        let pool=Arc::new(SessionPool::new(registry.clone(),frames,pull.clone(),None).with_push_backend(push.clone()));
        let (id,epoch)=pool.connect("s").unwrap();let old=pull.sink(id).unwrap();assert!(old.push_frame(input(),Instant::now()));
        let candidate=pool.publisher_candidate("s");assert!(candidate.session_epoch>epoch);
        assert!(!candidate.push_frame(input(),Instant::now()));assert!(old.push_frame(input(),Instant::now()));
        pool.promote_publisher(&candidate,cast_frame(),Instant::now()).unwrap();assert_eq!(pull.stop_count(),1);
        assert!(!old.report_status("error","password secret",Instant::now()));assert!(!old.push_frame(input(),Instant::now()));
        let frame=|| {let mut frame=input();frame.remote_display=0;frame};assert!(candidate.push_frame(frame(),Instant::now()));
        // Concurrent pull reconnect and candidate replacement serialize per source.
        let next=pool.publisher_candidate("s");
        let p=pool.clone();let t=std::thread::spawn(move||p.connect("s"));
        let _=pool.promote_publisher(&next,cast_frame(),Instant::now());t.join().unwrap().unwrap();
        pool.disconnect("s","operator").unwrap();assert!(!candidate.push_frame(frame(),Instant::now()));assert!(!next.push_frame(frame(),Instant::now()));
        assert_eq!(registry.snapshot("s",Instant::now()).unwrap().alias,"original");
        assert_eq!(registry.snapshot("s",Instant::now()).unwrap().status,SourceStatus::Disconnected);
        assert!(push.stop_count()>=1);
        assert!(pool.promote_publisher(&candidate,cast_frame(),Instant::now()).is_err());
    }
    #[test]
    fn cast_first_frame_is_visible_while_old_backend_stop_is_blocked() {
        struct BlockingStop { entered: std::sync::mpsc::Sender<()>, release: Mutex<std::sync::mpsc::Receiver<()>> }
        impl ReceiverBackend for BlockingStop {
            fn start_session(&self,_:u64,_:u64,_:&SourceConfig,_:Option<&str>,sink:FrameSink)->Result<(),String>{assert!(sink.push_frame(cast_frame(),Instant::now()));Ok(())}
            fn stop_session(&self,_:u64)->Result<(),String>{
                self.entered.send(()).unwrap();self.release.lock().unwrap().recv().unwrap();Ok(())
            }
        }
        let (entered_tx,entered_rx)=std::sync::mpsc::channel();
        let (release_tx,release_rx)=std::sync::mpsc::channel();
        let registry=Arc::new(SourceRegistry::default());
        registry.register(SourceConfig{source_id:"s".into(),alias:"kept".into(),endpoint:SourceEndpoint{host:"sender".into(),..Default::default()}}).unwrap();
        let pool=Arc::new(SessionPool::new(registry.clone(),Arc::new(FrameDistributor::new()),Arc::new(BlockingStop{entered:entered_tx,release:Mutex::new(release_rx)}),None).with_push_backend(Arc::new(MockReceiverBackend::default())));
        pool.connect("s").unwrap();
        let candidate=pool.publisher_candidate("s");let now=Instant::now();
        let p=pool.clone();let worker=std::thread::spawn(move||p.promote_publisher(&candidate,cast_frame(),now));
        entered_rx.recv_timeout(Duration::from_secs(2)).unwrap();
        let state=pool.inner.poll_source_for_render("s","during-stop",now);
        release_tx.send(()).unwrap();worker.join().unwrap().unwrap();
        assert!(matches!(state,ConsumerFrameState::Fresh{frame,..} if frame.frame_seq==2 && frame.remote_display==0 && frame.bytes==cast_frame().bytes && frame.received_at==now));
        assert_eq!(registry.snapshot("s",now).unwrap().status,SourceStatus::Receiving);
    }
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
