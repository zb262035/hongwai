//! Authenticated domain routes. Blocking receivers, persistence and composition
//! run off the async transport workers; execution grants are never replayed.
use crate::auth::{Role, AuthPolicy};
use crate::session_pool::SessionPool;
use crate::credential_vault::{CredentialVault, VaultError};
use crate::hotkey_devices::{Command, Grant};
use crate::hotkey_ingress::HotkeyService;
use crate::output_controller::OutputController;
use crate::local_window::{format_hwnd, parse_hwnd, LocalWindowError, LocalWindowInfo, LocalWindowManager, PlacedWindowSummary, PlacementMode};
use crate::transport::{HandlerFuture, HttpRequest, HttpResponse, RequestHandler};
use flate2::{write::GzEncoder, Compression};
use hongwai_director::*;
use http::header::ACCEPT_ENCODING;
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tokio::sync::Semaphore;

pub trait PresentationHook: Send + Sync {
    fn execute_hotkey_until(&self, action:&str, desired:&ControlValue, deadline:Instant) -> (ActionStatus,String,ControlValue) {
        self.execute_manual_until(action,desired,deadline)
    }
    fn execute_auto_until(&self, action: &str, desired: &ControlValue, _deadline: Instant) -> (ActionStatus,String,ControlValue) { self.execute_auto(action,desired) }
    fn execute_manual_until(&self, action: &str, desired: &ControlValue, _deadline: Instant) -> (ActionStatus,String,ControlValue) { self.execute_manual(action,desired) }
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
    pub hotkeys: Option<Arc<HotkeyService>>,
    pub cast_ingress: Arc<Mutex<Option<Arc<crate::lan_cast_ingress::CastIngress>>>>,
    pub overlays: Arc<crate::overlay_store::OverlayStore>,
    pub authority: Arc<ControlAuthority>,
    policy: Arc<AuthPolicy>,
    pub pool: Arc<SessionPool>,
    pub layout_manager: Arc<LayoutManager>,
    pub output_manager: Arc<OutputManager>,
    pub state_dir: PathBuf,
    enumerate_outputs: OutputEnumerator,
    presentation_hook: Arc<dyn PresentationHook>,
    vault: Option<Arc<CredentialVault>>,
    output_controller: Option<Arc<OutputController>>,
    local_windows: Arc<LocalWindowManager>,
    previews: Arc<Semaphore>,
    // Serializes file configuration mutations only; never backend teardown or authority.
    config_lock: Arc<Mutex<()>>,
    rotation_lock: Arc<Mutex<()>>,
    presentation_lane: Arc<control_lane::Lane>,
    program_lane: Arc<control_lane::Lane>,
    admission: Arc<Mutex<()>>,
    control_changed: tokio::sync::watch::Sender<()>,
}

