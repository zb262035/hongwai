//! Authenticated domain routes. Blocking receivers, persistence and composition
//! run off the async transport workers; execution grants are never replayed.
use crate::auth::Role;
use crate::session_pool::SessionPool;
use crate::transport::{HandlerFuture, HttpRequest, HttpResponse, RequestHandler};
use hongwai_director::*;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::Semaphore;

pub trait PresentationHook: Send + Sync {
    fn observation(&self) -> Value {
        json!({"backend":null,"deck_id":null,"obs_seq":0,"connection_epoch":0,
            "page":null,"step":null,"connected":false})
    }
    fn execute_auto(&self, _action_kind: &str, _desired_state: &ControlValue)
        -> (ActionStatus, String, ControlValue) {
        (ActionStatus::Failed, "presentation_unselected".into(), ControlValue::Null)
    }
    fn execute_manual(&self, _action_kind: &str, _desired_state: &ControlValue)
        -> (ActionStatus, String, ControlValue) {
        (ActionStatus::Failed, "presentation_unselected".into(), ControlValue::Null)
    }
}
pub struct UnselectedPresentationHook;
impl PresentationHook for UnselectedPresentationHook {}

pub type OutputEnumerator = Arc<dyn Fn() -> Result<Vec<PhysicalOutput>, OutputError> + Send + Sync>;

#[derive(Clone)]
pub struct DirectorApp {
    pub authority: Arc<ControlAuthority>,
    pub pool: Arc<SessionPool>,
    pub layout_manager: Arc<LayoutManager>,
    pub output_manager: Arc<OutputManager>,
    pub state_dir: PathBuf,
    enumerate_outputs: OutputEnumerator,
    presentation_hook: Arc<dyn PresentationHook>,
    previews: Arc<Semaphore>,
    // Serializes admission, execution, rotation and durable configuration changes.
    operations: Arc<Mutex<()>>,
}

