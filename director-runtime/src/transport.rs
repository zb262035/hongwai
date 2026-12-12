//! Loopback HTTP/1.1, one Content-Length-framed request per connection, and
//! mature RFC 6455 framing. Credentials and request bodies have no Debug output.
//! Route handlers declare allowed roles explicitly; unlisted routes fail closed.
use crate::auth::{check_route_role, AuthPolicy, Role};
use bytes::{Buf, Bytes};
use futures_util::{SinkExt, StreamExt};
use http::{HeaderMap, HeaderName, HeaderValue};
use serde::Deserialize;
use std::future::Future;
use std::io;
use std::net::{IpAddr, Ipv4Addr, SocketAddr};
use std::pin::Pin;
use std::sync::{atomic::{AtomicU8, Ordering}, Arc};
use std::task::{Context, Poll};
use std::time::Duration;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{mpsc, watch, Semaphore};
use tokio::task::{JoinHandle, JoinSet};
use tokio::time::timeout;
use tokio_tungstenite::{
    accept_async_with_config,
    tungstenite::protocol::{frame::coding::CloseCode, CloseFrame, WebSocketConfig},
    tungstenite::Message,
};

#[derive(Clone, Debug)]
pub struct TransportConfig {
    pub bind_addr: SocketAddr,
    pub max_connections: usize,
    pub max_header_bytes: usize,
    pub max_headers: usize,
    pub max_body_bytes: usize,
    pub max_login_body_bytes: usize,
    pub max_ws_message_bytes: usize,
    pub header_timeout: Duration,
    pub body_timeout: Duration,
    pub bridge_auth_timeout: Duration,
}
impl Default for TransportConfig {
    fn default() -> Self {
        Self {
            bind_addr: SocketAddr::new(IpAddr::V4(Ipv4Addr::LOCALHOST), 35890),
            max_connections: 64,
            max_header_bytes: 16384,
            max_headers: 64,
            max_body_bytes: 1048576,
            max_login_body_bytes: 2048,
            max_ws_message_bytes: 65536,
            header_timeout: Duration::from_secs(3),
            body_timeout: Duration::from_secs(5),
            bridge_auth_timeout: Duration::from_secs(5),
        }
    }
}
pub struct HttpRequest {
    pub method: String,
    pub path: String,
    pub query: Option<String>,
    pub headers: HeaderMap,
    pub body: Vec<u8>,
    pub role: Option<Role>,
    pub recognition_principal: Option<crate::auth::RecognitionPrincipal>,
}
pub struct HttpResponse {
    pub status: u16,
    pub headers: Vec<(String, String)>,
    pub body: Vec<u8>,
}
impl HttpResponse {
    pub fn json(status: u16, value: impl serde::Serialize) -> Self {
        match serde_json::to_vec(&value) {
            Ok(body) => Self {
                status,
                headers: vec![("Content-Type".into(), "application/json".into())],
                body,
            },
            Err(_) => Self::text(500, "internal_error"),
        }
    }
    pub fn text(status: u16, msg: &str) -> Self {
        Self {
            status,
            headers: vec![("Content-Type".into(), "text/plain; charset=utf-8".into())],
            body: msg.as_bytes().to_vec(),
        }
    }
    pub fn empty(status: u16) -> Self {
        Self {
            status,
            headers: Vec::new(),
            body: Vec::new(),
        }
    }
}
pub type HandlerFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;
pub trait RequestHandler: Send + Sync + 'static {
    /// Declare authorization before handler execution; empty means forbidden.
    fn allowed_roles(&self, method: &str, path: &str) -> &'static [Role];
    fn handle(&self, request: HttpRequest) -> HandlerFuture<'_, HttpResponse>;
}
const PENDING:u8=0;
const COMMITTED:u8=1;
const CANCELLED:u8=2;
/// Linearization point shared by cancellation and irreversible socket enqueue.
pub struct CommandGate(AtomicU8);
#[cfg(test)]
thread_local! {pub(crate) static CANCEL_CHECK:std::cell::RefCell<Option<Box<dyn Fn()>>>=std::cell::RefCell::new(None);}

