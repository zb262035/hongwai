use hongwai_director::{OutputRole, OverlayBitmap, RegionOverlay};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{
    collections::{BTreeMap, BTreeSet},
    io::{self, Write},
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::{SystemTime, UNIX_EPOCH},
};

pub fn safe_source_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}
fn default_font_family() -> String {
    "yahei".into()
}
fn default_text_color() -> String {
    "auto".into()
}
fn default_orientation() -> String {
    "horizontal".into()
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OverlayStyle {
    pub preset: String,
    pub font_size: String,
    #[serde(default = "default_font_family")]
    pub font_family: String,
    #[serde(default = "default_text_color")]
    pub text_color: String,
    #[serde(default = "default_orientation")]
    pub orientation: String,
}
#[derive(Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OverlayUpdate {
    pub enabled: bool,
    pub mode: String,
    pub text: String,
    pub style: OverlayStyle,
    pub x_permille: u16,
    pub y_permille: u16,
    pub width_permille: u16,
    pub opacity: u8,
    pub show_on_tv1: bool,
    pub show_on_tv2: bool,
    pub width: Option<u32>,
    pub height: Option<u32>,
    pub bgra_b64: Option<String>,
}
impl OverlayUpdate {
    fn validate(&self) -> Result<(), &'static str> {
        if !matches!(self.mode.as_str(), "text" | "image")
            || self.text.chars().count() > 40
            || self.text.chars().any(|c| c < '\u{20}')
            || !matches!(
                self.style.preset.as_str(),
                "dark" | "blue" | "red" | "orange" | "green" | "light" | "transparent"
            )
            || !matches!(
                self.style.font_size.as_str(),
                "xs" | "sm" | "md" | "lg" | "xl"
            )
            || !matches!(
                self.style.font_family.as_str(),
                "yahei" | "heiti" | "songti" | "kaiti" | "fangsong"
            )
            || !matches!(
                self.style.text_color.as_str(),
                "auto" | "white" | "black" | "yellow" | "orange" | "blue" | "red" | "green"
            )
            || !matches!(self.style.orientation.as_str(), "horizontal" | "vertical")
            || self.x_permille > 1000
            || self.y_permille > 1000
            || !(50..=1000).contains(&self.width_permille)
            || self.opacity < 51
        {
            return Err("invalid_overlay");
        }
        Ok(())
    }
}
#[derive(Clone, Serialize, Deserialize)]
struct Entry {
    #[serde(flatten)]
    metadata: OverlayUpdate,
    updated_at_ms: u64,
    bitmap_rev: Option<u64>,
}
#[derive(Clone, Serialize, Deserialize)]
struct State {
    revision: u64,
    #[serde(default)]
    bitmap_revision: u64,
    overlays: BTreeMap<String, Entry>,
    #[serde(skip)]
    bitmaps: BTreeMap<String, Arc<OverlayBitmap>>,
}
pub struct OverlayStore {
    dir: PathBuf,
    state: Mutex<State>,
}

/// Canonical RFC 4648 base64: no whitespace, padding only in the last quartet,
/// and unused bits must be zero.
pub fn decode_base64(s: &str) -> Result<Vec<u8>, &'static str> {
    fn digit(b: u8) -> Result<u32, &'static str> {
        Ok(match b {
            b'A'..=b'Z' => (b - b'A') as u32,
            b'a'..=b'z' => (b - b'a' + 26) as u32,
            b'0'..=b'9' => (b - b'0' + 52) as u32,
            b'+' => 62,
            b'/' => 63,
            _ => return Err("invalid_base64"),
        })
    }
    if s.len() > 400000 {
        return Err("overlay_too_large");
    }
    if s.len() % 4 != 0 {
        return Err("invalid_base64");
    }
    let mut out = Vec::with_capacity(s.len() / 4 * 3);
    for (i, q) in s.as_bytes().chunks_exact(4).enumerate() {
        let a = digit(q[0])?;
        let b = digit(q[1])?;
        let pad = if q[2] == b'=' {
            2
        } else if q[3] == b'=' {
            1
        } else {
            0
        };
        if pad > 0 && i + 1 != s.len() / 4 {
            return Err("invalid_base64");
        }
        if pad == 2 && (q[3] != b'=' || b & 15 != 0) {
            return Err("invalid_base64");
        }
        let c = if pad == 2 { 0 } else { digit(q[2])? };
        if pad == 1 && c & 3 != 0 {
            return Err("invalid_base64");
        }
        let d = if pad > 0 { 0 } else { digit(q[3])? };
        let n = (a << 18) | (b << 12) | (c << 6) | d;
        out.push((n >> 16) as u8);
        if pad < 2 {
            out.push((n >> 8) as u8);
        }
        if pad == 0 {
            out.push(n as u8);
        }
    }
    Ok(out)
}