type ApiResult = Result<Value, HttpResponse>;
fn bad(reason: &str) -> HttpResponse { HttpResponse::json(400, json!({"error":reason})) }
fn internal() -> HttpResponse { HttpResponse::json(500, json!({"error":"internal_error"})) }
fn cv(value: &Value) -> Result<ControlValue, HttpResponse> {
    // Reuse the strict core codec through the public proposal decoder.
    let p = json!({"target":"program","source":"manual","action_kind":"decode","desired_state":value});
    ActionProposal::from_json(&p.to_string()).map(|p| p.desired_state).map_err(|_|bad("invalid_value"))
}
fn wire(value: &ControlValue) -> Value {
    serde_json::from_str(&value.to_canonical_json()).expect("core JSON value")
}
fn parsed(text: &str) -> Value { serde_json::from_str(text).expect("core JSON encoding") }
fn receipt(r: &ActionReceipt) -> Value {
    let mut v = json!({"action_id":r.action_id,"request_id":r.request_id,"boot_epoch":r.boot_epoch,
        "recognition_session_id":r.recognition_session_id,"target":r.target.as_str(),
        "source":if r.source==ActionSource::Auto {"auto"} else {"manual"},
        "action_kind":r.action_kind,"generation":r.generation,"status":r.status.as_str(),
        "reason":r.reason,"submitted_at_ms":r.submitted_at_ms,"updated_at_ms":r.updated_at_ms,
        "executing_at_ms":r.executing_at_ms,"exec_deadline_ms":r.exec_deadline_ms,
        "observed_state":wire(&r.observed_state)});
    if r.target==ControlTarget::Ir && r.status==ActionStatus::Executing {
        v["max_send_ms"] = json!(r.exec_deadline_ms.unwrap_or(0).saturating_sub(r.updated_at_ms).max(0));
    }
    v
}
fn target_state(t: &TargetState) -> Value {
    json!({"generation":t.generation,"locked":t.locked,"suppress_until_ms":t.suppress_until_ms,
        "observed_state":wire(&t.observed_state),"last_action_id":t.last_action_id})
}
fn snapshot(s: AuthoritySnapshot) -> Value {
    let targets: BTreeMap<_,_> = s.targets.iter().map(|(k,v)|(k.as_str(),target_state(v))).collect();
    json!({"boot_epoch":s.boot_epoch,"armed":s.armed,"recognition_session_id":s.recognition_session_id,
        "targets":targets,"receipts":s.receipts.iter().map(receipt).collect::<Vec<_>>()})
}
fn field<'a>(v: &'a Value, key: &str) -> Result<&'a str,HttpResponse> {
    v.get(key).and_then(Value::as_str).ok_or_else(||bad("missing_or_invalid_field"))
}
fn output_role(s: &str) -> Result<OutputRole,HttpResponse> {
    OutputRole::ALL.into_iter().find(|r|r.as_str()==s).ok_or_else(||bad("invalid_output_role"))
}
fn config(v: &Value) -> Result<SourceConfig,HttpResponse> {
    let e=&v["endpoint"];
    let port = match e.get("port") {None=>21118,Some(n)=>n.as_u64().and_then(|n|u16::try_from(n).ok()).ok_or_else(||bad("invalid_port"))?};
    let remote_display=match e.get("remote_display") {None=>0,Some(n)=>n.as_u64().and_then(|n|usize::try_from(n).ok()).ok_or_else(||bad("invalid_remote_display"))?};
    let credential_ref=match e.get("credential_ref") {None|Some(Value::Null)=>None,Some(Value::String(s))=>Some(s.clone()),_=>return Err(bad("invalid_credential_ref"))};
    Ok(SourceConfig {source_id:field(v,"source_id")?.into(),alias:field(v,"alias")?.into(),
        endpoint:SourceEndpoint {host:field(e,"host")?.into(),port,remote_display,credential_ref}})
}
fn source_value(s: &SourceSnapshot) -> Value {
    json!({"source_id":s.source_id,"alias":s.alias,"endpoint":{"host":s.endpoint.host,
        "port":s.endpoint.port,"remote_display":s.endpoint.remote_display,"credential_ref":s.endpoint.credential_ref},
        "status":format!("{:?}",s.status).to_lowercase(),"last_frame_seq":s.last_frame_seq,
        "last_frame_age_ms":s.last_frame_age_ms,"last_error":s.last_error})
}
fn physical(o: &PhysicalOutput) -> Value {
    json!({"device_path":o.device_path,"adapter_luid_low":o.adapter_luid_low,"adapter_luid_high":o.adapter_luid_high,
        "target_id":o.target_id,"connector_instance":o.connector_instance,"output_technology":o.output_technology,
        "friendly_name":o.friendly_name,"gdi_name":o.gdi_name,"edid_manufacture_id":o.edid_manufacture_id,
        "edid_product_code_id":o.edid_product_code_id,"is_primary":o.is_primary,
        "bounds":{"x":o.bounds.x,"y":o.bounds.y,"width":o.bounds.width,"height":o.bounds.height}})
}
// Same-directory exclusive temporary file, synced before Windows atomic replace.
fn atomic_json(path: &Path, value: &Value) -> io::Result<()> {
    use std::sync::atomic::{AtomicU64,Ordering};
    static NEXT:AtomicU64=AtomicU64::new(0);
    let (temp,mut file)=loop {
        let temp=path.with_extension(format!("{}-{}.tmp",std::process::id(),NEXT.fetch_add(1,Ordering::Relaxed)));
        match std::fs::OpenOptions::new().write(true).create_new(true).open(&temp) {
            Ok(f)=>break (temp,f),Err(e) if e.kind()==io::ErrorKind::AlreadyExists=>continue,Err(e)=>return Err(e),
        }
    };
    let result=(|| {file.write_all(&serde_json::to_vec(value)?)?;file.sync_all()?;drop(file);std::fs::rename(&temp,path)})();
    if result.is_err() {let _=std::fs::remove_file(temp);}
    result
}

