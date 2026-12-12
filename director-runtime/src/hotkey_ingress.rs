//! Opt-in TLS listener for paired senders. Never forwards HTTP to the console.
//! Plain HTTP, cookies, browser origins, query strings and pipelining are rejected.
use crate::{
    domain_api::DirectorApp,
    hotkey_devices::{HotkeyDevices, Listener, Result},
};
use serde_json::{json, Value};
use std::{
    collections::{HashMap, VecDeque},
    net::{Ipv4Addr, SocketAddr, SocketAddrV4},
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex, OnceLock, Weak,
    },
    time::{Duration, Instant},
};
use tokio::{
    io::{AsyncRead, AsyncReadExt, AsyncWriteExt},
    net::{TcpListener, TcpStream},
    task::{JoinHandle, JoinSet},
    time::timeout,
};
use tokio_rustls::TlsAcceptor;

const CONNECTIONS: usize = 64;
const HANDSHAKES_PER_SECOND: usize = 20;
const MAX_HEADER: usize = 8192;
const MAX_BODY: usize = 16384;

struct Running {
    enabled: Arc<AtomicBool>,
    task: JoinHandle<()>,
}
impl Drop for Running {
    fn drop(&mut self) {
        self.enabled.store(false, Ordering::Release);
        self.task.abort();
    }
}

pub struct HotkeyService {
    devices: Arc<HotkeyDevices>,
    app: OnceLock<Weak<DirectorApp>>,
    running: Mutex<Option<Running>>,
}
impl HotkeyService {
    pub fn open(path: &Path) -> Result<Self> {
        Ok(Self {
            devices: Arc::new(HotkeyDevices::open(path)?),
            app: OnceLock::new(),
            running: Mutex::new(None),
        })
    }
    pub fn attach(&self, app: &Arc<DirectorApp>) -> Result<()> {
        self.app
            .set(Arc::downgrade(app))
            .map_err(|_| "already_attached")?;
        self.configure(self.devices.listener())
    }
    pub fn shutdown(&self) {
        self.running.lock().unwrap().take();
    }
    fn configure(&self, config: Listener) -> Result<()> {
        let addr = config.addr()?;
        let mut running = self.running.lock().unwrap();
        let saved = self.devices.listener();
        if !config.enabled {
            running.take();
            return self.devices.save_listener(config);
        }
        if saved == config && running.as_ref().is_some_and(|r| !r.task.is_finished()) {
            return Ok(());
        }
        let app = self.app.get().ok_or("listener_unavailable")?.clone();
        // Bind first. A bad replacement never redirects or silently broadens the listener.
        let socket = std::net::TcpListener::bind(addr).map_err(|_| "hotkey_bind_failed")?;
        socket
            .set_nonblocking(true)
            .map_err(|_| "hotkey_bind_failed")?;
        let listener = TcpListener::from_std(socket).map_err(|_| "hotkey_bind_failed")?;
        if saved != config {
            self.devices.save_listener(config)?;
        }
        running.take();
        let enabled = Arc::new(AtomicBool::new(true));
        let task = tokio::spawn(accept_loop(
            listener,
            addr,
            app,
            self.devices.clone(),
            enabled.clone(),
        ));
        *running = Some(Running { enabled, task });
        Ok(())
    }
    pub fn summary(&self) -> Value {
        let running = self.running.lock().unwrap();
        self.devices.summary(running.as_ref().is_some_and(|r| !r.task.is_finished()))
    }
    pub fn operator(
        &self,
        app: &DirectorApp,
        method: &str,
        path: &str,
        data: &[u8],
    ) -> Result<Value> {
        let exists = |id: &str| {
            app.pool
                .inner
                .registry
                .snapshot(id, Instant::now())
                .is_some()
        };
        match (method, path) {
            ("GET", "/api/hotkeys") => {
                let running = self.running.lock().unwrap();
                let mut v = self.devices.operator_status();
                v["active"] = json!(running.as_ref().is_some_and(|r| !r.task.is_finished()));
                v["addresses"] = json!(crate::lan_cast_ingress::collect_windows_lan_ips());
                Ok(v)
            }
            ("PUT", "/api/hotkeys/listener") => {
                let config = serde_json::from_slice(data).map_err(|_| "invalid_hotkey_address")?;
                self.configure(config)?;
                Ok(json!({"listener":config}))
            }
            ("POST", "/api/hotkeys/devices") => self.devices.pair(data, exists),
            ("PUT", "/api/hotkeys/devices") => self.devices.configure(data, exists),
            ("POST", "/api/hotkeys/revoke") => self.devices.revoke(data),
            _ => Err("invalid_hotkey_route"),
        }
    }
}

