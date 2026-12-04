//! Normalized layouts, independent draft editing, and credential-free persistence.
use std::collections::{BTreeMap, HashSet};
use std::fmt;
use std::path::Path;
use std::sync::Mutex;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FitMode {
    Contain,
    Cover,
    Stretch,
}
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct NormalizedRect {
    pub x: f64,
    pub y: f64,
    pub w: f64,
    pub h: f64,
}
impl NormalizedRect {
    pub fn new(x: f64, y: f64, w: f64, h: f64) -> Result<Self, LayoutError> {
        let rect = Self { x, y, w, h };
        rect.validate()?;
        Ok(rect)
    }
    pub fn validate(&self) -> Result<(), LayoutError> {
        if [self.x, self.y, self.w, self.h]
            .iter()
            .all(|v| v.is_finite())
            && self.x >= 0.0
            && self.y >= 0.0
            && self.w > 0.0
            && self.h > 0.0
            && self.x + self.w <= 1.0 + 1e-9
            && self.y + self.h <= 1.0 + 1e-9
        {
            Ok(())
        } else {
            Err(LayoutError::InvalidRect)
        }
    }
}
#[derive(Debug, Clone, PartialEq)]
pub struct LayoutRegion {
    pub region_id: String,
    pub source_id: String,
    pub rect: NormalizedRect,
    pub z_order: i32,
    pub fit: FitMode,
}
#[derive(Debug, Clone, PartialEq)]
pub struct LayoutSpec {
    pub name: String,
    pub regions: Vec<LayoutRegion>,
}
impl LayoutSpec {
    pub fn single(source_id: &str) -> Result<Self, LayoutError> {
        Self::preset("single", &[source_id], &[(0.0, 0.0, 1.0, 1.0)])
    }
    pub fn quad_2x2(sources: [&str; 4]) -> Result<Self, LayoutError> {
        Self::preset(
            "quad_2x2",
            &sources,
            &[
                (0.0, 0.0, 0.5, 0.5),
                (0.5, 0.0, 0.5, 0.5),
                (0.0, 0.5, 0.5, 0.5),
                (0.5, 0.5, 0.5, 0.5),
            ],
        )
    }
    pub fn main_plus_side(main: &str, sides: [&str; 3]) -> Result<Self, LayoutError> {
        Self::preset(
            "main_plus_side",
            &[main, sides[0], sides[1], sides[2]],
            &[
                (0.0, 0.0, 0.75, 1.0),
                (0.75, 0.0, 0.25, 1.0 / 3.0),
                (0.75, 1.0 / 3.0, 0.25, 1.0 / 3.0),
                (0.75, 2.0 / 3.0, 0.25, 1.0 / 3.0),
            ],
        )
    }
    fn preset(
        name: &str,
        sources: &[&str],
        rects: &[(f64, f64, f64, f64)],
    ) -> Result<Self, LayoutError> {
        let regions = sources
            .iter()
            .zip(rects)
            .enumerate()
            .map(|(i, (s, &(x, y, w, h)))| LayoutRegion {
                region_id: format!("region-{}", i + 1),
                source_id: (*s).into(),
                rect: NormalizedRect { x, y, w, h },
                z_order: i as i32,
                fit: FitMode::Contain,
            })
            .collect();
        let spec = Self {
            name: name.into(),
            regions,
        };
        spec.validate()?;
        Ok(spec)
    }
    pub fn validate(&self) -> Result<(), LayoutError> {
        if self.name.trim().is_empty() {
            return Err(LayoutError::InvalidName);
        }
        let mut ids = HashSet::new();
        for region in &self.regions {
            if region.region_id.trim().is_empty() {
                return Err(LayoutError::InvalidRegionId);
            }
            if !ids.insert(&region.region_id) {
                return Err(LayoutError::DuplicateRegionId(region.region_id.clone()));
            }
            if region.source_id.trim().is_empty() {
                return Err(LayoutError::InvalidSourceId);
            }
            region.rect.validate()?;
        }
        Ok(())
    }
    pub fn regions_by_z(&self) -> Vec<LayoutRegion> {
        let mut regions = self.regions.clone();
        regions.sort_by(|a, b| (a.z_order, &a.region_id).cmp(&(b.z_order, &b.region_id)));
        regions
    }
    pub fn to_json(&self) -> String {
        let regions: Vec<_> = self.regions.iter().map(|r| format!(
            "{{\"region_id\":{},\"source_id\":{},\"rect\":{{\"x\":{},\"y\":{},\"w\":{},\"h\":{}}},\"z_order\":{},\"fit\":{}}}",
            json::quote(&r.region_id),json::quote(&r.source_id),r.rect.x,r.rect.y,r.rect.w,r.rect.h,r.z_order,
            json::quote(match r.fit { FitMode::Contain=>"contain",FitMode::Cover=>"cover",FitMode::Stretch=>"stretch" }))).collect();
        format!(
            "{{\"name\":{},\"regions\":[{}]}}",
            json::quote(&self.name),
            regions.join(",")
        )
    }
    pub fn from_json(text: &str) -> Result<Self, LayoutError> {
        Self::parse(text)
            .map_err(LayoutError::InvalidJson)
            .and_then(|s| {
                s.validate()?;
                Ok(s)
            })
    }
    fn parse(text: &str) -> Result<Self, String> {
        let mut obj = json::parse(text)?.object()?;
        let name = json::take(&mut obj, "name")?.string()?;
        let mut regions = Vec::new();
        for value in json::take(&mut obj, "regions")?.array()? {
            let mut r = value.object()?;
            let region_id = json::take(&mut r, "region_id")?.string()?;
            let source_id = json::take(&mut r, "source_id")?.string()?;
            let mut rect = json::take(&mut r, "rect")?.object()?;
            let rect_value = NormalizedRect {
                x: json::take(&mut rect, "x")?.float()?,
                y: json::take(&mut rect, "y")?.float()?,
                w: json::take(&mut rect, "w")?.float()?,
                h: json::take(&mut rect, "h")?.float()?,
            };
            json::finished(rect)?;
            let z_order = json::take(&mut r, "z_order")?.integer()?;
            let fit = match json::take(&mut r, "fit")?.string()?.as_str() {
                "contain" => FitMode::Contain,
                "cover" => FitMode::Cover,
                "stretch" => FitMode::Stretch,
                _ => return Err("invalid fit".into()),
            };
            json::finished(r)?;
            regions.push(LayoutRegion {
                region_id,
                source_id,
                rect: rect_value,
                z_order,
                fit,
            });
        }
        json::finished(obj)?;
        Ok(Self { name, regions })
    }
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LayoutError {
    InvalidName,
    InvalidRegionId,
    DuplicateRegionId(String),
    InvalidSourceId,
    InvalidRect,
    InvalidJson(String),
    Io(String),
}
impl fmt::Display for LayoutError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{self:?}")
    }
}
impl std::error::Error for LayoutError {}
struct LayoutState {
    active: LayoutSpec,
    draft: LayoutSpec,
    revision: u64,
}
pub struct LayoutManager {
    state: Mutex<LayoutState>,
}
impl LayoutManager {
    pub fn new(initial: LayoutSpec) -> Result<Self, LayoutError> {
        initial.validate()?;
        Ok(Self {
            state: Mutex::new(LayoutState {
                active: initial.clone(),
                draft: initial,
                revision: 0,
            }),
        })
    }
    pub fn set_draft(&self, spec: LayoutSpec) -> Result<LayoutSpec, LayoutError> {
        spec.validate()?;
        self.state.lock().unwrap_or_else(|e| e.into_inner()).draft = spec.clone();
        Ok(spec)
    }
    pub fn preview(&self) -> LayoutSpec {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .draft
            .clone()
    }
    pub fn active(&self) -> (u64, LayoutSpec) {
        let s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        (s.revision, s.active.clone())
    }
    pub fn apply_draft(&self) -> (u64, LayoutSpec) {
        let mut s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        s.active = s.draft.clone();
        s.revision = s
            .revision
            .checked_add(1)
            .expect("layout revision exhausted");
        (s.revision, s.active.clone())
    }
    pub fn discard_draft(&self) -> LayoutSpec {
        let mut s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        s.draft = s.active.clone();
        s.draft.clone()
    }
    pub fn save_active_to_file(&self, path: &Path) -> Result<(), LayoutError> {
        atomic_write(path, &self.active().1.to_json()).map_err(LayoutError::Io)
    }
    pub fn load_active_from_file(&self, path: &Path) -> Result<(u64, LayoutSpec), LayoutError> {
        let text = std::fs::read_to_string(path).map_err(|e| LayoutError::Io(e.to_string()))?;
        let spec = LayoutSpec::from_json(&text)?;
        let mut s = self.state.lock().unwrap_or_else(|e| e.into_inner());
        s.active = spec.clone();
        s.draft = spec;
        s.revision = s
            .revision
            .checked_add(1)
            .expect("layout revision exhausted");
        Ok((s.revision, s.active.clone()))
    }
}

