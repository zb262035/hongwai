//! Serialized, bounded RPC to the isolated STA presentation process.
use std::{io::{BufRead, BufReader, Read, Write}, path::PathBuf, process::{Child, Command, Stdio}, sync::{mpsc, Mutex}, time::Duration};
use hongwai_director::{ActionStatus, ControlValue};
use serde_json::{json, Value};
use crate::presentation::NativePresentationBackend;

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
}
fn control(v: Value) -> ControlValue {
    hongwai_director::ActionProposal::from_json(&json!({"target":"presentation","source":"manual","action_kind":"observe","desired_state":v}).to_string()).expect("JSON observation").desired_state
}
impl ComWorkerClient {
    pub fn new(config: ComWorkerConfig) -> Self {
        Self { config, state: tokio::sync::Mutex::new(State::default()), cached: Mutex::new(json!({
            "backend":"native","connected":false,"obs_seq":0,"connection_epoch":0,
            "deck_id":null,"bound_deck_id":null,"page":null,"step":null,"total_pages":null,"running":false
        })) }
    }
    fn spawn(&self) -> Result<Worker, ()> {
        if !matches!(self.config.mode.as_str(), "live" | "mock") || self.config.max_line_bytes == 0 || self.config.max_line_bytes > 65536 { return Err(()); }
        let mut child = Command::new(&self.config.python_exe).arg(&self.config.script_path)
            .args(["--mode", &self.config.mode]).stdin(Stdio::piped()).stdout(Stdio::piped()).stderr(Stdio::null()).spawn().map_err(|_| ())?;
        let stdout = child.stdout.take().expect("piped stdout");
        let limit = self.config.max_line_bytes;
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
        let mut cache = self.cached.lock().unwrap();
        cache["connection_epoch"] = json!(cache["connection_epoch"].as_u64().unwrap_or(0) + 1);
        Ok(Worker { child, responses: rx, reader: Some(reader) })
    }
    fn disconnected(&self) {
        let mut cache = self.cached.lock().unwrap();
        cache["connected"] = json!(false);
        cache["running"] = json!(false);
        cache["obs_seq"] = json!(cache["obs_seq"].as_u64().unwrap_or(0) + 1);
    }
    pub async fn start(&self) -> Outcome { self.request("ping", json!({})).await }
    pub async fn shutdown(&self) -> Outcome { self.request("shutdown", json!({})).await }
    pub async fn request(&self, op: &str, params: Value) -> Outcome {
        let mut state = self.state.lock().await;
        if state.worker.is_none() {
            match self.spawn() { Ok(w) => state.worker = Some(w), Err(()) => return (ActionStatus::Failed,"com_worker_spawn_failed".into(),ControlValue::Null) }
        }
        state.next_id += 1;
        let id = format!("com-{}", state.next_id);
        let mut frame = json!({"id":id,"op":op,"params":params}).to_string().into_bytes();
        frame.push(b'\n');
        if frame.len() > self.config.max_line_bytes { return (ActionStatus::Failed,"com_worker_request_too_large".into(),ControlValue::Null); }
        let worker = state.worker.as_mut().unwrap();
        // Frames are bounded; writing is offloaded so the deadline includes a blocked pipe.
        let mut stdin = worker.child.stdin.take().expect("serialized stdin");
        let write = tokio::task::spawn_blocking(move || { let result = stdin.write_all(&frame).and_then(|_| stdin.flush()); (stdin, result) });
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
        let response = match tokio::time::timeout(self.config.request_timeout, exchange).await {
            Ok(Ok(line)) => serde_json::from_slice::<Value>(&line).ok(),
            error => {
                let reason = match error { Err(_) => "com_worker_timeout", Ok(Err(reason)) => reason, _ => unreachable!() };
                state.worker.take(); self.disconnected();
                return (ActionStatus::Unknown,reason.into(),ControlValue::Null);
            }
        };
        let valid = response.as_ref().filter(|v| v["id"] == id && v["ok"].is_boolean() && v["reason"].is_string()
            && v["observation"].is_object() && matches!(v["status"].as_str(),Some("completed" | "failed" | "unknown"))
            && (v["ok"] == (v["status"] == "completed")));
        let response = match valid {
            Some(v) => v,
            None => { state.worker.take(); self.disconnected(); return (ActionStatus::Unknown,"com_worker_protocol_error".into(),ControlValue::Null); }
        };
        let status = match response["status"].as_str().unwrap() { "completed" => ActionStatus::Completed, "failed" => ActionStatus::Failed, _ => ActionStatus::Unknown };
        let observed = {
            let mut cache = self.cached.lock().unwrap();
            let seq = cache["obs_seq"].as_u64().unwrap_or(0) + 1;
            let epoch = cache["connection_epoch"].clone();
            *cache = response["observation"].clone();
            cache["backend"] = json!("native"); cache["connected"] = json!(op != "shutdown");
            cache["obs_seq"] = json!(seq); cache["connection_epoch"] = epoch;
            cache.clone()
        };
        if op == "shutdown" { state.worker.take(); }
        (status,response["reason"].as_str().unwrap().into(),control(observed))
    }
}
impl NativePresentationBackend for ComWorkerClient {
    fn observation(&self) -> Value { self.cached.lock().unwrap().clone() }
    fn execute(&self, action: &str, desired: &ControlValue) -> Outcome {
        // The existing hook is synchronous and may run on a Tokio blocking pool.
        // A scoped thread also supports callers already inside any runtime flavor.
        std::thread::scope(|scope| scope.spawn(|| {
            tokio::runtime::Builder::new_current_thread().enable_all().build().expect("RPC runtime")
                .block_on(self.request(action,serde_json::from_str(&desired.to_canonical_json()).unwrap_or(json!({}))))
        }).join().expect("RPC thread"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use crate::{presentation::{DirectorHtmlBridge,DirectorPresentationRouter,PresentationBackend},domain_api::PresentationHook};
    fn setup() -> (Arc<ComWorkerClient>, DirectorPresentationRouter) {
        let client = Arc::new(ComWorkerClient::new(ComWorkerConfig { mode:"mock".into(), request_timeout:Duration::from_millis(400), ..Default::default() }));
        let router = DirectorPresentationRouter::new(Arc::new(DirectorHtmlBridge::default()),Some(client.clone()));
        router.select_backend(PresentationBackend::Native);
        (client,router)
    }
    #[tokio::test]
    async fn mock_router_state_and_shutdown() {
        let (client,router) = setup();
        for (op,p) in [("bind_deck",json!({"deck_id":"demo"})),("goto",json!({"page":3,"step":2})),("next",json!({})),("status",json!({}))] {
            assert_eq!(router.execute_manual(op,&control(p)).0,ActionStatus::Completed);
        }
        assert_eq!(router.observation()["page"],4);
        assert_eq!(router.observation()["bound_deck_id"],"demo");
        assert_eq!(router.observation()["obs_seq"],4);
        assert_eq!(client.shutdown().await.0,ActionStatus::Completed);
        assert!(!router.observation()["connected"].as_bool().unwrap());
    }
    #[tokio::test]
    async fn timeout_and_crash_restart_without_replay() {
        let (client,router) = setup();
        assert_eq!(router.execute_manual("bind_deck",&control(json!({"deck_id":"demo"}))).0,ActionStatus::Completed);
        let result = router.execute_manual("next",&control(json!({"delay_ms":2000})));
        assert_eq!(result.0,ActionStatus::Unknown); assert_eq!(result.1,"com_worker_timeout"); assert_eq!(result.2,ControlValue::Null);
        assert_eq!(router.execute_manual("status",&control(json!({}))).0,ActionStatus::Completed);
        assert_eq!(router.observation()["page"],Value::Null);
        assert_eq!(router.observation()["connection_epoch"],2);
        let result = router.execute_manual("crash",&control(json!({})));
        assert_eq!(result.0,ActionStatus::Unknown); assert_eq!(result.1,"com_worker_exited");
        assert_eq!(router.execute_manual("ping",&control(json!({}))).0,ActionStatus::Completed);
        assert_eq!(router.observation()["connection_epoch"],3);
        assert_eq!(client.shutdown().await.0,ActionStatus::Completed);
    }
}
