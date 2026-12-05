//! Continuous local output ownership. Missing identities stay pending; never reroute.
use crate::domain_api::OutputEnumerator;
use crate::output_window::{OutputWindowConfig, OutputWindowHandle, PresenterPreference};
use hongwai_director::*;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::sync::{Arc, Condvar, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OutputWindowMode { Visible, Hidden, Off }
impl OutputWindowMode {
    fn as_str(self) -> &'static str { match self { Self::Visible=>"visible", Self::Hidden=>"hidden", Self::Off=>"off" } }
}
pub struct OutputControllerConfig {
    pub mode: OutputWindowMode,
    pub frame_interval: Duration,
    pub topology_poll_interval: Duration,
    pub presenter: PresenterPreference,
}
impl Default for OutputControllerConfig {
    fn default() -> Self { Self { mode:OutputWindowMode::Visible, frame_interval:Duration::from_millis(33), topology_poll_interval:Duration::from_secs(1), presenter:PresenterPreference::default() } }
}
#[derive(Clone, Debug)]
pub struct OutputRuntimeStatus {
    pub binding_state: &'static str,
    pub window_open: bool,
    pub presenter_backend: Option<String>,
    pub adapter_name: Option<String>,
    pub frames_presented: u64,
    pub last_error: Option<String>,
}
#[derive(Default)]
struct Signal { stop:bool, requested:u64, completed:u64 }
pub struct OutputController {
    mode: OutputWindowMode,
    signal: Arc<(Mutex<Signal>, Condvar)>,
    status: Arc<Mutex<BTreeMap<OutputRole, OutputRuntimeStatus>>>,
    thread: Mutex<Option<JoinHandle<()>>>,
}
impl OutputController {
    pub fn start(layout:Arc<LayoutManager>, outputs:Arc<OutputManager>, frames:Arc<FrameDistributor>, enumerate:OutputEnumerator, config:OutputControllerConfig) -> std::io::Result<Self> {
        if config.frame_interval.is_zero() || config.topology_poll_interval.is_zero() { return Err(std::io::Error::other("invalid_output_interval")); }
        let signal=Arc::new((Mutex::new(Signal::default()),Condvar::new()));
        let status=Arc::new(Mutex::new(BTreeMap::new()));
        let (s, st)=(signal.clone(),status.clone());
        let mode=config.mode;
        let thread=thread::Builder::new().name("output-controller".into()).spawn(move || {
            let mut windows:BTreeMap<OutputRole,(String,OutputWindowHandle)>=BTreeMap::new();
            let mut states=BTreeMap::new();
            let mut next_poll=Instant::now();
            loop {
                let request={let guard=s.0.lock().unwrap_or_else(|e|e.into_inner()); if guard.stop {break;} guard.requested};
                let now=Instant::now();
                let reconcile=now>=next_poll || request>s.0.lock().unwrap_or_else(|e|e.into_inner()).completed;
                let mut topology_error=None;
                if reconcile {
                    let physical=match enumerate() { Ok(p)=>p,Err(_)=>{topology_error=Some("output_enumeration_failed".to_string());vec![]} };
                    states=outputs.reconcile(&physical);
                    next_poll=now+config.topology_poll_interval;
                }
                let mut snapshot=BTreeMap::new();
                for role in [OutputRole::Tv1Layout,OutputRole::Tv2Program] {
                    let state=states.get(&role).unwrap_or(&BindingStatus::Unbound);
                    let mut error=topology_error.clone();
                    let binding_state=match state {BindingStatus::Bound(_)=>"active",BindingStatus::PendingRebind{..}=>"pending_rebind",BindingStatus::Unbound=>"unbound"};
                    if reconcile {
                        match state {
                            BindingStatus::Bound(p) if mode!=OutputWindowMode::Off=>{
                                // A pending window remains latched until exact identity returns.
                                let replace=windows.get(&role).map_or(false,|(path,w)|path!=&p.device_path || w.status().pending_rebind || !w.status().alive);
                                if replace {windows.remove(&role);}
                                if let Some((_,w))=windows.get(&role) {
                                    if w.status().bounds!=p.bounds {if w.set_bounds(p.bounds).is_err() {error=Some("output_resize_failed".into());}}
                                } else {
                                    match OutputWindowHandle::spawn(OutputWindowConfig {role,title:format!("Director {}",role.as_str()),bounds:p.bounds,visible:mode==OutputWindowMode::Visible,presenter_preference:config.presenter}) {
                                        Ok(w)=>{windows.insert(role,(p.device_path.clone(),w));},Err(_)=>error=Some("output_window_failed".into()),
                                    }
                                }
                            },
                            BindingStatus::PendingRebind{..}=>{if let Some((_,w))=windows.get(&role) {if !w.status().pending_rebind && w.set_pending_rebind("physical_output_missing".into()).is_err() {error=Some("output_pending_failed".into());}}},
                            _=>{windows.remove(&role);},
                        }
                    }
                    if let Some((_,w))=windows.get(&role) {
                        if let BindingStatus::Bound(p)=state {
                            let spec=if role==OutputRole::Tv1Layout {layout.active().1} else {outputs.tv2_source().and_then(|id|LayoutSpec::single(&id).ok()).unwrap_or(LayoutSpec{name:"waiting".into(),regions:vec![]})};
                            let mut sources=BTreeMap::new();
                            for region in &spec.regions {if let Ok(mut sub)=frames.subscribe(&region.source_id,role.as_str()) {sources.insert(region.source_id.clone(),sub.poll_latest(Instant::now(),Duration::from_secs(2)));}}
                            match Compositor::compose_layout(p.bounds.width,p.bounds.height,&spec,0,&sources,&CompositorConfig::default()) {
                                Ok(report)=>if w.present(Arc::new(report.canvas)).is_err() {error=Some("output_present_failed".into());},
                                Err(_)=>error=Some("output_compose_failed".into()),
                            }
                        }
                    }
                    let ws=windows.get(&role).map(|(_,w)|w.status());
                    snapshot.insert(role,OutputRuntimeStatus {binding_state,window_open:ws.as_ref().map_or(false,|w|w.alive),presenter_backend:ws.as_ref().map(|w|w.backend_name.into()),adapter_name:ws.as_ref().and_then(|w|w.adapter_name.clone()),frames_presented:ws.as_ref().map_or(0,|w|w.presented_frames),last_error:error.or_else(||ws.and_then(|w|w.last_error.map(|_|"output_window_error".into())))});
                }
                *st.lock().unwrap_or_else(|e|e.into_inner())=snapshot;
                let mut guard=s.0.lock().unwrap_or_else(|e|e.into_inner());
                guard.completed=request;s.1.notify_all();
                if guard.stop {break;}
                if guard.requested==request {let _=s.1.wait_timeout(guard,config.frame_interval.min(next_poll.saturating_duration_since(Instant::now()))).unwrap_or_else(|e|e.into_inner());}
            }
            drop(windows); // Joins every HWND owner before publishing closed status.
            for status in st.lock().unwrap_or_else(|e|e.into_inner()).values_mut() {status.window_open=false;}
        })?;
        let controller=Self{mode,signal,status,thread:Mutex::new(Some(thread))};
        controller.reconcile_now();
        Ok(controller)
    }
    /// Wait for this reconciliation so API receipts describe the actual windows.
    pub fn reconcile_now(&self) {
        let mut s=self.signal.0.lock().unwrap_or_else(|e|e.into_inner());
        if s.stop {return;}
        s.requested+=1;let request=s.requested;self.signal.1.notify_all();
        while !s.stop && s.completed<request {s=self.signal.1.wait(s).unwrap_or_else(|e|e.into_inner());}
    }
    pub fn status_json(&self) -> Value {
        let roles:BTreeMap<_,_>=self.status.lock().unwrap_or_else(|e|e.into_inner()).iter().map(|(role,s)|(role.as_str(),json!({"mode":self.mode.as_str(),"binding_state":s.binding_state,"window_open":s.window_open,"presenter_backend":s.presenter_backend,"adapter_name":s.adapter_name,"frames_presented":s.frames_presented,"last_error":s.last_error}))).collect();
        json!({"mode":self.mode.as_str(),"roles":roles})
    }
    pub fn shutdown(&self) {
        {let mut s=self.signal.0.lock().unwrap_or_else(|e|e.into_inner());s.stop=true;self.signal.1.notify_all();}
        if let Some(t)=self.thread.lock().unwrap_or_else(|e|e.into_inner()).take() {let _=t.join();}
    }
}
impl Drop for OutputController {fn drop(&mut self) {self.shutdown();}}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::session_pool::{MockReceiverBackend,SessionPool};
    fn output(n:u32)->PhysicalOutput {
        PhysicalOutput {device_path:format!("controller-monitor-{n}"),adapter_luid_low:1,adapter_luid_high:0,target_id:n,connector_instance:n,output_technology:5,friendly_name:format!("TV{n}"),gdi_name:format!("DISPLAY{n}"),edid_manufacture_id:1,edid_product_code_id:n as u16,bounds:OutputRect{x:100*(n as i32),y:40,width:96,height:64},is_primary:false}
    }
    fn wait(c:&OutputController, predicate:impl Fn(&Value)->bool) -> Value {
        let deadline=Instant::now()+Duration::from_secs(10);
        loop {let s=c.status_json();if predicate(&s) {return s;}assert!(Instant::now()<deadline,"{s}");thread::sleep(Duration::from_millis(10));}
    }
    #[test]
    fn hidden_windows_compose_hotplug_resize_and_join() {
        let backend=Arc::new(MockReceiverBackend::default());
        let frames=Arc::new(FrameDistributor::new());
        let pool=SessionPool::new(Arc::new(SourceRegistry::default()),frames.clone(),backend.clone(),None);
        pool.inner.registry.register(SourceConfig{source_id:"camera".into(),alias:"Camera".into(),endpoint:SourceEndpoint{host:"127.0.0.1".into(),..Default::default()}}).unwrap();
        let (id,_)=pool.connect("camera").unwrap();
        assert!(backend.sink(id).unwrap().push_frame(FrameInput{remote_display:0,width:2,height:2,stride:8,format:PixelFormat::Bgra8,bytes:vec![255;16]},Instant::now()));
        let layout=Arc::new(LayoutManager::new(LayoutSpec::single("camera").unwrap()).unwrap());
        layout.set_draft(LayoutSpec::single("camera").unwrap()).unwrap();layout.apply_draft();
        let outputs=Arc::new(OutputManager::default());
        outputs.bind(OutputRole::Tv1Layout,&output(1),"TV1").unwrap();outputs.bind(OutputRole::Tv2Program,&output(2),"TV2").unwrap();outputs.select_tv2_source(Some("camera".into()));
        let topology=Arc::new(Mutex::new(vec![output(1),output(2)]));let t=topology.clone();
        let c=OutputController::start(layout,outputs.clone(),frames,Arc::new(move||Ok(t.lock().unwrap().clone())),OutputControllerConfig{mode:OutputWindowMode::Hidden,frame_interval:Duration::from_millis(10),topology_poll_interval:Duration::from_millis(50),..Default::default()}).unwrap();
        let live=wait(&c,|s|["tv1_layout","tv2_program"].iter().all(|r|s["roles"][r]["frames_presented"].as_u64().unwrap_or(0)>=1));
        for role in ["tv1_layout","tv2_program"] {let s=&live["roles"][role];assert_eq!(s["window_open"],true);assert_eq!(s["binding_state"],"active");assert!(matches!(s["presenter_backend"].as_str(),Some("d3d11-bgra"|"gdi-dib")));assert_eq!(s["last_error"],Value::Null);}
        topology.lock().unwrap().remove(0);c.reconcile_now();
        let pending=wait(&c,|s|s["roles"]["tv1_layout"]["binding_state"]=="pending_rebind");
        assert_eq!(pending["roles"]["tv1_layout"]["window_open"],true);
        assert_eq!(outputs.bindings()[&OutputRole::Tv1Layout].device_path,output(1).device_path);
        let count=pending["roles"]["tv2_program"]["frames_presented"].as_u64().unwrap();
        wait(&c,|s|s["roles"]["tv2_program"]["frames_presented"].as_u64().unwrap()>count);
        // Automatic topology polling must also restore only the exact identity.
        topology.lock().unwrap().push(output(1));
        wait(&c,|s|s["roles"]["tv1_layout"]["binding_state"]=="active" && s["roles"]["tv1_layout"]["frames_presented"].as_u64().unwrap_or(0)>0);
        topology.lock().unwrap().retain(|p|p.target_id!=1);
        wait(&c,|s|s["roles"]["tv1_layout"]["binding_state"]=="pending_rebind");
        outputs.unbind(OutputRole::Tv1Layout);c.reconcile_now();assert_eq!(c.status_json()["roles"]["tv1_layout"]["window_open"],false);
        c.shutdown();c.shutdown();
        assert!(c.thread.lock().unwrap().is_none());
        for role in ["tv1_layout","tv2_program"] {assert_eq!(c.status_json()["roles"][role]["window_open"],false);}
        pool.disconnect("camera","test").unwrap();assert_eq!(backend.stop_count(),1);
    }
}