/// Same-directory, exclusive temporary file, synced before atomic replacement.
/// Rust's Windows fs::rename uses MoveFileExW with REPLACE_EXISTING (no delete gap).
pub(crate) fn atomic_write(path: &Path, text: &str) -> Result<(), String> {
    use std::io::Write;
    use std::sync::atomic::{AtomicU64, Ordering};
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));
    let (temp, mut file) = loop {
        let temp = parent.join(format!(
            ".director-{}-{}.tmp",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        match std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&temp)
        {
            Ok(file) => break (temp, file),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(e) => return Err(e.to_string()),
        }
    };
    let result = (|| {
        file.write_all(text.as_bytes())?;
        file.sync_all()?;
        drop(file);
        std::fs::rename(&temp, path)
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(&temp);
    }
    result.map_err(|e| e.to_string())
}

// Shared private JSON codec: strict grammar, duplicate/unknown field rejection,
// bounded nesting, UTF-16 surrogate pairs, and exact integer parsing.
pub(crate) mod json {
    use super::BTreeMap;
    #[derive(Debug, Clone, PartialEq)]
    pub enum Value {
        Object(BTreeMap<String, Value>),
        Array(Vec<Value>),
        String(String),
        Number(String),
        Bool(bool),
        Null,
    }
    impl Value {
        /// Deterministic JSON: object keys sorted recursively, arrays unchanged.
        pub fn to_canonical_json(&self) -> String {
            match self {
                Self::Object(v) => format!(
                    "{{{}}}",
                    v.iter()
                        .map(|(k, v)| format!("{}:{}", quote(k), v.to_canonical_json()))
                        .collect::<Vec<_>>()
                        .join(",")
                ),
                Self::Array(v) => format!(
                    "[{}]",
                    v.iter()
                        .map(Self::to_canonical_json)
                        .collect::<Vec<_>>()
                        .join(",")
                ),
                Self::String(v) => quote(v),
                Self::Number(v) => {
                    if v == "-0" {
                        "0".into()
                    } else {
                        v.clone()
                    }
                }
                Self::Bool(v) => v.to_string(),
                Self::Null => "null".into(),
            }
        }
        pub fn object(self) -> Result<BTreeMap<String, Value>, String> {
            if let Self::Object(v) = self {
                Ok(v)
            } else {
                Err("expected object".into())
            }
        }
        pub fn array(self) -> Result<Vec<Value>, String> {
            if let Self::Array(v) = self {
                Ok(v)
            } else {
                Err("expected array".into())
            }
        }
        pub fn string(self) -> Result<String, String> {
            if let Self::String(v) = self {
                Ok(v)
            } else {
                Err("expected string".into())
            }
        }
        pub fn float(self) -> Result<f64, String> {
            if let Self::Number(v) = self {
                let n = v.parse::<f64>().map_err(|_| "invalid number")?;
                if n.is_finite() {
                    Ok(n)
                } else {
                    Err("non-finite number".into())
                }
            } else {
                Err("expected number".into())
            }
        }
        pub fn integer<T: std::str::FromStr>(self) -> Result<T, String> {
            if let Self::Number(v) = self {
                v.parse().map_err(|_| "invalid integer".into())
            } else {
                Err("expected integer".into())
            }
        }
    }
    pub fn take(obj: &mut BTreeMap<String, Value>, key: &str) -> Result<Value, String> {
        obj.remove(key)
            .ok_or_else(|| format!("missing field: {key}"))
    }
    pub fn finished(obj: BTreeMap<String, Value>) -> Result<(), String> {
        if obj.is_empty() {
            Ok(())
        } else {
            Err("unknown field".into())
        }
    }
    pub fn quote(text: &str) -> String {
        let mut out = String::from("\"");
        for c in text.chars() {
            match c {
                '"' => out.push_str("\\\""),
                '\\' => out.push_str("\\\\"),
                '\n' => out.push_str("\\n"),
                '\r' => out.push_str("\\r"),
                '\t' => out.push_str("\\t"),
                c if c < '\u{20}' => out.push_str(&format!("\\u{:04x}", c as u32)),
                c => out.push(c),
            }
        }
        out.push('"');
        out
    }
    struct Parser<'a> {
        text: &'a str,
        pos: usize,
    }
    pub fn parse(text: &str) -> Result<Value, String> {
        let mut p = Parser { text, pos: 0 };
        let v = p.value(0)?;
        p.ws();
        if p.pos != text.len() {
            return Err("trailing data".into());
        }
        Ok(v)
    }
    impl Parser<'_> {
        fn ws(&mut self) {
            while matches!(self.peek(), Some(b' ' | b'\n' | b'\r' | b'\t')) {
                self.pos += 1;
            }
        }
        fn peek(&self) -> Option<u8> {
            self.text.as_bytes().get(self.pos).copied()
        }
        fn consume(&mut self, b: u8) -> bool {
            if self.peek() == Some(b) {
                self.pos += 1;
                true
            } else {
                false
            }
        }
        fn required(&mut self, b: u8) -> Result<(), String> {
            if self.consume(b) {
                Ok(())
            } else {
                Err(format!("expected '{}' at {}", b as char, self.pos))
            }
        }
        fn string(&mut self) -> Result<String, String> {
            self.required(b'"')?;
            let mut out = String::new();
            loop {
                match self.peek() {
                    None => return Err("unterminated string".into()),
                    Some(b'"') => {
                        self.pos += 1;
                        return Ok(out);
                    }
                    Some(b'\\') => {
                        self.pos += 1;
                        let esc = self.peek().ok_or("unfinished escape")?;
                        self.pos += 1;
                        match esc {
                            b'"' => out.push('"'),
                            b'\\' => out.push('\\'),
                            b'/' => out.push('/'),
                            b'b' => out.push('\u{8}'),
                            b'f' => out.push('\u{c}'),
                            b'n' => out.push('\n'),
                            b'r' => out.push('\r'),
                            b't' => out.push('\t'),
                            b'u' => {
                                let first = self.hex()?;
                                let cp = if (0xd800..=0xdbff).contains(&first) {
                                    self.required(b'\\')?;
                                    self.required(b'u')?;
                                    let second = self.hex()?;
                                    if !(0xdc00..=0xdfff).contains(&second) {
                                        return Err("invalid surrogate".into());
                                    }
                                    0x10000 + ((first - 0xd800) << 10) + (second - 0xdc00)
                                } else {
                                    first
                                };
                                out.push(char::from_u32(cp).ok_or("invalid Unicode scalar")?);
                            }
                            _ => return Err("invalid escape".into()),
                        }
                    }
                    Some(0..=31) => return Err("unescaped control character".into()),
                    Some(_) => {
                        let c = self.text[self.pos..]
                            .chars()
                            .next()
                            .ok_or("missing character")?;
                        out.push(c);
                        self.pos += c.len_utf8();
                    }
                }
            }
        }
        fn hex(&mut self) -> Result<u32, String> {
            let mut n = 0;
            for _ in 0..4 {
                let b = self.peek().ok_or("short Unicode escape")?;
                let d = (b as char).to_digit(16).ok_or("invalid hex")?;
                n = n * 16 + d;
                self.pos += 1;
            }
            Ok(n)
        }
        fn value(&mut self, depth: usize) -> Result<Value, String> {
            if depth > 64 {
                return Err("excessive JSON nesting".into());
            }
            self.ws();
            match self.peek() {
                Some(b'"') => Ok(Value::String(self.string()?)),
                Some(b'{') => {
                    self.pos += 1;
                    self.ws();
                    let mut obj = BTreeMap::new();
                    if self.consume(b'}') {
                        return Ok(Value::Object(obj));
                    }
                    loop {
                        self.ws();
                        let key = self.string()?;
                        self.ws();
                        self.required(b':')?;
                        let value = self.value(depth + 1)?;
                        if obj.insert(key, value).is_some() {
                            return Err("duplicate JSON key".into());
                        }
                        self.ws();
                        if self.consume(b'}') {
                            break;
                        }
                        self.required(b',')?;
                    }
                    Ok(Value::Object(obj))
                }
                Some(b'[') => {
                    self.pos += 1;
                    self.ws();
                    let mut a = Vec::new();
                    if self.consume(b']') {
                        return Ok(Value::Array(a));
                    }
                    loop {
                        a.push(self.value(depth + 1)?);
                        self.ws();
                        if self.consume(b']') {
                            break;
                        }
                        self.required(b',')?;
                    }
                    Ok(Value::Array(a))
                }
                Some(b'-' | b'0'..=b'9') => {
                    let start = self.pos;
                    self.consume(b'-');
                    if !self.consume(b'0') {
                        if !matches!(self.peek(), Some(b'1'..=b'9')) {
                            return Err("invalid number".into());
                        }
                        while matches!(self.peek(), Some(b'0'..=b'9')) {
                            self.pos += 1;
                        }
                    }
                    if self.consume(b'.') {
                        self.digits()?;
                    }
                    if matches!(self.peek(), Some(b'e' | b'E')) {
                        self.pos += 1;
                        if matches!(self.peek(), Some(b'+' | b'-')) {
                            self.pos += 1;
                        }
                        self.digits()?;
                    }
                    Ok(Value::Number(self.text[start..self.pos].into()))
                }
                Some(b't') => {
                    self.literal("true")?;
                    Ok(Value::Bool(true))
                }
                Some(b'f') => {
                    self.literal("false")?;
                    Ok(Value::Bool(false))
                }
                Some(b'n') => {
                    self.literal("null")?;
                    Ok(Value::Null)
                }
                _ => Err("invalid JSON value".into()),
            }
        }
        fn digits(&mut self) -> Result<(), String> {
            let start = self.pos;
            while matches!(self.peek(), Some(b'0'..=b'9')) {
                self.pos += 1;
            }
            if self.pos == start {
                Err("expected digit".into())
            } else {
                Ok(())
            }
        }
        fn literal(&mut self, text: &str) -> Result<(), String> {
            if self.text[self.pos..].starts_with(text) {
                self.pos += text.len();
                Ok(())
            } else {
                Err("invalid literal".into())
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    #[test]
    fn normalized_rect_boundaries_and_invalid_values() {
        for rect in [
            [0.0, 0.0, 1.0, 1.0],
            [0.5, 0.5, 0.5, 0.5],
            [0.0, 0.0, 1.0 + 0.5e-9, 1.0],
        ] {
            NormalizedRect::new(rect[0], rect[1], rect[2], rect[3])
                .unwrap()
                .validate()
                .unwrap();
        }
        for index in 0..4 {
            for bad in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
                let mut values = [0.0, 0.0, 1.0, 1.0];
                values[index] = bad;
                assert_eq!(
                    NormalizedRect::new(values[0], values[1], values[2], values[3]),
                    Err(LayoutError::InvalidRect)
                );
            }
        }
        for [x, y, w, h] in [
            [-0.1, 0.0, 0.5, 0.5],
            [0.0, -0.1, 0.5, 0.5],
            [0.0, 0.0, 0.0, 1.0],
            [0.0, 0.0, 1.0, 0.0],
            [0.0, 0.0, -0.1, 1.0],
            [0.0, 0.0, 1.0, -0.1],
            [0.5, 0.0, 0.500000002, 1.0],
            [0.0, 0.5, 1.0, 0.500000002],
            [f64::MAX, 0.0, f64::MAX, 1.0],
        ] {
            assert_eq!(
                NormalizedRect::new(x, y, w, h),
                Err(LayoutError::InvalidRect)
            );
        }
    }

    #[test]
    fn spec_validation_and_source_reuse() {
        let valid = LayoutSpec::quad_2x2(["same"; 4]).unwrap();
        assert!(valid.regions.iter().all(|r| r.source_id == "same"));
        let mut s = valid.clone();
        s.name = " \t".into();
        assert_eq!(s.validate(), Err(LayoutError::InvalidName));
        let mut s = valid.clone();
        s.regions[0].region_id = " ".into();
        assert_eq!(s.validate(), Err(LayoutError::InvalidRegionId));
        let mut s = valid.clone();
        s.regions[1].region_id = s.regions[0].region_id.clone();
        assert_eq!(
            s.validate(),
            Err(LayoutError::DuplicateRegionId("region-1".into()))
        );
        let mut s = valid.clone();
        s.regions[0].source_id = "".into();
        assert_eq!(s.validate(), Err(LayoutError::InvalidSourceId));
        let mut s = valid;
        s.regions[0].rect.w = 2.0;
        assert_eq!(s.validate(), Err(LayoutError::InvalidRect));
        assert!(LayoutSpec::single(" ").is_err());
        assert!(LayoutSpec::quad_2x2(["a", "b", "", "d"]).is_err());
        assert!(LayoutSpec::main_plus_side("a", ["b", "", "d"]).is_err());
    }

    #[test]
    fn presets_and_deterministic_z_order() {
        let single = LayoutSpec::single("a").unwrap();
        assert_eq!(single.regions.len(), 1);
        assert_eq!(
            single.regions[0].rect,
            NormalizedRect::new(0.0, 0.0, 1.0, 1.0).unwrap()
        );
        let quad = LayoutSpec::quad_2x2(["a", "b", "c", "d"]).unwrap();
        quad.validate().unwrap();
        assert_eq!(
            quad.regions[3].rect,
            NormalizedRect::new(0.5, 0.5, 0.5, 0.5).unwrap()
        );
        let mut side = LayoutSpec::main_plus_side("main", ["x", "y", "z"]).unwrap();
        side.validate().unwrap();
        assert_eq!(side.regions[0].rect.w, 0.75);
        side.regions[0].z_order = 3;
        side.regions[1].z_order = -1;
        side.regions[2].z_order = 3;
        side.regions[3].z_order = 3;
        side.regions[0].region_id = "z".into();
        side.regions[2].region_id = "b".into();
        side.regions[3].region_id = "a".into();
        let before = side.clone();
        let sorted = side.regions_by_z();
        assert_eq!(
            sorted
                .iter()
                .map(|r| r.region_id.as_str())
                .collect::<Vec<_>>(),
            ["region-2", "a", "b", "z"]
        );
        assert_eq!(sorted, side.regions_by_z());
        assert_eq!(before, side);
    }

    #[test]
    fn draft_preview_apply_discard_and_invalid_edit() {
        let first = LayoutSpec::single("a").unwrap();
        let second = LayoutSpec::single("b").unwrap();
        let m = LayoutManager::new(first.clone()).unwrap();
        assert_eq!(m.active(), (0, first.clone()));
        assert_eq!(m.set_draft(second.clone()).unwrap(), second);
        assert_eq!(m.preview(), second);
        assert_eq!(m.active(), (0, first.clone()));
        assert_eq!(m.discard_draft(), first);
        assert_eq!(m.preview(), first);
        m.set_draft(second.clone()).unwrap();
        assert_eq!(m.apply_draft(), (1, second.clone()));
        assert_eq!(m.active(), (1, second.clone()));
        assert_eq!(m.preview(), second);
        assert_eq!(m.apply_draft(), (2, second.clone()));
        let mut invalid = first;
        invalid.name.clear();
        assert_eq!(m.set_draft(invalid.clone()), Err(LayoutError::InvalidName));
        assert_eq!(m.active(), (2, second.clone()));
        assert_eq!(m.preview(), second);
        assert!(matches!(
            LayoutManager::new(invalid),
            Err(LayoutError::InvalidName)
        ));
    }

    #[test]
    fn concurrent_readers_observe_atomic_revision_and_layout() {
        let m = Arc::new(LayoutManager::new(LayoutSpec::single("source-0").unwrap()).unwrap());
        let barrier = Arc::new(std::sync::Barrier::new(3));
        let mut readers = Vec::new();
        for _ in 0..2 {
            let m = m.clone();
            let barrier = barrier.clone();
            readers.push(std::thread::spawn(move || {
                barrier.wait();
                for _ in 0..1000 {
                    let (revision, spec) = m.active();
                    assert_eq!(spec.regions[0].source_id, format!("source-{revision}"));
                }
            }));
        }
        barrier.wait();
        for revision in 1..=100 {
            m.set_draft(LayoutSpec::single(&format!("source-{revision}")).unwrap())
                .unwrap();
            assert_eq!(m.apply_draft().0, revision);
        }
        for reader in readers {
            reader.join().unwrap();
        }
    }

    #[test]
    fn json_round_trip_escaping_unicode_and_surrogates() {
        let mut spec = LayoutSpec::quad_2x2(["同源\\\"\n\t\r\u{0}\u{8}\u{c}"; 4]).unwrap();
        spec.name = "中文布局 \"电视\" \\ 😀".into();
        spec.regions[0].region_id = "区域\"\\😀".into();
        spec.regions[0].fit = FitMode::Cover;
        spec.regions[1].fit = FitMode::Stretch;
        spec.regions[0].z_order = i32::MIN;
        spec.regions[1].z_order = i32::MAX;
        let text = spec.to_json();
        assert_eq!(LayoutSpec::from_json(&text).unwrap(), spec);
        let escaped = text
            .replace('😀', "\\uD83D\\uDE00")
            .replace('中', "\\u4e2d");
        assert_eq!(LayoutSpec::from_json(&escaped).unwrap(), spec);
        let slash = LayoutSpec::single("a/b").unwrap();
        assert_eq!(
            LayoutSpec::from_json(&slash.to_json().replace("a/b", "a\\/b")).unwrap(),
            slash
        );
        assert!(LayoutSpec::from_json("{\"name\":\"empty\",\"regions\":[]}").is_ok());
    }

    #[test]
    fn strict_json_rejects_bad_schema_grammar_and_rects() {
        let valid = LayoutSpec::single("source").unwrap().to_json();
        for bad in [
            "",
            "null",
            "[]",
            "{}",
            "{\"name\":\"x\",\"regions\":[],}",
            "{\"name\":\"\\uD800\",\"regions\":[]}",
            "{\"name\":\"\\uDC00\",\"regions\":[]}",
            "{\"name\":\"\\uD800\\u0041\",\"regions\":[]}",
            "{\"name\":\"\\q\",\"regions\":[]}",
            "{\"name\":\"\\u12xy\",\"regions\":[]}",
            "{\"name\":\"raw\ncontrol\",\"regions\":[]}",
            "{\"name\":\"x\",\"name\":\"y\",\"regions\":[]}",
        ] {
            assert!(LayoutSpec::from_json(bad).is_err(), "accepted {bad:?}");
        }
        for bad in [
            valid.replacen('{', "{\"unknown\":true,", 1),
            valid.replace("\"rect\":{", "\"rect\":{\"extra\":1,"),
            valid.replace("\"region_id\":", "\"extra\":null,\"region_id\":"),
            valid.replace("\"x\":0", "\"x\":0,\"x\":0"),
            valid.replace("\"x\":0", "\"x\":1e309"),
            valid.replace("\"x\":0", "\"x\":NaN"),
            valid.replace("\"x\":0", "\"x\":01"),
            valid.replace("\"x\":0", "\"x\":1."),
            valid.replace("\"x\":0", "\"x\":1e+"),
            valid.replace("\"x\":0", "\"x\":0.1"),
            valid.replace("\"h\":1", "\"h\":0"),
            valid.replace("\"z_order\":0", "\"z_order\":2147483648"),
            valid.replace("\"z_order\":0", "\"z_order\":0.5"),
            valid.replace("\"contain\"", "\"invalid\""),
            format!("{valid} trailing"),
            valid[..valid.len() - 1].into(),
        ] {
            assert!(LayoutSpec::from_json(&bad).is_err(), "accepted {bad}");
        }
        let mut duplicate = LayoutSpec::quad_2x2(["a"; 4]).unwrap();
        duplicate.regions[1].region_id = duplicate.regions[0].region_id.clone();
        assert!(matches!(
            LayoutSpec::from_json(&duplicate.to_json()),
            Err(LayoutError::DuplicateRegionId(_))
        ));
        let deeply_nested = format!("{}0{}", "[".repeat(70), "]".repeat(70));
        assert!(json::parse(&deeply_nested).is_err());
    }

    struct TempDir(std::path::PathBuf);
    impl TempDir {
        fn new() -> Self {
            use std::sync::atomic::{AtomicU64, Ordering};
            static NEXT: AtomicU64 = AtomicU64::new(0);
            loop {
                let path = Path::new(env!("CARGO_MANIFEST_DIR"))
                    .join("target")
                    .join(format!(
                        "director-layout-{}-{}",
                        std::process::id(),
                        NEXT.fetch_add(1, Ordering::Relaxed)
                    ));
                match std::fs::create_dir(&path) {
                    Ok(()) => return Self(path),
                    Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => continue,
                    Err(e) => panic!("{e}"),
                }
            }
        }
    }
    impl Drop for TempDir {
        fn drop(&mut self) {
            std::fs::remove_dir_all(&self.0).unwrap();
        }
    }

    #[test]
    fn file_persistence_overwrite_load_and_failure_preserve_state() {
        let dir = TempDir::new();
        let path = dir.0.join("layout.json");
        let first = LayoutSpec::single("a").unwrap();
        let second = LayoutSpec::main_plus_side("b", ["b"; 3]).unwrap();
        let m = LayoutManager::new(first.clone()).unwrap();
        m.save_active_to_file(&path).unwrap();
        assert_eq!(
            LayoutSpec::from_json(&std::fs::read_to_string(&path).unwrap()).unwrap(),
            first
        );
        m.set_draft(second.clone()).unwrap();
        m.apply_draft();
        m.save_active_to_file(&path).unwrap();
        assert_eq!(
            LayoutSpec::from_json(&std::fs::read_to_string(&path).unwrap()).unwrap(),
            second
        );
        m.set_draft(first.clone()).unwrap();
        m.apply_draft();
        m.set_draft(LayoutSpec::single("unsaved").unwrap()).unwrap();
        assert_eq!(m.load_active_from_file(&path).unwrap(), (3, second.clone()));
        assert_eq!(m.active(), (3, second.clone()));
        assert_eq!(m.preview(), second);
        std::fs::write(&path, "invalid").unwrap();
        let before = m.active();
        let draft = m.preview();
        assert!(m.load_active_from_file(&path).is_err());
        assert_eq!(m.active(), before);
        assert_eq!(m.preview(), draft);
        assert!(matches!(
            m.load_active_from_file(&dir.0.join("missing")),
            Err(LayoutError::Io(_))
        ));
        assert!(matches!(
            m.save_active_to_file(&dir.0.join("missing").join("layout.json")),
            Err(LayoutError::Io(_))
        ));
        // Failed replacement leaves the destination directory intact and removes its temporary file.
        let destination_dir = dir.0.join("directory");
        std::fs::create_dir(&destination_dir).unwrap();
        assert!(m.save_active_to_file(&destination_dir).is_err());
        assert!(destination_dir.is_dir());
        assert_eq!(std::fs::read_dir(&dir.0).unwrap().count(), 2);
    }
}
