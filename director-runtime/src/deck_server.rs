//! Isolated read-only deck origin. Request headers (including cookies) are discarded.
use std::{io, net::SocketAddr, path::{Path,PathBuf}, time::Duration};
use tokio::{io::{AsyncReadExt,AsyncWriteExt},net::{TcpListener,TcpStream},sync::{watch,Semaphore},task::{JoinHandle,JoinSet}};
use std::sync::Arc;
pub struct DeckServer;
pub struct RunningDeckServer {pub addr:SocketAddr, stop:watch::Sender<bool>, task:Option<JoinHandle<()>>}
impl RunningDeckServer {pub async fn shutdown(&mut self)->io::Result<()> {let _=self.stop.send(true);if let Some(t)=self.task.take() {t.await.map_err(io::Error::other)?;}Ok(())}}
impl Drop for RunningDeckServer {fn drop(&mut self) {let _=self.stop.send(true);if let Some(t)=self.task.take() {t.abort();}}}
impl DeckServer {
    pub async fn start(root:impl Into<PathBuf>,addr:SocketAddr)->io::Result<RunningDeckServer> {
        Self::start_with_control_port(root,addr,35890).await
    }
    pub async fn start_with_control_port(root:impl Into<PathBuf>,addr:SocketAddr,control_port:u16)->io::Result<RunningDeckServer> {
        if !addr.ip().is_loopback() {return Err(io::Error::other("loopback_required"));}
        let root=std::fs::canonicalize(root.into())?;
        let listener=TcpListener::bind(addr).await?;let addr=listener.local_addr()?;
        let (stop,mut rx)=watch::channel(false);let permits=Arc::new(Semaphore::new(32));
        let task=tokio::spawn(async move {let mut tasks=JoinSet::new();loop {tokio::select! {
            _=rx.changed()=>break,
            Some(_)=tasks.join_next(),if !tasks.is_empty()=>{},
            pair=listener.accept()=>{let (stream,_)=match pair {Ok(p)=>p,Err(_)=>break};let permit=match permits.clone().try_acquire_owned() {Ok(p)=>p,Err(_)=>continue};let root=root.clone();tasks.spawn(async move {let _permit=permit;let _=tokio::time::timeout(Duration::from_secs(5),serve(stream,root,control_port,addr.port())).await;});}
        }}tasks.abort_all();while tasks.join_next().await.is_some() {}});
        Ok(RunningDeckServer {addr,stop,task:Some(task)})
    }
}
pub fn valid_deck_id(id:&str)->bool {!id.is_empty() && id.bytes().all(|b|b.is_ascii_alphanumeric() || b==b'_' || b==b'-')}
fn decode(path:&str)->Option<String> {let mut out=Vec::new();let mut i=0;let b=path.as_bytes();while i<b.len() {if b[i]==b'%' {let hex=std::str::from_utf8(b.get(i+1..i+3)?).ok()?;out.push(u8::from_str_radix(hex,16).ok()?);i+=3;} else {out.push(b[i]);i+=1;}}String::from_utf8(out).ok()}
fn file(root:&Path,url:&str)->Result<(Vec<u8>,&'static str),u16> {
    let path=decode(url.split('?').next().unwrap_or("")).ok_or(403u16)?;
    if path.contains(['\\','\0',':']) {return Err(403);}
    let rest=path.strip_prefix("/decks/").ok_or(404u16)?;
    let (id,relative)=rest.split_once('/').ok_or(404u16)?;
    if !valid_deck_id(id) || relative.split('/').any(|p|p==".." || p=="." || p.is_empty()) {return Err(403);}
    let mime=match Path::new(relative).extension().and_then(|s|s.to_str()).unwrap_or("") {
        "html"|"htm"=>"text/html; charset=utf-8","js"=>"text/javascript","css"=>"text/css","json"=>"application/json","svg"=>"image/svg+xml","png"=>"image/png","jpg"|"jpeg"=>"image/jpeg","webp"=>"image/webp","gif"=>"image/gif","woff2"=>"font/woff2","ttf"=>"font/ttf","ico"=>"image/x-icon",_=>return Err(403),
    };
    let deck=root.join(id);let mut target=deck.clone();
    for prefix in std::iter::once(deck.clone()).chain(relative.split('/').scan(deck.clone(),|p,c| {p.push(c);Some(p.clone())})) {
        if std::fs::symlink_metadata(prefix).map_err(|_|404u16)?.file_type().is_symlink() {return Err(403);}
    }
    target.push(relative);
    let deck=deck.canonicalize().map_err(|_|404u16)?;let target=target.canonicalize().map_err(|_|404u16)?;
    if !deck.starts_with(root) || !target.starts_with(&deck) || !target.is_file() {return Err(403);}
    let metadata=std::fs::metadata(&target).map_err(|_|404u16)?;if metadata.len()>32*1024*1024 {return Err(413);}
    Ok((std::fs::read(target).map_err(|_|404u16)?,mime))
}
async fn serve(mut stream:TcpStream,root:PathBuf,control_port:u16,deck_port:u16)->io::Result<()> {
    let mut bytes=Vec::new();let mut chunk=[0;1024];
    while !bytes.windows(4).any(|w|w==b"\r\n\r\n") {let n=stream.read(&mut chunk).await?;if n==0 {return Ok(());}bytes.extend_from_slice(&chunk[..n]);if bytes.len()>16384 {return Ok(());}}
    let mut headers=[httparse::EMPTY_HEADER;64];
    let mut request=httparse::Request::new(&mut headers);
    let parsed=matches!(request.parse(&bytes),Ok(httparse::Status::Complete(_)));
    let hosts:Vec<_>=request.headers.iter().filter(|h|h.name.eq_ignore_ascii_case("host")).collect();
    let valid=parsed && request.version==Some(1) && hosts.len()==1 && std::str::from_utf8(hosts[0].value).ok().map_or(false,|host|
        [format!("127.0.0.1:{deck_port}"),format!("localhost:{deck_port}"),format!("[::1]:{deck_port}")].iter().any(|allowed|host.eq_ignore_ascii_case(allowed)));
    if !valid {
        stream.write_all(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").await?;
        return stream.shutdown().await;
    }
    // Cookies are deliberately never inspected, stored or reflected.
    let method=request.method.unwrap_or("");let path=request.path.unwrap_or("");
    let head=method=="HEAD";
    let (status,body,mime)=if !matches!(method,"GET"|"HEAD") {(405,vec![],"text/plain")} else {let path=path.to_owned();match tokio::task::spawn_blocking(move||file(&root,&path)).await {Ok(Ok((b,m)))=>(200,b,m),Ok(Err(s))=>(s,vec![],"text/plain"),Err(_)=>(500,vec![],"text/plain")}};
    let headers=format!("HTTP/1.1 {status} Response\r\nContent-Length: {}\r\nContent-Type: {mime}\r\nX-Content-Type-Options: nosniff\r\nContent-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src ws://127.0.0.1:{control_port} ws://localhost:{control_port}; frame-ancestors 'none'\r\nAllow: GET, HEAD\r\nConnection: close\r\n\r\n",body.len());
    stream.write_all(headers.as_bytes()).await?;if !head {stream.write_all(&body).await?;}stream.shutdown().await
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};

    struct DeckRoot(PathBuf);
    impl DeckRoot {
        fn new() -> Self {
            static NEXT: AtomicU64 = AtomicU64::new(0);
            let path = std::env::temp_dir().join(format!("director-d1-decks-{}-{}", std::process::id(), NEXT.fetch_add(1, Ordering::Relaxed)));
            std::fs::create_dir_all(path.join("demo/assets")).unwrap();
            Self(path)
        }
    }
    impl Drop for DeckRoot {
        fn drop(&mut self) { let _ = std::fs::remove_dir_all(&self.0); }
    }
    async fn request(addr: SocketAddr, method: &str, path: &str, cookie: bool) -> (u16, String, String) {
        tokio::time::timeout(Duration::from_secs(2), async {
            let mut stream = TcpStream::connect(addr).await.unwrap();
            let cookie = if cookie { "Cookie: hongwai_director_session=secret\r\n" } else { "" };
            stream.write_all(format!("{method} {path} HTTP/1.1\r\nHost: localhost:{}\r\n{cookie}Content-Length: 0\r\n\r\n",addr.port()).as_bytes()).await.unwrap();
            let mut bytes = Vec::new();
            stream.read_to_end(&mut bytes).await.unwrap();
            let response = String::from_utf8(bytes).unwrap();
            let (headers, body) = response.split_once("\r\n\r\n").unwrap();
            assert!(!response.contains("secret"));
            assert!(!response.contains("hongwai_director_session"));
            assert!(!headers.to_ascii_lowercase().contains("set-cookie:"));
            assert!(headers.to_ascii_lowercase().contains("x-content-type-options: nosniff"));
            (headers.split_whitespace().nth(1).unwrap().parse().unwrap(), headers.into(), body.into())
        }).await.expect("bounded deck request")
    }
    #[tokio::test]
    async fn strict_unique_host_allowlist() {
        let root=DeckRoot::new();std::fs::write(root.0.join("demo/index.html"),"deck").unwrap();
        let mut server=DeckServer::start(&root.0,([127,0,0,1],0).into()).await.unwrap();
        let port=server.addr.port();
        for (headers,status) in [(format!("Host: localhost:{port}\r\n"),200),(format!("Host: 127.0.0.1:{port}\r\n"),200),(format!("Host: LOCALHOST:{port}\r\n"),200),(format!("Host: [::1]:{port}\r\n"),200),("Host: attacker.example\r\n".into(),403),(String::new(),403),(format!("Host: localhost:{port}\r\nHost: localhost:{port}\r\n"),403)] {
            let mut stream=TcpStream::connect(server.addr).await.unwrap();
            stream.write_all(format!("GET /decks/demo/index.html HTTP/1.1\r\n{headers}\r\n").as_bytes()).await.unwrap();
            let mut response=String::new();stream.read_to_string(&mut response).await.unwrap();
            assert_eq!(response.split_whitespace().nth(1).unwrap(),status.to_string());
        }
        server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn custom_control_port_in_csp() {
        let root=DeckRoot::new();
        std::fs::write(root.0.join("demo/index.html"),"deck").unwrap();
        let mut server=DeckServer::start_with_control_port(&root.0,([127,0,0,1],0).into(),41234).await.unwrap();
        let (_,headers,_)=request(server.addr,"GET","/decks/demo/index.html",false).await;
        let csp=headers.lines().find(|line|line.starts_with("Content-Security-Policy:")).unwrap();
        assert_eq!(csp,"Content-Security-Policy: default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src ws://127.0.0.1:41234 ws://localhost:41234; frame-ancestors 'none'");
        server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn serves_allowlisted_assets_and_head_without_reflecting_cookies() {
        let root = DeckRoot::new();
        let mut server = DeckServer::start(&root.0, ([127,0,0,1],0).into()).await.unwrap();
        for ext in ["html","htm","js","css","json","svg","png","jpg","jpeg","webp","gif","woff2","ttf","ico"] {
            let path = format!("assets/slide.{ext}");
            std::fs::write(root.0.join("demo").join(&path), "fixture asset").unwrap();
            for cookie in [false, true] {
                let get = request(server.addr,"GET",&format!("/decks/demo/{path}?v=1"),cookie).await;
                assert_eq!(get.0,200,"{ext}");
                assert_eq!(get.2,"fixture asset");
                let head = request(server.addr,"HEAD",&format!("/decks/demo/{path}"),cookie).await;
                assert_eq!(head.0,200);
                assert_eq!(head.1,get.1);
                assert!(head.2.is_empty());
            }
        }
        server.shutdown().await.unwrap();
    }
    #[tokio::test]
    async fn rejects_traversal_disallowed_extensions_methods_and_control_routes() {
        let root = DeckRoot::new();
        std::fs::write(root.0.join("outside.html"),"outside").unwrap();
        for ext in ["exe","py","txt"] { std::fs::write(root.0.join(format!("demo/file.{ext}")),"forbidden").unwrap(); }
        let mut server = DeckServer::start(&root.0, ([127,0,0,1],0).into()).await.unwrap();
        for path in ["/decks/demo/../outside.html","/decks/demo/%2e%2e/outside.html","/decks/demo/%2E%2E/outside.html","/decks/demo/..\\outside.html","/decks/demo/%5coutside.html","/decks/demo/file.exe","/decks/demo/file.py","/decks/demo/file.txt"] {
            for method in ["GET","HEAD"] { assert_eq!(request(server.addr,method,path,true).await.0,403,"{method} {path}"); }
        }
        for method in ["POST","PUT","PATCH","DELETE","OPTIONS","TRACE","CONNECT"] {
            assert_eq!(request(server.addr,method,"/decks/demo/index.html",true).await.0,405);
        }
        for path in ["/api/health","/api/presentation/goto","/api/control/status"] {
            assert_eq!(request(server.addr,"GET",path,true).await.0,404);
        }
        server.shutdown().await.unwrap();
    }
}
