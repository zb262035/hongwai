//! Bounded, credential-redacted FFmpeg SRT decoders.
use crate::session_pool::{FrameSink, ReceiverBackend};
use hongwai_director::{FrameInput, PixelFormat, SourceConfig};
use std::collections::HashMap;
use std::fs;
use std::io::{self, Read};

use std::os::windows::process::CommandExt;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;
use std::time::Instant;
const MAX_DECODERS: usize = 8;
static DECODERS: AtomicUsize = AtomicUsize::new(0);
struct Permit;
impl Drop for Permit {
    fn drop(&mut self) {
        DECODERS.fetch_sub(1, Ordering::SeqCst);
    }
}

const CREATE_NO_WINDOW: u32 = 0x08000000;
const FRAME_HEADER: usize = 54;

pub struct LanCastBackend {
    ffmpeg: PathBuf,
    sessions: Mutex<HashMap<u64, CastSession>>,
}

struct CastSession {
    child: Arc<Mutex<Child>>,
    reader: JoinHandle<()>,
}

impl LanCastBackend {
    #[cfg(test)]
    pub(crate) fn session_count(&self) -> usize {
        self.sessions
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .len()
    }
    pub fn new(path: PathBuf) -> io::Result<Self> {
        let ffmpeg = fs::canonicalize(path)
            .map_err(|_| io::Error::new(io::ErrorKind::NotFound, "cast_decoder_unavailable"))?;
        if !ffmpeg.is_file() {
            return Err(io::Error::new(io::ErrorKind::NotFound, "ffmpeg_not_found"));
        }
        Ok(Self {
            ffmpeg,
            sessions: Mutex::new(HashMap::new()),
        })
    }
}

impl ReceiverBackend for LanCastBackend {
    fn start_session(
        &self,
        _id: u64,
        _epoch: u64,
        _config: &SourceConfig,
        _secret: Option<&str>,
        _sink: FrameSink,
    ) -> Result<(), String> {
        Err("publisher_required".into())
    }

    fn stop_session(&self, id: u64) -> Result<(), String> {
        let session = self
            .sessions
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&id);
        if let Some(session) = session {
            let mut child = session.child.lock().unwrap_or_else(|e| e.into_inner());
            let _ = child.kill();
            drop(child);
            let deadline = Instant::now() + Duration::from_secs(2);
            while !session.reader.is_finished() && Instant::now() < deadline {
                thread::sleep(Duration::from_millis(5));
            }
            if session.reader.is_finished() {
                session.reader.join().map_err(|_| "cast_decoder_failed")?;
            } else {
                // Retain ownership until OS pipe teardown finishes; never orphan a child.
                thread::spawn(move || {
                    let _ = session.reader.join();
                });
                return Err("cast_decoder_failed".into());
            }
        }
        Ok(())
    }
}

impl LanCastBackend {
    pub fn receive_push<F, C>(
        &self,
        id: u64,
        local_port: u16,
        passphrase: Option<&str>,
        sink: FrameSink,
        on_first_frame: F,
        on_closed: C,
    ) -> Result<(), String>
    where
        F: FnOnce(FrameInput, Instant) -> bool + Send + 'static,
        C: FnOnce() + Send + 'static,
    {
        if let Some(p) = passphrase {
            if !valid_passphrase(p) || p.is_empty() {
                return Err("cast_auth_failed".into());
            }
        }
        let url=format!("srt://127.0.0.1:{local_port}?mode=listener&transtype=live&latency=20000&listen_timeout=10000000&timeout=5000000");
        self.start_decoder(
            id,
            &url,
            passphrase,
            sink,
            Box::new(on_first_frame),
            Box::new(on_closed),
        )
    }
    fn start_decoder(
        &self,
        id: u64,
        url: &str,
        passphrase: Option<&str>,
        sink: FrameSink,
        first_frame: Box<dyn FnOnce(FrameInput, Instant) -> bool + Send>,
        closed: Box<dyn FnOnce() + Send>,
    ) -> Result<(), String> {
        DECODERS
            .fetch_update(Ordering::SeqCst, Ordering::SeqCst, |n| {
                if n < MAX_DECODERS {
                    Some(n + 1)
                } else {
                    None
                }
            })
            .map_err(|_| "cast_decoder_limit")?;
        let permit = Permit;

        let mut command = Command::new(&self.ffmpeg);
        configure_encryption(&mut command, passphrase);
        let mut child = command.args([
                "-hide_banner",
                "-nostdin",
                "-loglevel",
                "error",
                "-protocol_whitelist",
                "srt,udp",
                "-fflags",
                "+nobuffer+discardcorrupt",
                "-probesize",
                "32768",
                "-analyzeduration",
                "40000",
                "-fpsprobesize",
                "0",
                "-flags",
                "low_delay",
                "-threads",
                "2",
                "-max_pixels",
                "3760128",
                "-hwaccel",
                "auto",
                "-c:v",
                "h264",
                "-f",
                "mpegts",
                "-i",
                url,
                "-map",
                "0:v:0",
                "-an",
                "-sn",
                "-dn",
                "-fps_mode",
                "passthrough",
                "-pix_fmt",
                "bgra",
                "-c:v",
                "bmp",
                "-threads",
                "1",
                "-flush_packets",
                "1",
                "-f",
                "image2pipe",
                "pipe:1",
            ])
            .creation_flags(CREATE_NO_WINDOW)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|_| "cast_decoder_failed")?;
        let mut pipe = child.stdout.take().expect("decoder stdout is piped");
        let child = Arc::new(Mutex::new(child));
        let worker_child = Arc::clone(&child);
        let reader = thread::Builder::new()
            .name(format!("cast-source-{id}"))
            .spawn(move || {
                let _permit = permit;
                let frames_received = pump_frames(&mut pipe, &sink, first_frame);
                drop(pipe);
                let mut child = worker_child.lock().unwrap_or_else(|e| e.into_inner());
                let _ = child.kill();
                let exit_code = child.wait().ok().and_then(|s| s.code());
                eprintln!("{}", serde_json::json!({"event":"cast_decoder_exited","source_id":sink.source_id,"frames_received":frames_received,"exit_code":exit_code}));
                drop(child);

                sink.report_status("cast_stream_closed", "", Instant::now());
                closed();
            });
        match reader {
            Ok(reader) => {
                self.sessions
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .insert(id, CastSession { child, reader });
                Ok(())
            }
            Err(_) => {
                let mut child = child.lock().unwrap_or_else(|e| e.into_inner());
                let _ = child.kill();
                let _ = child.wait();
                Err("cast_reader_start_failed".into())
            }
        }
    }
}

