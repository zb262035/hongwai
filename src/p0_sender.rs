use base::config::keys::*;
use hbb_common::{
    config::{Config, Config2, APP_DIR, APP_NAME},
    rendezvous_proto::ControlPermissions,
    tokio,
};
use std::{
    net::SocketAddr,
    path::{Path, PathBuf},
};

pub const ALL_CONTROL_PERMISSIONS_DENIED_MASK: u64 = 0x5555_5555_5555_5555;
pub const DISABLED_OPTIONS: &[&str] = &[
    OPTION_ENABLE_KEYBOARD,
    OPTION_ENABLE_CLIPBOARD,
    OPTION_ENABLE_FILE_TRANSFER,
    OPTION_ENABLE_AUDIO,
    OPTION_ENABLE_TUNNEL,
    OPTION_ENABLE_REMOTE_RESTART,
    OPTION_ENABLE_RECORD_SESSION,
    OPTION_ENABLE_BLOCK_INPUT,
    OPTION_ENABLE_PRIVACY_MODE,
    OPTION_ENABLE_REMOTE_PRINTER,
    OPTION_ENABLE_CAMERA,
    OPTION_ENABLE_TERMINAL,
];

// This value has no named constant in this checkout.
const OPTION_USE_PERMANENT_PASSWORD: &str = "use-permanent-password";

pub fn denied_connection_meta() -> crate::server::ConnectionMeta {
    crate::server::ConnectionMeta {
        control_permissions: Some(ControlPermissions {
            permissions: ALL_CONTROL_PERMISSIONS_DENIED_MASK,
            ..Default::default()
        }),
        controlled_context: None,
    }
}

pub fn validate_password(password: &str) -> Result<(), String> {
    if !(6..=128).contains(&password.chars().count()) || password.contains(['\r', '\n']) {
        return Err("Password must contain 6 to 128 characters and no line breaks".to_owned());
    }
    Ok(())
}

