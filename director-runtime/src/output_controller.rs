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
    fn default() -> Self { Self { mode:OutputWindowMode::Visible, frame_interval:Duration::from_nanos(1_000_000_000 / 60), topology_poll_interval:Duration::from_secs(1), presenter:PresenterPreference::default() } }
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
#[derive(Clone, Debug, PartialEq, Eq)]
enum SpecKey {
    Layout(u64),
    Program(Option<String>),
}
#[derive(Clone, Debug)]
struct RegionCacheKey {
    source_id: String,
    state_tag: u8,
    frame_seq: u64,
    frame: Option<Arc<VideoFrameBuffer>>,
}
impl PartialEq for RegionCacheKey {
    fn eq(&self, other: &Self) -> bool {
        self.source_id == other.source_id
            && self.state_tag == other.state_tag
            && self.frame_seq == other.frame_seq
            && match (&self.frame, &other.frame) {
                (Some(a), Some(b)) => Arc::ptr_eq(a, b),
                (None, None) => true,
                _ => false,
            }
    }
}
impl Eq for RegionCacheKey {}
#[derive(Clone, Debug, PartialEq, Eq)]
struct RenderKey {
    overlay_revision: u64,
    bounds: OutputRect,
    spec_key: SpecKey,
    region_states: Vec<RegionCacheKey>,
}
type CanvasCache = BTreeMap<OutputRole, (RenderKey, Arc<CanvasBuffer>)>;

