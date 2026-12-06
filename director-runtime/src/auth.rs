//! Four credential roles; secret-bearing types intentionally have no Debug.
use http::HeaderMap;
use std::collections::HashSet;
use std::fmt;
use std::sync::Mutex;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RecognitionPrincipal { pub session_id: String, pub active: bool }

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Role {
    Operator,
    Supervisor,
    Recognition,
    Bridge,
}
pub struct AuthConfig {
    pub operator_token: String,
    pub supervisor_token: String,
    pub recognition_token: String,
    pub bridge_token: String,
    pub allowed_hosts: HashSet<String>,
    pub allowed_console_origins: HashSet<String>,
    pub allowed_bridge_origins: HashSet<String>,
    pub cookie_name: String,
}
impl Default for AuthConfig {
    fn default() -> Self {
        Self {
            operator_token: String::new(),
            supervisor_token: String::new(),
            recognition_token: String::new(),
            bridge_token: String::new(),
            allowed_hosts: HashSet::new(),
            allowed_console_origins: HashSet::new(),
            allowed_bridge_origins: HashSet::new(),
            cookie_name: "hongwai_director_session".into(),
        }
    }
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AuthError {
    InvalidTokens,
    InvalidCookieName,
    InvalidAllowlist,
    EntropyUnavailable,
}
impl fmt::Display for AuthError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{self:?}")
    }
}
impl std::error::Error for AuthError {}