// Resolve existing ancestors before processing parent components, including junctions.
fn normalized_profile_path(path: &Path) -> Option<PathBuf> {
    let mut resolved = PathBuf::new();
    for component in path.components() {
        match component {
            std::path::Component::CurDir => continue,
            std::path::Component::ParentDir => { resolved.pop(); }
            std::path::Component::Prefix(prefix) => {
                resolved.push(prefix.as_os_str());
                continue;
            }
            std::path::Component::RootDir => {
                resolved.push(component.as_os_str());
                continue;
            }
            std::path::Component::Normal(part) => {
                resolved.push(part);
                match std::fs::canonicalize(&resolved) {
                    Ok(path) => resolved = path,
                    Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
                    Err(_) => return None,
                }
            }
        }
    }
    #[cfg(windows)]
    {
        let path = resolved.to_str()?.replace('/', "\\");
        let path = path.strip_prefix(r"\\?\").unwrap_or(&path);
        return Some(PathBuf::from(path.to_lowercase()));
    }
    #[cfg(not(windows))]
    Some(resolved)
}

pub fn is_forbidden_profile_path(path: &Path) -> bool {
    let Some(path) = normalized_profile_path(path) else { return true; };
    let mut protected = vec![PathBuf::from("C:/hongwai"), PathBuf::from("C:/hongwai-next-rustdesk")];
    for variable in ["APPDATA", "LOCALAPPDATA"] {
        if let Some(root) = std::env::var_os(variable) {
            protected.push(PathBuf::from(root).join("RustDesk"));
        }
    }
    if let Some(project) = hbb_common::directories_next::ProjectDirs::from("", "", "RustDesk") {
        protected.push(project.config_dir().to_path_buf());
        protected.push(project.data_dir().to_path_buf());
        if let Some(parent) = project.config_dir().parent() {
            if parent.file_name().and_then(|n| n.to_str()).map_or(false, |n| n.eq_ignore_ascii_case("rustdesk")) {
                protected.push(parent.to_path_buf());
            } else {
                protected.push(parent.join("RustDesk"));
            }
        }
    }
    if APP_NAME.read().unwrap().as_str() == "RustDesk" {
        if let Some(parent) = Config::path("probe").parent() {
            protected.push(parent.to_path_buf());
        }
        protected.push(Config::log_path());
    }
    protected.iter().any(|root| normalized_profile_path(root).map_or(true, |root| path.starts_with(root)))
}

fn validate_isolated_destination(canonical_norm: &Path, destination: &Path) -> Result<(), String> {
    let Some(resolved) = normalized_profile_path(destination) else {
        return Err("Sender config/log isolation verification failed".to_owned());
    };
    if !resolved.starts_with(canonical_norm) || is_forbidden_profile_path(&resolved) {
        return Err("Sender config/log isolation verification failed".to_owned());
    }
    Ok(())
}

/// Call at process startup, before loading configuration or starting services.
pub fn init_sender_profile(profile_dir: &Path, password: &str) -> Result<PathBuf, String> {
    validate_password(password)?;
    if profile_dir.as_os_str().is_empty() || !profile_dir.is_absolute() {
        return Err("Sender profile directory must be a non-empty absolute path".to_owned());
    }
    if is_forbidden_profile_path(profile_dir) {
        return Err("Sender profile directory is protected".to_owned());
    }
    let (old_name, old_dir) = (
        APP_NAME.read().unwrap().clone(), APP_DIR.read().unwrap().clone(),
    );
    let newly_created = !profile_dir.exists();
    let mut changed_globals = false;
    let mut saved_config: Option<(Config, Config2)> = None;
    let result = (|| {
        std::fs::create_dir_all(profile_dir).map_err(|e| format!("Create sender profile: {e}"))?;
        let canonical = std::fs::canonicalize(profile_dir)
            .map_err(|e| format!("Canonicalize sender profile: {e}"))?;
        if is_forbidden_profile_path(&canonical) {
            return Err("Sender profile directory is protected".to_owned());
        }
        let canonical_norm = normalized_profile_path(&canonical)
            .ok_or("Canonicalize sender profile failed")?;
        let profile = canonical.to_str().ok_or("Sender profile path must be UTF-8")?;
        *APP_NAME.write().unwrap() = "HongwaiSender".to_owned();
        *APP_DIR.write().unwrap() = profile.to_owned();
        changed_globals = true;
        // Resolve every existing ancestor and individual config file (including junctions/symlinks
        // at HongwaiSender.toml / HongwaiSender2.toml) BEFORE loading Config caches.
        for destination in [Config::file(), Config2::file(), Config::path("probe"), Config::log_path()] {
            validate_isolated_destination(&canonical_norm, &destination)?;
        }
        // Snapshot only after isolation is active so default RustDesk storage is never loaded.
        saved_config = Some((Config::get(), Config2::get()));
        for option in DISABLED_OPTIONS {
            Config::set_option((*option).to_owned(), "N".to_owned());
        }
        Config::set_option(OPTION_DIRECT_SERVER.to_owned(), "Y".to_owned());
        Config::set_option(OPTION_APPROVE_MODE.to_owned(), "password".to_owned());
        Config::set_option(OPTION_VERIFICATION_METHOD.to_owned(), OPTION_USE_PERMANENT_PASSWORD.to_owned());
        if !Config::set_permanent_password(password) {
            return Err("Unable to set sender permanent password".to_owned());
        }
        Ok(canonical)
    })();
    if result.is_err() {
        if let Some((old_config, old_config2)) = saved_config {
            // Restore caches while persistence still targets the isolated profile.
            Config::set(old_config);
            Config2::set(old_config2);
        }
        if changed_globals {
            *APP_NAME.write().unwrap() = old_name;
            *APP_DIR.write().unwrap() = old_dir;
        }
        if newly_created && profile_dir.is_dir() {
            match std::fs::read_dir(profile_dir) {
                Ok(mut entries) => {
                    if entries.next().is_none() {
                        if let Err(error) = std::fs::remove_dir(profile_dir) {
                            hbb_common::log::warn!("Remove failed sender profile directory: {error}");
                        }
                    }
                }
                Err(error) => hbb_common::log::warn!("Inspect failed sender profile directory: {error}"),
            }
        }
    }
    result
}

pub fn list_lan_ipv4_addresses() -> Vec<String> {
    let mut addresses: Vec<_> = default_net::get_interfaces().into_iter()
        .flat_map(|interface| interface.ipv4)
        .map(|network| network.addr)
        .filter(|ip| !ip.is_loopback() && !ip.is_link_local() && !ip.is_unspecified())
        .map(|ip| ip.to_string())
        .collect();
    addresses.sort();
    addresses.dedup();
    addresses
}

pub fn list_displays_summary() -> Vec<(usize, i32, i32, usize, usize)> {
    match scrap::Display::all() {
        Ok(displays) => displays.iter().enumerate().map(|(index, display)| {
            let (x, y) = display.origin();
            (index, x as i32, y as i32, display.width(), display.height())
        }).collect(),
        Err(_) => Vec::new(),
    }
}

pub async fn run_direct_sender(
    bind_addr: SocketAddr,
    mut shutdown: tokio::sync::oneshot::Receiver<()>,
) -> Result<(), String> {
    let server = crate::server::new_screen_only();
    let listener = hbb_common::tcp::new_listener(bind_addr, false).await
        .map_err(|e| format!("Bind sender listener: {e}"))?;
    let bound = listener.local_addr().map_err(|e| format!("Read sender address: {e}"))?;
    println!("LISTENING {bound}");
    let _ = std::io::Write::flush(&mut std::io::stdout());
    let mut tasks = tokio::task::JoinSet::new();
    loop {
        while tasks.try_join_next().is_some() {}
        tokio::select! {
            _ = &mut shutdown => {
                drop(listener);
                tasks.abort_all();
                while tasks.join_next().await.is_some() {}
                return Ok(());
            }
            accepted = listener.accept() => {
                while tasks.try_join_next().is_some() {}
                let (stream, peer_addr) = accepted.map_err(|e| format!("Accept sender connection: {e}"))?;
                stream.set_nodelay(true).ok();
                let local_addr = stream.local_addr().map_err(|e| format!("Read connection address: {e}"))?;
                let server = server.clone();
                tasks.spawn(async move {
                    hbb_common::log::trace!("Sender connection opened: {}", peer_addr.ip());
                    // Direct-IP omits the rendezvous pk exchange (client.rs:440,
                    // rendezvous_mediator.rs:1456), requiring secure = false.
                    // This listener is strictly for trusted isolated LANs.
                    let result = crate::server::create_tcp_connection(
                        server, hbb_common::Stream::from(stream, local_addr), peer_addr,
                        false, denied_connection_meta(),
                    ).await;
                    hbb_common::log::trace!("Sender connection closed: {} (success={})", peer_addr.ip(), result.is_ok());
                });
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::director_bridge::tests::PROFILE_TEST;
    use hbb_common::rendezvous_proto::control_permissions::Permission;

    struct RestoreProfile(String, String, Config, Config2);
    impl RestoreProfile {
        fn save() -> Self {
            Self(APP_NAME.read().unwrap().clone(), APP_DIR.read().unwrap().clone(), Config::get(), Config2::get())
        }
    }
    impl Drop for RestoreProfile {
        fn drop(&mut self) {
            // Restore cached configuration while writes still target the disposable profile.
            Config::set(self.2.clone());
            Config2::set(self.3.clone());
            *APP_NAME.write().unwrap() = self.0.clone();
            *APP_DIR.write().unwrap() = self.1.clone();
        }
    }

    #[test]
    fn p0_sender_denies_every_non_screen_control_permission() {
        let _lock = PROFILE_TEST.lock().unwrap();
        for permission in [Permission::keyboard, Permission::remote_printer, Permission::clipboard,
            Permission::file, Permission::audio, Permission::camera, Permission::terminal,
            Permission::tunnel, Permission::restart, Permission::recording, Permission::block_input,
            Permission::privacy_mode, Permission::remote_modify, Permission::usb] {
            assert_eq!(crate::get_control_permission(ALL_CONTROL_PERMISSIONS_DENIED_MASK, permission), Some(false));
        }
    }

    #[test]
    fn p0_sender_password_validation() {
        let _lock = PROFILE_TEST.lock().unwrap();
        for password in ["".to_owned(), "short".to_owned(), "secret\rvalue".to_owned(), "secret\nvalue".to_owned(), "x".repeat(129)] {
            let error = validate_password(&password).unwrap_err();
            if !password.is_empty() { assert!(!error.contains(&password)); }
        }
        for password in ["123456".to_owned(), "密".repeat(6), "x".repeat(128)] {
            assert!(validate_password(&password).is_ok());
        }
    }

    #[test]
    fn p0_sender_profile_isolation_and_config_hardening() {
        let _lock = PROFILE_TEST.lock().unwrap();
        let restore = RestoreProfile::save();
        let temp = std::env::temp_dir().join(format!("hongwai-sender-test-{}-{}", std::process::id(), hbb_common::rand::random::<u64>()));
        assert!(init_sender_profile(Path::new(""), "test-secret").is_err());
        assert!(init_sender_profile(Path::new("relative"), "test-secret").is_err());
        let profile = init_sender_profile(&temp, "test-secret").unwrap();
        assert!(Config::path("probe").starts_with(&profile));
        assert!(Config::file().starts_with(&profile));
        assert!(Config2::file().starts_with(&profile));
        assert!(Config::log_path().starts_with(&profile));
        let canonical_norm = normalized_profile_path(&profile).unwrap();
        assert!(validate_isolated_destination(&canonical_norm, &Config::file()).is_ok());
        assert!(validate_isolated_destination(&canonical_norm, &Config2::file()).is_ok());
        assert!(validate_isolated_destination(&canonical_norm, &std::env::temp_dir().join("outside.toml")).is_err());
        #[cfg(windows)]
        assert!(validate_isolated_destination(&canonical_norm, Path::new("C:/hongwai/HongwaiSender.toml")).is_err());
        for option in DISABLED_OPTIONS { assert_eq!(Config::get_option(option), "N"); }
        assert_eq!(Config::get_option(OPTION_DIRECT_SERVER), "Y");
        assert_eq!(Config::get_option(OPTION_APPROVE_MODE), "password");
        assert_eq!(Config::get_option(OPTION_VERIFICATION_METHOD), "use-permanent-password");
        assert!(Config::has_local_permanent_password());
        drop(restore);
        std::fs::remove_dir_all(temp).unwrap();
    }

    #[test]
    fn p0_sender_rejects_protected_and_default_rustdesk_profiles() {
        let _lock = PROFILE_TEST.lock().unwrap();
        let _restore = RestoreProfile::save();
        *APP_NAME.write().unwrap() = "RustDesk".to_owned();
        *APP_DIR.write().unwrap() = String::new();
        let mut paths = vec![Config::path("probe").parent().unwrap().to_path_buf()];
        for variable in ["APPDATA", "LOCALAPPDATA"] {
            if let Some(root) = std::env::var_os(variable) {
                paths.push(PathBuf::from(root).join("RustDesk"));
            }
        }
        #[cfg(windows)]
        paths.extend([PathBuf::from("C:/hongwai"), PathBuf::from("C:/hongwai-next-rustdesk"), PathBuf::from("C:/HONGWAI/child")]);
        for path in paths {
            for candidate in [path.clone(), path.join("sender-profile")] {
                assert!(is_forbidden_profile_path(&candidate), "{candidate:?}");
                assert!(init_sender_profile(&candidate, "test-secret").is_err());
                assert_eq!(*APP_NAME.read().unwrap(), "RustDesk");
                assert!(APP_DIR.read().unwrap().is_empty());
            }
        }
    }

    #[test]
    fn p0_sender_server_is_screen_only() {
        let _lock = PROFILE_TEST.lock().unwrap();
        assert!(crate::server::new_screen_only().read().unwrap().is_screen_only());
        assert!(!crate::server::new_for_test().read().unwrap().is_screen_only());
    }

    #[tokio::test]
    async fn p0_sender_shutdown_aborts_active_connections() {
        use tokio::{io::AsyncReadExt, net::{TcpListener, TcpStream}, time::{timeout, Duration}};
        let _lock = PROFILE_TEST.lock().unwrap();
        let restore = RestoreProfile::save();
        let temp = std::env::temp_dir().join(format!("hongwai-sender-shutdown-{}-{}", std::process::id(), hbb_common::rand::random::<u64>()));
        init_sender_profile(&temp, "test-secret").unwrap();
        let reservation = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = reservation.local_addr().unwrap();
        drop(reservation);
        let (stop, shutdown) = tokio::sync::oneshot::channel();
        let sender = tokio::spawn(run_direct_sender(address, shutdown));
        let mut client = timeout(Duration::from_secs(5), async {
            loop {
                if let Ok(client) = TcpStream::connect(address).await { break client; }
                tokio::task::yield_now().await;
            }
        }).await.unwrap();
        // Receiving the initial protocol message proves the listener accepted this socket.
        let mut buffer = [0u8; 4096];
        let size = timeout(Duration::from_secs(5), client.read(&mut buffer)).await.unwrap().unwrap();
        assert!(size > 0);
        stop.send(()).unwrap();
        timeout(Duration::from_secs(5), sender).await.unwrap().unwrap().unwrap();
        timeout(Duration::from_secs(5), async {
            loop {
                match client.read(&mut buffer).await {
                    Ok(0) => break,
                    Ok(_) => continue,
                    Err(error) if matches!(error.kind(), std::io::ErrorKind::ConnectionReset | std::io::ErrorKind::ConnectionAborted) => break,
                    Err(error) => panic!("Read closed sender connection: {error}"),
                }
            }
        }).await.unwrap();
        drop(restore);
        std::fs::remove_dir_all(temp).unwrap();
    }

    #[tokio::test]
    async fn p0_sender_rejects_already_bound_port() {
        use tokio::net::TcpListener;
        let _lock = PROFILE_TEST.lock().unwrap();
        let occupied = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = occupied.local_addr().unwrap();
        let (_stop, shutdown) = tokio::sync::oneshot::channel();
        let err = run_direct_sender(address, shutdown).await.unwrap_err();
        assert!(err.contains("Bind sender listener"), "unexpected error: {err}");
        drop(occupied);
    }
}
