//! Current-user Windows DPAPI credential storage (not machine-wide encryption).
//! Recovery requires the same Windows user profile/DPAPI keys: retain protected
//! account/profile backups, or re-enter credentials after account migration.
//! Use NTFS user-only ACLs on the vault directory; DPAPI does not enforce file ACLs.
//! Secrets are decrypted only on demand and never included in errors or Debug.
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use std::fmt;
use std::fs::{self, OpenOptions};
use std::io::{ErrorKind, Write};
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use windows::core::PCWSTR;
use windows::Win32::Foundation::{LocalFree, HLOCAL};
use windows::Win32::Security::Cryptography::{
    CryptProtectData, CryptUnprotectData, CRYPTPROTECT_UI_FORBIDDEN, CRYPT_INTEGER_BLOB,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VaultError {
    InvalidReference,
    InvalidSecret,
    InvalidFormat,
    CorruptCiphertext,
    Io(ErrorKind),
    Windows(i32),
}
impl fmt::Display for VaultError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{self:?}")
    }
}
impl std::error::Error for VaultError {}
fn io(e: std::io::Error) -> VaultError {
    VaultError::Io(e.kind())
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct VaultFile {
    version: u32,
    entries: BTreeMap<String, String>,
}
pub struct CredentialVault {
    path: PathBuf,
    entries: Mutex<BTreeMap<String, String>>,
}
impl CredentialVault {
    pub fn open_or_create(path: PathBuf) -> Result<Self, VaultError> {
        let entries = match fs::read(&path) {
            Ok(bytes) => {
                let file: VaultFile =
                    serde_json::from_slice(&bytes).map_err(|_| VaultError::InvalidFormat)?;
                if file.version != 1 {
                    return Err(VaultError::InvalidFormat);
                }
                for (key, value) in &file.entries {
                    validate_ref(key)?;
                    decode_hex(value)?;
                }
                file.entries
            }
            Err(e) if e.kind() == ErrorKind::NotFound => {
                let entries = BTreeMap::new();
                persist(&path, &entries)?;
                entries
            }
            Err(e) => return Err(io(e)),
        };
        Ok(Self {
            path,
            entries: Mutex::new(entries),
        })
    }
    pub fn put(&self, credential_ref: &str, secret: &str) -> Result<(), VaultError> {
        validate_ref(credential_ref)?;
        if secret.is_empty() {
            return Err(VaultError::InvalidSecret);
        }
        let encrypted = protect(secret.as_bytes())?;
        let mut entries = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        let mut next = entries.clone();
        next.insert(credential_ref.into(), encode_hex(&encrypted));
        persist(&self.path, &next)?;
        *entries = next;
        Ok(())
    }
    pub fn get(&self, credential_ref: &str) -> Result<Option<String>, VaultError> {
        validate_ref(credential_ref)?;
        let encrypted = self
            .entries
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .get(credential_ref)
            .cloned();
        match encrypted {
            None => Ok(None),
            Some(hex) => {
                let encrypted = decode_hex(&hex)?;
                let clear = unprotect(&encrypted)?;
                let text = std::str::from_utf8(clear.bytes())
                    .map_err(|_| VaultError::CorruptCiphertext)?
                    .to_owned();
                Ok(Some(text))
            }
        }
    }
    pub fn remove(&self, credential_ref: &str) -> Result<bool, VaultError> {
        validate_ref(credential_ref)?;
        let mut entries = self.entries.lock().unwrap_or_else(|e| e.into_inner());
        if !entries.contains_key(credential_ref) {
            return Ok(false);
        }
        let mut next = entries.clone();
        next.remove(credential_ref);
        persist(&self.path, &next)?;
        *entries = next;
        Ok(true)
    }
    pub fn list_refs(&self) -> Vec<String> {
        self.entries
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .keys()
            .cloned()
            .collect()
    }
}
fn validate_ref(s: &str) -> Result<(), VaultError> {
    if s.trim().is_empty() {
        Err(VaultError::InvalidReference)
    } else {
        Ok(())
    }
}
fn encode_hex(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut s = String::with_capacity(bytes.len() * 2);
    for b in bytes {
        s.push(HEX[(b >> 4) as usize] as char);
        s.push(HEX[(b & 15) as usize] as char);
    }
    s
}
fn decode_hex(s: &str) -> Result<Vec<u8>, VaultError> {
    if s.is_empty() || s.len() % 2 != 0 {
        return Err(VaultError::CorruptCiphertext);
    }
    s.as_bytes()
        .chunks_exact(2)
        .map(|pair| {
            let hi = (pair[0] as char)
                .to_digit(16)
                .ok_or(VaultError::CorruptCiphertext)?;
            let lo = (pair[1] as char)
                .to_digit(16)
                .ok_or(VaultError::CorruptCiphertext)?;
            Ok((hi * 16 + lo) as u8)
        })
        .collect()
}
// DPAPI owns this allocation. Drop wipes the plaintext before releasing it,
// including UTF-8 validation/error paths. No Debug implementation exposes it.
struct LocalBlob(CRYPT_INTEGER_BLOB);
impl LocalBlob {
    fn bytes(&self) -> &[u8] {
        if self.0.cbData == 0 {
            return &[];
        }
        // SAFETY: DPAPI returned cbData readable bytes allocated with LocalAlloc.
        unsafe { std::slice::from_raw_parts(self.0.pbData, self.0.cbData as usize) }
    }
}
impl Drop for LocalBlob {
    fn drop(&mut self) {
        if !self.0.pbData.is_null() {
            // SAFETY: exclusively owned LocalAlloc region; volatile writes are
            // retained even though the allocation is freed immediately afterward.
            unsafe {
                for i in 0..self.0.cbData as usize {
                    std::ptr::write_volatile(self.0.pbData.add(i), 0);
                }
                let _ = LocalFree(HLOCAL(self.0.pbData as *mut _));
            }
        }
    }
}
fn input_blob(bytes: &[u8]) -> Result<CRYPT_INTEGER_BLOB, VaultError> {
    Ok(CRYPT_INTEGER_BLOB {
        cbData: bytes
            .len()
            .try_into()
            .map_err(|_| VaultError::InvalidSecret)?,
        pbData: bytes.as_ptr() as *mut u8,
    })
}
fn protect(bytes: &[u8]) -> Result<Vec<u8>, VaultError> {
    let input = input_blob(bytes)?;
    let mut out = LocalBlob(CRYPT_INTEGER_BLOB::default());
    // SAFETY: the input slice is alive for the synchronous call. No prompt,
    // entropy, or machine-scope flag; output is released by LocalBlob.
    unsafe {
        CryptProtectData(
            &input,
            PCWSTR::null(),
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out.0,
        )
    }
    .map_err(|e| VaultError::Windows(e.code().0))?;
    Ok(out.bytes().to_vec())
}
fn unprotect(bytes: &[u8]) -> Result<LocalBlob, VaultError> {
    let input = input_blob(bytes)?;
    let mut out = LocalBlob(CRYPT_INTEGER_BLOB::default());
    // SAFETY: as above; requesting no description avoids a second allocation.
    unsafe {
        CryptUnprotectData(
            &input,
            None,
            None,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            &mut out.0,
        )
    }
    .map_err(|_| VaultError::CorruptCiphertext)?;
    Ok(out)
}
fn persist(path: &Path, entries: &BTreeMap<String, String>) -> Result<(), VaultError> {
    let bytes = serde_json::to_vec(&VaultFile {
        version: 1,
        entries: entries.clone(),
    })
    .map_err(|_| VaultError::InvalidFormat)?;
    atomic_write(path, &bytes)
}
fn atomic_write(path: &Path, bytes: &[u8]) -> Result<(), VaultError> {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let (temp, mut file) = loop {
        let temp = parent.join(format!(
            ".vault-{}-{}.tmp",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        match OpenOptions::new().create_new(true).write(true).open(&temp) {
            Ok(file) => break (temp, file),
            Err(e) if e.kind() == ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(io(e)),
        }
    };
    let result = (|| {
        file.write_all(bytes)?;
        file.sync_all()?;
        drop(file);
        fs::rename(&temp, path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(&temp);
    }
    result.map_err(io)
}

#[cfg(test)]
mod tests {
    use super::*;
    struct TempDir(PathBuf);
    impl TempDir {
        fn new() -> Self {
            use std::sync::atomic::{AtomicU64, Ordering};
            static NEXT: AtomicU64 = AtomicU64::new(0);
            loop {
                let p = Path::new(env!("CARGO_MANIFEST_DIR"))
                    .join("target")
                    .join(format!(
                        "vault-test-{}-{}",
                        std::process::id(),
                        NEXT.fetch_add(1, Ordering::Relaxed)
                    ));
                match fs::create_dir(&p) {
                    Ok(()) => return Self(p),
                    Err(e) if e.kind() == ErrorKind::AlreadyExists => continue,
                    Err(e) => panic!("{e}"),
                }
            }
        }
    }
    impl Drop for TempDir {
        fn drop(&mut self) {
            fs::remove_dir_all(&self.0).unwrap();
        }
    }
    #[test]
    fn dpapi_roundtrip_persistence_overwrite_remove_no_plaintext() {
        let dir = TempDir::new();
        let path = dir.0.join("vault.json");
        let v = CredentialVault::open_or_create(path.clone()).unwrap();
        for (key, secret) in [
            ("ascii", "unique-secret-1234"),
            ("unicode", "独立密码🔑-5678"),
        ] {
            v.put(key, secret).unwrap();
            assert!(v.get(key).unwrap().as_deref() == Some(secret));
            let raw = fs::read(&path).unwrap();
            assert!(
                !raw.windows(secret.len()).any(|w| w == secret.as_bytes()),
                "plaintext on disk"
            );
        }
        assert_eq!(v.list_refs(), ["ascii", "unicode"]);
        drop(v);
        let v = CredentialVault::open_or_create(path.clone()).unwrap();
        assert!(v.get("unicode").unwrap().as_deref() == Some("独立密码🔑-5678"));
        v.put("ascii", "replacement-password").unwrap();
        assert!(v.get("ascii").unwrap().as_deref() == Some("replacement-password"));
        let raw = fs::read(&path).unwrap();
        assert!(!raw.windows(20).any(|w| w == b"replacement-password"));
        assert!(v.remove("ascii").unwrap());
        assert!(!v.remove("ascii").unwrap());
        assert!(v.get("ascii").unwrap().is_none());
        assert_eq!(
            CredentialVault::open_or_create(path).unwrap().list_refs(),
            ["unicode"]
        );
        assert_eq!(fs::read_dir(&dir.0).unwrap().count(), 1);
    }
    #[test]
    fn validation_corruption_and_redacted_errors() {
        let dir = TempDir::new();
        let path = dir.0.join("vault.json");
        let v = CredentialVault::open_or_create(path.clone()).unwrap();
        assert_eq!(v.put(" ", "secret"), Err(VaultError::InvalidReference));
        assert_eq!(v.put("ref", ""), Err(VaultError::InvalidSecret));
        for hex in ["", "0", "gg"] {
            fs::write(
                &path,
                format!(r#"{{"version":1,"entries":{{"ref":"{hex}"}}}}"#),
            )
            .unwrap();
            assert!(matches!(
                CredentialVault::open_or_create(path.clone()),
                Err(VaultError::CorruptCiphertext)
            ));
        }
        fs::write(&path, r#"{"version":1,"entries":{"ref":"00112233"}}"#).unwrap();
        let corrupt = CredentialVault::open_or_create(path.clone()).unwrap();
        assert_eq!(corrupt.get("ref"), Err(VaultError::CorruptCiphertext));
        for raw in [
            r#"{"version":2,"entries":{}}"#,
            r#"{"version":1,"entries":{},"secret":"sensitive"}"#,
            "broken",
        ] {
            fs::write(&path, raw).unwrap();
            assert!(matches!(
                CredentialVault::open_or_create(path.clone()),
                Err(VaultError::InvalidFormat)
            ));
        }
    }
    #[test]
    fn failed_persist_does_not_mutate_memory() {
        let dir = TempDir::new();
        let path = dir.0.join("vault.json");
        let v = CredentialVault::open_or_create(path.clone()).unwrap();
        v.put("one", "old-secret").unwrap();
        fs::remove_file(&path).unwrap();
        fs::create_dir(&path).unwrap();
        assert!(v.put("one", "new-secret").is_err());
        assert!(v.get("one").unwrap().as_deref() == Some("old-secret"));
        assert!(v.remove("one").is_err());
        assert_eq!(v.list_refs(), ["one"]);
    }
}