/// Length is not secret; all content bytes are compared without early exits.
/// Volatile reads prevent the optimizer replacing the loop with memcmp.
pub fn ct_eq(a: &[u8], b: &[u8]) -> bool {
    let mut diff = a.len() ^ b.len();
    for i in 0..a.len().max(b.len()) {
        let x = if i < a.len() {
            unsafe { std::ptr::read_volatile(a.as_ptr().add(i)) }
        } else {
            0
        };
        let y = if i < b.len() {
            unsafe { std::ptr::read_volatile(b.as_ptr().add(i)) }
        } else {
            0
        };
        diff |= (x ^ y) as usize;
    }
    diff == 0
}
pub struct AuthPolicy {
    config: AuthConfig,
    session_cookie: String,
    recognition: Mutex<Vec<(String, RecognitionPrincipal)>>,
}
impl AuthPolicy {
    pub fn new(config: AuthConfig) -> Result<Self, AuthError> {
        let tokens = [
            &config.operator_token,
            &config.supervisor_token,
            &config.recognition_token,
            &config.bridge_token,
        ];
        if tokens
            .iter()
            .any(|s| s.chars().count() < 32 || s.contains(['\r', '\n']))
        {
            return Err(AuthError::InvalidTokens);
        }
        for i in 0..tokens.len() {
            for j in i + 1..tokens.len() {
                if ct_eq(tokens[i].as_bytes(), tokens[j].as_bytes()) {
                    return Err(AuthError::InvalidTokens);
                }
            }
        }
        if config.cookie_name.is_empty()
            || !config
                .cookie_name
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
        {
            return Err(AuthError::InvalidCookieName);
        }
        if config.allowed_hosts.is_empty()
            || config
                .allowed_hosts
                .iter()
                .any(|s| s.trim() != s || s.is_empty() || s.contains(['\r', '\n', '/', '@']))
        {
            return Err(AuthError::InvalidAllowlist);
        }
        for origin in config
            .allowed_console_origins
            .iter()
            .chain(&config.allowed_bridge_origins)
        {
            let uri: http::Uri = origin.parse().map_err(|_| AuthError::InvalidAllowlist)?;
            if !matches!(uri.scheme_str(), Some("http" | "https"))
                || uri.authority().is_none()
                || uri.path_and_query().map_or(false, |p| p.as_str() != "/")
                || origin.ends_with('/')
                || origin.contains('@')
            {
                return Err(AuthError::InvalidAllowlist);
            }
        }
        let mut random = [0u8; 32];
        entropy(&mut random)?;
        let session_cookie = random.iter().map(|b| format!("{b:02x}")).collect();
        let recognition = Mutex::new(vec![(config.recognition_token.clone(), RecognitionPrincipal { session_id: "bootstrap".into(), active: true })]);
        Ok(Self {
            recognition,
            config,
            session_cookie,
        })
    }
    pub fn is_active_session(&self, session_id:&str)->bool {
        self.recognition.lock().unwrap().iter().any(|(_,p)|p.active && p.session_id==session_id)
    }
    pub fn validate_host(&self, host: Option<&str>) -> bool {
        host.map_or(false, |h| self.config.allowed_hosts.contains(h))
    }
    pub fn validate_console_origin(&self, origin: Option<&str>, allow_absent: bool) -> bool {
        origin.map_or(allow_absent, |o| {
            self.config.allowed_console_origins.contains(o)
        })
    }
    pub fn validate_bridge_origin(&self, origin: Option<&str>) -> bool {
        origin.map_or(true, |o| {
            self.config.allowed_bridge_origins.contains(o)
                || self.config.allowed_console_origins.contains(o)
        })
    }
    pub fn bind_initial_session(&self, session: &str) {
        let mut entries = self.recognition.lock().unwrap_or_else(|e| e.into_inner());
        if entries.len() == 1 && entries[0].1.session_id == "bootstrap" { entries[0].1.session_id = session.into(); }
    }
    pub fn rotate_recognition_token(&self, session: &str) -> String {
        let mut bytes = [0; 32];
        entropy(&mut bytes).expect("OS entropy unavailable");
        let token: String = bytes.iter().map(|b| format!("{b:02x}")).collect();
        let mut entries = self.recognition.lock().unwrap_or_else(|e| e.into_inner());
        for (_, p) in entries.iter_mut() { p.active = false; }
        if entries.len() >= 17 { entries.remove(0); }
        entries.push((token.clone(), RecognitionPrincipal { session_id: session.into(), active: true }));
        token
    }
    pub fn authenticate_http(&self, headers: &HeaderMap) -> Option<Role> {
        self.authenticate_http_principal(headers).map(|(role, _)| role)
    }
    pub fn authenticate_http_principal(&self, headers: &HeaderMap) -> Option<(Role, Option<RecognitionPrincipal>)> {
        // An explicit Authorization header wins. Bad bearer never falls back to a cookie.
        if headers.contains_key(http::header::AUTHORIZATION) {
            if headers.get_all(http::header::AUTHORIZATION).iter().count() != 1 {
                return None;
            }
            let value = headers.get(http::header::AUTHORIZATION)?.to_str().ok()?;
            let token = value.strip_prefix("Bearer ")?;
            let operator = ct_eq(token.as_bytes(), self.config.operator_token.as_bytes());
            let supervisor = ct_eq(token.as_bytes(), self.config.supervisor_token.as_bytes());
            let mut recognition = None;
            for (credential, principal) in self.recognition.lock().unwrap_or_else(|e| e.into_inner()).iter() {
                if ct_eq(token.as_bytes(), credential.as_bytes()) { recognition = Some(principal.clone()); }
            }
            return if operator {
                Some((Role::Operator, None))
            } else if supervisor {
                Some((Role::Supervisor, None))
            } else if let Some(principal) = recognition {
                Some((Role::Recognition, Some(principal)))
            } else {
                None
            };
        }
        if headers.get_all(http::header::ORIGIN).iter().count() > 1
            || headers
                .get(http::header::ORIGIN)
                .map_or(false, |v| v.to_str().is_err())
            || !self.validate_console_origin(
                headers
                    .get(http::header::ORIGIN)
                    .and_then(|v| v.to_str().ok()),
                true,
            )
        {
            return None;
        }
        let mut found = None;
        for line in headers.get_all(http::header::COOKIE) {
            for part in line.to_str().ok()?.split(';') {
                if let Some((name, value)) = part.trim().split_once('=') {
                    if name == self.config.cookie_name {
                        if found.is_some() {
                            return None;
                        }
                        found = Some(value);
                    }
                }
            }
        }
        found
            .filter(|v| ct_eq(v.as_bytes(), self.session_cookie.as_bytes()))
            .map(|_| (Role::Operator, None))
    }
    pub fn verify_operator_login(&self, token: &str) -> bool {
        ct_eq(token.as_bytes(), self.config.operator_token.as_bytes())
    }
    pub fn verify_bridge_token(&self, token: &str) -> bool {
        ct_eq(token.as_bytes(), self.config.bridge_token.as_bytes())
    }
    pub fn session_cookie_header(&self) -> String {
        format!(
            "{}={}; Path=/; HttpOnly; SameSite=Strict",
            self.config.cookie_name, self.session_cookie
        )
    }
}
pub fn check_route_role(role: Role, allowed: &[Role]) -> Result<(), u16> {
    if allowed.contains(&role) {
        Ok(())
    } else {
        Err(403)
    }
}
#[cfg(windows)]
fn entropy(bytes: &mut [u8]) -> Result<(), AuthError> {
    use windows::Win32::Security::Cryptography::{
        BCryptGenRandom, BCRYPT_ALG_HANDLE, BCRYPT_USE_SYSTEM_PREFERRED_RNG,
    };
    // SAFETY: system-preferred CSPRNG writes only the supplied live slice.
    unsafe {
        BCryptGenRandom(
            BCRYPT_ALG_HANDLE::default(),
            bytes,
            BCRYPT_USE_SYSTEM_PREFERRED_RNG,
        )
    }
    .map_err(|_| AuthError::EntropyUnavailable)
}
#[cfg(unix)]
fn entropy(bytes: &mut [u8]) -> Result<(), AuthError> {
    use std::io::Read;
    std::fs::File::open("/dev/urandom")
        .and_then(|mut f| f.read_exact(bytes))
        .map_err(|_| AuthError::EntropyUnavailable)
}
#[cfg(not(any(windows, unix)))]
fn entropy(_: &mut [u8]) -> Result<(), AuthError> {
    Err(AuthError::EntropyUnavailable)
}

