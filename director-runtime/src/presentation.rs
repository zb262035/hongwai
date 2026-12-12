//! Director-owned presentation identity, observations and acknowledged execution.
use crate::transport::{BridgeConnection, BridgeOutbound, CommandGate, BridgeHandler, HandlerFuture};
use crate::domain_api::PresentationHook;
use hongwai_director::{ActionStatus, ControlValue};
use serde_json::{json, Value};
use std::{collections::{HashMap, VecDeque}, sync::{Arc, Mutex, OnceLock}, time::{Duration,Instant}};
use tokio::sync::{mpsc, oneshot};
use tokio_tungstenite::tungstenite::Message;

pub struct BridgeAck { pub status: ActionStatus, pub reason: String, pub observed: Value, pub public_version:Option<(u64,u64)>, _pin:Option<ReceiptPin> }
struct PendingAction { expected_deck_id:String, connection_epoch:u64, baseline_state_seq:Option<u64>, require_steps:bool, gate:Arc<CommandGate>, tx:oneshot::Sender<BridgeAck> }
#[derive(Default)]
struct State {
    outbound: Option<mpsc::Sender<BridgeOutbound>>, socket_epoch:u64, connection_epoch:u64, obs_seq:u64,
    deck_id:Option<String>, bound_deck_id:Option<String>, page:Option<u64>, step:Option<u64>,
    total_pages:Option<u64>, state_seq:Option<u64>, last_ack:Option<String>,
    supports_steps:bool,
    pending:HashMap<String,PendingAction>, next_action:u64,
}
// Strict lock DAG: L1 = html.state OR com_worker.cached (never both).
// L2 = observation_state: a strict leaf; never takes L1, performs I/O, or sends
// channels. Snapshot, public version assignment and pin insertion hold L1 -> L2.
#[derive(Clone)]
pub struct RouterNormalizer { observation_state:Arc<Mutex<RouterObsState>> }
impl RouterNormalizer {
    pub(crate) fn capture(&self,raw:Value)->(Value,ReceiptPin) {
        let mut obs=self.observation_state.lock().unwrap();
        DirectorPresentationRouter::capture_locked(&self.observation_state,&mut obs,raw)
    }
    pub(crate) fn observation(&self,raw:Value,expected_selection_gen:u64)->Value {
        let mut obs=self.observation_state.lock().unwrap();
        let selected=(obs.selected_backend,obs.selection_gen);
        DirectorPresentationRouter::normalize_locked(raw,Some(expected_selection_gen),selected,&mut obs)
    }
}
pub struct DirectorHtmlBridge { state:Mutex<State>, ack_timeout:Duration, router_normalizer:OnceLock<RouterNormalizer> }
impl Default for DirectorHtmlBridge {fn default()->Self {Self {state:Mutex::new(State::default()),ack_timeout:Duration::from_secs(2),router_normalizer:OnceLock::new()}}}
fn value(s:&State)->Value { json!({"backend":"html","deck_id":s.deck_id,"bound_deck_id":s.bound_deck_id,
    "obs_seq":s.obs_seq,"connection_epoch":s.connection_epoch,"page":s.page,"step":s.step,
    "state_seq":s.state_seq,"total_pages":s.total_pages,"connected":s.outbound.is_some(),
    "supports_steps":s.supports_steps}) }
