//! The LAN service has no operator credentials and cannot submit arbitrary proposals.
//! Device keys and the TLS private key are stored in a separate, current-user DPAPI
//! vault. A successful pairing response is the only disclosure of a new device key.
use crate::credential_vault::CredentialVault;
use crate::domain_api::DirectorApp;
use ring::{
    digest::{digest, SHA256},
    rand::{SecureRandom, SystemRandom},
};
use rustls::{
    pki_types::{CertificateDer, PrivatePkcs8KeyDer},
    ServerConfig,
};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, HashSet, VecDeque},
    net::{Ipv4Addr, SocketAddrV4},
    path::Path,
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use subtle::ConstantTimeEq;

pub type Result<T> = std::result::Result<T, &'static str>;
const VAULT_KEY: &str = "hotkey_v1";
const MAX_DEVICES: usize = 32;
const MAX_BINDINGS: usize = 32;
const TTL_MS: u64 = 1000;
const REPLAY_SIZE: usize = 128;
const LOG_SIZE: usize = 200;

fn parse<T: serde::de::DeserializeOwned>(data: &[u8]) -> Result<T> {
    serde_json::from_slice(data).map_err(|_| "invalid_hotkey_payload")
}
fn random_hex<const N: usize>() -> Result<String> {
    let mut bytes = [0; N];
    SystemRandom::new()
        .fill(&mut bytes)
        .map_err(|_| "random_unavailable")?;
    Ok(hex::encode(bytes))
}
fn sha256(data: &[u8]) -> String {
    hex::encode(digest(&SHA256, data).as_ref())
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Listener {
    pub enabled: bool,
    pub bind_ip: Ipv4Addr,
    pub port: u16,
}
impl Listener {
    pub fn addr(self) -> Result<SocketAddrV4> {
        if self.port < 1024 || !(self.bind_ip.is_private() || self.bind_ip == Ipv4Addr::LOCALHOST) {
            return Err("invalid_hotkey_address");
        }
        Ok(SocketAddrV4::new(self.bind_ip, self.port))
    }
}

#[derive(Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Command {
    SelectSource,
    StepNext,
    StepPrev,
    PauseAuto,
    ResumeAuto,
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Binding {
    id: String,
    modifiers: u32,
    vk: u32,
    action: Command,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    source_id: Option<String>,
}

#[derive(Clone, Serialize, Deserialize)]
struct Device {
    name: String,
    source_id: String,
    allowed_ip: Option<Ipv4Addr>,
    secret_hash: String,
    version: u64,
    bindings: Vec<Binding>,
}
#[derive(Clone, Serialize, Deserialize)]
struct Settings {
    listener: Listener,
    cert: String,
    key: String,
    devices: BTreeMap<String, Device>,
}
impl Settings {
    fn generate() -> Result<Self> {
        let identity = rcgen::generate_simple_self_signed(vec!["hongwai-hotkey.local".into()])
            .map_err(|_| "hotkey_certificate_failed")?;
        Ok(Self {
            listener: Listener {
                enabled: false,
                bind_ip: Ipv4Addr::LOCALHOST,
                port: 35892,
            },
            cert: hex::encode(identity.cert.der()),
            key: hex::encode(identity.key_pair.serialize_der()),
            devices: BTreeMap::new(),
        })
    }
    fn save(&self, vault: &CredentialVault) -> Result<()> {
        vault
            .put(
                VAULT_KEY,
                &serde_json::to_string(self).map_err(|_| "hotkey_storage_error")?,
            )
            .map_err(|_| "hotkey_storage_error")
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Pair {
    name: String,
    source_id: String,
    allowed_ip: Option<Ipv4Addr>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Configure {
    device_id: String,
    version: u64,
    name: String,
    source_id: String,
    allowed_ip: Option<Ipv4Addr>,
    bindings: Vec<Binding>,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Revoke {
    device_id: String,
}

#[derive(Clone, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Press {
    device_id: String,
    request_id: String,
    seq: u64,
    boot_epoch: String,
    issued_ms: u64,
    version: u64,
    binding_id: String,
    pub action: Command,
    pub source_id: Option<String>,
    pub expected_manual_generation: Option<u64>,
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Registration {
    id: String,
    registered: bool,
    error: u32,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Report {
    boot_epoch: String,
    version: u64,
    keys: Vec<Registration>,
}

impl Press {
    pub fn request_id_for_authority(&self) -> String {
        format!("{}-{}", self.device_id, self.seq)
    }
}

#[derive(Default)]
struct Session {
    seen: Option<Instant>,
    highest_seq: u64,
    requests: VecDeque<(Press, Value)>,
    reports: Vec<Registration>,
    requests_per_second: VecDeque<Instant>,
}
struct State {
    settings: Settings,
    sessions: BTreeMap<String, Session>,
    log: VecDeque<Value>,
}

pub struct HotkeyDevices {
    vault: CredentialVault,
    state: Mutex<State>,
    pub tls: Arc<ServerConfig>,
    fingerprint: String,
    started: Instant,
}
pub struct Grant<'a> {
    devices: &'a HotkeyDevices,
    pub press: &'a Press,
    pub deadline: Instant,
    enabled: &'a AtomicBool,
}
impl Grant<'_> {
    pub fn check(&self) -> Result<()> {
        let state = self.devices.state.lock().unwrap();
        if !self.enabled.load(Ordering::Acquire) {
            return Err("listener_disabled");
        }
        let device = state
            .settings
            .devices
            .get(&self.press.device_id)
            .ok_or("device_revoked")?;
        if device.version != self.press.version {
            return Err("config_changed");
        }
        if Instant::now() >= self.deadline {
            return Err("expired");
        }
        Ok(())
    }
}

fn identifier(s: &str) -> bool {
    !s.is_empty()
        && s.len() <= 64
        && s.bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}
fn validate_device(
    name: &str,
    source: &str,
    ip: Option<Ipv4Addr>,
    exists: impl Fn(&str) -> bool,
) -> Result<()> {
    if name.trim().is_empty()
        || name.chars().count() > 48
        || name.chars().any(|c| c.is_control())
        || ip.is_some_and(|addr| !addr.is_private() && addr != Ipv4Addr::LOCALHOST)
    {
        return Err("invalid_hotkey_device");
    }
    if !exists(source) {
        return Err("source_not_found");
    }
    Ok(())
}
fn validate_bindings(bindings: &[Binding], exists: impl Fn(&str) -> bool) -> Result<()> {
    if bindings.len() > MAX_BINDINGS {
        return Err("invalid_hotkey_binding");
    }
    let mut ids = HashSet::new();
    let mut keys = HashSet::new();
    for b in bindings {
        // RegisterHotKey modifier bits. Bare function/navigation keys are
        // permitted, but bare text keys would interfere with normal typing.
        if !identifier(&b.id)
            || !ids.insert(&b.id)
            || !keys.insert((b.modifiers, b.vk))
            || b.modifiers > 15
            || !matches!(b.vk, 0x21..=0x28 | 0x30..=0x39 | 0x41..=0x5a | 0x60..=0x69 | 0x70..=0x7a | 0x7c..=0x87)
            || (b.modifiers == 0 && matches!(b.vk, 0x30..=0x69))
        {
            return Err("invalid_hotkey_binding");
        }
        match (&b.action, &b.source_id) {
            (Command::SelectSource, Some(id)) if exists(id) => (),
            (Command::SelectSource, _) => return Err("source_not_found"),
            (_, Some(_)) => return Err("invalid_hotkey_binding"),
            _ => (),
        }
    }
    Ok(())
}
impl HotkeyDevices {
    pub fn open(dir: &Path) -> Result<Self> {
        let vault = CredentialVault::open_or_create(dir.join("hotkeys.dpapi.json"))
            .map_err(|_| "hotkey_storage_error")?;
        let settings: Settings = match vault.get(VAULT_KEY).map_err(|_| "hotkey_storage_error")? {
            Some(s) => serde_json::from_str(&s).map_err(|_| "hotkey_storage_error")?,
            None => {
                let s = Settings::generate()?;
                s.save(&vault)?;
                s
            }
        };
        settings.listener.addr()?;
        let cert = hex::decode(&settings.cert).map_err(|_| "hotkey_certificate_failed")?;
        let key = hex::decode(&settings.key).map_err(|_| "hotkey_certificate_failed")?;
        let fingerprint = sha256(&cert);
        let tls =
            ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
                .with_safe_default_protocol_versions()
                .map_err(|_| "hotkey_certificate_failed")?
                .with_no_client_auth()
                .with_single_cert(
                    vec![CertificateDer::from(cert)],
                    PrivatePkcs8KeyDer::from(key).into(),
                )
                .map_err(|_| "hotkey_certificate_failed")?;
        Ok(Self {
            vault,
            state: Mutex::new(State {
                settings,
                sessions: BTreeMap::new(),
                log: VecDeque::new(),
            }),
            tls: Arc::new(tls),
            fingerprint,
            started: Instant::now(),
        })
    }
    pub fn listener(&self) -> Listener {
        self.state.lock().unwrap().settings.listener
    }
    pub fn save_listener(&self, listener: Listener) -> Result<()> {
        listener.addr()?;
        let mut s = self.state.lock().unwrap();
        let mut next = s.settings.clone();
        next.listener = listener;
        next.save(&self.vault)?;
        s.settings = next;
        Ok(())
    }
    // The live desk needs a small summary, not every binding and log entry.
    pub fn summary(&self, active: bool) -> Value {
        let s = self.state.lock().unwrap();
        let online = s.sessions.values().filter(|device| {
            active && device.seen.is_some_and(|t| t.elapsed().as_secs() < 4)
        }).count();
        json!({"enabled":s.settings.listener.enabled,"active":active,"online":online,
            "total":s.settings.devices.len(),"latest":s.log.front()})
    }
    pub fn operator_status(&self) -> Value {
        let s = self.state.lock().unwrap();
        let devices:Vec<_>=s.settings.devices.iter().map(|(id, d)| {
            let session=s.sessions.get(id);
            let age=session.and_then(|v|v.seen).map(|t|t.elapsed().as_secs());
            json!({"device_id":id,"name":d.name,"source_id":d.source_id,"allowed_ip":d.allowed_ip,
                "version":d.version,"bindings":d.bindings,"online":age.is_some_and(|a|a<4),
                "last_seen_s":age,"registered":session.map(|r|r.reports.as_slice()).unwrap_or_default()})
        }).collect();
        json!({"listener":s.settings.listener,"fingerprint":self.fingerprint,
            "devices":devices,"events":s.log})
    }
    pub fn pair(&self, data: &[u8], exists: impl Fn(&str) -> bool) -> Result<Value> {
        let pair: Pair = parse(data)?;
        validate_device(&pair.name, &pair.source_id, pair.allowed_ip, exists)?;
        let mut s = self.state.lock().unwrap();
        if s.settings.devices.len() >= MAX_DEVICES {
            return Err("too_many_hotkey_devices");
        }
        let id = random_hex::<16>()?;
        let secret = random_hex::<32>()?;
        let mut next = s.settings.clone();
        next.devices.insert(
            id.clone(),
            Device {
                name: pair.name.trim().into(),
                source_id: pair.source_id,
                allowed_ip: pair.allowed_ip,
                secret_hash: sha256(secret.as_bytes()),
                version: 1,
                bindings: Vec::new(),
            },
        );
        next.save(&self.vault)?;
        s.settings = next;
        Ok(
            json!({"device_id":id,"secret":secret,"fingerprint":self.fingerprint,
            "host":s.settings.listener.bind_ip,"port":s.settings.listener.port}),
        )
    }
    pub fn configure(&self, data: &[u8], exists: impl Fn(&str) -> bool) -> Result<Value> {
        let config: Configure = parse(data)?;
        validate_device(&config.name, &config.source_id, config.allowed_ip, &exists)?;
        validate_bindings(&config.bindings, &exists)?;
        let mut s = self.state.lock().unwrap();
        let mut next = s.settings.clone();
        let d = next
            .devices
            .get_mut(&config.device_id)
            .ok_or("device_revoked")?;
        if config.version != d.version {
            return Err("config_changed");
        }
        d.name = config.name.trim().into();
        d.source_id = config.source_id;
        d.allowed_ip = config.allowed_ip;
        d.bindings = config.bindings;
        d.version += 1;
        let version = d.version;
        next.save(&self.vault)?;
        s.settings = next;
        if let Some(session) = s.sessions.get_mut(&config.device_id) {
            session.reports.clear();
        }
        Ok(json!({"version":version}))
    }
    pub fn revoke(&self, data: &[u8]) -> Result<Value> {
        let Revoke { device_id } = parse(data)?;
        let mut s = self.state.lock().unwrap();
        let mut next = s.settings.clone();
        next.devices.remove(&device_id).ok_or("device_revoked")?;
        next.save(&self.vault)?;
        s.settings = next;
        s.sessions.remove(&device_id);
        Ok(json!({"revoked":true}))
    }
    pub fn authenticate(&self, id: &str, key: &str, ip: Ipv4Addr) -> Result<u64> {
        if key.len() != 64 || id.len() != 32 {
            return Err("unauthorized");
        }
        let mut s = self.state.lock().unwrap();
        let d = s.settings.devices.get(id).ok_or("unauthorized")?;
        if d.allowed_ip.is_some_and(|allowed| ip != allowed)
            || !bool::from(
                d.secret_hash
                    .as_bytes()
                    .ct_eq(sha256(key.as_bytes()).as_bytes()),
            )
        {
            return Err("unauthorized");
        }
        let version = d.version;
        let session = s.sessions.entry(id.into()).or_default();
        let now = Instant::now();
        session
            .requests_per_second
            .retain(|t| now.duration_since(*t) < Duration::from_secs(1));
        if session.requests_per_second.len() >= 24 {
            return Err("rate_limited");
        }
        session.requests_per_second.push_back(now);
        session.seen = Some(now);
        Ok(version)
    }
    fn now_ms(&self) -> u64 {
        self.started.elapsed().as_millis() as u64
    }
    pub fn snapshot(
        &self,
        app: &DirectorApp,
        id: &str,
        version: u64,
        config: bool,
        lookup: Option<&str>,
    ) -> Result<Value> {
        let s = self.state.lock().unwrap();
        let d = s.settings.devices.get(id).ok_or("device_revoked")?;
        if version != d.version {
            return Err("config_changed");
        }
        let session = s.sessions.get(id).ok_or("unauthorized")?;
        let mut value = json!({"boot_epoch":app.authority.boot_epoch(),"server_ms":self.now_ms(),
            "version":d.version,"last_seq":session.highest_seq,
            "program_manual_generation":app.authority.program_manual_generation()});
        if config {
            value["bindings"] = json!(d.bindings);
            value["source_id"] = json!(d.source_id);
        }
        if let Some(req) = lookup {
            value["receipt"] = session
                .requests
                .iter()
                .find(|(p, _)| p.request_id == req)
                .map(|(_, v)| v.clone())
                .unwrap_or(Value::Null);
        }
        Ok(value)
    }
    pub fn report(&self, id: &str, epoch: &str, version: u64, data: &[u8]) -> Result<Value> {
        let r: Report = parse(data)?;
        let mut s = self.state.lock().unwrap();
        let d = s.settings.devices.get(id).ok_or("device_revoked")?;
        if r.boot_epoch != epoch || r.version != d.version || version != d.version {
            return Err("config_changed");
        }
        let mut expected: HashSet<_> = d.bindings.iter().map(|b| b.id.as_str()).collect();
        if r.keys.len() != expected.len()
            || r.keys
                .iter()
                .any(|k| !expected.remove(k.id.as_str()) || k.registered != (k.error == 0))
        {
            return Err("invalid_registration");
        }
        s.sessions.get_mut(id).ok_or("unauthorized")?.reports = r.keys;
        Ok(json!({"ok":true}))
    }

    pub fn action(
        &self,
        app: &DirectorApp,
        id: &str,
        version: u64,
        enabled: &AtomicBool,
        data: &[u8],
    ) -> Result<Value> {
        let press: Press = parse(data)?;
        if id != press.device_id
            || !identifier(&press.request_id)
            || !identifier(&press.binding_id)
            || press.seq == 0
            || press.seq > i64::MAX as u64
        {
            return Err("invalid_hotkey_payload");
        }
        if press.boot_epoch != app.authority.boot_epoch() {
            return Err("stale_boot_epoch");
        }
        let (name, binding) = {
            let mut s = self.state.lock().unwrap();
            let d = s.settings.devices.get(id).ok_or("device_revoked")?;
            if d.version != version {
                return Err("config_changed");
            }
            let name = d.name.clone();
            let binding = d
                .bindings
                .iter()
                .find(|b| b.id == press.binding_id)
                .cloned();
            let session = s.sessions.get_mut(id).ok_or("unauthorized")?;
            if let Some((original, value)) = session
                .requests
                .iter()
                .find(|(p, _)| p.request_id == press.request_id)
            {
                if *original != press {
                    return Err("request_id_conflict");
                }
                return Ok(value.clone());
            }
            if press.seq <= session.highest_seq {
                return Err("stale_sequence");
            }
            session.highest_seq = press.seq;
            let pending =
                json!({"request_id":press.request_id,"status":"unknown","reason":"pending"});
            session.requests.push_back((press.clone(), pending));
            if session.requests.len() > REPLAY_SIZE {
                session.requests.pop_front();
            }
            (name, binding)
        };
        let perform = || -> Result<Value> {
            let binding = binding.as_ref().ok_or("binding_missing")?;
            if press.version != version {
                return Err("config_changed");
            }
            if press.action != binding.action
                || press.source_id != binding.source_id
                || (press.action == Command::SelectSource)
                    != press.expected_manual_generation.is_some()
            {
                return Err("binding_mismatch");
            }
            let now = self.now_ms();
            if press.issued_ms > now || now - press.issued_ms >= TTL_MS {
                return Err("expired");
            }
            let deadline = self.started + Duration::from_millis(press.issued_ms + TTL_MS);
            let grant = Grant {
                press: &press,
                devices: self,
                deadline,
                enabled,
            };
            grant.check()?;
            app.execute_hotkey(&grant)
        };
        let mut value = match perform() {
            Ok(v) => v,
            Err(reason) => {
                json!({"status":if reason=="expired" {"unknown"} else {"rejected"},"reason":reason})
            }
        };
        value["request_id"] = json!(press.request_id);
        value["program_manual_generation"] = json!(app.authority.program_manual_generation());
        let mut s = self.state.lock().unwrap();
        if let Some(session) = s.sessions.get_mut(id) {
            if let Some((_, v)) = session
                .requests
                .iter_mut()
                .find(|(p, _)| p.request_id == press.request_id)
            {
                *v = value.clone();
            }
        }
        let time_ms = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis() as u64;
        s.log
            .push_front(json!({"time_ms":time_ms,"device_id":id,"name":name,
            "request_id":press.request_id,"binding":binding,"action":press.action,
            "status":value["status"],"reason":value["reason"]}));
        s.log.truncate(LOG_SIZE);
        Ok(value)
    }
}
