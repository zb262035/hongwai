use hbb_common::tokio;
use librustdesk::p0_sender::*;
use std::{
    io::{self, Write},
    net::{IpAddr, Ipv4Addr, SocketAddr},
    path::PathBuf,
};

fn normalize_password_line(line: &str) -> String {
    line.trim_end_matches(&['\r', '\n'][..])
        .trim_start_matches('\u{feff}')
        .to_owned()
}

fn read_password() -> Result<String, String> {
    let mut line = String::new();
    io::stdin().read_line(&mut line).map_err(|_| "Unable to read password from stdin")?;
    Ok(normalize_password_line(&line))
}

#[cfg(windows)]
struct ConsoleEchoGuard {
    handle: winapi::um::winnt::HANDLE,
    mode: u32,
}

#[cfg(windows)]
impl ConsoleEchoGuard {
    fn disable() -> Result<Self, String> {
        use winapi::um::{consoleapi::{GetConsoleMode, SetConsoleMode}, processenv::GetStdHandle, winbase::STD_INPUT_HANDLE};
        unsafe {
            let handle = GetStdHandle(STD_INPUT_HANDLE);
            let mut mode = 0;
            if GetConsoleMode(handle, &mut mode) == 0 || SetConsoleMode(handle, mode & !0x0004) == 0 {
                return Err(format!("Disable console echo: {}", io::Error::last_os_error()));
            }
            Ok(Self { handle, mode })
        }
    }
}

#[cfg(windows)]
impl Drop for ConsoleEchoGuard {
    fn drop(&mut self) {
        if unsafe { winapi::um::consoleapi::SetConsoleMode(self.handle, self.mode) } == 0 {
            eprintln!("Restore console echo: {}", io::Error::last_os_error());
        }
    }
}

async fn read_console_password() -> Result<String, String> {
    #[cfg(windows)]
    let _echo = ConsoleEchoGuard::disable()?;
    let result = tokio::select! {
        signal = tokio::signal::ctrl_c() => {
            signal.map_err(|_| "Unable to listen for Ctrl+C".to_owned())
                .and_then(|_| Err("Password input cancelled".to_owned()))
        }
        result = tokio::task::spawn_blocking(read_password) => {
            result.map_err(|_| "Password input task failed".to_owned()).and_then(|result| result)
        }
    };
    println!();
    result
}

async fn run() -> Result<(), String> {
    let mut bind = IpAddr::V4(Ipv4Addr::UNSPECIFIED);
    let mut port = 21118u16;
    let mut profile = None;
    let mut password_stdin = false;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--help" | "-h" => {
                println!("hongwai-sender [--bind <ip>] [--port <1..65535>] [--profile-dir <path>] [--password-stdin]\nDefaults: 0.0.0.0:21118, <exe_dir>/sender-data\nPassword: --password-stdin, HONGWAI_SENDER_PASSWORD, or console prompt.");
                return Ok(());
            }
            "--bind" => bind = args.next().ok_or("Missing --bind value")?.parse().map_err(|_| "Invalid bind IP")?,
            "--port" => {
                port = args.next().ok_or("Missing --port value")?.parse().map_err(|_| "Invalid port (expected 1..65535)")?;
                if port == 0 { return Err("Invalid port (expected 1..65535)".to_owned()); }
            }
            "--profile-dir" => {
                let value = args.next().ok_or("Missing --profile-dir value")?;
                if value.is_empty() { return Err("Profile directory must not be empty".to_owned()); }
                profile = Some(PathBuf::from(value));
            }
            "--password-stdin" => password_stdin = true,
            _ => return Err("Unknown argument; use --help. Passwords must not be passed as command-line arguments.".to_owned()),
        }
    }
    let profile = match profile {
        Some(path) if path.is_absolute() => path,
        Some(path) => std::env::current_dir().map_err(|_| "Unable to resolve profile directory")?.join(path),
        None => std::env::current_exe().map_err(|_| "Unable to locate sender executable")?
            .parent().ok_or("Unable to locate executable directory")?.join("sender-data"),
    };
    let password = if password_stdin {
        read_password()?
    } else {
        let password = std::env::var("HONGWAI_SENDER_PASSWORD");
        std::env::remove_var("HONGWAI_SENDER_PASSWORD");
        match password {
            Ok(password) => password,
            Err(std::env::VarError::NotPresent) => {
                print!("请输入本次发送端连接密码 (至少6位): ");
                io::stdout().flush().map_err(|_| "Unable to display password prompt")?;
                read_console_password().await?
            }
            Err(_) => return Err("Password environment variable must be UTF-8".to_owned()),
        }
    };
    init_sender_profile(&profile, &password)?;
    drop(password);
    println!("Hongwai Windows 纯屏幕发送端已就绪");
    println!("已锁定纯画面模式：禁用键鼠控制、剪贴板、文件传输、音频、终端、重启");
    println!("提示：直连局域网模式无传输层加密，请仅在受信任局域网内使用");
    for ip in list_lan_ipv4_addresses() { println!("LAN {ip}:{port}"); }
    for (index, _, _, width, height) in list_displays_summary() {
        println!("remote_display={index}: {width}x{height}");
    }
    println!("按 Ctrl+C 停止发送");
    let (stop, shutdown) = tokio::sync::oneshot::channel();
    let sender = run_direct_sender(SocketAddr::new(bind, port), shutdown);
    tokio::pin!(sender);
    tokio::select! {
        result = &mut sender => result,
        signal = tokio::signal::ctrl_c() => {
            signal.map_err(|_| "Unable to listen for Ctrl+C")?;
            let _ = stop.send(());
            sender.await
        }
    }
}

#[tokio::main]
async fn main() {
    #[cfg(target_os = "windows")]
    unsafe { winapi::um::shellscalingapi::SetProcessDpiAwareness(2); }
    if let Err(error) = run().await {
        eprintln!("hongwai-sender: {error}");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::normalize_password_line;

    #[test]
    fn password_line_removes_crlf() {
        assert_eq!(normalize_password_line("123456\r\n"), "123456");
    }

    #[test]
    fn password_line_removes_leading_bom() {
        assert_eq!(normalize_password_line("\u{feff}123456\r\n"), "123456");
    }

    #[test]
    fn password_line_preserves_spaces() {
        assert_eq!(normalize_password_line(" 123 456  \r\n"), " 123 456  ");
        assert_eq!(normalize_password_line("\u{feff}123 456  \r\n"), "123 456  ");
    }
}