type ApiResult = Result<Value, HttpResponse>;
fn normalize_position(v:&mut Value)->Result<(),HttpResponse> {
    if v["page"].as_u64().filter(|n|*n>0).is_none() || ["click","step"].iter().any(|k|v.get(*k).map_or(false,|n|n.as_u64().is_none())) {return Err(bad("invalid_position"));}
    let click=v["click"].as_u64();let step=v["step"].as_u64();
    if click.is_some() && step.is_some() && click!=step {return Err(bad("conflicting_step_click"));}
    let resolved=click.or(step).unwrap_or(0);v["click"]=json!(resolved);v["step"]=json!(resolved);Ok(())
}
fn bad(reason: &str) -> HttpResponse { HttpResponse::json(400, json!({"error":reason})) }
fn vault_error(e:VaultError) -> HttpResponse {match e {
    VaultError::InvalidReference=>bad("invalid_credential_ref"),VaultError::InvalidSecret=>bad("invalid_secret"),
    _=>HttpResponse::json(503,json!({"error":"credential_vault_unavailable"})),
}}
fn decode_reference(s:&str)->Option<String> {
    let mut bytes=s.bytes();let mut out=Vec::new();
    while let Some(b)=bytes.next() {out.push(if b==b'%' {let a=(bytes.next()? as char).to_digit(16)?;let b=(bytes.next()? as char).to_digit(16)?;(a*16+b) as u8} else {b});}
    String::from_utf8(out).ok()
}
fn local_window_value(w: &LocalWindowInfo) -> Value {
    json!({"hwnd":format_hwnd(w.hwnd),"pid":w.pid,"thread_id":w.thread_id,"class_name":w.class_name,"process_name":w.process_name,"title":w.title,"minimized":w.minimized,
        "bounds":{"x":w.bounds.x,"y":w.bounds.y,"width":w.bounds.width,"height":w.bounds.height}})
}
fn placed_window_value(p: &PlacedWindowSummary) -> Value {
    json!({"hwnd":format_hwnd(p.hwnd),"pid":p.pid,"thread_id":p.thread_id,"class_name":p.class_name,"process_name":p.process_name,"title":p.title,"mode":p.mode.as_str()})
}
fn local_window_error(e: LocalWindowError) -> HttpResponse {
    use LocalWindowError::*;
    let status=match e { WindowHung|WindowTimedOut|RestoreStackFull=>409, WindowNotFound=>404, WindowForbidden|WindowAccessDenied=>403,
        InvalidHwnd|InvalidPid|InvalidThreadId|InvalidClassName|InvalidMode|NoPlacedWindow=>400, PlaceFailed|RestoreFailed=>500 };
    HttpResponse::json(status,json!({"error":e.code()}))
}
fn overlay_error(code:&str)->HttpResponse {if code=="overlay_storage_error" {internal()} else {bad(code)}}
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
fn query_request_id(query: &str) -> Result<String,HttpResponse> {
    fn decode(s: &str) -> Option<String> {
        let mut out=Vec::new(); let mut bytes=s.bytes();
        while let Some(b)=bytes.next() { out.push(match b { b'+' => b' ', b'%' => {
            let a=(bytes.next()? as char).to_digit(16)?;let b=(bytes.next()? as char).to_digit(16)?;(a*16+b) as u8
        }, _=>b }); }
        String::from_utf8(out).ok()
    }
    let mut found=None;
    for part in query.split('&') {
        let (key,value)=part.split_once('=').unwrap_or((part,""));
        if decode(key).ok_or_else(||bad("invalid_query"))?=="request_id" {
            if found.is_some() {return Err(bad("invalid_request_id"));}
            found=Some(decode(value).filter(|s|!s.is_empty()).ok_or_else(||bad("invalid_request_id"))?);
        }
    }
    found.ok_or_else(||bad("missing_request_id"))
}
fn target_state(t: &TargetState) -> Value {
    json!({"generation":t.generation,"manual_generation":t.manual_generation,"locked":t.locked,"locks":{"operator":t.locks.operator,"supervisor":t.locks.supervisor,"hotkey_pause":t.locks.hotkey_pause},"suppress_until_ms":t.suppress_until_ms,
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
    if credential_ref.as_deref()==Some("__cast_passphrase__") {return Err(bad("reserved_credential_ref"));}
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
        enumerate_outputs: OutputEnumerator, presentation_hook: Arc<dyn PresentationHook>, policy: Arc<AuthPolicy>) -> io::Result<Self> {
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
        let authority = Arc::new(ControlAuthority::default());
        authority.rotate_recognition_session(Some("bootstrap".into())).map_err(io::Error::other)?;
        policy.bind_initial_session("bootstrap");
        Ok(Self {cast_ingress:Arc::new(Mutex::new(None)),overlays:Arc::new(crate::overlay_store::OverlayStore::open(&state_dir)),authority,policy,pool,layout_manager,output_manager,
            state_dir,enumerate_outputs,presentation_hook,local_windows:Arc::new(LocalWindowManager::win32()),vault:None,output_controller:None,previews:Arc::new(Semaphore::new(2)),rotation_lock:Arc::new(Mutex::new(())),presentation_lane:Arc::default(),program_lane:Arc::default(),admission:Arc::default(),config_lock:Arc::new(Mutex::new(())),control_changed:tokio::sync::watch::channel(()).0,hotkeys:None})
    }
    pub fn cast_passphrase(&self)->Result<Option<String>,VaultError> {self.vault.as_ref().ok_or(VaultError::InvalidFormat)?.get("__cast_passphrase__")}
    pub fn register_cast_source(&self,id:&str,index:usize)->Result<(),String> {
        let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());
        if self.pool.inner.registry.snapshot(id,Instant::now()).is_some() {return Ok(());}
        let source=SourceConfig {source_id:id.into(),alias:["产品","数据","模型","智能体"][index].into(),endpoint:SourceEndpoint {host:"127.0.0.1".into(),..Default::default()}};
        self.pool.inner.registry.register(source).map_err(|_|"cast_source_failed")?;
        if atomic_json(&self.state_dir.join("sources.json"),&json!(self.sources())).is_err() {let _=self.pool.inner.registry.unregister(id);return Err("cast_source_failed".into());}Ok(())
    }
    pub fn with_local_windows(mut self, local_windows: Arc<LocalWindowManager>) -> Self { self.local_windows = local_windows; self }
    pub fn with_vault(mut self, vault:Arc<CredentialVault>) -> Self {self.vault=Some(vault);self}
    pub fn with_output_controller(mut self, controller:Arc<OutputController>) -> Self {self.output_controller=Some(controller);self}
    fn output_status(&self) -> Value {self.output_controller.as_ref().map_or_else(||json!({"mode":"off","roles":{}}),|c|c.status_json())}
    fn wake_outputs(&self) {if let Some(c)=&self.output_controller {c.reconcile_now();}}
    pub async fn run_expiry(authority: Arc<ControlAuthority>, mut shutdown: tokio::sync::oneshot::Receiver<()>) {
        let mut interval=tokio::time::interval(Duration::from_millis(200));
        loop {tokio::select! { _=interval.tick()=>{authority.expire_inflight_now();}, _=&mut shutdown=>break }}
    }
    fn sources(&self) -> Vec<Value> {
        self.pool.inner.registry.list_snapshots(Instant::now()).iter().map(source_value).collect()
    }
    fn layout(&self) -> Value {
        let (revision,active)=self.layout_manager.active();
        json!({"revision":revision,"active":parsed(&active.to_json()),"draft":parsed(&self.layout_manager.preview().to_json())})
    }
    pub(crate) fn execute_hotkey(&self, grant: &Grant<'_>) -> Result<Value, &'static str> {
        let press = grant.press;
        let (target, action, payload) = match press.action {
            Command::SelectSource => (ControlTarget::Program, "select_source", json!({"source_id":press.source_id})),
            Command::StepNext => (ControlTarget::Presentation, "next", json!({})),
            Command::StepPrev => (ControlTarget::Presentation, "prev", json!({})),
            Command::PauseAuto | Command::ResumeAuto => {
                grant.check()?;
                self.authority.hotkey_pause(press.action==Command::PauseAuto);
                self.control_changed.send_replace(());
                return Ok(json!({"status":"completed","reason":"completed"}))
            }
        };
        // The request identifier for replay stays in the per-device window.
        let id = format!("hk-{}-{}", self.authority.now_ms(), press.request_id_for_authority());
        let mut p = ActionProposal::manual(id, target, action, cv(&payload).map_err(|_|"invalid_hotkey_payload")?);
        p.expected_generation = press.expected_manual_generation;
        let result = self.execute_checked(p,Some(grant));
        // Never disclose presentation observations or internal action details to a sender.
        let (status,reason) = match result {
            Ok(v) => (v["status"].clone(),v["reason"].clone()),
            Err(response) => {
                let body=serde_json::from_slice::<Value>(&response.body).unwrap_or_default();
                (json!("rejected"), body["error"].clone())
            }
        };
        let code=reason.as_str().unwrap_or("");
        let reason=match code {
            "" | "completed" if status=="completed"=>"completed",
            "stale_view" | "expired" | "execution_timeout" | "config_changed" | "device_revoked" |
            "listener_disabled" | "source_not_found" | "presentation_unselected" | "native_unavailable" |
            "deck_mismatch" | "bridge_disconnected" | "ack_timeout" | "step_unsupported" |
            "step_unconfirmed" | "invalid_ack_evidence" | "bridge_reconnected" | "bridge_unavailable" |
            "program_queue_busy" | "presentation_queue_busy" | "com_timeout" | "not_running" =>code,
            _=>"execution_failed",
        };
        Ok(json!({"status":status,"reason":reason}))
    }
    fn execute(&self,p: ActionProposal) -> ApiResult {
        self.execute_checked(p,None)
    }
    fn execute_checked(&self,mut p: ActionProposal, hotkey:Option<&Grant<'_>>) -> ApiResult {
        let wait_until = Instant::now()+Duration::from_millis(800);
        let wait_until = hotkey.map_or(wait_until, |g|g.deadline.min(wait_until));
        // Validate executor support before consuming arbitration state.
        let mut desired = wire(&p.desired_state);
        if p.target == ControlTarget::Presentation && p.action_kind == "goto" {
            normalize_position(&mut desired)?; p.desired_state=cv(&desired)?;
        }
        if p.target == ControlTarget::Presentation {
            if p.source == ActionSource::Auto && !matches!(p.action_kind.as_str(), "goto"|"next"|"prev") { return Err(HttpResponse::empty(403)); }
            if matches!(p.action_kind.as_str(), "goto"|"next"|"prev") {
                let obj = desired.as_object().ok_or_else(||bad("invalid_payload"))?;
                let valid = if p.action_kind == "goto" {
                    obj.keys().all(|k| matches!(k.as_str(), "page"|"click"|"step")) && desired["page"].as_u64().map_or(false, |n| n >= 1)
                        && ["click","step"].iter().all(|k| obj.get(*k).map_or(true, |n| n.as_u64().is_some()))
                } else { obj.is_empty() };
                if !valid { return Err(bad("invalid_payload")); }
            }
        }
        if p.target == ControlTarget::Ir && (p.action_kind != "send_ir" || desired.as_object().map_or(true, |o| o.len()!=1) || desired["ir_code"].as_str().map_or(true, |s|s.trim().is_empty())) { return Err(bad("invalid_ir_payload")); }
        let selected=if p.target==ControlTarget::Program {
            if p.action_kind!="select_source" {return Err(bad("invalid_action_kind"));}
            let v=wire(&p.desired_state);
            let id=field(&v,"source_id")?.to_owned();
            Some(id)
        } else {None};
        if !matches!(p.target,ControlTarget::Program|ControlTarget::Ir|ControlTarget::Presentation) {return Err(bad("unsupported_target"));}
        let admission=self.admission.lock().unwrap();
        let prior=self.authority.get_receipt_by_request_id(&p.request_id);
        if prior.is_none() {
            if let Some(ref id) = selected {
                let snap = self.pool.inner.registry.snapshot(id, Instant::now()).ok_or_else(|| bad("source_not_found"))?;
                if p.source == ActionSource::Auto {
                    let (_, active_layout) = self.layout_manager.active();
                    if !active_layout.regions.iter().any(|r| r.source_id == *id) {return Err(bad("source_not_in_tv1_layout"));}
                    if snap.status != SourceStatus::Receiving {return Err(bad("source_offline"));}
                }
            }
        }
        let submitted = if let Some(grant)=hotkey {
            grant.check().map_err(bad)?;
            self.authority.submit_hotkey(p.clone())
        } else {self.authority.submit_now(p.clone())};
        let r=submitted.map_err(|e|if e.0=="request_id_conflict" {HttpResponse::json(409,json!({"error":e.0}))} else {bad(&e.0)})?;
        if r.status==ActionStatus::Rejected && r.reason=="request_id_conflict" {return Err(HttpResponse::json(409,receipt(&r)));}
        // A repeated request can return its receipt, never its IR send grant.
        if prior.is_some() || r.status!=ActionStatus::Accepted {
            let mut v=receipt(&r);v.as_object_mut().unwrap().remove("max_send_ms");return Ok(v);
        }
        // Admission/dedup precedes serialization; execution deadline starts only
        // once this action owns the presentation dispatch lane.
        let manual = p.source == ActionSource::Manual;
        if manual { self.control_changed.send_replace(()); }
        let permit = match p.target {
            ControlTarget::Program => self.program_lane.enter_until(&r.action_id, manual, admission,wait_until),
            ControlTarget::Presentation => self.presentation_lane.enter_until(&r.action_id, manual, admission,wait_until),
            _ => { drop(admission); None },
        };
        let r=self.authority.mark_executing_now(&r.action_id).map_err(|e|bad(&e.0))?;
        if r.status!=ActionStatus::Executing {return Ok(receipt(&r));}
        if p.target==ControlTarget::Ir {return Ok(receipt(&r));}
        let remaining_ms=r.exec_deadline_ms.unwrap_or(r.updated_at_ms+2000).saturating_sub(self.authority.now_ms());
        if remaining_ms<=0 {
            self.authority.expire_inflight_now();
            let mut expired=self.authority.get_receipt(&r.action_id).unwrap_or(r);
            // Authority expiry uses a strict greater-than comparison; equality
            // still has zero dispatch budget and must produce a terminal receipt.
            if expired.status==ActionStatus::Executing {
                expired=self.authority.finish_internal(&expired.action_id,"unknown","execution_timeout",ControlValue::Null,self.authority.now_ms()).map_err(|e|bad(&e.0))?;
            }
            return Ok(receipt(&expired));
        }
        let deadline=Instant::now()+Duration::from_millis(remaining_ms as u64);
        let deadline=hotkey.map_or(deadline,|g|g.deadline.min(deadline));
        if let Some(grant) = hotkey {
            if let Err(code) = grant.check() {
                let outcome=if code=="expired" {"unknown"} else {"failed"};
                let r=self.authority.finish_internal(&r.action_id,outcome,code,ControlValue::Null,self.authority.now_ms()).map_err(|e|bad(&e.0))?;
                return Ok(receipt(&r));
            }
        }
        if permit.is_none() {
            let busy = if p.target==ControlTarget::Program {"program_queue_busy"} else {"presentation_queue_busy"};
            let r=self.authority.finish_internal(&r.action_id,"failed",busy,ControlValue::Null,self.authority.now_ms()).map_err(|e|bad(&e.0))?;
            return Ok(receipt(&r));
        }
        let (status,reason,observed)=if let Some(id)=selected {
            self.output_manager.select_tv2_source(Some(id.clone()));
            {self.wake_outputs();let status=self.output_status();let tv2=&status["roles"]["tv2_program"];
            (ActionStatus::Completed,"completed".into(),cv(&json!({"source_id":id,"tv2_window_open":tv2["window_open"].as_bool().unwrap_or(false),"tv2_binding_state":tv2["binding_state"].as_str().unwrap_or("unbound")}))?)}
        } else if hotkey.is_some() {
            self.presentation_hook.execute_hotkey_until(&p.action_kind,&p.desired_state,deadline)
        } else if p.source==ActionSource::Manual {self.presentation_hook.execute_manual_until(&p.action_kind,&p.desired_state,deadline)} else {self.presentation_hook.execute_auto_until(&p.action_kind,&p.desired_state,deadline)};
        let outcome=match status {ActionStatus::Completed=>"completed",ActionStatus::Failed=>"failed",_=>"unknown"};
        let r=self.authority.finish_internal(&r.action_id,outcome,&reason,observed,self.authority.now_ms()).map_err(|e|bad(&e.0))?;
        Ok(receipt(&r))
    }
    fn dispatch(&self, req: HttpRequest) -> HttpResponse {
        let allowed=self.allowed_roles(&req.method,&req.path);
        if !req.role.map_or(false,|r|allowed.contains(&r)) {return HttpResponse::empty(403);}
        if req.method=="GET" && req.path.starts_with("/api/preview/") {return self.preview(&req.path, accepts_gzip(&req.headers));}
        if matches!((req.method.as_str(), req.path.as_str()), ("GET", "/api/control/fence") | ("POST", "/api/proposals")) && !req.recognition_principal.as_ref().map_or(false, |p|p.active) {return HttpResponse::empty(403);}
        let guarded=matches!((req.method.as_str(),req.path.as_str()),("GET","/api/control/fence")|("POST","/api/control/recognition_session/rotate"));
        let _rotation=if guarded {Some(self.rotation_lock.lock().unwrap_or_else(|e|e.into_inner()))} else {None};
        if matches!(req.path.as_str(),"/api/control/fence"|"/api/proposals") {
            let valid=req.recognition_principal.as_ref().map_or(false,|p|p.active
                && self.policy.is_active_session(&p.session_id)
                && Some(p.session_id.as_str())==self.authority.snapshot().recognition_session_id.as_deref());
            if !valid {return HttpResponse::empty(403);}
        }
        let result=self.route(&req);
        if result.is_ok() && req.method == "POST" && req.path.starts_with("/api/control/") {
            self.control_changed.send_replace(());
        }
        let mut response=match result {Ok(v)=>HttpResponse::json(200,v),Err(r)=>r};
        if req.path=="/api/control/recognition_session/rotate" || req.path.starts_with("/api/hotkeys") || req.path.starts_with("/api/credentials") || req.path.starts_with("/api/cast/") || req.path.ends_with("/overlay/bitmap") {response.headers.push(("Cache-Control".into(),"no-store".into()));}
        response
    }
    fn route(&self, req: &HttpRequest) -> ApiResult {
        if req.path=="/api/hotkeys" || req.path.starts_with("/api/hotkeys/") {
            if req.method=="POST" && req.path=="/api/hotkeys/resume" {
                if !req.body.is_empty() && serde_json::from_slice::<Value>(&req.body).ok()!=Some(json!({})) {
                    return Err(bad("invalid_hotkey_payload"));
                }
                self.authority.hotkey_pause(false);
                self.control_changed.send_replace(());
                return Ok(json!({"resumed":true}));
            }
            return self.hotkeys.as_ref().ok_or_else(||bad("hotkey_storage_error"))?
                .operator(self,&req.method,&req.path,&req.body).map_err(bad)
        }
        let mut v:Value=if req.body.is_empty() {json!({})} else {serde_json::from_slice(&req.body).map_err(|_|bad("invalid_json"))?};
        let path=req.path.as_str();
        match (req.method.as_str(),path) {
            ("GET","/api/tv3/windows")=>{
                let (windows,placed,count)=self.local_windows.list_windows().map_err(local_window_error)?;
                Ok(json!({"windows":windows.iter().map(local_window_value).collect::<Vec<_>>(),"placed":placed.as_ref().map(placed_window_value),"restore_count":count}))
            }
            ("POST","/api/tv3/window/place")=>{
                let hwnd=parse_hwnd(field(&v,"hwnd")?).map_err(local_window_error)?;
                let pid=v.get("pid").and_then(Value::as_u64).and_then(|n|u32::try_from(n).ok()).filter(|n|*n>0).ok_or_else(||bad("invalid_pid"))?;
                let thread_id=v.get("thread_id").and_then(Value::as_u64).and_then(|n|u32::try_from(n).ok()).filter(|n|*n>0).ok_or_else(||bad("invalid_thread_id"))?;
                let class_name=v.get("class_name").and_then(Value::as_str).filter(|s|!s.trim().is_empty()).ok_or_else(||bad("invalid_class_name"))?;
                let mode=match v.get("mode") { None|Some(Value::Null)=>PlacementMode::Maximize,
                    Some(Value::String(s))=>PlacementMode::parse(s).map_err(local_window_error)?, _=>return Err(bad("invalid_mode")) };
                let physical=(self.enumerate_outputs)().map_err(|_|internal())?;
                let states=self.output_manager.reconcile(&physical);
                let p=match &states[&OutputRole::Tv3Presentation] {
                    BindingStatus::Unbound=>return Err(bad("tv3_output_not_bound")),
                    BindingStatus::PendingRebind{..}=>return Err(bad("tv3_output_pending_rebind")), BindingStatus::Bound(p)=>p,
                };
                let (placed,count)=self.local_windows.place_window(hwnd,pid,thread_id,class_name,p.bounds,mode).map_err(local_window_error)?;
                Ok(json!({"placed":placed_window_value(&placed),"restore_count":count,"target_bounds":{"x":p.bounds.x,"y":p.bounds.y,"width":p.bounds.width,"height":p.bounds.height}}))
            }
            ("POST","/api/tv3/window/restore")=>{
                let (outcome,count)=self.local_windows.restore_placed().map_err(local_window_error)?;
                Ok(json!({"restored":outcome.restored,"reason":outcome.reason,"hwnd":format_hwnd(outcome.hwnd),"pid":outcome.pid,"restore_count":count}))
            }
            ("GET","/api/cast/status")=>{
                let ingress=self.cast_ingress.lock().unwrap_or_else(|e|e.into_inner()).clone();
                Ok(ingress.map_or_else(||json!({"available":false,"enabled":false,"base_port":null,"lan_ips":[],"passphrase_configured":self.cast_passphrase().ok().flatten().is_some(),"slots":[]}),|c|c.status()))
            },
            ("PUT","/api/cast/passphrase")=>{
                let p=field(&v,"passphrase")?;
                if v.as_object().map_or(true,|o|o.len()!=1) || !crate::lan_cast_backend::valid_passphrase(p) {return Err(bad("invalid_cast_passphrase"));}
                let _rotation=self.rotation_lock.lock().unwrap_or_else(|e|e.into_inner());
                let vault=self.vault.as_ref().ok_or_else(||HttpResponse::json(503,json!({"error":"credential_vault_unavailable"})))?;
                if p.is_empty() {vault.remove("__cast_passphrase__").map_err(vault_error)?;} else {vault.put("__cast_passphrase__",p).map_err(vault_error)?;}
                if let Some(ingress)=self.cast_ingress.lock().unwrap_or_else(|e|e.into_inner()).clone() {ingress.set_passphrase(if p.is_empty(){None}else{Some(p.into())}).map_err(|_|internal())?;}
                Ok(json!({"passphrase_configured":!p.is_empty()}))
            },
            ("GET","/api/credentials")=>Ok(json!({"available":self.vault.is_some(),"refs":self.vault.as_ref().map_or_else(Vec::new,|v|v.list_refs())})),
            ("POST","/api/credentials")=>{
                let vault=self.vault.as_ref().ok_or_else(||HttpResponse::json(503,json!({"error":"credential_vault_unavailable"})))?;
                let reference=field(&v,"credential_ref")?;
                if reference=="__cast_passphrase__" {return Err(bad("reserved_credential_ref"));}
                vault.put(reference,field(&v,"secret")?).map_err(vault_error)?;
                Ok(json!({"credential_ref":reference,"stored":true}))
            }
            ("GET","/api/outputs/status")=>Ok(self.output_status()),
            ("POST","/api/presentation/place")=>{
                let physical=(self.enumerate_outputs)().map_err(|_|internal())?;
                let states=self.output_manager.reconcile(&physical);
                let p=match &states[&OutputRole::Tv3Presentation] {
                    BindingStatus::Unbound=>return Err(bad("tv3_output_not_bound")),
                    BindingStatus::PendingRebind{..}=>return Err(bad("tv3_output_pending_rebind")),
                    BindingStatus::Bound(p)=>p,
                };
                let dpi=match v.get("dpi") {None=>96,Some(n)=>n.as_u64().filter(|n|*n>0 && *n<=960).ok_or_else(||bad("invalid_dpi"))?};
                let payload=json!({"x":p.bounds.x,"y":p.bounds.y,"width":p.bounds.width,"height":p.bounds.height,"dpi":dpi});
                static NEXT:std::sync::atomic::AtomicU64=std::sync::atomic::AtomicU64::new(0);
                let id=format!("presentation-place-{}",NEXT.fetch_add(1,std::sync::atomic::Ordering::Relaxed));
                self.execute(ActionProposal::manual(id,ControlTarget::Presentation,"place",cv(&payload)?))
            }
            ("GET","/api/presentation/target")=>Ok(self.presentation_hook.observation()),
            ("POST","/api/presentation/target"|"/api/presentation/bind_deck"|"/api/presentation/goto"|"/api/presentation/next"|"/api/presentation/prev")=>{
                let action=match path {"/api/presentation/target"=>"select_backend","/api/presentation/bind_deck"=>"bind_deck",_=>path.rsplit('/').next().unwrap()};
                if action=="goto" {normalize_position(&mut v)?;}
                if action=="goto" && (v["page"].as_u64().filter(|n|*n>0).is_none() || v.get("click").map_or(false,|n|n.as_u64().is_none())) {return Err(bad("invalid_position"));}
                static NEXT:std::sync::atomic::AtomicU64=std::sync::atomic::AtomicU64::new(0);
                let id=v["request_id"].as_str().map(str::to_owned).unwrap_or_else(||format!("presentation-manual-{}",NEXT.fetch_add(1,std::sync::atomic::Ordering::Relaxed)));
                let mut payload=v.clone();payload.as_object_mut().ok_or_else(||bad("invalid_payload"))?.remove("request_id");
                self.execute(ActionProposal::manual(id,ControlTarget::Presentation,action,cv(&payload)?))
            }
            ("GET","/api/control/status")=>{
                let mut value=snapshot(self.authority.snapshot());
                if let Some(service)=&self.hotkeys {value["hotkeys"]=service.summary();}
                Ok(value)
            }
            ("POST","/api/control/arm")=>Ok(snapshot(self.authority.arm())),
            ("POST","/api/control/disarm")=>Ok(snapshot(self.authority.disarm())),
            ("POST","/api/control/recognition_session/rotate")=>{
                let state=self.authority.rotate_recognition_session(None).map_err(|e|bad(&e.0))?;
                let token=self.policy.rotate_recognition_token(state.recognition_session_id.as_deref().unwrap());
                let mut value=snapshot(state);value["recognition_token"]=json!(token);Ok(value)
            }
            ("GET","/api/actions")=>{
                let request_id=query_request_id(req.query.as_deref().unwrap_or(""))?;
                self.authority.expire_inflight_now();
                let r=self.authority.get_receipt_by_request_id(&request_id).ok_or_else(||HttpResponse::empty(404))?;
                let mut value=receipt(&r);value.as_object_mut().unwrap().remove("max_send_ms");Ok(value)
            }
            ("POST","/api/control/lock"|"/api/control/resume"|"/api/control/override")=>{
                let target=ControlTarget::parse(field(&v,"target")?).map_err(|e|bad(&e.0))?;
                let owner=if matches!(req.role, Some(Role::Supervisor)) {PauseOwner::Supervisor} else {PauseOwner::Operator};
                let state=match path {
                    "/api/control/lock"=>self.authority.set_pause(target,owner,true),
                    "/api/control/resume"=>self.authority.set_pause(target,owner,false),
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
                let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());let c=config(&v)?;self.pool.inner.registry.register(c.clone()).map_err(|_|bad("invalid_or_duplicate_source"))?;
                if atomic_json(&self.state_dir.join("sources.json"),&json!(self.sources())).is_err() {
                    let _=self.pool.inner.registry.unregister(&c.source_id);return Err(internal());
                }Ok(json!({"source_id":c.source_id}))
            }
            ("GET","/api/layout")=>Ok(self.layout()),
            ("PUT","/api/layout/draft")=>{
                let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());let spec=LayoutSpec::from_json(&v.to_string()).map_err(|_|bad("invalid_layout"))?;
                self.layout_manager.set_draft(spec).map_err(|_|bad("invalid_layout"))?;Ok(self.layout())
            }
            ("POST","/api/layout/apply")=>{
                let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());// Durable replacement precedes the single active-layout swap.
                let draft=self.layout_manager.preview();
                atomic_json(&self.state_dir.join("layout.json"),&parsed(&draft.to_json())).map_err(|_|internal())?;
                self.layout_manager.apply_draft();Ok(self.layout())
            }
            ("POST","/api/layout/discard")=>{let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());self.layout_manager.discard_draft();Ok(self.layout())}
            ("POST","/api/program/select")=>{
                let p=ActionProposal::manual(field(&v,"request_id")?,ControlTarget::Program,"select_source",cv(&json!({"source_id":field(&v,"source_id")?}))?);
                self.execute(p)
            }
            ("GET","/api/outputs/physical")=>(self.enumerate_outputs)().map(|o|json!(o.iter().map(physical).collect::<Vec<_>>())).map_err(|_|internal()),
            ("GET","/api/outputs/bindings")=>Ok(parsed(&self.output_manager.bindings_to_json())),
            ("POST","/api/outputs/bind")=>{
                let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());let role=output_role(field(&v,"role")?)?;
                let outputs=(self.enumerate_outputs)().map_err(|_|internal())?;
                let candidates:Vec<_>=outputs.iter().filter(|o|Some(o.device_path.as_str())==v["device_path"].as_str()).collect();
                if candidates.len()!=1 {return Err(bad("physical_output_not_unique"));}
                let before=self.output_manager.bindings_to_json();
                self.output_manager.bind(role,candidates[0],field(&v,"alias")?).map_err(|_|bad("output_binding_conflict"))?;
                if self.output_manager.save_bindings_to_file(&self.state_dir.join("outputs.json")).is_err() {
                    let _=self.output_manager.load_bindings_from_json(&before);return Err(internal());
                }self.wake_outputs();Ok(parsed(&self.output_manager.bindings_to_json()))
            }
            ("POST","/api/proposals")=>{
                if v["source"]!="auto" {return Err(HttpResponse::empty(403));}
                let mut p=ActionProposal::from_json(&v.to_string()).map_err(|e|bad(&e.0))?;
                if p.recognition_session_id.as_deref()!=req.recognition_principal.as_ref().map(|p|p.session_id.as_str()) {return Err(HttpResponse::empty(403));}
                p.action_id=None; // IDs are allocated only by the authority.
                self.execute(p)
            }
            ("GET","/api/observations/presentation")=>{
                let mut observed = self.presentation_hook.observation();
                observed["boot_epoch"] = json!(self.authority.boot_epoch());
                Ok(observed)
            },
            _=>self.dynamic(req,&v),
        }
    }
    fn dynamic(&self,req:&HttpRequest,v:&Value) -> ApiResult {
        if let Some(reference)=req.path.strip_prefix("/api/credentials/") {
            if req.method=="DELETE" {
                let reference=decode_reference(reference).ok_or_else(||bad("invalid_credential_ref"))?;
                if reference=="__cast_passphrase__" {return Err(bad("reserved_credential_ref"));}
                let vault=self.vault.as_ref().ok_or_else(||HttpResponse::json(503,json!({"error":"credential_vault_unavailable"})))?;
                return Ok(json!({"removed":vault.remove(&reference).map_err(vault_error)?}));
            }
        }
        if let Some(id)=req.path.strip_prefix("/api/sources/").and_then(|s|s.strip_suffix("/overlay/bitmap")) {
            if !crate::overlay_store::safe_source_id(id) {return Err(bad("invalid_overlay"));}
            if req.method=="GET" {
                let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());
                let bitmap=self.overlays.bitmap(id).filter(|_|self.pool.inner.registry.snapshot(id,Instant::now()).is_some())
                    .ok_or_else(||HttpResponse::json(404,json!({"error":"overlay_not_found"})))?;
                return Ok(json!({"source_id":id,"width":bitmap.width,"height":bitmap.height,"bgra_b64":crate::overlay_store::encode_base64(&bitmap.bgra)}));
            }
        }
        if req.method=="GET" && req.path=="/api/sources/overlays" {return Ok(self.overlays.list_metadata());}
        if let Some(id)=req.path.strip_prefix("/api/sources/").and_then(|s|s.strip_suffix("/overlay")) {
            if !crate::overlay_store::safe_source_id(id) {return Err(bad("invalid_overlay"));}
            let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());
            let registered=self.pool.inner.registry.snapshot(id,Instant::now()).is_some();
            if req.method=="PUT" {
                if !registered {return Err(HttpResponse::json(404,json!({"error":"source_not_found"})));}
                let update=serde_json::from_value(v.clone()).map_err(|_|bad("invalid_overlay"))?;
                let result=self.overlays.put(id,update).map_err(overlay_error)?;self.wake_outputs();return Ok(result);
            }
            if req.method=="DELETE" {
                if v.as_object().map_or(true,|o|!o.is_empty()) {return Err(bad("invalid_overlay"));}
                if !registered && !self.overlays.contains(id) {return Err(HttpResponse::json(404,json!({"error":"source_not_found"})));}
                let (deleted,revision)=self.overlays.remove(id).map_err(overlay_error)?;self.wake_outputs();return Ok(json!({"deleted":deleted,"revision":revision}));
            }
        }
        if let Some(rest)=req.path.strip_prefix("/api/sources/") {
            if req.method=="PUT" && !rest.contains('/') {
                if rest.is_empty() || rest.len()>128 || !rest.bytes().all(|b|b.is_ascii_alphanumeric() || b==b'_' || b==b'-') {return Err(bad("invalid_source_id"));}
                if v.get("source_id").map_or(false,|id|id.as_str()!=Some(rest)) {return Err(bad("source_id_mismatch"));}
                let mut payload=v.clone();payload.as_object_mut().ok_or_else(||bad("invalid_payload"))?.insert("source_id".into(),json!(rest));
                let c=config(&payload)?;
                let disconnected=self.pool.update_source(rest,c,&self.config_lock,||atomic_json(&self.state_dir.join("sources.json"),&json!(self.sources())))
                    .map_err(|e|match e.as_str() {"source_not_found"=>HttpResponse::json(404,json!({"error":"source_not_found"})),"source_persist_failed"=>internal(),_=>bad(&e)})?;
                self.wake_outputs();
                return Ok(json!({"source_id":rest,"disconnected_pull":disconnected,"source":source_value(&self.pool.inner.registry.snapshot(rest,Instant::now()).unwrap())}));
            }
            if req.method=="DELETE" && !rest.contains('/') {
                self.pool.remove_source(rest,"removed",|| {
                    let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());
                    let saved=self.pool.inner.registry.unregister(rest).map_err(|_|io::Error::new(io::ErrorKind::NotFound,"source_not_found"))?;
                    if let Err(error)=atomic_json(&self.state_dir.join("sources.json"),&json!(self.sources())) {
                        self.pool.inner.registry.register(saved).expect("config lock protects rollback");
                        return Err(error);
                    }
                    if let Err(error)=self.overlays.remove(rest) {
                        self.pool.inner.registry.register(saved).expect("config lock protects rollback");
                        atomic_json(&self.state_dir.join("sources.json"),&json!(self.sources()))?;
                        return Err(io::Error::other(error));
                    }
                    Ok(())
                }).map_err(|_|bad("remove_source_failed"))?;
                self.wake_outputs();
                return Ok(json!({"removed":true}));
            }
            if let Some((id,operation))=rest.split_once('/') {
                if req.method=="POST" {match operation {
                    "connect"=>{let (id,epoch)=self.pool.connect(id).map_err(|e|bad(match e.as_str() {"credential_vault_unavailable"|"credential_not_found"|"credential_unavailable"|"source_not_found"|"already_connected"|"session_stop_pending"|"session_epoch_exhausted"|"backend_start_failed"=>e.as_str(),_=>"connect_failed"}))?;return Ok(json!({"session_id":id,"session_epoch":epoch}));}
                    "disconnect"=>{self.pool.disconnect(id,"operator").map_err(|_|bad("disconnect_failed"))?;return Ok(json!({"disconnected":true}));}
                    _=>{}
                }}
            }
        }
        if let Some(role)=req.path.strip_prefix("/api/outputs/bind/") {
            if req.method=="DELETE" {
                let _config=self.config_lock.lock().unwrap_or_else(|e|e.into_inner());let role=output_role(role)?;let before=self.output_manager.bindings_to_json();self.output_manager.unbind(role);
                if self.output_manager.save_bindings_to_file(&self.state_dir.join("outputs.json")).is_err() {
                    let _=self.output_manager.load_bindings_from_json(&before);return Err(internal());
                }self.wake_outputs();return Ok(parsed(&self.output_manager.bindings_to_json()));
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
                    let session=req.recognition_principal.as_ref().ok_or_else(||HttpResponse::empty(403))?.session_id.clone();
                    let r=self.authority.get_receipt(id).ok_or_else(||HttpResponse::empty(404))?;
                    if r.target!=ControlTarget::Ir {return Err(HttpResponse::empty(403));}
                    return self.authority.report_result_now(id,&session,field(v,"outcome")?,v["reason"].as_str().unwrap_or(""),cv(v.get("observed_state").unwrap_or(&Value::Null))?)
                        .map(|r|receipt(&r)).map_err(|e|if e.0=="forbidden_reporter" {HttpResponse::empty(403)} else {bad(&e.0)});
                }
            }
        }
        Err(HttpResponse::empty(404))
    }
    fn preview(&self,path:&str,gzip:bool) -> HttpResponse {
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
            sources.insert(region.source_id.clone(),self.pool.inner.poll_source_for_render(&region.source_id,"http-preview",Instant::now()));
        }
        let overlays=if path=="/api/preview/tv1.bmp" {self.overlays.snapshot_for_role(OutputRole::Tv1Layout).1}
            else if path=="/api/preview/tv2.bmp" {self.overlays.snapshot_for_role(OutputRole::Tv2Program).1}
            else {self.overlays.snapshot_for_source_preview(spec.regions.first().map_or("",|r|r.source_id.as_str()))};
        match Compositor::compose_layout_with_overlays(960,540,&spec,0,&sources,&CompositorConfig { scale_mode: hongwai_director::ScaleMode::Bilinear, ..Default::default() },&overlays) {
            Ok(report) => {
                let body = encode_bmp_bgra(&report.canvas);
                let mut headers = vec![
                    ("Content-Type".into(), "image/bmp".into()),
                    ("Cache-Control".into(), "no-store".into()),
                    ("Vary".into(), "Accept-Encoding".into()),
                ];
                let body = if gzip {
                    let mut encoder = GzEncoder::new(Vec::new(), Compression::fast());
                    match encoder.write_all(&body).and_then(|_| encoder.finish()) {
                        Ok(compressed) if compressed.len() < body.len() => {
                            headers.push(("Content-Encoding".into(), "gzip".into()));
                            compressed
                        }
                        _ => body,
                    }
                } else { body };
                HttpResponse { status: 200, headers, body }
            },
            Err(_)=>internal(),
        }
    }
}

