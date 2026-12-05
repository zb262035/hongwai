//! Serialized, bounded RPC to the isolated STA presentation process.
use std::{io::{BufRead, BufReader, Read, Write}, path::PathBuf, process::{Child, Command, Stdio}, sync::{mpsc, Mutex, OnceLock}, time::{Duration,Instant}};
use hongwai_director::{ActionStatus, ControlValue};
use serde_json::{json, Value};
use crate::presentation::{NativePresentationBackend,NativeOutcome,RouterNormalizer};

type Outcome = (ActionStatus, String, ControlValue);
#[derive(Clone, Debug)]
pub struct ComWorkerConfig {
    pub python_exe: PathBuf,
    pub script_path: PathBuf,
    pub mode: String,
    pub request_timeout: Duration,
    pub max_line_bytes: usize,
}
impl Default for ComWorkerConfig {
    fn default() -> Self { Self {
        python_exe: "C:/hongwai-next-tools/python-env/python.exe".into(),
        script_path: PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../scripts/ppt_com_worker.py"),
        mode: "live".into(), request_timeout: Duration::from_secs(2), max_line_bytes: 65536,
    } }
}
struct Worker { child: Child, responses: mpsc::Receiver<Result<Vec<u8>, ()>>, reader: Option<std::thread::JoinHandle<()>> }
impl Drop for Worker {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        if let Some(reader) = self.reader.take() { let _ = reader.join(); }
    }
}
#[derive(Default)]
struct State { worker: Option<Worker>, next_id: u64 }
pub struct ComWorkerClient {
    config: ComWorkerConfig,
    state: tokio::sync::Mutex<State>,
    cached: Mutex<Value>,
    normalizer:OnceLock<RouterNormalizer>,
    last_status_at:Mutex<Option<Instant>>,
}
fn control(v: Value) -> ControlValue {
    hongwai_director::ActionProposal::from_json(&json!({"target":"presentation","source":"manual","action_kind":"observe","desired_state":v}).to_string()).expect("JSON observation").desired_state
}
impl ComWorkerClient {
    pub fn new(config: ComWorkerConfig) -> Self {
        Self { config, normalizer:OnceLock::new(), last_status_at:Mutex::new(None), state: tokio::sync::Mutex::new(State::default()), cached: Mutex::new(json!({
            "backend":"native","connected":false,"obs_seq":0,"connection_epoch":0,
            "deck_id":null,"bound_deck_id":null,"page":null,"step":null,"total_pages":null,"running":false
        })) }
    }
    fn spawn(config: ComWorkerConfig) -> Result<Worker, ()> {
        if !matches!(config.mode.as_str(), "live" | "mock") || config.max_line_bytes == 0 || config.max_line_bytes > 65536 { return Err(()); }
        let mut child = Command::new(&config.python_exe).arg(&config.script_path)
            .args(["--mode", &config.mode]).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn().map_err(|_| ())?;
        let stdout = child.stdout.take().expect("piped stdout");
        let limit = config.max_line_bytes;
        let (tx, rx) = mpsc::sync_channel(1);
        let reader = std::thread::spawn(move || {
            let mut input = BufReader::new(stdout);
            loop {
                let mut line = Vec::new();
                let result = input.by_ref().take((limit + 1) as u64).read_until(b'\n', &mut line);
                if !matches!(result, Ok(n) if n > 0) { break; }
                if line.len() > limit || line.last() != Some(&b'\n') { let _ = tx.try_send(Err(())); break; }
                // Never block cleanup on unsolicited worker output.
                if tx.try_send(Ok(line)).is_err() { break; }
            }
        });
        Ok(Worker { child, responses: rx, reader: Some(reader) })
    }
    fn disconnected(cache:&mut Value) {
        cache["connected"] = json!(false);
        cache["running"] = json!(false);
        cache["obs_seq"] = json!(cache["obs_seq"].as_u64().unwrap_or(0) + 1);
    }
    pub fn refresh_status_if_stale(&self,max_age:Duration) {
        let mut state=match self.state.try_lock() {Ok(state)=>state,Err(_)=>return};
        if state.worker.is_none() {return;}
        {
            let mut last=self.last_status_at.lock().unwrap();
            if last.map_or(false,|at|at.elapsed()<max_age) {return;}
            *last=Some(Instant::now());
        }
        std::thread::scope(|scope|scope.spawn(|| {
            tokio::runtime::Builder::new_current_thread().enable_all().build().expect("status runtime")
                .block_on(self.request_locked(&mut state,"status",json!({}),tokio::time::Instant::now()+self.config.request_timeout))
        }).join().expect("status thread"));
    }
    pub async fn start(&self) -> Outcome { self.request("ping", json!({})).await }
    pub async fn shutdown(&self) -> Outcome { self.request("shutdown", json!({})).await }
    pub async fn request(&self, op: &str, params: Value) -> Outcome {
        self.request_until(op,params,tokio::time::Instant::now()+self.config.request_timeout).await
    }
    pub async fn request_with_timeout(&self,op:&str,params:Value,timeout:Duration)->Outcome {
        self.request_until(op,params,tokio::time::Instant::now()+timeout).await
    }
    pub async fn request_until(&self,op:&str,params:Value,deadline:tokio::time::Instant)->Outcome {
        let mut state=match tokio::time::timeout_at(deadline,self.state.lock()).await {
            Ok(state)=>state,Err(_)=>return (ActionStatus::Failed,"com_worker_queue_timeout".into(),ControlValue::Null),
        };
        let outcome=self.request_locked(&mut state,op,params,deadline).await;
        (outcome.status,outcome.reason,outcome.observed)
    }
    fn capture_outcome(&self,status:ActionStatus,reason:String)->NativeOutcome {
        let cache=self.cached.lock().unwrap();
        self.capture_locked(status,reason,&cache)
    }
    fn capture_locked(&self,status:ActionStatus,reason:String,cache:&Value)->NativeOutcome {
        let observed=cache.clone();
        let normalizer=self.normalizer.get();
        let (observed,public_version,pin)=match normalizer {
            Some(f)=>{let (mapped,pin)=f.capture(observed);let version=(mapped["connection_epoch"].as_u64().unwrap(),mapped["obs_seq"].as_u64().unwrap());(mapped,Some(version),Some(pin))},
            None=>(observed,None,None),
        };
        NativeOutcome {status,reason,observed:control(observed),public_version,pin}
    }
    pub async fn request_until_pinned(&self,op:&str,params:Value,deadline:tokio::time::Instant)->NativeOutcome {
        let mut state=match tokio::time::timeout_at(deadline,self.state.lock()).await {
            Ok(state)=>state,Err(_)=>return self.capture_outcome(ActionStatus::Failed,"com_worker_queue_timeout".into()),
        };
        self.request_locked(&mut state,op,params,deadline).await
    }
    async fn request_locked(&self,state:&mut State,op:&str,params:Value,deadline:tokio::time::Instant)->NativeOutcome {
        if tokio::time::Instant::now()>=deadline {return self.capture_outcome(ActionStatus::Failed,"com_worker_queue_timeout".into());}
        if state.worker.is_none() {
            let config=self.config.clone();
            match tokio::time::timeout_at(deadline,tokio::task::spawn_blocking(move || Self::spawn(config))).await {
                Ok(Ok(Ok(w)))=>{state.worker=Some(w);let mut cache=self.cached.lock().unwrap();cache["connection_epoch"]=json!(cache["connection_epoch"].as_u64().unwrap_or(0)+1);}
                Err(_)=>return self.capture_outcome(ActionStatus::Failed,"com_worker_spawn_timeout".into()),
                _=>return self.capture_outcome(ActionStatus::Failed,"com_worker_spawn_failed".into()),
            }
        }
        state.next_id += 1;
        let id = format!("com-{}", state.next_id);
        let mut frame = json!({"id":id,"op":op,"params":params}).to_string().into_bytes();
        frame.push(b'\n');
        if frame.len() > self.config.max_line_bytes { return self.capture_outcome(ActionStatus::Failed,"com_worker_request_too_large".into()); }
        if tokio::time::Instant::now()>=deadline {return self.capture_outcome(ActionStatus::Failed,"com_worker_deadline_exceeded".into());}
        let worker = state.worker.as_mut().unwrap();
        // Frames are bounded; writing is offloaded so the deadline includes a blocked pipe.
        let mut stdin = worker.child.stdin.take().expect("serialized stdin");
        let write = tokio::task::spawn_blocking(move || { let result = if tokio::time::Instant::now()>=deadline {Err(std::io::Error::new(std::io::ErrorKind::TimedOut,"expired"))} else {stdin.write_all(&frame).and_then(|_| stdin.flush())}; (stdin, result) });
        let exchange = async {
            let (stdin, result) = write.await.map_err(|_| "com_worker_exited")?;
            worker.child.stdin = Some(stdin);
            result.map_err(|_| "com_worker_exited")?;
            loop {
                match worker.responses.try_recv() {
                    Ok(Ok(line)) => return Ok(line),
                    Ok(Err(())) => return Err("com_worker_protocol_error"),
                    Err(mpsc::TryRecvError::Disconnected) => return Err("com_worker_exited"),
                    Err(mpsc::TryRecvError::Empty) => tokio::time::sleep(Duration::from_millis(2)).await,
                }
            }
        };
        let response = match tokio::time::timeout_at(deadline, exchange).await {
            Ok(Ok(line)) => serde_json::from_slice::<Value>(&line).ok(),
            error => {
                let reason = match error { Err(_) => "com_worker_timeout", Ok(Err(reason)) => reason, _ => unreachable!() };
                state.worker.take();
                let mut cache=self.cached.lock().unwrap();Self::disconnected(&mut cache);
                return self.capture_locked(ActionStatus::Unknown,reason.into(),&cache);
            }
        };
        let valid = response.as_ref().filter(|v| v["id"] == id && v["ok"].is_boolean() && v["reason"].is_string()
            && v["observation"].is_object() && matches!(v["status"].as_str(),Some("completed" | "failed" | "unknown"))
            && (v["ok"] == (v["status"] == "completed")));
        let response = match valid {
            Some(v) => v,
            None => { state.worker.take(); let mut cache=self.cached.lock().unwrap();Self::disconnected(&mut cache); return self.capture_locked(ActionStatus::Unknown,"com_worker_protocol_error".into(),&cache); }
        };
        let status = match response["status"].as_str().unwrap() { "completed" => ActionStatus::Completed, "failed" => ActionStatus::Failed, _ => ActionStatus::Unknown };
        let outcome = {
            let mut cache = self.cached.lock().unwrap();
            let seq = cache["obs_seq"].as_u64().unwrap_or(0) + 1;
            let epoch = cache["connection_epoch"].clone();
            *cache = response["observation"].clone();
            cache["backend"] = json!("native"); cache["connected"] = json!(op != "shutdown" && response["observation"]["running"].as_bool().unwrap_or(false));
            if op=="status" && status!=ActionStatus::Completed {cache["connected"]=json!(false);cache["running"]=json!(false);}
            cache["obs_seq"] = json!(seq); cache["connection_epoch"] = epoch;
            self.capture_locked(status,response["reason"].as_str().unwrap().into(),&cache)
        };
        *self.last_status_at.lock().unwrap()=Some(Instant::now());
        if op == "shutdown" { state.worker.take(); }
        outcome
    }
}
impl NativePresentationBackend for ComWorkerClient {
    fn set_router_normalizer(&self,normalizer:RouterNormalizer) {assert!(self.normalizer.set(normalizer).is_ok(),"router registered once");}
    fn execute_until_pinned(&self,action:&str,desired:&ControlValue,deadline:Instant)->NativeOutcome {
        let deadline=deadline.min(Instant::now()+self.config.request_timeout);
        std::thread::scope(|scope|scope.spawn(|| {
            tokio::runtime::Builder::new_current_thread().enable_all().build().expect("RPC runtime")
                .block_on(self.request_until_pinned(action,serde_json::from_str(&desired.to_canonical_json()).unwrap_or(json!({})),deadline.into()))
        }).join().expect("RPC thread"))
    }
    fn observation_normalized(&self,expected_selection_gen:u64)->Option<Value> {
        let cache=self.cached.lock().unwrap();
        self.normalizer.get().map(|n|n.observation(cache.clone(),expected_selection_gen))
    }
    fn refresh_observation(&self) {self.refresh_status_if_stale(Duration::from_millis(300));}
    fn observation(&self) -> Value { self.cached.lock().unwrap().clone() }
    fn execute(&self, action: &str, desired: &ControlValue) -> Outcome { self.execute_until(action,desired,Instant::now()+self.config.request_timeout) }
    fn execute_until(&self, action: &str, desired: &ControlValue, deadline:Instant) -> Outcome {
        let deadline=deadline.min(Instant::now()+self.config.request_timeout);
        // The existing hook is synchronous and may run on a Tokio blocking pool.
        // A scoped thread also supports callers already inside any runtime flavor.
        std::thread::scope(|scope| scope.spawn(|| {
            tokio::runtime::Builder::new_current_thread().enable_all().build().expect("RPC runtime")
                .block_on(self.request_until(action,serde_json::from_str(&desired.to_canonical_json()).unwrap_or(json!({})),deadline.into()))
        }).join().expect("RPC thread"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use crate::{presentation::{DirectorHtmlBridge,DirectorPresentationRouter,PresentationBackend},domain_api::PresentationHook};
    #[tokio::test(flavor="multi_thread",worker_threads=2)]
    async fn response_and_queue_timeout_pin_before_cache_unlock_under_contention() {
        use std::sync::{Barrier,atomic::{AtomicBool,Ordering}};
        for queued in [false,true] {
            let (client,router)=setup();let router=Arc::new(router);
            let guard=if queued {Some(client.state.lock().await)} else {None};
            let barrier=Arc::new(Barrier::new(2));
            let (tx,rx)=std::sync::mpsc::channel();
            let requester={let client=client.clone();let barrier=barrier.clone();std::thread::spawn(move || {
                barrier.wait();
                let outcome=tokio::runtime::Builder::new_current_thread().enable_all().build().unwrap().block_on(
                    client.request_until_pinned("ping",json!({}),tokio::time::Instant::now()+Duration::from_millis(if queued {30} else {2000})));
                tx.send(outcome).unwrap();
            })};
            router.with_observation_lock(|| {
                barrier.wait();
                let deadline=Instant::now()+Duration::from_secs(3);
                loop {
                    assert!(Instant::now()<deadline,"receipt never reached L1 -> L2");
                    if client.cached.try_lock().is_err() {
                        std::thread::sleep(Duration::from_millis(10));
                        if client.cached.try_lock().is_err() {break;}
                    }
                    std::thread::yield_now();
                }
                // The receipt is blocked at L2 and MUST still own L1.
                assert!(rx.try_recv().is_err());assert!(client.cached.try_lock().is_err());
            });
            let outcome=rx.recv_timeout(Duration::from_secs(3)).unwrap();requester.join().unwrap();drop(guard);
            assert_eq!(outcome.status,if queued {ActionStatus::Failed} else {ActionStatus::Completed});
            if queued {assert_eq!(outcome.reason,"com_worker_queue_timeout");}
            let raw=client.observation();let exact=outcome.public_version.unwrap();router.assert_pin(&raw,exact,false);
            let start=Arc::new(Barrier::new(2));let done=Arc::new(AtomicBool::new(false));
            let observer={let router=router.clone();let start=start.clone();let done=done.clone();std::thread::spawn(move || {
                start.wait();while !done.load(Ordering::Acquire) {router.observation();}
            })};
            start.wait();
            // Real cache transitions interleave with public observation queries.
            for _ in 0..300 {
                let mut cache=client.cached.lock().unwrap();cache["obs_seq"]=json!(cache["obs_seq"].as_u64().unwrap()+1);
                client.normalizer.get().unwrap().observation(cache.clone(),1);
            }
            done.store(true,Ordering::Release);observer.join().unwrap();
            router.assert_pin(&raw,exact,true);
            let result=router.finalize_native(outcome);let observed:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
            assert_eq!(observed["connection_epoch"],exact.0);assert_eq!(observed["obs_seq"],exact.1);router.assert_unpinned();
        }
    }
    #[tokio::test]
    async fn queued_deadline_never_spawns_or_dispatches() {
        let client=ComWorkerClient::new(Default::default());
        let guard=client.state.lock().await;
        let result=client.request_with_timeout("goto",json!({"page":3}),Duration::from_millis(15)).await;
        assert_eq!(result.0,ActionStatus::Failed);assert_eq!(result.1,"com_worker_queue_timeout");
        assert_eq!(guard.next_id,0);assert!(guard.worker.is_none());
    }
    #[tokio::test(flavor="multi_thread",worker_threads=2)]
    async fn authority_deadline_beats_long_worker_timeout_and_status_queue() {
        let client=Arc::new(ComWorkerClient::new(ComWorkerConfig {mode:"mock".into(),request_timeout:Duration::from_secs(10),..Default::default()}));
        assert_eq!(client.start().await.0,ActionStatus::Completed);
        let status={let client=client.clone();tokio::task::spawn_blocking(move || client.execute("status",&control(json!({"delay_ms":150}))))};
        while client.state.try_lock().is_ok() {tokio::task::yield_now().await;}
        let started=Instant::now();
        let result=client.request_until("goto",json!({"page":9}),tokio::time::Instant::now()+Duration::from_millis(50)).await;
        assert_eq!(result.1,"com_worker_queue_timeout");assert!(started.elapsed()<Duration::from_millis(140));
        let result=client.execute_until("next",&control(json!({})),Instant::now()+Duration::from_millis(20));
        assert_eq!(result.1,"com_worker_queue_timeout");
        assert_eq!(status.await.unwrap().0,ActionStatus::Completed);
        assert_eq!(client.state.lock().await.next_id,2,"only ping and status reached stdin");
        assert_eq!(client.shutdown().await.0,ActionStatus::Completed);
    }
    fn setup() -> (Arc<ComWorkerClient>, DirectorPresentationRouter) {
        let client = Arc::new(ComWorkerClient::new(ComWorkerConfig { mode:"mock".into(), request_timeout:Duration::from_millis(400), ..Default::default() }));
        let router = DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),Some(client.clone()));
        router.select_backend(PresentationBackend::Native);
        (client,router)
    }
    #[tokio::test]
    async fn status_poll_detects_external_page_and_closed_app_without_queueing() {
        let (client,router)=setup();
        // Independent process changes its observation on each status poll, as a
        // clicker then a closed PowerPoint would. No presentation command is sent.
        let code=r#"import sys,json
n=0
for line in sys.stdin:
 r=json.loads(line);n+=1
 o=dict(deck_id='demo',bound_deck_id='demo',page=7,step=2,total_pages=20,running=n==1)
 print(json.dumps(dict(id=r['id'],ok=True,status='completed',reason='',observation=o)),flush=True)
"#;
        let mut child=Command::new(&client.config.python_exe).args(["-u","-c",code]).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn().unwrap();
        let stdout=child.stdout.take().unwrap();let (tx,rx)=mpsc::channel();
        let reader=std::thread::spawn(move || {for line in BufReader::new(stdout).split(b'\n') {if tx.send(line.map_err(|_|())).is_err() {break;}}});
        client.state.lock().await.worker=Some(Worker {child,responses:rx,reader:Some(reader)});
        let guard=client.state.lock().await;
        let started=Instant::now();client.refresh_status_if_stale(Duration::ZERO);assert!(started.elapsed()<Duration::from_millis(80));
        drop(guard);
        let observed=router.observation();assert_eq!(observed["page"],7);assert_eq!(observed["connected"],true);
        let seq=observed["obs_seq"].as_u64().unwrap();
        assert_eq!(router.observation()["obs_seq"],seq,"status throttle");
        *client.last_status_at.lock().unwrap()=None;
        let observed=router.observation();assert_eq!(observed["running"],false);assert_eq!(observed["connected"],false);
        assert!(observed["obs_seq"].as_u64().unwrap()>seq);
    }
    #[tokio::test]
    async fn mock_router_state_and_shutdown() {
        let (client,router) = setup();
        for (op,p) in [("bind_deck",json!({"deck_id":"demo"})),("goto",json!({"page":3,"step":2})),("next",json!({})),("status",json!({}))] {
            assert_eq!(router.execute_manual(op,&control(p)).0,ActionStatus::Completed);
        }
        assert_eq!(router.observation()["page"],4);
        assert_eq!(router.observation()["bound_deck_id"],"demo");
        assert!(router.observation()["obs_seq"].as_u64().unwrap()>=4);
        let before=router.observation();
        let result=router.execute_manual("bind_deck",&control(json!({"deck_id":"second"})));
        let after:Value=serde_json::from_str(&result.2.to_canonical_json()).unwrap();
        assert_eq!(after,router.observation());
        assert!(after["connection_epoch"].as_u64()>before["connection_epoch"].as_u64());
        assert!(after["obs_seq"].as_u64()>before["obs_seq"].as_u64());
        assert_eq!(client.shutdown().await.0,ActionStatus::Completed);
        assert!(!router.observation()["connected"].as_bool().unwrap());
    }
    #[tokio::test]
    async fn timeout_and_crash_restart_without_replay() {
        let (client,router) = setup();
        assert_eq!(router.execute_manual("bind_deck",&control(json!({"deck_id":"demo"}))).0,ActionStatus::Completed);
        let result = router.execute_manual("next",&control(json!({"delay_ms":2000})));
        assert_eq!(result.0,ActionStatus::Unknown); assert_eq!(result.1,"com_worker_timeout"); assert_eq!(serde_json::from_str::<Value>(&result.2.to_canonical_json()).unwrap()["connected"],false);
        assert_eq!(router.execute_manual("status",&control(json!({}))).0,ActionStatus::Completed);
        assert_eq!(router.observation()["page"],Value::Null);
        assert!(router.observation()["connection_epoch"].as_u64().unwrap()>=2);
        let result = router.execute_manual("crash",&control(json!({})));
        assert_eq!(result.0,ActionStatus::Unknown); assert_eq!(result.1,"com_worker_exited");
        assert_eq!(router.execute_manual("ping",&control(json!({}))).0,ActionStatus::Completed);
        assert!(router.observation()["connection_epoch"].as_u64().unwrap()>=3);
        assert_eq!(client.shutdown().await.0,ActionStatus::Completed);
    }
}
