//! Four fixed UDP slots. Untrusted handshakes never replace a live publisher.
use crate::{
    domain_api::DirectorApp, lan_cast_backend::LanCastBackend, session_pool::ReceiverBackend,
};
use serde_json::{json, Value};
use std::{
    io,
    net::{Ipv4Addr, SocketAddr},
    sync::{Arc, Mutex, Weak},
    time::{Duration, Instant},
};
use tokio::{net::UdpSocket, sync::mpsc, task::JoinHandle};
#[derive(Clone)]
pub struct CastIngressConfig {
    pub bind_ip: Ipv4Addr,
    pub base_port: u16,
    pub slots: [String; 4],
}
impl Default for CastIngressConfig {
    fn default() -> Self {
        Self {
            bind_ip: Ipv4Addr::UNSPECIFIED,
            base_port: 22118,
            slots: ["win_1", "win_2", "win_3", "win_4"].map(String::from),
        }
    }
}
impl CastIngressConfig {
    pub fn validate(&self) -> io::Result<()> {
        if !(1..=65532).contains(&self.base_port)
            || !(self.bind_ip.is_unspecified() || allowed_ip(self.bind_ip))
            || self
                .slots
                .iter()
                .any(|s| !crate::overlay_store::safe_source_id(s))
            || (0..4).any(|i| (i + 1..4).any(|j| self.slots[i] == self.slots[j]))
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid_cast_config",
            ));
        }
        Ok(())
    }
}
struct Control {
    generation: u64,
    passphrase: Option<String>,
    ids: Vec<u64>,
}
pub struct CastIngress {
    config: CastIngressConfig,
    control: Arc<Mutex<Control>>,
    status: Arc<Mutex<[Value; 4]>>,
    tasks: Mutex<Vec<JoinHandle<()>>>,
    backend: Arc<LanCastBackend>,
    director: Weak<DirectorApp>,
}
impl CastIngress {
    pub async fn start(
        config: CastIngressConfig,
        backend: Arc<LanCastBackend>,
        director: Weak<DirectorApp>,
        passphrase: Option<String>,
    ) -> io::Result<Self> {
        config.validate()?;
        if passphrase.as_deref().map_or(false, |p| {
            !crate::lan_cast_backend::valid_passphrase(p) || p.is_empty()
        }) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid_cast_passphrase",
            ));
        }
        // Nothing is spawned until all four sockets have bound successfully.
        let mut sockets = Vec::new();
        for i in 0..4 {
            sockets.push(Arc::new(
                UdpSocket::bind((config.bind_ip, config.base_port + i)).await?,
            ));
        }
        let control = Arc::new(Mutex::new(Control {
            generation: 0,
            passphrase,
            ids: vec![],
        }));
        let status = Arc::new(Mutex::new(std::array::from_fn(
            |i| json!({"slot":i+1,"source_id":config.slots[i],"active":false,"peer_ip":null,"alias":null,"status":"waiting"}),
        )));
        let mut tasks = vec![];
        for (i, socket) in sockets.into_iter().enumerate() {
            tasks.push(tokio::spawn(slot_loop(
                i,
                socket,
                config.slots[i].clone(),
                backend.clone(),
                director.clone(),
                control.clone(),
                status.clone(),
            )));
        }
        Ok(Self {
            config,
            control,
            status,
            tasks: Mutex::new(tasks),
            backend,
            director,
        })
    }
    pub fn set_passphrase(&self, passphrase: Option<String>) -> Result<(), String> {
        if passphrase.as_deref().map_or(false, |p| {
            !crate::lan_cast_backend::valid_passphrase(p) || p.is_empty()
        }) {
            return Err("invalid_cast_passphrase".into());
        }
        let (ids, active) = {
            let mut c = self.control.lock().unwrap_or_else(|e| e.into_inner());
            c.generation += 1;
            c.passphrase = passphrase;
            let active = self
                .director
                .upgrade()
                .map(|app| {
                    self.config
                        .slots
                        .iter()
                        .filter_map(|source| {
                            app.pool
                                .active_session(source)
                                .filter(|(backend, _, _)| {
                                    *backend == crate::session_pool::BackendKind::LanCast
                                })
                                .map(|(_, id, _)| (source.clone(), id))
                        })
                        .collect::<Vec<_>>()
                })
                .unwrap_or_default();
            (std::mem::take(&mut c.ids), active)
        };
        if let Some(app) = self.director.upgrade() {
            for (source, id) in active {
                let _ = app.pool.disconnect_if_current(&source, id);
            }
        }
        for id in ids {
            let _ = self.backend.stop_session(id);
        }
        for slot in self
            .status
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .iter_mut()
        {
            slot["active"] = json!(false);
            slot["peer_ip"] = Value::Null;
            slot["status"] = json!("disconnected");
        }
        Ok(())
    }
    pub fn status(&self) -> Value {
        let c = self.control.lock().unwrap_or_else(|e| e.into_inner());
        let ips = collect_local_lan_ips(self.config.bind_ip);
        let mut slots = self.status.lock().unwrap_or_else(|e| e.into_inner()).clone();
        for (slot_index, slot) in slots.iter_mut().enumerate() {
            slot["port"] = json!(self.config.base_port + slot_index as u16);
        }
        json!({"available":true,"enabled":true,"base_port":self.config.base_port,"lan_ips":ips,"passphrase_configured":c.passphrase.is_some(),"slots":slots})
    }
}
impl Drop for CastIngress {
    fn drop(&mut self) {
        for task in self
            .tasks
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .drain(..)
        {
            task.abort();
        }
        let _ = self.set_passphrase(None);
    }
}
struct Peer {
    id: u64,
    addr: SocketAddr,
    relay: UdpSocket,
    codec: SocketAddr,
    started: Instant,
    last: Instant,
    generation: u64,
    backend: Arc<LanCastBackend>,
    control: Arc<Mutex<Control>>,
    server_id: Option<[u8; 4]>,
    director: Weak<DirectorApp>,
    source: String,
}
impl Drop for Peer {
    fn drop(&mut self) {
        self.control
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .ids
            .retain(|id| *id != self.id);
        if let Some(app) = self.director.upgrade() {
            let _ = app.pool.disconnect_if_current(&self.source, self.id);
        }
        let _ = self.backend.stop_session(self.id);
    }
}
fn advertised_ip(ip: Ipv4Addr, bind_ip: Ipv4Addr) -> bool {
    (ip.is_private() && !ip.is_loopback()) || (bind_ip.is_loopback() && ip == Ipv4Addr::LOCALHOST)
}
fn collect_local_lan_ips(bind_ip: Ipv4Addr) -> Vec<String> {
    if bind_ip.is_loopback() {
        return vec![Ipv4Addr::LOCALHOST.to_string()];
    }
    if !bind_ip.is_unspecified() {
        return if advertised_ip(bind_ip, bind_ip) {
            vec![bind_ip.to_string()]
        } else {
            vec![]
        };
    }
    #[cfg(windows)]
    {
        let ips = collect_windows_lan_ips();
        if !ips.is_empty() {
            return ips;
        }
    }
    let mut ips = Vec::new();
    for probe_target in [
        Ipv4Addr::new(192, 168, 0, 1),
        Ipv4Addr::new(10, 0, 0, 1),
        Ipv4Addr::new(172, 16, 0, 1),
    ] {
        if let Ok(probe) = std::net::UdpSocket::bind((Ipv4Addr::UNSPECIFIED, 0)) {
            if probe.connect((probe_target, 9)).is_ok() {
                if let Ok(SocketAddr::V4(addr)) = probe.local_addr() {
                    let ip = *addr.ip();
                    if advertised_ip(ip, bind_ip) {
                        let s = ip.to_string();
                        if !ips.contains(&s) {
                            ips.push(s);
                        }
                    }
                }
            }
        }
    }
    ips
}
#[cfg(windows)]
fn is_virtual_adapter(friendly: &str, desc: &str) -> bool {
    let combined = format!("{friendly} {desc}").to_ascii_lowercase();
    [
        "vmware",
        "virtualbox",
        "vbox",
        "hyper-v",
        "vethernet",
        "wsl",
        "meta",
        "clash",
        "mihomo",
        "wintun",
        "wireguard",
        "tailscale",
        "zerotier",
        "openvpn",
        "loopback",
        "tunnel",
        "bluetooth",
    ]
    .iter()
    .any(|kw| combined.contains(kw))
}
#[cfg(windows)]
pub(crate) fn collect_windows_lan_ips() -> Vec<String> {
    use windows::Win32::Foundation::{ERROR_BUFFER_OVERFLOW, NO_ERROR};
    use windows::Win32::NetworkManagement::IpHelper::{
        GetAdaptersAddresses, GAA_FLAG_INCLUDE_GATEWAYS, IF_TYPE_ETHERNET_CSMACD,
        IF_TYPE_IEEE80211, IF_TYPE_SOFTWARE_LOOPBACK, IF_TYPE_TUNNEL, IP_ADAPTER_ADDRESSES_LH,
    };
    use windows::Win32::NetworkManagement::Ndis::IfOperStatusUp;
    use windows::Win32::Networking::WinSock::{AF_INET, SOCKADDR_IN};

    let mut size: u32 = 32 * 1024;
    let mut buf = vec![0u8; size as usize];
    for _ in 0..3 {
        let rc = unsafe {
            GetAdaptersAddresses(
                AF_INET.0 as u32,
                GAA_FLAG_INCLUDE_GATEWAYS,
                None,
                Some(buf.as_mut_ptr() as *mut IP_ADAPTER_ADDRESSES_LH),
                &mut size,
            )
        };
        if rc == NO_ERROR.0 {
            break;
        }
        if rc == ERROR_BUFFER_OVERFLOW.0 && size > 0 {
            buf.resize(size as usize, 0);
            continue;
        }
        return Vec::new();
    }

    let mut candidates: Vec<((bool, bool, bool, u32, u32), String)> = Vec::new();
    let mut cur = buf.as_ptr() as *const IP_ADAPTER_ADDRESSES_LH;
    while !cur.is_null() {
        let adapter = unsafe { &*cur };
        if adapter.OperStatus == IfOperStatusUp
            && adapter.IfType != IF_TYPE_SOFTWARE_LOOPBACK
            && adapter.IfType != IF_TYPE_TUNNEL
        {
            let friendly = if !adapter.FriendlyName.is_null() {
                unsafe { adapter.FriendlyName.to_string().unwrap_or_default() }
            } else {
                String::new()
            };
            let desc = if !adapter.Description.is_null() {
                unsafe { adapter.Description.to_string().unwrap_or_default() }
            } else {
                String::new()
            };
            let virtual_nic = is_virtual_adapter(&friendly, &desc);
            let has_gateway = !adapter.FirstGatewayAddress.is_null();
            let physical_type = matches!(
                adapter.IfType,
                IF_TYPE_ETHERNET_CSMACD | IF_TYPE_IEEE80211
            );
            let metric = adapter.Ipv4Metric;
            let mut unicast = adapter.FirstUnicastAddress;
            while !unicast.is_null() {
                let ua = unsafe { &*unicast };
                let sa = ua.Address.lpSockaddr;
                if !sa.is_null() && unsafe { (*sa).sa_family } == AF_INET {
                    let sin = unsafe { &*(sa as *const SOCKADDR_IN) };
                    let raw = unsafe { sin.sin_addr.S_un.S_addr };
                    let ip = Ipv4Addr::from(u32::from_be(raw));
                    if advertised_ip(ip, Ipv4Addr::UNSPECIFIED) {
                        candidates.push((
                            (virtual_nic, !has_gateway, !physical_type, metric, u32::from(ip)),
                            ip.to_string(),
                        ));
                    }
                }
                unicast = ua.Next;
            }
        }
        cur = adapter.Next;
    }

    candidates.sort_by_key(|(key, _)| *key);
    let mut ips = Vec::new();
    for (_, ip) in candidates {
        if !ips.contains(&ip) {
            ips.push(ip);
        }
    }
    ips
}
fn allowed_ip(ip: Ipv4Addr) -> bool {
    ip.is_private() || ip.is_loopback()
}
fn induction(p: &[u8]) -> bool {
    p.len() >= 64 && p[..4] == [0x80, 0, 0, 0] && p[36..40] == [0, 0, 0, 1]
}
fn conclusion(p: &[u8]) -> bool {
    p.len() >= 64 && p[..4] == [0x80, 0, 0, 0] && p[36..40] == [0xFF, 0xFF, 0xFF, 0xFF]
}
fn srt_rejection(p: &[u8]) -> bool {
    if p.len() < 64 || p[..4] != [0x80, 0, 0, 0] { return false; }
    let hs_type = u32::from_be_bytes([p[36], p[37], p[38], p[39]]);
    (1000..2000).contains(&hs_type)
}
fn matches_peer(p: &Peer, addr: SocketAddr, packet: &[u8]) -> bool {
    if p.addr != addr { return false; }
    let dest = packet.get(12..16);
    if conclusion(packet) && dest == Some(&[0, 0, 0, 0][..]) { return true; }
    p.server_id.as_ref().map_or(true, |id| dest == Some(id.as_slice()))
}
async fn decoder_packet(peer: &Option<Peer>, buf: &mut [u8]) -> io::Result<(usize, SocketAddr)> {
    match peer {
        Some(p) => p.relay.recv_from(buf).await,
        None => std::future::pending().await,
    }
}
fn log_slot(event: &str, index: usize, source: &str) {
    eprintln!("{}", json!({"event":event,"slot":index+1,"source_id":source}));
}
async fn slot_loop(
    index: usize,
    public: Arc<UdpSocket>,
    source: String,
    backend: Arc<LanCastBackend>,
    director: Weak<DirectorApp>,
    control: Arc<Mutex<Control>>,
    status: Arc<Mutex<[Value; 4]>>,
) {
    let mut active: Option<Peer> = None;
    let mut candidate: Option<Peer> = None;
    let (events, mut rx) = mpsc::unbounded_channel::<(u64, bool)>();
    let mut last_handshake = Instant::now() - Duration::from_secs(1);
    let mut input = vec![0u8; 65536];
    let mut a_buf = vec![0u8; 65536];
    let mut c_buf = vec![0u8; 65536];
    let mut tick = tokio::time::interval(Duration::from_millis(50));
    loop {
        tokio::select! {
            _=tick.tick()=>{
                let generation=control.lock().unwrap_or_else(|e|e.into_inner()).generation;
                if candidate.as_ref().map_or(false,|p|p.generation!=generation || p.started.elapsed()>=Duration::from_secs(10) || p.last.elapsed()>=Duration::from_secs(2)) {log_slot("cast_slot_rejected",index,&source);candidate=None;}
                if active.as_ref().map_or(false,|p|p.generation!=generation || p.last.elapsed()>=Duration::from_secs(8)) {
                    log_slot("cast_slot_closed",index,&source);active=None;
                }
                let alias=director.upgrade().and_then(|app|app.pool.inner.registry.snapshot(&source,Instant::now()).map(|s|s.alias));
                status.lock().unwrap_or_else(|e|e.into_inner())[index]=json!({"slot":index+1,"source_id":source,"alias":alias,"active":active.is_some(),"peer_ip":active.as_ref().map(|p|p.addr.ip().to_string()),"status":if active.is_some(){"receiving"}else if candidate.is_some(){"connecting"}else{"disconnected"}});
            },
            Some((id,ready))=rx.recv()=>{
                if ready && candidate.as_ref().map_or(false,|p|p.id==id) {if active.is_some(){log_slot("cast_slot_closed",index,&source);} active=candidate.take();log_slot("cast_slot_promoted",index,&source);}
                else if !ready {
                    if candidate.as_ref().map_or(false,|p|p.id==id){log_slot("cast_slot_rejected",index,&source);candidate=None;}
                    if active.as_ref().map_or(false,|p|p.id==id){log_slot("cast_slot_closed",index,&source);active=None;}
                }
            },
            packet=public.recv_from(&mut input)=>{
                let Ok((len,addr))=packet else {continue};let SocketAddr::V4(v4)=addr else {continue};if !allowed_ip(*v4.ip()){continue;}
                let new_induction=induction(&input[..len]);
                if let Some(p)=candidate.as_mut().filter(|p| p.addr==addr && (new_induction || matches_peer(p, addr, &input[..len]))) {let _=p.relay.send_to(&input[..len],p.codec).await;p.last=Instant::now();continue;}
                if !new_induction {if let Some(p)=active.as_mut().filter(|p| matches_peer(p, addr, &input[..len])) {let _=p.relay.send_to(&input[..len],p.codec).await;p.last=Instant::now();continue;}}
                if !induction(&input[..len]) || candidate.is_some() || last_handshake.elapsed()<Duration::from_millis(500) {continue;}
                last_handshake=Instant::now();
                let Ok(relay)=UdpSocket::bind((Ipv4Addr::LOCALHOST,0)).await else {continue};
                let Ok(probe)=std::net::UdpSocket::bind((Ipv4Addr::LOCALHOST,0)) else {continue};let Ok(codec)=probe.local_addr() else {continue};drop(probe);
                let Some(app)=director.upgrade() else {break};let sink=app.pool.publisher_candidate(&source);let id=sink.session_id;
                let (generation,secret)={let mut c=control.lock().unwrap_or_else(|e|e.into_inner());c.ids.push(id);(c.generation,c.passphrase.clone())};
                let ctrl=control.clone();let weak=director.clone();let source_copy=source.clone();let first=events.clone();let closed=events.clone();let ready_sink=sink.clone();
                if backend.receive_push(id,codec.port(),secret.as_deref(),sink,move |frame, now| {
                    let c=ctrl.lock().unwrap_or_else(|e|e.into_inner());if c.generation!=generation || !c.ids.contains(&id){return false;}
                    let Some(app)=weak.upgrade() else {return false};
                    if app.register_cast_source(&source_copy,index).is_err() || app.pool.promote_publisher(&ready_sink,frame,now).is_err(){return false;}
                    app.output_manager.select_tv2_if_empty(&source_copy);let _=first.send((id,true));true
                },move ||{let _=closed.send((id,false));}).is_err(){control.lock().unwrap_or_else(|e|e.into_inner()).ids.retain(|old|*old!=id);continue;}
                log_slot("cast_candidate_started",index,&source);
                candidate=Some(Peer{id,addr,relay,codec,started:Instant::now(),last:Instant::now(),generation,backend:backend.clone(),control:control.clone(),server_id:None,director:director.clone(),source:source.clone()});
                if let Some(p)=&candidate {let _=p.relay.send_to(&input[..len],codec).await;}
            },
            packet=decoder_packet(&active,&mut a_buf)=>{if let (Ok((n,from)),Some(p))=(packet,&mut active){if from==p.codec {if conclusion(&a_buf[..n]) && a_buf[40..44]!=[0,0,0,0] {p.server_id=Some(a_buf[40..44].try_into().unwrap());}let _=public.send_to(&a_buf[..n],p.addr).await;}}},
            packet=decoder_packet(&candidate,&mut c_buf)=>{if let (Ok((n,from)),Some(p))=(packet,&mut candidate){if from==p.codec {let rejected=srt_rejection(&c_buf[..n]);if conclusion(&c_buf[..n]) && c_buf[40..44]!=[0,0,0,0] {p.server_id=Some(c_buf[40..44].try_into().unwrap());}let _=public.send_to(&c_buf[..n],p.addr).await;if rejected {log_slot("cast_slot_rejected",index,&source);candidate=None;}}}},
        }
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cast_advertised_ips_exclude_loopback_unless_explicitly_bound() {
        for bind in [Ipv4Addr::UNSPECIFIED,Ipv4Addr::new(192,168,1,2)] {
            assert!(!advertised_ip(Ipv4Addr::LOCALHOST,bind));
            assert!(advertised_ip(Ipv4Addr::new(192,168,1,2),bind));
            assert!(!advertised_ip(Ipv4Addr::new(8,8,8,8),bind));
        }
        assert!(advertised_ip(Ipv4Addr::LOCALHOST,Ipv4Addr::LOCALHOST));
        assert_eq!(collect_local_lan_ips(Ipv4Addr::LOCALHOST), vec!["127.0.0.1"]);
        let host_ips = collect_local_lan_ips(Ipv4Addr::UNSPECIFIED);
        eprintln!("detected host_ips={host_ips:?}");
        assert!(!host_ips.is_empty());
        assert!(host_ips.iter().all(|ip| ip != "127.0.0.1" && ip != "198.18.0.1"));
    }
    #[test]
    fn cast_config_and_induction() {
        let mut c = CastIngressConfig::default();
        c.validate().unwrap();
        c.base_port = 65533;
        assert!(c.validate().is_err());
        c.base_port = 1;
        c.slots[1] = c.slots[0].clone();
        assert!(c.validate().is_err());
        assert!(!induction(&[0; 64]));
        let mut concl = [0u8; 64];
        concl[0] = 0x80;
        concl[36..40].copy_from_slice(&[0xFF, 0xFF, 0xFF, 0xFF]);
        assert!(conclusion(&concl));
        assert!(!srt_rejection(&concl));
        let mut rej = [0u8; 64];
        rej[0] = 0x80;
        rej[36..40].copy_from_slice(&1010u32.to_be_bytes());
        assert!(srt_rejection(&rej));
        assert!(!conclusion(&rej));
    }
    #[tokio::test]
    async fn cast_bind_all_or_none() {
        let held = std::net::UdpSocket::bind((Ipv4Addr::LOCALHOST, 0)).unwrap();
        let port = held.local_addr().unwrap().port();
        if port < 2 || port > 65534 {
            return;
        }
        let config = CastIngressConfig {
            bind_ip: Ipv4Addr::LOCALHOST,
            base_port: port - 1,
            ..Default::default()
        };
        let backend =
            Arc::new(LanCastBackend::new("../dist/cast-tools/ffmpeg.exe".into()).unwrap());
        assert!(CastIngress::start(config, backend, Weak::new(), None)
            .await
            .is_err());
        assert!(std::net::UdpSocket::bind((Ipv4Addr::LOCALHOST, port - 1)).is_ok());
    }
}