impl DirectorApp {
    pub fn open(state_dir: impl Into<PathBuf>, pool: Arc<SessionPool>,
        enumerate_outputs: OutputEnumerator, presentation_hook: Arc<dyn PresentationHook>) -> io::Result<Self> {
        let state_dir=state_dir.into();std::fs::create_dir_all(&state_dir)?;
        let layout_manager=Arc::new(LayoutManager::new(LayoutSpec {name:"empty".into(),regions:vec![]}).map_err(io::Error::other)?);
        let output_manager=Arc::new(OutputManager::default());
        let layout=state_dir.join("layout.json");
        if layout.exists() {layout_manager.load_active_from_file(&layout).map_err(io::Error::other)?;}
        let outputs=state_dir.join("outputs.json");
        if outputs.exists() {output_manager.load_bindings_from_file(&outputs).map_err(io::Error::other)?;}
        let sources=state_dir.join("sources.json");
        if sources.exists() {
            let values:Vec<Value>=serde_json::from_slice(&std::fs::read(sources)?)?;
            let configs=values.iter().map(config).collect::<Result<Vec<_>,_>>().map_err(|_|io::Error::other("invalid_sources"))?;
            let validation=SourceRegistry::default();
            for c in &configs {validation.register(c.clone()).map_err(io::Error::other)?;}
            // The pool supplied to open must be fresh, never a running pool.
            if !pool.inner.registry.list_snapshots(Instant::now()).is_empty() {return Err(io::Error::other("pool_not_empty"));}
            for c in configs {pool.inner.registry.register(c).map_err(io::Error::other)?;}
        }
        Ok(Self {authority:Arc::new(ControlAuthority::default()),pool,layout_manager,output_manager,
            state_dir,enumerate_outputs,presentation_hook,previews:Arc::new(Semaphore::new(2)),operations:Arc::new(Mutex::new(()))})
    }
    fn sources(&self) -> Vec<Value> {
        self.pool.inner.registry.list_snapshots(Instant::now()).iter().map(source_value).collect()
    }
    fn layout(&self) -> Value {
        let (revision,active)=self.layout_manager.active();
        json!({"revision":revision,"active":parsed(&active.to_json()),"draft":parsed(&self.layout_manager.preview().to_json())})
    }
    fn execute(&self,p: ActionProposal) -> ApiResult {
        // Validate executor support before consuming arbitration state.
        let selected=if p.target==ControlTarget::Program {
            if p.action_kind!="select_source" {return Err(bad("invalid_action_kind"));}
            let v=wire(&p.desired_state);
            let id=field(&v,"source_id")?.to_owned();
            if self.pool.inner.registry.snapshot(&id,Instant::now()).is_none() {return Err(bad("source_not_found"));}
            Some(id)
        } else {None};
        if !matches!(p.target,ControlTarget::Program|ControlTarget::Ir|ControlTarget::Presentation) {return Err(bad("unsupported_target"));}
        let prior=self.authority.get_receipt_by_request_id(&p.request_id);
        let r=self.authority.submit_now(p.clone()).map_err(|e|bad(&e.0))?;
        // A repeated request can return its receipt, never its IR send grant.
        if prior.is_some() || r.status!=ActionStatus::Accepted {
            let mut v=receipt(&r);v.as_object_mut().unwrap().remove("max_send_ms");return Ok(v);
        }
        let r=self.authority.mark_executing_now(&r.action_id).map_err(|e|bad(&e.0))?;
        if r.status!=ActionStatus::Executing {return Ok(receipt(&r));}
        if p.target==ControlTarget::Ir {return Ok(receipt(&r));}
        let (status,reason,observed)=if let Some(id)=selected {
            self.output_manager.select_tv2_source(Some(id.clone()));
            (ActionStatus::Completed,"completed".into(),cv(&json!({"source_id":id}))?)
        } else if p.source==ActionSource::Manual {self.presentation_hook.execute_manual(&p.action_kind,&p.desired_state)} else {self.presentation_hook.execute_auto(&p.action_kind,&p.desired_state)};
        let outcome=match status {ActionStatus::Completed=>"completed",ActionStatus::Failed=>"failed",_=>"unknown"};
        let r=self.authority.finish_internal(&r.action_id,outcome,&reason,observed,self.authority.now_ms()).map_err(|e|bad(&e.0))?;
        Ok(receipt(&r))
    }
    fn dispatch(&self, req: HttpRequest) -> HttpResponse {
        let allowed=self.allowed_roles(&req.method,&req.path);
        if !req.role.map_or(false,|r|allowed.contains(&r)) {return HttpResponse::empty(403);}
        if req.method=="GET" && req.path.starts_with("/api/preview/") {return self.preview(&req.path);}
        let _guard=if req.path.starts_with("/api/presentation/") || req.path=="/api/observations/presentation" || req.path=="/api/proposals" {None} else {Some(self.operations.lock().unwrap_or_else(|e|e.into_inner()))};
        let result=self.route(&req);
        match result {Ok(v)=>HttpResponse::json(200,v),Err(r)=>r}
    }
    fn route(&self, req: &HttpRequest) -> ApiResult {
        let v:Value=if req.body.is_empty() {json!({})} else {serde_json::from_slice(&req.body).map_err(|_|bad("invalid_json"))?};
        let path=req.path.as_str();
        match (req.method.as_str(),path) {
            ("GET","/api/presentation/target")=>Ok(self.presentation_hook.observation()),
            ("POST","/api/presentation/target"|"/api/presentation/bind_deck"|"/api/presentation/goto"|"/api/presentation/next"|"/api/presentation/prev")=>{
                let action=match path {"/api/presentation/target"=>"select_backend","/api/presentation/bind_deck"=>"bind_deck",_=>path.rsplit('/').next().unwrap()};
                if action=="goto" && (v["page"].as_u64().filter(|n|*n>0).is_none() || v.get("click").map_or(false,|n|n.as_u64().is_none())) {return Err(bad("invalid_position"));}
                static NEXT:std::sync::atomic::AtomicU64=std::sync::atomic::AtomicU64::new(0);
                let id=v["request_id"].as_str().map(str::to_owned).unwrap_or_else(||format!("presentation-manual-{}",NEXT.fetch_add(1,std::sync::atomic::Ordering::Relaxed)));
                self.execute(ActionProposal::manual(id,ControlTarget::Presentation,action,cv(&v)?))
            }
            ("GET","/api/control/status")=>Ok(snapshot(self.authority.snapshot())),
            ("POST","/api/control/arm")=>Ok(snapshot(self.authority.arm())),
            ("POST","/api/control/disarm")=>Ok(snapshot(self.authority.disarm())),
            ("POST","/api/control/recognition_session/rotate")=>self.authority.rotate_recognition_session(None).map(snapshot).map_err(|e|bad(&e.0)),
            ("POST","/api/control/lock"|"/api/control/resume"|"/api/control/override")=>{
                let target=ControlTarget::parse(field(&v,"target")?).map_err(|e|bad(&e.0))?;
                let state=match path {
                    "/api/control/lock"=>self.authority.manual_lock(target),
                    "/api/control/resume"=>self.authority.resume_auto(target),
                    _=>self.authority.manual_override_now(target,v.get("suppress_ms").map_or(Some(1000),Value::as_i64).filter(|n|*n>=0).ok_or_else(||bad("invalid_suppress_ms"))?),
                };Ok(target_state(&state))
            }
            ("GET","/api/control/fence")=>{
                let mut ttl=5000;
                if let Some(q)=&req.query {for item in q.split('&') {if let Some(("ttl_ms",n))=item.split_once('=') {ttl=n.parse().map_err(|_|bad("invalid_ttl"))?;}}}
                self.authority.issue_fence_now(ttl).map(|f|wire(&f.to_value())).map_err(|e|bad(&e.0))
            }
            ("GET","/api/sources")=>Ok(json!(self.sources())),
            ("POST","/api/sources")=>{
                let c=config(&v)?;self.pool.inner.registry.register(c.clone()).map_err(|_|bad("invalid_or_duplicate_source"))?;
                if atomic_json(&self.state_dir.join("sources.json"),&json!(self.sources())).is_err() {
                    let _=self.pool.inner.registry.unregister(&c.source_id);return Err(internal());
                }Ok(json!({"source_id":c.source_id}))
            }
            ("GET","/api/layout")=>Ok(self.layout()),
            ("PUT","/api/layout/draft")=>{
                let spec=LayoutSpec::from_json(&v.to_string()).map_err(|_|bad("invalid_layout"))?;
                self.layout_manager.set_draft(spec).map_err(|_|bad("invalid_layout"))?;Ok(self.layout())
            }
            ("POST","/api/layout/apply")=>{
                // Durable replacement precedes the single active-layout swap.
                let draft=self.layout_manager.preview();
                atomic_json(&self.state_dir.join("layout.json"),&parsed(&draft.to_json())).map_err(|_|internal())?;
                self.layout_manager.apply_draft();Ok(self.layout())
            }
            ("POST","/api/layout/discard")=>{self.layout_manager.discard_draft();Ok(self.layout())}
            ("POST","/api/program/select")=>{
                let p=ActionProposal::manual(field(&v,"request_id")?,ControlTarget::Program,"select_source",cv(&json!({"source_id":field(&v,"source_id")?}))?);
                self.execute(p)
            }
            ("GET","/api/outputs/physical")=>(self.enumerate_outputs)().map(|o|json!(o.iter().map(physical).collect::<Vec<_>>())).map_err(|_|internal()),
            ("GET","/api/outputs/bindings")=>Ok(parsed(&self.output_manager.bindings_to_json())),
            ("POST","/api/outputs/bind")=>{
                let role=output_role(field(&v,"role")?)?;
                let outputs=(self.enumerate_outputs)().map_err(|_|internal())?;
                let candidates:Vec<_>=outputs.iter().filter(|o|Some(o.device_path.as_str())==v["device_path"].as_str()).collect();
                if candidates.len()!=1 {return Err(bad("physical_output_not_unique"));}
                let before=self.output_manager.bindings_to_json();
                self.output_manager.bind(role,candidates[0],field(&v,"alias")?).map_err(|_|bad("output_binding_conflict"))?;
                if self.output_manager.save_bindings_to_file(&self.state_dir.join("outputs.json")).is_err() {
                    let _=self.output_manager.load_bindings_from_json(&before);return Err(internal());
                }Ok(parsed(&self.output_manager.bindings_to_json()))
            }
            ("POST","/api/proposals")=>{
                if v["source"]!="auto" {return Err(HttpResponse::empty(403));}
                let mut p=ActionProposal::from_json(&v.to_string()).map_err(|e|bad(&e.0))?;
                p.action_id=None; // IDs are allocated only by the authority.
                self.execute(p)
            }
            ("GET","/api/observations/presentation")=>Ok(self.presentation_hook.observation()),
            _=>self.dynamic(req,&v),
        }
    }
    fn dynamic(&self,req:&HttpRequest,v:&Value) -> ApiResult {
        if let Some(rest)=req.path.strip_prefix("/api/sources/") {
            if req.method=="DELETE" && !rest.contains('/') {
                self.pool.disconnect(rest,"removed").map_err(|_|bad("disconnect_failed"))?;
                let c=self.pool.inner.registry.unregister(rest).map_err(|_|bad("source_not_found"))?;
                if atomic_json(&self.state_dir.join("sources.json"),&json!(self.sources())).is_err() {
                    let _=self.pool.inner.registry.register(c);return Err(internal());
                }
                self.pool.inner.frames.remove_source(rest);return Ok(json!({"removed":true}));
            }
            if let Some((id,operation))=rest.split_once('/') {
                if req.method=="POST" {match operation {
                    "connect"=>{let (id,epoch)=self.pool.connect(id).map_err(|_|bad("connect_failed"))?;return Ok(json!({"session_id":id,"session_epoch":epoch}));}
                    "disconnect"=>{self.pool.disconnect(id,"operator").map_err(|_|bad("disconnect_failed"))?;return Ok(json!({"disconnected":true}));}
                    _=>{}
                }}
            }
        }
        if let Some(role)=req.path.strip_prefix("/api/outputs/bind/") {
            if req.method=="DELETE" {
                let role=output_role(role)?;let before=self.output_manager.bindings_to_json();self.output_manager.unbind(role);
                if self.output_manager.save_bindings_to_file(&self.state_dir.join("outputs.json")).is_err() {
                    let _=self.output_manager.load_bindings_from_json(&before);return Err(internal());
                }return Ok(parsed(&self.output_manager.bindings_to_json()));
            }
        }
        if let Some(rest)=req.path.strip_prefix("/api/actions/") {
            if req.method=="GET" && !rest.contains('/') {
                self.authority.expire_inflight_now();
                return self.authority.get_receipt(rest).map(|r|{let mut v=receipt(&r);v.as_object_mut().unwrap().remove("max_send_ms");v}).ok_or_else(||HttpResponse::empty(404));
            }
            if let Some(id)=rest.strip_suffix("/result") {
                if req.method=="POST" {
                    // The authenticated Recognition role maps to the active session;
                    // a caller's reporter_session_id never supplies this identity.
                    let session=self.authority.snapshot().recognition_session_id.ok_or_else(||HttpResponse::empty(403))?;
                    let r=self.authority.get_receipt(id).ok_or_else(||HttpResponse::empty(404))?;
                    if r.target!=ControlTarget::Ir {return Err(HttpResponse::empty(403));}
                    return self.authority.report_result_now(id,&session,field(v,"outcome")?,v["reason"].as_str().unwrap_or(""),cv(v.get("observed_state").unwrap_or(&Value::Null))?)
                        .map(|r|receipt(&r)).map_err(|e|if e.0=="forbidden_reporter" {HttpResponse::empty(403)} else {bad(&e.0)});
                }
            }
        }
        Err(HttpResponse::empty(404))
    }
    fn preview(&self,path:&str) -> HttpResponse {
        let spec=if path=="/api/preview/tv1.bmp" {self.layout_manager.active().1}
        else {
            let id=if path=="/api/preview/tv2.bmp" {self.output_manager.tv2_source()}
            else {path.strip_prefix("/api/preview/source/").and_then(|s|s.strip_suffix(".bmp")).map(str::to_owned)};
            match id {Some(id)=>{
                if self.pool.inner.registry.snapshot(&id,Instant::now()).is_none() {return HttpResponse::empty(404);}
                match LayoutSpec::single(&id) {Ok(s)=>s,Err(_)=>return bad("invalid_source")}
            },None=>LayoutSpec {name:"empty".into(),regions:vec![]}}
        };
        let mut sources=BTreeMap::new();
        for region in &spec.regions {
            if let Ok(mut sub)=self.pool.inner.frames.subscribe(&region.source_id,"http-preview") {
                sources.insert(region.source_id.clone(),sub.poll_latest(Instant::now(),Duration::from_secs(2)));
            }
        }
        match Compositor::compose_layout(640,360,&spec,0,&sources,&CompositorConfig::default()) {
            Ok(report)=>HttpResponse {status:200,headers:vec![("Content-Type".into(),"image/bmp".into())],body:encode_bmp_bgra(&report.canvas)},
            Err(_)=>internal(),
        }
    }
}