/// Standard RFC 4648 encoder; opaque BGRA bytes are returned unchanged.
pub fn encode_base64(bytes: &[u8]) -> String {
    const ALPHABET: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    let mut out = String::with_capacity((bytes.len() + 2) / 3 * 4);
    for q in bytes.chunks(3) {
        let n = ((q[0] as u32) << 16)
            | ((q.get(1).copied().unwrap_or(0) as u32) << 8)
            | q.get(2).copied().unwrap_or(0) as u32;
        out.push(ALPHABET[(n >> 18) as usize] as char);
        out.push(ALPHABET[((n >> 12) & 63) as usize] as char);
        out.push(if q.len() > 1 {
            ALPHABET[((n >> 6) & 63) as usize] as char
        } else {
            '='
        });
        out.push(if q.len() > 2 {
            ALPHABET[(n & 63) as usize] as char
        } else {
            '='
        });
    }
    out
}

fn atomic_write(path: &Path, bytes: &[u8]) -> io::Result<()> {
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let (temp, mut f) = loop {
        let temp = path.with_extension(format!(
            "{}-{}.tmp",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        match std::fs::OpenOptions::new()
            .create_new(true)
            .write(true)
            .open(&temp)
        {
            Ok(f) => break (temp, f),
            Err(e) if e.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e),
        }
    };
    let result = (|| {
        f.write_all(bytes)?;
        f.sync_all()?;
        drop(f);
        // MoveFileExW replaces an existing destination atomically on Windows.
        #[cfg(windows)]
        {
            use std::os::windows::ffi::OsStrExt;
            #[link(name = "kernel32")]
            extern "system" {
                fn MoveFileExW(a: *const u16, b: *const u16, flags: u32) -> i32;
            }
            let a: Vec<u16> = temp.as_os_str().encode_wide().chain(Some(0)).collect();
            let b: Vec<u16> = path.as_os_str().encode_wide().chain(Some(0)).collect();
            if unsafe { MoveFileExW(a.as_ptr(), b.as_ptr(), 1 | 8) } == 0 {
                return Err(io::Error::last_os_error());
            }
            Ok(())
        }
        #[cfg(not(windows))]
        {
            std::fs::rename(&temp, path)
        }
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(temp);
    }
    result
}
impl OverlayStore {
    pub fn open(state_dir: impl AsRef<Path>) -> Self {
        let dir = state_dir.as_ref().join("overlays");
        let mut state = State {
            revision: 1,
            bitmap_revision: 1,
            overlays: BTreeMap::new(),
            bitmaps: BTreeMap::new(),
        };
        let mut referenced = BTreeSet::new();
        let mut cleanup = false;
        match std::fs::read(dir.join("overlays.json")) {
            Ok(bytes) => match serde_json::from_slice::<Value>(&bytes) {
                Ok(value)
                    if value["revision"].as_u64().is_some() && value["overlays"].is_object() =>
                {
                    cleanup = true;
                    state.revision = value["revision"].as_u64().unwrap().max(1);
                    state.bitmap_revision = value["bitmap_revision"]
                        .as_u64()
                        .unwrap_or(state.revision)
                        .max(state.revision);
                    for (id, raw) in value["overlays"].as_object().unwrap() {
                        if safe_source_id(id) {
                            if let Some(rev) = raw["bitmap_rev"].as_u64().filter(|r| *r > 0) {
                                referenced.insert(format!("{id}.r{rev}.bgra"));
                                state.bitmap_revision = state.bitmap_revision.max(rev);
                            }
                        }
                        let mut e = match serde_json::from_value::<Entry>(raw.clone()) {
                            Ok(e) => e,
                            Err(_) => {
                                eprintln!("Ignoring invalid overlay entry");
                                continue;
                            }
                        };
                        if !safe_source_id(id)
                            || e.metadata.validate().is_err()
                            || e.metadata.bgra_b64.is_some()
                        {
                            eprintln!("Ignoring invalid overlay metadata");
                            continue;
                        }
                        match (e.metadata.width, e.metadata.height, e.bitmap_rev) {
                            (Some(w), Some(h), Some(rev))
                                if rev > 0
                                    && (1..=640).contains(&w)
                                    && (1..=640).contains(&h)
                                    && w * h <= 65536 =>
                            {
                                let path = dir.join(format!("{id}.r{rev}.bgra"));
                                // Check the file size before allocating its bounded payload.
                                let bitmap = std::fs::metadata(&path)
                                    .ok()
                                    .filter(|m| m.len() == w as u64 * h as u64 * 4)
                                    .and_then(|_| std::fs::read(path).ok())
                                    .and_then(|bytes| OverlayBitmap::new(w, h, bytes).ok());
                                match bitmap {
                                    Some(b) => {
                                        state.bitmaps.insert(id.clone(), Arc::new(b));
                                    }
                                    None => {
                                        eprintln!(
                                            "Ignoring missing or corrupt overlay bitmap for {id}"
                                        );
                                        e.metadata.width = None;
                                        e.metadata.height = None;
                                    }
                                }
                            }
                            (None, None, None) => {}
                            _ => {
                                eprintln!("Ignoring invalid overlay dimensions");
                                continue;
                            }
                        }
                        state.overlays.insert(id.clone(), e);
                    }
                }
                _ => eprintln!("Ignoring corrupt overlays.json"),
            },
            Err(e) if e.kind() == io::ErrorKind::NotFound => {
                cleanup = true;
            }
            Err(_) => eprintln!("Cannot load overlays.json"),
        }
        if cleanup {
            if let Ok(files) = std::fs::read_dir(&dir) {
                for file in files.flatten() {
                    let name = file.file_name();
                    let name = name.to_string_lossy();
                    if let Some((id, rev)) =
                        name.strip_suffix(".bgra").and_then(|n| n.rsplit_once(".r"))
                    {
                        if safe_source_id(id) {
                            if let Ok(rev) = rev.parse::<u64>() {
                                state.bitmap_revision = state.bitmap_revision.max(rev);
                            }
                        }
                    }
                    if (name.ends_with(".bgra") && !referenced.contains(name.as_ref()))
                        || name.ends_with(".tmp")
                    {
                        if std::fs::remove_file(file.path()).is_err() {
                            eprintln!("Cannot remove orphan overlay file");
                        }
                    }
                }
            }
        }
        Self {
            dir,
            state: Mutex::new(state),
        }
    }
    fn persist(&self, s: &State) -> Result<(), &'static str> {
        std::fs::create_dir_all(&self.dir).map_err(|_| "overlay_storage_error")?;
        atomic_write(
            &self.dir.join("overlays.json"),
            &serde_json::to_vec(s).map_err(|_| "overlay_storage_error")?,
        )
        .map_err(|_| "overlay_storage_error")
    }
    pub fn put(&self, id: &str, mut update: OverlayUpdate) -> Result<Value, &'static str> {
        if !safe_source_id(id) {
            return Err("invalid_overlay");
        }
        update.validate()?;
        let bitmap_supplied = update.bgra_b64.is_some();
        let bitmap = match update.bgra_b64.take() {
            Some(b64) => {
                let (w, h) = update.width.zip(update.height).ok_or("invalid_overlay")?;
                if !(1..=640).contains(&w) || !(1..=640).contains(&h) || w * h > 65536 {
                    return Err("overlay_too_large");
                }
                Some(Arc::new(
                    OverlayBitmap::new(w, h, decode_base64(&b64)?)
                        .map_err(|_| "invalid_overlay")?,
                ))
            }
            None => {
                if update.width.is_some() || update.height.is_some() {
                    return Err("invalid_overlay");
                }
                None
            }
        };
        let mut guard = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let old_rev = guard.overlays.get(id).and_then(|e| e.bitmap_rev);
        if !bitmap_supplied
            && guard.bitmaps.contains_key(id)
            && guard
                .overlays
                .get(id)
                .is_some_and(|e| e.metadata.mode != update.mode)
        {
            return Err("missing_overlay_bitmap");
        }
        let bitmap = bitmap.or_else(|| guard.bitmaps.get(id).cloned());
        if update.enabled && bitmap.is_none() {
            return Err("missing_overlay_bitmap");
        }
        let bitmap_rev = if bitmap_supplied {
            guard.bitmap_revision = guard
                .bitmap_revision
                .max(guard.revision)
                .checked_add(1)
                .ok_or("overlay_storage_error")?;
            Some(guard.bitmap_revision)
        } else if bitmap.is_some() {
            old_rev
        } else {
            None
        };
        let mut next = guard.clone();
        next.revision = next
            .revision
            .checked_add(1)
            .ok_or("overlay_storage_error")?;
        update.width = bitmap.as_ref().map(|b| b.width);
        update.height = bitmap.as_ref().map(|b| b.height);
        next.overlays.insert(
            id.into(),
            Entry {
                metadata: update,
                bitmap_rev,
                updated_at_ms: SystemTime::now()
                    .duration_since(UNIX_EPOCH)
                    .unwrap_or_default()
                    .as_millis() as u64,
            },
        );
        let new_path = bitmap_rev
            .filter(|_| bitmap_supplied)
            .map(|rev| self.dir.join(format!("{id}.r{rev}.bgra")));
        if let Some(b) = bitmap {
            if let Some(path) = &new_path {
                std::fs::create_dir_all(&self.dir).map_err(|_| "overlay_storage_error")?;
                // This name has never been committed or written before. Old pixels stay immutable.
                atomic_write(path, &b.bgra).map_err(|_| "overlay_storage_error")?;
            }
            next.bitmaps.insert(id.into(), b);
        }
        if let Err(error) = self.persist(&next) {
            if let Some(path) = new_path {
                let _ = std::fs::remove_file(path);
            }
            return Err(error);
        }
        // The manifest rename above is the only commit point, including across process crashes.
        *guard = next;
        if old_rev != bitmap_rev {
            if let Some(rev) = old_rev {
                let _ = std::fs::remove_file(self.dir.join(format!("{id}.r{rev}.bgra")));
            }
        }
        Ok(json!({"revision":guard.revision,"overlay":Self::metadata(id,&guard)}))
    }
    pub fn bitmap(&self, id: &str) -> Option<Arc<OverlayBitmap>> {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .bitmaps
            .get(id)
            .cloned()
    }
    fn metadata(id: &str, s: &State) -> Value {
        let mut v = serde_json::to_value(&s.overlays[id]).unwrap();
        v.as_object_mut().unwrap().remove("bgra_b64");
        v["source_id"] = json!(id);
        v["has_bitmap"] = json!(s.bitmaps.contains_key(id));
        v
    }
    pub fn list_metadata(&self) -> Value {
        let s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let entries: BTreeMap<_, _> = s
            .overlays
            .keys()
            .map(|id| (id, Self::metadata(id, &s)))
            .collect();
        json!({"revision":s.revision,"overlays":entries})
    }
    pub fn contains(&self, id: &str) -> bool {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .overlays
            .contains_key(id)
    }
    pub fn remove(&self, id: &str) -> Result<(bool, u64), &'static str> {
        if !safe_source_id(id) {
            return Err("invalid_overlay");
        }
        let mut s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if !s.overlays.contains_key(id) {
            return Ok((false, s.revision));
        }
        let mut next = s.clone();
        next.overlays.remove(id);
        next.bitmaps.remove(id);
        next.revision = next
            .revision
            .checked_add(1)
            .ok_or("overlay_storage_error")?;
        let old_rev = s.overlays.get(id).and_then(|e| e.bitmap_rev);
        self.persist(&next)?;
        *s = next;
        if let Some(rev) = old_rev {
            let _ = std::fs::remove_file(self.dir.join(format!("{id}.r{rev}.bgra")));
        }
        Ok((true, s.revision))
    }
    fn snapshot(
        &self,
        include: impl Fn(&str, &OverlayUpdate) -> bool,
    ) -> (u64, BTreeMap<String, RegionOverlay>) {
        let s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        let map = s
            .overlays
            .iter()
            .filter_map(|(id, e)| {
                let m = &e.metadata;
                if !m.enabled || !include(id, m) {
                    return None;
                }
                s.bitmaps.get(id).map(|b| {
                    (
                        id.clone(),
                        RegionOverlay {
                            bitmap: b.clone(),
                            x_permille: m.x_permille,
                            y_permille: m.y_permille,
                            width_permille: m.width_permille,
                            opacity: m.opacity,
                        },
                    )
                })
            })
            .collect();
        (s.revision, map)
    }
    pub fn snapshot_for_role(&self, role: OutputRole) -> (u64, BTreeMap<String, RegionOverlay>) {
        self.snapshot(|_, m| match role {
            OutputRole::Tv1Layout => m.show_on_tv1,
            OutputRole::Tv2Program => m.show_on_tv2,
            _ => false,
        })
    }
    pub fn snapshot_for_source_preview(&self, id: &str) -> BTreeMap<String, RegionOverlay> {
        self.snapshot(|key, m| key == id && (m.show_on_tv1 || m.show_on_tv2))
            .1
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    pub struct Dir(pub PathBuf);
    impl Dir {
        pub fn new() -> Self {
            let p = std::env::current_dir()
                .unwrap()
                .join("target")
                .join(format!(
                    "overlay-test-{}-{}",
                    std::process::id(),
                    NEXT.fetch_add(1, Ordering::Relaxed)
                ));
            std::fs::create_dir_all(&p).unwrap();
            Self(p)
        }
    }
    impl Drop for Dir {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    pub fn payload() -> Value {
        json!({"enabled":true,"mode":"text","text":"label","style":{"preset":"dark","font_size":"md"},"x_permille":0,"y_permille":1000,"width_permille":250,"opacity":255,"show_on_tv1":true,"show_on_tv2":true,"width":1,"height":1,"bgra_b64":"AAD//w=="})
    }
    #[test]
    fn base64_strict_canonical_padding_and_alphabet() {
        for s in [
            "A", "AAA", "====", "AA=A", "=AAA", "AA==AAAA", "AB==", "AAB=", "AA-_", "AA\n=",
            " AAA", "!!!!",
        ] {
            assert!(decode_base64(s).is_err(), "{s}");
        }
        for (s, b) in [
            ("", vec![]),
            ("AA==", vec![0]),
            ("AAA=", vec![0, 0]),
            ("AAAA", vec![0, 0, 0]),
            ("/w==", vec![255]),
        ] {
            assert_eq!(decode_base64(s).unwrap(), b);
        }
        assert_eq!(decode_base64(&"A".repeat(400004)), Err("overlay_too_large"));
    }
    #[test]
    fn metadata_boundaries_missing_bitmap_and_paths() {
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        for id in ["", "../escape", "a/b", "a\\b", "a.b", &"a".repeat(129)] {
            assert!(store
                .put(id, serde_json::from_value(payload()).unwrap())
                .is_err());
            assert!(store.remove(id).is_err());
        }
        for (key, v) in [
            ("mode", json!("bad")),
            ("text", json!("a".repeat(41))),
            ("text", json!("a\nb")),
            ("x_permille", json!(1001)),
            ("y_permille", json!(1001)),
            ("width_permille", json!(49)),
            ("width_permille", json!(1001)),
            ("opacity", json!(50)),
            ("width", json!(641)),
            ("height", json!(641)),
            ("width", json!(0)),
            ("height", json!(0)),
            ("bgra_b64", json!("AA==")),
        ] {
            let mut v0 = payload();
            v0[key] = v;
            assert!(
                store.put("s", serde_json::from_value(v0).unwrap()).is_err(),
                "{key}"
            );
        }
        let mut v = payload();
        v["width"] = Value::Null;
        v["height"] = Value::Null;
        v["bgra_b64"] = Value::Null;
        assert_eq!(
            store
                .put("s", serde_json::from_value(v.clone()).unwrap())
                .unwrap_err(),
            "missing_overlay_bitmap"
        );
        v["enabled"] = json!(false);
        store
            .put("s", serde_json::from_value(v.clone()).unwrap())
            .unwrap();
        assert_eq!(store.list_metadata()["overlays"]["s"]["has_bitmap"], false);
        v["width"] = json!(1);
        assert!(store.put("s", serde_json::from_value(v).unwrap()).is_err());
        for (x, y, w, o) in [(0, 1000, 50, 51), (1000, 0, 500, 255)] {
            let mut v = payload();
            v["x_permille"] = json!(x);
            v["y_permille"] = json!(y);
            v["width_permille"] = json!(w);
            v["opacity"] = json!(o);
            store.put("s", serde_json::from_value(v).unwrap()).unwrap();
        }
    }
    #[test]
    fn overlay_extended_styles_tall_bitmap_and_legacy_style_defaults() {
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        let mut update = payload();
        update["width_permille"] = json!(1000);
        update["width"] = json!(100);
        update["height"] = json!(600);
        update["bgra_b64"] = json!(encode_base64(&vec![255; 100 * 600 * 4]));
        store
            .put("s", serde_json::from_value(update.clone()).unwrap())
            .unwrap();
        for (key, values) in [
            (
                "preset",
                vec![
                    "dark",
                    "blue",
                    "red",
                    "orange",
                    "green",
                    "light",
                    "transparent",
                ],
            ),
            ("font_size", vec!["xs", "sm", "md", "lg", "xl"]),
            (
                "font_family",
                vec!["yahei", "heiti", "songti", "kaiti", "fangsong"],
            ),
            (
                "text_color",
                vec![
                    "auto", "white", "black", "yellow", "orange", "blue", "red", "green",
                ],
            ),
            ("orientation", vec!["horizontal", "vertical"]),
        ] {
            for value in values {
                update["style"][key] = json!(value);
                store
                    .put("s", serde_json::from_value(update.clone()).unwrap())
                    .unwrap();
            }
            let before = store.list_metadata();
            let mut bad = update.clone();
            bad["style"][key] = json!("bad");
            assert_eq!(
                store
                    .put("s", serde_json::from_value(bad).unwrap())
                    .unwrap_err(),
                "invalid_overlay"
            );
            assert_eq!(store.list_metadata(), before);
        }
        let restored = OverlayStore::open(&d.0);
        assert_eq!(restored.list_metadata(), store.list_metadata());
        assert_eq!(restored.bitmap("s").unwrap().height, 600);
        // Old persisted styles contain only these two fields; new fields get safe defaults.
        let path = d.0.join("overlays/overlays.json");
        let mut data: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        data["overlays"]["s"]["style"] = json!({"preset":"dark","font_size":"md"});
        std::fs::write(path, serde_json::to_vec(&data).unwrap()).unwrap();
        let legacy = OverlayStore::open(&d.0);
        assert_eq!(
            legacy.list_metadata()["overlays"]["s"]["style"],
            json!({"preset":"dark","font_size":"md","font_family":"yahei","text_color":"auto","orientation":"horizontal"})
        );
        assert!(legacy.bitmap("s").is_some());
        update["width"] = json!(110);
        assert!(store
            .put("s", serde_json::from_value(update).unwrap())
            .is_err());
    }
    #[test]
    fn overlay_base64_encoder_rfc4648_and_binary_roundtrip() {
        for (plain, encoded) in [
            ("", ""),
            ("f", "Zg=="),
            ("fo", "Zm8="),
            ("foo", "Zm9v"),
            ("foob", "Zm9vYg=="),
            ("fooba", "Zm9vYmE="),
            ("foobar", "Zm9vYmFy"),
        ] {
            assert_eq!(encode_base64(plain.as_bytes()), encoded);
        }
        let bytes: Vec<u8> = (0..=255).cycle().take(65536 * 4).collect();
        assert_eq!(decode_base64(&encode_base64(&bytes)).unwrap(), bytes);
    }
    #[test]
    fn overlay_crash_recovery_uses_only_committed_version_and_collects_orphans() {
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        store
            .put("s", serde_json::from_value(payload()).unwrap())
            .unwrap();
        let before = store.list_metadata();
        let old_rev = before["overlays"]["s"]["bitmap_rev"].as_u64().unwrap();
        let dir = d.0.join("overlays");
        let old_path = dir.join(format!("s.r{old_rev}.bgra"));
        let pixels = std::fs::read(&old_path).unwrap();
        // Crash after writing new pixels, before the only commit point.
        for name in ["s.r100.bgra", "s.r99.bgra", "s.bgra", "pending.tmp"] {
            std::fs::write(dir.join(name), [1, 2, 3, 4]).unwrap();
        }
        drop(store);
        let store = OverlayStore::open(&d.0);
        assert_eq!(store.list_metadata(), before);
        assert_eq!(store.bitmap("s").unwrap().bgra, pixels);
        assert_eq!(std::fs::read(&old_path).unwrap(), pixels);
        assert_eq!(std::fs::read_dir(&dir).unwrap().count(), 2);
        let mut update = payload();
        update["bgra_b64"] = json!("AP8A/w==");
        store
            .put("s", serde_json::from_value(update).unwrap())
            .unwrap();
        let new_rev = store.list_metadata()["overlays"]["s"]["bitmap_rev"]
            .as_u64()
            .unwrap();
        assert!(new_rev > 100);
        assert!(!old_path.exists());
        // Crash after committing JSON, before collecting the old version.
        std::fs::write(&old_path, &pixels).unwrap();
        drop(store);
        let store = OverlayStore::open(&d.0);
        assert_eq!(encode_base64(&store.bitmap("s").unwrap().bgra), "AP8A/w==");
        assert!(!old_path.exists());
        store.remove("s").unwrap();
        assert!(!dir.join(format!("s.r{new_rev}.bgra")).exists());
        // Crash after committing DELETE, before collecting its bitmap.
        std::fs::write(dir.join(format!("s.r{new_rev}.bgra")), &pixels).unwrap();
        drop(store);
        let store = OverlayStore::open(&d.0);
        assert!(store.bitmap("s").is_none());
        assert_eq!(std::fs::read_dir(&dir).unwrap().count(), 1);
    }
    #[test]
    fn overlay_mode_change_requires_new_pixels_even_when_disabled() {
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        store
            .put("s", serde_json::from_value(payload()).unwrap())
            .unwrap();
        let before = store.list_metadata();
        for enabled in [true, false] {
            let mut update = payload();
            update["mode"] = json!("image");
            update["enabled"] = json!(enabled);
            for key in ["width", "height", "bgra_b64"] {
                update.as_object_mut().unwrap().remove(key);
            }
            assert_eq!(
                store
                    .put("s", serde_json::from_value(update).unwrap())
                    .unwrap_err(),
                "missing_overlay_bitmap"
            );
            assert_eq!(store.list_metadata(), before);
        }
        let mut update = payload();
        update["mode"] = json!("image");
        store
            .put("s", serde_json::from_value(update.clone()).unwrap())
            .unwrap();
        for key in ["width", "height", "bgra_b64"] {
            update[key] = Value::Null;
        }
        store
            .put("s", serde_json::from_value(update).unwrap())
            .unwrap();
        assert_eq!(store.list_metadata()["overlays"]["s"]["mode"], "image");
    }
    #[cfg(windows)]
    #[test]
    fn overlay_manifest_replace_failure_leaves_committed_files_untouched() {
        use std::os::windows::fs::OpenOptionsExt;
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        store
            .put("s", serde_json::from_value(payload()).unwrap())
            .unwrap();
        let before = store.list_metadata();
        let rev = before["overlays"]["s"]["bitmap_rev"].as_u64().unwrap();
        let path = d.0.join("overlays/overlays.json");
        let metadata = std::fs::read(&path).unwrap();
        let pixels_path = d.0.join(format!("overlays/s.r{rev}.bgra"));
        let pixels = std::fs::read(&pixels_path).unwrap();
        // Allow readers, deny replacement/deletion: the existing manifest stays intact.
        let locked = std::fs::OpenOptions::new()
            .read(true)
            .share_mode(1)
            .open(&path)
            .unwrap();
        let mut update = payload();
        update["bgra_b64"] = json!("AP8A/w==");
        assert!(store
            .put("s", serde_json::from_value(update).unwrap())
            .is_err());
        assert!(store.remove("s").is_err());
        assert_eq!(std::fs::read(&path).unwrap(), metadata);
        assert_eq!(std::fs::read(&pixels_path).unwrap(), pixels);
        assert_eq!(store.list_metadata(), before);
        assert_eq!(std::fs::read_dir(d.0.join("overlays")).unwrap().count(), 2);
        drop(locked);
        drop(store);
        assert_eq!(OverlayStore::open(&d.0).list_metadata(), before);
    }
    #[test]
    fn failed_commit_preserves_revision_pixels_and_metadata() {
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        store
            .put("s", serde_json::from_value(payload()).unwrap())
            .unwrap();
        let before = store.list_metadata();
        let pixels = std::fs::read(d.0.join(format!(
                "overlays/s.r{}.bgra",
                store.list_metadata()["overlays"]["s"]["bitmap_rev"]
                    .as_u64()
                    .unwrap()
            )))
        .unwrap();
        let metadata_path = d.0.join("overlays/overlays.json");
        let metadata = std::fs::read(&metadata_path).unwrap();
        std::fs::remove_file(&metadata_path).unwrap();
        std::fs::create_dir(&metadata_path).unwrap();
        let mut update = payload();
        update["bgra_b64"] = json!("AP8A/w==");
        assert!(store
            .put("s", serde_json::from_value(update).unwrap())
            .is_err());
        assert_eq!(store.list_metadata(), before);
        assert_eq!(
            std::fs::read(d.0.join(format!(
                    "overlays/s.r{}.bgra",
                    store.list_metadata()["overlays"]["s"]["bitmap_rev"]
                        .as_u64()
                        .unwrap()
                )))
            .unwrap(),
            pixels
        );
        assert!(store.remove("s").is_err());
        assert_eq!(store.list_metadata(), before);
        assert_eq!(
            std::fs::read(d.0.join(format!(
                    "overlays/s.r{}.bgra",
                    store.list_metadata()["overlays"]["s"]["bitmap_rev"]
                        .as_u64()
                        .unwrap()
                )))
            .unwrap(),
            pixels
        );
        std::fs::remove_dir(&metadata_path).unwrap();
        std::fs::write(&metadata_path, metadata).unwrap();
        assert_eq!(OverlayStore::open(&d.0).list_metadata(), before);
        assert_eq!(std::fs::read_dir(d.0.join("overlays")).unwrap().count(), 2);
    }
    #[test]
    fn invalid_loaded_entries_do_not_hide_valid_neighbors() {
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        store
            .put("good", serde_json::from_value(payload()).unwrap())
            .unwrap();
        let path = d.0.join("overlays/overlays.json");
        let mut value: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        let good = value["overlays"]["good"].clone();
        value["overlays"]["../bad"] = good.clone();
        value["overlays"]["bad"] = good.clone();
        value["overlays"]["bad"]["width"] = json!(641);
        value["overlays"]["bad_type"] = good;
        value["overlays"]["bad_type"]["enabled"] = json!(1);
        std::fs::write(path, serde_json::to_vec(&value).unwrap()).unwrap();
        let loaded = OverlayStore::open(&d.0);
        assert_eq!(loaded.snapshot_for_role(OutputRole::Tv1Layout).1.len(), 1);
        assert_eq!(
            loaded.list_metadata()["overlays"]
                .as_object()
                .unwrap()
                .len(),
            1
        );
    }
    #[test]
    fn concurrent_writes_have_unique_strictly_increasing_revisions() {
        let d = Dir::new();
        let store = Arc::new(OverlayStore::open(&d.0));
        let handles: Vec<_> = (0..8)
            .map(|i| {
                let store = store.clone();
                std::thread::spawn(move || {
                    store
                        .put(&format!("s{i}"), serde_json::from_value(payload()).unwrap())
                        .unwrap()["revision"]
                        .as_u64()
                        .unwrap()
                })
            })
            .collect();
        let mut revisions: Vec<_> = handles.into_iter().map(|h| h.join().unwrap()).collect();
        revisions.sort();
        assert_eq!(revisions, (2..=9).collect::<Vec<_>>());
        assert_eq!(
            store.list_metadata(),
            OverlayStore::open(&d.0).list_metadata()
        );
    }
    #[test]
    fn persistence_restart_overwrite_visibility_delete_and_corruption() {
        let d = Dir::new();
        let store = OverlayStore::open(&d.0);
        let initial = store.list_metadata()["revision"].as_u64().unwrap();
        store
            .put("s", serde_json::from_value(payload()).unwrap())
            .unwrap();
        assert_eq!(
            store.snapshot_for_role(OutputRole::Tv1Layout).0,
            initial + 1
        );
        assert_eq!(store.snapshot_for_role(OutputRole::Tv1Layout).1.len(), 1);
        let mut v = payload();
        for key in ["bgra_b64", "width", "height"] {
            v.as_object_mut().unwrap().remove(key);
        }
        v["show_on_tv1"] = json!(false);
        store
            .put("s", serde_json::from_value(v.clone()).unwrap())
            .unwrap();
        assert!(store.snapshot_for_role(OutputRole::Tv1Layout).1.is_empty());
        assert_eq!(store.snapshot_for_role(OutputRole::Tv2Program).1.len(), 1);
        assert_eq!(store.snapshot_for_source_preview("s").len(), 1);
        assert!(store.snapshot_for_source_preview("other").is_empty());
        let restored = OverlayStore::open(&d.0);
        assert_eq!(store.list_metadata(), restored.list_metadata());
        v["enabled"] = json!(false);
        restored
            .put("s", serde_json::from_value(v).unwrap())
            .unwrap();
        assert!(restored.snapshot_for_source_preview("s").is_empty());
        assert_eq!(
            restored.list_metadata()["overlays"]["s"]["has_bitmap"],
            true
        );
        std::fs::write(
            d.0.join(format!(
                "overlays/s.r{}.bgra",
                store.list_metadata()["overlays"]["s"]["bitmap_rev"]
                    .as_u64()
                    .unwrap()
            )),
            [0; 3],
        )
        .unwrap();
        let corrupt = OverlayStore::open(&d.0);
        assert!(corrupt
            .snapshot_for_role(OutputRole::Tv2Program)
            .1
            .is_empty());
        assert_eq!(
            corrupt.list_metadata()["overlays"]["s"]["has_bitmap"],
            false
        );
        std::fs::remove_file(d.0.join(format!(
                "overlays/s.r{}.bgra",
                store.list_metadata()["overlays"]["s"]["bitmap_rev"]
                    .as_u64()
                    .unwrap()
            )))
        .unwrap();
        assert_eq!(
            OverlayStore::open(&d.0).list_metadata()["overlays"]["s"]["has_bitmap"],
            false
        );
        let before = restored.list_metadata()["revision"].as_u64().unwrap();
        assert_eq!(restored.remove("s").unwrap(), (true, before + 1));
        assert_eq!(restored.remove("s").unwrap(), (false, before + 1));
        assert!(OverlayStore::open(&d.0).list_metadata()["overlays"]
            .as_object()
            .unwrap()
            .is_empty());
    }
}