async fn accept_loop(
    listener: TcpListener,
    addr: SocketAddrV4,
    app: Weak<DirectorApp>,
    devices: Arc<HotkeyDevices>,
    enabled: Arc<AtomicBool>,
) {
    let mut sessions = JoinSet::new();
    let mut peers: HashMap<Ipv4Addr, VecDeque<Instant>> = HashMap::new();
    let tls = TlsAcceptor::from(devices.tls.clone());
    let mut check = tokio::time::interval(Duration::from_secs(3));
    loop {
        tokio::select! {
            _=check.tick(),if !addr.ip().is_loopback()=>{
                let ips=tokio::task::spawn_blocking(crate::lan_cast_ingress::collect_windows_lan_ips)
                    .await.unwrap_or_default();
                if !ips.contains(&addr.ip().to_string()) {break;}
            }
            Some(_)=sessions.join_next(),if !sessions.is_empty()=>{},
            inbound=listener.accept()=>{
                let (stream,peer)=match inbound {
                    Ok((s,SocketAddr::V4(peer)))=>(s,*peer.ip()),
                    Ok(_)=>continue,
                    Err(_)=>break,
                };
                if sessions.len()>=CONNECTIONS || !(peer.is_private()||peer.is_loopback()) {continue}
                let now=Instant::now();
                peers.retain(|_,timestamps|{
                    timestamps.retain(|t|now.duration_since(*t)<Duration::from_secs(1));
                    !timestamps.is_empty()
                });
                if peers.len()>=128 && !peers.contains_key(&peer) {continue}
                let attempts=peers.entry(peer).or_default();
                if attempts.len()>=HANDSHAKES_PER_SECOND {continue}
                attempts.push_back(now);
                sessions.spawn(connection(stream,addr,peer,tls.clone(),devices.clone(),app.clone(),enabled.clone()));
            }
        }
    }
    enabled.store(false, Ordering::Release);
}

struct Request {
    route: Route,
    device: String,
    key: String,
    lookup: Option<String>,
    body: Vec<u8>,
    close: bool,
}
#[derive(Clone, Copy)]
enum Route {
    Config,
    State,
    Report,
    Action,
}

async fn read_request<R: AsyncRead + Unpin>(s: &mut R, addr: SocketAddrV4) -> Result<Request> {
    let mut buf = [0u8; MAX_HEADER];
    let mut used = 0;
    let (mut req, offset, length) = loop {
        if used == MAX_HEADER {
            return Err("invalid_request");
        }
        let n = s.read(&mut buf[used..]).await.map_err(|_| "closed")?;
        if n == 0 {
            return Err("closed");
        }
        used += n;
        let mut headers = [httparse::EMPTY_HEADER; 32];
        let mut parsed = httparse::Request::new(&mut headers);
        let httparse::Status::Complete(offset) =
            parsed.parse(&buf[..used]).map_err(|_| "invalid_request")?
        else {
            continue;
        };
        if parsed.version != Some(1) {
            return Err("invalid_request");
        }
        let route = match (parsed.method, parsed.path) {
            (Some("GET"), Some("/hk/v1/config")) => Route::Config,
            (Some("GET"), Some("/hk/v1/state")) => Route::State,
            (Some("POST"), Some("/hk/v1/registration_report")) => Route::Report,
            (Some("POST"), Some("/hk/v1/action")) => Route::Action,
            _ => return Err("not_found"),
        };
        let mut fields = HashMap::new();
        for h in parsed.headers.iter() {
            let name = h.name.to_ascii_lowercase();
            if matches!(
                name.as_str(),
                "origin"
                    | "cookie"
                    | "transfer-encoding"
                    | "expect"
                    | "upgrade"
                    | "content-encoding"
            ) || fields
                .insert(
                    name,
                    std::str::from_utf8(h.value).map_err(|_| "invalid_request")?,
                )
                .is_some()
            {
                return Err("invalid_request");
            }
        }
        if fields.get("host").copied() != Some(addr.to_string().as_str()) {
            return Err("invalid_request");
        }
        let key = fields
            .get("authorization")
            .and_then(|s| s.strip_prefix("Bearer "))
            .ok_or("unauthorized")?;
        let id = fields.get("x-hotkey-device").ok_or("unauthorized")?;
        let len = fields.get("content-length").copied().unwrap_or("0");
        if !len.bytes().all(|b| b.is_ascii_digit()) {
            return Err("invalid_request");
        }
        let length = len.parse::<usize>().map_err(|_| "invalid_request")?;
        let post = matches!(route, Route::Action | Route::Report);
        if length > MAX_BODY || post != (length > 0) || used - offset > length {
            return Err("invalid_request");
        }
        if post
            && !fields
                .get("content-type")
                .is_some_and(|ct| ct.split(';').next() == Some("application/json"))
        {
            return Err("invalid_request");
        }
        let req = Request {
            route,
            device: id.to_string(),
            key: key.to_string(),
            lookup: fields.get("x-hotkey-request").map(|v| v.to_string()),
            body: vec![0; length],
            close: fields
                .get("connection")
                .is_some_and(|v| v.eq_ignore_ascii_case("close")),
        };
        break (req, offset, length);
    };
    let read = used - offset;
    req.body[..read].copy_from_slice(&buf[offset..used]);
    if read < length {
        s.read_exact(&mut req.body[read..])
            .await
            .map_err(|_| "closed")?;
    }
    Ok(req)
}