// HttpHandler in the slice brief is transport::RequestHandler in this tree.
impl RequestHandler for DirectorApp {
    fn allowed_roles(&self,method:&str,path:&str) -> &'static [Role] {
        use Role::*;
        match (method,path) {
            ("GET","/api/presentation/target")|("POST","/api/presentation/target"|"/api/presentation/bind_deck"|"/api/presentation/goto"|"/api/presentation/next"|"/api/presentation/prev")=>&[Operator],
            ("POST","/api/control/recognition_session/rotate")=>&[Supervisor],
            ("POST","/api/control/disarm")=>&[Operator,Supervisor],
            ("GET","/api/control/fence")|("POST","/api/proposals")=>&[Recognition],
            ("GET","/api/observations/presentation")=>&[Operator,Recognition],
            ("GET","/api/control/status"|"/api/sources"|"/api/layout"|"/api/outputs/physical"|"/api/outputs/bindings"|"/api/preview/tv1.bmp"|"/api/preview/tv2.bmp")|
            ("POST","/api/control/arm"|"/api/control/lock"|"/api/control/resume"|"/api/control/override"|"/api/sources"|"/api/layout/apply"|"/api/layout/discard"|"/api/program/select"|"/api/outputs/bind")|
            ("PUT","/api/layout/draft")=>&[Operator],
            _=>{
                let source=path.strip_prefix("/api/sources/");
                if source.map_or(false,|s|!s.is_empty() && ((!s.contains('/') && method=="DELETE") || (method=="POST" && s.split_once('/').map_or(false,|(id,op)|!id.is_empty() && matches!(op,"connect"|"disconnect"))))) {return &[Operator];}
                if method=="DELETE" && path.strip_prefix("/api/outputs/bind/").map_or(false,|s|!s.is_empty()&&!s.contains('/')) {return &[Operator];}
                if method=="GET" && path.strip_prefix("/api/preview/source/").and_then(|s|s.strip_suffix(".bmp")).map_or(false,|s|!s.is_empty()&&!s.contains('/')) {return &[Operator];}
                if let Some(s)=path.strip_prefix("/api/actions/") {
                    if method=="GET" && !s.is_empty()&&!s.contains('/') {return &[Operator,Recognition];}
                    if method=="POST" && s.strip_suffix("/result").map_or(false,|s|!s.is_empty()&&!s.contains('/')) {return &[Recognition];}
                }
                // Transport denies empty role lists with 403. Admit authenticated
                // roles only to let the domain return the required unknown 404.
                &[Operator,Supervisor,Recognition]
            }
        }
    }
    fn handle(&self,request:HttpRequest) -> HandlerFuture<'_,HttpResponse> {
        Box::pin(async move {
            let permit=if request.method=="GET" && request.path.starts_with("/api/preview/") {
                if !request.role.map_or(false,|r|self.allowed_roles(&request.method,&request.path).contains(&r)) {return HttpResponse::empty(403);}
                match self.previews.clone().try_acquire_owned() {Ok(p)=>Some(p),Err(_)=>return HttpResponse::empty(503)}
            } else {None};
            let app=self.clone();
            tokio::task::spawn_blocking(move||{let _permit=permit;app.dispatch(request)}).await.unwrap_or_else(|_|internal())
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::auth::{test_config, AuthPolicy};
    use crate::session_pool::MockReceiverBackend;
    use crate::transport::{BridgeConnection, BridgeHandler, RunningServer, TransportConfig, TransportServer};
    use std::sync::atomic::{AtomicU64, Ordering};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio::net::TcpStream;
    use tokio::time::timeout;

    struct NoBridge;
    impl BridgeHandler for NoBridge {
        fn on_connected(&self, _connection: BridgeConnection) -> HandlerFuture<'_, ()> {
            Box::pin(async {})
        }
    }
    struct StateDir(PathBuf);
    impl StateDir {
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let path = std::env::temp_dir().join(format!("director-c2-{}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed)));
            std::fs::create_dir(&path).unwrap();
            Self(path)
        }
    }
    impl Drop for StateDir {
        fn drop(&mut self) { std::fs::remove_dir_all(&self.0).unwrap(); }
    }
    struct Fixture {
        server: RunningServer,
        app: Arc<DirectorApp>,
        backend: Arc<MockReceiverBackend>,
    }
    impl Fixture {
        async fn open(path: &Path) -> Self {
            let backend = Arc::new(MockReceiverBackend::default());
            let pool = Arc::new(SessionPool::new(Arc::new(SourceRegistry::default()), Arc::new(FrameDistributor::new()), backend.clone(), None));
            let outputs: OutputEnumerator = Arc::new(|| Ok((1..=3).map(|n| PhysicalOutput {
                device_path: format!("local-output-{n}"), adapter_luid_low: 1, adapter_luid_high: 0,
                target_id: n, connector_instance: n, output_technology: 5,
                friendly_name: format!("TV{n}"), gdi_name: format!("DISPLAY{n}"),
                edid_manufacture_id: 1, edid_product_code_id: n as u16,
                bounds: OutputRect { x: 0, y: 0, width: 1920, height: 1080 }, is_primary: false,
            }).collect()));
            let app = Arc::new(DirectorApp::open(path, pool, outputs, Arc::new(UnselectedPresentationHook)).unwrap());
            let server = TransportServer::start(TransportConfig {
                bind_addr: ([127, 0, 0, 1], 0).into(), ..Default::default()
            }, Arc::new(AuthPolicy::new(test_config()).unwrap()), app.clone(), Arc::new(NoBridge)).await.unwrap();
            Self { server, app, backend }
        }
        async fn request(&self, role: &str, method: &str, path: &str, body: Value) -> (u16, String, Vec<u8>) {
            timeout(Duration::from_secs(5), async {
                let body = serde_json::to_vec(&body).unwrap();
                let mut stream = TcpStream::connect(self.server.addr).await.unwrap();
                let headers = format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", role.repeat(32), body.len());
                stream.write_all(headers.as_bytes()).await.unwrap();
                stream.write_all(&body).await.unwrap();
                let mut bytes = Vec::new();
                stream.read_to_end(&mut bytes).await.unwrap();
                let split = bytes.windows(4).position(|v| v == b"\r\n\r\n").unwrap();
                let headers = String::from_utf8(bytes[..split].to_vec()).unwrap();
                let status = headers.split_whitespace().nth(1).unwrap().parse().unwrap();
                (status, headers, bytes[split + 4..].to_vec())
            }).await.expect("bounded loopback request")
        }
        async fn json(&self, role: &str, method: &str, path: &str, body: Value) -> Value {
            let (status, _, bytes) = self.request(role, method, path, body).await;
            assert_eq!(status, 200, "{method} {path}: {}", String::from_utf8_lossy(&bytes));
            serde_json::from_slice(&bytes).unwrap()
        }
    }
    fn proposal(fence: &Value, target: &str, request_id: &str, desired: Value) -> Value {
        json!({"request_id":request_id,"target":target,"source":"auto",
            "action_kind":if target == "program" {"select_source"} else {"send"},
            "desired_state":desired,"boot_epoch":fence["boot_epoch"],
            "recognition_session_id":fence["recognition_session_id"],"fence_id":fence["fence_id"],
            "expected_generation":fence["target_generations"][target],"ttl_ms":5000,"capture_age_ms":0})
    }

    #[tokio::test]
    async fn supervisor_and_recognition_permissions_over_loopback() {
        let dir = StateDir::new();
        let mut f = Fixture::open(&dir.0).await;
        let armed = f.json("o", "POST", "/api/control/arm", json!({})).await;
        assert_eq!(armed["armed"], true);
        let disarmed = f.json("s", "POST", "/api/control/disarm", json!({})).await;
        assert_eq!(disarmed["armed"], false);
        let rotated = f.json("s", "POST", "/api/control/recognition_session/rotate", json!({})).await;
        assert!(rotated["recognition_session_id"].is_string());
        assert_ne!(rotated["recognition_session_id"], disarmed["recognition_session_id"]);
        for (role, path, body) in [
            ("s", "/api/control/arm", json!({})),
            ("s", "/api/proposals", json!({"source":"auto"})),
            ("r", "/api/control/arm", json!({})),
            ("r", "/api/proposals", json!({"source":"manual","target":"ir","request_id":"forged","action_kind":"send","desired_state":null})),
        ] {
            assert_eq!(f.request(role, "POST", path, body).await.0, 403);
        }
        let after = f.json("o", "GET", "/api/control/status", json!({})).await;
        assert_eq!(after, rotated, "forbidden requests must not mutate authority");
        f.server.shutdown().await.unwrap();
    }

    #[tokio::test]
    async fn four_source_layout_program_ir_previews_and_restart() {
        let dir = StateDir::new();
        let mut f = Fixture::open(&dir.0).await;
        for n in 1..=4 {
            let id = format!("source-{n}");
            f.json("o", "POST", "/api/sources", json!({"source_id":id,"alias":format!("Sender {n}"),"endpoint":{"host":format!("sender-{n}"),"remote_display":n}})).await;
            let connected = f.json("o", "POST", &format!("/api/sources/{id}/connect"), json!({})).await;
            let sink = f.backend.sink(connected["session_id"].as_u64().unwrap()).unwrap();
            assert!(sink.push_frame(FrameInput {remote_display:n as usize,width:2,height:2,stride:8,format:PixelFormat::Bgra8,bytes:[n as u8, 80, 200, 255].repeat(4)}, Instant::now()));
        }
        assert_eq!(f.backend.start_count(), 4);
        let sources = f.json("o", "GET", "/api/sources", json!({})).await;
        assert_eq!(sources.as_array().unwrap().len(), 4);
        for source in sources.as_array().unwrap() { assert_eq!(source["last_frame_seq"], 1); }
        let before = f.json("o", "GET", "/api/layout", json!({})).await;
        let draft = parsed(&LayoutSpec::quad_2x2(["source-1","source-2","source-3","source-4"]).unwrap().to_json());
        let edited = f.json("o", "PUT", "/api/layout/draft", draft.clone()).await;
        assert_eq!(edited["active"], before["active"]);
        assert_eq!(edited["revision"], before["revision"]);
        assert_eq!(edited["draft"], draft);
        let applied = f.json("o", "POST", "/api/layout/apply", json!({})).await;
        assert_eq!(applied["active"], draft);
        assert_eq!(applied["draft"], draft);
        assert_eq!(applied["revision"].as_u64().unwrap(), before["revision"].as_u64().unwrap() + 1);
        let selected = f.json("o", "POST", "/api/program/select", json!({"request_id":"manual-select","source_id":"source-2"})).await;
        assert_eq!(selected["status"], "completed");
        assert_eq!(f.app.output_manager.tv2_source().as_deref(), Some("source-2"));
        assert_eq!(f.backend.start_count(), 4, "selection must reuse existing receivers");
        let physical = f.json("o", "GET", "/api/outputs/physical", json!({})).await;
        assert_eq!(physical.as_array().unwrap().len(), 3);
        for (n, role) in [(1,"tv1_layout"),(2,"tv2_program"),(3,"tv3_presentation")] {
            f.json("o", "POST", "/api/outputs/bind", json!({"role":role,"device_path":format!("local-output-{n}"),"alias":format!("TV{n}")})).await;
        }
        let bindings = f.json("o", "GET", "/api/outputs/bindings", json!({})).await;
        for path in ["/api/preview/tv1.bmp","/api/preview/tv2.bmp","/api/preview/source/source-1.bmp"] {
            let (status, headers, bmp) = f.request("o", "GET", path, json!({})).await;
            assert_eq!(status, 200);
            assert!(headers.to_lowercase().contains("content-type: image/bmp"));
            assert_eq!(&bmp[..2], b"BM");
            assert_eq!(u32::from_le_bytes(bmp[2..6].try_into().unwrap()) as usize, bmp.len());
            assert_eq!(i32::from_le_bytes(bmp[18..22].try_into().unwrap()), 640);
            assert_eq!(i32::from_le_bytes(bmp[22..26].try_into().unwrap()).abs(), 360);
        }
        f.json("s", "POST", "/api/control/recognition_session/rotate", json!({})).await;
        let armed = f.json("o", "POST", "/api/control/arm", json!({})).await;
        assert_eq!(armed["armed"], true);
        let fence = f.json("r", "GET", "/api/control/fence", json!({})).await;
        let switched = f.json("r", "POST", "/api/proposals", proposal(&fence,"program","auto-program",json!({"source_id":"source-3"}))).await;
        assert_eq!(switched["status"], "completed");
        assert_eq!(f.app.output_manager.tv2_source().as_deref(), Some("source-3"));
        assert_eq!(f.backend.start_count(), 4);
        let grant = f.json("r", "POST", "/api/proposals", proposal(&fence,"ir","auto-ir",json!({"code":"synthetic"}))).await;
        assert_eq!(grant["status"], "executing");
        assert!(grant["max_send_ms"].as_i64().unwrap() > 0);
        let action = format!("/api/actions/{}", grant["action_id"].as_str().unwrap());
        let pending = f.json("r", "GET", &action, json!({})).await;
        assert_eq!(pending["status"], "executing");
        assert!(pending.get("max_send_ms").is_none());
        let result = f.json("r", "POST", &format!("{action}/result"), json!({"outcome":"completed","reason":"sent","observed_state":{"sent":true}})).await;
        assert_eq!(result["status"], "completed");
        assert_eq!(result["observed_state"], json!({"sent":true}));
        for role in ["o","r"] { assert_eq!(f.json(role,"GET",&action,json!({})).await, result); }
        f.server.shutdown().await.unwrap();
        drop(f);
        let mut reopened = Fixture::open(&dir.0).await;
        let restored = reopened.json("o","GET","/api/sources",json!({})).await;
        assert_eq!(restored.as_array().unwrap().len(), 4);
        for (old, new) in sources.as_array().unwrap().iter().zip(restored.as_array().unwrap()) {
            for key in ["source_id","alias","endpoint"] { assert_eq!(old[key], new[key]); }
        }
        assert_eq!(reopened.json("o","GET","/api/layout",json!({})).await["active"], draft);
        assert_eq!(reopened.json("o","GET","/api/outputs/bindings",json!({})).await, bindings);
        let status = reopened.json("o","GET","/api/control/status",json!({})).await;
        assert_eq!(status["armed"], false);
        assert_ne!(status["boot_epoch"], armed["boot_epoch"]);
        assert_eq!(reopened.backend.start_count(), 0, "restoration must not reconnect receivers");
        reopened.server.shutdown().await.unwrap();
    }
}