fn render_canvas(
    cache: &mut CanvasCache,
    role: OutputRole,
    bounds: OutputRect,
    spec_key: SpecKey,
    spec: &LayoutSpec,
    pool: &crate::session_pool::SessionPoolInner,
    now: Instant,
    overlays: &crate::overlay_store::OverlayStore,
) -> Result<Arc<CanvasBuffer>, CompositorError> {
    let mut sources = BTreeMap::new();
    let region_states = spec.regions.iter().map(|region| {
        let state = pool.poll_source_for_render(
            &region.source_id, role.as_str(), now,
        );
        let (state_tag, frame_seq, frame) = match &state {
            ConsumerFrameState::Waiting => (0, 0, None),
            ConsumerFrameState::Fresh { frame, .. }
            | ConsumerFrameState::Unchanged { frame } => (1, frame.frame_seq, Some(frame.clone())),
            ConsumerFrameState::Stale { frame_seq, last_frame, .. } => (2, *frame_seq, Some(last_frame.clone())),
        };
        sources.insert(region.source_id.clone(), state);
        RegionCacheKey { source_id: region.source_id.clone(), state_tag, frame_seq, frame }
    }).collect();
    let revision = match &spec_key {
        SpecKey::Layout(revision) => *revision,
        SpecKey::Program(_) => 0,
    };
    let (overlay_revision, overlays_map)=overlays.snapshot_for_role(role);
    let key = RenderKey { overlay_revision, bounds, spec_key, region_states };
    if let Some((cached_key, cached)) = cache.get(&role) {
        if cached_key == &key { return Ok(cached.clone()); }
    }
    let config = CompositorConfig { scale_mode: ScaleMode::Bilinear, ..Default::default() };
    let report = Compositor::compose_layout_with_overlays(bounds.width, bounds.height, spec, revision, &sources, &config, &overlays_map)?;
    let canvas = Arc::new(report.canvas);
    cache.insert(role, (key, canvas.clone()));
    Ok(canvas)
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
    pub fn start(overlays:Arc<crate::overlay_store::OverlayStore>, layout:Arc<LayoutManager>, outputs:Arc<OutputManager>, pool:Arc<crate::session_pool::SessionPoolInner>, enumerate:OutputEnumerator, config:OutputControllerConfig) -> std::io::Result<Self> {
        if config.frame_interval.is_zero() || config.topology_poll_interval.is_zero() { return Err(std::io::Error::other("invalid_output_interval")); }
        let signal=Arc::new((Mutex::new(Signal::default()),Condvar::new()));
        let status=Arc::new(Mutex::new(BTreeMap::new()));
        let (s, st)=(signal.clone(),status.clone());
        let mode=config.mode;
        let thread=thread::Builder::new().name("output-controller".into()).spawn(move || {
            let mut windows:BTreeMap<OutputRole,(String,OutputWindowHandle)>=BTreeMap::new();
            let mut cache:CanvasCache=BTreeMap::new();
            let mut states=BTreeMap::new();
            let mut next_poll=Instant::now();
            let mut next_frame=next_poll;
            loop {
                let request={let guard=s.0.lock().unwrap_or_else(|e|e.into_inner()); if guard.stop {break;} guard.requested};
                let now=Instant::now();
                let reconcile=now>=next_poll || request>s.0.lock().unwrap_or_else(|e|e.into_inner()).completed;
                let frame_due=now>=next_frame;
                if frame_due { next_frame=advance_deadline(next_frame,now,config.frame_interval); }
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
                                if replace {windows.remove(&role);cache.remove(&role);}
                                if let Some((_,w))=windows.get(&role) {
                                    if w.status().bounds!=p.bounds {if w.set_bounds(p.bounds).is_err() {error=Some("output_resize_failed".into());}}
                                } else {
                                    cache.remove(&role);
                                    match OutputWindowHandle::spawn(OutputWindowConfig {role,title:format!("Director {}",role.as_str()),bounds:p.bounds,visible:mode==OutputWindowMode::Visible,presenter_preference:config.presenter}) {
                                        Ok(w)=>{windows.insert(role,(p.device_path.clone(),w));},Err(_)=>error=Some("output_window_failed".into()),
                                    }
                                }
                            },
                            BindingStatus::PendingRebind{..}=>{cache.remove(&role);if let Some((_,w))=windows.get(&role) {if !w.status().pending_rebind && w.set_pending_rebind("physical_output_missing".into()).is_err() {error=Some("output_pending_failed".into());}}},
                            _=>{windows.remove(&role);cache.remove(&role);},
                        }
                    }
                    if let Some((_,w))=windows.get(&role) {
                        if let BindingStatus::Bound(p)=state {
                            if frame_due {
                            let (spec_key,spec)=if role==OutputRole::Tv1Layout {
                                let (revision,spec)=layout.active();
                                (SpecKey::Layout(revision),spec)
                            } else {
                                let source=outputs.tv2_source();
                                let spec=source.as_deref().and_then(|id|LayoutSpec::single(id).ok())
                                    .unwrap_or(LayoutSpec{name:"waiting".into(),regions:vec![]});
                                (SpecKey::Program(source),spec)
                            };
                            match render_canvas(&mut cache,role,p.bounds,spec_key,&spec,&pool,now,&overlays) {
                                Ok(cached)=>if w.present(cached.clone()).is_err() {error=Some("output_present_failed".into());},
                                Err(_)=>error=Some("output_compose_failed".into()),
                            }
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
                let finished=Instant::now();
                if finished>=next_frame {next_frame=advance_deadline(next_frame,finished,config.frame_interval);}
                if guard.requested==request {let _=s.1.wait_timeout(guard,next_frame.min(next_poll).saturating_duration_since(Instant::now())).unwrap_or_else(|e|e.into_inner());}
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
    fn output_controller_deadlines_skip_overruns_and_keep_phase() {
        let interval=OutputControllerConfig::default().frame_interval;
        assert_eq!(interval,Duration::from_nanos(1_000_000_000/60));
        let start=Instant::now();let deadline=advance_deadline(start,start+interval*5+Duration::from_nanos(1),interval);
        assert_eq!(deadline,start+interval*6);
        assert_eq!(advance_deadline(deadline,deadline-Duration::from_nanos(1),interval),deadline+interval);
        // Early wakeups do not call advance_deadline and therefore retain phase.
    }
    #[test]
    fn overlay_revision_invalidates_static_canvas_and_preserves_cache_hits() {
        let d=crate::overlay_store::tests::Dir::new();let overlays=crate::overlay_store::OverlayStore::open(&d.0);
        let pool=SessionPool::new(Arc::new(SourceRegistry::default()),Arc::new(FrameDistributor::new()),Arc::new(MockReceiverBackend::default()),None);
        let spec=LayoutSpec::single("camera").unwrap();let bounds=OutputRect{x:0,y:0,width:20,height:12};let mut cache=CanvasCache::new();let now=Instant::now();
        for role in [OutputRole::Tv1Layout,OutputRole::Tv2Program] {
            let a=render_canvas(&mut cache,role,bounds,SpecKey::Layout(1),&spec,&pool.inner,now,&overlays).unwrap();
            let same=render_canvas(&mut cache,role,bounds,SpecKey::Layout(1),&spec,&pool.inner,now,&overlays).unwrap();assert!(Arc::ptr_eq(&a,&same));
            overlays.put("camera",serde_json::from_value(crate::overlay_store::tests::payload()).unwrap()).unwrap();
            let b=render_canvas(&mut cache,role,bounds,SpecKey::Layout(1),&spec,&pool.inner,now,&overlays).unwrap();assert!(!Arc::ptr_eq(&a,&b));assert_eq!(b.pixel_at(0,7),[0,0,255,255]);
            let same=render_canvas(&mut cache,role,bounds,SpecKey::Layout(1),&spec,&pool.inner,now,&overlays).unwrap();assert!(Arc::ptr_eq(&b,&same));
            overlays.remove("camera").unwrap();
        }
    }
    #[test]
    fn bilinear_static_frames_are_cached_until_disconnected() {
        let d=crate::overlay_store::tests::Dir::new();let overlays=crate::overlay_store::OverlayStore::open(&d.0);
        let registry=Arc::new(SourceRegistry::default());
        let frames=Arc::new(FrameDistributor::new());
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry.clone(),frames.clone(),backend.clone(),None);
        registry.register(SourceConfig {
            source_id:"camera".into(),
            alias:"Camera".into(),
            endpoint:SourceEndpoint {host:"127.0.0.1".into(),..Default::default()},
        }).unwrap();
        let (id,_)=pool.connect("camera").unwrap();
        let sink=backend.sink(id).unwrap();
        let now=Instant::now();
        assert!(sink.push_frame(FrameInput {
            remote_display:0,width:2,height:2,stride:8,format:PixelFormat::Bgra8,
            bytes:vec![
                0,0,0,255, 255,255,255,255,
                0,0,0,255, 255,255,255,255,
            ],
        },now));
        let spec=LayoutSpec::single("camera").unwrap();
        let bounds=OutputRect {x:0,y:0,width:3,height:3};
        let later=now+Duration::from_secs(3);
        let mut cache=CanvasCache::new();
        for role in [OutputRole::Tv1Layout,OutputRole::Tv2Program] {
            let key=if role==OutputRole::Tv1Layout {
                SpecKey::Layout(1)
            } else {
                SpecKey::Program(Some("camera".into()))
            };
            let first=render_canvas(&mut cache,role,bounds,key.clone(),&spec,&pool.inner,now,&overlays).unwrap();
            // The center is interpolated; nearest-neighbor would be white.
            assert_eq!(first.pixel_at(1,1),[128,128,128,255]);
            assert_eq!(registry.snapshot("camera",later).unwrap().status,SourceStatus::Receiving);
            let retained=render_canvas(&mut cache,role,bounds,key.clone(),&spec,&pool.inner,later,&overlays).unwrap();
            assert!(Arc::ptr_eq(&first,&retained));
            assert_eq!(cache[&role].0.region_states.iter().map(|r| (r.source_id.as_str(),r.state_tag,r.frame_seq)).collect::<Vec<_>>(),vec![("camera",1,1)]);

            let changed_key=match &key {
                SpecKey::Layout(revision)=>SpecKey::Layout(revision+1),
                SpecKey::Program(_)=>SpecKey::Program(None),
            };
            let changed=render_canvas(&mut cache,role,bounds,changed_key,&spec,&pool.inner,later,&overlays).unwrap();
            assert!(!Arc::ptr_eq(&retained,&changed));
            let moved=OutputRect {x:1,..bounds};
            let resized=render_canvas(&mut cache,role,moved,key.clone(),&spec,&pool.inner,later,&overlays).unwrap();
            assert!(!Arc::ptr_eq(&changed,&resized));
            let restored=render_canvas(&mut cache,role,bounds,key,&spec,&pool.inner,later,&overlays).unwrap();
            assert!(!Arc::ptr_eq(&resized,&restored));
        }
        assert!(sink.push_frame(FrameInput {
            remote_display:0,width:2,height:2,stride:8,format:PixelFormat::Bgra8,
            bytes:vec![255;16],
        },later));
        for role in [OutputRole::Tv1Layout,OutputRole::Tv2Program] {
            let (old_key,old_canvas)=cache[&role].clone();
            let updated=render_canvas(&mut cache,role,bounds,old_key.spec_key,&spec,&pool.inner,later,&overlays).unwrap();
            assert!(!Arc::ptr_eq(&old_canvas,&updated));
            assert_eq!(updated.pixel_at(1,1),[255;4]);
            assert_eq!(cache[&role].0.region_states.iter().map(|r| (r.source_id.as_str(),r.state_tag,r.frame_seq)).collect::<Vec<_>>(),vec![("camera",1,2)]);
        }
        assert!(sink.report_status("error","closed",later));
        assert_eq!(registry.snapshot("camera",later).unwrap().status,SourceStatus::Disconnected);
        for role in [OutputRole::Tv1Layout,OutputRole::Tv2Program] {
            let (live_key,live)=cache[&role].clone();
            // Disconnect and the latest frame have exactly the same Instant.
            let stale=render_canvas(&mut cache,role,bounds,live_key.spec_key.clone(),&spec,&pool.inner,later,&overlays).unwrap();
            assert!(!Arc::ptr_eq(&live,&stale));
            assert_eq!(cache[&role].0.region_states.iter().map(|r| (r.source_id.as_str(),r.state_tag,r.frame_seq)).collect::<Vec<_>>(),vec![("camera",2,2)]);
            assert_eq!(stale.pixel_at(1,1),CompositorConfig::default().stale_bgra);
            let retained=render_canvas(&mut cache,role,bounds,live_key.spec_key,&spec,&pool.inner,later+Duration::from_secs(1),&overlays).unwrap();
            assert!(Arc::ptr_eq(&stale,&retained));
        }
        registry.unregister("camera").unwrap();
        for role in [OutputRole::Tv1Layout,OutputRole::Tv2Program] {
            let (stale_key,stale)=cache[&role].clone();
            let waiting=render_canvas(&mut cache,role,bounds,stale_key.spec_key,&spec,&pool.inner,later,&overlays).unwrap();
            assert!(!Arc::ptr_eq(&stale,&waiting));
            assert_eq!(cache[&role].0.region_states.iter().map(|r| (r.source_id.as_str(),r.state_tag,r.frame_seq)).collect::<Vec<_>>(),vec![("camera",0,0)]);
            assert_eq!(waiting.pixel_at(1,1),CompositorConfig::default().waiting_bgra);
        }
    }

    #[test]
    fn recreated_source_with_same_sequence_invalidates_canvas_cache() {
        let d=crate::overlay_store::tests::Dir::new();let overlays=crate::overlay_store::OverlayStore::open(&d.0);
        let registry=Arc::new(SourceRegistry::default());
        let frames=Arc::new(FrameDistributor::new());
        let backend=Arc::new(MockReceiverBackend::default());
        let pool=SessionPool::new(registry.clone(),frames.clone(),backend.clone(),None);
        let config=SourceConfig {source_id:"camera".into(),alias:"Camera".into(),endpoint:SourceEndpoint {host:"127.0.0.1".into(),..Default::default()}};
        registry.register(config.clone()).unwrap();
        let (id,_)=pool.connect("camera").unwrap();
        let now=Instant::now();
        assert!(backend.sink(id).unwrap().push_frame(FrameInput {
            remote_display:0,width:1,height:1,stride:4,format:PixelFormat::Bgra8,bytes:vec![0,0,255,255],
        },now));
        let spec=LayoutSpec::single("camera").unwrap();
        let bounds=OutputRect {x:0,y:0,width:1,height:1};
        let mut cache=CanvasCache::new();
        let role=OutputRole::Tv2Program;
        let key=SpecKey::Program(Some("camera".into()));
        let first=render_canvas(&mut cache,role,bounds,key.clone(),&spec,&pool.inner,now,&overlays).unwrap();
        assert_eq!(first.pixel_at(0,0),[0,0,255,255]);
        assert_eq!(cache[&role].0.region_states[0].frame_seq,1);
        pool.disconnect("camera","test").unwrap();
        registry.unregister("camera").unwrap();
        frames.remove_source("camera");
        registry.register(config).unwrap();
        let (id,_)=pool.connect("camera").unwrap();
        assert!(backend.sink(id).unwrap().push_frame(FrameInput {
            remote_display:0,width:1,height:1,stride:4,format:PixelFormat::Bgra8,bytes:vec![0,255,0,255],
        },now));
        // No intermediate render: the cache still retains the old frame at seq 1.
        let recreated=render_canvas(&mut cache,role,bounds,key,&spec,&pool.inner,now,&overlays).unwrap();
        assert_eq!(cache[&role].0.region_states[0].frame_seq,1);
        assert!(!Arc::ptr_eq(&first,&recreated));
        assert_eq!(recreated.pixel_at(0,0),[0,255,0,255]);
    }

    #[test]
    fn hidden_windows_compose_hotplug_resize_and_join() {
        let d=crate::overlay_store::tests::Dir::new();let overlays=Arc::new(crate::overlay_store::OverlayStore::open(&d.0));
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
        let c=OutputController::start(overlays,layout,outputs.clone(),pool.inner.clone(),Arc::new(move||Ok(t.lock().unwrap().clone())),OutputControllerConfig{mode:OutputWindowMode::Hidden,frame_interval:Duration::from_millis(10),topology_poll_interval:Duration::from_millis(50),..Default::default()}).unwrap();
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

fn advance_deadline(deadline:Instant, now:Instant, interval:Duration)->Instant {
    let steps=now.saturating_duration_since(deadline).as_nanos()/interval.as_nanos()+1;
    deadline+Duration::from_nanos((steps*interval.as_nanos()).min(u64::MAX as u128) as u64)
}