fn accepts_gzip(headers: &http::HeaderMap) -> bool {
    headers.get_all(ACCEPT_ENCODING).iter().filter_map(|value| value.to_str().ok())
        .flat_map(|value| value.split(','))
        .any(|encoding| {
            let mut parts = encoding.split(';');
            let Some(name) = parts.next() else { return false };
            if !name.trim().eq_ignore_ascii_case("gzip") { return false; }
            let quality = parts.filter_map(|part| part.split_once('='))
                .find(|(key, _)| key.trim().eq_ignore_ascii_case("q"));
            quality.map_or(true, |(_, value)| value.trim().parse::<f32>()
                .is_ok_and(|quality| quality > 0.0 && quality <= 1.0))
        })
}

// HttpHandler in the slice brief is transport::RequestHandler in this tree.
impl RequestHandler for DirectorApp {
    fn allowed_roles(&self,method:&str,path:&str) -> &'static [Role] {
        use Role::*;
        if path.starts_with("/api/cast/") {return &[Operator];}
        if path=="/api/sources/overlays" || (path.starts_with("/api/sources/") && (path.ends_with("/overlay") || path.ends_with("/overlay/bitmap"))) {return &[Operator];}
        if path.starts_with("/api/credentials/") {return &[Operator];}
        match (method,path) {
            ("GET","/api/hotkeys") | ("PUT","/api/hotkeys/listener"|"/api/hotkeys/devices") |
            ("POST","/api/hotkeys/devices"|"/api/hotkeys/revoke"|"/api/hotkeys/resume") => &[Operator],
            ("GET", "/api/tv3/windows") | ("POST", "/api/tv3/window/place" | "/api/tv3/window/restore") => &[Operator],
            ("GET","/api/credentials"|"/api/outputs/status")|("POST","/api/credentials"|"/api/presentation/place")=>&[Operator],
            ("GET","/api/presentation/target")|("POST","/api/presentation/target"|"/api/presentation/bind_deck"|"/api/presentation/goto"|"/api/presentation/next"|"/api/presentation/prev")=>&[Operator],
            ("POST","/api/control/recognition_session/rotate")=>&[Supervisor],
            ("POST","/api/control/disarm")=>&[Operator,Supervisor],
            ("GET","/api/control/fence")|("POST","/api/proposals"|"/api/control/watch")=>&[Recognition],
            ("GET","/api/observations/presentation"|"/api/actions")=>&[Operator,Recognition],
            ("GET","/api/control/status"|"/api/sources"|"/api/layout"|"/api/outputs/physical"|"/api/outputs/bindings"|"/api/preview/tv1.bmp"|"/api/preview/tv2.bmp")|
            ("POST","/api/control/arm"|"/api/control/lock"|"/api/control/resume"|"/api/control/override"|"/api/sources"|"/api/layout/apply"|"/api/layout/discard"|"/api/program/select"|"/api/outputs/bind")|
            ("PUT","/api/layout/draft")=>&[Operator],
            _=>{
                let source=path.strip_prefix("/api/sources/");
                if source.map_or(false,|s|!s.is_empty() && ((!s.contains('/') && matches!(method,"DELETE"|"PUT")) || (method=="POST" && s.split_once('/').map_or(false,|(id,op)|!id.is_empty() && matches!(op,"connect"|"disconnect"))))) {return &[Operator];}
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
            if request.method == "POST" && request.path == "/api/control/watch" {
                return self.watch_control(&request).await;
            }
            let permit=if request.method=="GET" && request.path.starts_with("/api/preview/") {
                if !request.role.map_or(false,|r|self.allowed_roles(&request.method,&request.path).contains(&r)) {return HttpResponse::empty(403);}
                match self.previews.clone().try_acquire_owned() {Ok(p)=>Some(p),Err(_)=>return HttpResponse::empty(503)}
            } else {None};
            let app=self.clone();
            tokio::task::spawn_blocking(move||{let _permit=permit;app.dispatch(request)}).await.unwrap_or_else(|_|internal())
        })
    }
}