fn update(s:&mut State,v:&Value) {
    s.deck_id=v["deck_id"].as_str().map(str::to_owned);s.state_seq=v["state_seq"].as_u64();
    s.page=v["page"].as_u64().filter(|n|*n>0);s.step=v["step"].as_u64();s.total_pages=v["total_pages"].as_u64();s.obs_seq+=1;
    s.supports_steps=v["supports_steps"]==true && s.step.is_some() && s.page.is_some();
}
fn cv(v:Value)->ControlValue {
    hongwai_director::ActionProposal::from_json(&json!({"target":"presentation","source":"manual","action_kind":"observe","desired_state":v}).to_string()).expect("observation JSON").desired_state
}
impl DirectorHtmlBridge {
    pub fn set_router_normalizer(&self,normalizer:RouterNormalizer) {assert!(self.router_normalizer.set(normalizer).is_ok(),"router registered once");}
    fn normalize_with_router(&self,raw:Value)->(Value,Option<(u64,u64)>,Option<ReceiptPin>) {
        let normalizer=self.router_normalizer.get();
        match normalizer {
            Some(f)=>{let (mapped,pin)=f.capture(raw.clone());let version=(mapped["connection_epoch"].as_u64().unwrap(),mapped["obs_seq"].as_u64().unwrap());(raw,Some(version),Some(pin))},
            None=>(raw,None,None),
        }
    }
    fn drain_pending(&self,s:&mut State,reason:&str)->Vec<(PendingAction,BridgeAck)> {
        let raw=value(s);
        s.pending.drain().map(|(_,pending)| {
            pending.gate.try_cancel();
            let ack=self.receipt(ActionStatus::Unknown,reason,raw.clone());
            (pending,ack)
        }).collect()
    }
    fn notify_pending(drained:Vec<(PendingAction,BridgeAck)>) {
        for (pending,ack) in drained {let _=pending.tx.send(ack);}
    }
    fn snapshot_receipt(&self,status:ActionStatus,reason:&str)->BridgeAck {
        let s=self.state.lock().unwrap();
        self.receipt(status,reason,value(&s))
    }
    fn observation_normalized(&self,expected_selection_gen:u64)->Option<Value> {
        let s=self.state.lock().unwrap();
        self.router_normalizer.get().map(|n|n.observation(value(&s),expected_selection_gen))
    }
    fn receipt(&self,status:ActionStatus,reason:&str,raw:Value)->BridgeAck {
        let (observed,public_version,_pin)=self.normalize_with_router(raw);
        BridgeAck {status,reason:reason.into(),observed,public_version,_pin}
    }
    fn finish_ack(ack:BridgeAck)->(ActionStatus,String,ControlValue) {
        let mut observed=ack.observed;
        if let Some(version)=ack.public_version {observed["_router_public_version"]=json!(version);}
        (ack.status,ack.reason,cv(observed))
    }
    pub fn observation(&self)->Value {value(&self.state.lock().unwrap())}
    pub fn bind_deck(&self,id:&str) {
        let drained={let mut s=self.state.lock().unwrap();if s.bound_deck_id.as_deref()==Some(id) {return;}
            s.bound_deck_id=Some(id.into());s.connection_epoch+=1;s.obs_seq+=1;self.drain_pending(&mut s,"bridge_reconnected")};
        Self::notify_pending(drained);
    }
    pub async fn execute(&self,action:&str,page:Option<u64>,click:Option<u64>,timeout:Duration)->(ActionStatus,String,ControlValue) {
        self.execute_until(action,page,click,tokio::time::Instant::now()+timeout).await
    }
    pub async fn execute_until(&self,action:&str,page:Option<u64>,click:Option<u64>,deadline:tokio::time::Instant)->(ActionStatus,String,ControlValue) {
        self.send_until(action,page,click,deadline,false).await
    }
    async fn send_until(&self,action:&str,page:Option<u64>,click:Option<u64>,deadline:tokio::time::Instant,require_steps:bool)->(ActionStatus,String,ControlValue) {
        let effective_deadline=deadline.min(tokio::time::Instant::now()+self.ack_timeout);
        if tokio::time::Instant::now()>=effective_deadline {return Self::finish_ack(self.snapshot_receipt(ActionStatus::Unknown,"ack_timeout"));}
        let (id,rx,gate,outbound,out)={
            let mut s=self.state.lock().unwrap();
            let fail=if s.outbound.is_none() {Some("bridge_disconnected")} else if s.bound_deck_id.is_none() || s.bound_deck_id!=s.deck_id {Some("deck_mismatch")} else if require_steps && !s.supports_steps {Some("step_unsupported")} else {None};
            if let Some(reason)=fail {let raw=value(&s);return Self::finish_ack(self.receipt(ActionStatus::Failed,reason,raw));}
            s.next_action+=1;let id=format!("html-{}",s.next_action);
            let (tx,rx)=oneshot::channel();
            if tokio::time::Instant::now()>=effective_deadline {let raw=value(&s);return Self::finish_ack(self.receipt(ActionStatus::Unknown,"ack_timeout",raw));}
            let cmd=json!({"action":action,"action_id":id,"expected_deck_id":s.bound_deck_id,"page":page,"click":click.unwrap_or(0),"require_steps":require_steps,"expires_in_ms":effective_deadline.saturating_duration_since(tokio::time::Instant::now()).as_millis() as u64});
            let gate=CommandGate::new();
            let pending=PendingAction {expected_deck_id:s.bound_deck_id.clone().unwrap(),connection_epoch:s.connection_epoch,baseline_state_seq:s.state_seq,require_steps,gate:gate.clone(),tx};
            s.pending.insert(id.clone(),pending);
            let outbound=s.outbound.as_ref().unwrap().clone();
            let out=BridgeOutbound {message:Message::Text(cmd.to_string().into()),deadline:Some(effective_deadline),gate:Some(gate.clone())};
            (id,rx,gate,outbound,out)
        };
        // L1 and L2 are released before dispatch. Drains fence queued commands
        // under L1; the writer checks that fence again immediately before I/O.
        if !gate.is_cancelled() && outbound.try_send(out).is_err() {
            let failure={
                let mut s=self.state.lock().unwrap();
                gate.try_cancel();
                if s.pending.remove(&id).is_some() {Some(self.receipt(if gate.is_committed() {ActionStatus::Unknown} else {ActionStatus::Failed},"bridge_unavailable",value(&s)))} else {None}
            };
            if let Some(ack)=failure {return Self::finish_ack(ack);}
            // A drain already owns the waiter and its pinned wake receipt.
        }
        let ack=match tokio::time::timeout_at(effective_deadline,rx).await {
            Ok(Ok(a))=>a,
            _=>{
                let mut s=self.state.lock().unwrap();
                gate.try_cancel();
                s.pending.remove(&id);
                self.receipt(ActionStatus::Unknown,"ack_timeout",value(&s))
            }
        };
        Self::finish_ack(ack)
    }
}
struct Disconnect<'a> {bridge:&'a DirectorHtmlBridge, epoch:u64}
impl Drop for Disconnect<'_> {fn drop(&mut self) {
    let drained={let mut s=self.bridge.state.lock().unwrap();if s.socket_epoch!=self.epoch {return;}s.outbound=None;s.obs_seq+=1;self.bridge.drain_pending(&mut s,"bridge_disconnected")};
    DirectorHtmlBridge::notify_pending(drained);
}}
impl BridgeHandler for DirectorHtmlBridge {
    fn on_connected(&self,connection:BridgeConnection)->HandlerFuture<'_,()> {Box::pin(async move {
        let BridgeConnection {outbound,mut inbound}=connection;
        let (epoch,drained)={let mut s=self.state.lock().unwrap();s.connection_epoch+=1;s.obs_seq+=1;s.state_seq=None;s.deck_id=None;s.outbound=Some(outbound);s.socket_epoch+=1;(s.socket_epoch,self.drain_pending(&mut s,"bridge_reconnected"))};
        Self::notify_pending(drained);
        let _disconnect=Disconnect {bridge:self,epoch};
        while let Some(Message::Text(text))=inbound.recv().await {
            let v:Value=match serde_json::from_str(&text) {Ok(v)=>v,Err(_)=>continue};
            if !matches!(v["type"].as_str(),Some("hello"|"status"|"ack")) {continue;}
            let mut s=self.state.lock().unwrap();if s.socket_epoch!=epoch {break;}
            if v["type"]=="ack" {
                if let Some(pending)=v["action_id"].as_str().and_then(|id|s.pending.remove(id)) {
                    let deck_ok=v["deck_id"].as_str()==Some(pending.expected_deck_id.as_str())
                        && s.bound_deck_id.as_deref()==Some(pending.expected_deck_id.as_str());
                    let evidence=v["state_seq"].as_u64().map_or(false,|seq|seq>=pending.baseline_state_seq.unwrap_or(0) && seq>=s.state_seq.unwrap_or(0))
                        && v["page"].as_u64().map_or(false,|page|page>=1) && pending.connection_epoch==s.connection_epoch;
                    let confirmed_step=!pending.require_steps || (v["step"].as_u64().is_some()
                        && v["state_seq"].as_u64()>pending.baseline_state_seq && v["supports_steps"]!=false);
                    let reason=if v["ok"]!=true {v["reason"].as_str().unwrap_or("bridge_failed")}
                        else if !deck_ok {"deck_mismatch"} else if !evidence {"invalid_ack_evidence"}
                        else if !confirmed_step {"step_unconfirmed"} else {""};
                    let completed=v["ok"]==true && deck_ok && evidence && confirmed_step;
                    if completed {update(&mut s,&v);}
                    s.last_ack=v["action_id"].as_str().map(str::to_owned);
                    let observed=value(&s);
                    let reason=reason.to_owned();
                    let status=if completed {ActionStatus::Completed}
                        else if pending.require_steps && v["ok"]==true {ActionStatus::Unknown}
                        else {ActionStatus::Failed};
                    let ack=self.receipt(status,&reason,observed);
                    drop(s);
                    let _=pending.tx.send(ack);
                }
            } else if v["state_seq"].as_u64().map_or(false,|seq|s.state_seq.map_or(true,|old|seq>old)) {
                update(&mut s,&v);
            }
        }
    })}
}
pub struct NativeOutcome {pub status:ActionStatus,pub reason:String,pub observed:ControlValue,pub public_version:Option<(u64,u64)>,pub pin:Option<ReceiptPin>}
pub trait NativePresentationBackend:Send+Sync {
    fn set_router_normalizer(&self,_normalizer:RouterNormalizer) {}
    fn execute_until_pinned(&self,action:&str,desired:&ControlValue,deadline:Instant)->NativeOutcome {
        let (status,reason,observed)=self.execute_until(action,desired,deadline);
        NativeOutcome {status,reason,observed,public_version:None,pin:None}
    }
    fn observation(&self)->Value;
    fn observation_normalized(&self,_expected_selection_gen:u64)->Option<Value> {None}
    fn refresh_observation(&self) {}
    fn execute_until(&self,action:&str,desired:&ControlValue,_deadline:Instant)->(ActionStatus,String,ControlValue) {self.execute(action,desired)}
    fn execute(&self,action:&str,desired:&ControlValue)->(ActionStatus,String,ControlValue);
}
#[derive(Clone,Copy,PartialEq,Eq)]
pub enum PresentationBackend {None,Html,Native}
impl Default for PresentationBackend {fn default()->Self {Self::None}}
#[derive(Default)]
struct RouterObsState { selected_backend:PresentationBackend, selection_gen:u64, public_obs_seq:u64, public_connection_epoch:u64, last:Option<Value>, backend_high_water:HashMap<u8,(u64,u64,Option<u64>)>, history:HashMap<(u8,u64,u64),(u64,u64)>, history_order:VecDeque<(u8,u64,u64)>, pinned:HashMap<(u8,u64,u64),((u64,u64),usize)>, epoch_fallback:HashMap<(u8,u64),u64> }
fn observation_key(raw:&Value)->(u8,u64,u64) {
    (match raw["backend"].as_str() {Some("html")=>1,Some("native")=>2,_=>0},raw["connection_epoch"].as_u64().unwrap_or(0),raw["obs_seq"].as_u64().unwrap_or(0))
}
/// Retains only in-flight receipt mappings, independently of the bounded query cache.
pub struct ReceiptPin {observation_state:Arc<Mutex<RouterObsState>>,key:(u8,u64,u64)}
impl Drop for ReceiptPin {
    fn drop(&mut self) {
        let mut state=self.observation_state.lock().unwrap_or_else(|poison|poison.into_inner());
        if let Some((_,count))=state.pinned.get_mut(&self.key) {
            *count-=1;if *count==0 {state.pinned.remove(&self.key);}
        }
    }
}
pub struct DirectorPresentationRouter {
    observation_state:Arc<Mutex<RouterObsState>>,
    pub html:Arc<DirectorHtmlBridge>, native:Option<Arc<dyn NativePresentationBackend>>,
    pub ack_timeout:Duration,
}
impl DirectorPresentationRouter {
    pub fn new(html:Arc<DirectorHtmlBridge>,native:Option<Arc<dyn NativePresentationBackend>>)->Self {
        let observation_state=Arc::new(Mutex::new(RouterObsState::default()));
        let normalizer=RouterNormalizer {observation_state:observation_state.clone()};
        html.set_router_normalizer(normalizer.clone());
        if let Some(n)=&native {n.set_router_normalizer(normalizer);}
        Self {observation_state,html,native,ack_timeout:Duration::from_secs(2)}
    }
    pub fn select_backend(&self,backend:PresentationBackend) {
        let drained={
            let mut s=self.html.state.lock().unwrap();
            let mut obs=self.observation_state.lock().unwrap();
            if obs.selected_backend==backend {return;}
            obs.selected_backend=backend;obs.selection_gen+=1;s.obs_seq+=1;
            let raw=value(&s);
            s.pending.drain().map(|(_,pending)| {
            pending.gate.try_cancel();
                let (_,pin)=Self::capture_locked(&self.observation_state,&mut obs,raw.clone());
                let version=obs.pinned[&observation_key(&raw)].0;
                let ack=BridgeAck {status:ActionStatus::Unknown,reason:"bridge_reconnected".into(),observed:raw.clone(),public_version:Some(version),_pin:Some(pin)};
                (pending,ack)
            }).collect()
        };
        DirectorHtmlBridge::notify_pending(drained);
        let _=self.observation();
    }
    pub fn bind_deck(&self,id:&str) {self.html.bind_deck(id);}
    #[cfg(test)]
    pub(crate) fn normalize(&self,raw:Value)->Value {self.normalize_snapshot(raw,false,None)}
    #[cfg(test)]
    pub(crate) fn with_observation_lock(&self,f:impl FnOnce()) {
        let _obs=self.observation_state.lock().unwrap();f();
    }
    #[cfg(test)]
    pub(crate) fn assert_pin(&self,raw:&Value,version:(u64,u64),evicted:bool) {
        let obs=self.observation_state.lock().unwrap();let key=observation_key(raw);
        assert_eq!(obs.pinned[&key].0,version);assert_ne!(version.1,0);
        if evicted {assert!(!obs.history.contains_key(&key));}
    }
    #[cfg(test)]
    pub(crate) fn assert_unpinned(&self) {assert!(self.observation_state.lock().unwrap().pinned.is_empty());}
    pub fn capture_and_pin_outcome(&self,raw:Value)->(Value,ReceiptPin) {
        RouterNormalizer {observation_state:self.observation_state.clone()}.capture(raw)
    }
    fn capture_locked(shared:&Arc<Mutex<RouterObsState>>,state:&mut RouterObsState,raw:Value)->(Value,ReceiptPin) {
        let key=observation_key(&raw);
        let selected=(state.selected_backend,state.selection_gen);
        let retained=state.pinned.get(&key).map(|(version,_)|*version).or_else(||state.history.get(&key).copied());
        let mut mapped=if let Some(version)=retained {
            let mut raw=raw;raw["connection_epoch"]=json!(version.0);raw["obs_seq"]=json!(version.1);raw
        } else {Self::normalize_locked(raw,None,selected,state)};
        // An unselected backend still needs a unique exact receipt version, without
        // replacing the selected backend's live head. Never pin an S=0 fallback.
        if mapped["obs_seq"]==0 {
            state.public_obs_seq+=1;
            let epoch=*state.epoch_fallback.entry((key.0,key.1)).or_insert_with(|| {
                state.public_connection_epoch+=1;state.public_connection_epoch
            });
            mapped["connection_epoch"]=json!(epoch);mapped["obs_seq"]=json!(state.public_obs_seq);
        }
        let version=(mapped["connection_epoch"].as_u64().unwrap(),mapped["obs_seq"].as_u64().unwrap());
        state.pinned.entry(key).or_insert((version,0)).1+=1;
        mapped["_router_public_version"]=json!(version);
        (mapped,ReceiptPin {observation_state:shared.clone(),key})
    }
    fn normalize_snapshot(&self,raw:Value,_outcome:bool,captured_selection_gen:Option<u64>)->Value {
        let mut state=self.observation_state.lock().unwrap();
        let selected=(state.selected_backend,state.selection_gen);
        Self::normalize_locked(raw,captured_selection_gen,selected,&mut state)
    }
    fn normalize_locked(mut raw:Value,captured_selection_gen:Option<u64>,selected:(PresentationBackend,u64),state:&mut RouterObsState)->Value {
        if !raw.is_object() {raw=json!({});}
        let tuple=json!([raw["backend"],raw["connection_epoch"],raw["obs_seq"],raw["deck_id"],raw["bound_deck_id"],raw["page"],raw["step"],raw["total_pages"],raw["connected"],raw["state_seq"]]);
        let tag=match raw["backend"].as_str() {Some("html")=>1,Some("native")=>2,_=>0};
        let selected_tag=match selected.0 {PresentationBackend::Html=>1,PresentationBackend::Native=>2,PresentationBackend::None=>0};
        let raw_epoch=tuple[1].as_u64().unwrap_or(0);
        let raw_seq=tuple[2].as_u64().unwrap_or(0);
        let state_seq=tuple[9].as_u64();
        let key=(tag,raw_epoch,raw_seq);
        let stale=state.backend_high_water.get(&tag).map_or(false,|(epoch,seq,step)|
            raw_epoch<*epoch || (raw_epoch==*epoch && (raw_seq<*seq || state_seq.zip(*step).map_or(false,|(a,b)|a<b))));
        if stale || tag!=selected_tag || captured_selection_gen.map_or(false,|g|g!=selected.1) {
            let (epoch,seq)=state.pinned.get(&key).map(|(m,_)|*m).or_else(||state.history.get(&key).copied()).unwrap_or_else(||
                (state.epoch_fallback.get(&(tag,raw_epoch)).copied().unwrap_or(0),0));
            raw["connection_epoch"]=json!(epoch);raw["obs_seq"]=json!(seq);return raw;
        }
        if state.last.as_ref()!=Some(&tuple) {
            if state.last.as_ref().map_or(true,|old|[0,1,3,4].iter().any(|i|old[*i]!=tuple[*i])) {state.public_connection_epoch+=1;}
            state.public_obs_seq+=1; state.last=Some(tuple);
        }
        state.backend_high_water.insert(tag,(raw_epoch,raw_seq,state_seq));
        let mapped=(state.public_connection_epoch,state.public_obs_seq);
        state.epoch_fallback.entry((tag,raw_epoch)).or_insert(mapped.0);
        if let std::collections::hash_map::Entry::Vacant(entry)=state.history.entry(key) {
            entry.insert(mapped);state.history_order.push_back(key);
        }
        // Evict query-cache copies only; in-flight mappings remain in pinned.
        if state.history_order.len()>256 {if let Some(oldest)=state.history_order.pop_front() {state.history.remove(&oldest);}}
        raw["obs_seq"]=json!(state.public_obs_seq);raw["connection_epoch"]=json!(state.public_connection_epoch);raw
    }
    fn normalize_outcome(&self,result:(ActionStatus,String,ControlValue))->(ActionStatus,String,ControlValue) {
        let (status,reason,observed)=result;
        if observed==ControlValue::Null {return (status,reason,cv(self.observation()));}
        let mut raw:Value=serde_json::from_str(&observed.to_canonical_json()).expect("observation");
        if let Some(version)=raw.as_object_mut().and_then(|o|o.remove("_router_public_version")) {
            raw["connection_epoch"]=version[0].clone();raw["obs_seq"]=version[1].clone();
            return (status,reason,cv(raw));
        }
        (status,reason,cv(self.normalize_snapshot(raw,true,None)))
    }
    pub(crate) fn finalize_native(&self,outcome:NativeOutcome)->(ActionStatus,String,ControlValue) {
        let NativeOutcome {status,reason,observed,public_version,pin:_pin}=outcome;
        let observed=if let Some(version)=public_version {
            let mut raw:Value=serde_json::from_str(&observed.to_canonical_json()).expect("native observation");
            raw["_router_public_version"]=json!(version);cv(raw)
        } else {observed};
        self.normalize_outcome((status,reason,observed))
    }
    fn run(&self,action:&str,desired:&ControlValue)->(ActionStatus,String,ControlValue) {
        self.run_until(action,desired,Instant::now()+self.ack_timeout)
    }
    fn run_until(&self,action:&str,desired:&ControlValue,deadline:Instant)->(ActionStatus,String,ControlValue) {
        let backend=self.observation_state.lock().unwrap().selected_backend;
        let result=match backend {
            PresentationBackend::Html=>{let v:Value=serde_json::from_str(&desired.to_canonical_json()).unwrap();tokio::runtime::Handle::current().block_on(self.html.execute_until(action,v["page"].as_u64(),v["click"].as_u64().or_else(||v["step"].as_u64()),deadline.min(Instant::now()+self.ack_timeout).into()))}
            PresentationBackend::Native=>if let Some(n)=&self.native {
                let outcome=n.execute_until_pinned(action,desired,deadline);
                return self.finalize_native(outcome);
            } else {(ActionStatus::Failed,"native_unavailable".into(),ControlValue::Null)},
            PresentationBackend::None=>(ActionStatus::Failed,"presentation_unselected".into(),ControlValue::Null),
        };
        self.normalize_outcome(result)
    }
}
impl PresentationHook for DirectorPresentationRouter {
    fn execute_hotkey_until(&self,a:&str,d:&ControlValue,deadline:Instant)->(ActionStatus,String,ControlValue) {
        if !matches!(a,"next"|"prev") {return (ActionStatus::Failed,"forbidden_action".into(),ControlValue::Null);}
        if self.observation_state.lock().unwrap().selected_backend==PresentationBackend::Html {
            let deadline=deadline.min(Instant::now()+self.ack_timeout);
            return self.normalize_outcome(tokio::runtime::Handle::current().block_on(
                self.html.send_until(a,None,None,deadline.into(),true)));
        }
        self.run_until(a,d,deadline)
    }
    fn execute_auto_until(&self,a:&str,d:&ControlValue,deadline:Instant)->(ActionStatus,String,ControlValue) {
        if !matches!(a,"goto"|"next"|"prev") {return (ActionStatus::Failed,"forbidden_action".into(),ControlValue::Null);} self.run_until(a,d,deadline)
    }
    fn execute_manual_until(&self,a:&str,d:&ControlValue,deadline:Instant)->(ActionStatus,String,ControlValue) {
        if a=="select_backend" || (a=="bind_deck" && self.observation_state.lock().unwrap().selected_backend!=PresentationBackend::Native) {self.execute_manual(a,d)} else {self.run_until(a,d,deadline)}
    }
    fn observation(&self)->Value {
        let (backend,generation)={let obs=self.observation_state.lock().unwrap();(obs.selected_backend,obs.selection_gen)};
        let raw=match backend {
            PresentationBackend::Html=>if let Some(v)=self.html.observation_normalized(generation) {return v;} else {self.html.observation()},
            PresentationBackend::Native=>if let Some(n)=&self.native {
                n.refresh_observation();
                if let Some(v)=n.observation_normalized(generation) {return v;}
                n.observation()
            } else {json!({"backend":"native","connected":false})},
            PresentationBackend::None=>json!({"backend":null,"deck_id":null,"bound_deck_id":null,"obs_seq":0,"connection_epoch":0,"page":null,"step":null,"total_pages":null,"connected":false}),
        };
        self.normalize_snapshot(raw,false,Some(generation))
    }
    fn execute_auto(&self,a:&str,d:&ControlValue)->(ActionStatus,String,ControlValue) {if !matches!(a,"goto"|"next"|"prev") {return (ActionStatus::Failed,"forbidden_action".into(),cv(self.observation()));} self.run(a,d)}
    fn execute_manual(&self,a:&str,d:&ControlValue)->(ActionStatus,String,ControlValue) {
        let v:Value=serde_json::from_str(&d.to_canonical_json()).unwrap();
        let selected=self.observation_state.lock().unwrap().selected_backend;
        match a {"select_backend"=>match v["backend"].as_str() {Some("html")=>self.select_backend(PresentationBackend::Html),Some("native")=>self.select_backend(PresentationBackend::Native),_=>return (ActionStatus::Failed,"invalid_backend".into(),cv(self.observation()))},"bind_deck"=>match v["deck_id"].as_str() {Some(id) if !id.is_empty()=>match selected {
            PresentationBackend::Html=>self.html.bind_deck(id),
            PresentationBackend::Native=>return self.run("bind_deck",d),
            PresentationBackend::None=>return (ActionStatus::Failed,"presentation_unselected".into(),cv(self.observation())),
        },_=>return (ActionStatus::Failed,"invalid_deck_id".into(),cv(self.observation()))},_=>return self.run(a,d)}
        (ActionStatus::Completed,String::new(),cv(self.observation()))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{auth::{AuthConfig, AuthPolicy}, domain_api::DirectorApp, session_pool::{MockReceiverBackend, SessionPool}, transport::{TransportConfig, TransportServer}};
    use futures_util::{SinkExt, StreamExt};
    use hongwai_director::{FrameDistributor, SourceRegistry};
    use std::{net::SocketAddr, path::PathBuf, sync::atomic::{AtomicU64, AtomicUsize, Ordering}};
    use tokio::{io::{AsyncReadExt, AsyncWriteExt}, net::TcpStream, time::timeout};
    use tokio_tungstenite::{client_async, tungstenite::client::IntoClientRequest, WebSocketStream};

    #[tokio::test]
    async fn cancellation_holds_l1_on_drain_error_and_timeout() {
        use std::{future::Future,task::{Context,Poll}};
        struct Reset;
        impl Drop for Reset {fn drop(&mut self) {crate::transport::CANCEL_CHECK.with(|c|*c.borrow_mut()=None);}}
        for mode in ["drain","error","timeout","committed_timeout"] {
            let html=Arc::new(DirectorHtmlBridge::default());
            let router=DirectorPresentationRouter::new(html.clone(),None);
            router.select_backend(PresentationBackend::Html);
            let (tx,mut commands)=mpsc::channel(1);
            if mode=="error" {tx.try_send(Message::text("occupied").into()).unwrap();}
            {let mut s=html.state.lock().unwrap();s.outbound=Some(tx);s.deck_id=Some("demo".into());s.bound_deck_id=Some("demo".into());}
            let calls=Arc::new(AtomicUsize::new(0));
            let weak=Arc::downgrade(&html);let count=calls.clone();
            crate::transport::CANCEL_CHECK.with(|c|*c.borrow_mut()=Some(Box::new(move || {
                assert!(weak.upgrade().unwrap().state.try_lock().is_err(),"cancellation must hold L1");
                count.fetch_add(1,Ordering::SeqCst);
            })));
            let _reset=Reset;
            let mut action=Box::pin(html.execute("next",None,None,Duration::from_millis(20)));
            if mode!="error" {
                let waker=futures_util::task::noop_waker();let mut cx=Context::from_waker(&waker);
                assert!(matches!(action.as_mut().poll(&mut cx),Poll::Pending));
                let out=commands.recv().await.unwrap();
                if mode=="committed_timeout" {assert!(out.gate.as_ref().unwrap().try_commit(None));}
                if mode=="drain" {let drained={let mut s=html.state.lock().unwrap();html.drain_pending(&mut s,"bridge_reconnected")};DirectorHtmlBridge::notify_pending(drained);}
            }
            let result=action.await;
            assert_eq!(result.0,if mode=="error" {ActionStatus::Failed} else {ActionStatus::Unknown});
            assert!(calls.load(Ordering::SeqCst)>0,"{mode}");
            assert!(html.state.lock().unwrap().pending.is_empty());router.assert_unpinned();
        }
    }
    #[tokio::test]
    async fn cancelled_command_never_writes_to_socket_and_try_send_runs_unlocked() {
        use std::{future::Future, task::{Context, Poll, Wake, Waker}};
        struct CheckUnlocked { html:Arc<DirectorHtmlBridge>, calls:AtomicUsize }
        impl Wake for CheckUnlocked {
            fn wake(self:Arc<Self>) {self.wake_by_ref();}
            fn wake_by_ref(self:&Arc<Self>) {
                assert!(self.html.state.try_lock().is_ok(),"try_send holds L1");
                assert!(self.html.router_normalizer.get().unwrap().observation_state.try_lock().is_ok(),"try_send holds L2");
                self.calls.fetch_add(1,Ordering::SeqCst);
            }
        }
        let html=Arc::new(DirectorHtmlBridge::default());
        let router=DirectorPresentationRouter::new(html.clone(),None);
        router.select_backend(PresentationBackend::Html);
        let (tx,mut commands)=mpsc::channel(2);
        {let mut s=html.state.lock().unwrap();s.outbound=Some(tx);s.deck_id=Some("demo".into());s.bound_deck_id=Some("demo".into());}
        let check=Arc::new(CheckUnlocked {html:html.clone(),calls:AtomicUsize::new(0)});
        let waker=Waker::from(check.clone());let mut cx=Context::from_waker(&waker);
        assert!(matches!(Box::pin(commands.recv()).as_mut().poll(&mut cx),Poll::Pending));
        let mut action=Box::pin(html.execute("next",None,None,Duration::from_secs(2)));
        assert!(matches!(action.as_mut().poll(&mut cx),Poll::Pending));
        assert!(check.calls.load(Ordering::SeqCst)>0,"dispatch must wake the registered receiver");
        let flag=html.state.lock().unwrap().pending.values().next().unwrap().gate.clone();
        let drained={let mut s=html.state.lock().unwrap();let drained=html.drain_pending(&mut s,"bridge_reconnected");assert!(flag.is_cancelled());drained};
        DirectorHtmlBridge::notify_pending(drained);
        assert_eq!(action.await.1,"bridge_reconnected");
        assert!(html.state.lock().unwrap().pending.is_empty());
        let (server,client)=tokio::io::duplex(4096);
        let mut writer=WebSocketStream::from_raw_socket(server,tokio_tungstenite::tungstenite::protocol::Role::Server,None).await;
        let mut reader=WebSocketStream::from_raw_socket(client,tokio_tungstenite::tungstenite::protocol::Role::Client,None).await;
        let tx=html.state.lock().unwrap().outbound.take().unwrap();
        tx.try_send(Message::text("live marker").into()).unwrap();drop(tx);
        crate::transport::write_bridge(&mut writer,&mut commands,&TransportConfig::default()).await;
        assert_eq!(reader.next().await.unwrap().unwrap().into_text().unwrap(),"live marker");
        assert!(timeout(Duration::from_millis(20),reader.next()).await.is_err());
        router.assert_unpinned();
    }

    #[tokio::test(flavor="multi_thread",worker_threads=4)]
    async fn ack_and_wake_pin_under_l1_with_concurrent_selection_and_observations() {
        use std::sync::{Barrier,atomic::AtomicBool};
        for wake in [false,true] {
            let html=Arc::new(DirectorHtmlBridge::default());
            let router=Arc::new(DirectorPresentationRouter::new(html.clone(),None));router.select_backend(PresentationBackend::Html);
            let (outbound,mut commands)=mpsc::channel(16);let (input,inbound)=mpsc::channel(16);
            let connection={let html=html.clone();tokio::spawn(async move {html.on_connected(BridgeConnection {outbound,inbound}).await})};
            input.send(Message::text(json!({"type":"hello","deck_id":"demo","page":1,"state_seq":1}).to_string())).await.unwrap();
            wait_state(&html,|v|v["page"]==1).await;html.bind_deck("demo");
            let mut action=Box::pin(html.execute("next",None,None,Duration::from_secs(5)));
            let cmd=tokio::select! {_=&mut action=>panic!("premature receipt"),cmd=commands.recv()=>serde_json::from_str::<Value>(&cmd.unwrap().message.into_text().unwrap()).unwrap()};
            let barrier=Arc::new(Barrier::new(2));
            let sender={let html=html.clone();let barrier=barrier.clone();std::thread::spawn(move || {
                barrier.wait();
                if wake {html.bind_deck("second");} else {
                    input.blocking_send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":true,"deck_id":"demo","page":2,"state_seq":2}).to_string())).unwrap();
                }
                input
            })};
            router.with_observation_lock(|| {
                barrier.wait();let deadline=Instant::now()+Duration::from_secs(3);
                while html.state.try_lock().is_ok() {assert!(Instant::now()<deadline);std::thread::yield_now();}
                assert!(html.state.try_lock().is_err(),"receipt must retain L1 while waiting for L2");
            });
            let input=sender.join().unwrap();
            let deadline=Instant::now()+Duration::from_secs(3);
            let (key,exact)=loop {
                let obs=router.observation_state.lock().unwrap();
                if let Some((key,(version,_)))=obs.pinned.iter().next() {break (*key,*version);}
                drop(obs);assert!(Instant::now()<deadline);tokio::task::yield_now().await;
            };
            assert_ne!(exact.1,0);
            let done=Arc::new(AtomicBool::new(false));let start=Arc::new(Barrier::new(3));
            let observers:Vec<_>=(0..2).map(|_| {let router=router.clone();let done=done.clone();let start=start.clone();std::thread::spawn(move || {
                start.wait();while !done.load(Ordering::Acquire) {router.observation();}
            })}).collect();start.wait();
            for seq in 3..303 {
                input.send(Message::text(json!({"type":"status","deck_id":"demo","page":seq,"state_seq":seq}).to_string())).await.unwrap();
                wait_state(&html,|v|v["state_seq"]==seq).await;router.observation();
            }
            assert!(!router.observation_state.lock().unwrap().history.contains_key(&key));
            let selection={let router=router.clone();std::thread::spawn(move || {for _ in 0..300 {router.select_backend(PresentationBackend::Native);router.select_backend(PresentationBackend::Html);}})};
            // Exercise early-failure snapshots while selection and queries contend.
            for _ in 0..30 {
                let result=router.normalize_outcome(html.execute_until("next",None,None,tokio::time::Instant::now()).await);
                let receipt:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
                assert_ne!(receipt["obs_seq"],0);assert_ne!(receipt["connection_epoch"],0);
            }
            selection.join().unwrap();done.store(true,Ordering::Release);for observer in observers {observer.join().unwrap();}
            let result=router.normalize_outcome(action.await);let receipt:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
            assert_eq!(result.0,if wake {ActionStatus::Unknown} else {ActionStatus::Completed});
            assert_eq!(receipt["page"],if wake {1} else {2});assert_eq!(receipt["connection_epoch"],exact.0);assert_eq!(receipt["obs_seq"],exact.1);
            router.assert_unpinned();drop(input);connection.await.unwrap();
        }
    }
    #[tokio::test]
    async fn html_deadline_is_attached_and_expired_calls_never_enqueue() {
        let bridge=DirectorHtmlBridge::default();let (tx,mut rx)=mpsc::channel(2);
        {let mut s=bridge.state.lock().unwrap();s.outbound=Some(tx);s.deck_id=Some("demo".into());s.bound_deck_id=Some("demo".into());}
        let expired=bridge.execute_until("goto",Some(9),None,tokio::time::Instant::now()-Duration::from_millis(1)).await;
        assert_eq!(expired.1,"ack_timeout");assert!(rx.try_recv().is_err());
        let deadline=tokio::time::Instant::now()+Duration::from_millis(30);
        let (result,out)=tokio::join!(bridge.execute_until("next",None,None,deadline),rx.recv());
        assert_eq!(result.1,"ack_timeout");let out=out.unwrap();assert_eq!(out.deadline,Some(deadline));assert!(out.gate.as_ref().unwrap().is_cancelled());
        let command:Value=serde_json::from_str(&out.message.into_text().unwrap()).unwrap();assert!(command["expires_in_ms"].as_u64().unwrap()<=30);
        assert!(bridge.state.lock().unwrap().pending.is_empty());
    }
    #[tokio::test]
    async fn wake_disconnect_and_backend_switch_preserve_pinned_version_past_fifo_eviction() {
        for mode in ["disconnect","switch","bind","reconnect"] {
            let html=Arc::new(DirectorHtmlBridge::default());
            let router=DirectorPresentationRouter::new(html.clone(),None);
            router.select_backend(PresentationBackend::Html);
            let (outbound,mut commands)=mpsc::channel(16);
            {let mut s=html.state.lock().unwrap();s.outbound=Some(outbound);s.deck_id=Some("demo".into());s.bound_deck_id=Some("demo".into());s.connection_epoch=1;s.obs_seq+=1;}
            router.observation();
            let mut action=Box::pin(html.execute("next",None,None,Duration::from_secs(5)));
            let out=tokio::select! {_=&mut action=>panic!("premature receipt"),cmd=commands.recv()=>cmd.unwrap()};
            let mut connection=None;
            match mode {
                "disconnect"=>drop(Disconnect {bridge:&html,epoch:0}),
                "switch"=>router.select_backend(PresentationBackend::Native),
                "bind"=>html.bind_deck("second"),
                _=>{
                    let (outbound,_)=mpsc::channel(16);let (input,inbound)=mpsc::channel(16);
                    let task={let html=html.clone();tokio::spawn(async move {html.on_connected(BridgeConnection {outbound,inbound}).await})};
                    while !html.state.lock().unwrap().pending.is_empty() {tokio::task::yield_now().await;}
                    connection=Some((input,task));
                }
            }
            assert!(out.gate.as_ref().unwrap().is_cancelled(),"{mode} must fence dispatch");
            let (key,exact)={let state=router.observation_state.lock().unwrap();assert_eq!(state.pinned.len(),1);let (key,(version,count))=state.pinned.iter().next().unwrap();assert_eq!(*count,1);(*key,*version)};
            assert_ne!(exact.1,0,"{mode}");
            let tag=if mode=="switch" {"native"} else {"html"};
            for seq in 100..400 {router.normalize(json!({"backend":tag,"connection_epoch":10,"obs_seq":seq,"page":9}));}
            let live={let state=router.observation_state.lock().unwrap();assert!(!state.history.contains_key(&key));(state.public_connection_epoch,state.public_obs_seq,state.last.clone())};
            let result=router.normalize_outcome(action.await);
            let receipt:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
            assert_eq!(result.0,ActionStatus::Unknown);assert_eq!(receipt["connection_epoch"],exact.0,"{mode}");assert_eq!(receipt["obs_seq"],exact.1,"{mode}");
            {let state=router.observation_state.lock().unwrap();assert_eq!((state.public_connection_epoch,state.public_obs_seq,state.last.clone()),live);assert!(state.pinned.is_empty());}
            if let Some((input,task))=connection {drop(input);task.await.unwrap();}
        }
    }
    #[tokio::test]
    async fn native_outcome_preserves_pinned_version_past_fifo_eviction() {
        use crate::com_worker::{ComWorkerClient,ComWorkerConfig};
        let native=Arc::new(ComWorkerClient::new(ComWorkerConfig {mode:"mock".into(),..Default::default()}));
        let router=DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),Some(native.clone()));
        router.select_backend(PresentationBackend::Native);
        assert_eq!(native.execute_until_pinned("bind_deck",&cv(json!({"deck_id":"demo"})),Instant::now()+Duration::from_secs(2)).status,ActionStatus::Completed);
        let outcome=native.execute_until_pinned("goto",&cv(json!({"page":3})),Instant::now()+Duration::from_secs(2));
        assert_eq!(outcome.status,ActionStatus::Completed);
        let exact=outcome.public_version.unwrap();assert_ne!(exact.1,0);
        let key=observation_key(&native.observation());
        for seq in 100..400 {router.normalize(json!({"backend":"native","connection_epoch":10,"obs_seq":seq,"page":9}));}
        let live={let state=router.observation_state.lock().unwrap();assert!(!state.history.contains_key(&key));assert_eq!(state.pinned[&key].0,exact);(state.public_connection_epoch,state.public_obs_seq,state.last.clone())};
        let result=router.finalize_native(outcome);
        let receipt:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
        assert_eq!(receipt["page"],3);assert_eq!(receipt["connection_epoch"],exact.0);assert_eq!(receipt["obs_seq"],exact.1);
        assert!(receipt.get("_router_public_version").is_none());
        let state=router.observation_state.lock().unwrap();assert_eq!((state.public_connection_epoch,state.public_obs_seq,state.last.clone()),live);assert!(state.pinned.is_empty());
    }
    #[test]
    fn delayed_receipt_preserves_exact_mapping_past_fifo_eviction() {
        let router=DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),None);
        router.select_backend(PresentationBackend::Html);
        let raw=json!({"backend":"html","connection_epoch":1,"obs_seq":3,"page":2});
        let (mapped,pin)=router.capture_and_pin_outcome(raw.clone());
        let (_,second_pin)=router.capture_and_pin_outcome(raw.clone());
        drop(second_pin);
        assert_eq!(router.observation_state.lock().unwrap().pinned[&(1,1,3)].1,1);
        for seq in 4..=303 {router.normalize(json!({"backend":"html","connection_epoch":1,"obs_seq":seq,"page":9}));}
        {
            let state=router.observation_state.lock().unwrap();
            assert_eq!(state.history_order.len(),256);assert_eq!(state.history.len(),256);
            assert!(!state.history.contains_key(&(1,1,3)));
        }
        assert_eq!(router.normalize_snapshot(raw,true,None)["obs_seq"],mapped["obs_seq"]);
        let result=router.normalize_outcome((ActionStatus::Completed,String::new(),cv(mapped.clone())));
        let receipt:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
        assert_eq!(receipt["connection_epoch"],mapped["connection_epoch"]);
        assert_eq!(receipt["obs_seq"],mapped["obs_seq"]);assert_ne!(receipt["obs_seq"],0);
        assert_eq!(router.observation_state.lock().unwrap().backend_high_water[&1].1,303);
        assert_eq!(router.observation_state.lock().unwrap().last.as_ref().unwrap()[2],303);
        drop(pin);assert!(router.observation_state.lock().unwrap().pinned.is_empty());
        // Unwinding must release a receipt just as normal completion does.
        let (_, panic_pin)=router.capture_and_pin_outcome(json!({"backend":"html","connection_epoch":1,"obs_seq":304}));
        let _=std::panic::catch_unwind(move || {
            let _pin=panic_pin;
            panic!("receipt cancelled by panic");
        });
        assert!(router.observation_state.lock().unwrap().pinned.is_empty());
    }
    #[tokio::test]
    async fn delayed_bridge_ack_preserves_exact_mapping_past_fifo_eviction() {
        let html=Arc::new(DirectorHtmlBridge::default());
        let router=DirectorPresentationRouter::new(html.clone(),None);
        router.select_backend(PresentationBackend::Html);
        let (outbound,mut commands)=mpsc::channel(16);let (input,inbound)=mpsc::channel(16);
        let task={let html=html.clone();tokio::spawn(async move {html.on_connected(BridgeConnection {outbound,inbound}).await})};
        input.send(Message::text(json!({"type":"hello","deck_id":"demo","page":1,"state_seq":1}).to_string())).await.unwrap();
        wait_state(&html,|v|v["page"]==1).await;html.bind_deck("demo");router.observation();
        // Poll only until the command is sent, then deliberately stop polling the
        // receipt future until all 300 later frames have been processed and queried.
        let action=html.execute("next",None,None,Duration::from_secs(2));tokio::pin!(action);
        let cmd=tokio::select! {
            result=&mut action=>panic!("premature receipt: {:?}",result.1),
            cmd=commands.recv()=>serde_json::from_str::<Value>(&cmd.unwrap().message.into_text().unwrap()).unwrap(),
        };
        input.send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":true,"deck_id":"demo","page":2,"state_seq":2}).to_string())).await.unwrap();
        wait_state(&html,|v|v["page"]==2).await;
        let raw=html.observation();let key=observation_key(&raw);
        let exact=router.observation_state.lock().unwrap().pinned[&key].0;
        for seq in 3..=302 {
            input.send(Message::text(json!({"type":"status","deck_id":"demo","page":seq,"state_seq":seq}).to_string())).await.unwrap();
            wait_state(&html,|v|v["state_seq"]==seq).await;router.observation();
        }
        let live=router.observation();
        assert!(!router.observation_state.lock().unwrap().history.contains_key(&key));
        assert_eq!(router.normalize_snapshot(raw,true,None)["obs_seq"],exact.1);
        let result=router.normalize_outcome(action.await);
        let receipt:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
        assert_eq!(result.0,ActionStatus::Completed);assert_eq!(receipt["page"],2);
        assert_eq!(receipt["connection_epoch"],exact.0);assert_eq!(receipt["obs_seq"],exact.1);
        assert!(receipt.get("_router_public_version").is_none());
        assert_eq!(router.observation(),live);assert!(router.observation_state.lock().unwrap().pinned.is_empty());
        // Dropping an unpolled waiter also drops its queued ACK and RAII pin.
        let mut cancelled=Box::pin(html.execute("next",None,None,Duration::from_secs(2)));
        let cmd=tokio::select! {
            _=&mut cancelled=>panic!("premature cancelled receipt"),
            cmd=commands.recv()=>serde_json::from_str::<Value>(&cmd.unwrap().message.into_text().unwrap()).unwrap(),
        };
        input.send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":true,"deck_id":"demo","page":303,"state_seq":303}).to_string())).await.unwrap();
        wait_state(&html,|v|v["page"]==303).await;
        assert_eq!(router.observation_state.lock().unwrap().pinned.len(),1);
        drop(cancelled);assert!(router.observation_state.lock().unwrap().pinned.is_empty());
        drop(input);task.await.unwrap();
    }
    #[test]
    fn same_epoch_historical_ack_keeps_exact_mapping() {
        let router=DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),None);
        router.select_backend(PresentationBackend::Html);
        let old=json!({"backend":"html","connection_epoch":1,"obs_seq":3,"page":2});
        let mapped=router.normalize(old.clone());
        let live=router.normalize(json!({"backend":"html","connection_epoch":1,"obs_seq":5,"page":9}));
        assert_eq!(live["connection_epoch"],mapped["connection_epoch"]);
        assert_eq!(live["obs_seq"].as_u64().unwrap(),mapped["obs_seq"].as_u64().unwrap()+1);
        let receipt=router.normalize_snapshot(old,true,None);
        assert_eq!(receipt["obs_seq"],mapped["obs_seq"]);
        assert!(receipt["obs_seq"].as_u64().unwrap()<live["obs_seq"].as_u64().unwrap());
        assert_eq!(receipt["connection_epoch"],mapped["connection_epoch"]);
        let state=router.observation_state.lock().unwrap();
        assert_eq!(state.last.as_ref().unwrap()[5],9);
        assert_eq!(state.public_obs_seq,live["obs_seq"].as_u64().unwrap());
    }
    #[test]
    fn selection_generation_rejects_html_native_html_paused_query() {
        let html=Arc::new(DirectorHtmlBridge::default());
        let router=DirectorPresentationRouter::new(html.clone(),None);
        router.select_backend(PresentationBackend::Html);
        {let mut s=html.state.lock().unwrap();s.connection_epoch=1;s.obs_seq=3;s.page=Some(2);}
        let gen=router.observation_state.lock().unwrap().selection_gen;
        let old=html.observation();let mapped=router.observation();
        {let mut s=html.state.lock().unwrap();s.obs_seq=5;s.page=Some(9);}
        router.observation();
        router.select_backend(PresentationBackend::Native);
        router.select_backend(PresentationBackend::Html);
        let live=router.observation();
        assert_eq!(router.observation_state.lock().unwrap().selection_gen,gen+2);
        let stale=router.normalize_snapshot(old,false,Some(gen));
        assert_eq!(stale["obs_seq"],mapped["obs_seq"]);
        assert_eq!(stale["connection_epoch"],mapped["connection_epoch"]);
        assert_eq!(router.observation(),live);
        let state=router.observation_state.lock().unwrap();
        assert_eq!(state.last.as_ref().unwrap()[5],9);
        assert_eq!(state.public_obs_seq,live["obs_seq"].as_u64().unwrap());
        assert_eq!(state.public_connection_epoch,live["connection_epoch"].as_u64().unwrap());
        assert_eq!(state.backend_high_water[&1].1,html.observation()["obs_seq"].as_u64().unwrap());
    }
    #[test]
    fn reconnect_ack_and_out_of_order_queries_preserve_live_head() {
        let router=DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),None);
        router.select_backend(PresentationBackend::Html);
        let snapshot=|epoch,page,seq|json!({"backend":"html","connection_epoch":epoch,"page":page,"obs_seq":seq,"state_seq":seq});
        let old=snapshot(1,2,3);let mapped=router.normalize(old.clone());
        let live=router.normalize(snapshot(2,9,5));
        let receipt=router.normalize_outcome((ActionStatus::Completed,String::new(),cv(old.clone())));
        let receipt:Value=serde_json::from_str(&receipt.2.to_canonical_json()).unwrap();
        assert_eq!(receipt["page"],2);assert_eq!(receipt["connection_epoch"],mapped["connection_epoch"]);assert_eq!(receipt["obs_seq"],mapped["obs_seq"]);
        for older in [old,snapshot(2,2,3)] {router.normalize(older);assert_eq!(router.normalize(snapshot(2,9,5)),live);}
        let state=router.observation_state.lock().unwrap();
        assert_eq!(state.public_obs_seq,live["obs_seq"].as_u64().unwrap());assert_eq!(state.public_connection_epoch,live["connection_epoch"].as_u64().unwrap());
        assert_eq!(state.last.as_ref().unwrap()[5],9);
    }
    #[test]
    fn historical_ack_does_not_replace_live_page_nine() {
        let html=Arc::new(DirectorHtmlBridge::default());
        let router=DirectorPresentationRouter::new(html.clone(),None);router.select_backend(PresentationBackend::Html);
        let (ack,_pin)={let mut s=html.state.lock().unwrap();update(&mut s,&json!({"deck_id":"demo","page":2,"state_seq":2}));router.capture_and_pin_outcome(value(&s))};
        {let mut s=html.state.lock().unwrap();update(&mut s,&json!({"deck_id":"demo","page":9,"state_seq":9}));}
        let live=router.observation();
        let result=router.normalize_outcome((ActionStatus::Completed,String::new(),cv(ack)));
        let receipt:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
        assert_eq!(receipt["page"],2);assert!(receipt["obs_seq"].as_u64()<=live["obs_seq"].as_u64());
        assert_eq!(router.observation(),live);
        router.select_backend(PresentationBackend::None);let switched=router.observation();
        router.normalize_outcome(result);assert_eq!(router.observation(),switched);
    }
    #[tokio::test]
    async fn strict_ack_evidence_and_snapshot_isolation() {
        let bridge=Arc::new(DirectorHtmlBridge::default());
        let (outbound,mut commands)=mpsc::channel(16);
        let (input,inbound)=mpsc::channel(16);
        let task={let bridge=bridge.clone();tokio::spawn(async move {bridge.on_connected(BridgeConnection {outbound,inbound}).await})};
        input.send(Message::text(json!({"type":"hello","deck_id":"demo","page":1,"state_seq":5}).to_string())).await.unwrap();
        wait_state(&bridge,|v|v["page"]==1).await;
        bridge.bind_deck("demo");
        for (evidence,reason) in [
            (json!({"deck_id":"demo","page":2}),"invalid_ack_evidence"),
            (json!({"deck_id":"other","page":2,"state_seq":6}),"deck_mismatch"),
            (json!({"deck_id":"demo","page":2,"state_seq":4}),"invalid_ack_evidence"),
            (json!({"deck_id":"demo","state_seq":6}),"invalid_ack_evidence"),
            (json!({"deck_id":"demo","page":0,"state_seq":6}),"invalid_ack_evidence"),
            (json!({"page":2,"state_seq":6}),"deck_mismatch"),
        ] {
            let action={let bridge=bridge.clone();tokio::spawn(async move {bridge.execute("next",None,None,Duration::from_secs(1)).await})};
            let cmd:Value=serde_json::from_str(&commands.recv().await.unwrap().message.into_text().unwrap()).unwrap();
            let mut ack=evidence;ack["type"]=json!("ack");ack["action_id"]=cmd["action_id"].clone();ack["ok"]=json!(true);
            input.send(Message::text(ack.to_string())).await.unwrap();
            let result=action.await.unwrap();assert_eq!(result.0,ActionStatus::Failed);assert_eq!(result.1,reason);
            assert_eq!(bridge.observation()["page"],1);
        }
        let action={let bridge=bridge.clone();tokio::spawn(async move {bridge.execute("next",None,None,Duration::from_secs(1)).await})};
        let cmd:Value=serde_json::from_str(&commands.recv().await.unwrap().message.into_text().unwrap()).unwrap();
        // Both messages are queued without yielding; ACK delivery must retain page 2.
        input.try_send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":true,"deck_id":"demo","page":2,"state_seq":5}).to_string())).unwrap();
        input.try_send(Message::text(json!({"type":"status","deck_id":"demo","page":9,"state_seq":7}).to_string())).unwrap();
        wait_state(&bridge,|v|v["page"]==9).await;
        let result=action.await.unwrap();assert_eq!(result.0,ActionStatus::Completed);
        assert_eq!(serde_json::from_str::<Value>(&result.2.to_canonical_json()).unwrap()["page"],2);
        // A newer status while an action is pending also raises the ACK floor.
        let action={let bridge=bridge.clone();tokio::spawn(async move {bridge.execute("next",None,None,Duration::from_secs(1)).await})};
        let cmd:Value=serde_json::from_str(&commands.recv().await.unwrap().message.into_text().unwrap()).unwrap();
        input.send(Message::text(json!({"type":"status","deck_id":"demo","page":10,"state_seq":9}).to_string())).await.unwrap();
        input.send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":true,"deck_id":"demo","page":8,"state_seq":8}).to_string())).await.unwrap();
        let result=action.await.unwrap();assert_eq!(result.0,ActionStatus::Failed);assert_eq!(result.1,"invalid_ack_evidence");
        assert_eq!(bridge.observation()["page"],10);
        let action={let bridge=bridge.clone();tokio::spawn(async move {bridge.execute("next",None,None,Duration::from_secs(1)).await})};
        let cmd:Value=serde_json::from_str(&commands.recv().await.unwrap().message.into_text().unwrap()).unwrap();
        input.send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":false,"reason":"","deck_id":"demo","page":11,"state_seq":10}).to_string())).await.unwrap();
        assert_eq!(action.await.unwrap().0,ActionStatus::Failed);
        drop(input);task.await.unwrap();
    }
    #[test]
    fn router_counters_follow_backend_and_deck_identity() {
        let html=Arc::new(DirectorHtmlBridge::default());
        let router=DirectorPresentationRouter::new(html.clone(),Some(Arc::new(NativeSpy::default())));
        let mut previous=router.observation();
        for backend in [PresentationBackend::Html,PresentationBackend::Native,PresentationBackend::None,PresentationBackend::Html] {
            router.select_backend(backend);let next=router.observation();
            assert!(next["obs_seq"].as_u64()>previous["obs_seq"].as_u64());
            assert!(next["connection_epoch"].as_u64()>previous["connection_epoch"].as_u64());previous=next;
        }
        for deck in ["one","two"] {
            {let mut s=html.state.lock().unwrap();s.deck_id=Some(deck.into());s.obs_seq+=1;}
            let next=router.observation();assert!(next["connection_epoch"].as_u64()>previous["connection_epoch"].as_u64());previous=next;
            let result=router.execute_manual("bind_deck",&cv(json!({"deck_id":deck})));
            let next:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
            assert_eq!(next,router.observation());assert!(next["obs_seq"].as_u64()>previous["obs_seq"].as_u64());
            assert!(next["connection_epoch"].as_u64()>previous["connection_epoch"].as_u64());previous=next;
        }
        assert_eq!(previous,router.observation());
    }
    struct StateDir(PathBuf);
    impl StateDir {
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let path = std::env::temp_dir().join(format!("director-d1-presentation-{}-{}",std::process::id(),NEXT.fetch_add(1,Ordering::Relaxed)));
            std::fs::create_dir(&path).unwrap(); Self(path)
        }
    }
    impl Drop for StateDir { fn drop(&mut self) { let _=std::fs::remove_dir_all(&self.0); } }
    #[derive(Default)]
    struct NativeSpy(AtomicUsize);
    impl NativePresentationBackend for NativeSpy {
        fn observation(&self)->Value { json!({"backend":"native"}) }
        fn execute(&self,_:&str,_:&ControlValue)->(ActionStatus,String,ControlValue) {
            self.0.fetch_add(1,Ordering::SeqCst);
            (ActionStatus::Completed,String::new(),ControlValue::Null)
        }
    }
    #[test]
    fn manual_bind_uses_selected_backend() {
        let native=Arc::new(NativeSpy::default());
        let router=DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),Some(native.clone()));
        let desired=cv(json!({"deck_id":"demo"}));
        assert_eq!(router.execute_manual("bind_deck",&desired).1,"presentation_unselected");
        router.select_backend(PresentationBackend::Native);
        assert_eq!(router.execute_manual("bind_deck",&desired).0,ActionStatus::Completed);
        assert_eq!(native.0.load(Ordering::SeqCst),1);
        assert_eq!(router.html.observation()["bound_deck_id"],Value::Null);
    }
    async fn request(addr:SocketAddr,method:&str,path:&str,headers:&str,body:Value)->(u16,String,Value) {
        timeout(Duration::from_secs(3),async {
            let mut stream=TcpStream::connect(addr).await.unwrap();
            let body=body.to_string();
            stream.write_all(format!("{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:35890\r\n{headers}Content-Type: application/json\r\nContent-Length: {}\r\n\r\n{body}",body.len()).as_bytes()).await.unwrap();
            let mut bytes=Vec::new(); stream.read_to_end(&mut bytes).await.unwrap();
            let response=String::from_utf8(bytes).unwrap();
            let (head,body)=response.split_once("\r\n\r\n").unwrap();
            (head.split_whitespace().nth(1).unwrap().parse().unwrap(),head.into(),if body.is_empty() {Value::Null} else {serde_json::from_str(body).unwrap()})
        }).await.expect("bounded control HTTP exchange")
    }
    async fn api(addr:SocketAddr,method:&str,path:&str,cookie:&str,body:Value)->Value {
        let (status,_,body)=request(addr,method,path,&format!("Origin: http://127.0.0.1:35890\r\nCookie: {cookie}\r\n"),body).await;
        assert_eq!(status,200,"{method} {path}: {body}"); body
    }
    async fn ws(addr:SocketAddr)->WebSocketStream<TcpStream> {
        let mut req="ws://127.0.0.1:35890/ws/ppt_bridge".into_client_request().unwrap();
        req.headers_mut().insert("Origin","http://localhost:35891".parse().unwrap());
        timeout(Duration::from_secs(2),client_async(req,TcpStream::connect(addr).await.unwrap())).await.unwrap().unwrap().0
    }
    async fn next(ws:&mut WebSocketStream<TcpStream>)->Message {
        timeout(Duration::from_secs(2),ws.next()).await.expect("bounded bridge receive").unwrap().unwrap()
    }
    async fn wait_state(bridge:&DirectorHtmlBridge, predicate:impl Fn(&Value)->bool) {
        timeout(Duration::from_secs(2),async {
            while !predicate(&bridge.observation()) { tokio::time::sleep(Duration::from_millis(1)).await; }
        }).await.expect("bridge state observed");
    }

    #[tokio::test(flavor="multi_thread",worker_threads=2)]
    async fn d1_loopback_origin_auth_ack_timeout_health_and_no_native_fallback() {
        let dir=StateDir::new();
        let html=Arc::new(DirectorHtmlBridge::default());
        let native=Arc::new(NativeSpy::default());
        let mut router=DirectorPresentationRouter::new(html.clone(),Some(native.clone()));
        router.ack_timeout=Duration::from_millis(80);
        let pool=Arc::new(SessionPool::new(Arc::new(SourceRegistry::default()),Arc::new(FrameDistributor::new()),Arc::new(MockReceiverBackend::default()),None));
        let policy=Arc::new(AuthPolicy::new(AuthConfig {
            operator_token:"o".repeat(32),supervisor_token:"s".repeat(32),recognition_token:"r".repeat(32),bridge_token:"b".repeat(32),
            allowed_hosts:["127.0.0.1:35890".into()].into(),
            allowed_console_origins:["http://127.0.0.1:35890".into(),"http://localhost:35890".into()].into(),
            allowed_bridge_origins:["http://localhost:35891".into(),"http://127.0.0.1:35891".into()].into(),..Default::default()
        }).unwrap());
        let app=Arc::new(DirectorApp::open(&dir.0,pool,Arc::new(||Ok(vec![])),Arc::new(router),policy.clone()).unwrap());
        // Exercise the production Host/Origin allowlists over test-owned sockets.
        // Never connect to, or compete with, a running director.
        let mut config=TransportConfig::default();
        assert_eq!(config.bind_addr.port(),35890);
        config.bind_addr.set_port(0);
        let mut server=TransportServer::start(config,policy,app,html.clone()).await.unwrap();
        let addr=server.addr;
        assert!(addr.ip().is_loopback() && addr.port()!=0);
        let (status,headers,_)=request(addr,"POST","/auth/session","Origin: http://127.0.0.1:35890\r\n",json!({"token":"o".repeat(32)})).await;
        assert_eq!(status,204);
        let cookie=headers.lines().find_map(|line|line.strip_prefix("set-cookie: ")).unwrap().split(';').next().unwrap().to_owned();
        assert_eq!(api(addr,"GET","/health",&cookie,json!({})).await["ok"],true);
        for origin in ["http://localhost:35891","http://127.0.0.1:35891"] {
            for (method,path) in [("GET","/health"),("POST","/api/presentation/goto")] {
                assert_eq!(request(addr,method,path,&format!("Origin: {origin}\r\nCookie: {cookie}\r\n"),json!({"page":3,"click":1})).await.0,403);
            }
        }
        let mut rejected=ws(addr).await;
        rejected.send(Message::text(json!({"type":"auth","token":"o".repeat(32)}).to_string())).await.unwrap();
        match next(&mut rejected).await {Message::Close(Some(frame))=>assert_eq!(u16::from(frame.code),4401),other=>panic!("expected 4401, got {other:?}")}
        assert_eq!(html.observation()["connected"],false);
        let mut socket=ws(addr).await;
        socket.send(Message::text(json!({"type":"auth","token":"b".repeat(32)}).to_string())).await.unwrap();
        assert_eq!(serde_json::from_str::<Value>(&next(&mut socket).await.into_text().unwrap()).unwrap(),json!({"type":"auth_ok"}));
        socket.send(Message::text(json!({"type":"hello","deck_id":"demo","page":1,"step":0,"state_seq":1}).to_string())).await.unwrap();
        wait_state(&html,|v|v["page"]==1).await;
        assert_eq!(api(addr,"POST","/api/presentation/target",&cookie,json!({"backend":"html"})).await["status"],"completed");
        assert_eq!(api(addr,"POST","/api/presentation/bind_deck",&cookie,json!({"deck_id":"demo"})).await["status"],"completed");
        assert_eq!(request(addr,"POST","/api/presentation/goto",&format!("Cookie: {cookie}\r\nOrigin: http://localhost:35890\r\n"),json!({"page":3,"step":2,"click":1})).await.0,400);
        let step_action=api(addr,"POST","/api/presentation/goto",&cookie,json!({"page":3,"step":2}));
        let step_ack=async {
            let cmd:Value=serde_json::from_str(&next(&mut socket).await.into_text().unwrap()).unwrap();
            assert_eq!(cmd["click"],2);
            socket.send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":true,"deck_id":"demo","page":3,"step":2,"state_seq":1}).to_string())).await.unwrap();
        };
        let (step_result,())=tokio::join!(step_action,step_ack);assert_eq!(step_result["status"],"completed");
        let action=api(addr,"POST","/api/presentation/goto",&cookie,json!({"page":3,"click":1}));
        let bridge=async {
            let cmd:Value=serde_json::from_str(&next(&mut socket).await.into_text().unwrap()).unwrap();
            assert_eq!(cmd["action"],"goto"); assert_eq!(cmd["expected_deck_id"],"demo");
            assert_eq!(cmd["page"],3); assert_eq!(cmd["click"],1);
            assert!(!cmd["action_id"].as_str().unwrap().is_empty());
            socket.send(Message::text(json!({"type":"ack","action_id":cmd["action_id"],"ok":true,"deck_id":"demo","page":3,"step":1,"state_seq":2}).to_string())).await.unwrap();
        };
        let (result,())=tokio::join!(action,bridge);
        assert_eq!(result["status"],"completed");
        let observed=api(addr,"GET","/api/observations/presentation",&cookie,json!({})).await;
        assert_eq!(observed["page"],3); assert_eq!(observed["step"],1); assert!(observed["obs_seq"].as_u64().unwrap()>=2);
        let pending=api(addr,"POST","/api/presentation/goto",&cookie,json!({"page":4,"click":0}));
        let health=async {
            let cmd:Value=serde_json::from_str(&next(&mut socket).await.into_text().unwrap()).unwrap();
            assert_eq!(cmd["expected_deck_id"],"demo");
            // Receiving the command proves execution is awaiting its ACK. Health must
            // finish before that waiter, rather than merely meet a wall-clock budget.
            assert!(!html.state.lock().unwrap().pending.is_empty());
            let health=timeout(Duration::from_millis(60),api(addr,"GET","/health",&cookie,json!({}))).await.expect("health blocked behind ACK");
            assert_eq!(health["ok"],true);
            assert!(!html.state.lock().unwrap().pending.is_empty());
        };
        let (result,())=tokio::join!(pending,health);
        assert_eq!(result["status"],"unknown"); assert_eq!(result["reason"],"ack_timeout");
        assert!(html.state.lock().unwrap().pending.is_empty());
        socket.close(None).await.unwrap(); drop(socket);
        wait_state(&html,|v|v["connected"]==false).await;
        let result=api(addr,"POST","/api/presentation/goto",&cookie,json!({"page":5,"click":0})).await;
        assert_eq!(result["status"],"failed"); assert_eq!(result["reason"],"bridge_disconnected");
        assert_eq!(native.0.load(Ordering::SeqCst),0,"HTML must never fall back to native");
        server.shutdown().await.unwrap();
    }
}