fn configure_encryption(command: &mut Command, passphrase: Option<&str>) {
    // Zero external crates: protocol options protect LAN encryption/authentication,
    // but same-privilege local processes can still inspect child arguments.
    if let Some(p) = passphrase {
        command.args(["-passphrase", p, "-pbkeylen", "16", "-enforced_encryption", "1"]);
    }
}

fn pump_frames(
    input: &mut impl Read,
    sink: &FrameSink,
    first_frame: Box<dyn FnOnce(FrameInput, Instant) -> bool + Send>,
) -> u64 {
    let mut frames_received = 0;
    let mut first_frame = Some(first_frame);
    while let Ok(frame) = read_frame(input) {
        frames_received += 1;
        if let Some(ready) = first_frame.take() {
            if !ready(frame, Instant::now()) {
                break;
            }
            continue;
        }
        if !sink.push_frame(frame, Instant::now()) {
            break;
        }
    }
    frames_received
}

fn invalid_bmp() -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, "unsupported_cast_frame")
}

fn read_frame(input: &mut impl Read) -> io::Result<FrameInput> {
    let mut header = [0_u8; FRAME_HEADER];
    input.read_exact(&mut header)?;
    let number = |offset| u32::from_le_bytes(header[offset..offset + 4].try_into().unwrap());
    let width = number(18);
    let signed_height = number(22) as i32;
    let height = signed_height.unsigned_abs();
    if &header[..2] != b"BM"
        || number(10) != FRAME_HEADER as u32
        || number(14) != 40
        || header[26..30] != [1, 0, 32, 0]
        || number(30) != 0
        || !matches!((width, height), (1280, 720) | (1920, 1080) | (2560, 1440))
    {
        return Err(invalid_bmp());
    }
    let stride = width * 4;
    let size = stride * height;
    if number(2) != size + FRAME_HEADER as u32
        || !matches!(number(34), 0) && number(34) != size
        || header[6..10] != [0; 4]
    {
        return Err(invalid_bmp());
    }
    let mut bytes = vec![0; size as usize];
    input.read_exact(&mut bytes)?;
    if signed_height > 0 {
        let row = stride as usize;
        for y in 0..height as usize / 2 {
            let end = bytes.len() - (y + 1) * row;
            let (lower, upper) = bytes.split_at_mut(end);
            lower[y * row..(y + 1) * row].swap_with_slice(&mut upper[..row]);
        }
    }
    Ok(FrameInput {
        remote_display: 0,
        width,
        height,
        stride,
        format: PixelFormat::Bgra8,
        bytes,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    #[test]
    fn cast_encryption_options_precede_input_without_url_secret() {
        let mut command=Command::new("ffmpeg");
        configure_encryption(&mut command,Some("0123456789"));
        command.args(["-i","srt://127.0.0.1:1234?mode=listener"]);
        let args:Vec<_>=command.get_args().map(|s|s.to_str().unwrap()).collect();
        assert_eq!(args,vec!["-passphrase","0123456789","-pbkeylen","16","-enforced_encryption","1","-i","srt://127.0.0.1:1234?mode=listener"]);
        let mut plain=Command::new("ffmpeg");configure_encryption(&mut plain,None);
        assert_eq!(plain.get_args().count(),0);
    }
    #[test]
    fn cast_passphrase_validation() {
        for p in [
            "short",
            "123456789&",
            "123456789?",
            "123456789#",
            "123456789%",
            "123456789 ",
            "123456789\n",
            "123456789\u{7f}",
        ] {
            assert!(!valid_passphrase(p));
        }
        assert!(!valid_passphrase(&"x".repeat(65)));
        for p in ["", "0123456789", &"x".repeat(64)] {
            assert!(valid_passphrase(p));
        }
    }
    #[test]
    fn cast_candidate_invalid_frame_never_promotes_but_valid_first_frame_does() {
        use crate::session_pool::{MockReceiverBackend, SessionPool};
        use hongwai_director::{FrameDistributor, SourceEndpoint, SourceRegistry};
        let registry = Arc::new(SourceRegistry::default());
        registry
            .register(SourceConfig {
                source_id: "s".into(),
                alias: "kept".into(),
                endpoint: SourceEndpoint {
                    host: "sender".into(),
                    ..Default::default()
                },
            })
            .unwrap();
        let pull = Arc::new(MockReceiverBackend::default());
        let push = Arc::new(MockReceiverBackend::default());
        let pool = Arc::new(
            SessionPool::new(
                registry.clone(),
                Arc::new(FrameDistributor::new()),
                pull.clone(),
                None,
            )
            .with_push_backend(push),
        );
        let (id, _) = pool.connect("s").unwrap();
        let old = pull.sink(id).unwrap();
        let candidate = pool.publisher_candidate("s");
        let p = pool.clone();
        let c = candidate.clone();
        pump_frames(
            &mut Cursor::new(vec![0u8; 54]),
            &candidate,
            Box::new(move |frame, now| {
                p.promote_publisher(&c, frame, now).unwrap();
                true
            }),
        );
        assert_eq!(pull.stop_count(), 0);
        assert!(old.report_status("connected", "", Instant::now()));
        let mut bmp = vec![0u8; 54 + 1280 * 720 * 4];
        bmp[..2].copy_from_slice(b"BM");
        let size = bmp.len() as u32;
        for (offset, value) in [(2, size), (10, 54), (14, 40), (18, 1280), (22, 720)] {
            bmp[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
        }
        bmp[26..30].copy_from_slice(&[1, 0, 32, 0]);
        let p = pool.clone();
        let c = candidate.clone();
        pump_frames(
            &mut Cursor::new(bmp),
            &candidate,
            Box::new(move |frame, now| {
                p.promote_publisher(&c, frame, now).unwrap();
                true
            }),
        );
        assert_eq!(pull.stop_count(), 1);
        assert!(!old.report_status("error", "password", Instant::now()));
        assert_eq!(
            registry.snapshot("s", Instant::now()).unwrap().status,
            hongwai_director::SourceStatus::Receiving
        );
    }
    #[test]
    fn parses_bottom_up_and_top_down_and_rejects_wrong_sizes() {
        let row = 1920 * 4;
        for height in [1080_i32, -1080] {
            let mut bmp = vec![0; FRAME_HEADER + row * 1080];
            bmp[..2].copy_from_slice(b"BM");
            let len = bmp.len() as u32;
            bmp[2..6].copy_from_slice(&len.to_le_bytes());
            bmp[10..14].copy_from_slice(&(FRAME_HEADER as u32).to_le_bytes());
            bmp[14..18].copy_from_slice(&40_u32.to_le_bytes());
            bmp[18..22].copy_from_slice(&1920_u32.to_le_bytes());
            bmp[22..26].copy_from_slice(&height.to_le_bytes());
            bmp[26..30].copy_from_slice(&[1, 0, 32, 0]);
            bmp[FRAME_HEADER] = 11;
            bmp[FRAME_HEADER + row * 1079] = 29;
            let frame = read_frame(&mut Cursor::new(&bmp)).unwrap();
            assert_eq!(frame.bytes[0], if height > 0 { 29 } else { 11 });
            assert_eq!(frame.bytes[row * 1079], if height > 0 { 11 } else { 29 });
            bmp[18] = 0;
            assert!(read_frame(&mut Cursor::new(&bmp)).is_err());
        }
    }
}
pub fn valid_passphrase(p: &str) -> bool {
    p.is_empty()
        || ((10..=64).contains(&p.len())
            && p.bytes()
                .all(|b| (33..=126).contains(&b) && !b"&?#%".contains(&b)))
}
impl Drop for LanCastBackend {
    fn drop(&mut self) {
        let ids: Vec<_> = self
            .sessions
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .keys()
            .copied()
            .collect();
        for id in ids {
            let _ = self.stop_session(id);
        }
    }
}