impl DirectorApp {
    // Subscribe before reading the snapshot. A missed notification during
    // reconnect is recovered by comparing the last known generation tuple.
    async fn watch_control(&self, req: &HttpRequest) -> HttpResponse {
        let Some(principal) = req.recognition_principal.as_ref()
            .filter(|p| p.active && matches!(req.role, Some(Role::Recognition))) else {
            return HttpResponse::empty(403);
        };
        let Ok(prior) = serde_json::from_slice::<Value>(&req.body) else {
            return bad("invalid_watch");
        };
        let mut subscription = self.control_changed.subscribe();
        let view = || {
            let snapshot = self.authority.snapshot();
            if !self.policy.is_active_session(&principal.session_id)
                || snapshot.recognition_session_id.as_ref() != Some(&principal.session_id) {
                return None;
            }
            let generations: BTreeMap<_, _> = snapshot.targets.iter()
                .map(|(target, state)| (target.as_str(), state.generation)).collect();
            Some(json!({"boot_epoch":snapshot.boot_epoch,
                "recognition_session_id":snapshot.recognition_session_id,
                "target_generations":generations}))
        };
        let Some(current) = view() else {return HttpResponse::empty(403)};
        if current != prior {return HttpResponse::json(200, current)}
        let _ = tokio::time::timeout(Duration::from_millis(850), subscription.changed()).await;
        match view() {
            Some(value) => HttpResponse::json(200, value),
            None => HttpResponse::empty(403),
        }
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

    fn direct_request(role:Role,path:&str,body:Value,principal:Option<crate::auth::RecognitionPrincipal>)->HttpRequest {
        HttpRequest {method:if path=="/api/control/fence" {"GET"} else {"POST"}.into(),path:path.into(),query:None,headers:Default::default(),body:serde_json::to_vec(&body).unwrap(),role:Some(role),recognition_principal:principal}
    }
    #[tokio::test]
    async fn concurrent_rotations_reject_copied_and_mismatched_principals() {
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;
        let threads:Vec<_>=(0..16).map(|_| {let app=f.app.clone();std::thread::spawn(move|| {
            let response=app.dispatch(direct_request(Role::Supervisor,"/api/control/recognition_session/rotate",json!({}),None));
            assert_eq!(response.status,200);serde_json::from_slice::<Value>(&response.body).unwrap()
        })}).collect();
        let results:Vec<_>=threads.into_iter().map(|t|t.join().unwrap()).collect();
        let active=f.app.authority.snapshot().recognition_session_id.unwrap();
        assert_eq!(results.iter().filter(|v|f.app.policy.is_active_session(v["recognition_session_id"].as_str().unwrap())).count(),1);
        for v in results {
            let session=v["recognition_session_id"].as_str().unwrap();
            let principal=crate::auth::RecognitionPrincipal {session_id:session.into(),active:true};
            assert_eq!(f.app.dispatch(direct_request(Role::Recognition,"/api/control/fence",json!({}),Some(principal))).status,if session==active {200} else {403});
        }
        let principal=crate::auth::RecognitionPrincipal {session_id:active,active:true};
        let p=json!({"source":"auto","target":"presentation","action_kind":"goto","request_id":"forged-session","recognition_session_id":"other","desired_state":{"page":3}});
        assert_eq!(f.app.dispatch(direct_request(Role::Recognition,"/api/proposals",p,Some(principal))).status,403);
        for payload in [json!({"page":3,"step":2,"click":1}),json!({"page":3,"step":-1})] {
            assert_eq!(f.app.dispatch(direct_request(Role::Operator,"/api/presentation/goto",payload,None)).status,400);
        }
        f.server.shutdown().await.unwrap();
    }
    #[test]
    fn failed_delete_rollback_is_atomic_with_concurrent_post() {
        let dir=StateDir::new();
        let pool=Arc::new(SessionPool::new(Arc::new(SourceRegistry::default()),Arc::new(FrameDistributor::new()),Arc::new(MockReceiverBackend::default()),None));
        let app=Arc::new(DirectorApp::open(&dir.0,pool,Arc::new(||Ok(vec![])),Arc::new(HookSpy::default()),Arc::new(AuthPolicy::new(test_config()).unwrap())).unwrap());
        let source=json!({"source_id":"s","alias":"saved","endpoint":{"host":"sender"}});
        assert_eq!(app.dispatch(direct_request(Role::Operator,"/api/sources",source.clone(),None)).status,200);
        std::fs::remove_file(dir.0.join("sources.json")).unwrap();std::fs::create_dir(dir.0.join("sources.json")).unwrap();
        let guard=app.config_lock.lock().unwrap();
        let deletion={let app=app.clone();std::thread::spawn(move|| {let mut req=direct_request(Role::Operator,"/api/sources/s",json!({}),None);req.method="DELETE".into();app.dispatch(req)})};
        let creation={let app=app.clone();std::thread::spawn(move||app.dispatch(direct_request(Role::Operator,"/api/sources",source,None)))};
        std::thread::sleep(Duration::from_millis(30));
        assert!(app.pool.inner.registry.snapshot("s",Instant::now()).is_some());
        assert!(!deletion.is_finished());assert!(!creation.is_finished());drop(guard);
        assert_eq!(deletion.join().unwrap().status,400);assert_eq!(creation.join().unwrap().status,400);
        let saved=app.pool.inner.registry.snapshot("s",Instant::now()).unwrap();assert_eq!(saved.alias,"saved");
        assert_eq!(app.sources().len(),1);
    }
    #[test]
    fn occupied_presentation_lane_never_dispatches_or_replays() {
        let dir=StateDir::new();let hook=Arc::new(HookSpy::default());
        let pool=Arc::new(SessionPool::new(Arc::new(SourceRegistry::default()),Arc::new(FrameDistributor::new()),Arc::new(MockReceiverBackend::default()),None));
        let app=DirectorApp::open(&dir.0,pool,Arc::new(||Ok(vec![])),hook.clone(),Arc::new(AuthPolicy::new(test_config()).unwrap())).unwrap();
        let lane=app.presentation_lane.enter("held",false,()).unwrap();
        let proposal=ActionProposal::manual("queued",ControlTarget::Presentation,"goto",cv(&json!({"page":3,"step":2})).ok().unwrap());
        let result=app.execute(proposal.clone()).ok().unwrap();assert_eq!(result["status"],"failed");assert_eq!(result["reason"],"presentation_queue_busy");
        drop(lane);assert_eq!(app.execute(proposal).ok().unwrap(),result);assert_eq!(hook.0.load(Ordering::SeqCst),0);
    }
    struct SlowDisconnectBackend {entered:std::sync::atomic::AtomicBool,sink:Mutex<Option<crate::session_pool::FrameSink>>}
    impl crate::session_pool::ReceiverBackend for SlowDisconnectBackend {
        fn start_session(&self,_:u64,_:u64,_:&SourceConfig,_:Option<&str>,sink:crate::session_pool::FrameSink)->Result<(),String> {*self.sink.lock().unwrap()=Some(sink);Ok(())}
        fn stop_session(&self,_:u64)->Result<(),String> {self.entered.store(true,Ordering::SeqCst);std::thread::sleep(Duration::from_millis(400));Ok(())}
    }
    #[tokio::test(flavor="multi_thread",worker_threads=2)]
    async fn authority_remains_responsive_during_slow_disconnect() {
        let dir=StateDir::new();
        let backend=Arc::new(SlowDisconnectBackend {entered:std::sync::atomic::AtomicBool::new(false),sink:Mutex::new(None)});
        let pool=Arc::new(SessionPool::new(Arc::new(SourceRegistry::default()),Arc::new(FrameDistributor::new()),backend.clone(),None));
        let policy=Arc::new(AuthPolicy::new(test_config()).unwrap());
        let app=Arc::new(DirectorApp::open(&dir.0,pool.clone(),Arc::new(||Ok(vec![])),Arc::new(HookSpy::default()),policy.clone()).unwrap());
        pool.inner.registry.register(SourceConfig {source_id:"s1".into(),alias:"s1".into(),endpoint:SourceEndpoint {host:"127.0.0.1".into(),..Default::default()}}).unwrap();pool.connect("s1").unwrap();
        let server=TransportServer::start(TransportConfig {bind_addr:([127,0,0,1],0).into(),..Default::default()},policy,app.clone(),Arc::new(NoBridge)).await.unwrap();
        let fixture=Arc::new(Fixture {hook:Arc::new(HookSpy::default()),server,app,backend:Arc::new(MockReceiverBackend::default())});
        let disconnect={let f=fixture.clone();tokio::spawn(async move {f.json("o","POST","/api/sources/s1/disconnect",json!({})).await})};
        timeout(Duration::from_secs(2),async {while !backend.entered.load(Ordering::SeqCst) {tokio::time::sleep(Duration::from_millis(1)).await;}}).await.unwrap();
        let call=|path|{let f=fixture.clone();async move {let start=Instant::now();f.json("s","POST",path,json!({})).await;assert!(start.elapsed()<Duration::from_millis(80),"authority blocked by teardown");}};
        tokio::join!(call("/api/control/disarm"),call("/api/control/recognition_session/rotate"));
        assert!(!disconnect.is_finished());
        let sink=backend.sink.lock().unwrap().clone().unwrap();
        assert!(!sink.push_frame(FrameInput {remote_display:0,width:1,height:1,stride:4,format:PixelFormat::Rgba8,bytes:vec![0;4]},Instant::now()));
        disconnect.await.unwrap();let mut fixture=Arc::try_unwrap(fixture).ok().unwrap();fixture.server.shutdown().await.unwrap();
    }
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
    #[derive(Default)]
    struct HookSpy(AtomicU64);
    impl PresentationHook for HookSpy {
        fn execute_auto(&self, _: &str, _: &ControlValue) -> (ActionStatus,String,ControlValue) {
            self.0.fetch_add(1,Ordering::SeqCst);
            (ActionStatus::Failed,"unselected".into(),ControlValue::Null)
        }
    }
    struct Fixture {
        hook: Arc<HookSpy>,
        server: RunningServer,
        app: Arc<DirectorApp>,
        backend: Arc<MockReceiverBackend>,
    }
    impl Fixture {
        async fn open(path: &Path) -> Self {
            let backend = Arc::new(MockReceiverBackend::default());
            let vault=Arc::new(CredentialVault::open_or_create(path.join("credentials.dpapi.json")).unwrap());
            let pool = Arc::new(SessionPool::new(Arc::new(SourceRegistry::default()), Arc::new(FrameDistributor::new()), backend.clone(), Some(vault.clone())));
            let outputs: OutputEnumerator = Arc::new(|| Ok((1..=3).map(|n| PhysicalOutput {
                device_path: format!("local-output-{n}"), adapter_luid_low: 1, adapter_luid_high: 0,
                target_id: n, connector_instance: n, output_technology: 5,
                friendly_name: format!("TV{n}"), gdi_name: format!("DISPLAY{n}"),
                edid_manufacture_id: 1, edid_product_code_id: n as u16,
                bounds: OutputRect { x: 0, y: 0, width: 1920, height: 1080 }, is_primary: false,
            }).collect()));
            let policy=Arc::new(AuthPolicy::new(test_config()).unwrap());
            let hook=Arc::new(HookSpy::default());
            let app = Arc::new(DirectorApp::open(path, pool, outputs, hook.clone(), policy.clone()).unwrap().with_vault(vault));
            let server = TransportServer::start(TransportConfig {
                bind_addr: ([127, 0, 0, 1], 0).into(), ..Default::default()
            }, policy, app.clone(), Arc::new(NoBridge)).await.unwrap();
            Self { server, app, backend, hook }
        }
        async fn request(&self, role: &str, method: &str, path: &str, body: Value) -> (u16, String, Vec<u8>) {
            timeout(Duration::from_secs(5), async {
                let body = serde_json::to_vec(&body).unwrap();
                let mut stream = TcpStream::connect(self.server.addr).await.unwrap();
                let headers = format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer {}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", if role.len()==1 {role.repeat(32)} else {role.to_owned()}, body.len());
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
    #[tokio::test]
    async fn cast_forged_induction_preserves_live_source_and_rotation_revokes_candidates() {
        use crate::lan_cast_ingress::{CastIngress,CastIngressConfig};
        use crate::lan_cast_backend::LanCastBackend;
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;
        f.app.register_cast_source("win_1",0).unwrap();
        let push=Arc::new(MockReceiverBackend::default());f.app.pool.set_push_backend(push.clone());
        let live=f.app.pool.publisher_candidate("win_1");
        let frame=||FrameInput{remote_display:0,width:1,height:1,stride:4,format:PixelFormat::Bgra8,bytes:vec![0,0,255,255]};
        f.app.pool.promote_publisher(&live,frame(),Instant::now()).unwrap();
        let backend=Arc::new(LanCastBackend::new("../dist/cast-tools/ffmpeg.exe".into()).unwrap());
        let ingress=loop {
            let probe=std::net::UdpSocket::bind((std::net::Ipv4Addr::LOCALHOST,0)).unwrap();let port=probe.local_addr().unwrap().port();drop(probe);
            if port>65532 {continue;}
            let config=CastIngressConfig{bind_ip:std::net::Ipv4Addr::LOCALHOST,base_port:port,..Default::default()};
            match CastIngress::start(config,backend.clone(),Arc::downgrade(&f.app),Some("0123456789".into())).await {Ok(c)=>break Arc::new(c),Err(e) if e.kind()==io::ErrorKind::AddrInUse=>continue,Err(e)=>panic!("{e}")}
        };
        let port=ingress.status()["base_port"].as_u64().unwrap() as u16;
        let socket=tokio::net::UdpSocket::bind((std::net::Ipv4Addr::LOCALHOST,0)).await.unwrap();
        let mut forged=[0u8;64];forged[..4].copy_from_slice(&[0x80,0,0,0]);forged[36..40].copy_from_slice(&[0,0,0,1]);
        socket.send_to(&forged,(std::net::Ipv4Addr::LOCALHOST,port)).await.unwrap();
        let deadline=Instant::now()+Duration::from_secs(3);
        while backend.session_count()==0 {assert!(Instant::now()<deadline);tokio::time::sleep(Duration::from_millis(10)).await;}
        for _ in 0..50 {socket.send_to(&forged,(std::net::Ipv4Addr::LOCALHOST,port)).await.unwrap();}
        tokio::time::sleep(Duration::from_millis(100)).await;
        assert_eq!(backend.session_count(),1);assert_eq!(push.stop_count(),0);
        assert!(live.push_frame(frame(),Instant::now()));
        assert!(ingress.set_passphrase(Some("bad".into())).is_err());assert_eq!(push.stop_count(),0);
        ingress.set_passphrase(Some("replacement1".into())).unwrap();
        assert_eq!(backend.session_count(),0);assert_eq!(push.stop_count(),1);
        assert!(!live.push_frame(frame(),Instant::now()));
        assert!(f.app.pool.inner.registry.snapshot("win_1",Instant::now()).is_some());
        *f.app.cast_ingress.lock().unwrap()=Some(ingress.clone());
        let status=f.json("o","GET","/api/cast/status",json!({})).await;
        for (i, slot) in status["slots"].as_array().unwrap().iter().enumerate() {assert_eq!(slot["port"],port+i as u16);}
        assert!(status["lan_ips"].as_array().unwrap().contains(&json!("127.0.0.1")));
        assert_eq!(status["slots"].as_array().unwrap().len(),4);assert_eq!(status["passphrase_configured"],true);
        f.app.cast_ingress.lock().unwrap().take();drop(ingress);
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn cast_api_operator_validation_dpapi_hidden_key_and_failed_rotation() {
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;
        for role in [Role::Supervisor,Role::Recognition,Role::Bridge] {
            for (method,path) in [("GET","/api/cast/status"),("PUT","/api/cast/passphrase")] {
                let mut req=direct_request(role,path,json!({"passphrase":"0123456789"}),None);req.method=method.into();
                assert_eq!(f.app.dispatch(req).status,403);
            }
        }
        assert_eq!(f.json("o","GET","/api/cast/status",json!({})).await["enabled"],false);
        for p in ["123456789".to_owned(),"x".repeat(65),"123456789&".into(),"123456789?".into(),"123456789#".into(),"123456789%".into(),"123456789 ".into(),"123456789\n".into()] {assert_eq!(f.request("o","PUT","/api/cast/passphrase",json!({"passphrase":p})).await.0,400);}
        assert_eq!(f.json("o","PUT","/api/cast/passphrase",json!({"passphrase":"x".repeat(64)})).await,json!({"passphrase_configured":true}));
        assert_eq!(f.json("o","PUT","/api/cast/passphrase",json!({"passphrase":"0123456789"})).await,json!({"passphrase_configured":true}));
        assert_eq!(f.app.cast_passphrase().unwrap().as_deref(),Some("0123456789"));
        assert_eq!(f.json("o","GET","/api/credentials",json!({})).await["refs"],json!([]));
        let disk=std::fs::read_to_string(dir.0.join("credentials.dpapi.json")).unwrap();assert!(!disk.contains("0123456789"));
        assert_eq!(f.request("o","POST","/api/credentials",json!({"credential_ref":"__cast_passphrase__","secret":"bad"})).await.0,400);
        assert_eq!(f.request("o","DELETE","/api/credentials/%5f%5fcast_passphrase%5f%5f",json!({})).await.0,400);
        // A failed durable replacement leaves both the encrypted entry and live key intact.
        let path=dir.0.join("credentials.dpapi.json");std::fs::remove_file(&path).unwrap();std::fs::create_dir(&path).unwrap();
        assert_eq!(f.request("o","PUT","/api/cast/passphrase",json!({"passphrase":"replacement1"})).await.0,503);
        assert_eq!(f.app.cast_passphrase().unwrap().as_deref(),Some("0123456789"));
        assert_eq!(f.request("o","PUT","/api/cast/passphrase",json!({"passphrase":""})).await.0,503);
        assert_eq!(f.app.cast_passphrase().unwrap().as_deref(),Some("0123456789"));
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn source_update_permissions_identity_and_persistence_rollback() {
        let dir=StateDir::new();let f=Fixture::open(&dir.0).await;
        let mut body=json!({"alias":"new","endpoint":{"host":"sender","port":21118,"remote_display":0,"credential_ref":null}});
        assert_eq!(f.request("o","PUT","/api/sources/absent",body.clone()).await.0,404);
        f.json("o","POST","/api/sources",json!({"source_id":"s1","alias":"old","endpoint":{"host":"sender"}})).await;
        for role in ["r","s"] {assert_eq!(f.request(role,"PUT","/api/sources/s1",body.clone()).await.0,403);}
        body["source_id"]=json!("wrong");assert_eq!(f.request("o","PUT","/api/sources/s1",body.clone()).await.0,400);body.as_object_mut().unwrap().remove("source_id");
        body["endpoint"]["credential_ref"]=json!("__cast_passphrase__");assert_eq!(f.request("o","PUT","/api/sources/s1",body.clone()).await.0,400);body["endpoint"]["credential_ref"]=Value::Null;
        f.json("o","POST","/api/sources/s1/connect",json!({})).await;
        let id=f.app.pool.active_session("s1").unwrap();
        f.json("o","PUT","/api/layout/draft",parsed(&LayoutSpec::single("s1").unwrap().to_json())).await;
        f.json("o","POST","/api/layout/apply",json!({})).await;
        f.app.output_manager.select_tv2_source(Some("s1".into()));
        f.json("o","PUT","/api/sources/s1/overlay",crate::overlay_store::tests::payload()).await;
        let layout=f.app.layout();let overlays=f.app.overlays.list_metadata();let outputs=f.app.output_manager.bindings_to_json();
        let result=f.json("o","PUT","/api/sources/s1",body.clone()).await;assert_eq!(result["disconnected_pull"],false);assert_eq!(f.app.pool.active_session("s1").unwrap(),id);
        body["endpoint"]["host"]=json!("changed");body["endpoint"]["port"]=json!(22222);
        let result=f.json("o","PUT","/api/sources/s1",body.clone()).await;assert_eq!(result["disconnected_pull"],true);assert_eq!(result["source_id"],"s1");
        assert_eq!(f.app.output_manager.tv2_source().as_deref(),Some("s1"));assert_eq!(f.app.layout(),layout);assert_eq!(f.app.overlays.list_metadata(),overlays);assert_eq!(f.app.output_manager.bindings_to_json(),outputs);
        std::fs::remove_file(dir.0.join("sources.json")).unwrap();std::fs::create_dir(dir.0.join("sources.json")).unwrap();
        body["alias"]=json!("rollback");assert_eq!(f.request("o","PUT","/api/sources/s1",body).await.0,500);
        assert_eq!(f.app.pool.inner.registry.snapshot("s1",Instant::now()).unwrap().alias,"new");
    }
    #[tokio::test]
    async fn overlays_bitmap_read_permissions_bytes_missing_and_invalid_ids() {
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;
        let path="/api/sources/s1/overlay/bitmap";
        for (role,expected) in [("r",403),("s",403),("unknown",401)] {assert_eq!(f.request(role,"GET",path,json!({})).await.0,expected);}
        let (status,_,bytes)=f.request("o","GET",path,json!({})).await;assert_eq!(status,404);assert_eq!(serde_json::from_slice::<Value>(&bytes).unwrap()["error"],"overlay_not_found");
        assert_eq!(f.request("o","GET","/api/sources/bad.id/overlay/bitmap",json!({})).await.0,400);
        f.json("o","POST","/api/sources",json!({"source_id":"s1","alias":"one","endpoint":{"host":"sender"}})).await;
        assert_eq!(f.request("o","GET",path,json!({})).await.0,404);
        let mut payload=crate::overlay_store::tests::payload();payload["mode"]=json!("image");payload["enabled"]=json!(false);
        f.json("o","PUT","/api/sources/s1/overlay",payload.clone()).await;
        let (status,headers,bytes)=f.request("o","GET",path,json!({})).await;assert_eq!(status,200);assert!(headers.to_lowercase().contains("cache-control: no-store"));
        assert_eq!(serde_json::from_slice::<Value>(&bytes).unwrap(),json!({"source_id":"s1","width":1,"height":1,"bgra_b64":payload["bgra_b64"]}));
        for (key,value) in [("preset","purple"),("font_size","xxl"),("font_family","arial"),("text_color","pink"),("orientation","diagonal")] {
            let mut invalid=payload.clone();invalid["style"][key]=json!(value);assert_eq!(f.request("o","PUT","/api/sources/s1/overlay",invalid).await.0,400);
        }
        // The registry requirement also applies to an otherwise valid persisted bitmap.
        f.app.overlays.put("unregistered",serde_json::from_value(payload.clone()).unwrap()).unwrap();
        assert_eq!(f.request("o","GET","/api/sources/unregistered/overlay/bitmap",json!({})).await.0,404);
        for k in ["width","height","bgra_b64"] {payload.as_object_mut().unwrap().remove(k);}
        payload["mode"]=json!("text");let (status,_,bytes)=f.request("o","PUT","/api/sources/s1/overlay",payload).await;
        assert_eq!(status,400);assert_eq!(serde_json::from_slice::<Value>(&bytes).unwrap()["error"],"missing_overlay_bitmap");
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn overlays_operator_contract_previews_cascade_and_restart() {
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;
        let payload=crate::overlay_store::tests::payload();
        for role in ["r","s","unknown"] {for (method,path) in [("GET","/api/sources/overlays"),("PUT","/api/sources/s1/overlay"),("DELETE","/api/sources/s1/overlay")] {
            let status=f.request(role,method,path,payload.clone()).await.0;assert_eq!(status,if role=="unknown" {401} else {403});
        }}
        assert_eq!(f.request("o","PUT","/api/sources/s1/overlay",payload.clone()).await.0,404);
        assert_eq!(f.request("o","DELETE","/api/sources/s1/overlay",json!({})).await.0,404);
        f.json("o","POST","/api/sources",json!({"source_id":"s1","alias":"one","endpoint":{"host":"sender"}})).await;
        for (key,value) in [("width",json!(0)),("width",json!(641)),("height",json!(641)),("bgra_b64",json!("!!!!")),("bgra_b64",json!("AB==")),("bgra_b64",json!("AA=="))] {
            let mut invalid=payload.clone();invalid[key]=value;assert_eq!(f.request("o","PUT","/api/sources/s1/overlay",invalid).await.0,400);
        }
        let mut missing=payload.clone();for k in ["width","height","bgra_b64"] {missing.as_object_mut().unwrap().remove(k);}
        let (status,_,body)=f.request("o","PUT","/api/sources/s1/overlay",missing.clone()).await;assert_eq!(status,400);assert_eq!(serde_json::from_slice::<Value>(&body).unwrap()["error"],"missing_overlay_bitmap");
        let saved=f.json("o","PUT","/api/sources/s1/overlay",payload.clone()).await;assert_eq!(saved["overlay"]["has_bitmap"],true);
        let listed=f.json("o","GET","/api/sources/overlays",json!({})).await;assert_eq!(saved["revision"],listed["revision"]);
        f.json("o","PUT","/api/sources/s1/overlay",missing).await;
        f.json("o","PUT","/api/layout/draft",parsed(&LayoutSpec::single("s1").unwrap().to_json())).await;
        f.json("o","POST","/api/layout/apply",json!({})).await;
        f.app.output_manager.select_tv2_source(Some("s1".into()));
        for path in ["/api/preview/tv1.bmp","/api/preview/tv2.bmp","/api/preview/source/s1.bmp"] {
            let (status,_,bytes)=f.request("o","GET",path,json!({})).await;assert_eq!(status,200);
            // 960x540 top-down BGRA; the 25% width square is 240 pixels high.
            let offset=54+300*960*4;assert_eq!(&bytes[offset..offset+4],&[0,0,255,255]);
        }
        f.server.shutdown().await.unwrap();drop(f);
        let mut f=Fixture::open(&dir.0).await;assert_eq!(f.app.overlays.snapshot_for_source_preview("s1").len(),1);
        let deleted=f.json("o","DELETE","/api/sources/s1/overlay",json!({})).await;assert_eq!(deleted["deleted"],true);
        f.json("o","PUT","/api/sources/s1/overlay",payload).await;
        f.json("o","DELETE","/api/sources/s1",json!({})).await;
        assert!(!f.app.overlays.contains("s1"));assert!(!std::fs::read_dir(dir.0.join("overlays")).unwrap().flatten().any(|e|e.file_name().to_string_lossy().ends_with(".bgra")));
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn tv3_local_window_routes_enforce_binding_role_and_roundtrip() {
        use crate::local_window::{LocalWindowDriver, SavedPlacement, WindowIdentity};
        #[derive(Default)]
        struct MockDriver { moves: Mutex<Vec<(OutputRect, PlacementMode)>> }
        impl LocalWindowDriver for MockDriver {
            fn list_windows(&self)->Result<Vec<LocalWindowInfo>,LocalWindowError> { Ok(vec![self.inspect_window(0x123,42,None,None)?]) }
            fn inspect_window(&self,hwnd:usize,pid:u32,tid:Option<u32>,class:Option<&str>)->Result<LocalWindowInfo,LocalWindowError> {
                if (hwnd,pid)!=(0x123,42) || tid.is_some_and(|t|t!=123) || class.is_some_and(|c|c!="DemoClass") {return Err(LocalWindowError::WindowNotFound);}
                Ok(LocalWindowInfo {hwnd,pid,thread_id:123,class_name:"DemoClass".into(),process_name:"demo.exe".into(),title:"Demo".into(),minimized:false,
                    bounds:OutputRect{x:0,y:0,width:800,height:600}})
            }
            fn get_placement(&self,_:&WindowIdentity)->Result<SavedPlacement,LocalWindowError> {
                Ok(SavedPlacement {flags:0,show_cmd:1,min_x:0,min_y:0,max_x:0,max_y:0,normal_left:0,normal_top:0,normal_right:800,normal_bottom:600})
            }
            fn move_and_place(&self,_:&WindowIdentity,target:OutputRect,mode:PlacementMode,_:&SavedPlacement)->Result<(),LocalWindowError> {
                self.moves.lock().unwrap().push((target,mode)); Ok(())
            }
            fn restore_placement(&self,_:&WindowIdentity,_:&SavedPlacement)->Result<bool,LocalWindowError> {Ok(true)}
        }
        let dir=StateDir::new(); let mut f=Fixture::open(&dir.0).await;
        let driver=Arc::new(MockDriver::default());
        let mut app=(*f.app).clone().with_local_windows(Arc::new(LocalWindowManager::with_driver(driver.clone())));
        let mut physical=(app.enumerate_outputs)().unwrap(); physical[2].bounds=OutputRect{x:1920,y:0,width:1920,height:1080};
        let target=physical[2].bounds;
        app.enumerate_outputs=Arc::new(move ||Ok(physical.clone()));
        let call=|role,method:&str,path:&str,body| {
            let mut req=direct_request(role,path,body,None);req.method=method.into();app.dispatch(req)
        };
        let payload=json!({"hwnd":"0x123","pid":42,"thread_id":123,"class_name":"DemoClass"});
        for role in [Role::Recognition,Role::Supervisor] {
            for (method,path) in [("GET","/api/tv3/windows"),("POST","/api/tv3/window/place"),("POST","/api/tv3/window/restore")] {
                assert_eq!(call(role,method,path,payload.clone()).status,403);
            }
        }
        let r=call(Role::Operator,"POST","/api/tv3/window/place",payload.clone());assert_eq!(r.status,400);
        assert_eq!(serde_json::from_slice::<Value>(&r.body).unwrap()["error"],"tv3_output_not_bound");
        assert!(driver.moves.lock().unwrap().is_empty());
        assert_eq!(call(Role::Operator,"POST","/api/outputs/bind",json!({"role":"tv3_presentation","device_path":"local-output-3","alias":"TV3"})).status,200);
        let r=call(Role::Operator,"GET","/api/tv3/windows",json!({}));assert_eq!(r.status,200);
        let v:Value=serde_json::from_slice(&r.body).unwrap();assert_eq!(v["windows"][0]["hwnd"],"0x123");assert!(v["placed"].is_null());assert_eq!(v["restore_count"],0);assert_eq!(v["windows"][0]["thread_id"],123);assert_eq!(v["windows"][0]["class_name"],"DemoClass");
        for (key,value,status) in [("thread_id",json!(124),404),("class_name",json!("OtherClass"),404),("thread_id",json!(0),400),("thread_id",json!(4294967296u64),400),("thread_id",Value::Null,400),("class_name",json!(""),400),("class_name",json!(42),400)] {
            let mut invalid=payload.clone();invalid[key]=value;
            assert_eq!(call(Role::Operator,"POST","/api/tv3/window/place",invalid).status,status);
        }
        for missing in ["thread_id", "class_name"] {
            let mut invalid=payload.clone();invalid.as_object_mut().unwrap().remove(missing);
            assert_eq!(call(Role::Operator,"POST","/api/tv3/window/place",invalid).status,400);
        }
        assert!(driver.moves.lock().unwrap().is_empty());
        let r=call(Role::Operator,"POST","/api/tv3/window/place",payload);assert_eq!(r.status,200);
        assert_eq!(*driver.moves.lock().unwrap(),vec![(target,PlacementMode::Maximize)]);
        let r=call(Role::Operator,"GET","/api/tv3/windows",json!({}));assert_eq!(r.status,200);
        let v:Value=serde_json::from_slice(&r.body).unwrap();assert_eq!(v["placed"]["hwnd"],"0x123");assert_eq!(v["placed"]["pid"],42);assert_eq!(v["placed"]["mode"],"maximize");assert_eq!(v["restore_count"],1);assert_eq!(v["placed"]["thread_id"],123);assert_eq!(v["placed"]["class_name"],"DemoClass");
        let r=call(Role::Operator,"POST","/api/tv3/window/restore",json!({}));assert_eq!(r.status,200);
        let v:Value=serde_json::from_slice(&r.body).unwrap();assert_eq!(v["restored"],true);assert_eq!(v["restore_count"],0);
        let r=call(Role::Operator,"POST","/api/tv3/window/restore",json!({}));assert_eq!(r.status,400);
        assert_eq!(serde_json::from_slice::<Value>(&r.body).unwrap()["error"],"no_placed_window");
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn credentials_operator_only_dpapi_and_connect() {
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;
        for (role, expected) in [("r",403),("s",403),("b",401)] {
            for (method,path) in [("GET","/api/credentials"),("POST","/api/credentials"),("DELETE","/api/credentials/ref"),("GET","/api/outputs/status"),("POST","/api/presentation/place")] {
                assert_eq!(f.request(role,method,path,json!({"credential_ref":"ref","secret":"private-value"})).await.0,expected);
            }
        }
        assert_eq!(f.json("o","GET","/api/credentials",json!({})).await,json!({"available":true,"refs":[]}));
        for body in [json!({"credential_ref":" ","secret":"value"}),json!({"credential_ref":"ref","secret":""})] {assert_eq!(f.request("o","POST","/api/credentials",body).await.0,400);}
        let (code,headers,body)=f.request("o","POST","/api/credentials",json!({"credential_ref":"ref","secret":"private-value"})).await;
        assert_eq!(code,200);assert!(headers.to_lowercase().contains("cache-control: no-store"));
        assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(),json!({"credential_ref":"ref","stored":true}));
        assert_eq!(f.json("o","GET","/api/credentials",json!({})).await,json!({"available":true,"refs":["ref"]}));
        f.json("o","POST","/api/sources",json!({"source_id":"secure","alias":"Secure","endpoint":{"host":"127.0.0.1","credential_ref":"ref"}})).await;
        f.json("o","POST","/api/sources/secure/connect",json!({})).await;
        assert_eq!(f.backend.start_count(),1);
        f.json("o","POST","/api/sources/secure/disconnect",json!({})).await;
        assert_eq!(f.json("o","DELETE","/api/credentials/ref",json!({})).await,json!({"removed":true}));
        assert_eq!(f.json("o","DELETE","/api/credentials/ref",json!({})).await,json!({"removed":false}));
        let (status,_,bytes)=f.request("o","POST","/api/sources/secure/connect",json!({})).await;
        assert_eq!(status,400);assert_eq!(serde_json::from_slice::<Value>(&bytes).unwrap()["error"],"credential_not_found");
        assert_eq!(f.request("o","POST","/api/sources/absent/connect",json!({})).await.0,400);
        f.server.shutdown().await.unwrap();
    }
    #[derive(Default)]
    struct NativePlaceSpy(Mutex<Vec<(String,Value)>>);
    impl crate::presentation::NativePresentationBackend for NativePlaceSpy {
        fn observation(&self)->Value {json!({"backend":"native","connected":true,"deck_id":"demo","obs_seq":1,"connection_epoch":1})}
        fn execute(&self,action:&str,desired:&ControlValue)->(ActionStatus,String,ControlValue) {
            self.0.lock().unwrap().push((action.into(),wire(desired)));
            (ActionStatus::Completed,"completed".into(),desired.clone())
        }
    }
    #[tokio::test]
    async fn place_routes_exact_physical_bounds_through_native_router() {
        use crate::presentation::{DirectorHtmlBridge,DirectorPresentationRouter,PresentationBackend};
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;f.server.shutdown().await.unwrap();
        let native=Arc::new(NativePlaceSpy::default());
        let router=DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),Some(native.clone()));router.select_backend(PresentationBackend::Native);
        let physical=Arc::new(Mutex::new((f.app.enumerate_outputs)().unwrap()));
        physical.lock().unwrap()[2].bounds=OutputRect{x:-1920,y:120,width:1920,height:1080};
        let p=physical.clone();let policy=Arc::new(AuthPolicy::new(test_config()).unwrap());
        let mut app=(*f.app).clone();app.enumerate_outputs=Arc::new(move||Ok(p.lock().unwrap().clone()));app.presentation_hook=Arc::new(router);
        f.app=Arc::new(app);
        f.server=TransportServer::start(TransportConfig{bind_addr:([127,0,0,1],0).into(),..Default::default()},policy,f.app.clone(),Arc::new(NoBridge)).await.unwrap();
        let (_,_,body)=f.request("o","POST","/api/presentation/place",json!({})).await;assert_eq!(serde_json::from_slice::<Value>(&body).unwrap()["error"],"tv3_output_not_bound");
        f.json("o","POST","/api/outputs/bind",json!({"role":"tv3_presentation","device_path":"local-output-3","alias":"TV3"})).await;
        let p=physical.lock().unwrap().pop().unwrap();
        let (code,_,body)=f.request("o","POST","/api/presentation/place",json!({})).await;assert_eq!(code,400);assert_eq!(serde_json::from_slice::<Value>(&body).unwrap()["error"],"tv3_output_pending_rebind");assert!(native.0.lock().unwrap().is_empty());
        physical.lock().unwrap().push(p);
        assert_eq!(f.json("o","POST","/api/presentation/place",json!({"dpi":144})).await["status"],"completed");
        assert_eq!(native.0.lock().unwrap()[0],("place".into(),json!({"x":-1920,"y":120,"width":1920,"height":1080,"dpi":144})));
        f.json("o","POST","/api/presentation/place",json!({})).await;
        assert_eq!(native.0.lock().unwrap()[1].1["dpi"],96);
        f.server.shutdown().await.unwrap();
    }
    fn proposal(fence: &Value, target: &str, request_id: &str, desired: Value) -> Value {
        json!({"request_id":request_id,"target":target,"source":"auto",
            "action_kind":if target == "program" {"select_source"} else {"send_ir"},
            "desired_state":desired,"boot_epoch":fence["boot_epoch"],
            "recognition_session_id":fence["recognition_session_id"],"fence_id":fence["fence_id"],
            "expected_generation":fence["target_generations"][target],"ttl_ms":5000,"capture_age_ms":0})
    }

    #[tokio::test]
    async fn generation_watch_is_session_scoped_and_recovers_missed_changes() {
        let dir = StateDir::new();
        let mut f = Fixture::open(&dir.0).await;
        let url = "/api/control/watch";
        let prior = f.json("r","POST",url,json!({})).await;
        assert!(prior.get("fence_id").is_none());
        assert_eq!(f.request("o","POST",url,json!({})).await.0,403);
        let notice = f.json("r","POST",url,prior.clone());
        let manual = async {
            tokio::time::sleep(Duration::from_millis(30)).await;
            f.json("o","POST","/api/control/override",json!({"target":"program"})).await;
        };
        let (changed, _) = tokio::time::timeout(Duration::from_millis(650), async {
            tokio::join!(notice, manual)
        }).await.unwrap();
        assert_eq!(changed["boot_epoch"],prior["boot_epoch"]);
        assert_eq!(changed["target_generations"]["program"].as_u64().unwrap(),
            prior["target_generations"]["program"].as_u64().unwrap()+1);
        assert_eq!(f.json("r","POST",url,prior).await,changed);
        f.json("s","POST","/api/control/recognition_session/rotate",json!({})).await;
        assert_eq!(f.request("r","POST",url,changed).await.0,403);
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn session_bound_results_whitelist_and_receipt_recovery() {
        let dir=StateDir::new();let mut f=Fixture::open(&dir.0).await;
        f.json("o","POST","/api/control/arm",json!({})).await;
        let old_fence=f.json("r","GET","/api/control/fence",json!({})).await;
        let old=f.json("r","POST","/api/proposals",proposal(&old_fence,"ir","old ir",json!({"ir_code":"AA"}))).await;
        let rotated=f.json("s","POST","/api/control/recognition_session/rotate",json!({})).await;
        let token=rotated["recognition_token"].as_str().unwrap();
        assert_eq!(f.request("r","GET","/api/control/fence",json!({})).await.0,403);
        assert_eq!(f.request("r","POST","/api/proposals",json!({})).await.0,403);
        f.json("o","POST","/api/control/arm",json!({})).await;
        let fence=f.json(token,"GET","/api/control/fence",json!({})).await;
        let new=f.json(token,"POST","/api/proposals",proposal(&fence,"ir","new-ir",json!({"ir_code":"BB"}))).await;
        let old_path=format!("/api/actions/{}/result",old["action_id"].as_str().unwrap());
        let new_path=format!("/api/actions/{}/result",new["action_id"].as_str().unwrap());
        assert_eq!(f.request(token,"POST",&old_path,json!({"outcome":"completed"})).await.0,403);
        assert_eq!(f.request("r","POST",&new_path,json!({"outcome":"completed"})).await.0,403);
        assert_eq!(f.json("r","POST",&old_path,json!({"outcome":"completed"})).await["status"],"completed");
        let recovered=f.json(token,"GET","/api/actions?request_id=old%20ir",json!({})).await;
        assert_eq!(recovered["action_id"],old["action_id"]);assert!(recovered.get("max_send_ms").is_none());
        assert_eq!(f.request(token,"POST","/api/proposals",proposal(&fence,"ir","new-ir",json!({"ir_code":"CC"}))).await.0,409);
        for action in ["bind_deck","place","shutdown"] {
            let mut p=proposal(&fence,"presentation",action,json!({}));p["action_kind"]=json!(action);
            let before=f.app.authority.snapshot().receipts.len();
            assert_eq!(f.request(token,"POST","/api/proposals",p).await.0,403);
            assert_eq!(f.app.authority.snapshot().receipts.len(),before);
        }
        assert_eq!(f.hook.0.load(Ordering::SeqCst),0);
        for query in ["", "?request_id=", "?request_id=%GG"] {assert_eq!(f.request(token,"GET",&format!("/api/actions{query}"),json!({})).await.0,400);}
        assert_eq!(f.request(token,"GET","/api/actions?request_id=absent",json!({})).await.0,404);
        for (action,payload) in [("goto",json!({"page":0})),("goto",json!({"page":1,"step":-1})),("next",json!({"delay_ms":1})),("prev",json!(null))] {
            let mut p=proposal(&fence,"presentation","invalid",payload);p["action_kind"]=json!(action);
            assert_eq!(f.request(token,"POST","/api/proposals",p).await.0,400);
        }
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn periodic_expiry_without_polling_and_clean_shutdown() {
        let authority=Arc::new(ControlAuthority::new(AuthorityConfig {exec_timeout_ms:1,..Default::default()}).unwrap());
        let r=authority.submit_now(ActionProposal::manual("expiry",ControlTarget::Ir,"send_ir",ControlValue::Null)).unwrap();
        authority.mark_executing_now(&r.action_id).unwrap();
        let (tx,rx)=tokio::sync::oneshot::channel();
        let task=tokio::spawn(DirectorApp::run_expiry(authority.clone(),rx));
        tokio::time::sleep(Duration::from_millis(450)).await;
        let receipt=authority.get_receipt(&r.action_id).unwrap();
        assert_eq!(receipt.status,ActionStatus::Unknown);assert_eq!(receipt.reason,"execution_timeout");
        tx.send(()).unwrap();timeout(Duration::from_secs(1),task).await.unwrap().unwrap();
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
        let mut rotated=rotated;rotated.as_object_mut().unwrap().remove("recognition_token");
        assert_eq!(after, rotated, "forbidden requests must not mutate authority");
        f.server.shutdown().await.unwrap();
    }

    #[tokio::test]
    async fn auto_program_select_restricted_to_active_tv1_online_sources() {
        let dir = StateDir::new();
        let mut f = Fixture::open(&dir.0).await;
        for id in ["s1", "s2", "s3"] {
            f.json("o", "POST", "/api/sources", json!({"source_id":id,"alias":id,"endpoint":{"host":"sender"}})).await;
            if id != "s2" {
                let connected = f.json("o", "POST", &format!("/api/sources/{id}/connect"), json!({})).await;
                let sink = f.backend.sink(connected["session_id"].as_u64().unwrap()).unwrap();
                assert!(sink.push_frame(FrameInput {remote_display:0,width:2,height:2,stride:8,format:PixelFormat::Bgra8,bytes:vec![255;16]}, Instant::now()));
            }
        }
        let mut layout = parsed(&LayoutSpec::quad_2x2(["s1","s2","s1","s2"]).unwrap().to_json());
        layout["regions"].as_array_mut().unwrap().truncate(2);
        f.json("o", "PUT", "/api/layout/draft", layout).await;
        f.json("o", "POST", "/api/layout/apply", json!({})).await;
        let rotated = f.json("s", "POST", "/api/control/recognition_session/rotate", json!({})).await;
        let token = rotated["recognition_token"].as_str().unwrap();
        f.json("o", "POST", "/api/control/arm", json!({})).await;
        let fence = f.json(token, "GET", "/api/control/fence", json!({})).await;
        for (id, error) in [("s3", "source_not_in_tv1_layout"), ("s2", "source_offline")] {
            let (status, _, body) = f.request(token, "POST", "/api/proposals", proposal(&fence,"program",id,json!({"source_id":id}))).await;
            assert_eq!(status, 400);
            assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), json!({"error":error}));
        }
        let (status, _, body) = f.request(token, "POST", "/api/proposals", proposal(&fence,"program","auto-s1",json!({"source_id":"s1"}))).await;
        assert_eq!(status, 200);
        let original = serde_json::from_slice::<Value>(&body).unwrap();
        assert_eq!(original["status"], "completed");
        assert_eq!(f.app.output_manager.tv2_source().as_deref(), Some("s1"));
        // Remove s1 from active TV1 layout and disconnect it; retrying the same request_id must still replay the prior receipt.
        let single_s2 = parsed(&LayoutSpec::single("s2").unwrap().to_json());
        f.json("o", "PUT", "/api/layout/draft", single_s2).await;
        f.json("o", "POST", "/api/layout/apply", json!({})).await;
        f.json("o", "POST", "/api/sources/s1/disconnect", json!({})).await;
        let (status, _, body) = f.request(token, "POST", "/api/proposals", proposal(&fence,"program","auto-s1",json!({"source_id":"s1"}))).await;
        assert_eq!(status, 200);
        assert_eq!(serde_json::from_slice::<Value>(&body).unwrap(), original);
        // Reusing request_id with a different payload must still return 409 conflict.
        let (status, _, _) = f.request(token, "POST", "/api/proposals", proposal(&fence,"program","auto-s1",json!({"source_id":"s3"}))).await;
        assert_eq!(status, 409);
        let (status, _, body) = f.request("o", "POST", "/api/program/select", json!({"request_id":"manual-s3","source_id":"s3"})).await;
        assert_eq!(status, 200);
        assert_eq!(serde_json::from_slice::<Value>(&body).unwrap()["status"], "completed");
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
            assert_eq!(i32::from_le_bytes(bmp[18..22].try_into().unwrap()), 960);
            assert_eq!(i32::from_le_bytes(bmp[22..26].try_into().unwrap()), -540);
            assert_eq!(u16::from_le_bytes(bmp[26..28].try_into().unwrap()), 1);
            assert_eq!(u16::from_le_bytes(bmp[28..30].try_into().unwrap()), 32);
        }
        let rotated=f.json("s", "POST", "/api/control/recognition_session/rotate", json!({})).await;
        let recognition=rotated["recognition_token"].as_str().unwrap();
        let armed = f.json("o", "POST", "/api/control/arm", json!({})).await;
        assert_eq!(armed["armed"], true);
        let fence = f.json(recognition, "GET", "/api/control/fence", json!({})).await;
        let switched = f.json(recognition, "POST", "/api/proposals", proposal(&fence,"program","auto-program",json!({"source_id":"source-3"}))).await;
        assert_eq!(switched["status"], "completed");
        assert_eq!(f.app.output_manager.tv2_source().as_deref(), Some("source-3"));
        assert_eq!(f.backend.start_count(), 4);
        let grant = f.json(recognition, "POST", "/api/proposals", proposal(&fence,"ir","auto-ir",json!({"ir_code":"synthetic"}))).await;
        assert_eq!(grant["status"], "executing");
        assert!(grant["max_send_ms"].as_i64().unwrap() > 0);
        let action = format!("/api/actions/{}", grant["action_id"].as_str().unwrap());
        let pending = f.json(recognition, "GET", &action, json!({})).await;
        assert_eq!(pending["status"], "executing");
        assert!(pending.get("max_send_ms").is_none());
        let result = f.json(recognition, "POST", &format!("{action}/result"), json!({"outcome":"completed","reason":"sent","observed_state":{"sent":true}})).await;
        assert_eq!(result["status"], "completed");
        assert_eq!(result["observed_state"], json!({"sent":true}));
        for role in ["o",recognition] { assert_eq!(f.json(role,"GET",&action,json!({})).await, result); }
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
    #[tokio::test]
    async fn preview_accepts_gzip_header_parsing_and_compression() {
        use flate2::read::GzDecoder;
        use std::io::Read;
        let mut h = http::HeaderMap::new();
        assert!(!accepts_gzip(&h));
        h.insert(ACCEPT_ENCODING, "deflate, br".parse().unwrap());
        assert!(!accepts_gzip(&h));
        h.insert(ACCEPT_ENCODING, "gzip;q=0".parse().unwrap());
        assert!(!accepts_gzip(&h));
        h.insert(ACCEPT_ENCODING, "br, GZIP; q=0.8".parse().unwrap());
        assert!(accepts_gzip(&h));

        let dir = StateDir::new();
        let mut f = Fixture::open(&dir.0).await;
        let plain = f.app.preview("/api/preview/tv1.bmp", false);
        let gz = f.app.preview("/api/preview/tv1.bmp", true);
        assert_eq!(plain.status, 200);
        assert_eq!(gz.status, 200);
        assert!(gz.headers.iter().any(|(k, v)| k == "Content-Encoding" && v == "gzip"));
        assert!(gz.headers.iter().any(|(k, v)| k == "Cache-Control" && v == "no-store"));
        assert!(gz.headers.iter().any(|(k, v)| k == "Vary" && v == "Accept-Encoding"));
        assert!(gz.body.len() < plain.body.len());
        let mut decoded = Vec::new();
        GzDecoder::new(&gz.body[..]).read_to_end(&mut decoded).unwrap();
        assert_eq!(decoded, plain.body);
        f.server.shutdown().await.unwrap();
    }
}

#[path = "control_lane.rs"]
mod control_lane;
