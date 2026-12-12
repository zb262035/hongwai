//! Protocol v1 arbitration only: no executor, transport, credentials or hardware.
//! Recent receipts are bounded; explicit request replay records live for this boot,
//! as required by the protocol, independently of the recent receipt FIFO.
use crate::layout_manager::json;
pub use crate::layout_manager::json::Value as ControlValue;
use std::collections::{BTreeMap, HashMap, HashSet, VecDeque};
use std::fmt;
use std::sync::{Mutex, MutexGuard};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum ControlTarget {
    Program,
    Layout,
    Presentation,
    Ir,
}
impl ControlTarget {
    pub const ALL: [Self; 4] = [Self::Program, Self::Layout, Self::Presentation, Self::Ir];
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Program => "program",
            Self::Layout => "layout",
            Self::Presentation => "presentation",
            Self::Ir => "ir",
        }
    }
    pub fn parse(s: &str) -> Result<Self, AuthorityError> {
        Self::ALL
            .into_iter()
            .find(|t| t.as_str() == s)
            .ok_or_else(|| error("invalid_proposal"))
    }
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActionSource {
    Auto,
    Manual,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActionStatus {
    Accepted,
    Rejected,
    Executing,
    Completed,
    Failed,
    Unknown,
}
impl ActionStatus {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Accepted => "accepted",
            Self::Rejected => "rejected",
            Self::Executing => "executing",
            Self::Completed => "completed",
            Self::Failed => "failed",
            Self::Unknown => "unknown",
        }
    }
    fn outcome(s: &str) -> Result<Self, AuthorityError> {
        match s {
            "completed" => Ok(Self::Completed),
            "failed" => Ok(Self::Failed),
            "unknown" => Ok(Self::Unknown),
            _ => Err(error("invalid_outcome")),
        }
    }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AuthorityError(pub String);
impl fmt::Display for AuthorityError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}
impl std::error::Error for AuthorityError {}
fn error(reason: &str) -> AuthorityError {
    AuthorityError(reason.into())
}

#[derive(Debug, Clone, PartialEq)]
pub struct ActionProposal {
    pub target: ControlTarget,
    pub source: ActionSource,
    pub action_kind: String,
    pub desired_state: ControlValue,
    pub request_id: String,
    /// Test allocation hint only. Runtime callers leave this None for server IDs.
    pub action_id: Option<String>,
    pub utterance_id: Option<String>,
    pub evidence_id: Option<String>,
    pub payload: ControlValue,
    pub boot_epoch: Option<String>,
    pub recognition_session_id: Option<String>,
    pub fence_id: Option<String>,
    pub expected_generation: Option<u64>,
    pub ttl_ms: Option<i64>,
    pub capture_age_ms: Option<i64>,
}
impl ActionProposal {
    pub fn manual(
        request_id: impl Into<String>,
        target: ControlTarget,
        action_kind: impl Into<String>,
        desired_state: ControlValue,
    ) -> Self {
        Self {
            request_id: request_id.into(),
            target,
            action_kind: action_kind.into(),
            desired_state,
            source: ActionSource::Manual,
            action_id: None,
            utterance_id: None,
            evidence_id: None,
            payload: ControlValue::Object(BTreeMap::new()),
            boot_epoch: None,
            recognition_session_id: None,
            fence_id: None,
            expected_generation: None,
            ttl_ms: None,
            capture_age_ms: None,
        }
    }
    /// Wire schema decoding uses the shared strict parser. Arbitration is separate.
    pub fn from_json(text: &str) -> Result<Self, AuthorityError> {
        Self::decode(text).map_err(|_| error("invalid_proposal"))
    }
    fn decode(text: &str) -> Result<Self, String> {
        let mut m = json::parse(text)?.object()?;
        let target =
            ControlTarget::parse(&json::take(&mut m, "target")?.string()?).map_err(|e| e.0)?;
        let source = match json::take(&mut m, "source")?.string()?.as_str() {
            "auto" => ActionSource::Auto,
            "manual" => ActionSource::Manual,
            _ => return Err("source".into()),
        };
        let action_kind = json::take(&mut m, "action_kind")?.string()?;
        let desired_state = json::take(&mut m, "desired_state")?;
        let request_id = m
            .remove("request_id")
            .unwrap_or(ControlValue::String(String::new()))
            .string()?;
        let result = Self {
            target,
            source,
            action_kind,
            desired_state,
            request_id,
            action_id: optional_string(&mut m, "action_id")?,
            utterance_id: optional_string(&mut m, "utterance_id")?,
            evidence_id: optional_string(&mut m, "evidence_id")?,
            payload: m
                .remove("payload")
                .unwrap_or(ControlValue::Object(BTreeMap::new())),
            boot_epoch: optional_string(&mut m, "boot_epoch")?,
            recognition_session_id: optional_string(&mut m, "recognition_session_id")?,
            fence_id: optional_string(&mut m, "fence_id")?,
            expected_generation: optional_integer(&mut m, "expected_generation")?,
            ttl_ms: optional_integer(&mut m, "ttl_ms")?,
            capture_age_ms: optional_integer(&mut m, "capture_age_ms")?,
        };
        json::finished(m)?;
        Ok(result)
    }
    fn normalize(mut self, strict: bool) -> Result<Self, AuthorityError> {
        if strict {
            if self.request_id.is_empty()
                || self.action_kind.is_empty()
                || !wire_value(&self.desired_state)
                || !wire_value(&self.payload)
            {
                return Err(error("invalid_proposal"));
            }
            if self.source == ActionSource::Auto
                && (self.ttl_ms.is_none()
                    || self.capture_age_ms.is_none()
                    || [
                        &self.boot_epoch,
                        &self.recognition_session_id,
                        &self.fence_id,
                        &self.utterance_id,
                    ]
                    .iter()
                    .any(|s| s.as_ref().map_or(false, |v| v.is_empty())))
            {
                return Err(error("invalid_proposal"));
            }
        }
        self.ttl_ms = Some(self.ttl_ms.unwrap_or(3000));
        self.capture_age_ms = Some(self.capture_age_ms.unwrap_or(0));
        Ok(self)
    }
    fn fingerprint(&self) -> String {
        // Explicit field names and JSON types avoid delimiter ambiguities. IDs used
        // only for allocation/replay lookup do not contribute to semantic identity.
        let mut m = BTreeMap::new();
        m.insert("target".into(), string(self.target.as_str()));
        m.insert(
            "source".into(),
            string(if self.source == ActionSource::Auto {
                "auto"
            } else {
                "manual"
            }),
        );
        m.insert("action_kind".into(), string(&self.action_kind));
        m.insert("desired_state".into(), self.desired_state.clone());
        m.insert("payload".into(), self.payload.clone());
        for (key, value) in [
            ("utterance_id", &self.utterance_id),
            ("evidence_id", &self.evidence_id),
            ("boot_epoch", &self.boot_epoch),
            ("recognition_session_id", &self.recognition_session_id),
            ("fence_id", &self.fence_id),
        ] {
            m.insert(key.into(), optional_value(value));
        }
        m.insert(
            "expected_generation".into(),
            self.expected_generation
                .map(number)
                .unwrap_or(ControlValue::Null),
        );
        m.insert(
            "ttl_ms".into(),
            self.ttl_ms.map(number).unwrap_or(ControlValue::Null),
        );
        m.insert(
            "capture_age_ms".into(),
            self.capture_age_ms
                .map(number)
                .unwrap_or(ControlValue::Null),
        );
        ControlValue::Object(m).to_canonical_json()
    }
}
fn optional_string(
    m: &mut BTreeMap<String, ControlValue>,
    key: &str,
) -> Result<Option<String>, String> {
    match m.remove(key) {
        None | Some(ControlValue::Null) => Ok(None),
        Some(v) => v.string().map(Some),
    }
}
fn optional_integer<T: std::str::FromStr>(
    m: &mut BTreeMap<String, ControlValue>,
    key: &str,
) -> Result<Option<T>, String> {
    match m.remove(key) {
        None | Some(ControlValue::Null) => Ok(None),
        Some(v) => v.integer().map(Some),
    }
}
fn wire_value(v: &ControlValue) -> bool {
    match v {
        ControlValue::Number(s) => {
            let digits = s.strip_prefix('-').unwrap_or(s);
            !digits.is_empty()
                && digits.bytes().all(|b| b.is_ascii_digit())
                && (digits.len() == 1 || !digits.starts_with('0'))
        }
        ControlValue::Array(v) => v.iter().all(wire_value),
        ControlValue::Object(m) => m.values().all(wire_value),
        _ => true,
    }
}
fn string(s: &str) -> ControlValue {
    ControlValue::String(s.into())
}
fn number(n: impl ToString) -> ControlValue {
    ControlValue::Number(n.to_string())
}
fn optional_value(s: &Option<String>) -> ControlValue {
    s.as_deref().map(string).unwrap_or(ControlValue::Null)
}

