//! Local physical-output bindings. Sender screen indices are never binding keys.
use crate::layout_manager::{atomic_write, json};
use std::collections::BTreeMap;
use std::fmt;
use std::path::Path;
use std::sync::Mutex;

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum OutputRole {
    Tv1Layout,
    Tv2Program,
    Tv3Presentation,
    OperatorConsole,
}
impl OutputRole {
    pub const ALL: [Self; 4] = [
        Self::Tv1Layout,
        Self::Tv2Program,
        Self::Tv3Presentation,
        Self::OperatorConsole,
    ];
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Tv1Layout => "tv1_layout",
            Self::Tv2Program => "tv2_program",
            Self::Tv3Presentation => "tv3_presentation",
            Self::OperatorConsole => "operator_console",
        }
    }
    fn parse(name: &str) -> Result<Self, String> {
        Self::ALL
            .into_iter()
            .find(|role| role.as_str() == name)
            .ok_or_else(|| format!("unknown output role: {name}"))
    }
}
impl fmt::Display for OutputRole {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct OutputRect {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PhysicalOutput {
    pub device_path: String,
    pub adapter_luid_low: u32,
    pub adapter_luid_high: i32,
    pub target_id: u32,
    pub connector_instance: u32,
    pub output_technology: u32,
    pub friendly_name: String,
    pub gdi_name: String,
    pub edid_manufacture_id: u16,
    pub edid_product_code_id: u16,
    pub bounds: OutputRect,
    pub is_primary: bool,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OutputBindingRecord {
    pub role: OutputRole,
    pub alias: String,
    pub device_path: String,
    pub target_id: u32,
    pub connector_instance: u32,
    pub output_technology: u32,
    pub edid_manufacture_id: u16,
    pub edid_product_code_id: u16,
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum BindingStatus {
    Unbound,
    Bound(PhysicalOutput),
    PendingRebind {
        expected_device_path: String,
        reason: String,
    },
}
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum OutputError {
    InvalidDevicePath,
    DeviceAlreadyBound {
        device_path: String,
        existing_role: OutputRole,
    },
    InvalidJson(String),
    Io(String),
    Win32Error(u32),
}
impl fmt::Display for OutputError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{self:?}")
    }
}
impl std::error::Error for OutputError {}

#[derive(Default)]
struct OutputState {
    bindings: BTreeMap<OutputRole, OutputBindingRecord>,
    tv2_source: Option<String>,
}
#[derive(Default)]
pub struct OutputManager {
    state: Mutex<OutputState>,
}
impl OutputManager {
    pub fn bind(
        &self,
        role: OutputRole,
        output: &PhysicalOutput,
        alias: impl Into<String>,
    ) -> Result<OutputBindingRecord, OutputError> {
        validate_path(&output.device_path)?;
        let alias = alias.into();
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        check_conflict(&state.bindings, role, &output.device_path)?;
        let record = OutputBindingRecord {
            role,
            alias,
            device_path: output.device_path.clone(),
            target_id: output.target_id,
            connector_instance: output.connector_instance,
            output_technology: output.output_technology,
            edid_manufacture_id: output.edid_manufacture_id,
            edid_product_code_id: output.edid_product_code_id,
        };
        state.bindings.insert(role, record.clone());
        Ok(record)
    }
    pub fn unbind(&self, role: OutputRole) -> Option<OutputBindingRecord> {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .bindings
            .remove(&role)
    }
    pub fn bindings(&self) -> BTreeMap<OutputRole, OutputBindingRecord> {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .bindings
            .clone()
    }
    /// Only an exact, unambiguous device path authorizes output to a monitor.
    /// EDID, connector metadata, friendly names and GDI numbers never substitute.
    pub fn reconcile(
        &self,
        current_outputs: &[PhysicalOutput],
    ) -> BTreeMap<OutputRole, BindingStatus> {
        let state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        OutputRole::ALL
            .into_iter()
            .map(|role| {
                let status = match state.bindings.get(&role) {
                    None => BindingStatus::Unbound,
                    Some(binding) => {
                        let mut matches = current_outputs
                            .iter()
                            .filter(|o| o.device_path == binding.device_path);
                        match (matches.next(), matches.next()) {
                            (Some(output), None) => BindingStatus::Bound(output.clone()),
                            (first, _) => BindingStatus::PendingRebind {
                                expected_device_path: binding.device_path.clone(),
                                reason: if first.is_none() {
                                    "device_not_present"
                                } else {
                                    "ambiguous_device_path"
                                }
                                .into(),
                            },
                        }
                    }
                };
                (role, status)
            })
            .collect()
    }
    /// Returns the newly selected source; blank selections clear TV2.
    pub fn select_tv2_source(&self, source_id: Option<String>) -> Option<String> {
        let source_id = source_id
            .map(|s| s.trim().to_owned())
            .filter(|s| !s.is_empty());
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .tv2_source = source_id.clone();
        source_id
    }
    pub fn select_tv2_if_empty(&self, source_id: &str) {
        let mut state = self.state.lock().unwrap_or_else(|e| e.into_inner());
        if state.tv2_source.is_none() { state.tv2_source = Some(source_id.into()); }
    }
    pub fn tv2_source(&self) -> Option<String> {
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .tv2_source
            .clone()
    }
    /// Only role/binding metadata is persisted; no source endpoints or credentials.
    pub fn bindings_to_json(&self) -> String {
        let records:Vec<_>=self.bindings().values().map(|r|format!(
            "{{\"role\":{},\"alias\":{},\"device_path\":{},\"target_id\":{},\"connector_instance\":{},\"output_technology\":{},\"edid_manufacture_id\":{},\"edid_product_code_id\":{}}}",
            json::quote(r.role.as_str()),json::quote(&r.alias),json::quote(&r.device_path),r.target_id,r.connector_instance,r.output_technology,r.edid_manufacture_id,r.edid_product_code_id)).collect();
        format!("{{\"bindings\":[{}]}}", records.join(","))
    }
    pub fn load_bindings_from_json(
        &self,
        text: &str,
    ) -> Result<BTreeMap<OutputRole, OutputBindingRecord>, OutputError> {
        // Parse and validate everything before acquiring the write lock.
        let records = parse_records(text).map_err(OutputError::InvalidJson)?;
        let mut bindings = BTreeMap::new();
        for record in records {
            validate_path(&record.device_path)?;
            if bindings.contains_key(&record.role) {
                return Err(OutputError::InvalidJson(format!(
                    "duplicate role: {}",
                    record.role
                )));
            }
            check_conflict(&bindings, record.role, &record.device_path)?;
            bindings.insert(record.role, record);
        }
        self.state
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .bindings = bindings.clone();
        Ok(bindings)
    }
    pub fn save_bindings_to_file(&self, path: &Path) -> Result<(), OutputError> {
        atomic_write(path, &self.bindings_to_json()).map_err(OutputError::Io)
    }
    pub fn load_bindings_from_file(
        &self,
        path: &Path,
    ) -> Result<BTreeMap<OutputRole, OutputBindingRecord>, OutputError> {
        let text = std::fs::read_to_string(path).map_err(|e| OutputError::Io(e.to_string()))?;
        self.load_bindings_from_json(&text)
    }
}
fn validate_path(path: &str) -> Result<(), OutputError> {
    if path.trim().is_empty() {
        Err(OutputError::InvalidDevicePath)
    } else {
        Ok(())
    }
}
fn check_conflict(
    bindings: &BTreeMap<OutputRole, OutputBindingRecord>,
    role: OutputRole,
    path: &str,
) -> Result<(), OutputError> {
    if let Some((&existing_role, _)) = bindings
        .iter()
        .find(|(r, b)| **r != role && b.device_path == path)
    {
        Err(OutputError::DeviceAlreadyBound {
            device_path: path.into(),
            existing_role,
        })
    } else {
        Ok(())
    }
}
fn parse_records(text: &str) -> Result<Vec<OutputBindingRecord>, String> {
    let mut root = json::parse(text)?.object()?;
    let values = json::take(&mut root, "bindings")?.array()?;
    json::finished(root)?;
    let mut records = Vec::new();
    for value in values {
        let mut obj = value.object()?;
        let record = OutputBindingRecord {
            role: OutputRole::parse(&json::take(&mut obj, "role")?.string()?)?,
            alias: json::take(&mut obj, "alias")?.string()?,
            device_path: json::take(&mut obj, "device_path")?.string()?,
            target_id: json::take(&mut obj, "target_id")?.integer()?,
            connector_instance: json::take(&mut obj, "connector_instance")?.integer()?,
            output_technology: json::take(&mut obj, "output_technology")?.integer()?,
            edid_manufacture_id: json::take(&mut obj, "edid_manufacture_id")?.integer()?,
            edid_product_code_id: json::take(&mut obj, "edid_product_code_id")?.integer()?,
        };
        json::finished(obj)?;
        records.push(record);
    }
    Ok(records)
}

#[cfg(test)]
mod tests {
    use super::*;
    fn output(path: &str) -> PhysicalOutput {
        PhysicalOutput {
            device_path: path.into(),
            adapter_luid_low: 1,
            adapter_luid_high: 0,
            target_id: 2,
            connector_instance: 3,
            output_technology: 5,
            friendly_name: "同型号电视".into(),
            gdi_name: r"\\.\DISPLAY2".into(),
            edid_manufacture_id: 123,
            edid_product_code_id: 456,
            bounds: OutputRect {
                x: 1920,
                y: 0,
                width: 1920,
                height: 1080,
            },
            is_primary: false,
        }
    }
    #[test]
    fn binding_validation_conflicts_rebinding_and_unbinding() {
        let m = OutputManager::default();
        let a = output("monitor-a");
        let b = output("monitor-b");
        assert_eq!(
            OutputRole::ALL.map(OutputRole::as_str),
            [
                "tv1_layout",
                "tv2_program",
                "tv3_presentation",
                "operator_console"
            ]
        );
        let record = m.bind(OutputRole::Tv1Layout, &a, "TV1").unwrap();
        assert_eq!(record.target_id, a.target_id);
        assert_eq!(record.connector_instance, a.connector_instance);
        assert_eq!(
            m.bind(OutputRole::Tv2Program, &a, "TV2"),
            Err(OutputError::DeviceAlreadyBound {
                device_path: a.device_path.clone(),
                existing_role: OutputRole::Tv1Layout
            })
        );
        assert_eq!(
            m.bind(OutputRole::Tv1Layout, &a, "Renamed").unwrap().alias,
            "Renamed"
        );
        m.bind(OutputRole::Tv2Program, &b, "TV2").unwrap();
        let before = m.bindings();
        assert!(m.bind(OutputRole::Tv1Layout, &b, "conflict").is_err());
        assert_eq!(m.bindings(), before);
        for path in ["", " \t\n"] {
            assert_eq!(
                m.bind(OutputRole::Tv3Presentation, &output(path), "bad"),
                Err(OutputError::InvalidDevicePath)
            );
        }
        assert_eq!(m.bindings(), before);
        m.unbind(OutputRole::Tv2Program).unwrap();
        assert_eq!(
            m.bind(OutputRole::Tv1Layout, &b, "new monitor")
                .unwrap()
                .device_path,
            "monitor-b"
        );
        assert_eq!(m.bindings().len(), 1);
        assert_eq!(
            m.unbind(OutputRole::Tv1Layout).unwrap().device_path,
            "monitor-b"
        );
        assert!(m.unbind(OutputRole::Tv1Layout).is_none());
    }
    #[test]
    fn reconcile_exact_path_survives_gdi_renumbering() {
        let m = OutputManager::default();
        let mut a = output("stable-monitor-path");
        a.gdi_name = r"\\.\DISPLAY1".into();
        m.bind(OutputRole::Tv1Layout, &a, "TV1").unwrap();
        a.gdi_name = r"\\.\DISPLAY3".into();
        let statuses = m.reconcile(&[a.clone()]);
        assert_eq!(statuses.len(), 4);
        assert_eq!(statuses[&OutputRole::Tv1Layout], BindingStatus::Bound(a));
        for role in [
            OutputRole::Tv2Program,
            OutputRole::Tv3Presentation,
            OutputRole::OperatorConsole,
        ] {
            assert_eq!(statuses[&role], BindingStatus::Unbound);
        }
    }
    #[test]
    fn identical_model_hotplug_never_silently_rebinds() {
        let m = OutputManager::default();
        let original = output("physical-tv-a");
        let replacement = output("physical-tv-b");
        assert_eq!(
            original.edid_manufacture_id,
            replacement.edid_manufacture_id
        );
        assert_eq!(
            original.edid_product_code_id,
            replacement.edid_product_code_id
        );
        assert_eq!(original.gdi_name, replacement.gdi_name);
        m.bind(OutputRole::Tv1Layout, &original, "TV1").unwrap();
        let saved = m.bindings();
        let expected = BindingStatus::PendingRebind {
            expected_device_path: original.device_path.clone(),
            reason: "device_not_present".into(),
        };
        assert_eq!(
            m.reconcile(&[replacement])[&OutputRole::Tv1Layout],
            expected
        );
        assert_eq!(m.reconcile(&[])[&OutputRole::Tv1Layout], expected);
        assert_eq!(m.bindings(), saved);
        assert_eq!(
            m.reconcile(&[original.clone()])[&OutputRole::Tv1Layout],
            BindingStatus::Bound(original)
        );
    }
    #[test]
    fn ambiguous_paths_require_explicit_rebind() {
        let m = OutputManager::default();
        let a = output("same-path");
        let mut duplicate = a.clone();
        duplicate.target_id += 1;
        m.bind(OutputRole::Tv1Layout, &a, "TV1").unwrap();
        assert_eq!(
            m.reconcile(&[a, duplicate])[&OutputRole::Tv1Layout],
            BindingStatus::PendingRebind {
                expected_device_path: "same-path".into(),
                reason: "ambiguous_device_path".into()
            }
        );
    }
    #[test]
    fn select_tv2_if_empty_preserves_selection() {
        let m = OutputManager::default();
        m.select_tv2_if_empty("a"); m.select_tv2_if_empty("b");
        assert_eq!(m.tv2_source().as_deref(), Some("a"));
        m.select_tv2_source(None); m.select_tv2_if_empty("b");
        assert_eq!(m.tv2_source().as_deref(), Some("b"));
    }
    #[test]
    fn tv2_selection_is_independent_and_trimmed() {
        let m = OutputManager::default();
        let layout =
            crate::LayoutManager::new(crate::LayoutSpec::single("source-a").unwrap()).unwrap();
        m.bind(OutputRole::Tv1Layout, &output("tv1"), "TV1")
            .unwrap();
        let bindings = m.bindings();
        let active = layout.active();
        assert_eq!(m.tv2_source(), None);
        assert_eq!(
            m.select_tv2_source(Some("  source-b \t".into())),
            Some("source-b".into())
        );
        assert_eq!(m.tv2_source(), Some("source-b".into()));
        assert_eq!(layout.active(), active);
        assert_eq!(m.bindings(), bindings);
        layout
            .set_draft(crate::LayoutSpec::single("source-c").unwrap())
            .unwrap();
        layout.apply_draft();
        assert_eq!(m.tv2_source(), Some("source-b".into()));
        let text = m.bindings_to_json();
        m.load_bindings_from_json(&text).unwrap();
        assert_eq!(m.tv2_source(), Some("source-b".into()));
        for value in [Some(" \t\n".into()), Some("".into()), None] {
            assert_eq!(m.select_tv2_source(value), None);
            assert_eq!(m.tv2_source(), None);
        }
    }
    #[test]
    fn strict_json_roundtrip_and_failure_preserve_existing_state() {
        let m = OutputManager::default();
        for (n, role) in OutputRole::ALL.into_iter().enumerate() {
            m.bind(
                role,
                &output(&format!("monitor-\\-{n}-😀")),
                "中文 \"别名\" \\ \n\u{0}😀",
            )
            .unwrap();
        }
        let text = m.bindings_to_json();
        let saved = m.bindings();
        let loaded = OutputManager::default();
        assert_eq!(loaded.load_bindings_from_json(&text).unwrap(), saved);
        assert_eq!(loaded.bindings_to_json(), text);
        assert_eq!(
            loaded
                .load_bindings_from_json(&text.replace('😀', "\\uD83D\\uDE00"))
                .unwrap(),
            saved
        );
        m.select_tv2_source(Some("live-source".into()));
        let single = OutputManager::default();
        single
            .bind(OutputRole::Tv1Layout, &output("one"), "TV1")
            .unwrap();
        let one = single.bindings_to_json();
        let record = &one[13..one.len() - 2];
        let duplicate_role = format!("{{\"bindings\":[{record},{record}]}}");
        let duplicate_path = format!(
            "{{\"bindings\":[{record},{}]}}",
            record.replace("tv1_layout", "tv2_program")
        );
        assert!(matches!(
            m.load_bindings_from_json(&duplicate_path),
            Err(OutputError::DeviceAlreadyBound { .. })
        ));
        assert_eq!(m.bindings(), saved);
        let invalids = vec![
            "".into(),
            "null".into(),
            "[]".into(),
            "{}".into(),
            "{\"bindings\":[],}".into(),
            "{\"bindings\":[],\"bindings\":[]}".into(),
            "{\"bindings\":[],\"unknown\":true}".into(),
            duplicate_role,
            duplicate_path,
            one.replace("\"one\"", "\" \""),
            one.replace("tv1_layout", "unknown_role"),
            one.replace("\"target_id\":2", "\"target_id\":-1"),
            one.replace("\"target_id\":2", "\"target_id\":4294967296"),
            one.replace("\"target_id\":2", "\"target_id\":2.5"),
            one.replace("\"target_id\":2", "\"target_id\":2,\"target_id\":2"),
            one.replace(
                "\"edid_manufacture_id\":123",
                "\"edid_manufacture_id\":65536",
            ),
            one.replace("\"alias\":", "\"unknown\":0,\"alias\":"),
            one.replace("\"alias\":\"TV1\",", ""),
            format!("{one} trailing"),
        ];
        for bad in invalids {
            assert!(m.load_bindings_from_json(&bad).is_err(), "accepted {bad}");
            assert_eq!(m.bindings(), saved);
            assert_eq!(m.tv2_source(), Some("live-source".into()));
        }
        assert!(m
            .load_bindings_from_json("{\"bindings\":[]}")
            .unwrap()
            .is_empty());
        assert!(m.bindings().is_empty());
        assert_eq!(m.tv2_source(), Some("live-source".into()));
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
                        "director-output-{}-{}",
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
    fn atomic_file_save_overwrite_load_and_errors() {
        let dir = TempDir::new();
        let path = dir.0.join("outputs.json");
        let m = OutputManager::default();
        m.bind(OutputRole::Tv1Layout, &output("tv1"), "TV1")
            .unwrap();
        m.save_bindings_to_file(&path).unwrap();
        let first = m.bindings();
        let loaded = OutputManager::default();
        assert_eq!(loaded.load_bindings_from_file(&path).unwrap(), first);
        m.bind(OutputRole::Tv2Program, &output("tv2"), "TV2")
            .unwrap();
        m.save_bindings_to_file(&path).unwrap();
        assert_eq!(loaded.load_bindings_from_file(&path).unwrap(), m.bindings());
        let before = loaded.bindings();
        std::fs::write(&path, "invalid").unwrap();
        assert!(loaded.load_bindings_from_file(&path).is_err());
        assert_eq!(loaded.bindings(), before);
        assert!(matches!(
            loaded.load_bindings_from_file(&dir.0.join("missing")),
            Err(OutputError::Io(_))
        ));
        assert_eq!(loaded.bindings(), before);
        assert!(matches!(
            m.save_bindings_to_file(&dir.0.join("missing").join("outputs.json")),
            Err(OutputError::Io(_))
        ));
        let directory = dir.0.join("directory");
        std::fs::create_dir(&directory).unwrap();
        assert!(m.save_bindings_to_file(&directory).is_err());
        assert!(directory.is_dir());
        assert_eq!(std::fs::read_dir(&dir.0).unwrap().count(), 2);
    }
}

#[cfg(windows)]
pub use windows::enumerate_windows_outputs;

#[cfg(windows)]
mod windows {
    use super::*;
    use std::mem::size_of;
    const QDC_ONLY_ACTIVE_PATHS: u32 = 2;
    const ERROR_INSUFFICIENT_BUFFER: i32 = 122;
    const ERROR_INVALID_DATA: u32 = 13;
    #[repr(C)]
    #[derive(Clone, Copy, Default, PartialEq, Eq)]
    struct Luid {
        low: u32,
        high: i32,
    }
    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct Rational {
        numerator: u32,
        denominator: u32,
    }
    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct PathSource {
        adapter: Luid,
        id: u32,
        mode_info_idx: u32,
        status_flags: u32,
    }
    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct PathTarget {
        adapter: Luid,
        id: u32,
        mode_info_idx: u32,
        output_technology: u32,
        rotation: u32,
        scaling: u32,
        refresh_rate: Rational,
        scanline_ordering: u32,
        target_available: i32,
        status_flags: u32,
    }
    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct DisplayConfigPathInfo {
        source_info: PathSource,
        target_info: PathTarget,
        flags: u32,
    }
    #[repr(C)]
    #[derive(Clone, Copy, Default)]
    struct SourceMode {
        width: u32,
        height: u32,
        pixel_format: u32,
        x: i32,
        y: i32,
    }
    #[repr(C)]
    #[derive(Clone, Copy)]
    union ModeData {
        source: SourceMode,
        raw: [u64; 6],
    }
    #[repr(C)]
    #[derive(Clone, Copy)]
    struct DisplayConfigModeInfo {
        info_type: u32,
        id: u32,
        adapter: Luid,
        data: ModeData,
    }
    impl Default for DisplayConfigModeInfo {
        fn default() -> Self {
            Self {
                info_type: 0,
                id: 0,
                adapter: Luid::default(),
                data: ModeData { raw: [0; 6] },
            }
        }
    }
    #[repr(C)]
    #[derive(Default)]
    struct DeviceInfoHeader {
        info_type: u32,
        size: u32,
        adapter: Luid,
        id: u32,
    }
    #[repr(C)]
    struct DisplayConfigTargetDeviceName {
        header: DeviceInfoHeader,
        flags: u32,
        output_technology: u32,
        edid_manufacture_id: u16,
        edid_product_code_id: u16,
        connector_instance: u32,
        friendly_name: [u16; 64],
        device_path: [u16; 128],
    }
    #[repr(C)]
    struct DisplayConfigSourceDeviceName {
        header: DeviceInfoHeader,
        gdi_name: [u16; 32],
    }
    #[repr(C)]
    struct DisplayConfigAdapterName {
        header: DeviceInfoHeader,
        adapter_device_path: [u16; 128],
    }

