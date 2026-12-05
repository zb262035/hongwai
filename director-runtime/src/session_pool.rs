//! Single receiver per source, with callbacks fenced before stop or replacement.
//! Backend error strings are never forwarded: they may contain credentials.
use crate::credential_vault::CredentialVault;
use hongwai_director::{FrameDistributor, FrameInput, SourceConfig, SourceRegistry, SourceStatus};
use std::collections::HashMap;
use std::sync::{atomic::{AtomicU64,AtomicUsize,Ordering},Arc,Mutex};
use std::time::Instant;

pub type SessionPoolError = String;

pub trait ReceiverBackend:Send+Sync {
    fn start_session(&self,session_id:u64,session_epoch:u64,config:&SourceConfig,secret:Option<&str>,sink:FrameSink)->Result<(),String>;
    fn stop_session(&self,session_id:u64)->Result<(),String>;
}
#[derive(Clone,Copy)]
struct Active {id:u64,epoch:u64,remote_display:usize}
#[derive(Default)]
struct Sessions {active:HashMap<String,Active>,retiring:HashMap<String,Active>,epochs:HashMap<String,u64>}
pub struct SessionPoolInner {pub registry:Arc<SourceRegistry>,pub frames:Arc<FrameDistributor>,sessions:Mutex<Sessions>,stale_epoch_dropped:AtomicU64,wrong_display_dropped:AtomicU64}
#[derive(Clone)]
pub struct FrameSink {pub source_id:String,pub session_id:u64,pub session_epoch:u64,inner:Arc<SessionPoolInner>}
impl FrameSink {
    pub fn push_frame(&self,input:FrameInput,now:Instant)->bool {
        // Keep the admission guard until publication and registry update finish.
        // disconnect cannot return having fenced a callback that later publishes.
        let sessions=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
        match sessions.active.get(&self.source_id) {
            Some(s) if s.id==self.session_id && s.epoch==self.session_epoch=>{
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
        {
            let sessions=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            if let Some(s)=sessions.active.get(source_id) {return Ok((s.id,s.epoch))}
            if sessions.retiring.contains_key(source_id) {return Err("session_stop_pending".into())}
        }
        let snapshot=self.inner.registry.snapshot(source_id,Instant::now()).ok_or("source_not_found")?;
        let config=SourceConfig {source_id:snapshot.source_id,alias:snapshot.alias,endpoint:snapshot.endpoint};
        let secret=match &config.endpoint.credential_ref {
            Some(reference)=>Some(self.vault.as_ref().ok_or("credential_vault_unavailable")?.get(reference).map_err(|_|"credential_unavailable")?.ok_or("credential_not_found")?),None=>None,
        };
        static NEXT:AtomicU64=AtomicU64::new(1);let id=NEXT.fetch_add(1,Ordering::Relaxed);
        let epoch={let mut s=self.inner.sessions.lock().unwrap_or_else(|e|e.into_inner());
            let epoch=s.epochs.entry(source_id.into()).or_default();*epoch=epoch.checked_add(1).ok_or("session_epoch_exhausted")?;let epoch=*epoch;
            s.active.insert(source_id.into(),Active {id,epoch,remote_display:config.endpoint.remote_display});epoch};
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
        if self.inner.registry.snapshot(source_id,Instant::now()).map_or(false,|s|s.status==SourceStatus::Connecting) {let _=self.inner.registry.mark_connected(source_id);}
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