async fn handle(
    req: Request,
    peer: Ipv4Addr,
    devices: Arc<HotkeyDevices>,
    app: Weak<DirectorApp>,
    enabled: Arc<AtomicBool>,
) -> Result<Value> {
    if !enabled.load(Ordering::Acquire) {
        return Err("listener_disabled");
    }
    let version = devices.authenticate(&req.device, &req.key, peer)?;
    let app = app.upgrade().ok_or("listener_disabled")?;
    match req.route {
        Route::Config | Route::State => devices.snapshot(
            &app,
            &req.device,
            version,
            matches!(req.route, Route::Config),
            req.lookup.as_deref(),
        ),
        Route::Report => {
            devices.report(&req.device, app.authority.boot_epoch(), version, &req.body)
        }
        Route::Action => tokio::task::spawn_blocking(move || {
            devices.action(&app, &req.device, version, &enabled, &req.body)
        })
        .await
        .map_err(|_| "hotkey_execution_failed")?,
    }
}

async fn connection(
    stream: TcpStream,
    addr: SocketAddrV4,
    peer: Ipv4Addr,
    tls: TlsAcceptor,
    devices: Arc<HotkeyDevices>,
    app: Weak<DirectorApp>,
    enabled: Arc<AtomicBool>,
) {
    let _ = stream.set_nodelay(true);
    let Ok(Ok(mut stream)) = timeout(Duration::from_secs(3), tls.accept(stream)).await else {
        return;
    };
    for index in 0..128 {
        let Ok(read) = timeout(Duration::from_secs(4), read_request(&mut stream, addr)).await
        else {
            break;
        };
        let mut close = index == 127;
        let result = match read {
            Ok(req) => {
                close |= req.close;
                handle(req, peer, devices.clone(), app.clone(), enabled.clone()).await
            }
            Err("closed") => break,
            Err(e) => Err(e),
        };
        let (code, body) = match result {
            Ok(v) => ("200 OK", v),
            Err(e) => {
                close = true;
                let code = match e {
                    "unauthorized" | "device_revoked" => "403 Forbidden",
                    "not_found" => "404 Not Found",
                    "rate_limited" => "429 Too Many Requests",
                    "config_changed"
                    | "request_id_conflict"
                    | "stale_boot_epoch"
                    | "stale_sequence" => "409 Conflict",
                    _ => "400 Bad Request",
                };
                (code, json!({"error":e}))
            }
        };
        let body = body.to_string();
        let connection = if close { "close" } else { "keep-alive" };
        let response=format!("HTTP/1.1 {code}\r\nConnection: {connection}\r\nContent-Type: application/json\r\nCache-Control: no-store\r\nContent-Length: {}\r\n\r\n{body}",body.len());
        if !matches!(
            timeout(
                Duration::from_secs(2),
                stream.write_all(response.as_bytes())
            )
            .await,
            Ok(Ok(()))
        ) || close
        {
            break;
        }
    }
    let _ = timeout(Duration::from_millis(300), stream.shutdown()).await;
}