    const _: [(); 72] = [(); size_of::<DisplayConfigPathInfo>()];
    const _: [(); 64] = [(); size_of::<DisplayConfigModeInfo>()];
    const _: [(); 420] = [(); size_of::<DisplayConfigTargetDeviceName>()];
    const _: [(); 84] = [(); size_of::<DisplayConfigSourceDeviceName>()];
    const _: [(); 276] = [(); size_of::<DisplayConfigAdapterName>()];

    #[link(name = "user32")]
    extern "system" {
        fn GetDisplayConfigBufferSizes(
            flags: u32,
            path_count: *mut u32,
            mode_count: *mut u32,
        ) -> i32;
        fn QueryDisplayConfig(
            flags: u32,
            path_count: *mut u32,
            paths: *mut DisplayConfigPathInfo,
            mode_count: *mut u32,
            modes: *mut DisplayConfigModeInfo,
            topology_id: *mut u32,
        ) -> i32;
        fn DisplayConfigGetDeviceInfo(header: *mut DeviceInfoHeader) -> i32;
    }
    fn checked(code: i32) -> Result<(), OutputError> {
        if code == 0 {
            Ok(())
        } else {
            Err(OutputError::Win32Error(code as u32))
        }
    }
    fn utf16(buffer: &[u16]) -> String {
        String::from_utf16_lossy(
            &buffer[..buffer.iter().position(|c| *c == 0).unwrap_or(buffer.len())],
        )
    }
    fn resolve_target_device_path(
        monitor_device_path: &str,
        adapter_device_path: Option<&str>,
        target_id: u32,
        connector_instance: u32,
        output_technology: u32,
        edid_manufacture_id: u16,
        edid_product_code_id: u16,
    ) -> Result<String, OutputError> {
        if !monitor_device_path.trim().is_empty() {
            return Ok(monitor_device_path.to_owned());
        }
        // Some HDMI/TV WDDM drivers return an empty monitorDevicePath even when the
        // target is active; anchor on persistent PCI adapter path + target/connector/EDID
        // (never volatile LUID or GDI display numbering).
        let adapter = adapter_device_path
            .map(str::trim)
            .filter(|path| !path.is_empty())
            .ok_or(OutputError::InvalidDevicePath)?;
        Ok(format!(
            "displayconfig-fallback://adapter={adapter}|target={target_id}|conn={connector_instance}|tech={output_technology}|edid={edid_manufacture_id:04x}:{edid_product_code_id:04x}"
        ))
    }
    /// Reads active DisplayConfig paths only; never changes desktop topology.
    pub fn enumerate_windows_outputs() -> Result<Vec<PhysicalOutput>, OutputError> {
        // Topology can change between the size query and enumeration. Bound retries.
        for _ in 0..8 {
            let (mut path_count, mut mode_count) = (0, 0);
            // SAFETY: both output pointers reference initialized writable u32 values.
            let code = unsafe {
                GetDisplayConfigBufferSizes(QDC_ONLY_ACTIVE_PATHS, &mut path_count, &mut mode_count)
            };
            if code == ERROR_INSUFFICIENT_BUFFER {
                continue;
            }
            checked(code)?;
            let mut paths = vec![DisplayConfigPathInfo::default(); path_count as usize];
            let mut modes = vec![DisplayConfigModeInfo::default(); mode_count as usize];
            // SAFETY: arrays have the capacities reported above. The API writes at most
            // those capacities. Active-path queries require a null topology pointer.
            let code = unsafe {
                QueryDisplayConfig(
                    QDC_ONLY_ACTIVE_PATHS,
                    &mut path_count,
                    paths.as_mut_ptr(),
                    &mut mode_count,
                    modes.as_mut_ptr(),
                    std::ptr::null_mut(),
                )
            };
            if code == ERROR_INSUFFICIENT_BUFFER {
                continue;
            }
            checked(code)?;
            if path_count as usize > paths.len() || mode_count as usize > modes.len() {
                return Err(OutputError::Win32Error(ERROR_INVALID_DATA));
            }
            paths.truncate(path_count as usize);
            modes.truncate(mode_count as usize);
            let mut outputs = Vec::new();
            for path in paths {
                let source = path.source_info;
                if source.mode_info_idx == u32::MAX {
                    return Err(OutputError::Win32Error(ERROR_INVALID_DATA));
                }
                let mode = modes
                    .get(source.mode_info_idx as usize)
                    .filter(|m| {
                        m.info_type == 1 && m.id == source.id && m.adapter == source.adapter
                    })
                    .ok_or(OutputError::Win32Error(ERROR_INVALID_DATA))?;
                // SAFETY: info_type == DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE selects this member.
                let source_mode = unsafe { mode.data.source };
                if source_mode.width == 0 || source_mode.height == 0 {
                    return Err(OutputError::Win32Error(ERROR_INVALID_DATA));
                }
                let target = path.target_info;
                let mut target_name = DisplayConfigTargetDeviceName {
                    header: DeviceInfoHeader {
                        info_type: 2,
                        size: size_of::<DisplayConfigTargetDeviceName>() as u32,
                        adapter: target.adapter,
                        id: target.id,
                    },
                    flags: 0,
                    output_technology: 0,
                    edid_manufacture_id: 0,
                    edid_product_code_id: 0,
                    connector_instance: 0,
                    friendly_name: [0; 64],
                    device_path: [0; 128],
                };
                let mut source_name = DisplayConfigSourceDeviceName {
                    header: DeviceInfoHeader {
                        info_type: 1,
                        size: size_of::<DisplayConfigSourceDeviceName>() as u32,
                        adapter: source.adapter,
                        id: source.id,
                    },
                    gdi_name: [0; 32],
                };
                // SAFETY: each header is the first field of its repr(C) request,
                // with the documented request type, full structure size and storage.
                unsafe {
                    checked(DisplayConfigGetDeviceInfo(&mut target_name.header))?;
                    checked(DisplayConfigGetDeviceInfo(&mut source_name.header))?;
                }
                let raw_device_path = utf16(&target_name.device_path);
                let adapter_device_path = if raw_device_path.trim().is_empty() {
                    let mut adapter_name = DisplayConfigAdapterName {
                        header: DeviceInfoHeader {
                            info_type: 4,
                            size: size_of::<DisplayConfigAdapterName>() as u32,
                            adapter: target.adapter,
                            id: 0,
                        },
                        adapter_device_path: [0; 128],
                    };
                    // SAFETY: header is the first field of DISPLAYCONFIG_ADAPTER_NAME with exact type and size.
                    let rc = unsafe { DisplayConfigGetDeviceInfo(&mut adapter_name.header) };
                    if rc == 0 {
                        Some(utf16(&adapter_name.adapter_device_path))
                    } else {
                        None
                    }
                } else {
                    None
                };
                let device_path = resolve_target_device_path(
                    &raw_device_path,
                    adapter_device_path.as_deref(),
                    target.id,
                    target_name.connector_instance,
                    target_name.output_technology,
                    target_name.edid_manufacture_id,
                    target_name.edid_product_code_id,
                )?;
                validate_path(&device_path)?;
                outputs.push(PhysicalOutput {
                    device_path,
                    adapter_luid_low: target.adapter.low,
                    adapter_luid_high: target.adapter.high,
                    target_id: target.id,
                    connector_instance: target_name.connector_instance,
                    output_technology: target_name.output_technology,
                    friendly_name: utf16(&target_name.friendly_name),
                    gdi_name: utf16(&source_name.gdi_name),
                    edid_manufacture_id: target_name.edid_manufacture_id,
                    edid_product_code_id: target_name.edid_product_code_id,
                    bounds: OutputRect {
                        x: source_mode.x,
                        y: source_mode.y,
                        width: source_mode.width,
                        height: source_mode.height,
                    },
                    is_primary: source_mode.x == 0 && source_mode.y == 0,
                });
            }
            return Ok(outputs);
        }
        Err(OutputError::Win32Error(ERROR_INSUFFICIENT_BUFFER as u32))
    }
    #[cfg(test)]
    mod tests {
        use super::*;
        #[test]
        fn windows_abi_sizes() {
            assert_eq!(size_of::<DisplayConfigPathInfo>(), 72);
            assert_eq!(size_of::<DisplayConfigModeInfo>(), 64);
            assert_eq!(size_of::<DisplayConfigTargetDeviceName>(), 420);
            assert_eq!(size_of::<DisplayConfigSourceDeviceName>(), 84);
            assert_eq!(size_of::<DisplayConfigAdapterName>(), 276);
        }
        #[test]
        fn fallback_device_path_requires_hardware_anchor_and_preserves_monitor_path() {
            assert_eq!(
                resolve_target_device_path(
                    r"\\?\DISPLAY#DELA100#5&1#{e6f07b5f}",
                    Some(r"\\?\PCI#VEN_8086"),
                    100,
                    1,
                    5,
                    0x6922,
                    0x0001
                )
                .unwrap(),
                r"\\?\DISPLAY#DELA100#5&1#{e6f07b5f}"
            );
            let port_a = resolve_target_device_path(
                "",
                Some(r"\\?\PCI#VEN_8086&DEV_A780"),
                36916,
                1,
                5,
                0x6922,
                0x0001,
            )
            .unwrap();
            let port_b = resolve_target_device_path(
                "   ",
                Some(r"\\?\PCI#VEN_8086&DEV_A780"),
                36917,
                2,
                5,
                0x6922,
                0x0001,
            )
            .unwrap();
            assert_ne!(port_a, port_b);
            assert!(port_a.contains(r"\\?\PCI#VEN_8086&DEV_A780"));
            assert!(!port_a.contains(r"\\.\DISPLAY"));
            assert_eq!(
                resolve_target_device_path("", None, 36916, 1, 5, 0x6922, 0x0001),
                Err(OutputError::InvalidDevicePath)
            );
            assert_eq!(
                resolve_target_device_path("", Some("   "), 36916, 1, 5, 0x6922, 0x0001),
                Err(OutputError::InvalidDevicePath)
            );
        }
        #[test]
        fn read_only_live_displayconfig_smoke() {
            let outputs = enumerate_windows_outputs().expect("read-only DisplayConfig query");
            println!("DisplayConfig active outputs: {}", outputs.len());
            for output in outputs {
                println!("{}: {:?}", output.friendly_name, output.bounds);
                assert!(output.bounds.width > 0 && output.bounds.height > 0);
            }
        }
        #[test]
        fn nul_terminated_utf16_decoding() {
            assert_eq!(utf16(&[0x4e2d, 0xd83d, 0xde00, 0, 65]), "中😀");
            assert_eq!(utf16(&[65, 66]), "AB");
            assert_eq!(utf16(&[0xd800, 0]), "�");
        }
    }
}