#[cfg(test)]
pub(crate) fn test_config() -> AuthConfig {
    AuthConfig {
        operator_token: "o".repeat(32),
        supervisor_token: "s".repeat(32),
        recognition_token: "r".repeat(32),
        bridge_token: "b".repeat(32),
        allowed_hosts: HashSet::from(["127.0.0.1".into()]),
        allowed_console_origins: HashSet::from(["http://127.0.0.1:35890".into()]),
        allowed_bridge_origins: HashSet::from(["http://localhost:35891".into()]),
        ..Default::default()
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn tokens_entropy_and_constant_time_comparison() {
        assert!(ct_eq(b"abc", b"abc"));
        assert!(!ct_eq(b"abc", b"abd"));
        assert!(!ct_eq(b"abc", b"abc\0"));
        assert!(ct_eq(b"", b""));
        let a = AuthPolicy::new(test_config()).unwrap();
        let b = AuthPolicy::new(test_config()).unwrap();
        assert_eq!(a.session_cookie.len(), 64);
        assert!(!ct_eq(
            a.session_cookie.as_bytes(),
            b.session_cookie.as_bytes()
        ));
        assert!(!a.verify_bridge_token(&"o".repeat(32)));
        assert!(a.verify_bridge_token(&"b".repeat(32)));
        let mut bad = test_config();
        bad.bridge_token = bad.operator_token.clone();
        assert!(matches!(
            AuthPolicy::new(bad),
            Err(AuthError::InvalidTokens)
        ));
        let mut bad = test_config();
        bad.operator_token = "short".into();
        assert!(matches!(
            AuthPolicy::new(bad),
            Err(AuthError::InvalidTokens)
        ));
        let mut bad = test_config();
        bad.operator_token.push('\n');
        assert!(matches!(
            AuthPolicy::new(bad),
            Err(AuthError::InvalidTokens)
        ));
    }
    #[test]
    fn recognition_rotation_retains_bounded_session_principals() {
        let policy=AuthPolicy::new(test_config()).unwrap();
        policy.bind_initial_session("initial");
        let mut headers=HeaderMap::new();headers.insert("authorization",format!("Bearer {}","r".repeat(32)).parse().unwrap());
        let token=policy.rotate_recognition_token("new");
        assert_eq!(token.len(),64);assert!(token.bytes().all(|b|b.is_ascii_hexdigit()));
        assert_eq!(policy.authenticate_http_principal(&headers).unwrap().1.unwrap(),RecognitionPrincipal {session_id:"initial".into(),active:false});
        headers.insert("authorization",format!("Bearer {token}").parse().unwrap());
        assert!(policy.authenticate_http_principal(&headers).unwrap().1.unwrap().active);
        for i in 0..50 {policy.rotate_recognition_token(&format!("session-{i}"));}
        assert_eq!(policy.recognition.lock().unwrap().len(),17);
    }
    #[test]
    fn origins_cookies_and_four_roles() {
        let p = AuthPolicy::new(test_config()).unwrap();
        assert!(p.validate_host(Some("127.0.0.1")));
        assert!(!p.validate_host(Some("127.0.0.1.evil")));
        assert!(!p.validate_console_origin(Some("http://127.0.0.1:35891"), true));
        assert!(!p.validate_console_origin(None, false));
        assert!(p.validate_bridge_origin(Some("http://localhost:35891")));
        assert!(p.validate_bridge_origin(None));
        for (token, role) in [
            ("o", Some(Role::Operator)),
            ("s", Some(Role::Supervisor)),
            ("r", Some(Role::Recognition)),
            ("b", None),
        ] {
            let mut headers = HeaderMap::new();
            headers.insert(
                "authorization",
                format!("Bearer {}", token.repeat(32)).parse().unwrap(),
            );
            assert_eq!(p.authenticate_http(&headers), role);
        }
        let header = p.session_cookie_header();
        assert!(header.contains("HttpOnly"));
        assert!(header.contains("SameSite=Strict"));
        assert!(!header.contains("Domain="));
        let mut h = HeaderMap::new();
        h.insert("cookie", header.split(';').next().unwrap().parse().unwrap());
        assert_eq!(p.authenticate_http(&h), Some(Role::Operator));
        h.insert("origin", "http://localhost:35891".parse().unwrap());
        assert_eq!(p.authenticate_http(&h), None);
        for role in [
            Role::Operator,
            Role::Supervisor,
            Role::Recognition,
            Role::Bridge,
        ] {
            for allowed in [
                Role::Operator,
                Role::Supervisor,
                Role::Recognition,
                Role::Bridge,
            ] {
                assert_eq!(
                    check_route_role(role, &[allowed]),
                    if role == allowed { Ok(()) } else { Err(403) }
                );
            }
        }
    }
}
