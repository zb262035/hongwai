use std::collections::HashMap;
use std::fmt;
use std::sync::Mutex;
use std::time::{Duration, Instant};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SourceStatus { Disconnected, Connecting, Connected, Receiving, Stale }

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SourceEndpoint {
    pub host: String,
    pub port: u16,
    pub remote_display: usize,
    pub credential_ref: Option<String>,
}
impl Default for SourceEndpoint {
    fn default() -> Self {
        Self { host: String::new(), port: 21118, remote_display: 0, credential_ref: None }
    }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SourceConfig { pub source_id: String, pub alias: String, pub endpoint: SourceEndpoint }

#[derive(Debug, Clone)]
pub struct ReconnectPolicy { pub base_delay: Duration, pub max_delay: Duration, pub jitter_ratio: f64 }
impl Default for ReconnectPolicy {
    fn default() -> Self {
        Self { base_delay: Duration::from_secs(1), max_delay: Duration::from_secs(30), jitter_ratio: 0.2 }
    }
}
impl ReconnectPolicy {
    fn valid(&self) -> bool {
        self.base_delay <= self.max_delay && self.jitter_ratio.is_finite()
            && (0.0..=0.5).contains(&self.jitter_ratio)
    }
    /// Jitter is applied after the exponential cap. Non-finite jitter means no jitter.
    pub fn delay_for_attempt(&self, attempt: u32, jitter_unit: f64) -> Duration {
        let mut delay = self.base_delay.min(self.max_delay);
        for _ in 0..attempt.min(128) {
            delay = delay.saturating_mul(2).min(self.max_delay);
            if delay == self.max_delay { break; }
        }
        let jitter = if jitter_unit.is_finite() { jitter_unit.clamp(-1.0, 1.0) } else { 0.0 };
        let ratio = if self.valid() { self.jitter_ratio } else { 0.0 };
        let seconds = (delay.as_secs_f64() * (1.0 + jitter * ratio)).min(self.max_delay.as_secs_f64());
        // Avoid floating-point rounding beyond Duration's representable range.
        Duration::try_from_secs_f64(seconds).unwrap_or(self.max_delay).min(self.max_delay)
    }
}
#[derive(Debug, Clone)]
pub struct SourceSnapshot {
    pub source_id: String, pub alias: String, pub endpoint: SourceEndpoint,
    pub status: SourceStatus, pub reconnect_attempt: u32, pub next_retry_at: Option<Instant>,
    pub last_frame_seq: u64, pub last_frame_age_ms: Option<u64>, pub last_error: Option<String>,
}
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct RegistryCounts {
    pub registered: usize, pub connected_or_receiving: usize, pub receiving: usize,
    pub stale: usize, pub disconnected: usize,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum RegistryError { InvalidSourceId, DuplicateSourceId(String), InvalidHost, NotFound(String), InvalidPolicy }
impl fmt::Display for RegistryError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result { write!(f, "{self:?}") }
}
impl std::error::Error for RegistryError {}
struct Entry { config: SourceConfig, status: SourceStatus, reconnect_attempt: u32,
    next_retry_at: Option<Instant>, last_frame_seq: u64, last_frame_at: Option<Instant>, last_error: Option<String> }
impl Entry {
    fn snapshot(&self, now: Instant) -> SourceSnapshot {
        SourceSnapshot { source_id: self.config.source_id.clone(), alias: self.config.alias.clone(),
            endpoint: self.config.endpoint.clone(), status: self.status, reconnect_attempt: self.reconnect_attempt,
            next_retry_at: self.next_retry_at, last_frame_seq: self.last_frame_seq,
            last_frame_age_ms: self.last_frame_at.map(|at| age_ms(now, at)), last_error: self.last_error.clone() }
    }
}
pub(crate) fn age_ms(now: Instant, at: Instant) -> u64 {
    now.saturating_duration_since(at).as_millis().min(u64::MAX as u128) as u64
}
pub struct SourceRegistry { policy: ReconnectPolicy, sources: Mutex<HashMap<String, Entry>> }
impl Default for SourceRegistry { fn default() -> Self { Self::new(ReconnectPolicy::default()).unwrap() } }
impl SourceRegistry {
    pub fn new(policy: ReconnectPolicy) -> Result<Self, RegistryError> {
        if !policy.valid() { return Err(RegistryError::InvalidPolicy); }
        Ok(Self { policy, sources: Mutex::new(HashMap::new()) })
    }
    pub fn register(&self, config: SourceConfig) -> Result<(), RegistryError> {
        if config.source_id.trim().is_empty() { return Err(RegistryError::InvalidSourceId); }
        if config.endpoint.host.trim().is_empty() { return Err(RegistryError::InvalidHost); }
        let mut sources = self.sources.lock().unwrap_or_else(|e| e.into_inner());
        if sources.contains_key(&config.source_id) { return Err(RegistryError::DuplicateSourceId(config.source_id)); }
        sources.insert(config.source_id.clone(), Entry { config, status: SourceStatus::Disconnected,
            reconnect_attempt: 0, next_retry_at: None, last_frame_seq: 0, last_frame_at: None, last_error: None });
        Ok(())
    }
    /// Replace configuration only; runtime state and frame statistics survive.
    pub fn update(&self, config: SourceConfig) -> Result<SourceConfig, RegistryError> {
        if config.source_id.trim().is_empty() { return Err(RegistryError::InvalidSourceId); }
        if config.endpoint.host.trim().is_empty() || config.endpoint.port == 0 { return Err(RegistryError::InvalidHost); }
        let id=config.source_id.clone();
        self.mutate(&id, |e| std::mem::replace(&mut e.config, config))
    }
    pub fn unregister(&self, source_id: &str) -> Result<SourceConfig, RegistryError> {
        self.sources.lock().unwrap_or_else(|e| e.into_inner()).remove(source_id)
            .map(|e| e.config).ok_or_else(|| RegistryError::NotFound(source_id.into()))
    }
    fn mutate<T>(&self, id: &str, f: impl FnOnce(&mut Entry) -> T) -> Result<T, RegistryError> {
        let mut sources = self.sources.lock().unwrap_or_else(|e| e.into_inner());
        sources.get_mut(id).map(f).ok_or_else(|| RegistryError::NotFound(id.into()))
    }
    pub fn update_alias(&self, id: &str, alias: String) -> Result<(), RegistryError> { self.mutate(id, |e| e.config.alias = alias) }
    pub fn update_remote_display(&self, id: &str, remote_display: usize) -> Result<(), RegistryError> { self.mutate(id, |e| e.config.endpoint.remote_display = remote_display) }
    pub fn mark_connecting(&self, id: &str) -> Result<(), RegistryError> { self.mutate(id, |e| e.status = SourceStatus::Connecting) }
    pub fn mark_connected(&self, id: &str) -> Result<(), RegistryError> {
        self.mutate(id, |e| { e.status = SourceStatus::Connected; e.reconnect_attempt = 0; e.next_retry_at = None; e.last_error = None; })
    }
    pub fn mark_frame_received(&self, id: &str, frame_seq: u64, now: Instant) -> Result<(), RegistryError> {
        self.mutate(id, |e| { e.status = SourceStatus::Receiving; e.last_frame_seq = frame_seq;
            e.last_frame_at = Some(now); e.last_error = None; e.next_retry_at = None; })
    }
    pub fn mark_disconnected(&self, id: &str, error: Option<String>, now: Instant, jitter_unit: f64) -> Result<Duration, RegistryError> {
        self.mutate(id, |e| {
            let delay = self.policy.delay_for_attempt(e.reconnect_attempt, jitter_unit);
            e.reconnect_attempt = e.reconnect_attempt.saturating_add(1);
            // Unrepresentable Instant deadlines are bounded to the current instant.
            e.next_retry_at = Some(now.checked_add(delay).unwrap_or(now));
            e.status = SourceStatus::Disconnected; e.last_error = error; delay
        })
    }
    pub fn refresh_staleness(&self, now: Instant, stale_after: Duration) -> Vec<String> {
        let mut sources = self.sources.lock().unwrap_or_else(|e| e.into_inner());
        let mut ids = Vec::new();
        for (id, e) in sources.iter_mut() {
            if e.status == SourceStatus::Receiving && e.last_frame_at.map_or(false, |at| now.saturating_duration_since(at) > stale_after) {
                e.status = SourceStatus::Stale; ids.push(id.clone());
            }
        }
        ids.sort(); ids
    }
    pub fn snapshot(&self, id: &str, now: Instant) -> Option<SourceSnapshot> {
        self.sources.lock().unwrap_or_else(|e| e.into_inner()).get(id).map(|e| e.snapshot(now))
    }
    pub fn list_snapshots(&self, now: Instant) -> Vec<SourceSnapshot> {
        let mut result: Vec<_> = self.sources.lock().unwrap_or_else(|e| e.into_inner()).values().map(|e| e.snapshot(now)).collect();
        result.sort_by(|a,b| a.source_id.cmp(&b.source_id)); result
    }
    pub fn counts(&self) -> RegistryCounts {
        let sources = self.sources.lock().unwrap_or_else(|e| e.into_inner());
        let mut counts = RegistryCounts { registered: sources.len(), ..RegistryCounts::default() };
        for e in sources.values() { match e.status {
            SourceStatus::Connected => counts.connected_or_receiving += 1,
            SourceStatus::Receiving => { counts.connected_or_receiving += 1; counts.receiving += 1; }
            SourceStatus::Stale => counts.stale += 1,
            SourceStatus::Disconnected => counts.disconnected += 1,
            SourceStatus::Connecting => (),
        }} counts
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn config_update_returns_old_and_preserves_runtime_state() {
        let r=SourceRegistry::default();let now=Instant::now();
        let original=SourceConfig{source_id:"s".into(),alias:"old".into(),endpoint:SourceEndpoint{host:"host".into(),..Default::default()}};
        r.register(original.clone()).unwrap();r.mark_frame_received("s",42,now).unwrap();
        let mut changed=original.clone();changed.alias="new".into();changed.endpoint.port=22222;
        assert_eq!(r.update(changed.clone()).unwrap(),original);
        let snapshot=r.snapshot("s",now).unwrap();assert_eq!(snapshot.status,SourceStatus::Receiving);assert_eq!(snapshot.last_frame_seq,42);assert_eq!(snapshot.endpoint,changed.endpoint);
        changed.endpoint.port=0;assert!(r.update(changed.clone()).is_err());
        changed.endpoint.port=21118;changed.source_id="absent".into();assert!(matches!(r.update(changed),Err(RegistryError::NotFound(_))));
    }

    fn config(id: &str) -> SourceConfig { SourceConfig { source_id: id.into(), alias: id.into(), endpoint: SourceEndpoint { host: "sender".into(), ..SourceEndpoint::default() } } }
    #[test]
    fn validation_and_policy() {
        let r=SourceRegistry::default();
        assert_eq!(r.register(config(" ")),Err(RegistryError::InvalidSourceId));
        let mut c=config("a"); c.endpoint.host=" ".into(); assert_eq!(r.register(c),Err(RegistryError::InvalidHost));
        r.register(config("a")).unwrap(); assert_eq!(r.register(config("a")),Err(RegistryError::DuplicateSourceId("a".into())));
        assert!(matches!(r.unregister("missing"),Err(RegistryError::NotFound(_))));
        for ratio in [f64::NAN,f64::INFINITY,-0.1,0.6] {
            assert!(matches!(SourceRegistry::new(ReconnectPolicy { jitter_ratio:ratio,..ReconnectPolicy::default() }),Err(RegistryError::InvalidPolicy)));
        }
        assert!(SourceRegistry::new(ReconnectPolicy { base_delay:Duration::from_secs(31),..ReconnectPolicy::default() }).is_err());
        let p=ReconnectPolicy::default();
        for (attempt,seconds) in [(0,1),(1,2),(2,4),(5,30),(u32::MAX,30)] { assert_eq!(p.delay_for_attempt(attempt,0.0),Duration::from_secs(seconds)); }
        assert_eq!(p.delay_for_attempt(0,-9.0),Duration::from_millis(800));
        assert_eq!(p.delay_for_attempt(0,9.0),Duration::from_millis(1200));
        assert_eq!(p.delay_for_attempt(100,1.0),Duration::from_secs(30));
        assert_eq!(p.delay_for_attempt(0,f64::NAN),Duration::from_secs(1));
    }
    #[test]
    fn lifecycle_staleness_counts_and_updates() {
        let r=SourceRegistry::default(); let now=Instant::now(); let limit=Duration::from_secs(2);
        for id in ["b","a","c","d","e"] { r.register(config(id)).unwrap(); }
        r.update_alias("a","Alice".into()).unwrap(); r.update_remote_display("a",3).unwrap();
        r.mark_connecting("a").unwrap(); assert_eq!(r.snapshot("a",now).unwrap().status,SourceStatus::Connecting);
        assert_eq!(r.mark_disconnected("a",Some("offline".into()),now,0.0).unwrap(),Duration::from_secs(1));
        assert_eq!(r.mark_disconnected("a",None,now,0.0).unwrap(),Duration::from_secs(2));
        let s=r.snapshot("a",now).unwrap(); assert_eq!(s.reconnect_attempt,2); assert_eq!(s.next_retry_at,Some(now+Duration::from_secs(2)));
        r.mark_connected("a").unwrap(); let s=r.snapshot("a",now).unwrap();
        assert_eq!(s.reconnect_attempt,0); assert!(s.last_error.is_none()); assert!(s.next_retry_at.is_none());
        r.mark_frame_received("a",7,now).unwrap(); r.mark_frame_received("b",1,now).unwrap();
        assert!(r.refresh_staleness(now+limit,limit).is_empty());
        assert_eq!(r.refresh_staleness(now+limit+Duration::from_millis(1),limit),vec!["a","b"]);
        assert!(r.refresh_staleness(now+limit+Duration::from_millis(2),limit).is_empty());
        r.mark_frame_received("a",8,now+limit).unwrap(); r.mark_connected("c").unwrap(); r.mark_connecting("d").unwrap();
        assert_eq!(r.counts(),RegistryCounts { registered:5,connected_or_receiving:2,receiving:1,stale:1,disconnected:1 });
        let s=r.snapshot("a",now+limit).unwrap(); assert_eq!(s.last_frame_seq,8); assert_eq!(s.last_frame_age_ms,Some(0)); assert_eq!(s.alias,"Alice"); assert_eq!(s.endpoint.remote_display,3);
        assert_eq!(r.list_snapshots(now).iter().map(|s|s.source_id.as_str()).collect::<Vec<_>>(),vec!["a","b","c","d","e"]);
        assert_eq!(r.unregister("a").unwrap().alias,"Alice"); assert!(r.snapshot("a",now).is_none());
    }
}