impl CommandGate {
    pub fn new()->Arc<Self> {Arc::new(Self(AtomicU8::new(PENDING)))}
    pub fn try_cancel(&self)->bool {
        #[cfg(test)]
        CANCEL_CHECK.with(|check| {if let Some(check)=check.borrow().as_ref() {check();}});
        self.0.compare_exchange(PENDING,CANCELLED,Ordering::AcqRel,Ordering::Acquire).is_ok()}
    pub fn try_commit(&self,deadline:Option<tokio::time::Instant>)->bool {
        if deadline.map_or(false,|d|tokio::time::Instant::now()>=d) {self.try_cancel();return false;}
        self.0.compare_exchange(PENDING,COMMITTED,Ordering::AcqRel,Ordering::Acquire).is_ok()
    }
    pub fn is_committed(&self)->bool {self.0.load(Ordering::Acquire)==COMMITTED}
    pub fn is_cancelled(&self)->bool {self.0.load(Ordering::Acquire)==CANCELLED}
}
pub(crate) async fn write_bridge_outbound<S,E>(sink:&mut S,out:BridgeOutbound,body_timeout:Duration)->Result<bool,()>
where S:futures_util::Sink<Message,Error=E>+Unpin {
    let now=tokio::time::Instant::now();
    let end=out.deadline.unwrap_or(now+body_timeout).min(now+body_timeout);
    if end<=now {if let Some(g)=&out.gate {g.try_cancel();}return Ok(false);}
    let send_budget=end.saturating_duration_since(now);
    match timeout(send_budget,futures_util::future::poll_fn(|cx|Pin::new(&mut *sink).poll_ready(cx))).await {
        Ok(Ok(()))=>{},
        other=>{if let Some(g)=&out.gate {g.try_cancel();}return if other.is_err() {Ok(false)} else {Err(())};}
    }
    // No suspension between the CAS and start_send: cancellation has one winner.
    if out.gate.as_ref().map_or(false,|g|!g.try_commit(out.deadline))
        || (out.gate.is_none() && out.deadline.map_or(false,|d|tokio::time::Instant::now()>=d)) {return Ok(false);}
    Pin::new(&mut *sink).start_send(out.message).map_err(|_|())?;
    let remaining_flush_budget=end.saturating_duration_since(tokio::time::Instant::now());
    match timeout(remaining_flush_budget,futures_util::future::poll_fn(|cx|Pin::new(&mut *sink).poll_flush(cx))).await {
        Ok(Ok(()))=>Ok(true),_=>Err(())
    }
}
/// Independent bounded directions. Sending never requires polling `inbound`.
pub(crate) async fn write_bridge<S>(writer:&mut S,outgoing:&mut mpsc::Receiver<BridgeOutbound>,config:&TransportConfig)
where S:futures_util::Sink<Message>+Unpin {
    while let Some(out)=outgoing.recv().await {
        if out.message.len()>config.max_ws_message_bytes {break;}
        if write_bridge_outbound(writer,out,config.body_timeout).await.is_err() {break;}
    }
}
pub struct BridgeOutbound { pub message:Message, pub deadline:Option<tokio::time::Instant>, pub gate:Option<Arc<CommandGate>> }
impl From<Message> for BridgeOutbound { fn from(message:Message)->Self {Self {message,deadline:None,gate:None}} }
pub struct BridgeConnection {
    pub outbound: mpsc::Sender<BridgeOutbound>,
    pub inbound: mpsc::Receiver<Message>,
}
pub trait BridgeHandler: Send + Sync + 'static {
    fn on_connected(&self, connection: BridgeConnection) -> HandlerFuture<'_, ()>;
}
pub struct TransportServer;
pub struct RunningServer {
    pub addr: SocketAddr,
    stop: watch::Sender<bool>,
    task: Option<JoinHandle<()>>,
}
impl RunningServer {
    /// Stops accepting, cancels HTTP/WS work and joins all tracked connections.
    pub async fn shutdown(&mut self) -> io::Result<()> {
        let _ = self.stop.send(true);
        if let Some(task) = self.task.take() {
            task.await
                .map_err(|_| io::Error::new(io::ErrorKind::Other, "transport_task_failed"))?;
        }
        Ok(())
    }
}
impl Drop for RunningServer {
    fn drop(&mut self) {
        let _ = self.stop.send(true);
        if let Some(task) = self.task.take() {
            task.abort();
        }
    }
}
impl TransportServer {
    pub async fn start(
        config: TransportConfig,
        policy: Arc<AuthPolicy>,
        http_handler: Arc<dyn RequestHandler>,
        bridge_handler: Arc<dyn BridgeHandler>,
    ) -> io::Result<RunningServer> {
        if !config.bind_addr.ip().is_loopback()
            || config.max_connections == 0
            || config.max_headers == 0
            || config.max_headers > 4096
            || config.max_header_bytes < 16
            || config.max_ws_message_bytes == 0
            || config.header_timeout.is_zero()
            || config.body_timeout.is_zero()
            || config.bridge_auth_timeout.is_zero()
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid_transport_config",
            ));
        }
        let listener = TcpListener::bind(config.bind_addr).await?;
        let addr = listener.local_addr()?;
        let (stop, mut stopped) = watch::channel(false);
        let semaphore = Arc::new(Semaphore::new(config.max_connections));
        let task = tokio::spawn(async move {
            let mut connections = JoinSet::new();
            loop {
                tokio::select! {
                    _=stopped.changed()=>break,
                    Some(_)=connections.join_next(),if !connections.is_empty()=>{},
                    accepted=listener.accept()=>{
                        let (stream,peer)=match accepted {Ok(pair)=>pair,Err(_)=>break};
                        if !peer.ip().is_loopback() {continue}
                        let _ = stream.set_nodelay(true);
                        // No unbounded task queue: overload connections close immediately.
                        let permit=match semaphore.clone().try_acquire_owned() {Ok(p)=>p,Err(_)=>continue};
                        let config=config.clone();let policy=policy.clone();let http_handler=http_handler.clone();let bridge_handler=bridge_handler.clone();
                        connections.spawn(async move {let _permit=permit;serve(stream,&config,&policy,&*http_handler,&*bridge_handler).await;});
                    },
                }
            }
            connections.abort_all();
            while connections.join_next().await.is_some() {}
        });
        Ok(RunningServer {
            addr,
            stop,
            task: Some(task),
        })
    }
}
struct Parsed {
    request: HttpRequest,
    length: usize,
    prefix: Vec<u8>,
    header_end: usize,
}
async fn read_headers(stream: &mut TcpStream, config: &TransportConfig) -> Result<Parsed, u16> {
    let read = async {
        let mut bytes = Vec::new();
        let end = loop {
            if let Some(index) = bytes.windows(4).position(|w| w == b"\r\n\r\n") {
                let end = index + 4;
                if end > config.max_header_bytes {
                    return Err(431);
                }
                break end;
            }
            if bytes.len() >= config.max_header_bytes {
                return Err(431);
            }
            let mut chunk = [0; 4096];
            let n = stream.read(&mut chunk).await.map_err(|_| 400u16)?;
            if n == 0 {
                return Err(400);
            }
            bytes.extend_from_slice(&chunk[..n]);
        };
        let mut slots = vec![httparse::EMPTY_HEADER; config.max_headers];
        let mut parsed = httparse::Request::new(&mut slots);
        match parsed.parse(&bytes[..end]) {
            Ok(httparse::Status::Complete(_)) => {}
            Err(httparse::Error::TooManyHeaders) => return Err(431),
            _ => return Err(400),
        }
        if parsed.version != Some(1) {
            return Err(400);
        }
        let method = parsed.method.ok_or(400u16)?.to_owned();
        let target = parsed.path.ok_or(400u16)?;
        let uri: http::Uri = target.parse().map_err(|_| 400u16)?;
        if !target.starts_with('/')
            || target.starts_with("//")
            || target.contains('#')
            || uri.scheme().is_some()
            || uri.authority().is_some()
        {
            return Err(400);
        }
        let (path, query) = match target.split_once('?') {
            Some((p, q)) => (p.to_owned(), Some(q.to_owned())),
            None => (target.to_owned(), None),
        };
        let mut headers = HeaderMap::new();
        for header in parsed.headers.iter() {
            let name = HeaderName::from_bytes(header.name.as_bytes()).map_err(|_| 400u16)?;
            let value = HeaderValue::from_bytes(header.value).map_err(|_| 400u16)?;
            if headers.contains_key(&name)
                && matches!(
                    name.as_str(),
                    "host"
                        | "content-length"
                        | "origin"
                        | "authorization"
                        | "upgrade"
                        | "sec-websocket-key"
                        | "sec-websocket-version"
                )
            {
                return Err(400);
            }
            headers.append(name, value);
        }
        let length = if let Some(length) = headers.get("content-length") {
            let s = length.to_str().map_err(|_| 400u16)?.trim();
            if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
                return Err(400);
            }
            s.parse::<usize>().map_err(|_| 400u16)?
        } else {
            0
        };
        Ok(Parsed {
            request: HttpRequest {
                method,
                path,
                query,
                headers,
                body: Vec::new(),
                role: None,
                recognition_principal: None,
            },
            length,
            prefix: bytes,
            header_end: end,
        })
    };
    timeout(config.header_timeout, read)
        .await
        .unwrap_or(Err(408))
}
fn header<'a>(headers: &'a HeaderMap, name: &str) -> Option<&'a str> {
    headers.get(name).and_then(|v| v.to_str().ok())
}
fn failure(status: u16) -> HttpResponse {
    HttpResponse::json(
        status,
        serde_json::json!({"reason":match status {400=>"invalid_request",401=>"unauthorized",403=>"forbidden",408=>"request_timeout",413=>"body_too_large",431=>"headers_too_large",501=>"transfer_encoding_unsupported",_=>"internal_error"}}),
    )
}
async fn respond(stream: &mut TcpStream, response: HttpResponse, duration: Duration) {
    let write = async {
        let status = http::StatusCode::from_u16(response.status)
            .unwrap_or(http::StatusCode::INTERNAL_SERVER_ERROR);
        let mut head = format!(
            "HTTP/1.1 {} {}\r\nConnection: close\r\nContent-Length: {}\r\n",
            status.as_u16(),
            status.canonical_reason().unwrap_or("Response"),
            response.body.len()
        );
        for (name, value) in response.headers {
            // Validate handler-controlled headers; never permit framing overrides.
            if let (Ok(name), Ok(_)) = (
                HeaderName::from_bytes(name.as_bytes()),
                HeaderValue::from_str(&value),
            ) {
                if !matches!(
                    name.as_str(),
                    "connection" | "content-length" | "transfer-encoding"
                ) {
                    head.push_str(name.as_str());
                    head.push_str(": ");
                    head.push_str(&value);
                    head.push_str("\r\n");
                }
            }
        }
        head.push_str("\r\n");
        stream.write_all(head.as_bytes()).await?;
        stream.write_all(&response.body).await?;
        stream.shutdown().await
    };
    let _: Result<io::Result<()>, _> = timeout(duration, write).await;
}
async fn serve(
    mut stream: TcpStream,
    config: &TransportConfig,
    policy: &AuthPolicy,
    http_handler: &dyn RequestHandler,
    bridge_handler: &dyn BridgeHandler,
) {
    let mut parsed = match read_headers(&mut stream, config).await {
        Ok(p) => p,
        Err(status) => {
            respond(&mut stream, failure(status), config.body_timeout).await;
            return;
        }
    };
    let request = &parsed.request;
    let early = if !policy.validate_host(header(&request.headers, "host")) {
        Some(403)
    } else if request.headers.contains_key("transfer-encoding") {
        Some(501)
    } else if request
        .headers
        .get("origin")
        .map_or(false, |v| v.to_str().is_err())
    {
        Some(403)
    } else if parsed.length > config.max_body_bytes
        || (request.path == "/auth/session" && parsed.length > config.max_login_body_bytes)
    {
        Some(413)
    } else if request.path == "/ws/ppt_bridge" {
        if !policy.validate_bridge_origin(header(&request.headers, "origin")) {
            Some(403)
        } else if parsed.length != 0 {
            Some(400)
        } else {
            None
        }
    } else if !policy.validate_console_origin(header(&request.headers, "origin"), true) {
        Some(403)
    } else {
        None
    };
    if let Some(status) = early {
        respond(&mut stream, failure(status), config.body_timeout).await;
        return;
    }
    if request.path == "/ws/ppt_bridge" {
        bridge(stream, parsed.prefix, config, policy, bridge_handler).await;
        return;
    }
    // Exactly one request; pipelined suffixes are ignored and the socket closes.
    let buffered = &parsed.prefix[parsed.header_end..];
    let count = buffered.len().min(parsed.length);
    parsed.request.body.extend_from_slice(&buffered[..count]);
    let remaining = parsed.length - count;
    let read = async {
        let mut remaining = remaining;
        while remaining > 0 {
            let mut chunk = [0; 4096];
            let limit = remaining.min(chunk.len());
            let n = stream.read(&mut chunk[..limit]).await.map_err(|_| 400u16)?;
            if n == 0 {
                return Err(400);
            }
            parsed.request.body.extend_from_slice(&chunk[..n]);
            remaining -= n;
        }
        Ok(())
    };
    if let Err(status) = timeout(config.body_timeout, read).await.unwrap_or(Err(408)) {
        respond(&mut stream, failure(status), config.body_timeout).await;
        return;
    }
    let response = dispatch(parsed.request, policy, http_handler).await;
    respond(&mut stream, response, config.body_timeout).await;
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Login {
    token: String,
}
fn console_html() -> &'static [u8] {
    static HTML: std::sync::OnceLock<String> = std::sync::OnceLock::new();
    HTML.get_or_init(|| {
        include_str!("../../templates/director.html")
            .replace("<!-- studio-hotkeys -->", include_str!("../../templates/hotkeys.html"))
            .replace("/* hotkeys.css */", include_str!("../../static/css/hotkeys.css"))
    }).as_bytes()
}
async fn dispatch(
    mut request: HttpRequest,
    policy: &AuthPolicy,
    handler: &dyn RequestHandler,
) -> HttpResponse {
    if request.method == "GET" {
        let asset = match request.path.as_str() {
            "/" | "/director.html" => Some(("text/html; charset=utf-8", console_html())),
            "/static/js/modules/app-hotkeys.js" => Some(("application/javascript; charset=utf-8", include_bytes!("../../static/js/modules/app-hotkeys.js").as_slice())),
            "/static/js/director-console.js" => Some(("application/javascript; charset=utf-8", include_bytes!("../../static/js/director-console.js").as_slice())),
            _ => None,
        };
        if let Some((content_type, body)) = asset {
            return HttpResponse { status: 200, headers: vec![
                ("Content-Type".into(), content_type.into()),
                ("Cache-Control".into(), "no-store".into()),
                ("Content-Security-Policy".into(), "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'".into()),
            ], body: body.to_vec() };
        }
    }
    if request.method == "GET" && request.path == "/auth" {
        return HttpResponse {status:200,headers:vec![("Content-Type".into(),"text/html; charset=utf-8".into()),("Cache-Control".into(),"no-store".into()),("Content-Security-Policy".into(),"default-src 'none'; script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'".into())],body:br#"<!doctype html><meta charset="utf-8"><title>Director login</title><form id="login"><label>Operator token <input id="token" type="password" autocomplete="off"></label><button>Sign in</button></form><p id="status"></p><script>document.getElementById('login').onsubmit=async(e)=>{e.preventDefault();const i=document.getElementById('token');const token=i.value;i.value='';const r=await fetch('/auth/session',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token})});document.getElementById('status').textContent=r.ok?'Signed in':'Sign-in failed';};</script>"#.to_vec()};
    }
    if request.method == "POST" && request.path == "/auth/session" {
        if !policy.validate_console_origin(header(&request.headers, "origin"), false) {
            return failure(403);
        }
        let login: Login = match serde_json::from_slice(&request.body) {
            Ok(v) => v,
            Err(_) => return failure(400),
        };
        if !policy.verify_operator_login(&login.token) {
            return failure(401);
        }
        let mut response = HttpResponse::empty(204);
        response
            .headers
            .push(("Set-Cookie".into(), policy.session_cookie_header()));
        response
            .headers
            .push(("Cache-Control".into(), "no-store".into()));
        return response;
    }
    let (role, principal) = match policy.authenticate_http_principal(&request.headers) {
        Some(role) => role,
        None => return failure(401),
    };
    let origin = header(&request.headers, "origin");
    if (origin.is_none() && !request.headers.contains_key("authorization")
        && !(request.method == "GET" && header(&request.headers, "sec-fetch-site") == Some("same-origin")))
        || (origin.is_some() && matches!(role, Role::Supervisor | Role::Recognition))
    {
        return failure(403);
    }
    let allowed = match (request.method.as_str(), request.path.as_str()) {
        ("GET", "/health") => &[Role::Operator, Role::Supervisor, Role::Recognition][..],
        ("GET", "/ready") => &[Role::Operator, Role::Supervisor][..],
        _ => handler.allowed_roles(&request.method, &request.path),
    };
    if check_route_role(role, allowed).is_err() {
        return failure(403);
    }
    // Handler declarations may narrow but cannot widen the credential's protocol scope.
    if !protocol_scope(role, &request.method, &request.path) {
        return failure(403);
    }
    if matches!((request.method.as_str(), request.path.as_str()), ("GET", "/api/control/fence") | ("POST", "/api/proposals" | "/api/control/watch"))
        && !principal.as_ref().map_or(false, |p| p.active) { return failure(403); }
    request.recognition_principal = principal;
    request.role = Some(role);
    if request.method == "GET" && (request.path == "/health" || request.path == "/ready") {
        return HttpResponse::json(200, serde_json::json!({"ok":true}));
    }
    handler.handle(request).await
}
fn protocol_scope(role: Role, method: &str, path: &str) -> bool {
    match role {
        Role::Bridge => false,
        Role::Operator => path != "/api/control/recognition_session/rotate",
        Role::Supervisor => matches!(
            (method, path),
            ("GET", "/health" | "/ready")
                | (
                    "POST",
                    "/api/control/disarm" | "/api/control/recognition_session/rotate"
                )
        ),
        Role::Recognition => {
            (method == "GET"
                && (path == "/health"
                    || path == "/api/control/fence"
                    || path == "/api/actions"
                    || path.starts_with("/api/actions/")
                    || path.starts_with("/api/observations/")))
                || (method == "POST"
                    && (path == "/api/proposals" || path == "/api/control/watch"
                        || (path.starts_with("/api/actions/") && path.ends_with("/result"))))
        }
    }
}

/// Handshake parsing may have consumed the start of a WebSocket frame. Replay
/// every byte to tungstenite rather than implementing an upgrade or frame parser.
struct PrefixedStream {
    prefix: Bytes,
    stream: TcpStream,
}
impl AsyncRead for PrefixedStream {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        out: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        if !self.prefix.is_empty() {
            let n = self.prefix.len().min(out.remaining());
            out.put_slice(&self.prefix[..n]);
            self.prefix.advance(n);
            Poll::Ready(Ok(()))
        } else {
            Pin::new(&mut self.stream).poll_read(cx, out)
        }
    }
}
impl AsyncWrite for PrefixedStream {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.stream).poll_write(cx, buf)
    }
    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_flush(cx)
    }
    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.stream).poll_shutdown(cx)
    }
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct BridgeAuth {
    r#type: String,
    token: String,
}
async fn bridge(
    stream: TcpStream,
    prefix: Vec<u8>,
    config: &TransportConfig,
    policy: &AuthPolicy,
    handler: &dyn BridgeHandler,
) {
    let ws_config = WebSocketConfig::default()
        .max_message_size(Some(config.max_ws_message_bytes))
        .max_frame_size(Some(config.max_ws_message_bytes));
    let ws = match timeout(
        config.header_timeout,
        accept_async_with_config(
            PrefixedStream {
                prefix: Bytes::from(prefix),
                stream,
            },
            Some(ws_config),
        ),
    )
    .await
    {
        Ok(Ok(ws)) => ws,
        _ => return,
    };
    let (mut writer, mut reader) = ws.split();
    let valid = match timeout(config.bridge_auth_timeout, reader.next()).await {
        Ok(Some(Ok(Message::Text(text)))) => serde_json::from_str::<BridgeAuth>(&text)
            .map_or(false, |a| {
                a.r#type == "auth" && policy.verify_bridge_token(&a.token)
            }),
        _ => false,
    };
    if !valid {
        let _ = timeout(
            config.body_timeout,
            writer.send(Message::Close(Some(CloseFrame {
                code: CloseCode::from(4401),
                reason: "".into(),
            }))),
        )
        .await;
        return;
    }
    if !matches!(
        timeout(
            config.body_timeout,
            writer.send(Message::text(r#"{"type":"auth_ok"}"#))
        )
        .await,
        Ok(Ok(()))
    ) {
        return;
    }
    let (outbound, mut outgoing) = mpsc::channel::<BridgeOutbound>(32);
    let (incoming, inbound) = mpsc::channel::<Message>(32);
    let write = write_bridge(&mut writer,&mut outgoing,&config);
    let read = async {
        while let Some(Ok(message)) = reader.next().await {
            match message {
                Message::Close(_) => break,
                // Tungstenite queues pong responses internally. Wake the independent
                // writer to flush them, without waiting for the application handler.
                Message::Ping(payload) => {
                    if outbound.send(Message::Pong(payload).into()).await.is_err() {
                        break;
                    }
                }
                Message::Pong(_) => {}
                message => {
                    if incoming.send(message).await.is_err() {
                        break;
                    }
                }
            }
        }
    };
    let connection = BridgeConnection {
        outbound: outbound.clone(),
        inbound,
    };
    tokio::select! {_=write=>{},_=read=>{},_=handler.on_connected(connection)=>{}}
}

#[cfg(test)]
mod tests {
    #[derive(Default)]
    struct BackpressureSink {
        ready:bool, parked:bool, waker:Option<std::task::Waker>, messages:Vec<Message>,
    }
    impl futures_util::Sink<Message> for BackpressureSink {
        type Error=();
        fn poll_ready(mut self:Pin<&mut Self>,cx:&mut Context<'_>)->Poll<Result<(),()>> {
            if self.ready {Poll::Ready(Ok(()))} else {self.parked=true;self.waker=Some(cx.waker().clone());Poll::Pending}
        }
        fn start_send(mut self:Pin<&mut Self>,message:Message)->Result<(),()> {self.messages.push(message);Ok(())}
        fn poll_flush(self:Pin<&mut Self>,_:&mut Context<'_>)->Poll<Result<(),()>> {Poll::Ready(Ok(()))}
        fn poll_close(self:Pin<&mut Self>,_:&mut Context<'_>)->Poll<Result<(),()>> {Poll::Ready(Ok(()))}
    }
    #[tokio::test]
    async fn writer_backpressure_cancel_prevents_start_send() {
        let mut sink=BackpressureSink::default();let gate=CommandGate::new();
        let out=BridgeOutbound {message:Message::text("goto"),deadline:None,gate:Some(gate.clone())};
        // Poll once deterministically, retaining the pending future while inspecting
        // the sink through a shared wrapper; no scheduler timing assumptions.
        struct SharedSink(Arc<std::sync::Mutex<BackpressureSink>>);
        impl futures_util::Sink<Message> for SharedSink {
            type Error=();
            fn poll_ready(self:Pin<&mut Self>,cx:&mut Context<'_>)->Poll<Result<(),()>> {Pin::new(&mut *self.0.lock().unwrap()).poll_ready(cx)}
            fn start_send(self:Pin<&mut Self>,m:Message)->Result<(),()> {Pin::new(&mut *self.0.lock().unwrap()).start_send(m)}
            fn poll_flush(self:Pin<&mut Self>,cx:&mut Context<'_>)->Poll<Result<(),()>> {Pin::new(&mut *self.0.lock().unwrap()).poll_flush(cx)}
            fn poll_close(self:Pin<&mut Self>,cx:&mut Context<'_>)->Poll<Result<(),()>> {Pin::new(&mut *self.0.lock().unwrap()).poll_close(cx)}
        }
        sink.ready=false;
        let shared=Arc::new(std::sync::Mutex::new(sink));let mut writer=SharedSink(shared.clone());
        let mut write=Box::pin(write_bridge_outbound(&mut writer,out,Duration::from_secs(2)));
        futures_util::future::poll_fn(|cx| {assert!(write.as_mut().poll(cx).is_pending());Poll::Ready(())}).await;
        assert!(shared.lock().unwrap().parked);
        assert!(gate.try_cancel());
        let waker={let mut s=shared.lock().unwrap();s.ready=true;s.waker.take().unwrap()};waker.wake();
        assert_eq!(write.await,Ok(false));assert!(shared.lock().unwrap().messages.is_empty());
    }
    #[tokio::test]
    async fn writer_commit_vs_cancel_is_strictly_linearizable() {
        let gate=CommandGate::new();assert!(gate.try_commit(None));assert!(!gate.try_cancel());assert!(gate.is_committed());
        let gate=CommandGate::new();assert!(gate.try_cancel());assert!(!gate.try_cancel());assert!(!gate.try_commit(None));assert!(gate.is_cancelled());
        let mut sink=BackpressureSink {ready:true,..Default::default()};
        assert_eq!(write_bridge_outbound(&mut sink,BridgeOutbound {message:Message::text("goto"),deadline:None,gate:Some(gate)},Duration::from_secs(1)).await,Ok(false));
        assert!(sink.messages.is_empty());
        let expired=CommandGate::new();assert!(!expired.try_commit(Some(tokio::time::Instant::now())));assert!(expired.is_cancelled());
    }
    #[tokio::test]
    async fn writer_drops_cancelled_commands_before_socket_write() {
        let (server,client)=tokio::io::duplex(4096);
        let mut writer=tokio_tungstenite::WebSocketStream::from_raw_socket(server,tokio_tungstenite::tungstenite::protocol::Role::Server,None).await;
        let mut reader=tokio_tungstenite::WebSocketStream::from_raw_socket(client,tokio_tungstenite::tungstenite::protocol::Role::Client,None).await;
        let (tx,mut rx)=mpsc::channel(2);
        let gate=CommandGate::new();
        tx.send(BridgeOutbound {message:Message::text("cancelled goto"),deadline:Some(tokio::time::Instant::now()+Duration::from_secs(2)),gate:Some(gate.clone())}).await.unwrap();
        tx.send(Message::text("live marker").into()).await.unwrap();drop(tx);
        assert!(gate.try_cancel());
        write_bridge(&mut writer,&mut rx,&TransportConfig::default()).await;
        assert_eq!(reader.next().await.unwrap().unwrap().into_text().unwrap(),"live marker");
        assert!(timeout(Duration::from_millis(20),reader.next()).await.is_err());
    }

    #[tokio::test]
    async fn writer_drops_expired_commands_before_socket_write() {
        let (server,client)=tokio::io::duplex(4096);
        let mut writer=tokio_tungstenite::WebSocketStream::from_raw_socket(server,tokio_tungstenite::tungstenite::protocol::Role::Server,None).await;
        let mut reader=tokio_tungstenite::WebSocketStream::from_raw_socket(client,tokio_tungstenite::tungstenite::protocol::Role::Client,None).await;
        let (tx,mut rx)=mpsc::channel(2);
        tx.send(BridgeOutbound {message:Message::text("expired goto"),deadline:Some(tokio::time::Instant::now()-Duration::from_millis(1)),gate:None}).await.unwrap();
        tx.send(Message::text("live marker").into()).await.unwrap();drop(tx);
        write_bridge(&mut writer,&mut rx,&TransportConfig::default()).await;
        assert_eq!(reader.next().await.unwrap().unwrap().into_text().unwrap(),"live marker");
        assert!(timeout(Duration::from_millis(20),reader.next()).await.is_err());
    }

    use super::*;
    use crate::auth::test_config;
    use std::sync::atomic::{AtomicUsize, Ordering};
    use tokio_tungstenite::{
        client_async, tungstenite::client::IntoClientRequest, WebSocketStream,
    };

    const CONSOLE: &str = "http://127.0.0.1:35890";
    struct TestHttp {
        calls: AtomicUsize,
    }
    impl RequestHandler for TestHttp {
        fn allowed_roles(&self, method: &str, path: &str) -> &'static [Role] {
            match (method, path) {
                ("POST", "/api/control/arm") => &[Role::Operator],
                ("POST", "/api/control/recognition_session/rotate") => &[Role::Supervisor],
                ("GET", "/api/control/fence") => &[Role::Recognition],
                _ => &[],
            }
        }
        fn handle(&self, req: HttpRequest) -> HandlerFuture<'_, HttpResponse> {
            Box::pin(async move {
                self.calls.fetch_add(1, Ordering::SeqCst);
                assert!(req.role.is_some());
                HttpResponse::json(200, serde_json::json!({"handled":true}))
            })
        }
    }
    struct TestBridge {
        connected: AtomicUsize,
        messages: AtomicUsize,
    }
    impl BridgeHandler for TestBridge {
        fn on_connected(&self, connection: BridgeConnection) -> HandlerFuture<'_, ()> {
            Box::pin(async move {
                self.connected.fetch_add(1, Ordering::SeqCst);
                let BridgeConnection {
                    outbound,
                    mut inbound,
                } = connection;
                // A server-initiated message must reach the client while this
                // handler waits for an ACK from the independently polled reader.
                if outbound.send(Message::text("server_push").into()).await.is_err() {
                    return;
                }
                while let Some(message) = inbound.recv().await {
                    self.messages.fetch_add(1, Ordering::SeqCst);
                    if let Message::Text(text) = message {
                        if outbound
                            .send(Message::text(format!("echo:{text}")).into())
                            .await
                            .is_err()
                        {
                            return;
                        }
                    }
                }
            })
        }
    }
    struct Fixture {
        server: RunningServer,
        http: Arc<TestHttp>,
        bridge: Arc<TestBridge>,
    }
    impl Fixture {
        async fn start() -> Self {
            Self::with_config(TransportConfig::default()).await
        }
        async fn with_config(mut config: TransportConfig) -> Self {
            config.bind_addr = SocketAddr::from(([127, 0, 0, 1], 0));
            let http = Arc::new(TestHttp {
                calls: AtomicUsize::new(0),
            });
            let bridge = Arc::new(TestBridge {
                connected: AtomicUsize::new(0),
                messages: AtomicUsize::new(0),
            });
            let server = TransportServer::start(
                config,
                Arc::new(AuthPolicy::new(test_config()).unwrap()),
                http.clone(),
                bridge.clone(),
            )
            .await
            .unwrap();
            assert_ne!(server.addr.port(), 0);
            Self {
                server,
                http,
                bridge,
            }
        }
        async fn raw(&self, request: &[u8]) -> Vec<u8> {
            timeout(Duration::from_secs(3), async {
                let mut stream = TcpStream::connect(self.server.addr).await.unwrap();
                stream.write_all(request).await.unwrap();
                let mut response = Vec::new();
                stream.read_to_end(&mut response).await.unwrap();
                response
            })
            .await
            .expect("bounded HTTP exchange")
        }
        async fn request(
            &self,
            method: &str,
            path: &str,
            headers: &[(&str, String)],
            body: &[u8],
        ) -> Vec<u8> {
            let mut request = format!(
                "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: {}\r\n",
                body.len()
            );
            for (key, value) in headers {
                request.push_str(key);
                request.push_str(": ");
                request.push_str(value);
                request.push_str("\r\n");
            }
            request.push_str("\r\n");
            let mut request = request.into_bytes();
            request.extend_from_slice(body);
            self.raw(&request).await
        }
        async fn ws(&self, origin: Option<&str>) -> WebSocketStream<TcpStream> {
            let mut request = format!("ws://{}/ws/ppt_bridge", self.server.addr)
                .into_client_request()
                .unwrap();
            request
                .headers_mut()
                .insert("host", HeaderValue::from_static("127.0.0.1"));
            if let Some(origin) = origin {
                request
                    .headers_mut()
                    .insert("origin", origin.parse().unwrap());
            }
            let stream = TcpStream::connect(self.server.addr).await.unwrap();
            timeout(Duration::from_secs(2), client_async(request, stream))
                .await
                .unwrap()
                .unwrap()
                .0
        }
    }
    fn status(response: &[u8]) -> u16 {
        std::str::from_utf8(response)
            .unwrap()
            .split_whitespace()
            .nth(1)
            .unwrap()
            .parse()
            .unwrap()
    }
    fn response_header(response: &[u8], name: &str) -> Option<String> {
        std::str::from_utf8(response)
            .unwrap()
            .split("\r\n\r\n")
            .next()
            .unwrap()
            .lines()
            .filter_map(|line| line.split_once(':'))
            .find(|(key, _)| key.eq_ignore_ascii_case(name))
            .map(|(_, value)| value.trim().into())
    }
    fn bearer(letter: &str) -> (&'static str, String) {
        ("Authorization", format!("Bearer {}", letter.repeat(32)))
    }

    #[tokio::test]
    async fn framing_limits_smuggling_and_host_rejection() {
        let mut f = Fixture::start().await;
        let oversized = format!(
            "GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nX-Pad: {}\r\n\r\n",
            "x".repeat(17000)
        );
        assert_eq!(status(&f.raw(oversized.as_bytes()).await), 431);
        for (request,expected) in [
            ("POST /health HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n",501),
            ("POST /health HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\ncontent-length: 0\r\n\r\n",400),
            ("POST /health HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1048577\r\n\r\n",413),
            ("POST /auth/session HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 2049\r\n\r\n",413),
            ("GET /health HTTP/1.1\r\nHost: evil.example\r\n\r\n",403),
            ("GET /health HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n",400),
            ("not a valid request\r\n\r\n",400),
            ("POST /health HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: +1\r\n\r\n",400),
            ("POST /health HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1,1\r\n\r\n",400),
            ("GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\nHost: evil\r\n\r\n",400),
        ] {assert_eq!(status(&f.raw(request.as_bytes()).await),expected);}
        assert_eq!(f.http.calls.load(Ordering::SeqCst), 0);
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn http_header_count_and_absolute_timeouts() {
        let config = TransportConfig {
            header_timeout: Duration::from_millis(80),
            body_timeout: Duration::from_millis(80),
            ..Default::default()
        };
        let mut f = Fixture::with_config(config).await;
        let mut many = "GET /health HTTP/1.1\r\nHost: 127.0.0.1\r\n".to_owned();
        for index in 0..65 {
            many.push_str(&format!("X-{index}: x\r\n"));
        }
        many.push_str("\r\n");
        assert_eq!(status(&f.raw(many.as_bytes()).await), 431);
        assert_eq!(status(&f.raw(b"GET /health HTTP/1.1\r\nHost:").await), 408);
        assert_eq!(status(&f.raw(b"POST /auth/session HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: http://127.0.0.1:35890\r\nContent-Length: 10\r\n\r\nx").await),408);
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn login_cookie_and_origin_precedes_credentials() {
        let mut f = Fixture::start().await;
        assert_eq!(status(&f.request("GET", "/health", &[], b"").await), 401);
        assert_eq!(
            status(
                &f.request(
                    "GET",
                    &format!("/health?token={}", "o".repeat(32)),
                    &[],
                    b""
                )
                .await
            ),
            401
        );
        let auth_page = f.request("GET", "/auth", &[], b"").await;
        assert_eq!(status(&auth_page), 200);
        assert_eq!(
            response_header(&auth_page, "Cache-Control").as_deref(),
            Some("no-store")
        );
        let login = serde_json::to_vec(&serde_json::json!({"token":"o".repeat(32)})).unwrap();
        let response = f
            .request(
                "POST",
                "/auth/session",
                &[("Origin", CONSOLE.into())],
                &login,
            )
            .await;
        assert_eq!(status(&response), 204);
        let cookie = response_header(&response, "Set-Cookie").expect("login sets cookie");
        assert!(cookie.contains("HttpOnly"));
        assert!(cookie.contains("SameSite=Strict"));
        assert!(cookie.contains("Path=/"));
        assert!(!cookie.to_lowercase().contains("domain="));
        let cookie = cookie.split(';').next().unwrap().to_owned();
        assert_eq!(
            status(
                &f.request(
                    "GET",
                    "/health",
                    &[("Origin", CONSOLE.into()), ("Cookie", cookie.clone())],
                    b""
                )
                .await
            ),
            200
        );
        for origin in [
            "http://localhost:35891",
            "http://127.0.0.1:35891",
            "http://127.0.0.1:35890.evil",
        ] {
            for credential in [("Cookie", cookie.clone()), bearer("o")] {
                assert_eq!(
                    status(
                        &f.request(
                            "GET",
                            "/health",
                            &[("Origin", origin.into()), credential],
                            b""
                        )
                        .await
                    ),
                    403
                );
            }
            assert_eq!(
                status(
                    &f.request("GET", "/health", &[("Origin", origin.into())], b"")
                        .await
                ),
                403
            );
            assert_eq!(
                status(
                    &f.request(
                        "POST",
                        "/auth/session",
                        &[("Origin", origin.into())],
                        &login
                    )
                    .await
                ),
                403
            );
        }
        assert_eq!(
            status(
                &f.request(
                    "POST",
                    "/auth/session",
                    &[("Origin", CONSOLE.into())],
                    br#"{"token":"wrong"}"#
                )
                .await
            ),
            401
        );
        assert_eq!(
            status(&f.request("POST", "/auth/session", &[], &login).await),
            403
        );
        assert_eq!(
            status(
                &f.request("GET", "/health", &[("Cookie", cookie)], b"")
                    .await
            ),
            403
        );
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn console_assets_and_same_origin_cookie_get() {
        let mut f = Fixture::start().await;
        for path in ["/", "/director.html", "/static/js/director-console.js?v=20261212hk1", "/static/js/modules/app-hotkeys.js?v=20261212hk1"] {
            let r = f.request("GET", path, &[], b"").await;
            assert_eq!(status(&r), 200);
            assert_eq!(response_header(&r, "Cache-Control").as_deref(), Some("no-store"));
            assert_eq!(response_header(&r, "Content-Security-Policy").as_deref(), Some("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'"));
        }
        let login = serde_json::to_vec(&serde_json::json!({"token":"o".repeat(32)})).unwrap();
        let r = f.request("POST", "/auth/session", &[("Origin", CONSOLE.into())], &login).await;
        assert_eq!(status(&r), 204);
        let cookie = response_header(&r, "Set-Cookie").unwrap().split(';').next().unwrap().to_owned();
        for (method, site, expected) in [("GET", Some("same-origin"), 200), ("GET", Some("cross-site"), 403), ("GET", None, 403), ("POST", Some("same-origin"), 403)] {
            let mut headers = vec![("Cookie", cookie.clone())];
            if let Some(site) = site { headers.push(("Sec-Fetch-Site", site.into())); }
            assert_eq!(status(&f.request(method, "/health", &headers, b"").await), expected);
        }
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn role_matrix_and_unlisted_routes_fail_closed() {
        let mut f = Fixture::start().await;
        for (token, health, ready, arm, rotate, fence) in [
            ("o", 200, 200, 200, 403, 403),
            ("s", 200, 200, 403, 200, 403),
            ("r", 200, 403, 403, 403, 200),
            ("b", 401, 401, 401, 401, 401),
        ] {
            for (method, path, expected) in [
                ("GET", "/health", health),
                ("GET", "/ready", ready),
                ("POST", "/api/control/arm", arm),
                ("POST", "/api/control/recognition_session/rotate", rotate),
                ("GET", "/api/control/fence", fence),
            ] {
                assert_eq!(
                    status(&f.request(method, path, &[bearer(token)], b"").await),
                    expected,
                    "method {method}, path {path}"
                );
            }
            let expected = if token == "b" { 401 } else { 403 };
            assert_eq!(
                status(&f.request("GET", "/unlisted", &[bearer(token)], b"").await),
                expected
            );
        }
        assert_eq!(f.http.calls.load(Ordering::SeqCst), 3);
        for token in ["s", "r"] {
            assert_eq!(
                status(
                    &f.request(
                        "GET",
                        "/health",
                        &[bearer(token), ("Origin", CONSOLE.into())],
                        b""
                    )
                    .await
                ),
                403
            );
        }
        f.server.shutdown().await.unwrap();
    }
    async fn next(ws: &mut WebSocketStream<TcpStream>) -> Message {
        timeout(Duration::from_secs(2), ws.next())
            .await
            .expect("bounded WS exchange")
            .expect("WS open")
            .expect("valid RFC 6455 message")
    }
    #[tokio::test]
    async fn bridge_auth_wrong_operator_missing_timeout_and_oversized_never_attach() {
        let config = TransportConfig {
            bridge_auth_timeout: Duration::from_millis(100),
            max_ws_message_bytes: 1024,
            ..Default::default()
        };
        let mut f = Fixture::with_config(config).await;
        for auth in [
            Some(serde_json::json!({"type":"auth","token":"wrong"}).to_string()),
            Some(serde_json::json!({"type":"auth","token":"o".repeat(32)}).to_string()),
            Some(serde_json::json!({"type":"auth"}).to_string()),
            Some(
                serde_json::json!({"type":"auth","token":"b".repeat(32),"extra":true}).to_string(),
            ),
            Some("x".repeat(2048)),
            None,
        ] {
            let mut ws = f.ws(Some("http://localhost:35891")).await;
            if let Some(auth) = auth {
                ws.send(Message::text(auth)).await.unwrap();
            }
            match next(&mut ws).await {
                Message::Close(Some(close)) => assert_eq!(u16::from(close.code), 4401),
                _ => panic!("unauthenticated bridge must close with 4401"),
            }
            assert_eq!(f.bridge.connected.load(Ordering::SeqCst), 0);
        }
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn dedicated_bridge_token_and_concurrent_bidirectional_messages() {
        let mut f = Fixture::start().await;
        let mut ws = f.ws(Some("http://localhost:35891")).await;
        ws.send(Message::text(
            serde_json::json!({"type":"auth","token":"b".repeat(32)}).to_string(),
        ))
        .await
        .unwrap();
        let auth = next(&mut ws).await.into_text().unwrap();
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&auth).unwrap(),
            serde_json::json!({"type":"auth_ok"})
        );
        let (mut writer, mut reader) = ws.split();
        let send = async {
            for index in 0..16 {
                writer
                    .send(Message::text(format!("ack-{index}")))
                    .await
                    .unwrap();
            }
        };
        let receive = async {
            let mut pushed = false;
            let mut echoed = 0;
            while !pushed || echoed < 16 {
                let message = reader.next().await.unwrap().unwrap();
                let text = message.into_text().unwrap();
                if text == "server_push" {
                    pushed = true;
                } else {
                    assert_eq!(text, format!("echo:ack-{echoed}"));
                    echoed += 1;
                }
            }
        };
        timeout(Duration::from_secs(2), async {
            tokio::join!(send, receive);
        })
        .await
        .expect("writer and reader must not deadlock");
        assert_eq!(f.bridge.connected.load(Ordering::SeqCst), 1);
        assert_eq!(f.bridge.messages.load(Ordering::SeqCst), 16);
        writer.send(Message::Close(None)).await.unwrap();
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn bridge_foreign_origin_rejected_before_upgrade() {
        let mut f = Fixture::start().await;
        let response=f.raw(b"GET /ws/ppt_bridge HTTP/1.1\r\nHost: 127.0.0.1\r\nOrigin: http://evil.example\r\nConnection: Upgrade\r\nUpgrade: websocket\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n").await;
        assert_eq!(status(&response), 403);
        assert_eq!(f.bridge.connected.load(Ordering::SeqCst), 0);
        f.server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn refuses_non_loopback_binding() {
        let config = TransportConfig {
            bind_addr: SocketAddr::from(([0, 0, 0, 0], 0)),
            ..Default::default()
        };
        let result = TransportServer::start(
            config,
            Arc::new(AuthPolicy::new(test_config()).unwrap()),
            Arc::new(TestHttp {
                calls: AtomicUsize::new(0),
            }),
            Arc::new(TestBridge {
                connected: AtomicUsize::new(0),
                messages: AtomicUsize::new(0),
            }),
        )
        .await;
        assert!(matches!(result,Err(e) if e.kind()==io::ErrorKind::InvalidInput));
    }
}