#[derive(Debug, Clone, PartialEq)]
pub struct ActionReceipt {
    pub action_id: String,
    pub request_id: String,
    pub boot_epoch: String,
    pub recognition_session_id: Option<String>,
    pub target: ControlTarget,
    pub source: ActionSource,
    pub action_kind: String,
    pub generation: u64,
    pub status: ActionStatus,
    pub reason: String,
    pub submitted_at_ms: i64,
    pub updated_at_ms: i64,
    pub executing_at_ms: Option<i64>,
    pub exec_deadline_ms: Option<i64>,
    pub observed_state: ControlValue,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FenceRecord {
    pub boot_epoch: String,
    pub recognition_session_id: String,
    pub fence_id: String,
    pub target_generations: BTreeMap<ControlTarget, u64>,
    pub issued_at_ms: i64,
    pub expires_at_ms: i64,
}
impl FenceRecord {
    pub fn to_value(&self) -> ControlValue {
        ControlValue::Object(BTreeMap::from([
            ("boot_epoch".into(), string(&self.boot_epoch)),
            (
                "recognition_session_id".into(),
                string(&self.recognition_session_id),
            ),
            ("fence_id".into(), string(&self.fence_id)),
            (
                "target_generations".into(),
                target_map(&self.target_generations, |v| number(*v)),
            ),
            ("issued_at_ms".into(), number(self.issued_at_ms)),
            ("expires_at_ms".into(), number(self.expires_at_ms)),
        ]))
    }
}
fn target_map<T>(m: &BTreeMap<ControlTarget, T>, f: impl Fn(&T) -> ControlValue) -> ControlValue {
    ControlValue::Object(m.iter().map(|(t, v)| (t.as_str().into(), f(v))).collect())
}
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum PauseOwner { Operator, Supervisor, Hotkey }

#[derive(Debug, Default, Clone, PartialEq)]
pub struct PauseLocks {
    pub operator: bool,
    pub supervisor: bool,
    pub hotkey_pause: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct TargetState {
    pub generation: u64,
    /// Manual selections only. Arming and pausing change the speech fence,
    /// but must not invalidate the sender's view of who last cut TV2.
    pub manual_generation: u64,
    pub locked: bool,
    pub locks: PauseLocks,
    pub suppress_until_ms: i64,
    pub observed_state: ControlValue,
    pub last_action_id: Option<String>,
}
#[derive(Debug, Clone)]
pub struct AuthoritySnapshot {
    pub boot_epoch: String,
    pub armed: bool,
    pub recognition_session_id: Option<String>,
    pub targets: BTreeMap<ControlTarget, TargetState>,
    pub receipts: Vec<ActionReceipt>,
}
#[derive(Debug, Clone)]
pub struct AuthorityConfig {
    pub boot_epoch: String,
    pub armed: bool,
    pub strict_fencing: bool,
    pub dedup_ttl_ms: i64,
    pub exec_timeout_ms: i64,
    pub max_receipts: usize,
}
fn fresh_id(prefix: &str) -> String {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    format!(
        "{prefix}-{:x}-{:x}-{:x}",
        std::process::id(),
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_nanos(),
        NEXT.fetch_add(1, Ordering::Relaxed)
    )
}
impl Default for AuthorityConfig {
    fn default() -> Self {
        Self {
            boot_epoch: fresh_id("epoch"),
            armed: false,
            strict_fencing: true,
            dedup_ttl_ms: 10000,
            exec_timeout_ms: 2000,
            max_receipts: 512,
        }
    }
}
#[derive(Clone)]
struct Admission {
    fence: Option<FenceRecord>,
    deadline_ms: i128,
}
type DedupKey = (String, ControlTarget, String, String);
struct State {
    armed: bool,
    session: Option<String>,
    session_ids: HashSet<String>,
    fence_ids: HashSet<String>,
    fences: HashMap<String, FenceRecord>,
    targets: BTreeMap<ControlTarget, TargetState>,
    receipts: HashMap<String, ActionReceipt>,
    recent: VecDeque<String>,
    requests: HashMap<String, (String, String)>,
    admissions: HashMap<String, Admission>,
    dedup: HashMap<DedupKey, i128>,
}
pub struct ControlAuthority {
    config: AuthorityConfig,
    state: Mutex<State>,
    started: Instant,
}
impl Default for ControlAuthority {
    fn default() -> Self {
        Self::new(AuthorityConfig::default()).expect("valid default authority policy")
    }
}
impl ControlAuthority {
    pub fn new(config: AuthorityConfig) -> Result<Self, AuthorityError> {
        if config.max_receipts == 0 || config.dedup_ttl_ms < 0 || config.exec_timeout_ms <= 0 {
            return Err(error("invalid_config"));
        }
        let state = State {
            armed: config.armed,
            session: None,
            session_ids: HashSet::new(),
            fence_ids: HashSet::new(),
            fences: HashMap::new(),
            targets: ControlTarget::ALL
                .into_iter()
                .map(|t| {
                    (
                        t,
                        TargetState {
                            generation: 0,
                            manual_generation: 0,
                            locked: false,
                            locks: PauseLocks::default(),
                            suppress_until_ms: 0,
                            observed_state: ControlValue::Null,
                            last_action_id: None,
                        },
                    )
                })
                .collect(),
            receipts: HashMap::new(),
            recent: VecDeque::new(),
            requests: HashMap::new(),
            admissions: HashMap::new(),
            dedup: HashMap::new(),
        };
        Ok(Self {
            config,
            state: Mutex::new(state),
            started: Instant::now(),
        })
    }
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|e| e.into_inner())
    }
    pub fn now_ms(&self) -> i64 {
        self.started.elapsed().as_millis().min(i64::MAX as u128) as i64
    }
    pub fn boot_epoch(&self) -> &str {
        &self.config.boot_epoch
    }
    pub fn snapshot(&self) -> AuthoritySnapshot {
        self.snapshot_at(self.now_ms())
    }
    pub fn snapshot_at(&self, now_ms: i64) -> AuthoritySnapshot {
        let mut s = self.lock();
        Self::expire_locked(&mut s, now_ms);
        self.snapshot_locked(&s)
    }
    fn snapshot_locked(&self, s: &State) -> AuthoritySnapshot {
        AuthoritySnapshot {
            boot_epoch: self.config.boot_epoch.clone(),
            armed: s.armed,
            recognition_session_id: s.session.clone(),
            targets: s.targets.clone(),
            receipts: s
                .recent
                .iter()
                .filter_map(|id| s.receipts.get(id).cloned())
                .collect(),
        }
    }
    fn set_armed(s: &mut State, armed: bool) {
        s.armed = armed;
        for t in s.targets.values_mut() {
            t.generation = t.generation.checked_add(1).expect("generation exhausted");
        }
    }
    pub fn arm(&self) -> AuthoritySnapshot {
        let mut s = self.lock();
        Self::set_armed(&mut s, true);
        self.snapshot_locked(&s)
    }
    pub fn disarm(&self) -> AuthoritySnapshot {
        let mut s = self.lock();
        Self::set_armed(&mut s, false);
        self.snapshot_locked(&s)
    }
    /// None allocates a server ID; literal IDs exist for deterministic tests.
    pub fn rotate_recognition_session(
        &self,
        session: Option<String>,
    ) -> Result<AuthoritySnapshot, AuthorityError> {
        let session = session.unwrap_or_else(|| fresh_id("session"));
        let mut s = self.lock();
        if session.is_empty() || !s.session_ids.insert(session.clone()) {
            return Err(error("invalid_recognition_session"));
        }
        s.session = Some(session);
        s.fences.clear();
        s.fence_ids.clear();
        Self::set_armed(&mut s, false);
        Ok(self.snapshot_locked(&s))
    }
    pub fn issue_fence(
        &self,
        ttl_ms: i64,
        fence_id: Option<String>,
        now_ms: i64,
    ) -> Result<FenceRecord, AuthorityError> {
        let mut s = self.lock();
        Self::prune_fences(&mut s, now_ms);
        if s.fences.len() >= 4096 { return Err(error("too_many_fences")); }
        let session = s
            .session
            .clone()
            .ok_or_else(|| error("missing_recognition_session"))?;
        if ttl_ms <= 0 {
            return Err(error("invalid_ttl"));
        }
        let id = fence_id.unwrap_or_else(|| fresh_id("fence"));
        if id.is_empty() || s.fence_ids.contains(&id) {
            return Err(error("invalid_fence_id"));
        }
        let expires_at_ms = now_ms
            .checked_add(ttl_ms)
            .ok_or_else(|| error("invalid_ttl"))?;
        let fence = FenceRecord {
            boot_epoch: self.config.boot_epoch.clone(),
            recognition_session_id: session,
            fence_id: id.clone(),
            target_generations: s.targets.iter().map(|(t, s)| (*t, s.generation)).collect(),
            issued_at_ms: now_ms,
            expires_at_ms,
        };
        s.fence_ids.insert(id.clone());
        s.fences.insert(id, fence.clone());
        Ok(fence)
    }
    pub fn issue_fence_now(&self, ttl_ms: i64) -> Result<FenceRecord, AuthorityError> {
        self.issue_fence(ttl_ms, None, self.now_ms())
    }
    pub fn manual_lock(&self, target: ControlTarget) -> TargetState {
        self.set_pause(target, PauseOwner::Operator, true)
    }
    pub fn set_pause(&self, target: ControlTarget, owner: PauseOwner, paused: bool) -> TargetState {
        let mut s = self.lock();
        let t = s.targets.get_mut(&target).unwrap();
        if paused {
            t.generation = t.generation.checked_add(1).expect("generation exhausted");
        }
        match owner {
            PauseOwner::Operator => t.locks.operator = paused,
            PauseOwner::Supervisor => t.locks.supervisor = paused,
            PauseOwner::Hotkey => t.locks.hotkey_pause = paused,
        }
        t.locked = t.locks.operator || t.locks.supervisor || t.locks.hotkey_pause;
        if !paused && owner == PauseOwner::Operator {
            t.suppress_until_ms = 0;
        }
        t.clone()
    }
    pub fn manual_override(
        &self,
        target: ControlTarget,
        suppress_ms: i64,
        now_ms: i64,
    ) -> TargetState {
        let mut s = self.lock();
        let t = s.targets.get_mut(&target).unwrap();
        t.generation = t.generation.checked_add(1).expect("generation exhausted");
        if suppress_ms > 0 {
            t.suppress_until_ms = t.suppress_until_ms.max(now_ms.saturating_add(suppress_ms));
        }
        t.clone()
    }
    pub fn manual_override_now(&self, target: ControlTarget, suppress_ms: i64) -> TargetState {
        self.manual_override(target, suppress_ms, self.now_ms())
    }
    pub fn resume_auto(&self, target: ControlTarget) -> TargetState {
        self.set_pause(target, PauseOwner::Operator, false)
    }
    /// A paired device never changes arming, operator suppression, or IR.
    pub fn hotkey_pause(&self, paused: bool) {
        let mut s = self.lock();
        for target in [ControlTarget::Program, ControlTarget::Presentation] {
            let t = s.targets.get_mut(&target).unwrap();
            if t.locks.hotkey_pause != paused {
                t.generation = t.generation.checked_add(1).expect("generation exhausted");
                t.locks.hotkey_pause = paused;
                t.locked = t.locks.operator || t.locks.supervisor || paused;
            }
        }
    }
    pub fn program_manual_generation(&self) -> u64 {
        self.lock().targets[&ControlTarget::Program].manual_generation
    }
    fn gate(s: &State, t: &TargetState, now: i64) -> &'static str {
        if !s.armed {
            "disarmed"
        } else if t.locked {
            "target_locked"
        } else if now < t.suppress_until_ms {
            "manual_suppressed"
        } else {
            ""
        }
    }
    fn validate_auto(
        &self,
        s: &State,
        p: &ActionProposal,
        now: i64,
    ) -> (String, Option<FenceRecord>) {
        let t = &s.targets[&p.target];
        let gate = Self::gate(s, t, now);
        if !gate.is_empty() {
            return (gate.into(), None);
        }
        if self.config.strict_fencing
            && (p.boot_epoch.is_none()
                || p.recognition_session_id.is_none()
                || p.fence_id.is_none()
                || p.expected_generation.is_none())
        {
            return ("missing_fence_fields".into(), None);
        }
        if p.boot_epoch
            .as_ref()
            .map_or(false, |e| e != &self.config.boot_epoch)
        {
            return ("stale_boot_epoch".into(), None);
        }
        if p.recognition_session_id.is_some() && p.recognition_session_id != s.session {
            return ("stale_recognition_session".into(), None);
        }
        let mut fence = None;
        if let Some(id) = &p.fence_id {
            match s.fences.get(id) {
                Some(f)
                    if p.boot_epoch.as_ref().map_or(true, |e| e == &f.boot_epoch)
                        && p.recognition_session_id
                            .as_ref()
                            .map_or(true, |r| r == &f.recognition_session_id) =>
                {
                    fence = Some(f.clone());
                    if now > f.expires_at_ms {
                        return ("fence_expired".into(), fence);
                    }
                }
                _ => return ("unknown_fence".into(), None),
            }
        }
        if let Some(g) = p.expected_generation {
            if g < t.generation {
                return ("stale_generation".into(), fence);
            }
            if g > t.generation {
                return ("invalid_generation".into(), fence);
            }
        }
        if fence
            .as_ref()
            .map_or(false, |f| f.target_generations[&p.target] != t.generation)
        {
            return ("stale_generation".into(), fence);
        }
        let (ttl, age) = (p.ttl_ms.unwrap(), p.capture_age_ms.unwrap());
        if ttl <= 0 || age < 0 || age > ttl {
            return ("expired".into(), fence);
        }
        (String::new(), fence)
    }
    pub fn submit(
        &self,
        proposal: ActionProposal,
        now_ms: i64,
    ) -> Result<ActionReceipt, AuthorityError> {
        self.submit_inner(proposal, now_ms, false)
    }
    /// Device requests have their own bounded replay window and a monotonic
    /// per-device sequence. Keep only the normal recent operator receipts here.
    pub fn submit_hotkey(&self, proposal: ActionProposal) -> Result<ActionReceipt, AuthorityError> {
        if proposal.source != ActionSource::Manual
            || !matches!((proposal.target, proposal.action_kind.as_str(), proposal.expected_generation),
                (ControlTarget::Program, "select_source", Some(_))
                | (ControlTarget::Presentation, "next" | "prev", None)) {
            return Err(error("invalid_hotkey_action"));
        }
        self.submit_inner(proposal, self.now_ms(), true)
    }
    fn submit_inner(&self, proposal: ActionProposal, now_ms: i64, hotkey: bool)
        -> Result<ActionReceipt, AuthorityError> {
        let p = proposal.normalize(self.config.strict_fencing)?;
        let fingerprint = p.fingerprint();
        let mut s = self.lock();
        if let Some((prior, id)) = s.requests.get(&p.request_id) {
            if hotkey {return Err(error("request_id_conflict"));}
            let mut result = s.receipts[id].clone();
            if prior != &fingerprint {
                result.status = ActionStatus::Rejected;
                result.reason = "request_id_conflict".into();
            }
            return Ok(result);
        }
        let id = p.action_id.clone().unwrap_or_else(|| fresh_id("action"));
        if s.receipts.contains_key(&id) {
            return Err(error("action_id already exists"));
        }
        let (mut reason, fence) = if p.source == ActionSource::Manual {
            let t = s.targets.get_mut(&p.target).unwrap();
            if hotkey && p.target == ControlTarget::Program
                && p.expected_generation != Some(t.manual_generation) {
                return Err(error("stale_view"));
            }
            if p.target == ControlTarget::Program && p.action_kind == "select_source" {
                t.manual_generation = t.manual_generation.checked_add(1).expect("generation exhausted");
            }
            t.generation = t.generation.checked_add(1).expect("generation exhausted");
            (String::new(), None)
        } else {
            self.validate_auto(&s, &p, now_ms)
        };
        if p.source == ActionSource::Auto {
            s.dedup.retain(|_, deadline| (now_ms as i128) < *deadline);
            if reason.is_empty() {
                if let Some(utterance) = p.utterance_id.as_ref().filter(|u| !u.is_empty()) {
                    let key = (
                        utterance.clone(),
                        p.target,
                        p.action_kind.clone(),
                        p.desired_state.to_canonical_json(),
                    );
                    if s.dedup.contains_key(&key) {
                        reason = "duplicate_utterance_action".into();
                    } else {
                        s.dedup
                            .insert(key, now_ms as i128 + self.config.dedup_ttl_ms as i128);
                    }
                }
            }
        }
        let receipt = ActionReceipt {
            action_id: id.clone(),
            request_id: if p.request_id.is_empty() {
                fresh_id("request")
            } else {
                p.request_id.clone()
            },
            boot_epoch: self.config.boot_epoch.clone(),
            recognition_session_id: if p.source == ActionSource::Auto {
                p.recognition_session_id.clone()
            } else {
                None
            },
            target: p.target,
            source: p.source,
            action_kind: p.action_kind.clone(),
            generation: s.targets[&p.target].generation,
            status: if reason.is_empty() {
                ActionStatus::Accepted
            } else {
                ActionStatus::Rejected
            },
            reason: reason.clone(),
            submitted_at_ms: now_ms,
            updated_at_ms: now_ms,
            executing_at_ms: None,
            exec_deadline_ms: None,
            observed_state: ControlValue::Null,
        };
        if !hotkey && !p.request_id.is_empty() {
            s.requests
                .insert(p.request_id.clone(), (fingerprint, id.clone()));
        }
        if reason.is_empty() {
            s.targets.get_mut(&p.target).unwrap().last_action_id = Some(id.clone());
            if p.source == ActionSource::Auto {
                s.admissions.insert(
                    id.clone(),
                    Admission {
                        fence,
                        deadline_ms: now_ms as i128 + p.ttl_ms.unwrap() as i128
                            - p.capture_age_ms.unwrap() as i128,
                    },
                );
            }
        }
        s.receipts.insert(id.clone(), receipt.clone());
        s.recent.push_back(id);
        while s.recent.len() > self.config.max_receipts {
            let old = s.recent.pop_front().unwrap();
            let request = &s.receipts[&old].request_id;
            if !s.requests.contains_key(request) {
                s.receipts.remove(&old);
                s.admissions.remove(&old);
            }
        }
        Ok(receipt)
    }
    pub fn submit_now(&self, p: ActionProposal) -> Result<ActionReceipt, AuthorityError> {
        self.submit(p, self.now_ms())
    }
    pub fn get_receipt(&self, id: &str) -> Option<ActionReceipt> {
        self.lock().receipts.get(id).cloned()
    }
    pub fn get_receipt_by_request_id(&self, id: &str) -> Option<ActionReceipt> {
        let s = self.lock();
        s.requests
            .get(id)
            .and_then(|(_, a)| s.receipts.get(a))
            .cloned()
    }
    pub fn mark_executing(&self, id: &str, now_ms: i64) -> Result<ActionReceipt, AuthorityError> {
        let mut s = self.lock();
        let r = s
            .receipts
            .get(id)
            .ok_or_else(|| error("action_not_found"))?;
        if r.status != ActionStatus::Accepted {
            return Err(error("invalid_action_state"));
        }
        let mut reason = String::new();
        if r.source == ActionSource::Auto {
            let t = &s.targets[&r.target];
            let a = &s.admissions[id];
            reason = Self::gate(&s, t, now_ms).into();
            if reason.is_empty()
                && r.recognition_session_id.is_some()
                && r.recognition_session_id != s.session
            {
                reason = "stale_recognition_session".into();
            }
            if reason.is_empty() && a.fence.as_ref().map_or(false, |f| now_ms > f.expires_at_ms) {
                reason = "fence_expired".into();
            }
            if reason.is_empty() && r.generation != t.generation {
                reason = "stale_generation".into();
            }
            if reason.is_empty() && now_ms as i128 > a.deadline_ms {
                reason = "expired".into();
            }
        }
        s.admissions.remove(id);
        let r = s.receipts.get_mut(id).unwrap();
        r.updated_at_ms = now_ms;
        if reason.is_empty() {
            r.status = ActionStatus::Executing;
            r.executing_at_ms = Some(now_ms);
            r.exec_deadline_ms = Some(now_ms.saturating_add(self.config.exec_timeout_ms));
        } else {
            r.status = ActionStatus::Rejected;
            r.reason = format!("{reason}_before_execute");
        }
        Ok(r.clone())
    }
    pub fn mark_executing_now(&self, id: &str) -> Result<ActionReceipt, AuthorityError> {
        self.mark_executing(id, self.now_ms())
    }
    fn prune_fences(s: &mut State, now_ms: i64) {
        s.fences.retain(|_, f| f.expires_at_ms >= now_ms);
        s.fence_ids.retain(|id| s.fences.contains_key(id));
    }
    fn expire_locked(s: &mut State, now_ms: i64) -> Vec<ActionReceipt> {
        Self::prune_fences(s, now_ms);
        let mut result = Vec::new();
        for r in s.receipts.values_mut() {
            if r.status == ActionStatus::Executing
                && r.exec_deadline_ms.map_or(false, |d| now_ms > d)
            {
                r.status = ActionStatus::Unknown;
                r.reason = "execution_timeout".into();
                r.updated_at_ms = now_ms;
                result.push(r.clone());
            }
        }
        result.sort_by(|a, b| a.action_id.cmp(&b.action_id));
        result
    }
    pub fn expire_inflight(&self, now_ms: i64) -> Vec<ActionReceipt> {
        Self::expire_locked(&mut self.lock(), now_ms)
    }
    pub fn expire_inflight_now(&self) -> Vec<ActionReceipt> {
        self.expire_inflight(self.now_ms())
    }
    fn finish(
        s: &mut State,
        id: &str,
        status: ActionStatus,
        reason: &str,
        observed: ControlValue,
        now: i64,
    ) -> Result<ActionReceipt, AuthorityError> {
        let r = s
            .receipts
            .get_mut(id)
            .ok_or_else(|| error("action_not_found"))?;
        if r.status != ActionStatus::Executing {
            return Err(error("invalid_action_state"));
        }
        r.status = status;
        r.reason = reason.into();
        r.updated_at_ms = now;
        if observed != ControlValue::Null {
            r.observed_state = observed.clone();
            s.targets.get_mut(&r.target).unwrap().observed_state = observed;
        }
        Ok(r.clone())
    }
    pub fn report_result(
        &self,
        id: &str,
        reporter_session_id: &str,
        outcome: &str,
        reason: &str,
        observed: ControlValue,
        now_ms: i64,
    ) -> Result<ActionReceipt, AuthorityError> {
        let mut s = self.lock();
        let r = s
            .receipts
            .get(id)
            .ok_or_else(|| error("action_not_found"))?;
        if r.source != ActionSource::Auto
            || r.recognition_session_id.as_deref() != Some(reporter_session_id)
        {
            return Err(error("forbidden_reporter"));
        }
        Self::expire_locked(&mut s, now_ms);
        if s.receipts[id].status != ActionStatus::Executing {
            return Err(error("invalid_action_state"));
        }
        let outcome = ActionStatus::outcome(outcome)?;
        if self.config.strict_fencing && !wire_value(&observed) {
            return Err(error("invalid_observed_state"));
        }
        Self::finish(&mut s, id, outcome, reason, observed, now_ms)
    }
    pub fn report_result_now(
        &self,
        id: &str,
        session: &str,
        outcome: &str,
        reason: &str,
        observed: ControlValue,
    ) -> Result<ActionReceipt, AuthorityError> {
        self.report_result(id, session, outcome, reason, observed, self.now_ms())
    }
    /// Trusted in-process executor completion; never expose as Recognition's endpoint.
    pub fn finish_internal(
        &self,
        id: &str,
        outcome: &str,
        reason: &str,
        observed: ControlValue,
        now_ms: i64,
    ) -> Result<ActionReceipt, AuthorityError> {
        let status = ActionStatus::outcome(outcome)?;
        if self.config.strict_fencing && !wire_value(&observed) {
            return Err(error("invalid_observed_state"));
        }
        let mut s = self.lock();
        Self::expire_locked(&mut s, now_ms);
        Self::finish(&mut s, id, status, reason, observed, now_ms)
    }
    pub fn update_observed_state(
        &self,
        target: ControlTarget,
        observed: ControlValue,
    ) -> Result<TargetState, AuthorityError> {
        if self.config.strict_fencing && !wire_value(&observed) {
            return Err(error("invalid_observed_state"));
        }
        let mut s = self.lock();
        let t = s.targets.get_mut(&target).unwrap();
        t.observed_state = observed;
        Ok(t.clone())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::Path;
    use std::sync::{Arc, Barrier};

    #[test]
    fn conditional_cuts_only_advance_on_manual_selection() {
        let a = ControlAuthority::default();
        a.arm();
        a.hotkey_pause(true);
        a.manual_lock(ControlTarget::Presentation);
        a.hotkey_pause(false);
        let s = a.snapshot();
        assert!(s.targets[&ControlTarget::Presentation].locked);
        assert!(!s.targets[&ControlTarget::Program].locked);
        assert_eq!(a.program_manual_generation(), 0);
        let cut = |request: &str, generation: u64| {
            let mut p = ActionProposal::manual(request, ControlTarget::Program, "select_source", ControlValue::Null);
            p.expected_generation = Some(generation);
            a.submit_hotkey(p)
        };
        cut("one", 0).unwrap();
        assert_eq!(cut("two", 0).unwrap_err().0, "stale_view");
        assert_eq!(a.program_manual_generation(), 1);
        a.submit_now(ActionProposal::manual("operator", ControlTarget::Program, "select_source", ControlValue::Null)).unwrap();
        assert_eq!(cut("three", 1).unwrap_err().0, "stale_view");
        cut("four", 2).unwrap();
        assert_eq!(a.program_manual_generation(), 3);
    }

    #[test]
    fn hotkey_resume_preserves_operator_and_supervisor() {
        let a = ControlAuthority::default();
        let t = ControlTarget::Program;
        a.manual_lock(t);
        a.set_pause(t, PauseOwner::Supervisor, true);
        a.set_pause(t, PauseOwner::Hotkey, true);
        let state = a.set_pause(t, PauseOwner::Hotkey, false);
        assert!(state.locked && state.locks.operator && state.locks.supervisor);
        assert!(!state.locks.hotkey_pause);
        assert!(a.resume_auto(t).locked);
        assert!(!a.set_pause(t, PauseOwner::Supervisor, false).locked);
    }

    #[test]
    fn internal_completion_cannot_overwrite_expired_execution() {
        let authority=ControlAuthority::default();
        let r=authority.submit(ActionProposal::manual("late",ControlTarget::Presentation,"next",ControlValue::Null),0).unwrap();
        let r=authority.mark_executing(&r.action_id,0).unwrap();
        assert!(authority.finish_internal(&r.action_id,"completed","late",ControlValue::Null,r.exec_deadline_ms.unwrap()+1).is_err());
        let r=authority.get_receipt(&r.action_id).unwrap();
        assert_eq!(r.status,ActionStatus::Unknown);assert_eq!(r.reason,"execution_timeout");
    }
    #[test]
    fn fence_storage_stays_bounded_with_advancing_clock() {
        let authority=ControlAuthority::default();authority.rotate_recognition_session(Some("test".into())).unwrap();
        for now in 0..5000 {
            authority.issue_fence(1,None,now).unwrap();
            let state=authority.lock();assert!(state.fences.len()<=2);assert!(state.fence_ids.len()<=2);
        }
        authority.expire_inflight(5002);
        assert!(authority.lock().fences.is_empty());assert!(authority.lock().fence_ids.is_empty());
    }
    fn object(value: &ControlValue) -> &BTreeMap<String, ControlValue> {
        match value {
            ControlValue::Object(m) => m,
            other => panic!("expected object: {other:?}"),
        }
    }
    fn array(value: &ControlValue) -> &[ControlValue] {
        match value {
            ControlValue::Array(a) => a,
            other => panic!("expected array: {other:?}"),
        }
    }
    fn text(value: &ControlValue) -> &str {
        match value {
            ControlValue::String(s) => s,
            other => panic!("expected string: {other:?}"),
        }
    }
    fn integer(value: &ControlValue) -> i64 {
        value.clone().integer().unwrap()
    }
    fn boolean(value: &ControlValue) -> bool {
        match value {
            ControlValue::Bool(b) => *b,
            other => panic!("expected boolean: {other:?}"),
        }
    }
    fn target(args: &BTreeMap<String, ControlValue>) -> ControlTarget {
        ControlTarget::parse(text(&args["target"])).unwrap()
    }

    // This adapter only translates API shapes. It contains no authority rules,
    // expected-value substitutions, skipped operations, or hardware calls.
    fn execute_step(
        authority: &ControlAuthority,
        step: &ControlValue,
    ) -> BTreeMap<String, ControlValue> {
        let step = object(step);
        let op = text(&step["op"]);
        let now = integer(&step["now_ms"]);
        let args = object(&step["args"]);
        let mut receipt = None;
        let mut extra = BTreeMap::new();
        let result: Result<(), AuthorityError> = (|| {
            match op {
                "arm" => {
                    authority.arm();
                }
                "disarm" => {
                    authority.disarm();
                }
                "rotate_recognition_session" => {
                    authority.rotate_recognition_session(Some(
                        text(&args["recognition_session_id"]).into(),
                    ))?;
                }
                "issue_fence" => {
                    let fence = authority.issue_fence(
                        integer(&args["ttl_ms"]),
                        Some(text(&args["fence_id"]).into()),
                        now,
                    )?;
                    extra.insert("fence".into(), fence.to_value());
                }
                "manual_lock" => {
                    authority.manual_lock(target(args));
                }
                "manual_override" => {
                    authority.manual_override(target(args), integer(&args["suppress_ms"]), now);
                }
                "resume_auto" => {
                    authority.resume_auto(target(args));
                }
                "submit" => {
                    let proposal = ActionProposal::from_json(&step["args"].to_canonical_json())?;
                    receipt = Some(authority.submit(proposal, now)?);
                }
                "mark_executing" => {
                    receipt = Some(authority.mark_executing(text(&args["action_id"]), now)?);
                }
                "report_result" => {
                    receipt = Some(authority.report_result(
                        text(&args["action_id"]),
                        text(&args["reporter_session_id"]),
                        text(&args["outcome"]),
                        text(&args["reason"]),
                        args["observed_state"].clone(),
                        now,
                    )?);
                }
                "expire_inflight" => {
                    authority.expire_inflight(now);
                }
                "update_observed_state" => {
                    let state = authority
                        .update_observed_state(target(args), args["observed_state"].clone())?;
                    extra.insert("observed_state".into(), state.observed_state);
                }
                "get_receipt" => {
                    receipt = Some(
                        authority
                            .get_receipt(text(&args["action_id"]))
                            .ok_or_else(|| error("action_not_found"))?,
                    );
                }
                "snapshot" => {
                    extra.insert(
                        "observed_state".into(),
                        target_map(&authority.snapshot().targets, |t| t.observed_state.clone()),
                    );
                }
                other => panic!("unimplemented vector operation: {other}"),
            }
            Ok(())
        })();
        let (status, reason) = match result {
            Err(e) => ("rejected", e.0),
            Ok(()) => match &receipt {
                Some(r) => (r.status.as_str(), r.reason.clone()),
                None => ("ok", String::new()),
            },
        };
        let snapshot = authority.snapshot();
        let mut actual = BTreeMap::from([
            ("status".into(), string(status)),
            ("reason".into(), string(&reason)),
            (
                "generation".into(),
                target_map(&snapshot.targets, |t| number(t.generation)),
            ),
            ("armed".into(), ControlValue::Bool(snapshot.armed)),
            (
                "recognition_session_id".into(),
                optional_value(&snapshot.recognition_session_id),
            ),
            (
                "locked".into(),
                target_map(&snapshot.targets, |t| ControlValue::Bool(t.locked)),
            ),
            (
                "receipts".into(),
                ControlValue::Object(
                    snapshot
                        .receipts
                        .iter()
                        .map(|r| {
                            (
                                r.action_id.clone(),
                                ControlValue::Object(BTreeMap::from([
                                    ("status".into(), string(r.status.as_str())),
                                    ("reason".into(), string(&r.reason)),
                                ])),
                            )
                        })
                        .collect(),
                ),
            ),
        ]);
        if let Some(r) = receipt {
            actual.insert("action_id".into(), string(&r.action_id));
            actual.insert("receipt_generation".into(), number(r.generation));
            actual.insert("observed_state".into(), r.observed_state);
        }
        actual.extend(extra);
        actual
    }

    #[test]
    fn all_protocol_v1_vectors_12_scenarios_148_steps() {
        let path = Path::new(env!("CARGO_MANIFEST_DIR"))
            .join("../docs/contracts/control_authority_vectors.json");
        let contents = std::fs::read_to_string(path).expect("shared normative vectors must exist");
        let value = json::parse(&contents).expect("shared vectors must be strict JSON");
        let root = object(&value);
        assert_eq!(integer(&root["schema_version"]), 1);
        let scenarios = array(&root["scenarios"]);
        assert_eq!(scenarios.len(), 12);
        assert_eq!(
            scenarios
                .iter()
                .map(|s| array(&object(s)["steps"]).len())
                .sum::<usize>(),
            148
        );
        let mut ids = HashSet::new();
        let mut executed = 0;
        let mut fields_checked = 0;
        for scenario in scenarios {
            let scenario = object(scenario);
            let id = text(&scenario["id"]);
            assert!(ids.insert(id), "duplicate scenario ID: {id}");
            let init = object(&scenario["init"]);
            let authority = ControlAuthority::new(AuthorityConfig {
                boot_epoch: text(&init["boot_epoch"]).into(),
                armed: boolean(&init["armed"]),
                strict_fencing: boolean(&init["strict_fencing"]),
                dedup_ttl_ms: integer(&init["dedup_ttl_ms"]),
                exec_timeout_ms: integer(&init["exec_timeout_ms"]),
                max_receipts: init
                    .get("max_receipts")
                    .map(|v| v.clone().integer().unwrap())
                    .unwrap_or(512),
            })
            .unwrap();
            let steps = array(&scenario["steps"]);
            let mut previous_now = 0;
            for (index, step) in steps.iter().enumerate() {
                let now = integer(&object(step)["now_ms"]);
                assert!(
                    now >= previous_now,
                    "{id} step {index}: non-monotonic vector clock"
                );
                previous_now = now;
                let actual = execute_step(&authority, step);
                let expected = object(&object(step)["expect"]);
                for required in [
                    "status",
                    "reason",
                    "generation",
                    "armed",
                    "recognition_session_id",
                ] {
                    assert!(
                        expected.contains_key(required),
                        "{id} step {index}: missing required expectation {required}"
                    );
                }
                for (field, expected_value) in expected {
                    assert_eq!(
                        actual.get(field),
                        Some(expected_value),
                        "scenario {id}, step {index}, op {}, field {field}",
                        text(&object(step)["op"])
                    );
                    fields_checked += 1;
                }
                executed += 1;
            }
            println!("protocol v1: {id}: {} steps passed", steps.len());
        }
        assert_eq!(ids.len(), 12);
        assert_eq!(executed, 148);
        println!("protocol v1: 12 scenarios / {executed} steps / {fields_checked} expected fields passed");
    }

    #[test]
    fn eight_threads_manual_generations_and_one_auto_dedup_winner() {
        let authority = Arc::new(ControlAuthority::default());
        let barrier = Arc::new(Barrier::new(8));
        let mut workers = Vec::new();
        for worker in 0..8 {
            let a = authority.clone();
            let barrier = barrier.clone();
            workers.push(std::thread::spawn(move || {
                barrier.wait();
                let mut generations = Vec::new();
                for index in 0..32 {
                    let p = ActionProposal::manual(
                        format!("manual-{worker}-{index}"),
                        ControlTarget::Program,
                        "switch",
                        number(worker),
                    );
                    let r = a.submit(p, 0).unwrap();
                    assert_eq!(r.status, ActionStatus::Accepted);
                    if let Some(last) = generations.last() {
                        assert!(r.generation > *last);
                    }
                    generations.push(r.generation);
                }
                generations
            }));
        }
        let mut generations: Vec<_> = workers
            .into_iter()
            .flat_map(|w| w.join().unwrap())
            .collect();
        generations.sort_unstable();
        assert_eq!(generations, (1..=256).collect::<Vec<_>>());
        assert_eq!(
            authority.snapshot().targets[&ControlTarget::Program].generation,
            256
        );

        // A second barrier releases all eight AUTO submissions against one fence
        // and generation; concurrent MANUAL mutations have already completed.
        authority
            .rotate_recognition_session(Some("concurrent-session".into()))
            .unwrap();
        authority.arm();
        let fence = authority.issue_fence(1000, None, 0).unwrap();
        let mut workers = Vec::new();
        for worker in 0..8 {
            let a = authority.clone();
            let barrier = barrier.clone();
            let fence = fence.clone();
            workers.push(std::thread::spawn(move || {
                let mut p = ActionProposal::manual(
                    format!("auto-{worker}"),
                    ControlTarget::Ir,
                    "send_ir",
                    json::parse(if worker % 2 == 0 {
                        r#"{"code":"AA","enabled":true}"#
                    } else {
                        r#"{"enabled":true,"code":"AA"}"#
                    })
                    .unwrap(),
                );
                p.source = ActionSource::Auto;
                p.utterance_id = Some("shared-utterance".into());
                p.boot_epoch = Some(fence.boot_epoch);
                p.recognition_session_id = Some(fence.recognition_session_id);
                p.fence_id = Some(fence.fence_id);
                p.expected_generation = Some(fence.target_generations[&ControlTarget::Ir]);
                p.ttl_ms = Some(1000);
                p.capture_age_ms = Some(0);
                barrier.wait();
                a.submit(p, 0).unwrap()
            }));
        }
        let receipts: Vec<_> = workers.into_iter().map(|w| w.join().unwrap()).collect();
        assert_eq!(
            receipts
                .iter()
                .filter(|r| r.status == ActionStatus::Accepted && r.reason.is_empty())
                .count(),
            1
        );
        assert_eq!(
            receipts
                .iter()
                .filter(|r| r.status == ActionStatus::Rejected
                    && r.reason == "duplicate_utterance_action")
                .count(),
            7
        );
        assert_eq!(
            receipts
                .iter()
                .map(|r| &r.action_id)
                .collect::<HashSet<_>>()
                .len(),
            8
        );
        assert!(receipts.iter().all(|r| r.generation == 2));
    }
}
